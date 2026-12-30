"""Pin a public Hub revision and materialize just the selected offline model."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import aiohttp

from ..settings_store import _write_atomic
from . import download
from .config import Config, _QUANT, _REPO
from .download import File, WeightError
from .install import InstallError, _blocking, _check

_INVALID = "The Hub model file list is incomplete or unsafe."
_MISSING = "The selected weights are not fully cached. Download them before running offline."
_MAX_SELECTIONS = 128
_SHARDS = "The selected model must have one complete, unambiguous set of shards."
_SHARD = re.compile(r"(.+)-([0-9]{5})-of-([0-9]{5})")
_DRAFT = re.compile(r"(?:^|[-_.])(?:draft|dflash|mtp|eagle[0-9]*|lora|adapter|mmproj|imatrix)(?:[-_.]|$)", re.I)
_PROJECTORS = ("bf16", "f16", "f32", "q8_0", "q5_k_m", "q4_k_m")
_TOKENIZER = {
    "tokenizer.json", "tokenizer_config.json", "tokenizer.model", "sentencepiece.bpe.model", "spiece.model",
    "merges.txt", "vocab.json", "vocab.txt", "chat_template.jinja", "chat_template.json", "special_tokens_map.json",
    "added_tokens.json",
}
_CONFIG = {
    "config.json", "generation_config.json", "preprocessor_config.json", "processor_config.json",
    "video_preprocessor_config.json", "image_processor_config.json", "quantize_config.json", "quant_config.json",
    "hf_quant_config.json",
}
_TEXT_LIMIT = 64 * 1024**2


@dataclass(frozen=True)
class Weights:
    model: Path
    projector: Path | None = None
    revision: str = ""
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Selection:
    repo: str
    engine: str
    quant: str
    revision: str
    model_file: str
    projector: str


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _object(data: bytes) -> dict:
    value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError
    return value


def _file(row: dict) -> File:
    name, size = row["rfilename"], row["size"]
    weights = name.lower().endswith((".gguf", ".safetensors"))
    if type(size) is not int or not 0 < size <= (512 * 1024**3 if weights else _TEXT_LIMIT):
        raise ValueError
    if "lfs" in row:
        lfs = row["lfs"]
        digest = lfs["sha256"]
        if type(lfs["size"]) is not int or lfs["size"] != size or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError
    else:
        digest = row["blobId"]
        if weights or not re.fullmatch("[0-9a-f]{40}", digest):
            raise ValueError
    return File(name, size, digest)


def _safe_name(name: str) -> bool:
    if not isinstance(name, str) or len(name) > 512:
        return False
    for part in name.split("/"):
        if (not re.fullmatch(r"[A-Za-z0-9._+-]{1,180}", part) or part.endswith(".") or ".." in part
                or re.fullmatch(r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", part)):
            return False
    return True


def _manifest(info: dict, repo: str) -> dict[str, dict]:
    revision = info["sha"]
    if info["id"].lower() != repo.lower() or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError
    rows = info["siblings"]
    if not isinstance(rows, list) or not 0 < len(rows) <= 8192:
        raise ValueError
    files = {}
    seen = set()
    for row in rows:
        name = row["rfilename"]
        if not _safe_name(name) or name.lower() in seen:
            raise ValueError
        files[name] = row
        seen.add(name.lower())
    return files


def _ordered(names: list[str]) -> list[str]:
    names.sort()
    first = names[0].rsplit(".", 1)
    split = _SHARD.fullmatch(first[0])
    if split:
        expected = [f"{split[1]}-{i:05d}-of-{len(names):05d}.{first[1]}" for i in range(1, len(names) + 1)]
        if names == expected:
            return names
    elif len(names) == 1:
        return names
    raise WeightError("local_format", _SHARDS)


def _projector(names: dict, model: str, preference: str) -> tuple[str, str]:
    # AtomicChat pairs the Uncensored weights with the base model's projector.
    models = (model, model.removesuffix("-uncensored"), "")
    lookup = {name.lower(): name for name in names}
    for precision in _PROJECTORS if preference == "auto" else (preference,):
        for base in models:
            key = "-".join(filter(None, ("mmproj", base, precision))) + ".gguf"
            if key in lookup:
                return lookup[key], precision
    if preference == "auto" and "mmproj.gguf" in lookup:
        return lookup["mmproj.gguf"], "auto"
    raise WeightError("local_architecture", "No matching vision projector. Turn off vision or choose another model.")


def _gguf(names: dict, quant: str, exact: str = "") -> tuple[str, list[str]]:
    choices = list(names)
    if exact:
        shard = _SHARD.fullmatch(exact[:-5])
        if exact not in names or shard and shard[2] != "00001":
            raise WeightError("local_format", "Choose an existing main GGUF file or its first shard.")
        # Narrow the candidates, never bypass the normal main-model and precision checks.
        if shard:
            choices = [name for name in names if name.startswith(shard[1] + "-")
                       and name.endswith("-of-" + shard[3] + exact[-5:]) and len(name) == len(exact)]
        else:
            choices = [exact]
    candidates = []
    models = set()
    for name in choices:
        folder, _, base = name.rpartition("/")
        # Some repositories also publish older conversions in experiment subdirectories.
        if not exact and folder.lower() not in ("", quant):
            continue
        if not base.lower().endswith(".gguf") or any(_DRAFT.search(part) for part in name.split("/")):
            continue
        stem = base[:-5].lower()
        split = _SHARD.fullmatch(stem)
        if split:
            stem = split[1]
        match = re.fullmatch(r"(?:(.+)[.-])?" + re.escape(quant), stem)
        if match:
            model = match[1] or ""
            if not model.endswith(("-ud", "-ad", ".ud", ".ad")) and model not in ("ud", "ad"):
                models.add(model)
                candidates.append(name)
    if not candidates:
        raise WeightError("local_format", "No main GGUF model matches the selected quantization.")
    if len(models) != 1:
        raise WeightError("local_format", _SHARDS)
    return models.pop(), _ordered(candidates)


def _python(names: dict, engine: str) -> list[str]:
    if "config.json" not in names:
        raise WeightError("local_architecture", "No compatible offline model configuration was found.")
    # Qwen4's root tokenizer requires Python code. Use its published portable tokenizer instead.
    prefix = "tokenizer-compat/" if "tokenizer.json" not in names and "tokenizer-compat/tokenizer.json" in names else ""
    tokenizer = {key for key in _TOKENIZER if prefix + key in names}
    if not (tokenizer & {"tokenizer.json", "tokenizer.model", "spiece.model", "sentencepiece.bpe.model"}
            or {"vocab.json", "merges.txt"} <= tokenizer):
        raise WeightError("local_architecture", "Choose a model with a self-contained tokenizer, without custom code.")
    extra = sorted(_CONFIG.intersection(names)) + sorted(prefix + key for key in tokenizer)
    tensors = [name for name in names if re.fullmatch(r"model(?:-[0-9]{5}-of-[0-9]{5})?\.safetensors", name)]
    index = "model.safetensors.index.json"
    if not tensors and engine == "vllm" and index not in names:
        # Native single-file AutoGPTQ releases predate the model.safetensors convention.
        tensors = [name for name in names if re.fullmatch(r"gptq_model-\d+bit-\d+g\.safetensors", name)]
    if not tensors or (len(tensors) > 1 and index not in names):
        raise WeightError("local_format", "A complete safetensors model and shard index are required.")
    if index in names:
        extra.append(index)
    return extra + _ordered(tensors)


def _key(identity: str) -> str:
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


def _layout(names: dict, choice: _Selection, revision: str, cache: Path):
    engine, quant = choice.engine, choice.quant
    identity = f"{choice.repo.lower()}:{engine}:{quant}:{revision}"
    folder = cache / _key(identity)
    projector = None
    precision = ""
    if engine == "llama":
        base, selected = _gguf(names, quant, choice.model_file)
        # Old pins used one directory for the unique automatic choice. Reuse only that choice.
        legacy = False
        if _check(folder, directory=True):
            with suppress(WeightError):
                legacy = selected == _gguf(names, quant)[1]
        if not legacy:
            folder = cache / _key(f"{identity}:{selected[0]}")
        if choice.projector:
            name, precision = _projector(names, base, choice.projector)
            projector = _file(names[name])
    else:
        selected = _python(names, engine)
    items = [_file(names[name]) for name in selected]
    files = {folder / item.name: item for item in items}
    if len(files) != len(items):
        raise ValueError
    model = folder / items[0].name if engine == "llama" else folder
    vision_path = None
    if projector:
        legacy_folder = cache / (_key(identity) + "-vision")
        if _check(legacy_folder, directory=True) and _check(legacy_folder / projector.name):
            vision_path = legacy_folder / projector.name
        else:
            key = _key(f"{choice.repo.lower()}:{engine}:vision:{revision}:{projector.remote}")
            vision_path = cache / key / projector.name
        files[vision_path] = projector
    if sum(item.size for item in files.values()) > 512 * 1024**3:
        raise ValueError
    weights = Weights(model, vision_path, revision, tuple(item.remote for item in files.values()))
    return files, weights, precision


def _resolve(stop, raw: bytes, choice: _Selection, cache: Path, first: bool = False):
    info = _object(raw)
    names = _manifest(info, choice.repo)
    revision = info["sha"]
    if choice.revision and revision != choice.revision:
        raise WeightError("local_format", "The model file list does not match the selected revision.")
    files, weights, precision = _layout(names, choice, revision, cache)
    # Never import inventory entries from the Hub. Record only resolved local selections.
    selections = [] if first else info.get("selections", [])
    entry = [weights.files[0] if choice.engine == "llama" else "", precision]
    record = None
    if entry not in selections:
        record = json.dumps(dict(id=choice.repo, sha=revision, siblings=list(names.values()), quant=choice.quant,
                                 selections=[*selections, entry][-_MAX_SELECTIONS:]), separators=(",", ":"))
        if len(record) > download._METADATA:
            raise ValueError
    return files, weights, record


def _pin(root: Path, repo: str, engine: str, quant: str, revision: str = "") -> Path:
    identity = f"{repo.lower()}:{engine}:{quant}" + (":" + revision if revision else "")
    return root.absolute() / "weights" / (_key(identity) + ".json")


def _cached(stop, pin: Path, create: bool = False) -> bytes | None:
    for folder in reversed(pin.parents):
        if not _check(folder, directory=True):
            if not create:
                return None
            folder.mkdir(mode=0o700)
    if _check(pin):
        with pin.open("rb") as source:
            raw = source.read(download._METADATA + 1)
        if len(raw) > download._METADATA:
            raise ValueError
        return raw
    return None


def _lookup(stop, root: Path, choice: _Selection, create: bool = False):
    args = root, choice.repo, choice.engine, choice.quant
    pin = _pin(*args, choice.revision)
    raw = _cached(stop, pin, create)
    if raw is None and choice.revision:
        # An explicit revision may already be the repo's automatic pin.
        default = _pin(*args)
        with suppress(ValueError, RecursionError):
            existing = _cached(stop, default)
            if existing and _object(existing).get("sha") == choice.revision:
                return default, existing
    return pin, raw


def _offline(stop, files: dict[Path, File], engine: str) -> None:
    if not _status(files)[0]:
        raise WeightError("local_disk", _MISSING)
    for path, item in files.items():
        if not download._verify(stop, path, item):
            raise WeightError("local_disk", "Cached model verification failed. Check the local weights folder.")
    if engine != "llama":
        _check_snapshot(stop, files)


async def _prepare(choice: _Selection, root: Path, progress: Callable[[str], None], offline: bool) -> Weights:
    pin, raw = await _blocking(_lookup, root, choice, not offline)
    first = raw is None
    async with AsyncExitStack() as stack:
        if not offline:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)
            http = await stack.enter_async_context(aiohttp.ClientSession(
                trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
                headers={"Accept-Encoding": "identity"}, timeout=timeout, read_bufsize=download._CHUNK))
        if raw is None:
            if offline:
                raise WeightError("local_disk", _MISSING)
            progress("Checking the public model file list on Hugging Face")
            raw = await download.metadata(http, choice.repo, choice.revision)
        files, weights, record = await _blocking(_resolve, raw, choice, pin.parent, first)
        model = weights.files[0] if choice.engine == "llama" else "safetensors"
        extra = f" + {weights.files[-1]}" if weights.projector else ""
        progress(f"Selected {choice.repo} at {weights.revision}: {model}{extra} ({len(files)} files)")
        if offline:
            progress("Verifying cached model files offline")
            await _blocking(_offline, files, choice.engine)
        else:
            check = _check_snapshot if choice.engine != "llama" else None
            await download.fetch(http, choice.repo, weights.revision, files, progress, check)
            if record:
                await _blocking(lambda stop: _write_atomic(pin, record))
        return weights


def _custom_code(value) -> bool:
    if isinstance(value, dict):
        return bool(value.get("auto_map")) or any(_custom_code(item) for item in value.values())
    if isinstance(value, list):
        return any(_custom_code(item) for item in value)
    return False


def _check_snapshot(stop, files: dict[Path, File]) -> None:
    names = {item.name for item in files.values()}
    tensors = {name for name in names if name.endswith(".safetensors")}
    for path in files:
        if path.name.endswith(".safetensors.index.json"):
            mapping = _object(path.read_bytes())["weight_map"]
            if not isinstance(mapping, dict) or set(mapping.values()) != tensors:
                raise WeightError("local_format", _SHARDS)
        elif path.name in _CONFIG or path.name == "tokenizer_config.json":
            config = _object(path.read_bytes())
            if _custom_code(config):
                raise WeightError("local_architecture", "This model declares custom code. Choose a native model instead.")
            for key, value in config.items():
                if key.endswith("_file") and value is not None and value not in names:
                    raise ValueError


def _selection(config: Config, engine: str) -> _Selection:
    repo = config.resolve(engine)
    if (engine not in ("llama", "mlx", "vllm") or not _REPO.fullmatch(repo) or ".." in repo
            or config.mode != "managed" or config.engine not in ("auto", engine)):
        raise ValueError
    if config.revision and not re.fullmatch("[0-9a-f]{40}", config.revision):
        raise ValueError
    if engine != "llama" and (config.model_file or config.projector != "auto" or config.quant):
        raise ValueError
    quant = config.llama_quant.lower() if engine == "llama" else ""
    projector = config.projector if config.vision and engine == "llama" else ""
    return _Selection(repo, engine, quant, config.revision, config.model_file, projector)


def _status(files: dict[Path, File]) -> tuple[bool, int]:
    complete, size = True, 0
    for folder in {path.parent for path in files}:
        if not _check(folder, directory=True):
            complete = False
            continue
        with os.scandir(folder) as entries:
            for entry in entries:
                path = folder / entry.name
                if path not in files:
                    complete = False
                    break
        for path, item in files.items():
            if path.parent == folder:
                actual = path.stat().st_size if _check(path) else 0
                size += actual
                complete &= actual == item.size
    return complete, size


def cached(config: Config, engine: str, root: Path) -> bool:
    """Read-only disk estimate, not proof of integrity. Prepare still hashes every file."""
    try:
        choice = _selection(config, engine)
        pin, raw = _lookup(None, root, choice)
        if raw is None:
            return False
        files, _, _ = _resolve(None, raw, choice, pin.parent)
        return _status(files)[0]
    except Exception:
        return False


def _entries(engine: str, pin: Path, info: dict):
    repo, revision, quant = info["id"], info["sha"], info["quant"]
    if not _REPO.fullmatch(repo) or ".." in repo or "--" in repo or repo.lower().endswith(".git"):
        return
    if not (_QUANT.fullmatch(quant) if engine == "llama" else quant == ""):
        return
    root = pin.parent.parent
    if pin not in (_pin(root, repo, engine, quant), _pin(root, repo, engine, quant, revision)):
        return
    names = _manifest(info, repo)
    for exact, preference in info["selections"][:_MAX_SELECTIONS]:
        if engine == "llama":
            if exact not in names or preference not in ("", "auto", *_PROJECTORS):
                continue
        elif exact != "" or preference != "":
            continue
        choice = _Selection(repo, engine, quant, revision, exact, preference)
        files, weights, precision = _layout(names, choice, revision, pin.parent)
        complete, size = _status(files)
        yield dict(engine=engine, repo=repo, revision=revision, files=list(weights.files), bytes=size,
                   complete=complete, quant=quant.upper(), projector=precision)


def _pins(cache: Path):
    with suppress(OSError, InstallError):
        if not all(_check(path, directory=True) for path in (*reversed(cache.parents), cache)):
            return
        with os.scandir(cache) as entries:
            for entry in islice(entries, 512):
                if re.fullmatch(r"[0-9a-f]{32}\.json", entry.name):
                    yield cache / entry.name


def inventory(root: Path) -> list[dict]:
    """Bounded, read-only view of recorded selections. Complete means names and sizes, not integrity."""
    rows = {}
    remaining = 16 * 1024**2
    file_limit = 8192
    for engine in ("llama", "mlx", "vllm"):
        for pin in _pins(root.absolute() / engine / "weights"):
            try:
                size = pin.stat().st_size if _check(pin) else 0
                if not 0 < size <= min(remaining, download._METADATA):
                    continue
                remaining -= size
                raw = _cached(None, pin)
                if raw is None:
                    continue
                for row in _entries(engine, pin, _object(raw)):
                    file_limit -= len(row["files"])
                    if file_limit < 0 or len(rows) >= _MAX_SELECTIONS:
                        return list(rows.values())
                    key = engine, row["repo"].lower(), row["revision"], row["quant"], tuple(row["files"])
                    rows[key] = row
            except (OSError, ValueError, KeyError, TypeError, RecursionError, WeightError, InstallError):
                continue
    return list(rows.values())


async def prepare(config: Config, engine: str, root: Path, *, progress: Callable[[str], None],
                  offline: bool = False) -> Weights:
    """Called after consent and provisioning, while holding the engine lease."""
    try:
        choice = _selection(config, engine)
        return await asyncio.wait_for(_prepare(choice, root, progress, offline), config.download_timeout)
    except WeightError:
        raise
    except asyncio.TimeoutError:
        if offline:
            raise WeightError("local_disk", "Offline model verification timed out.") from None
        raise WeightError("local_download", "Model download timed out. Retry to resume or increase the timeout.") from None
    except aiohttp.ClientError:
        raise WeightError("local_download", download._FAILED) from None
    except (OSError, InstallError):
        raise WeightError("local_disk", "Cannot access local weights. Check disk space and folder permissions.") from None
    except Exception:
        raise WeightError("local_format", _INVALID) from None
