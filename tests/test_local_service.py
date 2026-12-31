"""Local controls through the dashboard and service. No real hardware probe, server or download."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from fakes import FakeBackend
from qwen_proxy.local import config, hardware, managed, planning, runtime_options, telemetry, transport, weights
from qwen_proxy.local.config import Config
from qwen_proxy.local.service import LocalService
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, config_dir, set_settings

API = "/ui/api/local"
BASE = "http://127.0.0.1:8090"
PEER = "http://10.77.0.5:8090"
URL = "http://127.0.0.1:9123/v1"
IDS = ["vendor/Server-V2:Q4", "another"]
EXTERNAL = {"mode": "external", "url": URL, "model": IDS[0], "preset": "custom", "alias": "desk", "vision": True}
MANAGED = {"mode": "managed", "engine": "auto", "auto_update": True}


class Worker:
    running = stalled = failed = cannot_stop = False
    url = "http://127.0.0.1:9124"
    model = "/private/cache/SECRET/path"
    verified = True
    api_key = "SECRET-key"
    version = "b13810"
    notice = "Using a previous version."

    def __init__(self):
        self.entered = asyncio.Event()
        self.cancelled = self.stops = 0
        self.starts = []
        self.checks = []
        self.accelerators = []
        self.failures = []
        self.options = [("llama", "cpu")]
        self.probes = 0
        self.offline = []

    def plan(self, settings, hw):
        rows = []
        if settings.mode == "managed":
            for engine, accelerator in self.options:
                rows.append({"engine": engine, "accelerator": accelerator, "repo": settings.resolve(engine),
                             "eligible": True, "compatible": True, "installed": True, "format": engine,
                             "status": "installed", "code": "", "reason": ""})
        return {"candidates": rows, "suggested": {"context": settings.context}, "warnings": [], "breakdown": {}}

    async def start(self, settings, engine, *, accelerator, update, progress, offline=False):
        runtime_options.check(settings, engine, accelerator)
        self.offline.append(offline)
        self.accelerator = accelerator
        if engine != "llama":
            self.version = "1.0.0"
        elif self.starts and self.starts[-1][0] != "llama":
            self.version = "b13810"
        self.accelerators.append(accelerator)
        self.starts.append((engine, update, settings.auto_update))
        progress("Loading weights.")
        self.entered.set()
        self.running = True
        if self.stalled:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        if self.failed:
            raise RuntimeError("SECRET")
        if self.failures:
            raise ProviderError(self.failures.pop(0), "Server not supported.")

    async def stop(self):
        self.stops += 1
        if self.cannot_stop:
            raise RuntimeError("SECRET")
        self.running = False

    async def models(self, url, *, api_key=""):
        self.checks.append((url, api_key))
        return [self.model] if api_key else IDS


async def settled(service):
    async def wait():
        while service.state == "starting":
            await asyncio.sleep(0)

    await asyncio.wait_for(wait(), 60)
    return await service.snapshot()


_real_plan = planning.plan


@pytest.fixture(autouse=True)
def worker(monkeypatch):
    def detect():
        assert threading.current_thread() is not threading.main_thread()
        fake.probes += 1
        return {"recommended": "llama"}

    set_settings(Settings())
    fake = Worker()
    monkeypatch.setattr(hardware, "detect", detect)
    monkeypatch.setattr(telemetry, "sample", lambda: {})
    monkeypatch.setattr(planning, "plan", fake.plan)
    monkeypatch.setattr(managed, "Managed", lambda: fake)
    monkeypatch.setattr(transport, "models", fake.models)
    return fake


@asynccontextmanager
async def page(peer=False):
    if peer:
        set_settings(Settings(port=8090, wireguard="10.77.0.5/24"))
    server = create_app(FakeBackend)
    address = "10.77.0.9" if peer else "127.0.0.1"
    asgi = httpx.ASGITransport(app=server, client=(address, 9800))
    async with server.router.lifespan_context(server):
        async with httpx.AsyncClient(transport=asgi, base_url=PEER if peer else BASE) as http:
            token = (await http.get("/ui/api/session")).json()["token"]
            headers = {"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"}
            if peer:
                headers["Origin"] = PEER
            yield http, headers, server.state.providers.local
            assert server.state.backend is None


def snapshot(response):
    assert response.status_code == 200, response.text
    assert "SECRET" not in response.text
    data = response.json()
    assert data["presets"] == config.presets() and data["hardware"]["recommended"] == "llama"
    return data


@pytest.mark.parametrize("peer", [False, True])
async def test_only_trusted_dashboard_controls(peer, worker):
    async with page(peer) as (http, headers, local):
        forwarded = {**headers, "X-Forwarded-For": "127.0.0.1"}
        assert (await http.get(API, headers=forwarded)).status_code == 403
        assert (await http.get(API, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        missing = "Origin" if peer else "Sec-Fetch-Site"
        for bad in (forwarded, {**headers, "X-QP-Token": "wrong"}, {k: v for k, v in headers.items() if k != missing}):
            for path in ("", "/start", "/stop", "/update", "/check", "/plan", "/fallback", "/restart", "/restore",
                         "/download", "/detect", "/benchmark", "/benchmark/cancel", "/benchmark/apply"):
                assert (await http.post(API + path, headers=bad, json={})).status_code == 403
        assert (await http.post(API + "/run", headers=headers, json={})).status_code == 404
        assert (await http.post(API, headers=headers, content="{}")).status_code == 415
        for invalid in ([], {}, {"settings": []}, {"settings": {"SECRET": 1}}, {"settings": EXTERNAL, "confirm": 1},
                        {"settings": {**EXTERNAL, "url": BASE}}, {"settings": {**EXTERNAL, "url": "https://example.org"}}):
            response = await http.post(API, headers=headers, json=invalid)
            assert response.status_code == 400 and "SECRET" not in response.text
        for invalid in ({"url": None}, {"url": URL, "prompt": "SECRET"}):
            assert (await http.post(API + "/check", headers=headers, json=invalid)).status_code == 400
        assert local.cards() == [] and Config.load() == Config()
        assert snapshot(await http.post(API, headers=headers, json={"settings": EXTERNAL}))["state"] == "external"
        assert not worker.checks and not worker.starts


async def test_legacy_settings_off_discover_without_saving_and_external_cards(worker):
    folder = config_dir()
    folder.mkdir(parents=True, exist_ok=True)
    legacy = folder / "providers.json"
    legacy.write_text('{"local_enabled":true,"autostart":true}', encoding="utf8")
    async with page() as (http, headers, local):
        status = snapshot(await http.get(API))
        assert status["settings"] == asdict(Config()) and status["state"] == "off" and status["models"] == []
        assert not local.cards() and not worker.checks and not worker.starts
        with pytest.raises(ProviderError):
            local.target()
        probe = snapshot(await http.post(API + "/check", json={"url": URL}, headers=headers))
        assert probe["state"] == "off" and probe["models"] == IDS and worker.checks == [(URL, "")]
        assert Config.load() == Config() and not (folder / "local_inference.json").exists()
        saved = snapshot(await http.post(API, json={"settings": EXTERNAL}, headers=headers))
        assert saved["model_id"] == "local/desk" and saved["settings"] == asdict(Config.load())
    async with page() as (http, headers, local):
        assert local.target() == (Config.load(), URL, IDS[0]) and local.api_key == ""
        [card] = local.cards()
        assert card["id"] == "local/desk" and card["object"] == "model" and card["owned_by"] == "local"
        assert card["context_length"] == local.config.context and card["max_output_tokens"] == local.config.max_tokens
        assert card["capabilities"] == {"chat": True, "stream": True, "tools": True, "vision": True, "structured": False}
        assert snapshot(await http.get(API))["models"] == [] and worker.checks == [(URL, "")]
        assert snapshot(await http.post(API + "/check", json={}, headers=headers))["models"] == IDS
        assert worker.checks == [(URL, "")] * 2
        assert snapshot(await http.post(API, json={"settings": {"mode": "off"}}, headers=headers))["state"] == "off"
        assert not local.cards() and not worker.starts and Config.load().mode == "off"
        assert legacy.read_text(encoding="utf8") == '{"local_enabled":true,"autostart":true}'


async def test_managed_consent_launch_probe_and_autostart(worker):
    async with page() as (http, headers, local):
        for changes in (MANAGED, {"autostart": True}, {"auto_update": True}):
            refusal = await http.post(API, headers=headers, json={"settings": changes})
            assert refusal.status_code == 409 and refusal.json()["error"]["code"] == "needs_confirmation"
        assert Config.load().mode == "off"
        saved = snapshot(await http.post(API, headers=headers, json={"settings": MANAGED, "confirm": True}))
        assert saved["state"] == "stopped" and not local.cards() and not worker.starts
    async with page() as (http, headers, local):
        assert snapshot(await http.get(API))["state"] == "stopped" and not worker.starts
        for action in ("start", "update", "restart", "download", "restore"):
            assert (await http.post(f"{API}/{action}", headers=headers, json={})).status_code == 409
        worker.stalled = True
        start = snapshot(await http.post(API + "/start", headers=headers, json={"confirm": True}))
        assert start["state"] == "starting" and not local.cards()
        await asyncio.wait_for(worker.entered.wait(), 60)
        waiting = snapshot(await http.get(API))
        assert waiting["message"] == "Loading weights." and not waiting["verified"] and not local.cards()
        [row] = waiting["plan"]["candidates"]
        assert row["installed"] and row["running"] and not row["verified"]
        assert (await http.post(API + "/update", headers=headers, json={"confirm": True})).status_code == 409
        status = snapshot(await http.post(API + "/stop", headers=headers, json={}))
        assert status["state"] == "stopped" and worker.cancelled == 1
        worker.stalled = False
        worker.entered.clear()
        saved = snapshot(await http.post(API, headers=headers, json={"settings": {"autostart": True}, "confirm": True}))
        assert saved["state"] == "stopped" and worker.starts == [("llama", False, True)]
    async with page() as (http, headers, local):
        await settled(local)
        status = snapshot(await http.get(API))
        assert (status["state"], status["version"], status["message"]) == ("ready", worker.version, worker.notice)
        assert local.target() == (Config.load(), worker.url, worker.model) and local.api_key == worker.api_key
        assert local.cards()[0]["id"] == status["model_id"] and not worker.checks
        for options, models in (({}, [local.config.model_id]), ({"url": URL}, IDS)):
            assert snapshot(await http.post(API + "/check", headers=headers, json=options))["models"] == models
        assert worker.checks == [(worker.url, worker.api_key), (URL, "")]
        snapshot(await http.post(API + "/update", headers=headers, json={"confirm": True}))
        assert (await settled(local))["state"] == "ready"
        assert worker.starts == [("llama", False, True)] * 2 + [("llama", True, True)]
    assert not worker.running and local.api_key == "" and local.cards() == []


async def test_failed_start_unexpected_exit_stop_failure_and_recovery(worker):
    local = LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    worker.failed = True
    await local.change("start", confirm=True)
    await asyncio.wait_for(worker.entered.wait(), 60)
    status = await local.snapshot()
    assert status["state"] == "error" and "SECRET" not in str(status) and local.cards() == []
    worker.failed = False
    await local.change("start", confirm=True)
    assert (await settled(local))["verified"] and local.cards()
    worker.running = False
    assert (await local.snapshot())["state"] == "error" and not local.cards() and not local.api_key
    await local.change("start", confirm=True)
    assert (await settled(local))["verified"] and local.cards()
    worker.cannot_stop = True
    with pytest.raises(ProviderError) as error:
        await local.change("save", settings={"mode": "off"})
    assert "SECRET" not in str(error.value) and Config.load().mode == "managed" and not local.cards()
    worker.cannot_stop = False
    await local.change("save", settings={"mode": "off"})
    assert not worker.running and (await local.snapshot())["state"] == "off"
    await local.close()


async def test_cancelled_saves_keep_the_lock_and_refuse_new_turns(monkeypatch):
    local = LocalService()
    await local.change("save", settings=EXTERNAL)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    save = Config.save
    writes = []

    def wait(self):
        writes.append(self)
        if len(writes) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(60)
        save(self)

    monkeypatch.setattr(Config, "save", wait)
    first = asyncio.create_task(local.change("save", settings={"context": 4096}))
    try:
        await asyncio.wait_for(entered.wait(), 60)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(local.change("save", settings={"timeout": 45}))
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(writes) == 1 and not second.done() and not local.cards()
        with pytest.raises(ProviderError):
            local.target()
    finally:
        release.set()
    await second
    assert len(writes) == 2 and local.config == Config.load() == Config().updated({**EXTERNAL, "context": 4096, "timeout": 45})

    def deny(*args):
        raise PermissionError("SECRET")

    monkeypatch.setattr(config, "_write_atomic", deny)
    with pytest.raises(ProviderError) as error:
        await local.change("save", settings={"mode": "off"})
    assert "SECRET" not in str(error.value) and local.config == Config.load() and local.cards()
    await local.close()


async def test_status_shares_one_probe_and_only_keeps_bounded_performance_data(monkeypatch, worker):
    probes = []
    detect = hardware.detect

    def count():
        probes.append(1)
        return detect()

    monkeypatch.setattr(hardware, "detect", count)
    local = LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    worker.stalled = True
    await local.change("start", confirm=True)
    await asyncio.gather(*(local.snapshot() for _ in range(8)))
    await asyncio.wait_for(worker.entered.wait(), 60)
    before = int(time.time())
    for index in range(200):
        local.record(model=local.config.model_id, duration_ms=index, first_ms=None, prompt=12, completion=None, ok=False)
    local.record(model=local.config.model_id, duration_ms=300, first_ms=10, prompt=None, completion=5, ok=True)
    samples = (await local.snapshot())["samples"]
    assert len(samples) == 120 and samples[0]["duration_ms"] == 81 and not samples[-2]["ok"]
    at = samples[-1]["at"]
    assert before <= at <= int(time.time())
    assert samples[-1] == {"at": at, "model": local.config.model_id, "duration_ms": 300, "first_ms": 10,
                           "prompt": None, "completion": 5, "ok": True}
    assert probes == [1] and not worker.checks
    await local.close()
    assert worker.cancelled == 1 and not worker.running and not local.cards()
    assert (await LocalService().snapshot())["samples"] == []


async def test_managed_turn_holds_the_service_and_records_counts_not_content(monkeypatch, worker):
    from qwen_proxy.local import adapter

    entered, release = asyncio.Event(), asyncio.Event()

    async def complete(url, payload, *, timeout, stream, api_key):
        assert url == worker.url and api_key == worker.api_key
        assert payload["model"] == worker.model
        entered.set()
        await release.wait()
        yield {"choices": [{"index": 0, "message": {"role": "assistant", "content": "SECRET reply"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}}

    monkeypatch.setattr(adapter, "complete", complete)
    async with page() as (http, headers, local):
        await local.change("save", settings=MANAGED, confirm=True)
        await local.change("start", confirm=True)
        await settled(local)
        [card] = (await http.get("/v1/models?provider=local")).json()["data"]
        body = {"model": card["id"], "messages": [{"role": "user", "content": "SECRET prompt"}]}
        turn = asyncio.create_task(http.post("/v1/chat/completions", json=body))
        try:
            await asyncio.wait_for(entered.wait(), 60)
            assert snapshot(await http.get(API))["active"] == 1
            for path, options in (("", {"settings": {"mode": "off"}}), ("/stop", {}), ("/update", {"confirm": True})):
                assert (await http.post(API + path, headers=headers, json=options)).status_code == 409
            assert worker.running and Config.load().mode == "managed"
        finally:
            release.set()
            result = await turn
        assert result.status_code == 200, result.text
        status = snapshot(await http.get(API))
        [sample] = status["samples"]
        assert sample["ok"] and sample["prompt"] == 8 and sample["completion"] == 2
        assert sample["model"] == card["id"] and status["active"] == 0
        assert snapshot(await http.post(API + "/stop", headers=headers, json={}))["state"] == "stopped"


async def test_disconnected_stop_keeps_ownership_until_the_worker_exits(monkeypatch, worker):
    local = LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    await local.change("start", confirm=True)
    await settled(local)
    stopping, release = asyncio.Event(), asyncio.Event()
    stop = worker.stop

    async def delayed():
        stopping.set()
        await release.wait()
        await stop()

    monkeypatch.setattr(worker, "stop", delayed)
    task = asyncio.create_task(local.change("stop"))
    try:
        await asyncio.wait_for(stopping.wait(), 60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await local.snapshot())["state"] == "stopping" and not local.cards()
        saving = asyncio.create_task(local.change("save", settings={"mode": "off"}))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not saving.done() and worker.running
    finally:
        release.set()
    await saving
    assert local.config.mode == "off" and worker.stops == 1 and not worker.running
    await local.close()


async def test_plan_is_a_trusted_dry_run_and_never_guesses_external_hardware(worker):
    async with page() as (http, headers, local):
        for bad in ({}, {"settings": 1}, {"settings": {"model": "../file"}}, {"settings": MANAGED, "confirm": True}):
            assert (await http.post(API + "/plan", json=bad, headers=headers)).status_code == 400
        result = await http.post(API + "/plan", json={"settings": {**MANAGED, "context": 4096}}, headers=headers)
        assert result.status_code == 200
        preview = result.json()
        assert set(preview) == {"hardware", "plan"} and preview["hardware"]["scope"] == "proxy"
        assert preview["plan"]["suggested"]["context"] == 4096
        [row] = preview["plan"]["candidates"]
        assert not row["running"] and not row["verified"] and row["installed"] and row["status"] != "ready"
        assert local.config == Config() and not (config_dir() / "local_inference.json").exists()
        external = {**EXTERNAL, "tools": False, "structured": True}
        status = snapshot(await http.post(API, json={"settings": external}, headers=headers))
        assert status["hardware"]["scope"] == "proxy" and not status["verified"] and not status["accelerator"]
        assert local.cards()[0]["capabilities"] == {"chat": True, "stream": True, "vision": True,
                                                   "tools": False, "structured": True}
        assert not worker.starts and not worker.checks and worker.probes == 1
        local._expires = 0
        await local.snapshot()
        assert worker.probes == 2
        await local.change("save", settings={**MANAGED, "model": "", "preset": Config().preset}, confirm=True)
        worker.stalled = True
        await local.change("start", confirm=True)
        await asyncio.wait_for(worker.entered.wait(), 60)
        assert worker.probes == 3


async def test_no_ready_or_delivery_without_verified_inference(worker):
    local = LocalService()
    worker.verified = False
    await local.change("save", settings=MANAGED, confirm=True)
    await local.change("start", confirm=True)
    status = await settled(local)
    assert status["state"] == "error" and status["error_code"] == "local_validation" and not status["verified"]
    assert not worker.running and not local.cards() and not local.api_key and not local.version
    assert not status["plan"]["candidates"][0]["running"]
    with pytest.raises(ProviderError):
        local.target()
    worker.verified = True
    await local.change("start", confirm=True)
    live = await settled(local)
    assert live["verified"] and live["plan"]["candidates"][0]["status"] == "ready"
    assert live["accelerator"] == "cpu" and local.engine == "llama" and local.version == worker.version
    worker.verified = False
    assert (await local.snapshot())["state"] == "error" and not local.cards()
    await local.close()


async def test_auto_keeps_same_weights_and_records_each_failed_backend(worker):
    worker.options = [("llama", "cuda"), ("vllm", "cuda"), ("llama", "vulkan"), ("llama", "cpu")]
    worker.failures = ["local_build", "local_accelerator"]
    local = LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    await local.change("start", confirm=True)
    live = await settled(local)
    assert live["verified"] and live["accelerator"] == "cpu" and live["fallback"] is None
    assert worker.accelerators == ["cuda", "vulkan", "cpu"] and worker.stops == 2
    assert worker.starts == [("llama", False, True)] * 3
    assert live["failures"] == [{"engine": "llama", "accelerator": device, "code": code, "message": "Server not supported."}
                                for device, code in (("cuda", "local_build"), ("vulkan", "local_accelerator"))]
    cuda, _, vulkan, cpu = live["plan"]["candidates"]
    assert cuda["code"] == "local_build" and vulkan["code"] == "local_accelerator"
    assert not cuda["running"] and not cuda["verified"] and cpu["verified"] and cpu["running"]
    await local.close()


@pytest.mark.parametrize("failure", ["local_architecture", "local_format"])
async def test_other_repo_and_engine_require_matching_one_time_consent(worker, failure):
    worker.options = [("mlx", "metal"), ("llama", "metal")]
    worker.failures = [failure]
    async with page() as (http, headers, local):
        await local.change("save", settings=MANAGED, confirm=True)
        await local.change("start", confirm=True)
        state = await settled(local)
        assert state["state"] == "error" and state["error_code"] == failure and not local.cards()
        proposal = state["fallback"]
        assert proposal["offer"]
        target = {"engine": "llama", "accelerator": "metal", "repo": local.config.resolve("llama")}
        assert proposal == {**target, "offer": proposal["offer"]}
        assert worker.starts == [("mlx", False, True)] and worker.stops == 1
        accept = {**proposal, "confirm": True}
        for bad in ({"confirm": True}, proposal, {**target, "confirm": True}, {**accept, "offer": "stale"},
                    {**accept, "engine": "vllm"}, {**accept, "repo": "other/model"},
                    {**accept, "accelerator": "cpu"}, {**accept, "confirm": 1}):
            assert (await http.post(API + "/fallback", json=bad, headers=headers)).status_code in (400, 409)
        assert not worker.running and len(worker.starts) == 1
        snapshot(await http.post(API + "/fallback", json=accept, headers=headers))
        live = await settled(local)
        assert live["verified"] and live["engine"] == "llama" and live["fallback"] is None
        assert live["failures"][0]["code"] == failure and Config.load() == Config().updated(MANAGED)
        assert (await http.post(API + "/fallback", json=accept, headers=headers)).status_code == 409
        assert worker.running and len(worker.starts) == 2


async def test_fallback_rechecks_availability_and_expires_on_stop(worker):
    local = LocalService()
    await local.change("save", settings={**MANAGED, "engine": "mlx"}, confirm=True)
    worker.options = [("mlx", "metal"), ("llama", "metal")]
    worker.failures = ["local_build", "local_build"]
    await local.change("start", confirm=True)
    proposal = (await settled(local))["fallback"]
    worker.options.pop()
    with pytest.raises(ProviderError) as stale:
        await local.change("fallback", fallback=proposal, confirm=True)
    assert stale.value.code == "local_stale" and not (await local.snapshot())["fallback"]
    worker.options.append(("llama", "metal"))
    await local.change("start", confirm=True)
    fresh = (await settled(local))["fallback"]
    assert fresh != proposal and fresh["engine"] == proposal["engine"]
    await local.change("stop")
    with pytest.raises(ProviderError):
        await local.change("fallback", fallback=fresh, confirm=True)
    assert len(worker.starts) == 2 and not worker.running
    await local.close()


@pytest.mark.parametrize("code", ["local_download", "local_disk", "local_install", "local_load", "local_validation"])
async def test_no_speculative_retry_on_storage_or_inference_error(code, worker):
    local = LocalService()
    worker.options = [("llama", "cuda"), ("llama", "cpu")]
    worker.failures = [code]
    await local.change("save", settings=MANAGED, confirm=True)
    await local.change("start", confirm=True)
    status = await settled(local)
    assert status["state"] == "error" and status["error_code"] == code and status["fallback"] is None
    assert worker.accelerators == ["cuda"] and not local.cards()
    await local.close()


@pytest.mark.parametrize("installation,status", [("outdated", "update_required"), ("incomplete", "repair_required")])
async def test_real_plan_repairs_or_upgrades_before_ready(installation, status, monkeypatch, worker):
    host = {"platform": "Windows", "arch": "x86_64", "ram_gb": 64, "disk_free_gb": 250,
            "installed_engines": {"llama": "b11111"} if installation == "outdated" else {},
            "engine_status": {"llama": installation}, "recommended": "llama"}
    monkeypatch.setattr(hardware, "detect", lambda: host)
    monkeypatch.setattr(planning, "plan", _real_plan)
    async with page() as (http, headers, local):
        settings = {**MANAGED, "auto_update": False}
        plan = (await http.post(API + "/plan", headers=headers, json={"settings": settings})).json()["plan"]
        row = plan["candidates"][0]
        assert row["eligible"] and row["status"] == status and not row["running"] and not row["verified"]
        await local.change("save", settings=settings, confirm=True)
        worker.version = "b11111"
        await local.change("start", confirm=True)
        failed = await settled(local)
        assert failed["error_code"] == "local_build" and not failed["verified"] and not local.cards()
        assert failed["plan"]["candidates"][0]["recovery"]
        worker.version = row["minimum"]
        host.update(installed_engines={"llama": worker.version}, engine_status={"llama": "installed"})
        await local.change("start", confirm=True)
        live = await settled(local)
        assert live["verified"] and live["plan"]["candidates"][0]["status"] == "ready"
        row = live["plan"]["candidates"][0]
        assert row["code"] == "" and "verified" in row["reason"].lower()
        worker.notice = "The update failed to start. Using the previous engine."
        await local.change("update", confirm=True)
        restored = await settled(local)
        assert restored["version"] == row["minimum"] and restored["verified"] and restored["message"] == worker.notice
        assert worker.starts[-1] == ("llama", True, False)
        await local.change("stop")
        stopped = snapshot(await http.get(API))
        assert stopped["plan"]["candidates"][0]["status"] != "ready" and not stopped["verified"]


async def test_real_plan_memory_override_requires_consent(monkeypatch, worker):
    host = {"platform": "Windows", "arch": "x86_64", "ram_gb": 8, "disk_free_gb": 250}
    monkeypatch.setattr(hardware, "detect", lambda: host)
    monkeypatch.setattr(planning, "plan", _real_plan)
    local = LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    await local.change("start", confirm=True)
    assert (await settled(local))["error_code"] == "local_memory" and not worker.starts
    with pytest.raises(ProviderError):
        await local.change("save", settings={"memory_override": True})
    await local.change("save", settings={"memory_override": True}, confirm=True)
    await local.change("start", confirm=True)
    assert (await settled(local))["verified"] and worker.accelerators == ["cpu"]
    await local.close()


async def test_cache_probe_is_per_plan_not_per_hardware_snapshot(monkeypatch, worker):
    host = {"platform": "Windows", "arch": "x86_64", "ram_gb": 64, "disk_free_gb": 1,
            "installed_engines": {"llama": worker.version}, "recommended": "llama"}
    saved = Config().updated({**MANAGED, "engine": "llama", "autostart": True})
    hits = []

    def cached(settings, engine, root):
        assert threading.current_thread() is not threading.main_thread()
        assert root == config_dir().absolute() / "local-inference" / engine
        if settings == saved and engine == "llama":
            hits.append(settings)
            return True
        return False

    monkeypatch.setattr(hardware, "detect", lambda: host)
    monkeypatch.setattr(planning, "plan", _real_plan)
    monkeypatch.setattr(weights, "cached", cached)
    local = LocalService()
    preview = await local.preview(asdict(saved))
    assert preview["plan"]["candidates"][0]["eligible"] and hits
    for change in ({"quant": "Q8_0"}, {"vision": True}):
        other = await local.preview({**asdict(saved), **change})
        assert other["plan"]["candidates"][0]["code"] == "local_disk"
    await local.change("save", settings=asdict(saved), confirm=True)
    assert (await local.snapshot())["plan"]["candidates"][0]["eligible"]
    assert "weights_cached" not in host
    local.start_lifespan()
    assert (await settled(local))["verified"] and len(worker.starts) == 1
    await local.change("stop")
    monkeypatch.setattr(weights, "cached", lambda *args: False)
    assert (await local.snapshot())["plan"]["candidates"][0]["code"] == "local_disk"
    await local.close()


async def test_approved_alternatives_keep_history_without_repeating_downloads(worker):
    worker.options = [("mlx", "metal"), ("llama", "metal"), ("vllm", "cuda"), ("llama", "cpu"), ("llama", "cpu")]
    worker.failures = ["local_build", "local_architecture", "local_memory", "local_format"]
    async with page() as (http, headers, local):
        await local.change("save", settings={**MANAGED, "engine": "mlx"}, confirm=True)
        await local.change("start", confirm=True)
        first = (await settled(local))["fallback"]
        assert first["engine"] == "llama" and worker.accelerators == ["metal"]
        snapshot(await http.post(API + "/fallback", json={**first, "confirm": True}, headers=headers))
        second = (await settled(local))["fallback"]
        assert second and second["engine"] == "vllm" and worker.accelerators == ["metal", "metal", "cpu"]
        assert (await http.post(API + "/fallback", json={**first, "confirm": True}, headers=headers)).status_code == 409
        snapshot(await http.post(API + "/fallback", json={**second, "confirm": True}, headers=headers))
        final = await settled(local)
        assert final["fallback"] is None and final["state"] == "error" and not local.cards()
        assert [row["code"] for row in final["failures"]] == [
            "local_build", "local_architecture", "local_memory", "local_format"]
        assert worker.accelerators == ["metal", "metal", "cpu", "cuda"] and worker.stops == 4
        assert Config.load().engine == "mlx"


async def test_explicit_accelerator_and_engine_need_new_approval_after_a_settings_change(monkeypatch, worker):
    host = {"platform": "Darwin", "arch": "arm64", "ram_gb": 64, "metal_available": True,
            "disk_free_gb": 250, "recommended": "mlx"}
    monkeypatch.setattr(hardware, "detect", lambda: host)
    monkeypatch.setattr(planning, "plan", _real_plan)
    worker.failures = ["local_build", "local_build", "local_accelerator"]
    async with page() as (http, headers, local):
        await local.change("save", settings={**MANAGED, "engine": "mlx", "accelerator": "metal"}, confirm=True)
        await local.change("start", confirm=True)
        first = (await settled(local))["fallback"]
        await local.change("save", settings={"vision": True}, confirm=True)
        await local.change("start", confirm=True)
        second = (await settled(local))["fallback"]
        assert first["repo"] == second["repo"] and first["engine"] == second["engine"] == "llama"
        assert (await http.post(API + "/fallback", json={**first, "confirm": True}, headers=headers)).status_code == 409
        assert worker.starts == [("mlx", False, True)] * 2
        await local.change("fallback", fallback=second, confirm=True)
        third = (await settled(local))["fallback"]
        assert third["accelerator"] == "cpu" and worker.accelerators == ["metal"] * 3
        await local.change("fallback", fallback=third, confirm=True)
        live = await settled(local)
        assert live["verified"] and live["engine"] == "llama" and live["accelerator"] == "cpu"
        [row] = [r for r in live["plan"]["candidates"] if r["verified"]]
        assert row["engine"] == "llama" and row["accelerator"] == "cpu" and row["installed"]
        assert Config.load() == local.config and local.config.engine == "mlx" and local.config.accelerator == "metal"


async def test_changed_fallback_ranking_requires_review_again(worker):
    worker.options = [("mlx", "metal"), ("llama", "metal"), ("llama", "cpu")]
    worker.failures = ["local_build"]
    local = LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    await local.change("start", confirm=True)
    first = (await settled(local))["fallback"]
    worker.options.reverse()
    with pytest.raises(ProviderError) as stale:
        await local.change("fallback", fallback=first, confirm=True)
    assert stale.value.code == "local_stale" and len(worker.starts) == 1
    assert (await local.snapshot())["fallback"]["accelerator"] == "cpu"
    await local.close()


@pytest.mark.parametrize("problem,code", [("device", "local_accelerator"), ("version", "local_build")])
async def test_worker_evidence_must_match_planned_identity(problem, code, monkeypatch, worker):
    start = worker.start

    async def boot(*args, **kwargs):
        await start(*args, **kwargs)
        if problem == "device":
            worker.accelerator = "cuda"
        else:
            worker.version = "b11111"

    monkeypatch.setattr(worker, "start", boot)
    local = LocalService()
    await local.change("save", settings={**MANAGED, "accelerator": "cpu"}, confirm=True)
    await local.change("start", confirm=True)
    failed = await settled(local)
    assert failed["error_code"] == code and not failed["verified"] and not local.cards()
    assert not worker.running and failed["failures"][0]["accelerator"] == "cpu"
    await local.close()


async def test_preview_does_not_borrow_running_evidence_from_other_weights(worker):
    local = LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    await local.change("start", confirm=True)
    assert (await settled(local))["verified"]
    [row] = (await local.preview({"quant": "Q8_0"}))["plan"]["candidates"]
    assert not row["running"] and not row["verified"] and row["status"] != "ready"
    await local.close()


async def test_download_takes_lease_and_stop_cancels_without_booting(monkeypatch, worker):
    import os

    entered = asyncio.Event()
    root = config_dir().absolute() / "local-inference" / "llama"
    calls = []

    async def prepare(settings, engine, path, *, progress):
        assert path == root and settings == Config.load() and engine == "llama"
        with pytest.raises(ProviderError) as locked:
            managed._lease(path)
        assert locked.value.code == "local_busy"
        calls.append(engine)
        if len(calls) == 1:
            progress("Downloading weights.")
            entered.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(weights, "prepare", prepare)
    async with page() as (http, headers, local):
        await local.change("save", settings=MANAGED, confirm=True)
        for step in range(2):
            snapshot(await http.post(API + "/download", json={"confirm": True}, headers=headers))
            if step == 0:
                await asyncio.wait_for(entered.wait(), 60)
                status = await local.snapshot()
                assert status["message"] == "Downloading weights." and not status["verified"]
                assert (await http.post(API + "/start", json={"confirm": True}, headers=headers)).status_code == 409
                snapshot(await http.post(API + "/stop", json={}, headers=headers))
            status = await settled(local)
            assert status["state"] == "stopped" and not local.cards() and not worker.starts
            os.close(managed._lease(root))
        assert len(calls) == 2


async def test_detect_restart_restore_and_live_metadata(worker):
    worker.requested = {"context": 8192}
    worker.effective = {"context": 4096}
    worker.revision = "a" * 40
    async with page() as (http, headers, local):
        assert not snapshot(await http.get(API))["can_restore"]
        assert (await http.post(API + "/detect", json={"url": URL}, headers=headers)).status_code == 400
        snapshot(await http.post(API + "/detect", json={}, headers=headers))
        assert worker.probes == 2 and not worker.starts
        await local.change("save", settings={**MANAGED, "autostart": True}, confirm=True)
        for action in ("start", "restart"):
            snapshot(await http.post(API + "/" + action, json={"confirm": True}, headers=headers))
            live = await settled(local)
            assert live["effective"] == worker.effective and live["requested"] == worker.requested
            assert live["revision"] == worker.revision and local.effective_context == 4096
            assert live["can_restore"] and live["profiles"] and local.cards()[0]["context_length"] == 4096
        assert worker.stops == 1 and len(worker.starts) == 2
        await local.change("save", settings={"context": 2048, "auto_update": False, "autostart": False}, confirm=True)
        stopped = await local.snapshot()
        assert not stopped["effective"] and not stopped["requested"] and not stopped["revision"]
        assert local.effective_context is None
        snapshot(await http.post(API + "/restore", json={"confirm": True}, headers=headers))
        assert (await settled(local))["verified"] and len(worker.starts) == 3
        assert local.config.context == 8192 and local.config == Config.load()
        assert not local.config.autostart and not local.config.auto_update


async def test_benchmark_guards_cancel_and_offline_apply_rollback(worker):
    async with page() as (http, headers, local):
        request = {"objective": "generation", "extended": False, "confirm": True}
        await local.change("save", settings=MANAGED, confirm=True)
        assert (await http.post(API + "/benchmark", json=request, headers=headers)).status_code == 409
        await local.change("start", confirm=True)
        assert (await settled(local))["verified"]
        original = local.config
        chosen = original.updated({"context": 2048, "engine": "llama", "accelerator": "cpu"})
        bench = local.benchmark = SimpleNamespace(busy=False, start=AsyncMock(), cancel=AsyncMock(),
                                                  snapshot=lambda: {"results": []}, recommendation=lambda _: chosen)
        for bad in ({**request, "confirm": False}, {**request, "extended": 1}, {**request, "url": URL}):
            assert (await http.post(API + "/benchmark", json=bad, headers=headers)).status_code in (400, 409)
        local.active = 1
        assert (await http.post(API + "/benchmark", json=request, headers=headers)).status_code == 409
        local.active = 0
        snapshot(await http.post(API + "/benchmark", json=request, headers=headers))
        bench.start.assert_awaited_once_with("generation", False)
        bench.busy = True
        assert not local.cards() and (await http.post(API + "/stop", json={}, headers=headers)).status_code == 409
        assert (await http.post(API + "/detect", json={}, headers=headers)).status_code == 409
        snapshot(await http.post(API + "/benchmark/cancel", json={}, headers=headers))
        bench.cancel.assert_awaited_once()
        bench.busy = False
        apply = API + "/benchmark/apply"
        assert (await http.post(apply, json={"id": "pick"}, headers=headers)).status_code == 409
        worker.failures = ["local_memory"]
        for expected in (original, chosen):
            snapshot(await http.post(apply, json={"id": "pick", "confirm": True}, headers=headers))
            live = await settled(local)
            assert live["verified"] and local.config == Config.load() == expected
            if expected == original:
                assert live["failures"][0]["code"] == "local_memory"
        assert worker.offline == [False, True, True, True]
    assert bench.cancel.await_count == 2


async def test_dashboard_apply_rechecks_memory_without_saving_the_trial(monkeypatch, worker):
    from qwen_proxy.local import workload

    host = {"platform": "Windows", "arch": "x86_64", "ram_gb": 64, "disk_free_gb": 100,
            "installed_engines": {"llama": worker.version}, "recommended": "llama"}
    worker.revision = "e" * 40
    monkeypatch.setattr(hardware, "detect", lambda: host.copy())
    monkeypatch.setattr(planning, "plan", _real_plan)
    monkeypatch.setattr(telemetry, "sample", lambda benchmark=False: {"pressure": "normal"})
    monkeypatch.setattr(workload, "measure", AsyncMock(return_value={"total_ms": 900, "prompt_tps": 30}))
    async with page() as (http, headers, local):
        await local.change("save", settings=MANAGED, confirm=True)
        await local.change("start", confirm=True)
        assert (await settled(local))["verified"]
        options = {"objective": "prompt", "extended": False, "confirm": True}
        snapshot(await http.post(API + "/benchmark", json=options, headers=headers))
        await asyncio.wait_for(local.benchmark._task, 60)
        best = snapshot(await http.get(API))["benchmark"]["best_id"]
        host["ram_available_gb"] = 0.25
        snapshot(await http.post(API + "/benchmark/apply", json={"id": best, "confirm": True}, headers=headers))
        restored = await settled(local)
        assert restored["verified"] and local.config == Config.load() == Config().updated(MANAGED)
        assert restored["failures"][0]["code"] == "local_memory" and "Restored" in restored["message"]
        assert worker.offline == [False, True]


async def test_real_benchmark_result_reaches_planner_and_stale_measurement_cannot_apply(monkeypatch, worker):
    from qwen_proxy.local import workload

    host = {"platform": "Windows", "arch": "x86_64", "ram_gb": 64, "disk_free_gb": 100,
            "installed_engines": {"llama": worker.version}, "recommended": "llama"}
    worker.revision = "e" * 40
    monkeypatch.setattr(hardware, "detect", lambda: host)
    monkeypatch.setattr(planning, "plan", _real_plan)
    monkeypatch.setattr(telemetry, "sample", lambda benchmark=False: {"pressure": "normal"})
    monkeypatch.setattr(workload, "measure", AsyncMock(return_value={"total_ms": 900, "generation_tps": 30}))
    async with page() as (http, headers, local):
        await local.change("save", settings=MANAGED, confirm=True)
        await local.change("start", confirm=True)
        assert (await settled(local))["verified"]
        options = {"objective": "generation", "extended": False, "confirm": True}
        snapshot(await http.post(API + "/benchmark", json=options, headers=headers))
        await asyncio.wait_for(local.benchmark._task, 60)
        data = snapshot(await http.get(API))
        assert data["benchmark"]["state"] == "complete"
        result = data["benchmark"]["best_id"]
        assert result and data["plan"]["candidates"][0]["benchmark"]["id"] == result
        assert "benchmarks" not in host and local.config.engine == "auto"
        host["cpu"] = "other"
        stale = await http.post(API + "/benchmark/apply", json={"id": result, "confirm": True}, headers=headers)
        assert stale.status_code == 409 and len(worker.starts) == 1
        data = snapshot(await http.get(API))
        assert data["benchmark"]["results"][0]["stale"] and "benchmark" not in data["plan"]["candidates"][0]
