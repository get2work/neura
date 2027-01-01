"""Quick optimization: synthetic workers, real planning, grading boundaries and persistence."""

import asyncio
import threading
from dataclasses import asdict

import pytest

from qwen_proxy.local import benchmark, optimizer, quality, results, telemetry, tool_checks, workload
from qwen_proxy.local.workload import measure as measure_stream
from qwen_proxy.providers.errors import ProviderError
from test_local_benchmark import rig  # noqa: F401
from test_neura_context_trials import flow, measurements, optimize, report_layers, row  # noqa: F401


def context_load(fields):
    return {k: v for k, v in fields.items() if k.startswith(("context_cpu_", "context_gpu_"))}


@pytest.fixture
def own_polls(monkeypatch):
    monkeypatch.setattr(benchmark, "_POLL", 3600)  # A stalled host must not add the benchmark's own sample.


@pytest.mark.parametrize("gpu", [None, 0])
async def test_context_load_only_during_stream(rig, monkeypatch, own_polls, gpu):
    bench = await rig.ready("cpu")
    worker, = rig.live
    worker.url, worker.model, worker.api_key = "http://127.0.0.1/v1", "fixture", "fake"
    live = []

    async def poll(cpu, gpu):
        rig.reading.update(cpu_percent=cpu, gpu_percent=gpu)
        await bench._monitor.sample()
        live.append(context_load(bench.snapshot()["progress"]))

    async def prepare(*args):
        await poll(99, 100)
        return [workload._Prompt("test", count=8052, answer=["ok"])]

    async def stream(*args, **kwargs):
        await poll(True, -1)
        await poll(90, None)
        await poll(12, 90)
        await poll(24.5, gpu)
        await poll(None, 101)
        await poll(None, False)
        yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 8052, "completion_tokens": 1}}
        rig.reading.update(cpu_percent=98, gpu_percent=99)

    monkeypatch.setattr(workload, "measure", measure_stream)
    monkeypatch.setattr(workload, "_prepare", prepare)
    monkeypatch.setattr(workload.transport, "complete", stream)
    data = await rig.run("context")
    assert data["state"] == "complete", data["message"]
    expected = {} if gpu is None else dict(context_gpu_avg_percent=0, context_gpu_samples=1)
    first = dict(context_cpu_avg_percent=12, context_cpu_samples=1)
    final = dict(expected, context_cpu_avg_percent=18.25, context_cpu_samples=2)
    assert live == [{}, {}, {}, first, final, final, final]
    assert not context_load(data["progress"])
    metrics = row(data)["metrics"]
    assert context_load(metrics) == final and metrics["peak_cpu_percent"] == 99


@pytest.mark.parametrize("short", [True, False])
async def test_context_load_needs_a_full_counter_interval(rig, monkeypatch, own_polls, short):
    bench = await rig.ready()
    measure = workload.measure
    live = []

    async def observe(*args, **kwargs):
        result = await measure(*args, **kwargs)
        kwargs["progress"](workload.STREAMING)
        for load in ([100] if short else [100, 0]):
            rig.reading.update(cpu_percent=load, gpu_percent=load, power_w=20 + load)
            await bench._monitor.sample()
            live.append(context_load(bench.snapshot()["progress"]))
        return result

    monkeypatch.setattr(workload, "measure", observe)
    data = await rig.run("context")
    assert data["state"] == "complete", data["message"]
    idle = dict(context_cpu_avg_percent=0, context_cpu_samples=1, context_gpu_avg_percent=0, context_gpu_samples=1)
    assert live == ([{}] if short else [{}, idle])
    metrics = row(data)["metrics"]
    assert context_load(metrics) == ({} if short else idle)
    assert metrics["peak_cpu_percent"] == metrics["peak_gpu_percent"] == 100
    assert metrics["mean_power_w"] == (120 if short else 70)


async def test_optimization_load_excludes_crossing_polls_quality_and_speed(rig, monkeypatch, own_polls):
    bench = await rig.ready()
    measure, evaluate = workload.measure, quality.evaluate
    late, outside = [], []
    loop = asyncio.get_running_loop()

    async def crossing():
        entered, gate = asyncio.Event(), threading.Event()

        def held(benchmark=False):
            reading = rig.sample()
            loop.call_soon_threadsafe(entered.set)
            # A quick thread could otherwise finish the whole poll before the phase changes.
            assert gate.wait(60)
            return reading

        with monkeypatch.context() as patch:
            patch.setattr(telemetry, "sample", held)
            task = asyncio.create_task(bench._monitor.sample())
            await asyncio.wait_for(entered.wait(), 60)

        async def finish():
            gate.set()
            await task

        return finish

    async def observe(*args, **kwargs):
        result = await measure(*args, **kwargs)
        early = await crossing()
        kwargs["progress"](workload.STREAMING)
        await early()
        outside.append(context_load(bench.snapshot()["progress"]))
        if kwargs["context"]:
            rig.reading.update(cpu_percent=90, gpu_percent=90)
            await bench._monitor.sample()
            rig.reading.update(cpu_percent=0, gpu_percent=100)
            await bench._monitor.sample()
            rig.reading.update(cpu_percent=70, gpu_percent=80)
            late.append(await crossing())
        return result

    async def check(*args, **kwargs):
        await late.pop()()
        await bench._monitor.sample()
        outside.append(context_load(bench.snapshot()["progress"]))
        return await evaluate(*args, **kwargs)

    monkeypatch.setattr(workload, "measure", observe)
    monkeypatch.setattr(quality, "evaluate", check)
    data = await optimize(rig, 65536, quick_context=32768)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    assert not any(outside) and not context_load(data["progress"])
    expected = dict(context_cpu_avg_percent=0, context_cpu_samples=1, context_gpu_avg_percent=100, context_gpu_samples=1)
    assert all(context_load(item["metrics"]) == expected for item in data["results"])


@pytest.mark.parametrize("size", [32768, 65536])
async def test_screen_then_baseline_and_distinct_challenger(rig, size, monkeypatch):
    bench = await rig.ready()
    rig.reading["gpu_shared_used_gb"] = 47.5
    measure = workload.measure
    phases = []

    async def observe(*args, **kwargs):
        if kwargs["context"]:
            phases.append(bench.snapshot()["progress"]["phase"])
        return await measure(*args, **kwargs)

    monkeypatch.setattr(workload, "measure", observe)
    data = await optimize(rig, 1048576, quick_context=size)
    assert data["state"] == "complete" and data["quick_context"] == size, data["message"]
    assert data["reused"] == 0 and data["resume"] is data["tune_kv"] is False
    screen = optimizer.variants(rig.runtime.updated({"context": size}), rig.host)
    assert phases == ["screen"] * len(screen) + ["optimize"] * 2
    assert rig.checks == [*screen, *(t.updated({"context": 1048576}) for t in screen[:2])]
    assert data["baseline_id"] == data["run_ids"][-2] and data["best_id"] == data["run_ids"][-1]
    assert data["fit_context"] == data["models"][0]["fit_context"] == 1048576
    assert data["verified_context"] == 1048576 - 140 and bench.recommendation(data["best_id"]) == rig.checks[-1]
    assert results.load() == bench._rows and rig.starts[-1][0] == rig.runtime
    for item in data["results"]:
        metrics = item["metrics"]
        assert metrics["quick_context"] == size and metrics["peak_gpu_shared_gb"] == 47.5
        assert "tune_kv" not in metrics
        if item["context"] == size:
            assert item["validated"] and item["stale"] and metrics["screening"] is True
            with pytest.raises(ProviderError):
                bench.recommendation(item["id"])
        else:
            assert not item["stale"] and "screening" not in metrics


async def test_quick_strix_baseline_rebuilds_only_screen_not_full_tail(flow, monkeypatch):
    await flow.ready("vulkan", preset="qwen4-35b-a3b")
    report_layers(flow, monkeypatch, lambda c: dict(gpu_layers=41, gpu_layers_total=41))
    # Baseline ranks first at screen size; pick the best other verified configuration.
    flow.retrieval[0] = dict(ttft_ms=5000)
    flow.retrieval[2] = dict(ttft_ms=10000)
    data = await optimize(flow, 131072, quick_context=32768)
    assert data["state"] == "complete" and data["best_id"], data["message"]
    screen = [t for t in flow.checks if t.context == 32768]
    assert 3 <= len(screen) <= 6 and screen[2].gpu_layers == 41
    assert flow.checks[len(screen):] == [screen[i].updated({"context": 131072}) for i in (0, 2)]
    assert row(data)["context"] == 131072


async def test_only_screen_success_cannot_verify_full_context(rig):
    await rig.ready()
    rig.passed = lambda c: 4 if c.context == 32768 else 0
    data = await optimize(rig, 131072, quick_context=32768)
    assert not data["best_id"] and not data["verified_context"]
    assert all(results.score(item) is None and (item["stale"] or not item["validated"]) for item in data["results"])
    assert len([t for t in rig.checks if t.context == 131072]) == 2


async def test_no_eligible_challenger_tests_only_full_baseline(rig):
    await rig.ready()
    rig.passed = lambda c: 0 if c.context == 32768 and (c.tuning or c.gpu_layers != -1) else 4
    data = await optimize(rig, 131072, quick_context=32768)
    assert data["state"] == "complete" and data["best_id"] == data["baseline_id"]
    assert [c for c in rig.checks if c.context == 131072] == [rig.runtime.updated({"context": 131072})]


async def test_fit_at_or_below_screen_uses_normal_full_trials(rig, monkeypatch):
    await rig.ready()
    measure = workload.measure

    async def cap(*args, **kwargs):
        sample = await measure(*args, **kwargs)
        if (kwargs["context"] or 0) > 32768:
            sample.update(retained=False, verified_context=None, miss_tokens=sample["prompt_tokens"])
        return sample

    monkeypatch.setattr(workload, "measure", cap)
    data = await optimize(rig, 131072, quick_context=65536, find_fit=True)
    assert data["fit_context"] == 32768 and data["best_id"]
    assert rig.checks == optimizer.variants(rig.runtime.updated({"context": 32768}), rig.host)
    assert len(rig.checks) > 2 and all("screening" not in r["metrics"] for r in data["results"])


async def test_invalid_optimization_flags_leave_current_worker(rig):
    bench = await rig.ready()
    for options in ({"quick_context": True}, {"quick_context": 32768.0}, {"quick_context": 8192},
                    {"quick_context": 65536}, {"resume": 1}, {"tune_kv": 0}):
        with pytest.raises(ProviderError):
            await bench.start("optimize", True, target_context=65536, **options)
    for options in ({"quick_context": 32768}, {"resume": True}, {"tune_kv": True}):
        with pytest.raises(ProviderError):
            await bench.start("generation", False, **options)
    assert not rig.starts and not rig.trials


async def test_cancel_screen_restores_without_promoting_results(rig):
    bench = await rig.ready()
    rig.block = 5
    await bench.start("optimize", True, target_context=65536, quick_context=32768)
    await asyncio.wait_for(rig.waiting.wait(), 60)
    assert bench.snapshot()["progress"]["phase"] == "screen"
    await bench.cancel()
    data = bench.snapshot()
    assert rig.cancelled and data["state"] == "cancelled" and not data["best_id"]
    assert not data["fit_context"] and not data["baseline_id"] and rig.starts[-1][0] == rig.runtime


@pytest.mark.parametrize("confirmed", [True, False])
async def test_kv_trials_need_runtime_evidence(flow, monkeypatch, confirmed):
    await flow.ready("vulkan")
    if confirmed:
        report_layers(flow, monkeypatch, lambda c: dict(c.tuning))
    data = await optimize(flow, 65536, tune_kv=True)
    assert data["state"] == "complete" and data["tune_kv"] is True, data["message"]
    kv = [item for item in data["results"] if "kv_k" in item["settings"]["tuning"]]
    assert kv and all(r["metrics"]["tune_kv"] is True for r in data["results"])
    assert all(item["validated"] is confirmed for item in kv)
    if confirmed:
        for item in kv:
            assert item["metrics"]["observed_kv_k"] == item["settings"]["tuning"]["kv_k"]


async def test_mcp_only_current_verified_worker_no_recommendation(rig, monkeypatch):
    bench = await rig.ready()
    worker, = rig.live
    called = []

    async def evaluate(current, trial, *, progress):
        progress("Synthetic checks")
        called.append((current, trial))
        checks = dict.fromkeys(tool_checks.CHECKS, True)
        return dict(mcp_checks=checks, mcp_passed=len(checks), mcp_total=len(checks), mcp_version=tool_checks.VERSION)

    monkeypatch.setattr(tool_checks, "evaluate", evaluate)
    options = dict(objective="mcp", extended=False)
    stamp = results._digest(asdict(rig.original))
    await rig.service.change("benchmark", settings=options, confirm=True, config_stamp=stamp)
    await asyncio.wait_for(bench._task, 60)
    data = bench.snapshot()
    assert data["state"] == "complete" and not data["best_id"] and not data["run_id"]
    assert called == [(worker, rig.runtime)] and not rig.calls and not rig.starts and rig.live == [worker]
    item, = data["results"]
    assert not item["stale"] and item["metrics"]["mcp_passed"] == len(tool_checks.CHECKS)
    assert results.load() == bench._rows
    with pytest.raises(ProviderError):
        await rig.service.change("apply", settings={"id": item["id"]}, confirm=True, config_stamp=stamp)
    with pytest.raises(ProviderError):
        await bench.start("mcp", True)
    rig.service.config = rig.original.updated({"tools": False})
    with pytest.raises(ProviderError):
        await bench.start("mcp", False)


async def test_quick_challenger_must_fit_full_memory_budget(rig, monkeypatch):
    from qwen_proxy.local import fit_search

    await rig.ready()
    estimate = fit_search._estimate

    def available(trial, machine):
        if trial.context == 131072 and trial.tuning.get("batch") == 512:
            return 32768
        return estimate(trial, machine)

    monkeypatch.setattr(fit_search, "_estimate", available)
    data = await optimize(rig, 131072, quick_context=32768)
    assert data["state"] == "complete"
    full = [c for c in rig.checks if c.context == 131072]
    assert len(full) == 2 and full[1].tuning.get("batch") == 1024
