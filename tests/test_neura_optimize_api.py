"""Optimization through the dashboard and the paired control path. No sockets or real workers."""

import asyncio
from unittest.mock import AsyncMock, call

import pytest

from qwen_proxy.local import (hardware, managed, planning, profiles, quality, runtime_options, service, telemetry,
                              weights, workload)
from qwen_proxy.local.config import Config
from test_local_devices import (  # noqa: F401
    CONTROL, GET, LIST, app, connection, page as headers_for, ready, wire,
)
from test_local_service import API, Worker, page, settled
from test_neura_roster import PAIR, PAIR_ID, save

BENCH = API + "/benchmark"
APPLY = BENCH + "/apply"
REQUEST = {"objective": "optimize", "extended": True, "confirm": True, "target_context": 16001}


async def test_only_confirmed_extended_optimization_accepts_targets(app, ready, monkeypatch):
    local, _ = ready
    local.config = local.config.updated({"max_tokens": 512})
    start = AsyncMock()
    monkeypatch.setattr(local.benchmark, "start", start)
    async with connection(app) as http:
        headers = await headers_for(http)
        stamp = (await http.get(API)).json()["config_stamp"]
        body = dict(REQUEST, config_stamp=stamp)
        legacy = {"objective": "generation", "extended": False, "confirm": True}
        invalid = [{k: v for k, v in body.items() if k != key} for key in body]
        invalid.extend(dict(legacy, **extra) for extra in ({"target_context": 512}, {"target_context": None},
                                                          {"find_fit": False}, {"model_ids": []}))
        for key, values in {
            "target_context": [None, 511, 1048577, True, 512.0, "8192", {}, []],
            "find_fit": [None, 1, "false"], "confirm": [False, 1], "extended": [False, 1],
            "config_stamp": [None, "", "a" * 64], "objective": ["generation", "context", "unknown", None],
            "model_ids": [None, {}, "a" * 32, [[]], [1], ["A" * 32], ["a" * 31], ["b" * 32] * 2,
                          [x * 32 for x in "abcd"]], "remote": [False], "tuning": [{}],
        }.items():
            invalid.extend(dict(body, **{key: value}) for value in values)
        for bad in invalid:
            result = await http.post(BENCH, json=bad, headers=headers)
            assert result.status_code in (400, 409), bad
        assert (await http.post(BENCH, json=body)).status_code == 403
        local.active = 1
        assert (await http.post(BENCH, json=body, headers=headers)).status_code == 409
        local.active = 0
        start.assert_not_awaited()
        for good in (legacy, dict(body, target_context=512), dict(body, target_context=1048576, find_fit=False),
                     dict(body, find_fit=True, model_ids=[])):
            assert (await http.post(BENCH, json=good, headers=headers)).status_code == 200
        assert start.await_args_list == [call("generation", False), call("optimize", True, target_context=512),
                                         call("optimize", True, target_context=1048576, find_fit=False),
                                         call("optimize", True, target_context=16001, find_fit=True,
                                              model_ids=[], remote=False)]


async def test_quick_resume_kv_and_mcp_through_both_controls(app, wire, ready, monkeypatch):
    local, _ = ready
    start = AsyncMock()
    monkeypatch.setattr(local.benchmark, "start", start)
    save(PAIR)
    async with connection(app) as http:
        headers = await headers_for(http)
        [row] = (await http.get(LIST)).json()["devices"]
        stamp = row["snapshot"]["config_stamp"]
        action = dict(device=PAIR_ID, binding=row["binding"], method="POST", path="/local/benchmark")
        mcp = dict(objective="mcp", confirm=True, extended=False, config_stamp=stamp)
        options = dict(quick_context=65536, target_context=1048576, resume=True, tune_kv=True)
        body = dict(REQUEST, config_stamp=stamp, **options)

        async def check(payload, here, there):
            result = await http.post(BENCH, headers=headers, json=payload)
            assert result.status_code == here, result.text
            result = await http.post(CONTROL, headers=headers, json=dict(action, body=payload))
            assert result.status_code == there, result.text

        for field, values in {"quick_context": (True, None, 32768.0, "65536", 0, 131072),
                              "resume": (None, 1, "false"), "tune_kv": (None, 0, "true")}.items():
            for value in values:
                await check(dict(body, **{field: value}), 400, 403)
            await check(dict(mcp, objective="generation", **{field: options[field]}), 400, 403)
        for key in service.OPTIMIZE_OPTIONS:
            await check(dict(mcp, **{key: False}), 400, 403)
        await check(dict(body, target_context=65536), 400, 403)
        await check(dict(body, target_context=32768), 400, 403)
        await check(dict(mcp, extended=True), 400, 403)
        await check(dict(mcp, confirm=False), 409, 403)
        await check({k: v for k, v in mcp.items() if k != "config_stamp"}, 409, 403)
        assert wire.calls == [GET]
        await check(dict(mcp, config_stamp="0" * 64), 409, 409)
        start.assert_not_awaited()
        await check(mcp, 200, 200)
        await check(body, 200, 200)
        simple = dict(options, quick_context=32768, resume=False, tune_kv=False)
        await check(dict(body, **simple), 200, 200)
        assert start.await_args_list == [
            call("mcp", False), call("mcp", False),
            call("optimize", True, **options), call("optimize", True, remote=True, **options),
            call("optimize", True, **simple), call("optimize", True, remote=True, **simple),
        ]
        start.reset_mock()
        local._engine = "mlx"
        await check(body, 400, 400)
        local._engine = "llama"
        local.config = local.config.updated({"tools": False, "tuning": {"flash_attention": "off"}})
        stamp = (await http.get(API)).json()["config_stamp"]
        await check(dict(mcp, config_stamp=stamp), 409, 409)
        await check(dict(body, config_stamp=stamp), 400, 400)
        start.assert_not_awaited()


async def test_paired_controls_recheck_management_and_host_stamp(app, wire, ready, monkeypatch):
    local, _ = ready
    start = AsyncMock()
    monkeypatch.setattr(local.benchmark, "start", start)
    save(PAIR)
    async with connection(app) as http:
        headers = await headers_for(http)
        [row] = (await http.get(LIST)).json()["devices"]
        body = dict(REQUEST, find_fit=True, config_stamp=row["snapshot"]["config_stamp"])
        action = dict(device=PAIR_ID, binding=row["binding"], method="POST", path="/local/benchmark", body=body)

        async def relay(expected, **changes):
            result = await http.post(CONTROL, headers=headers, json={**action, **changes})
            assert result.status_code == expected, result.text

        await relay(409, binding="0" * 64)
        for bad in (REQUEST, dict(body, target_context=None), dict(body, find_fit=1), dict(body, confirm=False),
                    dict(body, extended=False), dict(body, objective="generation"), dict(body, model_ids=[{}])):
            await relay(403, body=bad)
        assert wire.calls == [GET]
        wire.scopes = "inference"
        await relay(403)
        assert wire.calls == [GET, GET]
        wire.scopes = "management"
        await relay(409, body=dict(body, config_stamp="0" * 64))
        start.assert_not_awaited()
        await relay(200)
        assert wire.calls[-1]["body"] == body
        start.assert_awaited_once_with("optimize", True, target_context=16001, find_fit=True, remote=True)
        local.config = local.config.updated({"runtime_id": "e" * 32})
        [row] = (await http.get(LIST)).json()["devices"]
        stamp = row["snapshot"]["config_stamp"]
        await relay(403, body=dict(body, config_stamp=stamp))
        await relay(403, path="/local/benchmark/apply", body={"id": "trial", "confirm": True, "config_stamp": stamp})
        assert start.await_count == 1
        local._worker.stop = AsyncMock()
        await relay(200, path="/local/stop", body={})
        assert local.state == "stopped"


def _model(letter, source="managed"):
    item = letter * 32
    repo = f"example/{letter}-GGUF"
    file = f"{letter}-Q4_K_M.gguf"
    settings = dict(mode="managed", engine="llama", preset="custom", alias=letter, model=repo, revision=letter * 40,
                    quant="Q4_K_M", model_file=file, projector="auto", vision=False,
                    weights_id=item if source != "managed" else "")
    return dict(id=item, engine="llama", source=source, repo=repo, files=[file], complete=True, usable=True,
                bytes=2048, revision=letter * 40, quant="Q4_K_M", projector="", settings=settings)


async def test_queue_resolved_from_fresh_inventory_and_remote_only_managed(app, wire, ready, monkeypatch):
    local, _ = ready
    start = AsyncMock()
    monkeypatch.setattr(local.benchmark, "start", start)
    inventory = [_model(x) for x in "abc"]
    monkeypatch.setattr(service, "_inventory", lambda: inventory.copy())
    save(PAIR)
    async with connection(app) as http:
        headers = await headers_for(http)
        [row] = (await http.get(LIST)).json()["devices"]
        ids = [item["id"] for item in inventory]
        body = dict(REQUEST, model_ids=ids, config_stamp=row["snapshot"]["config_stamp"])
        action = dict(device=PAIR_ID, binding=row["binding"], method="POST", path="/local/benchmark", body=body)
        inventory.pop()
        assert (await http.post(BENCH, headers=headers, json=body)).status_code == 409
        inventory.append(_model("c", "folder"))
        assert (await http.post(CONTROL, headers=headers, json=action)).status_code in (403, 409)
        start.assert_not_awaited()
        assert (await http.post(BENCH, headers=headers, json=body)).status_code == 200
        inventory[-1] = _model("c")
        assert (await http.post(CONTROL, headers=headers, json=action)).status_code == 200
        assert start.await_args_list == [call("optimize", True, target_context=16001, model_ids=ids, remote=remote)
                                         for remote in (False, True)]


@pytest.mark.parametrize("tune_kv", [False, True])
async def test_compare_restores_then_applies_only_the_current_winner_offline(monkeypatch, tune_kv):
    host = dict(platform="Windows", arch="x86_64", ram_gb=256, ram_available_gb=220,
                disk_free_gb=100, installed_engines={"llama": Worker.version})
    other = Config(mode="managed", preset="qwen4-35b-a3b")
    extra = _model("b")
    file = "extra-UD-Q4_K_M.gguf"
    extra.update(repo=other.resolve("llama"), quant=other.llama_quant, files=[file])
    extra["settings"].update(model=extra["repo"], preset=other.preset, quant=extra["quant"], model_file=file)
    starts = []
    mismatch = {}
    cached = True

    class Engine(Worker):
        async def start(self, config, engine, **options):
            starts.append((config, options.get("offline", False), options["update"]))
            await super().start(config, engine, **options)
            self.revision = config.revision or "e" * 40
            self.effective = runtime_options.requested(config, engine, self.accelerator)
            if config.context == REQUEST["target_context"]:
                self.effective.update(mismatch)
                if mismatch.get("kv_k", "") is None:
                    self.effective.pop("kv_k")

    async def measure(worker, config, engine, *, context, parallel, progress):
        rate = 200 if config.preset == other.preset else 50 if config.tuning.get("batch") == 512 else 25
        if config.preset != other.preset and config.tuning.get("kv_v") == "q8_0":
            rate = 100
        count = context - 128 if context else 42
        return dict(generation_tps=rate, throughput_tps=rate, total_ms=500, ttft_ms=10, prompt_tokens=count,
                    completion_tokens=12, retained=True if context else None,
                    verified_context=count if context else None)

    checks = dict.fromkeys(quality.CHECKS, True)
    answers = dict(quality_passed=len(checks), quality_total=len(checks), quality_checks=checks,
                   quality_version=quality.VERSION)
    monkeypatch.setattr(quality, "evaluate", AsyncMock(return_value=answers))
    monkeypatch.setattr(workload, "measure", measure)
    monkeypatch.setattr(managed, "Managed", Engine)
    monkeypatch.setattr(telemetry, "sample", lambda benchmark=False: {"pressure": "normal"})
    monkeypatch.setattr(hardware, "detect", host.copy)
    monkeypatch.setattr(service, "_inventory", lambda: [extra])
    monkeypatch.setattr(weights, "cached", lambda config, engine, root: cached or not config.revision)
    async with page() as (http, headers, local):
        original = Config(mode="managed", auto_update=True, tuning=dict(kv_k="f16", kv_v="f16") if tune_kv else {})
        await local.change("save", settings=vars(original), confirm=True)
        assert (await http.post(API + "/start", headers=headers, json={"confirm": True})).status_code == 200
        initial = await settled(local)
        assert initial["verified"]
        stamp = initial["config_stamp"]
        runtime = profiles.last_working()
        request = dict(REQUEST, config_stamp=stamp, model_ids=[extra["id"]])
        if tune_kv:
            request["tune_kv"] = True
        response = await http.post(BENCH, headers=headers, json=request)
        assert response.status_code == 200, response.text
        await asyncio.wait_for(local.benchmark._task, 60)
        current = (await http.get(API)).json()
        bench = current["benchmark"]
        assert bench["state"] == "complete" and bench["best_id"], bench["message"]
        assert current["verified"] and Config.load() == local.config == original
        assert profiles.last_working() == starts[-1][0] == runtime
        assert current["plan"]["context"]["verified"] is None
        by_id = {row["id"]: row for row in bench["results"]}
        best = by_id[bench["best_id"]]
        queued = next(row for row in by_id.values() if row["model_index"] == 2 and row["validated"])
        assert queued["metrics"]["generation_tps"] > best["metrics"]["generation_tps"]
        assert best["model_index"] == 1
        if tune_kv:
            assert best["settings"]["tuning"]["kv_v"] == "q8_0" and bench["tune_kv"] is True
        else:
            assert best["settings"]["tuning"]["batch"] == 512
        apply = dict(id=best["id"], confirm=True, config_stamp=stamp)
        before = len(starts)
        for bad in (dict(id=best["id"], confirm=True), dict(apply, config_stamp="0" * 64), dict(apply, confirm=False),
                    dict(apply, id=queued["id"]), dict(apply, id=bench["baseline_id"]), dict(apply, id="missing")):
            assert (await http.post(APPLY, headers=headers, json=bad)).status_code == 409
        if tune_kv:
            snapshot = local.benchmark.snapshot
            for change in ({"tune_kv": False}, {"run_id": "old"}):
                with monkeypatch.context() as patch:
                    patch.setattr(local.benchmark, "snapshot", lambda: {**snapshot(), **change})
                    assert (await http.post(APPLY, headers=headers, json=apply)).status_code == 409
        cached = False
        assert (await http.post(APPLY, headers=headers, json=apply)).status_code == 409
        cached = True
        host["cpu"] = "changed"
        assert (await http.post(APPLY, headers=headers, json=apply)).status_code == 409
        host.pop("cpu")
        assert len(starts) == before and local.state == "ready"
        host["ram_available_gb"] = None
        assert (await http.post(APPLY, headers=headers, json=apply)).status_code == 200
        restored = await settled(local)
        assert restored["verified"] and restored["failures"][0]["code"] == "local_memory"
        assert len(starts) == before + 1 and starts[-1][0] == runtime
        host["ram_available_gb"] = 220
        for mismatch in ({"context": 16000}, {"kv_k": None} if tune_kv else {"batch": 1024}):
            assert (await http.post(APPLY, headers=headers, json=apply)).status_code == 200
            restored = await settled(local)
            assert restored["verified"] and "Restored" in restored["message"] and not restored["fallback"]
            assert restored["failures"][0]["code"] == "local_validation"
            assert starts[-1][0] == profiles.last_working() == runtime and local.config == Config.load() == original
        mismatch = {}
        assert (await http.post(APPLY, headers=headers, json=apply)).status_code == 200
        live = await settled(local)
        chosen = runtime.updated({"context": 16001, "tuning": best["settings"]["tuning"]})
        assert live["verified"] and local.config == Config.load() == profiles.last_working() == chosen
        assert live["config_stamp"] != stamp and live["plan"]["context"]["verified"] == 16001 - 128
        assert "benchmark" not in live["plan"]["candidates"][0]
        for change in ({"workload": 1}, {"validated": False}, {"stale": True}, {"model_index": 2},
                       {"hardware": "other"}, {"settings": dict(best["settings"], tuning={})}):
            plan = planning.plan(chosen, dict(host, benchmarks=[dict(best, **change)]))
            assert plan["context"]["verified"] is None and "benchmark" not in plan["candidates"][0]
        assert all(offline and not update for _, offline, update in starts[1:])
        assert (await http.post(APPLY, headers=headers, json=apply)).status_code == 409
