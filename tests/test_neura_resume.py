"""Resume after cancellation/restart. Only synthetic host and worker calls."""

import asyncio
from dataclasses import asdict

import pytest

from qwen_proxy.local import benchmark, fit_search, managed, process, quality, results, service
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from test_local_benchmark import rig  # noqa: F401
from test_neura_context_trials import extra, flow, measurements, optimize, report_layers, row  # noqa: F401


async def interrupted(rig, **flags):
    bench = rig.service.benchmark
    rig.block = 6 if flags.get("find_fit") else 5
    await bench.start("optimize", True, target_context=1048576, **flags)
    await asyncio.wait_for(rig.waiting.wait(), 60)
    await bench.cancel()
    data = bench.snapshot()
    assert data["state"] == "cancelled" and len(data["run_ids"]) == 1 and not data["best_id"]
    rig.calls.clear()
    rig.checks.clear()
    rig.starts.clear()
    rig.block = None
    return row(data, "baseline_id")


def replace_history(bench, item):
    record = {k: v for k, v in item.items() if k not in ("id", "stale")}
    bench._rows = results.save([], dict(record, id=results._digest(record)))


@pytest.mark.parametrize("legacy", [True, False])
async def test_explicit_resume_reuses_verified_fit_after_restart(rig, legacy, monkeypatch):
    bench = await rig.ready()
    old = await interrupted(rig, find_fit=True)
    old["at"] -= 3600
    if legacy:
        for name in ("resume_scope", "peak_gpu_shared_gb"):
            old["metrics"].pop(name, None)
    replace_history(bench, old)
    bench = rig.service.benchmark = benchmark.Benchmark(rig.service)
    with pytest.raises(ProviderError):
        bench.recommendation(bench._rows[0]["id"])

    async def unexpected_search(*args):
        pytest.fail("retested verified fit")

    monkeypatch.setattr(fit_search, "search", unexpected_search)
    options = {"quick_context": 32768} if legacy else {}
    data = await optimize(rig, 1048576, find_fit=True, resume=True, **options)
    assert data["state"] == "complete" and data["resume"] is True and data["reused"] == 1, data["message"]
    assert data["run_id"] != old["run_id"] and data["fit_context"] == 1048576 and data["best_id"]
    assert row(data, "baseline_id")["metrics"]["reused_at"] == old["at"]
    assert all(t != rig.runtime.updated({"context": 1048576}) for t in rig.checks)
    assert len(rig.calls) == 4 * (len(data["run_ids"]) - 1)
    assert rig.service.state == "ready" and rig.starts[-1][0] == rig.runtime
    rig.calls.clear()
    second = await optimize(rig, 1048576, find_fit=True, resume=True, **options)
    assert not rig.calls and second["reused"] == len(second["run_ids"])
    assert row(second, "baseline_id")["metrics"]["reused_at"] == old["at"]
    with pytest.raises(ProviderError):
        bench.recommendation(data["best_id"])
    with pytest.raises(ProviderError):
        await rig.service.change("apply", settings={"id": second["best_id"]}, confirm=True)
    selected = bench.recommendation(second["best_id"])
    await rig.service.change("apply", settings={"id": second["best_id"]}, confirm=True,
                             config_stamp=results._digest(asdict(rig.original)))
    await asyncio.wait_for(rig.service._starting, 60)
    assert Config.load() == selected


@pytest.mark.parametrize("change", ["no_resume", "driver", "ram", "alias", "target", "quick", "fit", "scope", "key",
                                    "workload", "settings", "model_index", "baseline", "at", "quality_version",
                                    "quality_checks", "parallel", "repetitions", "throughput_tps", "context_input_tps",
                                    "context_prompt_tokens", "verified_context", "screening", "reused_at", "tune_kv"])
async def test_resume_rejects_stale_or_malformed_history(rig, change):
    bench = await rig.ready()
    old = await interrupted(rig)
    options = {"resume": change != "no_resume"}
    target = 1048576
    if change == "driver":
        rig.host["gpu_devices"][0]["driver_version"] = "new"
    elif change == "ram":
        rig.host["ram_gb"] = 300
    elif change == "alias":
        rig.service.config = rig.original = rig.original.updated({"alias": "another"})
        rig.original.save()
    elif change == "target":
        target = 1000000
    elif change == "quick":
        options.update(quick_context=32768)
    elif change == "fit":
        options.update(find_fit=True)
    elif change == "scope":
        old["metrics"]["resume_scope"] = "x"
    elif change == "settings":
        old["settings"]["concurrency"] = True
    elif change in ("key", "workload", "model_index", "baseline", "at"):
        old[change] = {"key": "0" * 64, "workload": 1, "model_index": True, "baseline": 1, "at": -1}[change]
    elif change == "quality_checks":
        checks = old["metrics"]["quality_checks"]
        checks["wrong"] = checks.pop(quality.CHECKS[0])
    elif change != "no_resume":
        old["metrics"][change] = {"parallel": True, "repetitions": 3.0, "screening": True,
                                  "tune_kv": True, "reused_at": "now", "throughput_tps": True}.get(change, 123)
    replace_history(bench, old)
    data = await optimize(rig, target, **options)
    assert data["state"] == "complete" and data["best_id"] and data["reused"] == 0, data["message"]
    assert any(t.context == target and not t.tuning and t.gpu_layers == -1 for t in rig.checks)


@pytest.mark.parametrize("fields,valid", [
    (dict(context_cpu_avg_percent=0.0, context_cpu_samples=2, context_gpu_avg_percent=100, context_gpu_samples=1), True),
    (dict(context_gpu_avg_percent=18.25, context_gpu_samples=5), True),
    (dict(context_cpu_avg_percent=0), False),
    (dict(context_gpu_samples=1), False),
    (dict(context_cpu_avg_percent=None, context_cpu_samples=1), False),
    (dict(context_gpu_avg_percent=False, context_gpu_samples=1), False),
    (dict(context_gpu_avg_percent=101, context_gpu_samples=1), False),
    (dict(context_cpu_avg_percent=-1, context_cpu_samples=1), False),
    (dict(context_cpu_avg_percent=20, context_cpu_samples=True), False),
    (dict(context_gpu_avg_percent=20, context_gpu_samples=1.0), False),
    (dict(context_gpu_avg_percent=20, context_gpu_samples=0), False),
    (dict(context_cpu_avg_percent=20, context_cpu_samples=10**15), False),
])
async def test_restart_reuses_only_paired_context_load_readings(rig, fields, valid):
    bench = await rig.ready()
    old = await interrupted(rig)
    old["metrics"].update(fields)
    replace_history(bench, old)
    rig.service.benchmark = benchmark.Benchmark(rig.service)
    data = await optimize(rig, 1048576, resume=True)
    assert data["state"] == "complete" and data["reused"] == int(valid), data["message"]
    metrics = row(data, "baseline_id")["metrics"]
    assert {k: metrics[k] for k in fields if k in metrics} == (fields if valid else {})


async def test_resume_never_combines_two_source_runs(rig):
    await rig.ready()
    await optimize(rig, 1048576)
    rig.trials.clear()
    await interrupted(rig)
    data = await optimize(rig, 1048576, resume=True)
    assert data["reused"] == 1 and len(rig.checks) == len(data["run_ids"]) - 1


async def test_fresh_memory_required_even_with_complete_saved_results(rig, monkeypatch):
    await rig.ready()
    saved = await optimize(rig)
    assert saved["best_id"]
    rig.calls.clear()
    monkeypatch.setattr(fit_search, "_estimate", lambda *_: 8192)
    data = await optimize(rig, resume=True)
    assert not data["reused"] and not data["best_id"] and not rig.calls
    assert rig.service.state == "ready" and rig.starts[-1][0] == rig.runtime


async def test_unresolved_stop_must_not_retry_or_restart(rig):
    bench = await rig.ready()
    worker, = rig.live
    stop = worker.stop
    calls = []

    async def once():
        calls.append(True)
        worker.stop = stop
        raise OSError("SECRET")

    worker.stop = once
    data = await optimize(rig)
    assert calls and data["state"] == "error" and not bench.busy and not data["best_id"]
    assert rig.service._error_code == "local_stop" and "stop" in data["message"].lower()
    assert rig.live == [worker] and not rig.starts and not rig.trials


@pytest.mark.parametrize("stage", ["screen", "final"])
async def test_resume_quick_reuses_both_phases_but_never_promotes_screen(rig, stage):
    from qwen_proxy.local import optimizer

    bench = await rig.ready()
    n = len(optimizer.variants(rig.runtime.updated({"context": 32768}), rig.host))
    finished = 2 if stage == "screen" else n + 1
    rig.block = 4 * finished + 1
    await bench.start("optimize", True, target_context=131072, quick_context=32768)
    await asyncio.wait_for(rig.waiting.wait(), 60)
    await bench.cancel()
    previous = bench.snapshot()
    assert previous["state"] == "cancelled" and not previous["best_id"]
    rig.block = None
    rig.calls.clear()
    data = await optimize(rig, 131072, quick_context=32768, resume=True)
    assert data["state"] == "complete" and data["reused"] == finished
    assert rig.calls.count(32768) == max(0, n - finished) and rig.calls.count(131072) == (2 if stage == "screen" else 1)
    assert row(data)["context"] == 131072 and data["verified_context"] == 131072 - 140
    assert all(r["stale"] and results.score(r) is None for r in data["results"] if r["context"] == 32768)


@pytest.mark.parametrize("stage", ["trial", "restore"])
async def test_pending_cleanup_preserves_stage_without_retry(rig, monkeypatch, stage):
    await rig.ready()
    calls = []
    error = process.StopError("reader")

    def make_worker():
        worker = rig.worker()
        start = worker.start

        async def launch(config, *args, **kwargs):
            calls.append(config)
            if (config == rig.runtime) == (stage == "restore"):
                worker.stop_pending = True
                worker.stop_message = error.message
                raise error
            await start(config, *args, **kwargs)

        worker.start = launch
        return worker

    monkeypatch.setattr(managed, "Managed", make_worker)
    data = await optimize(rig)
    assert data["state"] == "error" and not data["best_id"] and not rig.live
    assert data["message"] == rig.service._message == error.message
    assert rig.service._error_code == "local_stop" and rig.service._worker.stop_pending
    assert calls.count(rig.runtime) == int(stage == "restore")
    await rig.service.change("stop")
    assert rig.service.state == "stopped" and not rig.service._worker


async def test_z13_pre_release_baseline_after_unconfirmed_stop(flow, monkeypatch):
    bench = await flow.ready("vulkan")
    flow.retrieval[0] = dict(prompt_tokens=1037959, verified_context=1037959, ttft_ms=2390000, total_ms=2391000)

    def failed_stop():
        worker = flow.worker()
        stop = worker.stop

        async def once():
            worker.stop = stop
            raise process.StopError("workers")

        worker.stop = once
        return worker

    monkeypatch.setattr(managed, "Managed", failed_stop)
    aborted = await optimize(flow, 1048576)
    assert aborted["state"] == "error" and flow.service._error_code == "local_stop" and not aborted["best_id"]
    assert len(flow.starts) == 1 and len(aborted["run_ids"]) == 1 and flow.live == [flow.service._worker]
    old = row(aborted, "baseline_id")
    del old["metrics"]["resume_scope"], old["metrics"]["peak_gpu_shared_gb"]
    replace_history(bench, old)
    await flow.service.change("stop")
    monkeypatch.setattr(managed, "Managed", flow.worker)
    await flow.service._attempt(dict(engine="llama", accelerator="vulkan", repo=old["repo"]), update=False, offline=True)
    flow.calls.clear()
    data = await optimize(flow, 1048576, quick_context=32768, resume=True)
    assert data["state"] == "complete" and data["reused"] == 1 and flow.calls.count(1048576) == 1
    metrics = row(data, "baseline_id")["metrics"]
    assert metrics["verified_context"] == 1037959 and metrics["context_input_tps"] == 1037959 / 2390
    assert metrics["reused_at"] == old["at"] and data["best_id"] != old["id"]


async def test_resume_distinguishes_control_origin_not_empty_queue(rig):
    bench = await rig.ready()
    stamp = results._digest(asdict(rig.original))
    settings = dict(objective="optimize", extended=True, target_context=1048576, quick_context=32768, resume=True)

    async def remote_run(**options):
        await rig.service.change("benchmark", settings=dict(settings, **options), confirm=True, remote=True,
                                 config_stamp=stamp)
        await asyncio.wait_for(bench._task, 60)
        data = bench.snapshot()
        assert data["state"] == "complete" and data["baseline_id"]
        return data

    first = await remote_run(model_ids=[])
    assert rig.calls.count(1048576) == 2
    rig.calls.clear()
    resumed = await remote_run()
    assert resumed["reused"] == len(first["run_ids"]) and not rig.calls
    local = await optimize(rig, 1048576, quick_context=32768, resume=True)
    assert local["reused"] == 0 and rig.calls.count(1048576) == 2


async def test_quick_queue_resume_preserves_comparison_scope(flow, monkeypatch):
    bench = await flow.ready("vulkan")
    monkeypatch.setattr(service, "_inventory", lambda: [extra()])
    report_layers(flow, monkeypatch, lambda c: {})
    options = dict(quick_context=32768, model_ids=[extra()["id"]])
    first = await optimize(flow, 65536, **options)
    assert first["state"] == "complete" and len(first["models"]) == 2
    for comparison in (False, True):
        trials = [t for t in flow.checks if bool(t.model) == comparison]
        assert 2 < len(trials) <= 8 and sum(t.context == 65536 for t in trials) == 2
    flow.calls.clear()
    data = await optimize(flow, 65536, resume=True, **options)
    assert data["reused"] == len(first["run_ids"]) and not flow.calls
    for item in data["results"]:
        if item["model_index"] == 2:
            assert item["stale"]
            with pytest.raises(ProviderError):
                bench.recommendation(item["id"])
    fresh = await optimize(flow, 65536, quick_context=32768, resume=True)
    assert fresh["reused"] == 0 and flow.calls.count(65536) == 2


async def test_resume_rechecks_quantized_kv_evidence(flow, monkeypatch):
    bench = await flow.ready("vulkan")
    report_layers(flow, monkeypatch, lambda c: dict(c.tuning))
    first = await optimize(flow, 65536, tune_kv=True)
    assert first["state"] == "complete"
    saved = next(item for item in first["results"] if item["settings"]["tuning"].get("kv_v") == "q8_0")
    assert saved["validated"] and saved["metrics"].pop("observed_flash_attention") == "on"
    del saved["stale"], saved["id"]
    bench._rows = results.save(bench._rows, dict(saved, id=results._digest(saved)))
    flow.calls.clear()
    data = await optimize(flow, 65536, tune_kv=True, resume=True)
    assert data["state"] == "complete" and data["reused"] == len(data["run_ids"]) - 1
    assert flow.calls == [65536, None, None, None] and flow.checks[-1].tuning["kv_v"] == "q8_0"
