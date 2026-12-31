"""Per-host managed settings, with real saves and synthetic inventory and workers."""

import asyncio
import json
from dataclasses import asdict, replace

import pytest

from qwen_proxy.local import config, library, profiles, runtimes
from qwen_proxy.local.config import Config
from qwen_proxy.local.service import LocalService
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import config_dir
from test_local_benchmark import rig  # noqa: F401
from test_neura_library import gguf, snapshot

_A = Config(mode="managed", engine="llama", accelerator="vulkan", preset="custom", model="example/Tiny-GGUF",
            alias="tiny", quant="Q4_K_M", revision="a" * 40, model_file="files/Tiny-Q4_K_M.gguf",
            vision=True, projector="q8_0", profile="speed", gpu_layers=12, context=32768, max_tokens=2048,
            tuning={"kv_k": "q8_0", "kv_v": "q4_0", "flash_attention": "on", "threads": 4},
            temperature=0.2, top_p=0.8, concurrency=3, tools=False, structured=True, timeout=600, queue_timeout=10,
            prompt_timeout=300, first_token_timeout=150, idle_timeout=20, startup_timeout=55, install_timeout=600,
            load_timeout=400, upgrade_timeout=350, download_timeout=900, url="http://127.0.0.1:9123/v1",
            autostart=True, auto_update=True, memory_override=True)
_B = Config(mode="managed", preset="qwen4-35b-a3b", engine="vllm", accelerator="cuda", profile="throughput",
            context=65536, concurrency=2, tuning={"kv_dtype": "fp8"})


def safe(settings):
    row = asdict(settings)
    del row["url"]
    return dict(row, autostart=False, auto_update=False, memory_override=False)


async def test_save_switch_restart_and_reload_only_on_explicit_save(monkeypatch):
    monkeypatch.setattr(runtimes, "discover", lambda *_: pytest.fail("unexpected runtime inventory"))
    monkeypatch.setattr(library, "inventory", lambda: pytest.fail("unexpected model inventory"))
    service = LocalService()
    await service.change("save", settings=asdict(_A), confirm=True)
    assert Config.load() == service.config == _A
    assert profiles.model_configs(service.config) == [safe(_A)]
    await service.change("save", settings=asdict(_B), confirm=True)
    await service.close()
    service = LocalService()
    choices = profiles.model_configs(service.config)
    assert choices == [safe(_B), safe(_A)]
    assert service.config == Config.load() == _B
    with pytest.raises(ProviderError, match="Confirm"):
        await service.change("save", settings=choices[1])
    assert profiles.model_configs(service.config) == choices
    await service.change("save", settings=choices[1], confirm=True)
    assert service.config == Config.load() == Config().updated(safe(_A))
    assert service.state == "stopped" and not service._worker
    await service.change("save", settings={"context": 16384, "profile": "custom"}, confirm=True)
    updated = service.config
    await service.change("save", settings={"mode": "off"})
    await service.close()
    assert Config.load().mode == "off"
    assert profiles.model_configs(Config.load()) == [safe(updated), safe(_B)]
    assert profiles.saved(updated).keys() == {"speed", "custom"}
    assert profiles.last_working() is None


@pytest.mark.parametrize("next_config", [Config(), _B, Config(mode="external", model="PrivateServer")])
async def test_first_switch_preserves_outgoing_pre_upgrade_model_even_if_not_in_memory(next_config):
    service = LocalService()
    _A.save()  # Another process saved A before the first upgrade-era switch.
    assert not (config_dir() / profiles._MODELS).exists()
    assert profiles.model_configs(Config.load()) == [safe(_A)]
    await service.change("save", settings=asdict(next_config), confirm=True)
    await service.close()
    assert Config.load() == next_config
    expected = [safe(_B)] if next_config == _B else []
    assert profiles.model_configs(Config.load()) == [*expected, safe(_A)]
    text = (config_dir() / profiles._MODELS).read_text(encoding="utf-8")
    assert all(s not in text for s in ("http", "PrivateServer", "url", "autostart", "auto_update", "memory_override"))


async def test_custom_alias_and_exact_variants_are_independent():
    service = LocalService()
    variants = [_A, replace(_A, alias="twin"), replace(_A, model="different/Tiny-GGUF"),
                replace(_A, revision="b" * 40), replace(_A, model_file="other.gguf"), replace(_A, quant="Q8_0"),
                replace(_A, projector="auto"), replace(_A, vision=False, projector="auto"),
                replace(_A, accelerator="cuda"), replace(_A, engine="auto"), replace(_A, preset=Config().preset)]
    for i, choice in enumerate(variants):
        variants[i] = replace(choice, context=8192 + i)
        await service.change("save", settings=asdict(variants[i]), confirm=True)
    await service.close()
    assert profiles.model_configs(Config.load()) == [safe(choice) for choice in reversed(variants)]


async def test_apply_records_only_the_accepted_trial(rig):
    benchmark = await rig.ready("cpu")
    best = (await rig.run("throughput"))["best_id"]
    trial = benchmark.recommendation(best)
    assert trial.concurrency == 4 and trial != rig.original
    assert profiles.model_configs(Config.load()) == [safe(rig.original)]
    assert not (config_dir() / profiles._MODELS).exists()
    await rig.service.change("apply", settings={"id": best}, confirm=True)
    await asyncio.wait_for(rig.service._starting, 60)
    assert rig.service.config == Config.load() == trial
    assert profiles.model_configs(Config.load()) == [safe(trial), safe(rig.original)]


async def test_recheck_installed_selection_without_launch(monkeypatch, isolated_home):
    for key in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(key, raising=False)
    folder = snapshot(isolated_home / ".cache/huggingface/hub", "example/Tiny-GGUF")
    model = folder / "Tiny-Q4_K_M.gguf"
    model.write_bytes(gguf())
    item, = library.inventory()
    runtime = dict(id="1" * 32, source="system", usable=True, version="b13810", engine="llama")
    monkeypatch.setattr(runtimes, "discover", lambda versions: [runtime])
    monkeypatch.setattr(runtimes, "resolve", lambda *args: pytest.fail("runtime must not be launched"))
    weights = Config().updated(item["settings"])
    both = replace(weights, runtime_id=runtime["id"])
    service = LocalService()
    for choice in (_B, weights, both):
        await service.change("save", settings=asdict(choice), confirm=True)
    assert profiles.model_configs(service.config) == [safe(both), safe(weights), safe(_B)]
    for change in (dict(id="2" * 32), dict(usable=False), dict(engine="mlx"), dict(version="b10000")):
        with monkeypatch.context() as patch:
            patch.setattr(runtimes, "discover", lambda versions: [dict(runtime, **change)])
            assert profiles.model_configs(service.config) == [safe(weights), safe(_B)]
    model.write_bytes(b"changed")
    assert profiles.model_configs(service.config) == [safe(_B)]
    await service.change("save", settings={"mode": "off"})
    assert profiles.model_configs(Config.load()) == [safe(_B)]
    await service.close()


async def test_invalid_and_failed_writes_do_not_replace_saved_history(monkeypatch):
    service = LocalService()
    await service.change("save", settings=asdict(_A), confirm=True)
    path = config_dir() / profiles._MODELS
    original = path.read_bytes()
    with pytest.raises(ProviderError):
        await service.change("save", settings={"context": 1}, confirm=True)

    def fail(path, text):
        raise OSError("private detail")

    with monkeypatch.context() as patch:
        patch.setattr(config, "_write_atomic", fail)
        with pytest.raises(ProviderError, match="Could not save"):
            await service.change("save", settings=asdict(_B), confirm=True)
    assert Config.load() == service.config == _A and path.read_bytes() == original
    assert profiles.model_configs(service.config) == [safe(_A)]
    write = profiles._write_atomic
    monkeypatch.setattr(profiles, "_write_atomic", lambda p, s: fail(p, s) if p == path else write(p, s))
    await service.change("save", settings=asdict(_B), confirm=True)
    assert Config.load() == service.config == _B and path.read_bytes() == original
    assert profiles.model_configs(service.config) == [safe(_B), safe(_A)]
    await service.close()


async def test_corrupt_or_unbounded_history_never_exposes_unvalidated_settings():
    service = LocalService()
    await service.change("save", settings=asdict(_A), confirm=True)
    await service.change("save", settings={"mode": "off"})
    await service.close()
    path = config_dir() / profiles._MODELS
    valid, = json.loads(path.read_bytes())
    for raw in (b"[", b"[" * 5000, b"{}", b"\xff", json.dumps([valid] * 65).encode(),
                b" " * profiles._MAX_BYTES + json.dumps([valid]).encode()):
        path.write_bytes(raw)
        assert not profiles.model_configs(Config.load())
    invalid = [None, [], {"mode": "managed"}, dict(valid, api_key="SECRET"), dict(valid, model_file="/secret.gguf"),
               dict(valid, mode="external"), dict(valid, url="http://localhost"), dict(valid, context=True),
               dict(valid, tuning={"threads": []}), dict(valid, engine=[]), dict(valid, autostart=True),
               dict(valid, temperature=float("nan")), dict(valid, tuning={"cuda_graphs": "off"})]
    path.write_text(json.dumps(invalid), encoding="utf-8")
    assert not profiles.model_configs(Config.load())
    for value in (None, [], {"bad": "SECRET"}, float("nan")):
        bad_fields = [dict(valid, **{key: value}) for key in valid]
        path.write_text(json.dumps([*invalid, *bad_fields, valid]), encoding="utf-8")
        assert profiles.model_configs(Config.load()) == [safe(_A)]
    service = LocalService()
    await service.change("save", settings=asdict(_B), confirm=True)
    assert Config.load() == service.config == _B
    assert profiles.model_configs(Config.load()) == [safe(_B), safe(_A)]
    assert len(json.loads(path.read_bytes())) == 2
    await service.close()


async def test_bound_evicts_oldest_and_keeps_latest_per_identity():
    service = LocalService()
    for i in range(65):
        await service.change("save", settings=asdict(replace(_A, alias=f"tiny-{i}")), confirm=True)
    await service.change("save", settings={"alias": "tiny-1", "context": 8192}, confirm=True)
    await service.close()
    rows = profiles.model_configs(Config.load())
    assert len(json.loads((config_dir() / profiles._MODELS).read_bytes())) == len(rows) == 64
    assert rows[0]["context"] == 8192
    assert [row["alias"] for row in rows] == ["tiny-1", *(f"tiny-{i}" for i in range(64, 1, -1))]
