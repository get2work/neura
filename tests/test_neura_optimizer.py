"""Fixed-context optimization on synthetic hosts, without workers or weights."""

from dataclasses import replace

import pytest

from qwen_proxy.local import context, fit_search, optimizer, planning, runtime_options
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError

_LLAMA = Config(mode="managed", engine="llama", accelerator="cuda")
_MLX = replace(_LLAMA, engine="mlx", accelerator="metal")
_VLLM = replace(_LLAMA, engine="vllm")
_HOST = dict(platform="Linux", arch="x86_64", physical_cores=12, ram_gb=256, ram_available_gb=220,
             cuda_available=True, vram_gb=192, vram_available_gb=182, disk_free_gb=200,
             installed_engines={"llama": "b13810", "vllm": "0.36.0"})
_RADEON = dict(name="AMD Radeon(TM) 8060S Graphics", vendor="amd", runtimes=["vulkan"], unified=True,
               runtime_limits={"vulkan": dict(gpu_budget_gb=96, gpu_addressable_gb=96, max_allocation_gb=32)})
_FLOW = dict(platform="Windows", arch="x86_64", cpu="AMD RYZEN AI MAX+ 395 w/ Radeon 8060S", gpu_devices=[_RADEON],
             vulkan_available=True, physical_cores=16, logical_cores=32, memory_speed_mts=8000, ram_gb=128,
             ram_available_gb=105, disk_free_gb=200, installed_engines={"llama": "b13810"})
_LONG = replace(_LLAMA, accelerator="vulkan", preset="qwen4-35b-uncensored", quant="AD-Q4_K_M", context=968000,
                max_tokens=128000, tuning={"kv_k": "f16", "kv_v": "f16"})


@pytest.mark.parametrize("total", [41, 42])
def test_flow_tests_full_output_offload_and_conservative_threads_without_changing_the_request(total):
    trials = optimizer.variants(_LONG, _FLOW, gpu_layers_total=total)
    assert trials[0] == _LONG and len(trials) == 6
    assert trials == optimizer.variants(_LONG, _FLOW, gpu_layers_total=total)
    assert len({(t.gpu_layers, tuple(runtime_options.arguments(t, "llama", "vulkan"))) for t in trials}) == len(trials)
    assert {(t.tuning.get("threads"), t.tuning.get("threads_batch")) for t in trials} == {(None, None), (4, 8), (8, 16)}
    assert total - len(context.layout(_LONG).layers) in (1, 2)
    assert {t.gpu_layers for t in trials} == {-1, total}
    for trial in trials:
        assert trial == replace(_LONG, tuning=trial.tuning, gpu_layers=trial.gpu_layers)
        assert _LONG.tuning.items() <= trial.tuning.items() and optimizer.valid_change(_LONG, trial)
        assert fit_search._estimate(trial, _FLOW) >= _LONG.context
        if trial != _LONG:
            assert trial.tuning["flash_attention"] == trial.tuning["kv_offload"] == "on"
    assert {(t.tuning["batch"], t.tuning["ubatch"]) for t in trials[1:]} == {(1024, 256), (2048, 512), (4096, 1024)}
    big = next(t for t in trials if t.tuning.get("batch") == 4096)
    assert big.gpu_layers == total and big.tuning["ubatch"] == 1024
    # Less space at launch rules out fixed full placement, without counting RAM twice or forcing CPU.
    limited = dict(_FLOW, gpu_devices=[dict(_RADEON, runtime_limits={"vulkan": {"gpu_budget_gb": 32}})])
    assert fit_search._estimate(big, limited) < _LONG.context <= fit_search._estimate(_LONG, limited)
    assert not optimizer.valid_change(_LONG, replace(big, gpu_layers=999))
    assert not optimizer.valid_change(_LONG, replace(big, tuning=dict(big.tuning, ubatch=512)))
    assert not optimizer.valid_change(_LONG, replace(big, tuning=dict(big.tuning, kv_k="q8_0")))
    assert not optimizer.valid_change(_LONG, replace(big, tuning=dict(big.tuning, threads=16, threads_batch=32)))
    assert not optimizer.valid_change(replace(_LONG, accelerator="cuda"), replace(big, accelerator="cuda"))


@pytest.mark.parametrize("speed", [None, 7500, 8000.0, "8000", True])
def test_flow_largest_prefill_requires_reported_fast_memory(speed):
    trials = optimizer.variants(_LONG, dict(_FLOW, memory_speed_mts=speed), gpu_layers_total=41)
    assert 2 < len(trials) < 6 and any(t.gpu_layers == 41 for t in trials)
    assert all(t.tuning.get("batch", 0) <= 2048 for t in trials)


@pytest.mark.parametrize("total", [None, True, 41.0, "42", 40, 43, 999])
def test_flow_needs_a_plausible_reported_total_for_fixed_offload(total):
    trials = optimizer.variants(_LONG, _FLOW, gpu_layers_total=total)
    assert 2 < len(trials) <= optimizer.MAX_TRIALS
    assert all(t.gpu_layers == -1 and optimizer.valid_change(_LONG, t) for t in trials)
    big = next(t for t in trials if t.tuning.get("batch") == 4096)
    assert not optimizer.valid_change(_LONG, replace(big, gpu_layers=total))
    muse = replace(_LLAMA, accelerator="vulkan")
    assert all(t.gpu_layers == -1 for t in optimizer.variants(muse, _FLOW, gpu_layers_total=42))


def test_flow_thread_choices_require_enough_physical_cores():
    trials = optimizer.variants(_LONG, dict(_FLOW, physical_cores=6))
    assert all("threads" not in t.tuning for t in trials)
    assert any(t.tuning.get("batch") == 4096 for t in trials)


@pytest.mark.parametrize("pins,layers", [({"gpu_reserve_mb": 4096}, -1), ({"cpu_moe": 3}, -1), ({}, 17)])
def test_flow_pins_and_short_windows(pins, layers):
    base = replace(_LONG, context=512, max_tokens=512, concurrency=2, gpu_layers=layers,
                   tuning=dict(pins, cpu_mask=3, flash_attention="off", kv_offload="off"))
    trials = optimizer.variants(base, _FLOW, gpu_layers_total=42)
    assert trials[0] == base and len(trials) == 2
    assert trials[1] == replace(base, tuning=dict(base.tuning, batch=512, ubatch=256))
    fixed = replace(base, tuning=dict(pins, threads=2, ubatch=128, flash_attention="off", kv_offload="off"))
    assert optimizer.variants(fixed, _FLOW) == [fixed]


def test_flow_requires_one_unified_vulkan_device_and_matching_cpu():
    assert optimizer.strix_halo(_FLOW)
    assert optimizer.strix_halo(dict(_FLOW, gpu_devices=[dict(runtimes=["cuda"]), _RADEON]))
    assert not optimizer.strix_halo(None)
    for change in [dict(platform="Linux"), dict(cpu="Ryzen AI Max+ 3950"), dict(cpu="Ryzen AI Max 390"),
                   dict(vulkan_available=False), dict(arch="arm64"), dict(gpu_devices=[None]),
                   dict(gpu_devices=[dict(_RADEON, unified=False)]), dict(gpu_devices=[dict(_RADEON, vendor="intel")]),
                   dict(gpu_devices=[dict(_RADEON, name="Radeon 8050S"), _RADEON]),
                   dict(gpu_devices=[_RADEON, dict(_RADEON, name="Radeon RX 7900", unified=False)]),
                   dict(gpu_devices=[_RADEON, _RADEON]),
                   dict(gpu_devices=[], gpu=_RADEON["name"], gpu_vendor="amd", unified=True)]:
        other = dict(_FLOW, **change)
        assert not optimizer.strix_halo(other)
        assert optimizer.variants(_LONG, other) == optimizer.variants(_LONG, {"physical_cores": 16})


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
