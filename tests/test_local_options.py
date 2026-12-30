"""Local tuning, profile and recovery contracts. No engine, network or hardware probes."""

import json
from dataclasses import FrozenInstanceError, asdict, replace
from types import SimpleNamespace

import pytest

from qwen_proxy.local import options, profiles
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import config_dir


_MODEL = "qwen4-35b-a3b"
_MANAGED = Config(mode="managed", engine="llama", accelerator="cuda", preset=_MODEL)


def test_legacy_settings_and_long_request_defaults():
    path = config_dir() / "local_inference.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"timeout":300,"mode":"managed"}', encoding="utf-8")
    old = Config.load()
    assert old == Config(mode="managed", timeout=300)
    assert Config().timeout == 14400
    assert (old.queue_timeout, old.prompt_timeout, old.first_token_timeout, old.idle_timeout) == (0, 3600, 3600, 300)
    assert old.profile == old.projector == "auto" and not old.revision and not old.model_file and not old.tuning
    long = old.updated({"context": 16777216, "max_tokens": 1048576, "timeout": 604800, "queue_timeout": 3600,
                        "first_token_timeout": 604800, "idle_timeout": 1, "prompt_timeout": 604800})
    long.save()
    assert Config.load() == long


@pytest.mark.parametrize("key,low,high", [
    ("queue_timeout", 0, 3600), ("prompt_timeout", 1, 604800),
    ("first_token_timeout", 1, 604800), ("idle_timeout", 1, 604800),
])
def test_phase_timeout_bounds(key, low, high):
    for value in (low, high):
        assert getattr(Config().updated({key: value}), key) == value
    for value in (True, None, str(low), float(low), low - 1, high + 1):
        with pytest.raises(ProviderError):
            Config().updated({key: value})


def test_defensive_copy_frozen_and_json_roundtrip():
    values = {"threads": 6}
    direct = Config(tuning=values)
    config = _MANAGED.updated({"profile": "balanced", "tuning": values, "vision": True, "projector": "q8_0",
                               "revision": "abc12345" * 5, "model_file": "UD-Q4_K_M/Qwen.1-UD-Q4_K_M.gguf"})
    values["threads"] = 2
    assert direct.tuning == config.tuning == {"threads": 6}
    assert Config().tuning is not Config().tuning
    with pytest.raises(FrozenInstanceError):
        config.tuning = {}
    with pytest.raises(TypeError):
        config.tuning["threads"] = 2
    with pytest.raises(TypeError):
        config.tuning.clear()
    config.save()
    assert Config.load() == config and json.loads(json.dumps(asdict(config))) == asdict(config)
    external = config.updated({"mode": "external", "model": "other"})
    assert not external.tuning and not external.revision and not external.model_file and external.projector == "auto"


@pytest.mark.parametrize("value", [
    None, 7, [], "..", "--name.gguf", "/test.gguf", "../test.gguf", "x/../test.gguf", "x//test.gguf",
    r"x\test.gguf", "test.gguf?x", "test.gguf\n", "test.GGUF\x00", "test.safetensors", "x/foo...gguf",
    "test.txt:secret.gguf", "CON.gguf", "nul/x.gguf", "lpt1/test.gguf", "x./test.gguf", "a" * 180 + ".gguf",
    ("x/" * 256) + "x.gguf",
])
def test_gguf_file_is_a_safe_exact_repo_path(value):
    with pytest.raises(ProviderError):
        _MANAGED.updated({"model_file": value})


@pytest.mark.parametrize("changes", [
    {"profile": "SECRET"}, {"profile": []}, {"projector": None}, {"vision": True, "projector": "SECRET"},
    {"projector": "f16"}, {"vision": True, "projector": "bf16", "engine": "mlx"},
    {"revision": None}, {"revision": "main"}, {"revision": "A" * 40}, {"revision": "1" * 39},
    {"revision": "a" * 41}, {"engine": "vllm", "model_file": "x.gguf"},
    {"mode": "external", "model": "name", "revision": "a" * 40},
    {"mode": "external", "model": "name", "tuning": {"threads": 1}},
    {"engine": "mlx", "tuning": {"gpu_memory_percent": 50}},
    {"engine": "vllm", "tuning": {"kv_bits": 4}}, {"engine": "llama", "tuning": {"prefix_cache": "off"}},
    {"gpu_layers": 20, "tuning": {"gpu_reserve_mb": 1024}},
])
def test_strict_mode_and_engine_settings(changes):
    with pytest.raises(ProviderError) as error:
        _MANAGED.updated(changes)
    assert error.value.http_status == 400 and "SECRET" not in str(error.value)


@pytest.mark.parametrize("values", [
    None, [], True, "--threads 2", {"--SECRET": 1}, {"gpu_budget_mb": 1}, {"threads": True}, {"threads": 1.0},
    {"threads": 0}, {"threads": "4"}, {"cpu_mask": "FF"}, {"cpu_mask": 2**32}, {"kv_bits": 6}, {"kv_bits": "8"},
    {"kv_k": []}, {"kv_v": "q8_0 --SECRET"}, {"kv_k": "auto"}, {"cuda_graphs": "on"}, {"flash_attention": 1},
    {"batch": 128, "ubatch": 256}, {"kv_v": "q4_0", "flash_attention": "off"},
    {"prefix_cache": "on", "kv_bits": 8}, {"threads": 4, "prefix_cache": "off"},
    {"gpu_memory_percent": 101}, {"gpu_memory_percent": 20, "kv_bits": 4}, {"reasoning_budget": -1},
])
def test_auto_rejects_malformed_or_mixed_tuning(values):
    with pytest.raises(ProviderError) as error:
        Config(mode="managed").updated({"tuning": values})
    assert error.value.http_status == 400 and "SECRET" not in str(error.value)


def test_schema_filters_and_never_exposes_internal_choices(monkeypatch):
    monkeypatch.setattr(options, "sys", SimpleNamespace(platform="linux"))
    schema = options.schema("llama", "cuda", _MODEL)
    assert set(schema) == {"threads", "threads_batch", "cpu_mask", "kv_k", "kv_v", "flash_attention", "kv_offload",
                           "mmap", "mlock", "batch", "ubatch", "cuda_graphs", "cpu_moe", "numa", "prompt_cache",
                           "continuous_batching", "gpu_reserve_mb", "reasoning_budget", "speculative"}
    assert schema["cuda_graphs"]["choices"] == ["off"]
    schema["cuda_graphs"]["choices"].append("on")
    assert options.schema("llama", "cuda", _MODEL)["cuda_graphs"]["choices"] == ["off"]
    assert "cpu_moe" not in options.schema("llama", "cuda", "muse-glimmer-1.5-30b")
    assert "cuda_graphs" not in options.schema("llama", "rocm", _MODEL)
    assert not {"kv_offload", "cpu_moe", "gpu_reserve_mb"}.intersection(options.schema("llama", "cpu", _MODEL))
    monkeypatch.setattr(options, "sys", SimpleNamespace(platform="win32"))
    assert "numa" not in options.schema("llama", "cpu", _MODEL)
    assert not options.schema("external", "cpu", _MODEL)
    assert not options.schema("vllm", "metal", _MODEL)
    assert set(options.schema("vllm", "cuda", _MODEL)) == {"gpu_memory_percent", "prefix_cache", "kv_dtype"}
    assert set(options.schema("mlx", "metal", _MODEL)) == {"prefix_cache"}
    mlx = options.schema("mlx", "metal", "muse-glimmer-1.5-30b")
    assert set(mlx) == {"kv_bits", "prefix_cache"}
    assert mlx["kv_bits"]["type"] == "int" and mlx["kv_bits"]["choices"] == ["4", "8"]


@pytest.mark.parametrize("preset", [_MODEL, "qwen4-35b-uncensored"])
def test_mlx_qsa_cache_disallows_quantization(preset):
    assert "kv_bits" not in options.schema("mlx", "auto", preset)
    for bits in (4, 8):
        config = replace(_MANAGED, engine="auto", preset=preset, accelerator="metal", tuning={"kv_bits": bits})
        with pytest.raises(ProviderError, match="Qwen4"):
            options.check(config, "mlx", "metal")
        options.check(replace(config, preset="muse-glimmer-1.5-30b"), "mlx", "metal")


@pytest.mark.parametrize("engine,backend", [("llama", "cuda"), ("mlx", "metal"), ("vllm", "cuda")])
def test_schema_values_are_accepted_by_configuration_and_runtime_checks(engine, backend):
    schema = json.loads(json.dumps(options.schema(engine, backend, _MODEL)))
    for key, spec in schema.items():
        assert set(spec) == {"type", "min", "max", "label", "help", "choices"}
        assert spec["label"] and spec["help"] and spec["type"] in ("int", "select")
        assert all(isinstance(choice, str) for choice in spec["choices"])
        values = (spec["min"], spec["max"]) if spec["type"] == "int" else spec["choices"]
        for value in values:
            config = _MANAGED.updated({"engine": engine, "accelerator": backend, "tuning": {key: value}})
            options.check(config, engine, backend)


@pytest.mark.parametrize("values,engine,backend", [
    ({"threads": 8}, "vllm", "cuda"), ({"prefix_cache": "on"}, "llama", "metal"),
    ({"cuda_graphs": "off"}, "llama", "cpu"), ({"cpu_moe": 1}, "llama", "cuda"),
    ({"kv_offload": "on"}, "llama", "cpu"), ({"kv_bits": 8}, "mlx", "cuda"),
])
def test_auto_requires_actual_backend_and_model_support(values, engine, backend):
    config = Config(mode="managed").updated({"tuning": values})
    with pytest.raises(ProviderError):
        options.check(config, engine, backend)


def test_preflight_does_not_offer_automatic_fit_with_forced_expert_placement():
    config = replace(_MANAGED, tuning={"cpu_moe": 2, "gpu_reserve_mb": 1024})
    with pytest.raises(ProviderError):
        options.check(config, "llama", "cuda")


def test_named_profile_roundtrip_only_restores_performance_fields():
    config = _MANAGED.updated({"autostart": True, "auto_update": True, "memory_override": True, "gpu_layers": 20,
                               "concurrency": 2, "tuning": {"kv_k": "q8_0"}, "temperature": 0.6, "top_p": 0.9,
                               "context": 65536, "max_tokens": 8192, "queue_timeout": 20, "timeout": 7200})
    names = ("auto", "balanced", "speed", "quality", "context", "throughput", "power", "custom")
    for name in names:
        profiles.remember(config.updated({"profile": name}))
    profiles.remember(config.updated({"profile": "speed", "context": 16384}))
    saved = profiles.saved(_MANAGED)
    assert set(saved) == set(names) and saved["speed"]["context"] == 16384
    balanced = _MANAGED.updated(saved["balanced"])
    assert balanced == replace(config, autostart=False, auto_update=False, memory_override=False)
    assert set(saved["balanced"]) == {"tuning", "temperature", "top_p", "context", "max_tokens", "concurrency",
                                       "gpu_layers", "queue_timeout", "prompt_timeout", "first_token_timeout",
                                       "idle_timeout", "timeout"}
    assert profiles.last_working() is None


@pytest.mark.parametrize("change", [
    {"preset": "qwen4-35b-uncensored"}, {"quant": "Q8_0"}, {"model": "a/other"}, {"revision": "a" * 40},
    {"model_file": "weights.gguf"}, {"vision": True}, {"engine": "auto"}, {"accelerator": "cpu"},
])
def test_profiles_not_shared_across_variants(change):
    profiles.remember(_MANAGED)
    assert profiles.saved(_MANAGED.updated(change)) == {}


def test_profiles_do_not_follow_external_ids_across_servers():
    external = Config(mode="external", model="foo")
    profiles.remember(external)
    assert profiles.saved(external)["auto"]
    assert not profiles.saved(external.updated({"url": "http://127.0.0.1:3210/v1"}))


def test_malformed_profile_cannot_enable_other_settings_or_block_good_profiles():
    profiles.remember(_MANAGED)
    profiles.remember(_MANAGED.updated({"profile": "speed"}))
    path = next(config_dir().rglob("speed.json"))
    row = profiles.saved(_MANAGED)["speed"]
    for raw in ("[", json.dumps(dict(row, autostart=True)), json.dumps(dict(row, tuning={"threads": True}))):
        path.write_text(raw, encoding="utf-8")
        assert set(profiles.saved(_MANAGED)) == {"auto"}


def test_only_complete_valid_managed_restore_candidates():
    config = _MANAGED.updated({"tuning": {"threads": 6}})
    config.save()
    assert profiles.last_working() is None
    profiles.record_working(config)
    profiles.record_working(Config(mode="external", model="foo"))
    profiles.record_working(Config())
    assert profiles.last_working() == config
    path = config_dir() / "local_last_working.json"
    for row in ([], {"mode": "managed"}, asdict(Config(mode="external", model="foo")),
                dict(asdict(config), tuning={"threads": True}), dict(asdict(config), extra=True),
                dict(asdict(config), accelerator="cpu", tuning={"cuda_graphs": "off"})):
        path.write_text(json.dumps(row), encoding="utf-8")
        assert profiles.last_working() is None
    assert Config.load() == config


def test_failed_writes_preserve_profiles_and_previous_restore_candidate(monkeypatch):
    profiles.record_working(_MANAGED)
    profiles.remember(_MANAGED)

    def fail(path, text):
        raise PermissionError("SECRET")

    monkeypatch.setattr(profiles, "_write_atomic", fail)
    for save in (profiles.record_working, profiles.remember):
        with pytest.raises(ProviderError) as error:
            save(_MANAGED.updated({"context": 2048}))
        assert error.value.http_status == 503 and "SECRET" not in str(error.value)
    assert profiles.last_working() == _MANAGED
    assert profiles.saved(_MANAGED)["auto"]["context"] == _MANAGED.context
