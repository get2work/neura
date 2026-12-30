"""Offline Hub fixtures; no models, runtime installations, or external requests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import traceback
from dataclasses import replace
from types import SimpleNamespace

import aiohttp
import pytest

from qwen_proxy.local import download, weights as snapshots
from qwen_proxy.local.config import Config
from qwen_proxy.local.weights import WeightError, cached, prepare

_SHA = "a" * 40
_MUSE = "Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf"
_CUSTOM = "Small.Q4_K_M.gguf"
_CDN = "https://cas-bridge.xethub.hf.co/xet-bridge-us/file?Signature=SECRET%2Fabc"


class Response:
    def __init__(self, body=b"", status=200, headers=None, *, error=None, stall=None):
        self.content = self
        self.body, self.status, self.headers = body, status, headers or {}
        self.error, self.stall = error, stall

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        if self.body:
            yield self.body
        if self.error:
            raise self.error
        if self.stall:
            self.stall.set()
            await asyncio.Future()


class Hub:
    def __init__(self, root):
        self.root = root
        self.config = Config(mode="managed", preset="custom", model="owner/Small")
        self.rows, self.requests, self.progress = [], [], []
        self.files, self.replies = {}, {}
        self.sha = _SHA

    def add(self, name, data=b"GGUF-data", *, git=False):
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        self.files[name] = data
        row = dict(rfilename=name, size=len(data))
        if git:
            row["blobId"] = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        else:
            row["lfs"] = dict(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        self.rows.append(row)
        return row

    def __call__(self, **options):
        assert not options["trust_env"] and not options["auto_decompress"]
        assert options["headers"] == {"Accept-Encoding": "identity"}
        assert isinstance(options["cookie_jar"], aiohttp.DummyCookieJar)
        assert options["timeout"].sock_read and options["timeout"].sock_connect
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, *, headers, allow_redirects):
        assert not allow_redirects
        url = str(url)
        base = "https://huggingface.co/"
        if url == base + "api/models/" + self.repo + "?blobs=true":
            name = "metadata"
        elif url == base + "api/models/" + self.repo + "/revision/" + self.config.revision + "?blobs=true":
            name = "revision"
        elif url.startswith(base + self.repo + "/resolve/" + self.sha + "/"):
            name = url.split(self.sha + "/")[1]
        elif url in self.replies:
            name = url
        else:
            pytest.fail("unexpected URL: " + url)
        self.requests.append((name, headers))
        if self.replies.get(name):
            return self.replies[name].pop(0)
        if name in ("metadata", "revision"):
            return Response(json.dumps(dict(id=self.repo, sha=self.sha, siblings=self.rows)).encode())
        return Response(self.files[name])

    async def run(self, engine="llama"):
        self.repo = self.config.resolve(engine)
        return await prepare(self.config, engine, self.root, progress=self.progress.append)

    async def fails(self, code, engine="llama"):
        with pytest.raises(WeightError) as caught:
            await self.run(engine)
        assert caught.value.code == code
        trace = "".join(traceback.format_exception(caught.value))
        assert "SECRET" not in trace and "SECRET" not in str(self.progress)
        assert str(self.root) not in str(caught.value)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    fake = Hub(tmp_path / "engine")
    monkeypatch.setattr(download.aiohttp, "ClientSession", fake)
    monkeypatch.setattr(download, "_BACKOFF", (0, 0))
    return fake


async def test_muse_vision_pin_and_cache(hub):
    hub.config = Config(mode="managed", vision=True)
    projector = "mmproj-Muse-Glimmer-1.5-30B-BF16.gguf"
    for name in (_MUSE, projector, "mmproj-Muse-Glimmer-1.5-30B-Q4_K_M.gguf", "dflash-" + _MUSE,
                 "mmproj-Other-BF16.gguf", "Muse-Glimmer-1.5-30B-Q8_0.gguf"):
        hub.add(name)
    weights = await hub.run()
    assert weights.model.is_absolute() and weights.model.name == _MUSE
    assert weights.projector.is_absolute() and weights.projector.name == projector
    assert [key for key, _ in hub.requests] == ["metadata", _MUSE, projector]
    assert any("18 of 18 bytes" in p for p in hub.progress)
    hub.requests.clear()
    hub.sha = "b" * 40
    hub.config = replace(hub.config, auto_update=True)
    assert await hub.run() == weights
    hub.config = replace(hub.config, vision=False)
    text = await hub.run()
    assert text.model == weights.model and text.projector is None and not hub.requests
    weights.model.write_bytes(b"bad-data!")
    await hub.fails("local_disk")
    assert not hub.requests


@pytest.mark.parametrize("preset,base,subdir,projector", [
    ("qwen4-35b-uncensored", "Qwen4-35B-A3B-Uncensored", False, "mmproj-Qwen4-35B-A3B-BF16.gguf"),
    ("qwen4-35b-a3b", "Qwen4-35B-A3B", True, "mmproj-BF16.gguf"),
    ("nemochonk-nano-95b", "NemoChonk-Nano-95B-A7B-Preview", True, "mmproj-BF16.gguf"),
])
async def test_only_ordered_main_shards(hub, preset, base, subdir, projector):
    hub.config = Config(mode="managed", preset=preset, vision=True)
    quant = hub.config.llama_quant
    prefix = quant + "/" if subdir else ""
    names = [f"{base}-{quant}-{i:05d}-of-00002.gguf" for i in (1, 2)]
    for name in (prefix + names[1], "recompute-20261205/gguf/" + base + "-" + quant + ".gguf",
                 prefix + names[0], "MTP/" + names[0], "mtp-" + names[1], projector, "mmproj-F16.gguf"):
        hub.add(name)
    weights = await hub.run()
    assert weights.model.name == names[0] and weights.projector.name == projector
    assert sorted(p.name for p in weights.model.parent.iterdir()) == names
    assert [key for key, _ in hub.requests] == ["metadata", prefix + names[0], prefix + names[1], projector]


@pytest.mark.parametrize("engine", ["mlx", "vllm"])
async def test_python_snapshot(hub, engine):
    hub.config = Config(mode="managed", preset="qwen4-35b-a3b", vision=True)
    compat = "tokenizer-compat/" if engine == "vllm" else ""
    if compat:
        hub.add("tokenizer_config.json", {"auto_map": {"unsafe": "tokenization.Class"}}, git=True)
    hub.add("config.json", {"model_type": "qwen4_moe"}, git=True)
    hub.add(compat + "tokenizer.json", {}, git=True)
    hub.add(compat + "tokenizer_config.json", {}, git=True)
    hub.add(compat + "chat_template.jinja", b"hello", git=True)
    hub.add("preprocessor_config.json", {}, git=True)
    tensors = [f"model-{i:05d}-of-00002.safetensors" for i in (1, 2)]
    hub.add("model.safetensors.index.json", {"weight_map": dict(enumerate(tensors))}, git=True)
    for name in (*reversed(tensors), "a.py", "pytorch_model.bin", "model.pt", "evil.pkl", "adapter_model.safetensors",
                 "draft/model.safetensors", "config.patch", "tokenization_qwen4.py", "tiktoken.model"):
        hub.add(name)
    weights = await hub.run(engine)
    assert weights.model.is_dir() and weights.model.is_absolute() and weights.projector is None
    assert sorted(p.name for p in weights.model.iterdir()) == sorted([
        *tensors, "config.json", "tokenizer.json", "tokenizer_config.json", "chat_template.jinja",
        "model.safetensors.index.json", "preprocessor_config.json",
    ])
    assert json.loads((weights.model / "tokenizer_config.json").read_bytes()) == {}
    assert [name for name, _ in hub.requests[-2:]] == tensors
    hub.requests.clear()
    assert cached(hub.config, engine, hub.root)
    assert await hub.run(engine) == weights and not hub.requests
    (weights.model / "extra.py").touch()
    assert not cached(hub.config, engine, hub.root)
    await hub.fails("local_disk", engine)


@pytest.mark.parametrize("mode,code", [("git", "local_download"), ("index", "local_format"), ("custom", "local_architecture")])
async def test_invalid_config_before_weights(hub, mode, code):
    row = hub.add("config.json", {"auto_map": {"model": "code.Model"}} if mode == "custom" else {}, git=True)
    if mode == "git":
        row["blobId"] = "f" * 40
    hub.add("tokenizer.json", {}, git=True)
    hub.add("model.safetensors.index.json", {"weight_map": {"x": "../model.safetensors"}}, git=True)
    hub.add("model.safetensors")
    await hub.fails(code, "mlx")
    assert "model.safetensors" not in dict(hub.requests)


@pytest.mark.parametrize("names", [
    ["../" + _CUSTOM], ["C:\\" + _CUSTOM], ["nul.gguf"], ["/x"], ["a%2Fb"], ["x:stream"], ["bad./z"],
    [_CUSTOM, _CUSTOM.lower()], ["draft-" + _CUSTOM, "dflash-" + _CUSTOM, "mtp-" + _CUSTOM],
    ["Small-UD-Q4_K_M.gguf", "Small-AD-Q4_K_M.gguf"], ["a-Q4_K_M-00002-of-00002.gguf"],
    ["a-Q4_K_M-00001-of-00002.gguf", "b-Q4_K_M-00002-of-00002.gguf"],
    ["a-Q4_K_M-00001-of-00002.gguf", "a-Q4_K_M-00002-of-00003.gguf"], [_CUSTOM, "Other.Q4_K_M.gguf"],
])
async def test_malformed_names_ambiguous_or_incomplete(hub, names):
    for name in names:
        hub.add(name)
    await hub.fails("local_format")
    assert hub.requests == [("metadata", {})]


@pytest.mark.parametrize("mode", ["revision", "size", "sha", "git", "duplicate"])
async def test_bad_manifest(hub, mode):
    row = hub.add(_CUSTOM, git=mode == "git")
    if mode == "revision":
        hub.sha = "main"
    elif mode == "size":
        row["size"] += 1
    elif mode == "sha":
        row["lfs"]["sha256"] = "bad"
    elif mode == "duplicate":
        hub.replies["metadata"] = [Response(b'{"sha":1,"sha":2}')]
    await hub.fails("local_format")
    assert hub.requests == [("metadata", {})]


async def test_missing_vision_projector(hub):
    hub.config = replace(hub.config, vision=True)
    hub.add(_CUSTOM)
    hub.add("mmproj-Other-BF16.gguf")
    await hub.fails("local_architecture")
    assert hub.requests == [("metadata", {})]


@pytest.mark.parametrize("accepted", [True, False])
async def test_retry_stall_resume_through_cdn_or_range_ignored(hub, accepted):
    data = b"GGUF-data"
    hub.add(_CUSTOM, data)
    hub.replies[_CUSTOM] = [Response(data[:4], error=asyncio.TimeoutError("SECRET")),
                            Response(status=302, headers={"Location": _CDN})]
    hub.replies[_CDN] = [Response(data[4:], 206, {"Content-Range": "bytes 4-8/9"}) if accepted else Response(data)]
    weights = await hub.run()
    assert weights.model.read_bytes() == data and not list(hub.root.rglob("*.part"))
    assert hub.requests[-2:] == [(_CUSTOM, {"Range": "bytes=4-"}), (_CDN, {"Range": "bytes=4-"})]
    assert "SECRET" not in str(hub.progress)


async def test_retry_count_bounded(hub):
    hub.add(_CUSTOM)
    hub.replies[_CUSTOM] = [Response(status=503), Response(error=aiohttp.ClientPayloadError("SECRET")),
                            Response(error=aiohttp.ServerTimeoutError("SECRET"))]
    await hub.fails("local_download")
    assert len(hub.requests) == 1 + 3


@pytest.mark.parametrize("target", ["http://cdn-lfs.hf.co/x", "https://evil.hf.co/x", "https://huggingface.co.evil/x",
                                    "https://user@cdn-lfs.hf.co/x", "https://127.0.0.1/", "//evil.example/"])
async def test_redirect_refused(hub, target):
    hub.add(_CUSTOM)
    hub.replies[_CUSTOM] = [Response(status=302, headers={"Location": target})]
    await hub.fails("local_download")
    assert len(hub.requests) == 2


async def test_small_file_redirect(hub):
    hub.add(_CUSTOM)
    relative = f"/api/resolve-cache/models/owner/Small/{_SHA}/{_CUSTOM}?etag=1"
    hub.replies[_CUSTOM] = [Response(status=307, headers={"Location": relative})]
    hub.replies["https://huggingface.co" + relative] = [Response(hub.files[_CUSTOM])]
    await hub.run()


async def test_cancel_restart_bad_range_then_resume(hub):
    hub.add(_CUSTOM)
    stalled = asyncio.Event()
    hub.replies[_CUSTOM] = [Response(b"GGUF", stall=stalled), Response(b"-data", 206, {"Content-Range": "bytes 3-8/9"}),
                            Response(b"-data", 206, {"Content-Range": "bytes 4-8/9"})]
    task = asyncio.create_task(hub.run())
    await asyncio.wait_for(stalled.wait(), 60)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    part, = hub.root.rglob("*.part")
    assert part.read_bytes() == b"GGUF" and not list(hub.root.rglob("*.gguf"))
    await hub.fails("local_download")
    assert part.read_bytes() == b"GGUF"
    weights = await hub.run()
    assert weights.model.read_bytes() == b"GGUF-data" and not part.exists()
    assert hub.requests[-1] == (_CUSTOM, {"Range": "bytes=4-"})


async def test_hash_off_loop_and_cancellation_waits_for_worker(hub, monkeypatch):
    hub.add(_CUSTOM)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    done = threading.Event()
    main = threading.get_ident()

    def verify(stop, path, item):
        assert threading.get_ident() != main
        loop.call_soon_threadsafe(entered.set)
        assert stop.wait(60)
        done.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(download, "_verify", verify)
    task = asyncio.create_task(hub.run())
    await asyncio.wait_for(entered.wait(), 60)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done.is_set() and not list(hub.root.rglob("*.gguf"))


async def test_download_timeout(hub):
    hub.add(_CUSTOM)
    hub.config = SimpleNamespace(**{**vars(hub.config), "resolve": hub.config.resolve,
                                    "llama_quant": "Q4_K_M", "download_timeout": 0.05})
    hub.replies["metadata"] = [Response(stall=asyncio.Event())]
    await hub.fails("local_download")


async def test_bad_checksum_does_not_replace_working_snapshot(hub):
    hub.add(_CUSTOM)
    weights = await hub.run()
    hub.config = replace(hub.config, quant="Q8_0")
    name = "Small.Q8_0.gguf"
    hub.add(name)
    hub.replies[name] = [Response(b"wrongdata")]
    await hub.fails("local_download")
    assert weights.model.read_bytes() == b"GGUF-data"
    assert not list(hub.root.rglob("*.part")) and not list(hub.root.rglob(name))
    assert (await hub.run()).model.read_bytes() == b"GGUF-data"


async def test_low_disk_before_transfer(hub, monkeypatch):
    hub.add(_CUSTOM)
    monkeypatch.setattr(download.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    await hub.fails("local_disk")
    assert hub.requests == [("metadata", {})]


async def test_hardlinked_partial_is_not_appended(hub):
    hub.add(_CUSTOM)
    hub.replies[_CUSTOM] = [Response(b"GGUF"), Response(status=403)]
    await hub.fails("local_download")
    part, = hub.root.rglob("*.part")
    target = hub.root / "other"
    os.link(part, target)
    await hub.fails("local_disk")
    assert target.read_bytes() == b"GGUF"


async def test_linked_cache_folder(hub):
    hub.add(_CUSTOM)
    hub.root.mkdir()
    other = hub.root / "other"
    other.mkdir()
    try:
        (hub.root / "weights").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symbolic links is unavailable")
    assert not cached(hub.config, "llama", hub.root)
    await hub.fails("local_disk")
    assert not list(other.iterdir()) and not hub.requests


async def test_planner_check_is_read_only_and_matches_selected_revision_and_projector(hub, monkeypatch):
    hub.add(_CUSTOM)
    hub.add("mmproj-F16.gguf")
    assert not cached(hub.config, "llama", hub.root)
    assert not hub.root.exists() and not hub.requests
    text = await hub.run()
    assert cached(hub.config, "llama", hub.root)
    assert not cached(replace(hub.config, quant="Q8_0"), "llama", hub.root)
    assert not cached(replace(hub.config, model="other/Small"), "llama", hub.root)
    hub.config = replace(hub.config, vision=True)
    assert not cached(hub.config, "llama", hub.root)
    hub.requests.clear()
    weights = await hub.run()
    assert weights.model == text.model and hub.requests == [("mmproj-F16.gguf", {})]
    hub.requests.clear()
    monkeypatch.setattr(download, "_verify", lambda *args: pytest.fail("hash during planning"))
    assert cached(hub.config, "llama", hub.root)
    weights.projector.write_bytes(b"short")
    assert not cached(hub.config, "llama", hub.root)
    config = replace(hub.config, vision=False)
    weights.model.write_bytes(b"bad-data!")  # same size: only prepare will catch this
    assert cached(config, "llama", hub.root)
    pin, = (hub.root / "weights").glob("*.json")
    pin.write_bytes(pin.read_bytes().replace(_SHA.encode(), b"f" * 40))
    before = set(hub.root.rglob("*"))
    assert not cached(config, "llama", hub.root)
    assert set(hub.root.rglob("*")) == before and not hub.requests
    pin.write_bytes(b"{invalid")
    assert not cached(config, "llama", hub.root)
    await hub.fails("local_format")
    assert not hub.requests


async def test_explicit_range_refusal_restarts_once(hub):
    hub.add(_CUSTOM)
    hub.replies[_CUSTOM] = [Response(b"GGUF"), Response(status=416)]
    weights = await hub.run()
    assert hub.requests[-2:] == [(_CUSTOM, {"Range": "bytes=4-"}), (_CUSTOM, {})]
    assert weights.model.read_bytes() == b"GGUF-data"


@pytest.mark.parametrize("reply", [Response(b"too many bytes"), Response(b"GGUF-data", headers={"Content-Length": "10"}),
                                   Response(b"GGUF-data", headers={"Content-Encoding": "gzip"})])
async def test_unexpected_sizes_and_encoding(hub, reply):
    hub.add(_CUSTOM)
    hub.replies[_CUSTOM] = [reply]
    await hub.fails("local_download")
    assert not list(hub.root.rglob("*.gguf")) and not cached(hub.config, "llama", hub.root)


async def test_metadata_cap(hub, monkeypatch):
    hub.add(_CUSTOM)
    monkeypatch.setattr(download, "_METADATA", 32)
    await hub.fails("local_format")
    assert hub.requests == [("metadata", {})]


async def test_select_exact_first_shard_and_isolate_identical_basenames(hub):
    shards = [f"Small.Q4_K_M-{i:05d}-of-00002.gguf" for i in (1, 2)]
    hub.add(_CUSTOM)
    for folder in ("new", "old"):
        for shard in reversed(shards):
            hub.add(folder + "/" + shard, folder.encode())
    hub.config = replace(hub.config, model_file="new/" + shards[0])
    first = await hub.run()
    assert first.files == tuple("new/" + name for name in shards)
    assert [key for key, _ in hub.requests] == ["metadata", *first.files]
    assert first.model.read_bytes() == b"new"
    for name in ("old/" + shards[0], "new/" + shards[1], "new/" + shards[0].lower(), "", "missing/" + shards[0]):
        assert not cached(replace(hub.config, model_file=name), "llama", hub.root)
    hub.requests.clear()
    hub.config = replace(hub.config, model_file="old/" + shards[0])
    other = await hub.run()
    assert other.model != first.model and other.model.read_bytes() == b"old"
    assert [key for key, _ in hub.requests] == list(other.files)
    hub.config = replace(hub.config, model_file=first.files[0])
    hub.requests.clear()
    assert await hub.run() == first and not hub.requests


@pytest.mark.parametrize("name", ["Small.Q8_0.gguf", "Small-UD-Q4_K_M.gguf", "mmproj-Q4_K_M.gguf",
                                   "draft/" + _CUSTOM, "mtp-" + _CUSTOM, "Small.Q4_K_M-00002-of-00002.gguf",
                                   "Small.Q4_K_M-00001-of-00003.gguf", _CUSTOM.lower(), "absent-Q4_K_M.gguf"])
async def test_exact_file_must_be_complete_main_and_match_quant(hub, name):
    hub.add(_CUSTOM)
    if name not in (_CUSTOM.lower(), "absent-Q4_K_M.gguf"):
        hub.add(name)
    hub.config = replace(hub.config, model_file=name)
    await hub.fails("local_format")
    assert not cached(hub.config, "llama", hub.root)
    assert all(key == "metadata" for key, _ in hub.requests)


async def test_projector_precision_independent_of_model_and_no_fallback(hub):
    hub.add(_CUSTOM)
    bf16, f16 = "mmproj-BF16.gguf", "mmproj-Small-F16.gguf"
    for name in (bf16, f16, "mmproj.gguf", "mmproj-Other-Q8_0.gguf"):
        hub.add(name)
    hub.config = replace(hub.config, vision=True)
    auto = await hub.run()
    assert auto.files == (_CUSTOM, bf16)
    assert cached(replace(hub.config, projector="bf16", model_file=_CUSTOM), "llama", hub.root)
    hub.requests.clear()
    hub.config = replace(hub.config, projector="q8_0")
    assert not cached(hub.config, "llama", hub.root)
    await hub.fails("local_architecture")
    hub.config = replace(hub.config, projector="f16")
    assert not cached(hub.config, "llama", hub.root)
    selected = await hub.run()
    assert selected.model == auto.model and selected.projector.name == f16
    assert hub.requests == [(f16, {})]
    hub.config = replace(hub.config, projector="auto")
    assert await hub.run() == auto and hub.requests == [(f16, {})]


async def test_exact_revision_verified_and_reused_offline(hub):
    hub.add(_CUSTOM)
    first = await hub.run()
    assert first.revision == _SHA
    hub.requests.clear()
    hub.config = replace(hub.config, revision=_SHA)
    assert cached(hub.config, "llama", hub.root)
    assert await hub.run() == first and not hub.requests
    new = "b" * 40
    hub.config = replace(hub.config, revision=new)
    assert not cached(hub.config, "llama", hub.root)
    await hub.fails("local_format")
    assert hub.requests == [("revision", {})]
    hub.sha = new
    second = await hub.run()
    assert second.revision == new and second.model != first.model
    assert hub.requests[-2:] == [("revision", {}), (_CUSTOM, {})]
    assert any(new in msg and _CUSTOM in msg for msg in hub.progress)
    hub.requests.clear()
    hub.progress.clear()
    assert await hub.run() == second and not hub.requests
    assert any("offline" in msg.lower() for msg in hub.progress)
    hub.config = replace(hub.config, revision="")
    assert await hub.run() == first and not hub.requests


@pytest.mark.parametrize("engine,options", [
    ("llama", {"revision": "main"}), ("llama", {"model_file": "../" + _CUSTOM}),
    ("llama", {"projector": "f16"}), ("mlx", {"model_file": _CUSTOM}), ("vllm", {"quant": "Q8_0"}),
    ("vllm", {"projector": "bf16", "vision": True}), ("llama", {"projector": "auto1", "vision": True}),
])
async def test_reject_unsupported_selector_before_network(hub, engine, options):
    hub.config = replace(hub.config, **options)
    hub.repo = hub.config.model
    with pytest.raises(WeightError):
        await prepare(hub.config, engine, hub.root, progress=hub.progress.append)
    assert not cached(hub.config, engine, hub.root) and not hub.requests


@pytest.mark.parametrize("engine,variant", [("mlx", "4bit"), ("mlx", "6bit"), ("mlx", "8bit"),
                                            ("vllm", "AWQ"), ("vllm", "GPTQ"), ("vllm", "FP8"), ("vllm", "BF16")])
async def test_pinned_native_repository(hub, engine, variant):
    hub.root = hub.root.parent / engine
    hub.config = replace(hub.config, model="owner/Small-" + variant, revision=_SHA)
    hub.add("config.json", {"quantization": {"bits": int(variant[0])}} if engine == "mlx" else
            {"quantization_config": {"quant_method": variant.lower()}}, git=True)
    hub.add("tokenizer.json", {}, git=True)
    hub.add("model.safetensors")
    hub.add("quant.py")
    hub.add("pytorch_model.bin")
    result = await hub.run(engine)
    assert result.files == ("config.json", "tokenizer.json", "model.safetensors")
    assert result.revision == _SHA and [key for key, _ in hub.requests] == ["revision", *result.files]
    assert cached(hub.config, engine, hub.root)
    assert not cached(hub.config, "mlx" if engine == "vllm" else "vllm", hub.root)
    row, = snapshots.inventory(hub.root.parent)
    assert row["engine"] == engine and row["repo"] == hub.repo and row["files"] == list(result.files)
    assert row["complete"] and row["bytes"] == sum(len(hub.files[name]) for name in result.files)


async def test_inventory_safe_bounded_and_size_only(hub, monkeypatch):
    hub.root = hub.root.parent / "llama"
    assert snapshots.inventory(hub.root.parent) == [] and not hub.root.exists()
    hub.add(_CUSTOM)
    hub.add("mmproj-BF16.gguf")
    hub.add("mmproj-F16.gguf")
    hub.config = replace(hub.config, vision=True)
    first = await hub.run()
    hub.config = replace(hub.config, projector="f16")
    second = await hub.run()
    hub.requests.clear()
    monkeypatch.setattr(download, "_verify", lambda *args: pytest.fail("inventory must not hash"))
    first.model.write_bytes(b"bad-data!")
    second.projector.unlink()
    folder = hub.root / "weights"
    pin, = folder.glob("*.json")
    bad = pin.read_bytes().replace(_CUSTOM.encode(), b"../SECRET.gguf")
    (folder / ("f" * 32 + ".json")).write_bytes(bad)
    (folder / ("e" * 32 + ".json")).write_bytes(b"{")
    before = set(hub.root.rglob("*"))
    rows = sorted(snapshots.inventory(hub.root.parent), key=lambda row: row["projector"])
    assert rows == [dict(engine="llama", repo=hub.repo, revision=_SHA, files=list(result.files),
                         bytes=size, complete=complete, quant="Q4_K_M", projector=precision)
                    for result, size, complete, precision in [(first, 18, True, "bf16"), (second, 9, False, "f16")]]
    assert set(hub.root.rglob("*")) == before and not hub.requests
    pin.write_bytes(bad)
    assert snapshots.inventory(hub.root.parent) == []


async def test_offline_never_opens_http_or_repairs_missing_files(hub, monkeypatch):
    async def offline():
        return await prepare(hub.config, "llama", hub.root, progress=hub.progress.append, offline=True)

    with pytest.raises(WeightError):
        await offline()
    assert not hub.root.exists() and not hub.requests
    hub.add(_CUSTOM)
    result = await hub.run()
    monkeypatch.setattr(download.aiohttp, "ClientSession", lambda **kw: pytest.fail("offline HTTP session"))
    assert await offline() == result
    result.model.write_bytes(b"bad-data!")
    with pytest.raises(WeightError, match="verification"):
        await offline()
    result.model.unlink()
    with pytest.raises(WeightError):
        await offline()
    assert not result.model.exists()


@pytest.mark.parametrize("file,config", [
    ("image_processor_config.json", {"auto_map": {"AutoImageProcessor": "custom.Image"}}),
    ("config.json", {"text_config": {"auto_map": {"AutoConfig": "custom.Config"}}}),
])
async def test_reject_custom_code_in_nested_and_vision_configs(hub, file, config):
    hub.add("config.json", config if file == "config.json" else {}, git=True)
    if file != "config.json":
        hub.add(file, config, git=True)
    hub.add("tokenizer.json", {}, git=True)
    hub.add("custom.py")
    hub.add("model.safetensors")
    await hub.fails("local_architecture", "vllm")
    assert "model.safetensors" not in dict(hub.requests) and "custom.py" not in dict(hub.requests)


async def test_native_gptq_single_safetensors_filename(hub):
    hub.add("config.json", {"quantization_config": {"quant_method": "gptq"}}, git=True)
    hub.add("quantize_config.json", {"bits": 4}, git=True)
    hub.add("tokenizer.json", {}, git=True)
    hub.add("gptq_model-4bit-128g.safetensors")
    hub.add("gptq_model-4bit-128g.bin")
    hub.add("draft-gptq.safetensors")
    result = await hub.run("vllm")
    assert result.files == ("config.json", "quantize_config.json", "tokenizer.json", "gptq_model-4bit-128g.safetensors")
    hub.requests.clear()
    assert await prepare(hub.config, "vllm", hub.root, progress=hub.progress.append, offline=True) == result
    assert not hub.requests


async def test_reusing_explicit_then_default_pin_keeps_one_inventory_row(hub):
    hub.root = hub.root.parent / "llama"
    hub.config = replace(hub.config, revision=_SHA)
    hub.add(_CUSTOM)
    first = await hub.run()
    hub.requests.clear()
    hub.config = replace(hub.config, revision="")
    assert await hub.run() == first and hub.requests == [("metadata", {})]
    row, = snapshots.inventory(hub.root.parent)
    assert row["files"] == [_CUSTOM]
