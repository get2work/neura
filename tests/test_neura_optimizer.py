"""Fixed-context optimization on synthetic hosts, without workers or weights."""

from dataclasses import replace

import pytest

from qwen_proxy.local import context, optimizer, planning, runtime_options
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError

_LLAMA = Config(mode="managed", engine="llama", accelerator="cuda")
_MLX = replace(_LLAMA, engine="mlx", accelerator="metal")
_VLLM = replace(_LLAMA, engine="vllm")
_HOST = dict(platform="Linux", arch="x86_64", physical_cores=12, ram_gb=256, ram_available_gb=220,
             cuda_available=True, vram_gb=192, vram_available_gb=182, disk_free_gb=200,
             installed_engines={"llama": "b13810", "vllm": "0.36.0"})


@pytest.mark.parametrize("tokens", [512, 513, 7001, 8192, 1048576])
def test_exact_context_including_smaller_than_current_and_equal_to_output(tokens):
    base = replace(_LLAMA, max_tokens=512)
    chosen = optimizer.target(base, tokens)
    assert chosen == replace(base, context=tokens)
    for trial in optimizer.variants(chosen, _HOST):
        assert trial.context == tokens and optimizer.valid_change(base, trial)
        assert trial.tuning.get("ubatch", 0) <= trial.tuning.get("batch", tokens) <= tokens


@pytest.mark.parametrize("tokens", [None, True, False, 512.0, "8192", 511, 1023, 1048577])
def test_invalid_target_never_coerced_or_rounded(tokens):
    for find_fit in (True, False):
        with pytest.raises(ProviderError) as error:
            optimizer.target(_LLAMA, tokens, find_fit=find_fit)
        assert error.value.http_status == 400
    assert not optimizer.valid_change(_LLAMA, replace(_LLAMA, context=tokens))


def test_only_explicit_fit_can_cap_to_native(monkeypatch):
    monkeypatch.setattr(context, "native", lambda config: 7001)
    for fit in (False, 1, "yes", None):
        with pytest.raises(ProviderError):
            optimizer.target(_LLAMA, 9000, find_fit=fit)
    assert not optimizer.valid_change(_LLAMA, replace(_LLAMA, context=9000))
    chosen = optimizer.target(_LLAMA, 9000, find_fit=True)
    assert chosen.context == 7001 and optimizer.valid_change(_LLAMA, chosen)
    assert optimizer.target(_LLAMA, 6001, find_fit=True).context == 6001
    with pytest.raises(ProviderError):
        optimizer.target(replace(_LLAMA, max_tokens=7100), 9000, find_fit=True)
    monkeypatch.setattr(context, "native", lambda config: 511)
    with pytest.raises(ProviderError):
        optimizer.target(replace(_LLAMA, max_tokens=500), 9000, find_fit=True)


def test_custom_repository_does_not_inherit_preset_geometry():
    custom = replace(_LLAMA, model="example/Custom-GGUF")
    assert optimizer.target(custom, 1048576, find_fit=True).context == 1048576
    assert all(t.gpu_layers == -1 for t in optimizer.variants(custom, _HOST))


@pytest.mark.parametrize("bad", [
    replace(_LLAMA, mode="off"), replace(_LLAMA, mode="external", model="external"),
    replace(_LLAMA, engine="auto"), replace(_LLAMA, accelerator="auto"), replace(_LLAMA, gpu_layers=0),
    replace(_LLAMA, memory_override=True), replace(_VLLM, accelerator="cpu"), replace(_MLX, quant="Q8_0"),
    replace(_MLX, preset="qwen4-35b-a3b", tuning={"kv_bits": 4}),
    replace(_MLX, model="mlx-community/Qwen4-35B-A3B-4bit", tuning={"kv_bits": 8}),
    replace(_MLX, tuning={"prefix_cache": "on", "kv_bits": 8}),
])
def test_unsafe_or_unresolved_baseline_refused(bad):
    with pytest.raises(ProviderError):
        optimizer.variants(bad, _HOST)
    assert not optimizer.valid_change(bad, bad)
    assert not optimizer.valid_change(bad, _LLAMA)


@pytest.mark.parametrize("base", [_LLAMA, _VLLM, _MLX, replace(_LLAMA, accelerator="cpu", gpu_layers=0)])
def test_baseline_first_distinct_runtime_choices_pass_planning_and_save_check(base):
    machine = _HOST
    if base.engine == "mlx":
        machine = dict(_HOST, platform="Darwin", arch="arm64", metal_available=True, installed_engines={"mlx": "0.8.6"})
    chosen = optimizer.target(base, 16001)
    trials = optimizer.variants(chosen, machine)
    assert trials == optimizer.variants(chosen, machine) and trials[0] == chosen
    assert 1 < len(trials) <= optimizer.MAX_TRIALS == 6
    launches = set()
    for trial in trials:
        assert trial == replace(chosen, tuning=trial.tuning, gpu_layers=trial.gpu_layers)
        assert optimizer.valid_change(base, trial)
        first = planning.plan(trial, machine)["candidates"][0]
        assert first["installed"] and first["eligible"] and not first["code"]
        args = runtime_options.arguments(trial, trial.engine, trial.accelerator)
        env = runtime_options.environment(trial, trial.engine)
        launches.add((tuple(args), tuple(env.items()), trial.gpu_layers))
    assert len(launches) == len(trials)


@pytest.mark.parametrize("backend", ["cuda", "metal", "vulkan", "rocm", "cpu"])
def test_llama_uses_supported_batches_threads_and_placement_only(backend):
    base = replace(_LLAMA, accelerator=backend, preset="qwen4-35b-a3b", concurrency=3, quant="Q8_0",
                   model_file="Q8_0.gguf", runtime_id="b" * 32, revision="a" * 40, weights_id="d" * 32,
                   tuning={"mmap": "on", "kv_v": "q8_0", "reasoning_budget": 42, "prompt_cache": "off"})
    trials = optimizer.variants(base, _HOST)
    assert any(t.tuning.get("threads") == 4 and t.tuning["threads_batch"] == 8 for t in trials)
    assert any(t.tuning.get("flash_attention") == "on" and t.tuning["ubatch"] < t.tuning["batch"] for t in trials)
    assert any(t.gpu_layers > 0 for t in trials) == (backend != "cpu")
    for trial in trials:
        assert trial.gpu_layers != 0 and trial.tuning.get("flash_attention") != "off"
        assert trial == replace(base, tuning=trial.tuning, gpu_layers=trial.gpu_layers)
        assert base.tuning.items() <= trial.tuning.items()
        runtime_options.check(trial, trial.engine, backend)
        assert optimizer.valid_change(base, trial)


@pytest.mark.parametrize("pins,layers", [({"gpu_reserve_mb": 3000}, -1), ({"cpu_moe": 8}, -1), ({}, 9)])
def test_no_synthetic_alternatives_when_llama_settings_are_pinned(pins, layers):
    base = replace(_LLAMA, preset="qwen4-35b-a3b", gpu_layers=layers,
                   tuning=dict(pins, batch=255, cpu_mask=3, flash_attention="off"))
    assert optimizer.variants(base, _HOST) == [base]
    assert not optimizer.valid_change(base, replace(base, gpu_layers=20))


@pytest.mark.parametrize("cores", [None, "8", False, 1, 2, 15, 128])
def test_thread_pair_requires_known_physical_cores_and_never_overcommits(cores):
    trials = optimizer.variants(_LLAMA, {"physical_cores": cores})
    pairs = [t.tuning for t in trials if "threads" in t.tuning]
    if type(cores) is int and cores >= 2:
        assert len(pairs) == 1 and 1 <= pairs[0]["threads"] < pairs[0]["threads_batch"] <= cores
    else:
        assert not pairs


def test_mlx_apc_has_only_one_alternate_and_never_changes_cache_precision():
    base = replace(_MLX, preset="qwen4-35b-a3b")
    trials = optimizer.variants(base, _HOST)
    assert [runtime_options.environment(t, "mlx")["APC_ENABLED"] for t in trials] == ["0", "1"]
    assert not optimizer.valid_change(_MLX, replace(_MLX, tuning={"kv_bits": 4}))
    for pins in ({"kv_bits": 4}, {"kv_bits": 8}, {"prefix_cache": "off"}, {"prefix_cache": "on"}):
        pinned = replace(_MLX, tuning=pins)
        assert optimizer.variants(pinned, _HOST) == [pinned]
        assert not optimizer.valid_change(pinned, _MLX)


def test_vllm_memory_and_prefix_combinations_preserve_explicit_settings():
    base = replace(_VLLM, tuning={"kv_dtype": "fp8"})
    trials = optimizer.variants(base, _HOST)
    assert all(t.tuning["kv_dtype"] == "fp8" for t in trials)
    pairs = {(t.tuning.get("prefix_cache", "on"), t.tuning.get("gpu_memory_percent")) for t in trials}
    assert pairs == {(cache, percent) for cache in ("on", "off") for percent in (None, 80, 85)}
    pinned = replace(base, tuning={"prefix_cache": "on", "gpu_memory_percent": 70})
    assert optimizer.variants(pinned, _HOST) == [pinned]
    assert not optimizer.valid_change(pinned, replace(pinned, tuning={"prefix_cache": "off", "gpu_memory_percent": 70}))
    assert not optimizer.valid_change(_VLLM, replace(_VLLM, tuning={"gpu_memory_percent": 99}))


@pytest.mark.parametrize("changes", [
    {"concurrency": 2}, {"max_tokens": 8}, {"engine": "vllm"}, {"accelerator": "vulkan"},
    {"accelerator": "cpu", "gpu_layers": 0}, {"gpu_layers": 999}, {"memory_override": True},
    {"model_file": "test.gguf"}, {"model": "example/model"}, {"quant": "Q8_0"}, {"profile": "speed"},
    {"weights_id": "a" * 32}, {"runtime_id": "b" * 32}, {"revision": "f" * 40}, {"tools": False},
    {"tuning": {"kv_v": "q8_0"}}, {"tuning": {"reasoning_budget": 0}}, {"tuning": {"threads": 512}},
    {"tuning": {"threads": True, "threads_batch": 2}}, {"tuning": {"batch": 512, "ubatch": 127}},
    {"tuning": {"batch": 512, "ubatch": 128, "flash_attention": "on"}, "gpu_layers": 26},
])
def test_otherwise_legal_or_type_confused_settings_cannot_be_smuggled_into_a_save(changes):
    assert not optimizer.valid_change(_LLAMA, replace(_LLAMA, **changes))
