"""Live coordinator and dashboard snapshots. Fake host, workers and monotonic clock."""

import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from qwen_proxy.local import benchmark, devices, fit_search, managed, quality, results, service, tool_checks, workload
from qwen_proxy.local.config import Config
from qwen_proxy.local.workload import measure as stream_measure
from test_local_benchmark import rig  # noqa: F401
from test_local_service import API, page
from test_neura_context_trials import extra, measurements, optimize, report_layers  # noqa: F401
from test_neura_resume import interrupted


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(benchmark, "perf_counter", lambda: clock.now)
    return clock


def unknown(p):
    assert p["eta_ms"] is p["eta_scope"] is p["eta_basis"] is None
    assert p["eta_samples"] == 0


async def test_million_token_wall_clock_includes_transitions_and_expires(rig, clock, monkeypatch):
    bench = await rig.ready()
    measure, evaluate = workload.measure, quality.evaluate
    unloading, streams, checks, speed, callbacks = [], [], [], [], []

    def progress():
        return bench.snapshot()["progress"]

    def worker():
        item = rig.worker()
        start, stop = item.start, item.stop

        async def load(config, *args, **kwargs):
            restoring = config == rig.runtime
            assert progress()["stage"] == ("restoring" if restoring else "loading")
            clock.now += 20
            if restoring:
                unknown(progress())
                assert progress()["completed"] == 6 and progress()["percent"] is None
            await start(config, *args, **kwargs)

        async def unload():
            clock.now += 10
            unloading.append(progress())
            await stop()

        item.start, item.stop = load, unload
        return item

    async def measure_trial(*args, **kwargs):
        sample = await measure(*args, **kwargs)
        callback = kwargs["progress"]
        if kwargs["context"]:
            assert progress()["stage"] == "calibrating"
            clock.now += 10
            callback(workload.STREAMING)
            callbacks.append(callback)
            clock.now += 300
            callback(workload.STREAMING)
            streams.append(progress())
            clock.now += 2070
            if len(streams) == 3:
                unknown(progress())  # This trial has already exceeded the mean.
        else:
            callback(workload.STREAMING)
            speed.append(progress())
        return sample

    async def check(*args, **kwargs):
        for name in quality.CHECKS:
            kwargs["progress"](name)
            callbacks[-1](workload.STREAMING)  # Already left the context workload.
            checks.append(progress())
        return await evaluate(*args, **kwargs)

    monkeypatch.setattr(managed, "Managed", worker)
    monkeypatch.setattr(workload, "measure", measure_trial)
    monkeypatch.setattr(quality, "evaluate", check)
    data = await optimize(rig, 1048576)
    assert data["state"] == "complete", data["message"]
    assert len(streams) == 6
    unknown(streams[0])
    assert all(p["stage"] == "context" and p["stage_elapsed_ms"] == 300000 for p in streams)
    p = streams[2]
    assert p["execution_id"] == data["run_id"] and p["context"] == 1048576
    assert (p["completed"], p["index"], p["total"]) == (2, 3, 6)
    assert not p["total_is_limit"] and p["percent"] == pytest.approx(100 / 3)
    assert p["elapsed_ms"] == (2400 + 2410 + 340) * 1000
    assert p["eta_ms"] == (2405 * 4 - 340) * 1000
    assert (p["eta_samples"], p["eta_basis"], p["eta_scope"]) == (2, "current", "phase")
    assert [(p["stage"], p["stage_index"], p["stage_total"]) for p in checks[:4]] == [
        ("checks", i, 4) for i in range(1, 5)]
    assert [(p["stage"], p["stage_index"], p["stage_total"]) for p in speed[:3]] == [
        ("speed", i, 3) for i in range(1, 4)]
    assert all(p["stage"] == "unloading" for p in unloading)
    assert (unloading[1]["completed"], unloading[1]["index"]) == (2, 3)
    unknown(unloading[-1])
    final = data["progress"]
    assert final["stage"] == "complete" and final["percent"] == 100 and final["elapsed_ms"] == clock.now * 1000
    assert final["stage_elapsed_ms"] == 0 and final["stage_index"] is None
    clock.now += 300
    callbacks[0]("SECRET")
    assert progress() == final and "execution_id" not in json.dumps(results.load())


async def test_search_screen_final_and_queued_model_reset_samples(rig, clock, monkeypatch):
    bench = await rig.ready()
    monkeypatch.setattr(service, "_inventory", lambda: [extra()])
    report_layers(rig, monkeypatch, lambda c: {})
    measure = workload.measure
    phases = {}

    async def timed(*args, **kwargs):
        sample = await measure(*args, **kwargs)
        if kwargs["context"]:
            kwargs["progress"](workload.STREAMING)
            p = bench.snapshot()["progress"]
            phases.setdefault((p["model_index"], p["phase"]), []).append(p)
            if p["phase"] == "search" and p["index"] == 1:
                sample.update(retained=False, verified_context=None, miss_tokens=sample["prompt_tokens"])
            clock.now += {"search": 7, "screen": 20, "optimize": 90}[p["phase"]] * p["model_index"]
        return sample

    monkeypatch.setattr(workload, "measure", timed)
    data = await optimize(rig, 131072, find_fit=True, quick_context=32768, model_ids=[extra()["id"]])
    assert data["state"] == "complete", data["message"]
    for model in (1, 2):
        search, screen, final = [phases[model, phase] for phase in ("search", "screen", "optimize")]
        for i, p in enumerate(search):
            assert p["completed"] == i and p["total_is_limit"] and p["total"] == fit_search.MAX_PROBES
            assert p["percent"] is None
            unknown(p)
        assert len(search) > 1 and len(screen) >= 3 and len(final) == 2
        for items, seconds in ((screen, 20), (final, 90)):
            assert items[0]["completed"] == 0
            unknown(items[0])
            assert items[1]["eta_ms"] == (len(items) - 1) * seconds * model * 1000
            assert items[1]["eta_samples"] == 1 and items[1]["eta_scope"] == "phase"
        assert final[0]["total_is_limit"] and not final[1]["total_is_limit"]
    assert data["progress"]["completed"] == data["progress"]["total"] == 2


async def test_reused_failed_and_skipped_rows_count_but_never_set_pace(rig, clock, monkeypatch):
    bench = await rig.ready()
    await interrupted(rig)
    measure, estimate = workload.measure, fit_search._estimate
    live = []

    def memory(trial, machine):
        if trial.tuning.get("batch") == 1024:
            return 8192
        return estimate(trial, machine)

    async def timed(*args, **kwargs):
        sample = await measure(*args, **kwargs)
        if kwargs["context"]:
            live.append(bench.snapshot()["progress"])
            if len(live) == 1:
                sample.update(retained=False, verified_context=None, miss_tokens=sample["prompt_tokens"])
                clock.now += 600
            else:
                clock.now += 10
        return sample

    monkeypatch.setattr(fit_search, "_estimate", memory)
    monkeypatch.setattr(workload, "measure", timed)
    data = await optimize(rig, 1048576, resume=True)
    assert data["state"] == "complete" and data["reused"] == 1, data["message"]
    assert [p["completed"] for p in live] == [1, 3, 4, 5]
    unknown(live[0])
    unknown(live[1])
    assert live[2]["eta_samples"] == 1 and live[2]["eta_ms"] == 20000
    assert data["progress"]["completed"] == 6


async def test_dashboard_stream_cancel_and_stamp_guard(rig, clock, monkeypatch):
    rig.original = Config(mode="managed")
    rig.original.save()
    rig.runtime = rig.original.updated({"engine": "llama", "accelerator": "cuda"})
    monkeypatch.setattr(service, "_inventory", list)
    monkeypatch.setattr(service, "_assistant", dict)
    entered = asyncio.Event()
    cancelled = []

    async def prepare(*args):
        assert local.benchmark.snapshot()["progress"]["stage"] == "calibrating"
        clock.now += 4
        return [workload._Prompt("SECRET_PROMPT", count=8052, answer=["ok"])]

    async def stream(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(local.benchmark.snapshot()["progress"])
            raise
        yield {}

    monkeypatch.setattr(workload, "measure", stream_measure)
    monkeypatch.setattr(workload, "_prepare", prepare)
    monkeypatch.setattr(workload.transport, "complete", stream)
    async with page() as (http, headers, local):
        await local._attempt(dict(engine="llama", accelerator="cuda", repo=rig.runtime.resolve("llama")),
                             update=False, offline=True)
        worker, = rig.live
        worker.url, worker.model, worker.api_key = "http://127.0.0.1/v1", "fixture", "SECRET"
        path = API + "/benchmark"
        body = dict(confirm=True, objective="context", extended=False)
        response = await http.post(path, headers=headers, json=body)
        assert response.status_code == 200, response.text
        initial = response.json()["benchmark"]["progress"]
        await asyncio.wait_for(entered.wait(), 60)
        clock.now += 120
        snapshot = (await http.get(API)).json()
        p = snapshot["benchmark"]["progress"]
        assert p["execution_id"] == initial["execution_id"]
        assert p["stage"] == "context" and p["stage_elapsed_ms"] == 120000 and p["elapsed_ms"] == 124000
        assert p["completed"] == 0 and p["percent"] == 0 and p["message"] == workload.STREAMING
        unknown(p)
        remote = devices.snapshot(snapshot)["benchmark"]["progress"]
        assert "message" not in remote and "SECRET" not in json.dumps(snapshot["benchmark"])
        assert remote == {k: v for k, v in p.items() if k != "message"}
        assert (await http.post(path + "/cancel", json={})).status_code == 403
        result = await http.post(path + "/cancel", headers=headers, json={})
        assert result.status_code == 200, result.text
        assert cancelled[0]["stage"] == "cancelling"
        final = result.json()["benchmark"]["progress"]
        assert final["stage"] == "cancelled" and final["elapsed_ms"] == 124000 and final["completed"] == 0
        clock.now += 60
        stale = dict(body, objective="mcp", config_stamp="0" * 64)
        assert (await http.post(path, headers=headers, json=stale)).status_code == 409
        assert (await http.get(API)).json()["benchmark"]["progress"] == final


@pytest.mark.parametrize("objective", ["generation", "throughput"])
async def test_live_settings_follow_each_trial_after_unload(rig, monkeypatch, objective):
    bench = await rig.ready(gpu_layers=12, tuning={"kv_k": "q8_0"}, alias="private-alias")
    live = []

    async def measure(*args, **kwargs):
        live.append((rig.service._accelerator, bench.snapshot()["progress"]))
        return await rig.measure(*args, **kwargs)

    monkeypatch.setattr(workload, "measure", measure)
    data = await rig.run(objective)
    assert data["state"] == "complete", data["message"]
    assert len(live) == len(rig.trials) > 1
    if objective == "generation":
        assert any(not device and trial.accelerator == "cpu" and trial.gpu_layers == 0
                   for (device, _), trial in zip(live, rig.trials))
    else:
        assert {trial.concurrency for trial in rig.trials} == {1, 2, 4}
    for (_, p), trial in zip(live, rig.trials):
        for key in ("engine", "accelerator", "gpu_layers", "concurrency", "context", "tuning"):
            assert p["settings"][key] == getattr(trial, key)
        assert not {"url", "alias"}.intersection(p["settings"])
        assert "SECRET" not in json.dumps(p)
    assert rig.service._accelerator == rig.runtime.accelerator and rig.service.state == "ready"


async def test_mcp_and_sustained_counts_reset_between_runs(rig, clock, monkeypatch):
    bench = await rig.ready("cpu")
    measure = workload.measure
    checking, repeats = [], []

    async def checks(worker, trial, *, progress):
        for name in tool_checks.CHECKS:
            progress(name)
            clock.now += 3
            checking.append(bench.snapshot()["progress"])
        scores = dict.fromkeys(tool_checks.CHECKS, True)
        return dict(mcp_checks=scores, mcp_passed=len(scores), mcp_total=len(scores), mcp_version=tool_checks.VERSION)

    async def repeat(*args, **kwargs):
        clock.now += 2
        repeats.append(bench.snapshot()["progress"])
        return await measure(*args, **kwargs)

    monkeypatch.setattr(tool_checks, "evaluate", checks)
    monkeypatch.setattr(workload, "measure", repeat)
    await rig.service.change("benchmark", settings=dict(objective="mcp", extended=False), confirm=True,
                             config_stamp=results._digest(asdict(rig.original)))
    await asyncio.wait_for(bench._task, 60)
    mcp = bench.snapshot()["progress"]
    assert mcp["stage"] == "complete" and mcp["completed"] == mcp["total"] == 1
    assert len(checking) == len(tool_checks.CHECKS)
    for i, p in enumerate(checking, 1):
        assert (p["stage"], p["stage_index"], p["stage_total"]) == ("checks", i, len(checking))
        assert p["stage_elapsed_ms"] == 3000 and p["elapsed_ms"] == 3000 * i
        unknown(p)
    data = await rig.run("sustained", True)
    final = data["progress"]
    assert not data["run_id"] and final["execution_id"] != mcp["execution_id"]
    assert final["stage"] == "complete" and final["elapsed_ms"] == 6000
    assert [p["stage_index"] for p in repeats] == [1, 2, 3]
    assert all(p["stage"] == "speed" and p["stage_total"] == 3 and p["completed"] == 0 for p in repeats)


async def test_save_and_failed_restore_freeze_partial_progress(rig, clock, monkeypatch):
    bench = await rig.ready()
    save = results.save
    saving = []

    def record(*args):
        saving.append(bench.snapshot()["progress"])
        clock.now += 3
        return save(*args)

    monkeypatch.setattr(results, "save", record)
    rig.fail_at = 5
    rig.restore_fails = True
    data = await optimize(rig)
    assert data["state"] == "error" and "restore" in data["message"]
    assert saving[0]["stage"] == "saving" and not saving[0]["completed"]
    p = data["progress"]
    assert p["stage"] == "error" and p["elapsed_ms"] == 3000 and p["completed"] == 1
    assert p["percent"] == pytest.approx(100 / p["total"])
    unknown(p)
    clock.now += 60
    assert bench.snapshot()["progress"] == p


async def test_resume_holes_do_not_predict_full_cost_of_later_cache_hits(rig, clock, monkeypatch):
    bench = await rig.ready()
    rig.passed = lambda trial: 0 if len(rig.checks) < 3 else 4
    first = await optimize(rig)
    assert len(first["run_ids"]) == 6 and first["best_id"]
    measure = workload.measure
    live = []

    async def timed(*args, **kwargs):
        sample = await measure(*args, **kwargs)
        if kwargs["context"]:
            live.append(bench.snapshot()["progress"])
            clock.now += 120
        return sample

    monkeypatch.setattr(workload, "measure", timed)
    data = await optimize(rig, resume=True)
    assert data["reused"] == 4 and len(live) == 2 and data["progress"]["completed"] == 6
    unknown(live[1])


async def test_failed_calibration_does_not_inherit_screen_completion(rig, clock, monkeypatch):
    from qwen_proxy.providers.errors import ProviderError

    await rig.ready()
    measure = workload.measure

    async def calibrate(*args, **kwargs):
        if kwargs["context"] == 131072:
            raise ProviderError("local_context", "SECRET")
        clock.now += 10
        return await measure(*args, **kwargs)

    monkeypatch.setattr(workload, "measure", calibrate)
    data = await optimize(rig, 131072, quick_context=32768)
    p = data["progress"]
    assert data["state"] == "complete" and not data["best_id"] and data["models"][0]["reason"]
    assert (p["phase"], p["index"], p["total"], p["completed"]) == ("optimize", 1, 2, 0)
    assert p["total_is_limit"] and p["percent"] is None
    unknown(p)


@pytest.mark.parametrize("mixed", [True, False])
async def test_dynamic_trials_exclude_warm_worker_and_mixed_windows(rig, clock, monkeypatch, mixed):
    bench = await rig.ready()
    measure, variants = workload.measure, benchmark._variants
    live = []

    def choices(*args):
        menu = variants(*args)
        if mixed:
            menu[-1] = menu[-1].updated({"context": 16384})
        return menu

    async def timed(*args, **kwargs):
        live.append(bench.snapshot()["progress"])
        clock.now += 2 if len(live) == 1 else 10
        return await measure(*args, **kwargs)

    monkeypatch.setattr(benchmark, "_variants", choices)
    monkeypatch.setattr(workload, "measure", timed)
    data = await rig.run()
    assert data["state"] == "complete" and len(live) >= 3
    assert live[0]["percent"] is None and live[1]["completed"] == 1
    unknown(live[1])
    if mixed:
        unknown(live[2])
    else:
        assert live[2]["eta_samples"] == 1 and live[2]["eta_ms"] == (len(live) - 2) * 10000
