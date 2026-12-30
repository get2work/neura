"""Device placement through the real ASGI app, with synthetic managed hosts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse

from qwen_proxy.local import adapter, devices, results, runtime_options
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from test_local_routing import CHAT, MESSAGE, MODELS, TEXT, TURN, offline, provider_state, proxy, rejected  # noqa: F401

DEVICE = "X-Local-Device"
ALLOW = "X-Local-Allow"
ROUTE = "X-Local-Route"
BINDINGS = "X-Local-Bindings"
MANUAL = {DEVICE: "studio"}
AUTO = {ROUTE: "generation", ALLOW: "studio, desk"}
REVISION = "1" * 40
MODEL = "local/qwen4-35b-a3b"
BODY = dict(TURN, model=MODEL)
CONFIG = Config(mode="managed", engine="llama", accelerator="cpu", preset="qwen4-35b-a3b")


def host(key="studio", *, speed=10, latency=3, config=CONFIG, **metrics):
    engine = config.engine
    runtime = SimpleNamespace(version="b13900", revision=REVISION)
    identity = results.identity(config, {}, engine, runtime)
    measurements = {"generation_tps": speed, "ttft_ms": 50, **metrics}
    row = results.record(identity, config, config.accelerator, config, "generation", False, measurements, True)
    snapshot = devices.snapshot({
        "model_id": config.model_id, "settings": asdict(config), "state": "ready", "verified": True,
        "version": runtime.version, "engine": engine, "accelerator": config.accelerator, "revision": REVISION,
        "requested": runtime_options.requested(config, config.engine, config.accelerator),
        "effective": {"context": config.context, "concurrency": config.concurrency,
                      "accelerator": config.accelerator}, "active": 0, "queued": 0,
        "benchmark": {"busy": False, "results": [dict(row, stale=False)]},
        "telemetry": {"pressure": "normal", "thermal": "normal", "ram_available_gb": 8},
    })
    return {"id": key, "address": "https://10.0.0.2:8443", "online": True, "allow_inference": True,
            "allow_automatic": True, "latency_ms": latency, "snapshot": snapshot, "error": ""}


@pytest.fixture
def peers(monkeypatch):
    overview = AsyncMock(return_value=[host(), host("desk", speed=20)])
    infer = AsyncMock(return_value=JSONResponse({"model": MODEL}))
    monkeypatch.setattr(devices, "overview", overview)
    monkeypatch.setattr(devices, "infer", infer)
    monkeypatch.setattr(adapter, "complete", None)
    return overview, infer


async def test_mixed_malformed_cloud_and_untrusted_requests_do_not_probe(peers):
    overview, infer = peers
    async with proxy() as (http, _, local):
        for bad in ({DEVICE: ""}, {DEVICE: "auto"}, {DEVICE: "studio,desk"}, {DEVICE: "Studio"}, {DEVICE: "*"},
                    {DEVICE: "a" * 65}, {DEVICE: "studio ", ALLOW: "studio"}, {ALLOW: "desk"}, {ROUTE: "auto"},
                    {**AUTO, DEVICE: "studio"}, {**AUTO, ROUTE: "unknown"}, {**AUTO, ALLOW: "studio,"},
                    {**AUTO, ALLOW: "studio,studio"}, {**AUTO, ALLOW: ""}, [(DEVICE, "studio"), (DEVICE, "desk")],
                    [(ROUTE, "auto"), (ALLOW, "studio"), (ALLOW, "desk")], {"X-Local-Devices": "desk"},
                    {"X-Qwen-Account": "one"}, {"X-Qwen-Group": "G"}, {"X-Qwen-Project": "p"},
                    {"X-Qwen-Model": "qwen4-max"}, {devices.PEER_HEADER: "SECRET"},
                    {"X-Forwarded-For": "127.0.0.1"}, {"X-Provider": "qwen"},
                    {"Authorization": "Bearer eyJ.test.SECRET"}):
            headers = {**MANUAL, **bad} if isinstance(bad, dict) and not bad.keys() & {ROUTE, ALLOW, DEVICE} else bad
            rejected(await http.post(CHAT, headers=headers, json=BODY))
        for extra in ({"model": "qwen4-max"}, {"model": "unknown/cloud"}, {"model": "qwen/" + MODEL},
                      {"model": "local/tiny@proj"}, {"model": None}, {"model": "local/.."}, {"provider": "qwen"},
                      {"extra_body": {"local_device": "desk"}}, {"project_id": 3}, {"token": "SECRET"}, {"conversation_id": "other"}, {"parent_id": "p"},
                      {"messages": []}, {"prompt": "SECRET"}, {"max_tokens": -1}, {"stream": 1},
                      {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": "https://invalid"}]}]}):
            rejected(await http.post(CHAT, json={**BODY, **extra}, headers=MANUAL))
        for key in ("device", "local_device", "route", "localRoute", "x-local-allow", "local_allow", "X-Local-Device",
                    "local_bindings", "X-Local-Bindings"):
            rejected(await http.post(CHAT, json={**BODY, key: "desk"}))
            rejected(await http.post(CHAT, json=BODY, params={key: "desk"}, headers=MANUAL))
        rejected(await http.post(CHAT, json=dict(BODY, project_id="one"), headers={**MANUAL, "X-Project-Id": "two"}))
        for path in (MODELS, MODELS + "/" + MODEL, MODELS + "/qwen4-max", "/v1/usage"):
            rejected(await http.get(path, headers=MANUAL))
        for path in (TEXT, "/v1/embeddings", "/v1/images/generations"):
            rejected(await http.post(path, json=BODY, headers=MANUAL))
        assert (await http.post(CHAT, json=BODY)).status_code >= 400
        overview.assert_not_awaited()
        infer.assert_not_awaited()


async def test_bindings_require_exact_remote_set_before_polling(peers):
    overview, infer = peers
    studio = "studio:" + "a" * 64
    desk = "desk:" + "b" * 64
    async with proxy() as (http, _, local):
        for bad in ("", studio[:-1], studio + "0", studio.upper(), "studio:" + "A" * 64, studio + ",",
                    studio + "," + studio, studio + "," + desk, "here:" + "a" * 64, desk):
            rejected(await http.post(CHAT, headers={**MANUAL, BINDINGS: bad}, json=BODY))
        for bad in ({BINDINGS: studio}, {**AUTO, BINDINGS: studio}, {DEVICE: "here", BINDINGS: studio},
                    [(ROUTE, "auto"), (ALLOW, "studio,desk"), (BINDINGS, studio), (BINDINGS, desk)]):
            rejected(await http.post(CHAT, headers=bad, json=BODY))
    overview.assert_not_awaited()
    infer.assert_not_awaited()


async def test_automatic_requires_current_binding_even_for_slower_device(peers):
    overview, infer = peers
    studio, desk = overview.return_value
    studio["binding"], desk["binding"] = "a" * 64, "b" * 64
    headers = {**AUTO, BINDINGS: "desk:" + desk["binding"] + ",studio:" + studio["binding"]}
    async with proxy() as (http, _, local):
        result = await http.post(CHAT, headers=headers, json=BODY)
        assert result.status_code == 200 and infer.await_args.args[0] == "desk"
        studio["binding"] = "c" * 64
        assert (await http.post(CHAT, headers=headers, json=BODY)).status_code == 409
        del studio["binding"]
        assert (await http.post(CHAT, headers=headers, json=BODY)).status_code == 409
    assert infer.await_count == 1


async def test_remote_without_running_hub_no_metadata_and_per_project_claim(peers):
    overview, infer = peers
    headers = {**MANUAL, "Authorization": "Bearer sk-SECRET", "Cookie": "a=SECRET", "X-Agent-Id": "agent",
               "X-Project-Id": "SECRET project", "Idempotency-Key": "SECRET-key"}
    body = {**BODY, "provider": "local", "user": "SECRET other", "metadata": {"tag": "SECRET"},
            "max_completion_tokens": 37, "messages": [dict(MESSAGE, private="SECRET metadata")]}
    async with proxy() as (http, _, local):
        assert local.config.mode == "off"
        result = await http.post(CHAT, headers=headers, json=body)
        assert result.status_code == 200, result.text
        overview.assert_awaited_once_with()
        outbound = dict(BODY, max_tokens=37, stream=False)
        infer.assert_awaited_once_with("studio", outbound, automatic=False, expected=overview.return_value[0])
        local.config = CONFIG.updated({"preset": "muse-glimmer-1.5-30b"})
        other = {**headers, DEVICE: "desk"}
        assert (await http.post(CHAT, headers=other, json=body)).status_code == 409
        assert overview.await_count == infer.await_count == 1
        assert (await http.post(CHAT, headers={**other, "X-Project-Id": "different"}, json=body)).status_code == 200
        assert "SECRET" not in (await http.get("/ui/api/requests")).text
        assert not local.active and not local.queued


async def test_real_infer_pins_the_exact_status(monkeypatch):
    row = host()
    target = devices._Device(id=row["id"], name="Test", endpoint=row["address"], pin=b"pin", token_env="test",
                             token="SECRET", allow_inference=True)
    monkeypatch.setattr(devices, "_roster", lambda: [target])
    control = AsyncMock(return_value=(row["snapshot"], {}))
    monkeypatch.setattr(devices, "_control", control)
    sent = []

    @asynccontextmanager
    async def changed(device, payload, **kwargs):
        sent.append(payload)
        raise ProviderError("local_peer", "The device changed.", 409)
        yield

    monkeypatch.setattr(devices, "_request", changed)
    async with proxy() as (http, _, local):
        result = await http.post(CHAT, headers=MANUAL, json=BODY)
        assert result.status_code == 409 and "SECRET" not in result.text
        pins = ("model_id", "settings", "engine", "accelerator", "version", "revision", "effective", "requested")
        assert sent == [{"inference": dict(BODY, stream=False), "automatic": False,
                         "expected": {key: row["snapshot"][key] for key in pins}}]
        different = dict(row["snapshot"], revision="2" * 40)
        control.side_effect = [(row["snapshot"], {}), (different, {})]
        assert (await http.post(CHAT, headers=MANUAL, json=BODY)).status_code == 409
        assert len(sent) == 1


async def test_only_complete_legacy_or_current_settings_can_route(peers):
    overview, infer = peers
    async with proxy() as (http, _, local):
        for missing, changes in [(("runtime_id",), {}), (("weights_id",), {}),
                                 (("runtime_id", "weights_id", "context"), {}),
                                 ((), {"runtime_id": None}), ((), {"weights_id": "bad"})]:
            row = host()
            settings = row["snapshot"]["settings"]
            for key in missing:
                del settings[key]
            settings.update(changes)
            overview.return_value = [row]
            for headers in (MANUAL, {ROUTE: "generation", ALLOW: "studio"}):
                assert (await http.post(CHAT, headers=headers, json=BODY)).status_code >= 400
        infer.assert_not_awaited()


async def test_unavailable_unauthorized_or_wrong_model_no_send(peers):
    overview, infer = peers
    async with proxy() as (http, _, local):
        for change in ({"online": False}, {"allow_inference": False}, {"allow_inference": 1}, {"id": "unknown"},
                       {"snapshot": None}, {"error": "SECRET"}):
            overview.return_value = [{**host(), **change}]
            result = await http.post(CHAT, headers=MANUAL, json=BODY)
            assert result.status_code >= 400 and "SECRET" not in result.text
        for change in ({"model_id": "local/other"}, {"verified": False}, {"state": "starting"}, {"version": "b9000"},
                       {"revision": None}, {"effective": {"context": 2}}, {"active": 1}, {"queued": 1},
                       {"benchmark": {"busy": True}}, {"settings": {"mode": "managed"}}):
            row = host()
            row["snapshot"].update(change)
            overview.return_value = [row]
            assert (await http.post(CHAT, headers=MANUAL, json=BODY)).status_code >= 400
        for body in ({"max_tokens": CONFIG.max_tokens + 1}, {"response_format": {"type": "json_object"}},
                     {"tools": [{"type": "function", "function": {"name": "test"}}]},
                     {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": "data:image/png;base64,YQ=="}]}]}):
            overview.return_value = [host(config=CONFIG.updated({"tools": False}))]
            assert (await http.post(CHAT, headers=MANUAL, json={**BODY, **body})).status_code >= 400
        infer.assert_not_awaited()


@pytest.mark.parametrize("goal", ["auto", "generation", "latency", "context", "throughput", "power", "quality"])
async def test_measured_routes_only_among_opted_in_hosts(peers, goal):
    overview, infer = peers
    studio = host(latency=100, verified_context=2048, retained=True, throughput_tps=20, tokens_per_watt=2, weight_bits=4)
    config = CONFIG.updated({"quant": "Q8_0"}) if goal == "quality" else CONFIG
    desk = host("desk", speed=20, config=config, verified_context=4096, retained=True, throughput_tps=21,
                tokens_per_watt=3, weight_bits=8 if goal == "quality" else 4)
    overview.return_value = [studio, desk, host("other", speed=1000, latency=0)]
    async with proxy() as (http, _, local):
        result = await http.post(CHAT, headers={**AUTO, ROUTE: goal}, json=BODY)
        assert result.status_code == 200, result.text
        infer.assert_awaited_once_with("desk", dict(BODY, stream=False), automatic=True, expected=desk)


async def test_automatic_excludes_overloaded_stale_or_unmeasured_hosts(peers):
    overview, infer = peers
    async with proxy() as (http, _, local):
        for state in ({"active": 1}, {"queued": 1}, {"benchmark": {"busy": False, "results": []}},
                      {"telemetry": {"ram_available_gb": 0.2}}, {"telemetry": {"pressure": "critical", "ram_available_gb": 8}},
                      {"telemetry": {"temperature_c": 96, "ram_available_gb": 8}}):
            desk = host("desk", speed=100)
            desk["snapshot"].update(state)
            overview.return_value = [host(), desk]
            assert (await http.post(CHAT, headers=AUTO, json=BODY)).status_code == 200
            assert infer.await_args.args[0] == "studio"
        infer.reset_mock()
        for change in ({"validated": False}, {"stale": True}, {"revision": "2" * 40}, {"metrics": {}},
                       {"settings": {"gpu_layers": 0}}):
            row = host()
            row["snapshot"]["benchmark"]["results"][0].update(change)
            overview.return_value = [row]
            result = await http.post(CHAT, headers={**AUTO, ALLOW: "studio"}, json=BODY)
            assert result.status_code >= 400
        overview.return_value = [host()]
        assert (await http.post(CHAT, headers={ROUTE: "quality", ALLOW: "studio"}, json=BODY)).status_code >= 400
        infer.assert_not_awaited()


async def test_automatic_requires_authority_and_unambiguous_identity_and_result(peers):
    overview, infer = peers
    async with proxy() as (http, _, local):
        for changes in ({"quant": "Q8_0"}, {"model": "different/repo"}, {"vision": True}, {"tuning": {"kv_k": "q8_0"}}):
            overview.return_value = [host(), host("desk", speed=20, config=CONFIG.updated(changes))]
            result = await http.post(CHAT, headers=AUTO, json=BODY)
            assert result.status_code >= 400, result.text
        busy = host("desk", speed=100, config=CONFIG.updated({"quant": "Q8_0"}))
        busy["snapshot"]["active"] = 1
        for rows in ([host(), busy], [host(), host("desk")], [host(), host("desk"), host()], [host()],
                     [host(), dict(host("desk", speed=30), allow_automatic=False)]):
            overview.return_value = rows
            assert (await http.post(CHAT, headers=AUTO, json=BODY)).status_code >= 400
        infer.assert_not_awaited()


async def test_independent_hosts_disconnect_failure_and_no_redispatch(peers):
    overview, infer = peers
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def send(key, body, **kwargs):
        if key == "studio":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        raise RuntimeError("SECRET")

    infer.side_effect = send
    async with proxy() as (http, _, local):
        first = asyncio.create_task(http.post(CHAT, headers=MANUAL, json=BODY))
        try:
            await asyncio.wait_for(entered.wait(), 60)
            headers = {**AUTO, "Idempotency-Key": "once"}
            result = await asyncio.wait_for(http.post(CHAT, headers=headers, json=BODY), 60)
            assert result.status_code == 502 and "SECRET" not in result.text
            assert (await http.post(CHAT, headers=headers, json=BODY)).status_code == 409
        finally:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        assert cancelled.is_set() and [call.args[0] for call in infer.await_args_list] == ["studio", "desk"]


async def test_stale_config_after_overview_never_sends(peers):
    overview, infer = peers
    async with proxy() as (http, _, local):
        async def change():
            local.config = CONFIG
            return [host()]

        overview.side_effect = change
        assert (await http.post(CHAT, headers=MANUAL, json=BODY)).status_code == 409
        infer.assert_not_awaited()


async def test_here_uses_own_snapshot_and_real_slot_without_probing_peers(peers, monkeypatch):
    overview, infer = peers
    async with proxy() as (http, _, local):
        local.config = CONFIG
        local._engine, local._state = "llama", "ready"
        local._worker = SimpleNamespace(verified=True, running=True, model="native", url="unused", version="b13900",
                                        effective={"context": CONFIG.context}, revision=REVISION, stop=AsyncMock())
        snapshot = AsyncMock(return_value=host()["snapshot"])
        monkeypatch.setattr(local, "snapshot", snapshot)
        calls = []

        async def complete(url, body, **kwargs):
            calls.append((body["model"], local.active))
            yield {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

        monkeypatch.setattr(adapter, "complete", complete)
        for headers in ({DEVICE: "here"}, {ROUTE: "auto", ALLOW: "here"}):
            result = await http.post(CHAT, headers=headers, json=BODY)
            assert result.status_code == 200, result.text
        assert snapshot.await_count == 2 and not local.active and calls == [("native", 1), ("native", 1)]
        overview.assert_not_awaited()
        infer.assert_not_awaited()


async def test_remote_stream_is_not_replayed_after_failure(peers):
    overview, infer = peers
    headers = {**AUTO, "Idempotency-Key": "stream-once"}
    body = dict(BODY, stream=True, stream_options={"include_usage": False})
    infer.side_effect = ProviderError("local_peer", "The peer is unavailable.", 503)
    async with proxy() as (http, _, local):
        result = await http.post(CHAT, json=body, headers=headers)
        assert result.status_code == 503 and "SECRET" not in result.text
        infer.assert_awaited_once_with("desk", body, automatic=True, expected=overview.return_value[1])
        result = await http.post(CHAT, json=body, headers={**MANUAL, "Idempotency-Key": "stream-once"})
        assert result.status_code == 409 and overview.await_count == infer.await_count == 1


async def test_cancellation_during_device_lookup_never_dispatches(peers):
    overview, infer = peers
    entered, left = asyncio.Event(), asyncio.Event()

    async def pending():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            left.set()

    overview.side_effect = pending
    async with proxy() as (http, _, local):
        job = asyncio.create_task(http.post(CHAT, headers=MANUAL, json=BODY))
        await asyncio.wait_for(entered.wait(), 60)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert left.is_set()
        infer.assert_not_awaited()
