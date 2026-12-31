"""Synthetic workers and measurements. Real service controls, planner, queue and disk settings."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict

import pytest

from qwen_proxy.local import benchmark, fit_search, hardware, managed, optimizer, quality, results, service
from qwen_proxy.local import telemetry, weights, workload
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from test_local_benchmark import rig  # noqa: F401


@pytest.fixture(autouse=True)
def measurements(rig, monkeypatch):
    rig.calls = []
    rig.checks = []
    rig.passed = lambda config: 4
    rig.host.update(physical_cores=8)
    rig.host["gpu_devices"][0]["vram_available_gb"] = 115

    async def measure(worker, config, engine, **kwargs):
        assert kwargs["parallel"] == 1
        rig.calls.append(kwargs["context"])
        result = await rig.measure(worker, config, engine, **kwargs)
        if kwargs["context"] is None:
            rate = 50 if config.tuning.get("batch") == 512 else 25
            rate = [rate, 1, 999][(rig.calls.count(None) - 1) % 3]
            result.update(generation_tps=rate, throughput_tps=rate / 2, ttft_ms=rate + 1)
        return result

    async def evaluate(worker, trial, *, progress):
        assert rig.live == [worker] and rig.trials[-1] == trial and rig.calls[-1] == trial.context
        rig.checks.append(trial)
        passed = rig.passed(trial)
        checks = {name: i < passed for i, name in enumerate(quality.CHECKS)}
        return dict(quality_checks=checks, quality_passed=passed, quality_total=len(checks), quality_version=quality.VERSION)

    monkeypatch.setattr(workload, "measure", measure)
    monkeypatch.setattr(quality, "evaluate", evaluate)


async def optimize(rig, target=16384, **options):
    settings = dict(objective="optimize", extended=True, target_context=target, **options)
    await rig.service.change("benchmark", settings=settings, confirm=True,
                             config_stamp=results._digest(asdict(rig.original)))
    bench = rig.service.benchmark
    await asyncio.wait_for(bench._task, 60)
    data = bench.snapshot()
    assert not data["busy"] and "SECRET" not in json.dumps(data)
    assert Config.load() == rig.service.config == rig.original
    return data


def row(data, key="best_id"):
    return next(r for r in data["results"] if r["id"] == data[key])


@pytest.fixture
def flow(rig, monkeypatch):
    limits = dict(gpu_addressable_gb=96, gpu_budget_gb=78, max_allocation_gb=32)
    gpu = dict(name="AMD Radeon(TM) 8060S Graphics", vendor="amd", unified=True, driver_version="25.2.0",
               runtimes=["vulkan"], runtime_limits={"vulkan": limits}, vram_gb=None, vram_available_gb=None)
    rig.host.update(platform="Windows", device_name="ROG Flow Z13 GZ302EA", cpu="AMD RYZEN AI MAX+ 395 w/ Radeon 8060S",
                    physical_cores=16, logical_cores=32, ram_gb=128, ram_available_gb=105, memory_speed_mts=8000,
                    gpu=gpu["name"], gpu_vendor="amd", gpu_devices=[gpu], unified=True, cuda_available=False,
                    vulkan_available=True, **limits)
    rig.reading.update(ram_available_gb=105, ram_used_gb=23, vram_used_gb=None)
    rig.retrieval = {}
    rig.decode = {}
    measure = workload.measure

    async def timed(worker, trial, *args, **kwargs):
        sample = await measure(worker, trial, *args, **kwargs)
        if kwargs["context"]:
            if not rig.checks and trial.accelerator == "vulkan" and not hasattr(worker, "effective"):
                worker.effective = dict(context=trial.context, gpu_layers=53)
            sample.update(total_ms=80000, ttft_ms=70000, prompt_tps=550, generation_tps=12)
            sample.update(rig.retrieval.get(len(rig.checks), {}))
        else:
            # Keep the slow and fast outliers around the chosen median.
            if sample["generation_tps"] not in (1, 999):
                sample.update(generation_tps=rig.decode.get(len(rig.checks) - 1, 30))
        return sample

    monkeypatch.setattr(workload, "measure", timed)
    return rig


@pytest.mark.parametrize("order", ["first", "last", "duplicate"])
async def test_flow_multiple_vulkan_adapters_stop_before_unloading(flow, order):
    gpu, = flow.host["gpu_devices"]
    other = dict(gpu, name="Radeon RX 7900", unified=False, vram_gb=24, vram_available_gb=20)
    flow.host["gpu_devices"] = {"first": [gpu, other], "last": [other, gpu], "duplicate": [gpu, gpu]}[order]
    await flow.ready("vulkan")
    original, = flow.live
    data = await optimize(flow, 32768, find_fit=True)
    assert data["state"] == "error" and "multiple Vulkan" in data["message"]
    assert not data["best_id"] and not flow.starts and flow.live == [original]


def report_layers(flow, monkeypatch, report):
    def worker():
        item = flow.worker()
        start = item.start

        async def launch(config, *args, **kwargs):
            if config.model:
                item.revision = config.revision
            item.effective = dict(context=config.context, **report(config))
            await start(config, *args, **kwargs)

        item.start = launch
        return item

    monkeypatch.setattr(managed, "Managed", worker)


@pytest.mark.parametrize("active,comparison", [(42, 41), (41, 42), (42, None), (None, 41)])
async def test_flow_full_placement_uses_each_models_own_baseline(flow, monkeypatch, active, comparison):
    bench = await flow.ready("vulkan", preset="qwen4-35b-uncensored", quant="AD-Q4_K_M")
    monkeypatch.setattr(service, "_inventory", lambda: [extra()])

    def report(config):
        total = comparison if config.model else active
        observed = config.gpu_layers if config.gpu_layers > 0 else 41
        return dict(gpu_layers=observed, gpu_layers_total=total)

    report_layers(flow, monkeypatch, report)
    flow.retrieval[2] = dict(ttft_ms=10000)
    data = await optimize(flow, 32768, model_ids=[extra()["id"]])
    assert data["state"] == "complete" and data["best_id"], data["message"]
    for index, total in enumerate((active, comparison), 1):
        trials = [r for r in data["results"] if r["model_index"] == index]
        assert 2 < len(trials) <= optimizer.MAX_TRIALS and all(r["validated"] for r in trials)
        assert {r["settings"]["gpu_layers"] for r in trials} == ({-1, total} if total else {-1})
    assert bench.recommendation(data["best_id"]).gpu_layers == (active or -1)
    assert flow.starts[-1][0] == flow.runtime and flow.service.state == "ready"


@pytest.mark.parametrize("actual", [{}, {"gpu_layers": 41}, {"gpu_layers": 41, "gpu_layers_total": 42},
                                    {"gpu_layers": 40, "gpu_layers_total": 41}])
async def test_flow_requires_confirmed_full_offload_to_rank(flow, monkeypatch, actual):
    await flow.ready("vulkan", preset="qwen4-35b-a3b")
    report_layers(flow, monkeypatch, lambda c: actual if c.gpu_layers > 0 else dict(gpu_layers=41, gpu_layers_total=41))
    flow.retrieval[2] = dict(ttft_ms=10000)
    data = await optimize(flow, 32768)
    fixed = [r for r in data["results"] if r["settings"]["gpu_layers"] > 0]
    assert fixed and all(not r["validated"] and r["reason"] for r in fixed)
    assert data["state"] == "complete" and row(data)["settings"]["gpu_layers"] == -1


@pytest.mark.parametrize("case", ["full", "changed", "missing", "unreported", "pinned"])
async def test_flow_apply_rechecks_only_optimizer_selected_full_offload(flow, monkeypatch, case):
    pinned = case == "pinned"
    bench = await flow.ready("vulkan", preset="qwen4-35b-a3b", gpu_layers=41 if pinned else -1)
    total = 42 if pinned else 41
    report_layers(flow, monkeypatch, lambda c: dict(gpu_layers=41, gpu_layers_total=total))
    flow.retrieval[2] = dict(ttft_ms=10000)
    data = await optimize(flow, 32768)
    winner = bench.recommendation(data["best_id"])
    assert winner.gpu_layers == 41 and row(data)["metrics"]["observed_gpu_layers_total"] == total
    if case == "changed":
        report_layers(flow, monkeypatch, lambda c: dict(gpu_layers=41, gpu_layers_total=42))
    elif case == "missing":
        report_layers(flow, monkeypatch, lambda c: dict(gpu_layers=41))
    elif case == "unreported":
        monkeypatch.setattr(managed, "Managed", flow.worker)

    flow.starts.clear()
    await flow.service.change("apply", settings={"id": data["best_id"]}, confirm=True,
                              config_stamp=results._digest(asdict(flow.original)))
    await asyncio.wait_for(flow.service._starting, 60)
    assert flow.service.state == "ready" and flow.live == [flow.service._worker]
    if case in ("full", "pinned"):
        assert [c for c, *_ in flow.starts] == [winner]
        assert Config.load() == flow.service.config == winner
    else:
        assert [c for c, *_ in flow.starts] == [winner, flow.runtime]
        assert Config.load() == flow.service.config == flow.original
        assert flow.service._failures[-1]["code"] == "local_validation"


@pytest.mark.parametrize("running,planned,target", [("vulkan", "cpu", "strix_halo_395"), ("cpu", "vulkan", None)])
async def test_flow_auto_consent_matches_running_worker_not_next_start(flow, monkeypatch, running, planned, target):
    def detect():
        if running == "vulkan" and flow.live:
            gpu, = flow.host["gpu_devices"]
            limits = dict(gpu["runtime_limits"]["vulkan"], gpu_budget_gb=1)
            return dict(flow.host, gpu_devices=[dict(gpu, runtime_limits={"vulkan": limits})])
        return flow.host

    monkeypatch.setattr(hardware, "detect", detect)
    monkeypatch.setattr(service, "_inventory", lambda: [])
    monkeypatch.setattr(service, "_assistant", lambda: {})
    await flow.ready(running, preset="qwen4-35b-a3b")
    snap = await flow.service.snapshot(refresh=True)
    assert snap["settings"]["accelerator"] == "auto" and snap["verified"] and snap["accelerator"] == running
    assert snap["plan"]["candidates"][0]["accelerator"] == planned
    assert snap["plan"].get("tuning_target") == target
    flow.retrieval[0] = dict(ttft_ms=10000)
    flow.decode[1] = 45
    data = await optimize(flow, 32768)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    assert data["best_id"] == data["run_ids"][0 if target else 1]
    assert row(data)["metrics"]["context_priority"] is bool(target)


async def test_flow_zero_offload_cannot_establish_a_vulkan_total(flow, monkeypatch):
    await flow.ready("vulkan", preset="qwen4-35b-a3b")
    report_layers(flow, monkeypatch, lambda c: dict(gpu_layers=0, gpu_layers_total=42))
    data = await optimize(flow, 32768)
    assert data["state"] == "complete" and data["best_id"]
    assert all(c.gpu_layers == -1 for c, *_ in flow.starts)


async def test_flow_lost_full_offload_during_speed_measurements(flow, monkeypatch):
    await flow.ready("vulkan", preset="qwen4-35b-a3b")
    report_layers(flow, monkeypatch, lambda c: dict(gpu_layers=41, gpu_layers_total=41))
    measure = workload.measure

    async def changed(worker, trial, *args, **kwargs):
        result = await measure(worker, trial, *args, **kwargs)
        if trial.gpu_layers > 0 and kwargs["context"] is None:
            worker.effective["gpu_layers_total"] = 42
        return result

    monkeypatch.setattr(workload, "measure", changed)
    data = await optimize(flow, 32768)
    fixed = [r for r in data["results"] if r["settings"]["gpu_layers"] > 0]
    assert fixed and all(not r["validated"] and r["reason"] for r in fixed)
    assert data["state"] == "complete" and row(data)["settings"]["gpu_layers"] == -1


async def test_flow_can_use_successful_search_total_when_baseline_omits_it(flow, monkeypatch):
    await flow.ready("vulkan", preset="qwen4-35b-a3b")

    def report(config):
        if config.gpu_layers > 0:
            return dict(gpu_layers=42, gpu_layers_total=42)
        return {} if flow.calls else dict(gpu_layers=41, gpu_layers_total=42)

    report_layers(flow, monkeypatch, report)
    data = await optimize(flow, 32768, find_fit=True)
    assert data["state"] == "complete" and data["fit_context"] == 32768
    assert {t.gpu_layers for t in flow.checks} == {-1, 42}


async def test_flow_ranks_verified_input_to_first_token_then_explicit_apply(flow):
    bench = await flow.ready("vulkan")
    target = 32768
    # Baseline wins on raw TTFT, engine prefill and short decode, but saw fewer tokens.
    flow.retrieval[0] = dict(verified_context=target - 640, prompt_tokens=target - 640, ttft_ms=59900, prompt_tps=900)
    flow.retrieval[1] = dict(ttft_ms=60000, prompt_tps=None, generation_tps=None)
    flow.decode[0] = 55
    data = await optimize(flow, target)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    expected = optimizer.variants(flow.runtime.updated({"context": target}), flow.host)
    assert len(expected) >= 3 and flow.checks == expected
    assert flow.calls == [target, None, None, None] * len(expected)
    assert [s[0] for s in flow.starts] == [*expected, flow.runtime]
    assert all(c.gpu_layers != 0 and a == "vulkan" and offline and not update for c, _, a, offline, update in flow.starts)
    assert flow.service.state == "ready" and results.load() == bench._rows
    assert data["best_id"] == data["run_ids"][1]
    assert all(r["metrics"]["context_priority"] is True for r in data["results"])
    base = row(data, "baseline_id")["metrics"]
    assert base["context_input_tps"] == pytest.approx((target - 640) / 59.9)
    assert base["context_generation_tps"] == 12 and base["generation_tps"] == 55
    assert base["context_prompt_tps"] == 900 and base["observed_gpu_layers"] == 53
    best = row(data)["metrics"]
    assert best["context_input_tps"] == pytest.approx((target - 140) / 60)
    assert best["context_ttft_ms"] == 60000 and best["ttft_ms"] < 100
    assert best.get("context_prompt_tps") is None and best["prompt_tps"] == 200
    assert best.get("context_generation_tps") is None and best["generation_tps"] == 30
    assert all(r["metrics"].get("observed_gpu_layers") is None for r in data["results"] if not r["baseline"])
    assert "first token" in data["message"] and bench.recommendation(data["best_id"]) == expected[1]
    await flow.service.change("apply", settings={"id": data["best_id"]}, confirm=True,
                              config_stamp=results._digest(asdict(flow.original)))
    await asyncio.wait_for(flow.service._starting, 60)
    assert Config.load() == flow.service.config == expected[1] and flow.service.state == "ready"
    assert not bench.snapshot()["best_id"]


@pytest.mark.parametrize("case", ["quality", "decode", "tie", "short_speed_missing", "unranked"])
async def test_flow_ranking_guards(flow, case):
    await flow.ready("vulkan")
    if case in ("quality", "short_speed_missing", "unranked"):
        flow.retrieval[0] = dict(ttft_ms=10000)
    if case == "quality":
        flow.passed = lambda trial: 3 if trial == flow.checks[0] else 4
    elif case == "short_speed_missing":
        flow.decode[0] = None
    elif case == "unranked":
        # Missing evidence on a disqualified trial doesn't invalidate other timings.
        flow.retrieval[2] = dict(ttft_ms=None)
        flow.passed = lambda trial: 0 if len(flow.checks) == 3 else 4
    if case != "tie":
        flow.decode[1] = 45
    data = await optimize(flow, 131072)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    assert data["best_id"] == data["run_ids"][0 if case in ("tie", "unranked") else 1]
    assert "first token" in data["message"]
    if case == "short_speed_missing":
        assert not row(data, "baseline_id")["validated"]


@pytest.mark.parametrize("change", ["driver", "memory"])
async def test_flow_apply_rechecks_hardware(flow, change):
    bench = await flow.ready("vulkan")
    flow.retrieval[1] = dict(ttft_ms=10000)
    data = await optimize(flow, 131072)
    assert data["best_id"] == data["run_ids"][1]
    if change == "driver":
        flow.host["gpu_devices"][0]["driver_version"] = "new"
    else:
        flow.host["memory_speed_mts"] = 7500
    assert not bench.snapshot()["best_id"]
    with pytest.raises(ProviderError) as error:
        await flow.service.change("apply", settings={"id": data["best_id"]}, confirm=True,
                                  config_stamp=results._digest(asdict(flow.original)))
    assert error.value.code == "local_stale" and Config.load() == flow.original


@pytest.mark.parametrize("case", ["missing", "zero", "impossible", "short", "cpu", "other_gpu"])
async def test_flow_fallback_uses_short_speed_for_entire_group(flow, case):
    if case == "other_gpu":
        flow.host["cpu"] = "Test CPU"
        flow.host["gpu"] = flow.host["gpu_devices"][0]["name"] = "AMD Radeon(TM) 780M Graphics"
    await flow.ready("cpu" if case == "cpu" else "vulkan")
    flow.retrieval[0] = dict(ttft_ms=10000)
    flow.decode[1] = 45
    missing = {"missing": None, "zero": 0, "impossible": 90000}
    if case in missing:
        flow.retrieval[2] = dict(ttft_ms=missing[case])
    data = await optimize(flow, 32767 if case == "short" else 32768)
    assert data["state"] == "complete" and len(flow.checks) >= 3, data["message"]
    assert data["best_id"] == data["run_ids"][1] and "first token" not in data["message"]
    if case in missing:
        third = data["results"][-3]
        assert third["validated"] and third["metrics"].get("context_input_tps") is None
    else:
        assert all(r["metrics"]["context_priority"] is False for r in data["results"])


async def test_offline_calibration_quality_median_and_apply(rig, monkeypatch):
    bench = await rig.ready(concurrency=2, tuning={"kv_k": "q8_0"})
    # Preflight must not double-count an already allocated model.
    monkeypatch.setattr(hardware, "detect", lambda: dict(rig.host, ram_available_gb=0.8 if rig.live else 230))
    data = await optimize(rig)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    n = len(rig.checks)
    assert 2 < n <= optimizer.MAX_TRIALS and len(set(rig.checks)) == n
    assert rig.calls == [16384, None, None, None] * n
    assert [start[0] for start in rig.starts] == [*rig.checks, rig.runtime]
    assert all(offline and not update for _, _, _, offline, update in rig.starts)
    assert all(c.context == 16384 and c.concurrency == 2 and c.tuning["kv_k"] == "q8_0" for c in rig.trials)
    assert data["fit_context"] == data["target_context"] == 16384 and not data["find_fit"]
    assert data["run_ids"] == [r["id"] for r in reversed(data["results"])]
    assert row(data, "baseline_id")["baseline"] and data["baseline_id"] == data["run_ids"][0]
    best = row(data)
    assert best["run_id"] == data["run_id"] and best["settings"]["tuning"]["batch"] == 512
    metrics = best["metrics"]
    assert metrics["generation_tps"] == 50 and metrics["throughput_tps"] == 25 and metrics["ttft_ms"] == 51
    assert metrics["retained"] and metrics["verified_context"] == data["verified_context"] == 16384 - 140
    assert metrics["quality_passed"] == metrics["quality_total"] == 4 and metrics["repetitions"] == 3
    assert rig.service.state == "ready" and results.load() == bench._rows
    chosen = bench.recommendation(best["id"])
    assert chosen in rig.checks and chosen.context == 16384 and chosen.tuning == best["settings"]["tuning"]
    with pytest.raises(ProviderError):
        bench.recommendation(data["baseline_id"])
    with pytest.raises(ProviderError):
        benchmark.Benchmark(rig.service).recommendation(best["id"])
    await rig.service.change("apply", settings={"id": best["id"]}, confirm=True,
                             config_stamp=results._digest(asdict(rig.original)))
    await asyncio.wait_for(rig.service._starting, 60)
    assert Config.load() == rig.service.config == chosen
    applied = bench.snapshot()
    assert not applied["best_id"] and not next(r for r in applied["results"] if r["id"] == best["id"])["stale"]
    with pytest.raises(ProviderError):
        bench.recommendation(best["id"])


async def test_quality_first_and_no_mixed_targets_objectives_or_repeat_runs(rig):
    bench = await rig.ready()
    rig.passed = lambda c: 1 if c.tuning.get("batch") == 512 else 4
    first = await optimize(rig)
    assert first["best_id"] == first["baseline_id"] and row(first)["metrics"]["generation_tps"] == 25
    for target in (16384, 8192):
        second = await optimize(rig, target)
        assert second["best_id"] and second["run_id"] != first["run_id"]
        assert second["best_id"] != first["best_id"] and len(second["results"]) > len(second["run_ids"])
        with pytest.raises(ProviderError):
            bench.recommendation(first["best_id"])
        first = second
    legacy = await rig.run("prompt")
    with pytest.raises(ProviderError):
        bench.recommendation(first["best_id"])
    assert row(legacy)["objective"] == "prompt"
    rig.passed = lambda c: 0
    zero = await optimize(rig)
    assert not zero["best_id"] and not zero["results"][0]["validated"]
    assert zero["results"][0]["metrics"]["generation_tps"]
    with pytest.raises(ProviderError):
        bench.recommendation(legacy["best_id"])


async def test_revalidate_identity_tuning_and_context(rig):
    bench = await rig.ready()
    data = await optimize(rig)
    selected = row(data)
    current = bench._current
    choice = bench.recommendation(selected["id"])
    metadata = {key: selected[key] for key in results._RUN_FIELDS}
    for changes in ({"quant": "Q8_0"}, {"tuning": {"kv_k": "q4_0"}}, {"context": 8192}, {"concurrency": 4}):
        modified = results.record(current, rig.original, "cuda", choice.updated(changes), "optimize", True,
                                  selected["metrics"], True, optimization=metadata)
        assert not results.candidate(modified, rig.original, "cuda", current)
    mismatched = results.record(current, rig.original, "cuda", choice, "optimize", True,
                                selected["metrics"], True, optimization=dict(metadata, target_context=32768))
    assert not results.candidate(mismatched, rig.original, "cuda", current)
    assert not results.candidate(dict(selected, id="a" * 64), rig.original, "cuda", current)
    legacy = dict(selected, workload=results._WORKLOAD, objective="generation")
    assert not results.candidate(legacy, rig.original, "cuda", current)
    rig.host["gpu_devices"][0]["driver_version"] = "new"
    assert not bench.snapshot()["best_id"]
    with pytest.raises(ProviderError) as err:
        await rig.service.change("apply", settings={"id": selected["id"]}, confirm=True,
                                 config_stamp=results._digest(asdict(rig.original)))
    assert err.value.code == "local_stale"


async def test_validation_and_preflight_leave_server_running(rig, monkeypatch):
    bench = await rig.ready()
    original = rig.live[0]
    for objective, extended, target in (("context", True, 8192), ("optimize", False, 8192),
                                        *(("optimize", True, t) for t in (None, True, 512, 8192.0, 1048577))):
        with pytest.raises(ProviderError):
            await bench.start(objective, extended, target_context=target)
    monkeypatch.setattr(weights, "cached", lambda *_: False)
    result = await optimize(rig)
    assert result["state"] == "error" and "cached" in result["message"]
    assert not rig.starts and rig.live == [original]


@pytest.mark.parametrize("failure", ["oom", "restore", "downgrade", "driver", "thermal", "cache"])
async def test_failure_never_offers_partial_winner(rig, monkeypatch, failure):
    bench = await rig.ready()
    previous = await optimize(rig)
    assert previous["best_id"]
    rig.trials.clear()
    rig.starts.clear()
    rig.fail_at = 5 if failure in ("oom", "restore") else None
    rig.restore_fails = failure == "restore"
    measure = workload.measure

    async def change(worker, trial, *args, **kwargs):
        sample = await measure(worker, trial, *args, **kwargs)
        if len(rig.trials) == 4:
            if failure == "driver":
                rig.host.update(os_version="changed")
            elif failure == "thermal":
                rig.reading.update(temperature_c=96)
            elif failure == "cache":
                monkeypatch.setattr(weights, "cached", lambda *_: False)
            elif failure == "downgrade":
                worker.effective = {"context": 8192}
        return sample

    monkeypatch.setattr(workload, "measure", change)
    data = await optimize(rig)
    assert data["state"] == "error" and not data["best_id"]
    assert len(rig.trials) <= 5
    if failure == "thermal":
        assert not rig.live and rig.service.state == "stopped" and rig.starts[-1][0] != rig.runtime
        assert "temperature" in data["message"] and "restart" in data["message"].lower()
    else:
        assert rig.starts[-1][0] == rig.runtime
        assert rig.service.state == ("error" if failure == "restore" else "ready")
    for key in [previous["best_id"], *data["run_ids"]]:
        with pytest.raises(ProviderError):
            bench.recommendation(key)


@pytest.mark.parametrize("stage", ["preflight", "launch", "poll", "final"])
async def test_missing_host_evidence_aborts_optimization(rig, monkeypatch, stage):
    bench = await rig.ready()
    original = rig.live[0]
    lost = []
    if stage == "poll":
        monkeypatch.setattr(benchmark, "_POLL", 0.01)
        rig.block = 5

    def sample(benchmark=False):
        reading = rig.sample()
        if lost:
            # Bound the blocked workload even if the watchdog ignores the first loss.
            return dict(reading, pressure="critical") if stage == "poll" and rig.live else reading
        if stage == "preflight" and rig.live:
            lost.append(True)
            return {"neura_rss_mb": 100}
        if stage == "launch" and not rig.live:
            lost.append(True)
            return dict(reading, swap_used_gb=None)
        if stage in ("poll", "final") and rig.live and len(rig.calls) >= 5:
            lost.append(True)
            return {"neura_rss_mb": 100, "ram_available_gb": float("nan"), "swap_used_gb": 1}
        return reading

    monkeypatch.setattr(telemetry, "sample", sample)
    data = await optimize(rig)
    assert lost and data["state"] == "error" and "telemetry" in data["message"]
    assert not data["best_id"] and not data["verified_context"] and rig.service.state == "ready"
    if stage == "preflight":
        assert not rig.starts and rig.live == [original]
    elif stage == "launch":
        assert [s[0] for s in rig.starts] == [rig.runtime] and not rig.calls
    else:
        assert len(rig.starts) == 3 and rig.starts[-1][0] == rig.runtime
        assert len(rig.calls) == (5 if stage == "poll" else 8) and rig.cancelled == (stage == "poll")
        assert data["run_ids"] == [data["baseline_id"]] and row(data, "baseline_id")["stale"]
        with pytest.raises(ProviderError):
            bench.recommendation(data["baseline_id"])


async def test_available_ram_without_pressure_swap_or_temperature_is_supported(rig):
    await rig.ready()
    rig.reading = {"ram_available_gb": 12}
    data = await optimize(rig)
    assert data["state"] == "complete" and data["best_id"], data["message"]


@pytest.mark.parametrize("fault", ["critical", "swap", "oom", "cancel", "unavailable", "partial",
                                   "lost_sensor", "recovered"])
async def test_restore_rechecks_host_after_unloading_even_on_cancel_or_failure(rig, monkeypatch, fault):
    bench = await rig.ready()
    released = []

    def sample(benchmark=False):
        reading = rig.sample()
        if not rig.trials:
            return reading
        if not rig.live:
            released.append(True)
            if fault == "recovered":
                return reading
            if fault == "unavailable":
                raise OSError("SECRET")
            if fault in ("cancel", "oom"):
                return dict(reading, ram_available_gb=0.2)
            if fault == "partial":
                return {"cpu_percent": 25}
            if fault == "lost_sensor":
                return dict(reading, temperature_c=None)
        if fault == "lost_sensor":
            return dict(reading, temperature_c=98)
        if fault == "swap":
            return dict(reading, swap_used_gb=2)
        if fault in ("critical", "recovered"):
            return dict(reading, pressure="critical", ram_available_gb=0.2, temperature_c=98)
        return reading

    monkeypatch.setattr(telemetry, "sample", sample)
    if fault == "cancel":
        rig.block = 1
        await bench.start("optimize", True, target_context=1000000, find_fit=True)
        await asyncio.wait_for(rig.waiting.wait(), 60)
        await rig.service.change("cancel")
        data = bench.snapshot()
        assert rig.cancelled
    else:
        rig.fail_at = 1 if fault in ("oom", "unavailable", "partial") else None
        data = await optimize(rig, 1000000, find_fit=True)
    assert released and not data["best_id"] and not bench.busy
    assert rig.original == rig.service.config == Config.load()
    assert all(offline and not update for _, _, _, offline, update in rig.starts)
    if fault == "recovered":
        assert data["state"] == "error" and rig.service.state == "ready"
        assert [s[0].context for s in rig.starts] == [1000000, rig.runtime.context]
    else:
        assert [s[0].context for s in rig.starts] == [1000000]
        assert not rig.live and rig.service.state == "stopped" and not rig.service.cards()
        assert data["message"] == rig.service._message and "restart" in data["message"].lower()
        assert "safe" in data["message"].lower()


async def test_cancel_after_one_complete_row(rig):
    bench = await rig.ready()
    rig.block = 5
    await bench.start("optimize", True, target_context=32768)
    await asyncio.wait_for(rig.waiting.wait(), 60)
    partial = bench.snapshot()
    assert not partial["best_id"] and partial["progress"]["index"] == 2
    assert partial["progress"]["settings"]["tuning"] == rig.trials[-1].tuning
    assert partial["progress"]["context"] == 32768 and rig.service.cards() == []
    await rig.service.change("cancel")
    assert rig.cancelled and bench.snapshot()["state"] == "cancelled" and not bench.snapshot()["best_id"]
    assert rig.starts[-1][0] == rig.runtime and rig.original == Config.load()
    with pytest.raises(ProviderError):
        bench.recommendation(partial["baseline_id"])


@pytest.mark.parametrize("failure", ["tokenizer", "missing", "different", "short", "over", "forget", "memory"])
async def test_no_false_context_evidence(rig, monkeypatch, failure):
    await rig.ready()
    measure = workload.measure
    if failure == "memory":
        rig.host["ram_available_gb"] = None

    async def invalid(*args, **kwargs):
        assert kwargs["context"] == 16384
        sample = await measure(*args, **kwargs)
        if failure == "tokenizer":
            raise ProviderError("local_context", "SECRET")
        if failure == "missing":
            del sample["prompt_tokens"]
        elif failure == "different":
            sample["verified_context"] += 1
        elif failure in ("short", "over"):
            sample["verified_context"] = sample["prompt_tokens"] = 1234 if failure == "short" else 16384
        else:
            sample["retained"] = False
        return sample

    monkeypatch.setattr(workload, "measure", invalid)
    data = await optimize(rig)
    assert not data["best_id"] and not data["verified_context"] and not rig.checks
    assert not any(r["validated"] or r["metrics"]["verified_context"] for r in data["results"])
    assert not rig.calls if failure == "memory" else rig.calls


@pytest.mark.parametrize("fault", ["missing", "completion", "mismatch", "short", "unconfirmed", "late"])
async def test_uncalibrated_search_never_refines_or_ranks(rig, monkeypatch, fault):
    await rig.ready()
    measure = workload.measure

    async def invalid(*args, **kwargs):
        sample = await measure(*args, **kwargs)
        if (kwargs["context"] or 0) > 8192 and (fault != "late" or len(rig.calls) == 6):
            sample.update(retained=False, verified_context=None)
            if fault in ("missing", "late"):
                sample.update(prompt_tokens=None, completion_tokens=None)
            elif fault == "completion":
                sample.update(retained=True, verified_context=sample["prompt_tokens"], completion_tokens=None)
            elif fault == "mismatch":
                sample.update(miss_tokens=sample["prompt_tokens"] - 1)
            elif fault == "short":
                sample.update(miss_tokens=42, prompt_tokens=42)
        return sample

    monkeypatch.setattr(workload, "measure", invalid)
    data = await optimize(rig, 1000000, find_fit=True)
    assert not data["best_id"] and not data["verified_context"] and data["models"][0]["reason"]
    assert rig.calls == ([1000000, 1000000, None, None, None, 1000000] if fault == "late" else [1000000])
    assert rig.starts[-1][0] == rig.runtime and rig.service.state == "ready"


async def test_budget_jitter_backs_off_before_starting(rig, monkeypatch):
    await rig.ready("cpu", preset="muse-glimmer-1.5-30b")
    rig.host.update(ram_gb=64, ram_available_gb=25.0)
    changed = dict(rig.host, ram_available_gb=24.99)
    target = rig.runtime.updated({"context": 1048576})
    ceiling = fit_search._estimate(target, changed)
    assert 500000 < ceiling < fit_search._estimate(target, rig.host)
    probes = []

    def detect():
        probes.append(bool(rig.live))
        return rig.host if len(probes) <= 2 else changed

    monkeypatch.setattr(hardware, "detect", detect)
    data = await optimize(rig, 1048576, find_fit=True)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    assert 500000 <= data["fit_context"] <= ceiling
    assert all(s[0].context <= ceiling for s in rig.starts)
    assert 1 <= len(rig.calls) - 4 * len(rig.checks) < fit_search.MAX_PROBES


async def test_opt_in_search_probes_only_retrieval_then_ranks_fixed_fit(rig, monkeypatch):
    bench = await rig.ready()
    measure = workload.measure

    async def capped(*args, **kwargs):
        result = await measure(*args, **kwargs)
        if (kwargs["context"] or 0) > 600000:
            result.update(retained=False, verified_context=None, miss_tokens=result["prompt_tokens"])
        return result

    monkeypatch.setattr(workload, "measure", capped)
    data = await optimize(rig, 1000000, find_fit=True)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    fit = data["fit_context"]
    assert data["target_context"] == 1000000 and data["find_fit"] and 500000 <= fit <= 600000
    assert data["estimated_safe"] >= fit and len(data["run_ids"]) == len(rig.checks)
    probes = len(rig.calls) - 4 * len(rig.checks)
    assert 2 <= probes <= 6 and all(rig.calls[:probes])
    assert all(r["context"] == fit for r in data["results"]) and bench.recommendation(data["best_id"]).context == fit


def extra():
    settings = dict(mode="managed", engine="llama", model="unsloth/Qwen4-35B-A3B-GGUF", preset="qwen4-35b-a3b",
                    quant="UD-Q4_K_M", model_file="Qwen4-UD-Q4_K_M.gguf", alias="qwen4", vision=False,
                    projector="auto", revision="b" * 40, weights_id="")
    return dict(id="1" * 32, source="managed", settings=settings, complete=True, usable=True, bytes=32 * 2**30,
                repo=settings["model"], engine="llama", revision=settings["revision"], quant=settings["quant"],
                files=[settings["model_file"]], projector="")


@pytest.mark.parametrize("scenario", ["complete", "changed", "no_active_fit"])
async def test_queue_rechecks_each_model_and_never_applies_comparison(rig, monkeypatch, scenario):
    bench = await rig.ready()
    inventory = [extra()]
    monkeypatch.setattr(service, "_inventory", lambda: inventory.copy())

    def worker():
        item = rig.worker()
        start = item.start

        async def launch(config, *args, **kwargs):
            if config.model:
                item.revision = config.revision
            await start(config, *args, **kwargs)

        item.start = launch
        return item

    monkeypatch.setattr(managed, "Managed", worker)
    measure = workload.measure

    async def verify(worker, config, *args, **kwargs):
        result = await measure(worker, config, *args, **kwargs)
        if scenario == "changed":
            inventory.clear()
        if scenario == "no_active_fit" and not config.model:
            result.update(retained=False, verified_context=None, miss_tokens=result["prompt_tokens"])
        return result

    monkeypatch.setattr(workload, "measure", verify)
    data = await optimize(rig, model_ids=[extra()["id"]])
    assert rig.starts[-1][0] == rig.runtime and rig.service.state == "ready"
    comparisons = [r for r in data["results"] if r["model_index"] == 2]
    if scenario == "changed":
        assert data["state"] == "error" and not data["best_id"] and not comparisons
        return
    assert data["state"] == "complete" and comparisons, data["message"]
    assert data["progress"]["model_index"] == data["progress"]["model_total"] == 2
    assert data["progress"]["model"] == extra()["repo"] and len(data["models"]) == 2
    for item in comparisons:
        assert item["id"] in data["run_ids"] and item["stale"] and item["validated"]
        assert item["repo"] == extra()["repo"] and item["revision"] == extra()["revision"]
        with pytest.raises(ProviderError):
            bench.recommendation(item["id"])
    if scenario == "no_active_fit":
        assert not data["best_id"] and not data["fit_context"] and data["models"][0]["reason"]
    else:
        assert row(data)["model_index"] == 1 and bench.recommendation(data["best_id"]).preset == rig.original.preset


@pytest.mark.parametrize("failure", ["invalid_answer", "settings", "timeout", "transport", "identity"])
async def test_skip_only_trial_specific_failures(rig, monkeypatch, failure):
    await rig.ready()
    evaluate = quality.evaluate

    async def invalid(worker, trial, *, progress):
        if trial.tuning.get("batch") == 512:
            if failure == "identity":
                worker.model = "different"
            code = {"settings": "invalid_settings", "timeout": "local_timeout", "transport": "local_http"}
            raise ProviderError(code.get(failure, "local_benchmark"), "Check failed.")
        return await evaluate(worker, trial, progress=progress)

    monkeypatch.setattr(quality, "evaluate", invalid)
    data = await optimize(rig)
    assert rig.starts[-1][0] == rig.runtime
    if failure in ("invalid_answer", "settings"):
        assert data["state"] == "complete" and data["best_id"] and len(rig.checks) > 1
        skipped, = [r for r in data["results"] if not r["validated"]]
        assert skipped["reason"] and skipped["settings"]["tuning"]["batch"] == 512
    else:
        assert data["state"] == "error" and not data["best_id"] and len(rig.checks) == 1


async def test_recheck_memory_after_release_and_explain_unattempted_target(rig, monkeypatch):
    await rig.ready("cpu")
    monkeypatch.setattr(hardware, "detect", lambda: dict(rig.host, ram_available_gb=12 if not rig.live else 240))
    data = await optimize(rig)
    assert not rig.calls and not data["best_id"] and data["estimated_safe"] == 0
    assert all(not r["validated"] and "memory" in r["reason"] for r in data["results"])
    assert [call[0] for call in rig.starts] == [rig.runtime]
    data = await optimize(rig, find_fit=True)
    assert not rig.calls and "Not tested" in data["message"] and not data["run_ids"]


async def test_no_alternatives_or_changes(rig):
    await rig.ready("cpu", tuning={"threads": 2, "batch": 512, "flash_attention": "off"})
    rig.original = rig.service.config = rig.runtime
    rig.original.save()
    data = await optimize(rig, rig.runtime.context)
    assert data["state"] == "complete" and not data["best_id"] and len(data["run_ids"]) == 1
    assert "Auto" in data["message"] and "already" in data["message"]
