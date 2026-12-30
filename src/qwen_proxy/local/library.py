"""Bounded discovery of existing models. Only an opaque selection crosses the UI boundary."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import struct
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from ..providers.errors import ProviderError
from . import download, weights
from .config import Config, _PRESETS, _REPO, _gguf_path
from .download import File, WeightError
from .install import InstallError, _blocking, _check

_INVALID = (ValueError, TypeError, KeyError, OSError, RecursionError, InstallError, WeightError, ProviderError)
_STALE = "The selected local model changed or is unavailable. Refresh the model library."
_INCOMPLETE = "Incomplete or invalid local model files."
_UNSAFE = "This model needs unsupported files or custom code."
_LIMIT = 512 * 1024**3
_REVISION = re.compile(r"[0-9a-f]{40}")
_BLOB = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_QUANT = re.compile(r"(?:^|[.-])((?:[au]d-)?(?:[it]?q[0-9][a-z0-9_]*|bf16|f16|f32|nvfp4|mxfp4))$", re.I)
_DOCS = {".gitattributes", ".gitignore", ".DS_Store", "README.md", "LICENSE", "LICENSE.md", "LICENSE.txt", "NOTICE"}
_INDEX = "model.safetensors.index.json"
_PRESET = {repo.lower(): key for key, row in _PRESETS.items() for repo in row["models"].values()}


@dataclass(frozen=True)
class Entry:
    row: dict
    root: Path
    repo_dir: Path
    model: Path
    projector: Path | None


@dataclass
class _Budget:
    entries: int = 16384
    metadata: int = 32 * 1024**2

    def children(self, path: Path, limit: int = 512) -> list[Path]:
        if self.entries <= 0:
            raise ValueError
        if not _check(path, directory=True):
            return []
        with os.scandir(path) as items:
            paths = [path / item.name for item in islice(items, min(limit, self.entries) + 1)]
        self.entries -= len(paths)
        if len(paths) > limit or self.entries < 0:
            raise ValueError
        return sorted(paths)


def _locations(*, hub: bool) -> dict[Path, str]:
    home = Path.home()
    if hub:
        paths = [(key, Path(value) / suffix) for key, suffix in (
            ("HF_HUB_CACHE", ""), ("HUGGINGFACE_HUB_CACHE", ""), ("HF_HOME", "hub"),
            ("XDG_CACHE_HOME", "huggingface/hub"),
        ) if (value := os.getenv(key))]
        paths.append(("Default Hub cache", home / ".cache/huggingface/hub"))
    else:
        paths = [("Models", home / "Models"), ("LM Studio", home / ".lmstudio/models")]
        extra = os.getenv("NEURA_MODEL_DIRS", "").split(os.pathsep, 16)[:16]
        paths.extend((f"NEURA_MODEL_DIRS #{i}", Path(p)) for i, p in enumerate(extra, 1) if p)
    labels = {}
    for label, path in paths:
        with suppress(OSError, RuntimeError, ValueError):
            labels.setdefault(path.expanduser(), label)
    return labels


def _roots(*, hub: bool) -> list[Path]:
    roots = []
    for path in _locations(hub=hub):
        with suppress(OSError, RuntimeError, ValueError, InstallError):
            if (path.is_absolute() and path.parent != path and ".." not in path.parts
                    and not path.anchor.startswith(("\\\\", "//"))
                    and all(_check(p, directory=True) for p in (*reversed(path.parents), path))):
                roots.append(path)
    return roots


def hub_roots() -> list[Path]:
    """Include defaults too: the older assistant may have populated a different cache."""
    return _roots(hub=True)


def _folders() -> list[Path]:
    return _roots(hub=False)


def _stamp(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class _Item:
    path: Path
    file: File
    stamp: tuple
    absolute_link: bool

    def read(self, limit: int) -> bytes:
        with open(self.path, "rb", opener=download._opener) as source:
            # Windows can report creation time in lstat and change time in fstat.
            info = os.fstat(source.fileno())
            if info.st_nlink != 1 or _stamp(info)[:4] != self.stamp[:4]:
                raise ValueError
            return source.read(limit)

    def metadata(self, budget: _Budget) -> dict:
        if self.file.size > min(budget.metadata, download._METADATA):
            raise ValueError
        budget.metadata -= self.file.size
        return weights._object(self.read(self.file.size))


def _item(repo_dir: Path | None, directory: Path, name: str) -> _Item:
    path = directory / name
    digest = ""
    absolute_link = False
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        if repo_dir is None or info.st_nlink != 1:
            raise ValueError
        target = os.readlink(path)
        if os.name == "nt":
            target = target.removeprefix("\\\\?\\")
        digest = os.path.basename(target)
        blobs = repo_dir / "blobs"
        expected = blobs / digest
        # Never resolve arbitrary targets, even if their normalized spelling looks local.
        absolute_link = target == str(expected)
        if (not _BLOB.fullmatch(digest) or not (absolute_link or target == os.path.relpath(expected, path.parent))
                or not _check(blobs, directory=True)):
            raise ValueError
        path = expected
    if not _check(path):
        raise ValueError
    info = path.lstat()
    limit = _LIMIT if name.lower().endswith((".gguf", ".safetensors")) else weights._TEXT_LIMIT
    if not 0 < info.st_size <= limit:
        raise ValueError
    return _Item(path, File(name, info.st_size, digest), _stamp(info), absolute_link)


def _header(item: _Item) -> bool:
    data = item.read(24)
    if len(data) != 24:
        return False
    if item.file.name.lower().endswith(".gguf"):
        magic, version, tensors, keys = struct.unpack("<4sIQQ", data)
        return magic == b"GGUF" and version in (2, 3) and tensors > 0 and keys > 0 and item.file.size > 24
    size = int.from_bytes(data[:8], "little")
    return data[8:9] == b"{" and 2 <= size <= 100_000_000 and size + 8 < item.file.size


def _references(config, names: set[str]) -> None:
    if isinstance(config, dict):
        for key, value in config.items():
            if key == "auto_map" and value:
                raise ValueError
            if key.endswith(("_file", "_files", "_path", "_dir")) and key != "_name_or_path" and value:
                for name in value if isinstance(value, list) else [value]:
                    if not isinstance(name, str) or name not in names:
                        raise ValueError
            _references(value, names)
    elif isinstance(config, list):
        for value in config:
            _references(value, names)


def _slug(value: str) -> str:
    return re.sub("[^a-z0-9]+", "-", value.lower()).strip("-")[:58].rstrip("-") or "model"


def _valid_repo(repo: str) -> bool:
    return bool(_REPO.fullmatch(repo) and ".." not in repo and "--" not in repo and not repo.lower().endswith(".git"))


@dataclass
class _Model:
    root: Path
    directory: Path
    repo: str
    items: dict[str, _Item]
    safe: bool
    removable: bool

    def entry(self, engine: str, names: list[str], reason: str = "", *, quant: str = "",
              projector: str = "", vision: bool = False) -> Entry:
        hub = bool(self.repo)
        repo_dir = self.directory.parent.parent if hub else self.directory
        first = names[0] if engine == "llama" else ""
        repo = self.repo
        if not hub:
            relative = self.directory.relative_to(self.root).parts
            inferred = "/".join(relative[-2:])
            label = self.directory.name if relative else Path(first).stem or "model"
            repo = inferred if _valid_repo(inferred) else "local/" + _slug(label)
        selected = [self.items[name] for name in names]
        size = sum(item.file.size for item in selected)
        fingerprint = hashlib.sha256(os.fsencode(self.directory))
        for item in selected:
            fingerprint.update(repr((item.file, item.stamp)).encode())
        revision = self.directory.name if hub else fingerprint.hexdigest()[:40]
        fingerprint.update(repr((engine, quant, projector, vision)).encode())
        key = fingerprint.hexdigest()[:32]
        preset = _PRESET.get(repo.lower(), "custom")
        alias = _slug(repo.split("/")[1])
        if alias in _PRESETS:
            alias = "local-" + alias
        settings = dict(mode="managed", engine=engine, preset=preset, alias=alias, model=repo, revision=revision,
                        model_file=first, quant=quant if first else "", projector=projector or "auto",
                        vision=vision, weights_id=key)
        if size > _LIMIT or not names:
            reason = _INCOMPLETE
        if not self.safe:
            reason = _UNSAFE
        try:
            Config().updated(settings)
        except ProviderError:
            reason = _UNSAFE
        row = dict(id=key, source="huggingface" if hub else "folder", repo=repo, revision=revision,
                   engine=engine, quant=quant, files=names, bytes=size, complete=not reason, usable=not reason,
                   reason=reason, removable=self.removable and reason != _UNSAFE, projector=projector, settings=settings)
        return Entry(row, self.root, repo_dir, self.directory / first, self.directory / names[-1] if projector else None)

    def python(self, budget: _Budget) -> Entry:
        engine = "mlx" if "mlx" in (self.repo or self.directory.name).lower() else "vllm"
        quant = ""
        names = sorted(name for name in self.items if _python_file(name))
        try:
            if "config.json" not in names:
                raise ValueError
            config = self.items["config.json"].metadata(budget)
            quantization = config.get("quantization")
            bits = quantization.get("bits") if isinstance(quantization, dict) else None
            if type(bits) is int and bits in (2, 3, 4, 5, 6, 8):
                engine, quant = "mlx", f"{bits}bit"
            selected = weights._python(self.items, engine)
            # MLX and vLLM open the directory themselves. No flattening or filtering on their behalf.
            if set(self.items) - _DOCS != set(selected) or any("/" in name for name in selected):
                return self.entry(engine, names, _UNSAFE, quant=quant)
            names = selected
            allowed = set(names)
            tensors = {name for name in names if name.endswith(".safetensors")}
            for name in names:
                item = self.items[name]
                if name in tensors and not _header(item):
                    raise ValueError
                if name == _INDEX:
                    mapping = item.metadata(budget)["weight_map"]
                    if not isinstance(mapping, dict) or set(mapping.values()) != tensors:
                        raise ValueError
                if name == "tokenizer.json" and not item.read(64).lstrip().startswith(b"{"):
                    raise ValueError
                if name in weights._CONFIG or name == "tokenizer_config.json":
                    data = config if name == "config.json" else item.metadata(budget)
                    try:
                        _references(data, allowed)
                    except ValueError:
                        return self.entry(engine, names, _UNSAFE, quant=quant)
        except _INVALID:
            return self.entry(engine, names, _INCOMPLETE, quant=quant)
        return self.entry(engine, names, quant=quant)

    def rows(self, budget: _Budget):
        if any(n == _INDEX or n.endswith(".safetensors") and _python_file(n) for n in self.items):
            yield self.python(budget)
        groups = {}
        for name in self.items:
            if not _gguf_path(name) or any(weights._DRAFT.search(part) for part in name.split("/")):
                continue
            stem = name[:-5]
            split = weights._SHARD.fullmatch(stem)
            if split:
                stem = split[1]
            elif "-of-" in stem.lower():
                continue
            groups.setdefault(stem, []).append(name)
        for stem, names in groups.items():
            folder, _, base = stem.lower().rpartition("/")
            match = _QUANT.search(base)
            quant = match[1].upper() if match else "unknown"
            if match:
                base = base[:match.start()]
            precision = ""
            reason = ""
            try:
                weights._ordered(names)
                for prefix in ("", folder + "/") if folder else ("",):
                    choices = {n[len(prefix):]: n for n in self.items if n.lower().startswith(prefix)}
                    with suppress(WeightError):
                        projector, precision = weights._projector(choices, base, "auto")
                        names.append(choices[projector])
                        break
                if not all(_header(self.items[name]) for name in names):
                    raise ValueError
            except _INVALID:
                reason = _INCOMPLETE
            yield self.entry("llama", names, reason, quant=quant, projector=precision, vision=bool(precision))


def _python_file(name: str) -> bool:
    return (name in weights._CONFIG or name in weights._TOKENIZER or name == _INDEX
            or bool(re.fullmatch(r"(?:model(?:-[0-9]{5}-of-[0-9]{5})?|gptq_model-[0-9]+bit-[0-9]+g)\.safetensors", name)))


def _inspect(budget: _Budget, root: Path, directory: Path, repo: str = "") -> tuple[_Model, list[Path]]:
    children = budget.children(directory, 1024)
    files = []
    folders = []
    safe = True
    for path in children:
        if stat.S_ISDIR(path.lstat().st_mode):
            if not _check(path, directory=True):
                raise ValueError
            if repo and weights._safe_name(path.name):
                files.extend(budget.children(path))
            else:
                folders.append(path)
        else:
            files.append(path)
    items = {}
    seen = set()
    for path in files:
        name = path.relative_to(directory).as_posix()
        if not weights._safe_name(name) or name.lower() in seen:
            safe = False
            continue
        seen.add(name.lower())
        try:
            items[name] = _item(directory.parent.parent if repo else None, directory, name)
        except _INVALID:
            safe = False
    if folders and any(name.endswith(".safetensors") for name in items):
        safe = False
    # Absolute links would point at the old location if the repository moved.
    removable = bool(repo and safe and not folders and all(
        not item.absolute_link and (name in _DOCS - {".DS_Store", ".gitignore"} or _python_file(name) or _gguf_path(name))
        for name, item in items.items()))
    return _Model(root, directory, repo, items, safe, removable), folders


def _scan(budget: _Budget, root: Path, directory: Path, depth: int = 0):
    model, folders = _inspect(budget, root, directory)
    yield from model.rows(budget)
    if depth < 3:
        for folder in folders:
            if not folder.name.startswith(".") and weights._safe_name(folder.name):
                with suppress(*_INVALID):
                    yield from _scan(budget, root, folder, depth + 1)


def _cache_metadata(budget: _Budget, path: Path) -> bool:
    if path.name == "snapshots":
        return True
    if path.name == ".no_exist":
        for revision in budget.children(path, 64):
            if not _REVISION.fullmatch(revision.name):
                return False
            for marker in budget.children(revision):
                if not weights._safe_name(marker.name) or not _check(marker) or marker.lstat().st_size:
                    return False
        return True
    if path.name not in ("blobs", "refs"):
        return False
    for item in budget.children(path, 2048):
        if not _check(item):
            return False
        if path.name == "blobs":
            if not _BLOB.fullmatch(item.name):
                return False
        elif not weights._safe_name(item.name) or item.lstat().st_size > 42:
            return False
        else:
            with open(item, "rb", opener=download._opener) as source:
                if not re.fullmatch(rb"[0-9a-f]{40}\r?\n?", source.read(43)):
                    return False
    return True


def _repository(budget: _Budget, root: Path, directory: Path):
    repo = directory.name.removeprefix("models--").replace("--", "/")
    if not directory.name.startswith("models--") or not _valid_repo(repo):
        return
    children = budget.children(directory, 16)
    try:
        removable = not Path.home().is_relative_to(root) and all(_cache_metadata(budget, p) for p in children)
    except _INVALID:
        removable = False
    entries = []
    for snapshot in budget.children(directory / "snapshots", 64):
        if not _REVISION.fullmatch(snapshot.name):
            removable = False
            continue
        try:
            model, _ = _inspect(budget, root, snapshot, repo)
            rows = list(islice(model.rows(budget), weights._MAX_SELECTIONS + 1))
            removable &= model.removable and all(entry.row["removable"] for entry in rows)
            entries.extend(rows)
        except _INVALID:
            removable = False
    for entry in entries:
        entry.row["removable"] = removable
        yield entry


def _discover():
    budget = _Budget()
    for root in hub_roots():
        with suppress(*_INVALID):
            for directory in budget.children(root, 2048):
                with suppress(*_INVALID):
                    yield from _repository(budget, root, directory)
    for root in _folders():
        with suppress(*_INVALID):
            yield from _scan(budget, root, root)


def _entries():
    locations = {"huggingface": _locations(hub=True), "folder": _locations(hub=False)}
    seen = set()
    remaining = 8192
    for entry in _discover():
        key = entry.row["id"]
        if key not in seen:
            seen.add(key)
            remaining -= len(entry.row["files"])
            if remaining < 0 or len(seen) > weights._MAX_SELECTIONS:
                return
            labels = locations[entry.row["source"]]
            entry.row["location"] = labels.get(entry.root, "Model folder " + key[:8])
            yield entry


def inventory() -> list[dict]:
    """A usable layout can be selected. Only the runtime's smoke test proves it loads."""
    return [entry.row for entry in _entries()]


def resolve(id: str) -> Entry:
    if isinstance(id, str) and re.fullmatch("[0-9a-f]{32}", id):
        for entry in _entries():
            if entry.row["id"] == id:
                return entry
    raise WeightError("local_disk", _STALE)


def matches(config: Config, row: dict) -> bool:
    settings = row.get("settings")
    engine = config.engine
    try:
        return (row.get("source") in ("folder", "huggingface") and row.get("usable") is True
                and row.get("complete") is True and config.mode == "managed" and engine == row.get("engine")
                and bool(config.weights_id) and config.weights_id == row.get("id")
                and config.revision == row.get("revision") and config.resolve(engine) == row.get("repo")
                and (engine != "llama" or config.llama_quant == row.get("quant"))
                and (config.projector if config.vision and engine == "llama" else "") == row.get("projector", "")
                and isinstance(settings, dict) and {"engine", "revision", "weights_id", "model_file", "vision"} <= settings.keys()
                and all(key in vars(config) and vars(config)[key] == value for key, value in settings.items()))
    except ProviderError:
        return False


def _prepare(stop, config: Config, engine: str) -> weights.Weights:
    entry = resolve(config.weights_id)
    row = entry.row
    if not matches(config, row) or engine != row["engine"]:
        raise WeightError("local_format", _STALE)
    hub = entry.repo_dir if row["source"] == "huggingface" else None
    directory = hub / "snapshots" / row["revision"] if hub else entry.repo_dir
    for name in row["files"]:
        if stop.is_set():
            raise asyncio.CancelledError
        item = _item(hub, directory, name)
        if item.file.digest and not download._verify(stop, item.path, item.file):
            raise WeightError("local_disk", "Local model checksum verification failed.")
    if not matches(config, resolve(config.weights_id).row):
        raise WeightError("local_disk", _STALE)
    return weights.Weights(entry.model, entry.projector, row["revision"], tuple(row["files"]))


async def prepare(config: Config, engine: str, *, progress: Callable[[str], None] = lambda _: None) -> weights.Weights:
    """Revalidate the exact existing selection. Never fall back to downloading it."""
    progress("Checking local model files and available checksums offline")
    try:
        return await asyncio.wait_for(_blocking(_prepare, config, engine), config.download_timeout)
    except WeightError:
        raise
    except asyncio.TimeoutError:
        raise WeightError("local_disk", "Offline model verification timed out.") from None
    except _INVALID:
        raise WeightError("local_disk", _STALE) from None
