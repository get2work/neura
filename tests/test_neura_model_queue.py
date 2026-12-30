"""Comparison queues with synthetic managed pins and existing local checkpoints only."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qwen_proxy.local import download, library, managed, model_queue, removal, weights
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import config_dir
from test_local_weights import Hub
from test_neura_library import gguf, mlx, snapshot

_BASE = Config(mode="managed", engine="llama", accelerator="cuda", concurrency=3, tuning={"kv_k": "q8_0"})
_REV = "a" * 40


@pytest.fixture(autouse=True)
def root(isolated_home, monkeypatch):
    for name in ("XDG_CACHE_HOME", "HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "NEURA_MODEL_DIRS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(download.aiohttp, "ClientSession", lambda **kw: pytest.fail("network"))
    return config_dir() / "local-inference"


async def _offline(config, monkeypatch):
    worker = managed.Managed()
    boot = AsyncMock()
    monkeypatch.setattr(worker, "_boot", boot)
    monkeypatch.setattr(managed.install, "offline", lambda *args: SimpleNamespace(previous=None))
    try:
        await worker.start(config, config.engine, accelerator=config.accelerator, offline=True, progress=lambda _: None)
        boot.assert_awaited_once()
        return boot.await_args.args[4]
    finally:
        await worker.stop()


async def test_mixed_order_explicit_and_automatic_pin_and_external_folder(root, isolated_home, monkeypatch):
    hub = Hub(root / "llama")
    hub.config = Config(mode="managed", preset="qwen4-35b-a3b", vision=True)
    names = [f"UD-Q4_K_M/Qwen4-UD-Q4_K_M-{i:05d}-of-00002.gguf" for i in (1, 2)]
    for name in (*names, "mmproj-BF16.gguf"):
        hub.add(name, gguf())
    with monkeypatch.context() as patch:
        patch.setattr(download.aiohttp, "ClientSession", hub)
        first = await hub.run()
        hub.sha = "b" * 40
        hub.config = replace(hub.config, revision=hub.sha)
        second = await hub.run()
    folder = isolated_home / "Models"
    folder.mkdir()
    file = folder / "Other-Q8_0.gguf"
    file.write_bytes(gguf())
    old, new = sorted(removal.managed_inventory(root), key=lambda r: r["revision"])
    external, = library.inventory()
    rows = [old, new, external]
    ids = [new["id"], external["id"], old["id"]]
    assert model_queue.resolve(_BASE, rows, []) == []
    later, other, earlier = model_queue.resolve(_BASE, rows, ids)
    assert [later, other, earlier] == [_BASE.updated(r["settings"]) for r in (new, external, old)]
    assert other.weights_id == external["id"] and not other.vision and other.quant == "Q8_0"
    assert (await _offline(other, monkeypatch)).model == file
    for selected, expected in ((earlier, first), (later, second)):
        assert selected.preset == "qwen4-35b-a3b" and selected.quant == "UD-Q4_K_M"
        assert not selected.weights_id and selected.vision and selected.projector == "bf16"
        assert selected.model_file == names[0] and selected.revision == expected.revision
        assert weights.cached(selected, "llama", hub.root)
        assert await _offline(selected, monkeypatch) == expected
    mismatch = dict(new, projector="f16", settings=dict(new["settings"], projector="f16"))
    with pytest.raises(ProviderError):
        model_queue.resolve(_BASE, [mismatch], [new["id"]])
    assert model_queue.resolve(earlier, rows, [new["id"]], remote=True) == [later]
    assert model_queue.resolve(other, rows, [old["id"]]) == [earlier]
    with pytest.raises(ProviderError):
        model_queue.resolve(_BASE, rows, ids, remote=True)
    second.model.unlink()
    with pytest.raises(ProviderError):
        model_queue.resolve(_BASE, removal.managed_inventory(root), [new["id"]])
    with pytest.raises(ProviderError, match="cached"):
        await _offline(later, monkeypatch)


@pytest.mark.parametrize("engine,accelerator", [("mlx", "metal"), ("vllm", "cuda")])
async def test_python_managed_and_hub_snapshot(root, isolated_home, monkeypatch, engine, accelerator):
    hub = Hub(root / engine)
    hub.config = Config(mode="managed", preset="qwen4-35b-a3b")
    hub.add("config.json", {}, git=True)
    hub.add("tokenizer-compat/tokenizer.json", {}, git=True)
    hub.add("model.safetensors", b"test")
    with monkeypatch.context() as patch:
        patch.setattr(download.aiohttp, "ClientSession", hub)
        expected = await hub.run(engine)
    directory = snapshot(isolated_home / ".cache/huggingface/hub", "example/Other")
    mlx(directory)
    if engine == "vllm":
        (directory / "config.json").write_bytes(b"{}")
    private, = removal.managed_inventory(root)
    external, = library.inventory()
    active = Config(mode="managed", engine=engine, accelerator=accelerator, vision=True, concurrency=2)
    rows = [external, private]
    ids = [private["id"], external["id"]]
    cached, local = model_queue.resolve(active, rows, ids)
    assert not cached.quant and not local.quant and not cached.vision and not local.vision
    assert external["quant"] == ("4bit" if engine == "mlx" else "")
    assert cached.preset == "qwen4-35b-a3b" and not cached.weights_id and cached.revision == _REV
    assert weights.cached(cached, engine, hub.root)
    assert await _offline(cached, monkeypatch) == expected
    assert library.matches(local, external) and (await _offline(local, monkeypatch)).model == directory
    for bad in (dict(private, quant="Q4_K_M"), dict(private, files=["model.gguf"]),
                dict(private, settings=dict(private["settings"], quant="Q4_K_M"))):
        with pytest.raises(ProviderError):
            model_queue.resolve(active, [bad], ids[:1])
    for invalid in (_BASE, replace(active, accelerator="cpu")):
        with pytest.raises(ProviderError):
            model_queue.resolve(invalid, rows, ids)
    with pytest.raises(ProviderError):
        model_queue.resolve(active, rows, ids[1:], remote=True)
    if engine == "mlx":
        with pytest.raises(ProviderError, match="quantize"):
            model_queue.resolve(replace(active, tuning={"kv_bits": 4}), rows, ids)


@pytest.fixture
def row():
    item = dict(engine="llama", source="managed", repo="owner/Small", revision=_REV, quant="Q4_K_M",
                files=["Small-Q4_K_M.gguf"], bytes=123, complete=True, usable=True, projector="")
    return dict(item, id=removal._id(item), settings=removal._settings(item))


def test_ids_are_opaque_and_bounded_and_resolution_is_atomic(row):
    key = row["id"]
    for ids in (None, 1, key, (key,), {"id": key}, [row["settings"]], [[key]], [False], [key, None],
                [key.upper()], [key + "\n"], ["x" * 32], [key[:-1]], [key, key], [c * 32 for c in "abcd"]):
        with pytest.raises(ProviderError) as error:
            model_queue.resolve(_BASE, [row], ids)
        assert error.value.http_status == 400
    for rows in ([], [row, dict(row, usable=False)], [None], [row] * 257):
        with pytest.raises(ProviderError):
            model_queue.resolve(_BASE, rows, [key])
    with pytest.raises(ProviderError):
        model_queue.resolve(_BASE, [row], [key, "e" * 32])


def test_no_aliases_of_active_or_repeated_weights(row):
    current = Config(mode="managed", engine="llama", accelerator="cuda", preset="custom", model="OWNER/small")
    second = dict(row, id="c" * 32, source="huggingface", settings=dict(row["settings"], weights_id="c" * 32))
    ids = [row["id"], second["id"]]
    rows = [row, second]
    for active in (current, _BASE.updated(row["settings"]), _BASE.updated(second["settings"])):
        for key in ids:
            with pytest.raises(ProviderError, match="different"):
                model_queue.resolve(active, rows, [key])
    with pytest.raises(ProviderError, match="different"):
        model_queue.resolve(_BASE, rows, ids)
    assert model_queue.resolve(replace(current, quant="Q8_0"), rows, ids[:1])[0].quant == "Q4_K_M"


def test_preserve_runtime_constraints_and_refuse_unresolved_or_remote_pins(row):
    runtime = replace(_BASE, runtime_id="d" * 32, gpu_layers=12, context=32768)
    ids = [row["id"]]
    selected, = model_queue.resolve(runtime, [row], ids)
    assert selected == runtime.updated(row["settings"])
    assert selected.runtime_id == runtime.runtime_id and selected.tuning == {"kv_k": "q8_0"}
    for pin in (runtime, replace(_BASE, weights_id="c" * 32)):
        for queue in (ids, []):
            with pytest.raises(ProviderError):
                model_queue.resolve(pin, [row], queue, remote=True)
    for change in (dict(engine="auto"), dict(accelerator="auto"), dict(mode="external"), dict(mode="off"),
                   dict(memory_override=True), dict(gpu_layers=0)):
        with pytest.raises(ProviderError):
            model_queue.resolve(replace(_BASE, **change), [row], ids)


def test_reject_inconsistent_or_untrusted_data(row):
    for field, value in (("bytes", True), ("bytes", 0), ("usable", 1), ("complete", False), ("source", "other"),
                         ("source", "folder"), ("revision", "d" * 40), ("repo", "owner/Other"), ("engine", "mlx"),
                         ("quant", "Q8_0"), ("projector", "bf16"), ("files", []), ("files", ["../SECRET"]),
                         ("files", row["files"] + ["extra.gguf"]), ("settings", None), ("settings", {})):
        with pytest.raises(ProviderError) as error:
            model_queue.resolve(_BASE, [dict(row, **{field: value})], [row["id"]])
        assert "SECRET" not in str(error.value)
    for change in (dict(runtime_id="c" * 32), dict(accelerator="cpu"), dict(context=4096), dict(concurrency=1),
                   dict(memory_override=True), dict(tuning={}), dict(auto_update=True), dict(model="owner/SECRET"),
                   dict(mode="external"), dict(vision=1), dict(weights_id=row["id"]), dict(engine="mlx"),
                   dict(model_file="Other.gguf"), dict(preset="qwen4-35b-a3b"), dict(quant="Q8_0")):
        with pytest.raises(ProviderError) as error:
            model_queue.resolve(_BASE, [dict(row, settings={**row["settings"], **change})], [row["id"]])
        assert "SECRET" not in str(error.value)
    for revision in ("", "main", "A" * 40, None):
        bad = dict(row, revision=revision, settings=dict(row["settings"], revision=revision))
        with pytest.raises(ProviderError):
            model_queue.resolve(_BASE, [bad], [bad["id"]])
