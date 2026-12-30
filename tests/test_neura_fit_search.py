"""Adaptive context search with a real planner and synthetic host and retention limits."""

import asyncio
import threading
from dataclasses import asdict, replace

import pytest

from qwen_proxy.local import context, fit_search, hardware, planning, results
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from test_local_benchmark import rig  # noqa: F401
from test_neura_context_trials import measurements, optimize  # noqa: F401


MAC = {"platform": "Darwin", "arch": "arm64", "metal_available": True, "ram_gb": 64,
       "ram_available_gb": 56, "disk_free_gb": 1, "installed_engines": {"mlx": "0.8.6"}}
AMD = {"platform": "Windows", "arch": "x86_64", "vulkan_available": True, "ram_gb": 128,
       "ram_available_gb": 116, "disk_free_gb": 1, "installed_engines": {"llama": "b13810"},
       "gpu_devices": [{"vendor": "amd", "unified": True, "runtimes": ["vulkan"],
                        "runtime_limits": {"vulkan": {"gpu_budget_gb": 80, "gpu_addressable_gb": 96}}}]}
TARGET = Config(mode="managed", engine="mlx", accelerator="metal", context=1048576, tuning={"prefix_cache": "off"})


async def unexpected(trial):
    pytest.fail(f"Unexpected trial at {trial.context}")


@pytest.mark.parametrize("limit", [500000, 700000, 800000])
async def test_million_refines_between_pass_and_miss(monkeypatch, limit):
    trials = []
    plan = planning.plan

    def checked(config, machine):
        assert threading.current_thread() is not threading.main_thread()
        assert machine["weights_cached"] == {"mlx": True}
        return plan(config, machine)

    monkeypatch.setattr(planning, "plan", checked)

    async def probe(trial):
        assert len(trials) < 6 and trial not in trials
        assert trial == replace(TARGET, context=trial.context)
        trials.append(trial)
        return trial.context <= limit

    best, estimate = await fit_search.search(TARGET, MAC, probe)
    assert estimate == 1048576 and trials[0] == TARGET and "weights_cached" not in MAC
    assert best.context == max(t.context for t in trials if t.context <= limit)
    assert 0 <= limit - best.context < 32768


@pytest.mark.parametrize("changes", [{"metal_working_set_gb": 30}, {"ram_gb": 34, "ram_available_gb": 34},
                                     {"ram_available_gb": 32}])
async def test_first_trial_obeys_tighter_estimate_and_reserves(changes):
    machine = dict(MAC, **changes)
    trials = []

    async def probe(trial):
        trials.append(trial)
        return True

    best, estimate = await fit_search.search(TARGET, machine, probe)
    assert 600000 < estimate < 800000
    assert trials == [best] == [replace(TARGET, context=estimate)]
    assert await fit_search.search(replace(TARGET, max_tokens=800000), machine, unexpected) == (None, estimate)


@pytest.mark.parametrize("target, machine", [
    (replace(TARGET, preset="qwen4-35b-a3b", runtime_id="a" * 32),
     dict(MAC, ram_available_gb=51, runtimes=[{"id": "a" * 32, "engine": "mlx", "source": "existing",
                                              "usable": True, "version": "0.8.6"}])),
    (Config(mode="managed", preset="qwen4-35b-a3b", engine="llama", accelerator="vulkan", context=1048576,
            gpu_layers=41, concurrency=3), AMD),
])
async def test_over_memory_million_starts_at_smaller_planned_fit(target, machine):
    offline = dict(machine, weights_cached={target.engine: True})
    plan = planning.plan(target, offline)
    assert plan["candidates"][0]["code"] == "local_memory"
    trials = []

    async def probe(trial):
        assert trial == replace(target, context=trial.context)
        assert planning.plan(trial, offline)["candidates"][0]["eligible"]
        trials.append(trial.context)
        return trial.context <= 550000

    best, estimate = await fit_search.search(target, machine, probe)
    assert trials[0] == max(trials) == estimate == plan["context"]["safe"]
    assert 600000 <= estimate <= 800000
    assert 525000 <= best.context <= 550000 and best.context in trials


async def test_exact_unrounded_target_then_native_cap(monkeypatch):
    target = replace(TARGET, context=999999)
    calls = []

    async def probe(trial):
        calls.append(trial.context)
        return True

    assert await fit_search.search(target, MAC, probe) == (target, 1048576)
    monkeypatch.setattr(context, "native", lambda config: 612345)
    assert await fit_search.search(target, MAC, probe) == (replace(target, context=612345), 612345)
    assert calls == [999999, 612345]


@pytest.mark.parametrize("tokens, output", [(512, 1), (513, 512), (65537, 65536), (1048576, 1024)])
async def test_misses_terminate_at_floor_without_repeating(tokens, output):
    target = replace(TARGET, context=tokens, max_tokens=output)
    calls = []

    async def miss(trial):
        assert len(calls) < 6 and trial.max_tokens == output
        calls.append(trial.context)
        return False

    assert await fit_search.search(target, MAC, miss) == (None, 1048576)
    assert calls == sorted(set(calls), reverse=True)
    assert calls[0] == tokens and calls[-1] == max(512, output)


@pytest.mark.parametrize("changes", [{"ram_available_gb": None}, {"ram_available_gb": float("nan")},
                                     {"ram_gb": float("inf")}, {"ram_gb": "64"}, {"metal_working_set_gb": True},
                                     {"installed_engines": {}}, {"disk_free_gb": 0}, {"metal_available": False}])
async def test_no_usable_offline_plan(changes):
    assert await fit_search.search(TARGET, dict(MAC, **changes), unexpected) == (None, None)


@pytest.mark.parametrize("phase", ["preflight", "trial", "apply"])
async def test_missing_vram_blocks_unattended_launch_and_apply(rig, monkeypatch, phase):
    await rig.ready()
    gpu = rig.host["gpu_devices"][0]

    def detect():
        if phase == "preflight" or not rig.live:
            return dict(rig.host, gpu_devices=[dict(gpu, vram_available_gb=None)])
        return rig.host

    if phase != "apply":
        monkeypatch.setattr(hardware, "detect", detect)
    data = await optimize(rig, 1000000, find_fit=True)
    if phase == "apply":
        assert data["best_id"]
        rig.starts.clear()
        monkeypatch.setattr(hardware, "detect", detect)
        await rig.service.change("apply", settings={"id": data["best_id"]}, confirm=True,
                                 config_stamp=results._digest(asdict(rig.original)))
        await asyncio.wait_for(rig.service._starting, 60)
        assert rig.service._failures[0]["code"] == "local_memory"
    else:
        assert not rig.trials and not data["best_id"] and not data["run_ids"]
        assert data["state"] == "error" and "memory" in data["message"]
    assert [start[0] for start in rig.starts] == ([] if phase == "preflight" else [rig.runtime])
    assert rig.service.state == "ready" and Config.load() == rig.original


@pytest.mark.parametrize("free", [None, 0, -1, True, "32", float("nan"), float("inf"), 129])
async def test_discrete_gpu_cannot_borrow_free_memory_or_unified_flag(free):
    target = Config(mode="managed", engine="llama", accelerator="cuda")
    card = dict(vendor="nvidia", runtimes=["cuda"], vram_gb=128, vram_available_gb=free,
                runtime_limits={"cuda": {"gpu_addressable_gb": 128}, "vulkan": {"gpu_budget_gb": 96}})
    host = dict(AMD, cuda_available=True, unified=True, vram_available_gb=96,
                gpu_devices=[*AMD["gpu_devices"], card, dict(card, vram_available_gb=96)])
    assert await fit_search.search(target, host, unexpected) == (None, None)


@pytest.mark.parametrize("limits", [{"gpu_budget_gb": 0}, {"gpu_budget_gb": True}, {"gpu_addressable_gb": 0},
                                    {"max_allocation_gb": 0}, {"gpu_budget_gb": 96, "gpu_addressable_gb": 48},
                                    None, "invalid"])
async def test_invalid_active_runtime_limit_blocks_even_unified_gpu(limits):
    target = Config(mode="managed", engine="llama", accelerator="vulkan")
    card = dict(AMD["gpu_devices"][0], runtime_limits={"vulkan": limits})
    assert await fit_search.search(target, dict(AMD, gpu_devices=[card]), unexpected) == (None, None)


@pytest.mark.parametrize("runtimes", [["vulkan"], ["rocm"]])
async def test_vulkan_cannot_use_primary_or_another_backends_budget(runtimes):
    target = Config(mode="managed", engine="llama", accelerator="vulkan")
    card = dict(vendor="amd", runtimes=runtimes, vram_gb=64, gpu_budget_gb=32,
                runtime_limits={"rocm": {"gpu_budget_gb": 32}})
    host = dict(AMD, gpu_devices=[card], vram_gb=64, vram_available_gb=32)
    assert await fit_search.search(target, host, unexpected) == (None, None)


@pytest.mark.parametrize("unified, free, budget", [(True, None, None), (True, None, 32), (False, 32, None),
                                                   (False, None, 32)])
async def test_vulkan_uses_shared_ram_device_free_or_own_process_budget(unified, free, budget):
    target = Config(mode="managed", engine="llama", accelerator="vulkan")
    card = dict(AMD["gpu_devices"][0], unified=unified, vram_gb=None if unified else 64, vram_available_gb=free,
                gpu_budget_gb=0, runtime_limits={"vulkan": {"gpu_budget_gb": budget}, "rocm": {"gpu_budget_gb": 0}})
    host = dict(AMD, gpu_devices=[card])

    async def passed(trial):
        return True

    best, _ = await fit_search.search(target, host, passed)
    assert best == target


async def test_unknown_model_or_no_memory_for_any_context():
    assert await fit_search.search(replace(TARGET, model="owner/unknown"), MAC, unexpected) == (None, None)
    assert await fit_search.search(TARGET, dict(MAC, ram_available_gb=10), unexpected) == (None, 0)


@pytest.mark.parametrize("safe", [None, False, 512.0, "1048576", -1, 1048577])
async def test_malformed_ceiling_is_not_a_fit(monkeypatch, safe):
    plan = planning.plan

    def broken(config, machine):
        result = plan(config, machine)
        result["context"]["safe"] = safe
        return result

    monkeypatch.setattr(planning, "plan", broken)
    assert await fit_search.search(TARGET, MAC, unexpected) == (None, None)


@pytest.mark.parametrize("changes", [{"context": True}, {"context": 511}, {"context": 1048577},
                                     {"max_tokens": 1048577}, {"memory_override": True}, {"accelerator": "auto"}])
async def test_refuse_invalid_target(changes):
    with pytest.raises(ProviderError):
        await fit_search.search(replace(TARGET, **changes), MAC, unexpected)


async def test_truthy_non_boolean_is_not_verification():
    async def malformed(trial):
        return 1

    with pytest.raises(ProviderError):
        await fit_search.search(TARGET, MAC, malformed)


@pytest.mark.parametrize("error", [asyncio.CancelledError(), ProviderError("local_memory", "Critical pressure.")])
async def test_fatal_error_stops_even_after_a_pass(error):
    calls = []

    async def probe(trial):
        calls.append(trial.context)
        if len(calls) == 3:
            raise error
        return len(calls) == 2

    with pytest.raises(type(error)) as caught:
        await fit_search.search(TARGET, MAC, probe)
    assert caught.value is error and len(calls) == 3
