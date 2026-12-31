"""Optimization owns one worker, not the hub or the dashboard connection."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse

from fakes import FakeBackend
from qwen_proxy.account_runtime import web_of
from qwen_proxy.chat_log import CHATS
from qwen_proxy.local import (
    adapter, hardware, managed, profiles, quality, runtime_options, service, telemetry, weights, workload,
)
from qwen_proxy.local.config import Config
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import get_settings
from test_local_devices import connection, page
from test_local_dispatch import (  # noqa: F401
    ALLOW, AUTO, BINDINGS, BODY, CHAT, CONFIG, DEVICE, MANUAL, MODEL, REVISION, peers,
)
from test_local_service import API, Worker, settled
from test_neura_optimize_api import BENCH, REQUEST
from test_provider_api import provider_state  # noqa: F401


def answer(text):
    return {"model": MODEL, "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


async def chat(http, body, headers, expected):
    result = await asyncio.wait_for(http.post(CHAT, json=body, headers=headers), 60)
    assert result.status_code == 200, result.text
    assert result.json()["choices"][0]["message"]["content"] == expected


def closing_dashboard(app):
    async def wrapped(scope, receive, send):
        async def write(message):
            # Closing an idle ASGI client alone does not interrupt a request.
            if scope["path"] == API and scope["method"] == "GET" and message["type"] == "http.response.body":
                raise asyncio.CancelledError
            await send(message)

        await app(scope, receive, write)

    return wrapped


async def check_routes(http, backend, peers, sent, cache):
    overview, infer = peers
    studio, desk = overview.return_value
    studio["binding"] = "a" * 64
    headers = {**MANUAL, BINDINGS: "studio:" + studio["binding"]}
    infer.return_value = JSONResponse(answer("studio reply"))

    for selection, status, code in [({}, 409, "local_busy"), ({DEVICE: "here"}, 503, "local_device")]:
        result = await asyncio.wait_for(http.post(CHAT, json=BODY, headers=selection), 60)
        assert result.status_code == status, result.text
        assert result.json()["error"]["code"] == code
    overview.assert_not_awaited()
    infer.assert_not_awaited()

    # A second, faster device is available, but the user picked only studio.
    studio["online"] = False
    result = await asyncio.wait_for(http.post(CHAT, json=BODY, headers=MANUAL), 60)
    assert result.status_code == 503 and desk["online"], result.text
    overview.assert_awaited_once_with()
    infer.assert_not_awaited()
    studio["online"] = True
    # With a dashboard binding, overview probes only the named device.
    overview.return_value = [studio]
    stale = {**MANUAL, BINDINGS: "studio:" + "b" * 64}
    result = await asyncio.wait_for(http.post(CHAT, json=BODY, headers=stale), 60)
    assert result.status_code == 409, result.text
    infer.assert_not_awaited()
    await chat(http, BODY, headers, "studio reply")
    overview.assert_awaited_with(bindings={"studio": studio["binding"]})
    infer.assert_awaited_once_with("studio", dict(BODY, stream=False), automatic=False, expected=studio)
    assert not backend.requests and not sent
    assert await CHATS.records_apart() == [] and web_of(backend).cache.health() == cache
    log = await http.get("/ui/api/requests")
    assert log.status_code == 200 and log.json()["requests"] and "SECRET" not in log.text

    await check_cloud(http, backend)
    assert not sent and infer.await_count == 1


async def check_cloud(http, backend):
    cloud = {"model": "qwen4-max", "messages": [{"role": "user", "content": "cloud only"}]}
    await chat(http, cloud, {}, "ok")
    request = backend.requests[-1]
    assert request.model == cloud["model"] and request.messages == cloud["messages"]


async def check_recovery(http, backend, peers, sent):
    overview, infer = peers
    [studio] = overview.return_value
    bound = {**MANUAL, BINDINGS: "studio:" + studio["binding"]}
    await check_cloud(http, backend)
    for headers in (MANUAL, bound):
        await chat(http, BODY, headers, "studio reply")
        infer.assert_awaited_with("studio", dict(BODY, stream=False), automatic=False, expected=studio)
    for headers in ({}, {DEVICE: "here"}, {**AUTO, ALLOW: "here,studio"}, {**AUTO, ALLOW: "studio"}):
        result = await asyncio.wait_for(http.post(CHAT, json=BODY, headers=headers), 60)
        assert result.status_code == 409 and result.json()["error"]["code"] == "local_stale", result.text
    stale = {**MANUAL, BINDINGS: "studio:" + "b" * 64}
    assert (await http.post(CHAT, json=BODY, headers=stale)).status_code == 409
    studio["allow_inference"] = False
    assert (await http.post(CHAT, json=BODY, headers=bound)).status_code == 403
    studio["allow_inference"] = True
    assert not sent and len(backend.requests) == 2 and infer.await_count == 3


@pytest.mark.parametrize("pause", ["measuring", "restarting"])
async def test_background_optimization_leaves_cloud_and_selected_peer_available(pause, peers, monkeypatch):
    entered, cancelled = asyncio.Event(), asyncio.Event()
    restoring, release = asyncio.Event(), asyncio.Event()
    starts, sent = [], []

    async def hold():
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class Engine(Worker):
        revision = REVISION

        async def start(self, config, engine, **options):
            starts.append((self, config))
            if cancelled.is_set() and config == CONFIG:
                restoring.set()
                await release.wait()
            if pause == "restarting" and config != CONFIG and len(starts) == 3:
                await hold()
            await super().start(config, engine, **options)
            self.requested = self.effective = runtime_options.requested(config, engine, self.accelerator)

    async def measure(worker, config, engine, *, context, parallel, progress):
        if pause == "measuring":
            await hold()
        count = context - 128 if context else 42
        return dict(generation_tps=25, throughput_tps=25, total_ms=500, ttft_ms=10, prompt_tokens=count,
                    completion_tokens=12, retained=True if context else None, verified_context=count if context else None)

    async def complete(url, body, **options):
        sent.append((url, body["model"]))
        yield answer("restored reply")

    host = dict(platform="Windows", arch="x86_64", ram_gb=256, ram_available_gb=220,
                disk_free_gb=100, installed_engines={"llama": Worker.version})
    checks = dict.fromkeys(quality.CHECKS, True)
    scores = dict(quality_passed=len(checks), quality_total=len(checks), quality_checks=checks,
                  quality_version=quality.VERSION)
    monkeypatch.setattr(quality, "evaluate", AsyncMock(return_value=scores))
    monkeypatch.setattr(hardware, "detect", host.copy)
    monkeypatch.setattr(telemetry, "sample", lambda benchmark=False: {"pressure": "normal"})
    monkeypatch.setattr(service, "_inventory", list)
    monkeypatch.setattr(weights, "cached", lambda config, engine, root: True)
    monkeypatch.setattr(managed, "Managed", Engine)
    monkeypatch.setattr(workload, "measure", measure)
    monkeypatch.setattr(adapter, "complete", complete)
    get_settings().fallback_models = "qwen4-max"
    CONFIG.save()
    backend = FakeBackend()
    app = create_app(lambda: backend)
    local = app.state.providers.local
    async with app.router.lifespan_context(app):
        async with connection(closing_dashboard(app)) as dashboard:
            headers = await page(dashboard)
            start = await dashboard.post(API + "/start", headers=headers, json={"confirm": True})
            assert start.status_code == 200, start.text
            initial = await settled(local)
            assert initial["verified"], initial["message"]
            cache = web_of(backend).cache.health()
            body = dict(REQUEST, config_stamp=initial["config_stamp"])
            response = await asyncio.wait_for(dashboard.post(BENCH, headers=headers, json=body), 60)
            assert response.status_code == 200, response.text
            run = response.json()["benchmark"]
            assert run["busy"] and run["run_id"], run["message"]
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(dashboard.get(API), 60)

        waiting = asyncio.create_task(entered.wait())
        try:
            await asyncio.wait({waiting, local.benchmark._task}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
            assert entered.is_set() and local.benchmark.busy, local.benchmark.snapshot()
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        assert all(not worker.running for worker, _ in starts[:-1])
        worker, trial = starts[-1]
        assert worker.running == (pause == "measuring") and trial.context == REQUEST["target_context"]
        async with connection(app) as client:
            await check_routes(client, backend, peers, sent, cache)
        async with connection(app) as reopened:
            current = (await reopened.get(API)).json()
            bench = current["benchmark"]
            assert bench["busy"] and bench["state"] == "running" and bench["run_id"] == run["run_id"]
            assert bench["progress"]["index"] == (1 if pause == "measuring" else 2)
            assert not current["active"] and not current["queued"] and not current["samples"]
            cancel = asyncio.create_task(reopened.post(BENCH + "/cancel", headers=await page(reopened), json={}))
            try:
                await asyncio.wait_for(restoring.wait(), 60)
                assert local._controls.locked() and local.benchmark.busy
                await check_recovery(reopened, backend, peers, sent)
                assert not cancel.done()
            finally:
                release.set()
                response = await asyncio.wait_for(cancel, 60)
            assert response.status_code == 200, response.text
            restored = response.json()
            bench = restored["benchmark"]
            assert cancelled.is_set() and not bench["busy"] and bench["state"] == "cancelled" and not bench["best_id"]
            assert restored["verified"] and restored["config_stamp"] == initial["config_stamp"]
            assert not worker.running and starts[-1] == (local._worker, CONFIG)
            assert profiles.last_working() == Config.load() == CONFIG
            await chat(reopened, BODY, {}, "restored reply")
            async with local._controls:
                assert (await reopened.post(CHAT, json=BODY, headers=MANUAL)).status_code == 409
            await chat(reopened, BODY, MANUAL, "studio reply")
            assert sent == [(Worker.url, Worker.model)] and len(backend.requests) == 2 and peers[1].await_count == 4
    assert all(not worker.running for worker, _ in starts)
