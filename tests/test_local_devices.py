"""A local dashboard and a loopback peer, both in-process. No sockets, probes or downloads."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import httpx
import pytest

from qwen_proxy.local import adapter, devices, hardware, results, runtime_options, service
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import eventlog
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, config_dir, set_settings

BASE = "http://127.0.0.1:8090"
LIST = "/ui/api/local/devices"
CONTROL = "/ui/api/local/device"
PEER = "/ui/local-peer"
TOKEN = secrets.token_hex(32)
AUTH = {"X-QP-Local-Peer": TOKEN}
DEVICE = {"id": "studio", "name": "Studio", "endpoint": "https://10.23.1.4:8443", "sha256": "cd" * 32,
          "token_env": "QWEN_PROXY_LOCAL_DEVICE_STUDIO"}
GET = {"path": "/local", "method": "GET", "body": {}}
SAVE = {"method": "POST", "path": "/local", "body": {"settings": {"mode": "managed"}, "confirm": True}}
TURN = {"model": Config().model_id, "messages": [{"role": "user", "content": "SECRET private prompt"}]}
INFER = {"inference": TURN, "automatic": False}


def roster(*rows):
    config_dir().mkdir(exist_ok=True)
    (config_dir() / "local-devices.json").write_text(json.dumps({"devices": rows}), encoding="utf-8")


def connection(app, host="127.0.0.1"):
    transport = httpx.ASGITransport(app=app, client=(host, 7211))
    return httpx.AsyncClient(transport=transport, base_url=BASE)


@pytest.fixture
def app(monkeypatch):
    set_settings(Settings())
    monkeypatch.setattr(eventlog, "_stopping", False)
    monkeypatch.setattr(hardware, "detect", lambda: {"platform": "Test"})
    monkeypatch.setattr(service, "_details", lambda config: {"telemetry": {"pressure": "normal"}})
    monkeypatch.setattr(service, "_planned", lambda *a: {"candidates": []})
    monkeypatch.setattr(aiohttp.ClientSession, "_request", Mock(side_effect=AssertionError("network")))
    factory = Mock(side_effect=AssertionError("Qwen"))
    yield create_app(factory)
    factory.assert_not_called()
    aiohttp.ClientSession._request.assert_not_called()


@pytest.fixture
def ready(app, monkeypatch):
    local = app.state.providers.local
    local.config = Config(mode="managed", engine="llama")
    local._worker = SimpleNamespace(verified=True, running=True, version="b13810", model="SECRET weights",
                                    url="http://127.0.0.1:4321/v1", api_key="SECRET-worker", revision="a" * 40,
                                    requested=runtime_options.requested(local.config, "llama", "cpu"),
                                    effective={"context": local.config.context, "accelerator": "cpu"}, accelerator="cpu")
    local._state, local._engine, local._accelerator = "ready", "llama", "cpu"
    calls = []

    async def answer(url, payload, *, stream, api_key, **kwargs):
        assert local.active == 1 and api_key == local.api_key and url == local._worker.url
        calls.append(payload)
        key = "delta" if stream else "message"
        yield {"choices": [{key: {"content": "ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(adapter, "complete", answer)
    return local, calls


@pytest.fixture
def incoming(monkeypatch):
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_ALLOW", "management,inference,automatic")


@pytest.fixture
def wire(app, monkeypatch):
    # Replace only the TLS hop. The fixed peer path, authentication and registry are real.
    state = SimpleNamespace(calls=[], closed=0, status=None, offline=False, scopes="management,inference,automatic")
    monkeypatch.setenv(DEVICE["token_env"], TOKEN)

    @asynccontextmanager
    async def post(session, url, *, data, headers, ssl, allow_redirects):
        state.calls.append(json.loads(data))
        assert not allow_redirects and not session.trust_env and not session.auto_decompress
        assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert url == DEVICE["endpoint"] + PEER and ssl.fingerprint.hex() == DEVICE["sha256"]
        assert headers == {**AUTH, "Accept": headers["Accept"], "Content-Type": "application/json",
                           "Accept-Encoding": "identity"}
        if state.offline:
            raise OSError("SECRET remote error " + TOKEN)
        if state.status:
            yield SimpleNamespace(status=state.status)
            return
        with monkeypatch.context() as env:
            env.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
            env.setenv("QWEN_PROXY_LOCAL_PEER_ALLOW", state.scopes)
            async with connection(app) as http:
                result = await http.post(PEER, content=data, headers=headers)

        async def chunks(size):
            for i in range(0, len(result.content), 31):
                yield result.content[i:i + 31]

        try:
            yield SimpleNamespace(status=result.status_code, headers=result.headers,
                                  content_type=result.headers["content-type"].split(";")[0],
                                  content=SimpleNamespace(iter_chunked=chunks))
        finally:
            state.closed += 1

    monkeypatch.setattr(aiohttp.ClientSession, "post", post)
    return state


async def page(http):
    token = (await http.get("/ui/api/session")).json()["token"]
    return {"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"}


async def test_no_roster_or_token_no_peer(app, wire):
    async with connection(app) as http:
        assert (await http.get(LIST)).json() == {"devices": []}
        assert (await http.post(CONTROL, headers=await page(http), json=dict(GET, device="studio"))).status_code == 404
        assert (await http.post(PEER, headers=AUTH, json=GET)).status_code == 403
    assert not wire.calls


@pytest.mark.parametrize("bad", ["http://10.0.0.1:443", "https://localhost:443", "https://127.0.0.1:443",
                                 "https://169.254.1.1:443", "https://172.32.0.1:443", "https://8.8.8.8:443",
                                 "https://192.168.1.1:0", "https://10.0.0.2:65536", "https://10.0.0.1:443/",
                                 "https://10.1.2.3@10.1.2.4:443", "https://10.1.2.3:443?url=evil", "https://10.1.2.3"])
async def test_endpoint_is_exact_and_private(wire, bad):
    roster(dict(DEVICE, endpoint=bad))
    with pytest.raises(ProviderError):
        await devices.overview()
    assert not wire.calls


async def test_roster_rejects_ambiguous_or_unsafe_configuration(wire, monkeypatch):
    for extra in ({"id": "here"}, {"id": "a/b"}, {"allow_inference": 1}, {"token": TOKEN}, {"sha256": "ab"},
                  {"token_env": "PATH"}, {"name": "bad\nname"}):
        roster({**DEVICE, **extra})
        with pytest.raises(ProviderError):
            await devices.overview()
    second = dict(DEVICE, id="desk", token_env=DEVICE["token_env"] + "2", endpoint="https://172.16.0.1:443")
    monkeypatch.setenv(second["token_env"], TOKEN)
    roster(DEVICE, second)
    with pytest.raises(ProviderError):
        await devices.overview()
    monkeypatch.setenv(second["token_env"], secrets.token_hex(32))
    roster(DEVICE, dict(second, id=DEVICE["id"]))
    with pytest.raises(ProviderError):
        await devices.overview()
    roster(DEVICE)
    for token in ("", "a" * 64, secrets.token_hex(31)):
        monkeypatch.setenv(DEVICE["token_env"], token)
        with pytest.raises(ProviderError):
            await devices.overview()
    assert not wire.calls


async def test_device_token_aliases_share_one_secret_and_fail_closed(app, wire, monkeypatch):
    variable = "NEURA_LOCAL_DEVICE_STUDIO"
    roster(dict(DEVICE, token_env=variable))
    async with connection(app) as http:
        assert (await http.get(LIST)).json()["devices"][0]["online"]
        monkeypatch.setenv(DEVICE["token_env"], secrets.token_hex(32))
        monkeypatch.setenv(variable, TOKEN)
        for name in (DEVICE["token_env"], variable):
            roster(dict(DEVICE, token_env=name))
            result = await http.get(LIST)
            assert result.json()["devices"][0]["online"] and TOKEN not in result.text and name not in result.text
        monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", TOKEN)
        assert (await http.get(LIST)).status_code == 503
        monkeypatch.delenv("NEURA_LOCAL_PEER_TOKEN")
        monkeypatch.setenv(variable, "")
        assert (await http.get(LIST)).status_code == 503
        roster(dict(DEVICE, token_env="NEURA_LOCAL_PEER_TOKEN"))
        monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", TOKEN)
        assert (await http.get(LIST)).status_code == 503
    assert wire.calls == [GET] * 3


async def test_peer_token_and_scope_aliases_take_precedence_even_when_empty(app, incoming, ready, monkeypatch):
    _, calls = ready
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", secrets.token_hex(32))
    monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", TOKEN)
    monkeypatch.setenv("NEURA_LOCAL_PEER_ALLOW", "inference")
    async with connection(app) as http:
        assert (await http.post(PEER, headers=AUTH, json=INFER)).status_code == 200
        assert (await http.post(PEER, headers=AUTH, json=SAVE)).status_code == 403
        monkeypatch.setenv("NEURA_LOCAL_PEER_ALLOW", "")
        assert (await http.post(PEER, headers=AUTH, json=INFER)).status_code == 403
        monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
        monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", "")
        assert (await http.post(PEER, headers=AUTH, json=GET)).status_code == 403
    assert len(calls) == 1


async def test_peer_rejects_nonloopback_forwarding_mixed_headers_wrong_or_duplicate_token(app, incoming):
    async with connection(app, "10.0.0.1") as outside:
        assert (await outside.post(PEER, json=GET, headers=AUTH)).status_code == 403
    async with connection(app) as http:
        for headers in ({}, {"X-QP-Local-Peer": secrets.token_hex(32)}, list(AUTH.items()) * 2,
                        {**AUTH, "Origin": BASE}, {**AUTH, "Authorization": "Bearer SECRET"},
                        {**AUTH, "X-Forwarded-For": "127.0.0.1"}, {**AUTH, "X-Local-Route": "auto"},
                        {**AUTH, "X-Local-Device": "studio"}, {**AUTH, "X-Local-Allow": "studio"},
                        {**AUTH, "X-Qwen-Project": "foo"}, {**AUTH, "X-QP-Token": "x"}):
            assert (await http.post(PEER, json=GET, headers=headers)).status_code == 403
        assert (await http.post(PEER + "?provider=qwen", headers=AUTH, json=INFER)).status_code == 403
        assert (await http.post(PEER, json=GET, headers=AUTH)).status_code == 200


async def test_permissions_on_both_sides_are_independent(app, wire, ready, monkeypatch):
    local, calls = ready
    roster(DEVICE)
    with pytest.raises(ProviderError):
        await devices.manage("studio", SAVE)
    with pytest.raises(ProviderError):
        await devices.infer("studio", TURN)
    roster(dict(DEVICE, allow_inference=True))
    with pytest.raises(ProviderError):
        await devices.infer("studio", TURN, automatic=True)
    assert not wire.calls
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
    async with connection(app) as http:
        for payload in (SAVE, INFER):
            assert (await http.post(PEER, headers=AUTH, json=payload)).status_code == 403
        monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_ALLOW", "inference")
        assert (await http.post(PEER, headers=AUTH, json=dict(INFER, automatic=True))).status_code == 403
    assert not calls and local.state == "ready"


async def test_host_writes_guard_exact_selection_and_peer_handler(app, wire):
    roster(dict(DEVICE, allow_management=True))
    local = app.state.providers.local
    local._fallback = {"offer": "offer-id"}
    local._message = "SECRET raw error"
    async with connection(app) as http:
        headers = await page(http)
        forwarded = {"X-Real-IP": "127.0.0.1"}
        assert (await http.get(LIST, headers=forwarded)).status_code == 403
        for bad in ({}, {**headers, **forwarded}, {**headers, "Sec-Fetch-Site": "none"}, AUTH):
            assert (await http.post(CONTROL, headers=bad, json=dict(SAVE, device="studio"))).status_code == 403
        for bad in ("Studio", "studio ", "here", "", DEVICE["endpoint"]):
            assert (await http.post(CONTROL, headers=headers, json=dict(SAVE, device=bad))).status_code == 404
        assert not wire.calls
        listing = await http.get(LIST)
        [row] = listing.json()["devices"]
        assert row["online"] and row["allow_management"] and not row["allow_inference"]
        assert row["snapshot"]["fallback"]["offer"] == "offer-id"
        assert row["address"] == DEVICE["endpoint"] and row["latency_ms"] >= 0
        assert re.fullmatch("[0-9a-f]{64}", row["binding"])
        for private in (TOKEN, DEVICE["sha256"], DEVICE["token_env"], "SECRET", "127.0.0.1"):
            assert private not in listing.text
        save = dict(SAVE, device="studio", binding=row["binding"])
        refused = await http.post(CONTROL, headers=headers, json={**save, "body": {"settings": {"mode": "managed"}}})
        assert refused.status_code == 409 and local.config.mode == "off"
        saved = await http.post(CONTROL, headers=headers, json=save)
        assert saved.status_code == 200 and saved.json()["settings"]["mode"] == "managed"
        assert Config.load() == local.config and local.state == "stopped"
        assert wire.calls[-1] == SAVE
        roster(DEVICE)
        local._fallback = {"offer": "private-offer"}
        assert "private-offer" not in (await http.get(LIST)).text


async def test_remote_controls_preserve_stamp_and_reject_stale_approval(app, wire, monkeypatch):
    roster(dict(DEVICE, allow_management=True))
    local = app.state.providers.local
    async with connection(app) as http:
        headers = await page(http)
        [shown] = (await http.get(LIST)).json()["devices"]
        stamp = shown["snapshot"]["config_stamp"]
        assert re.fullmatch("[a-f0-9]{64}", stamp)
        save = dict(SAVE, device="studio", binding=shown["binding"], body=dict(SAVE["body"], config_stamp=stamp))
        saved = await http.post(CONTROL, headers=headers, json=save)
        assert saved.status_code == 200 and saved.json()["config_stamp"] != stamp
        assert wire.calls[-1]["body"] == save["body"]
        launch = Mock()
        monkeypatch.setattr(local, "_launch", launch)
        start = dict(save, path="/local/start", body={"confirm": True, "config_stamp": stamp})
        result = await http.post(CONTROL, headers=headers, json=start)
        assert result.status_code == 409 and wire.calls[-1]["body"] == start["body"]
        launch.assert_not_called()
        before = len(wire.calls)
        start["body"]["config_stamp"] = "SECRET/path"
        assert (await http.post(CONTROL, headers=headers, json=start)).status_code == 403
        assert len(wire.calls) == before


async def test_unstamped_management_omits_only_empty_inventory_ids(app, wire):
    roster(dict(DEVICE, allow_management=True))
    async with connection(app) as http:
        headers = await page(http)
        for path in ("/local", "/local/plan"):
            settings = {"mode": "managed", "engine": "llama", "runtime_id": "", "weights_id": ""}
            body = {"settings": settings}
            if path == "/local":
                body["confirm"] = True
            action = dict(SAVE, path=path, device="studio", body=body)
            assert (await http.post(CONTROL, headers=headers, json=action)).status_code == 200
            assert wire.calls[-1]["body"]["settings"] == {"mode": "managed", "engine": "llama"}
            before = len(wire.calls)
            settings["runtime_id"] = "a" * 32
            assert (await http.post(CONTROL, headers=headers, json=action)).status_code == 403
            assert len(wire.calls) == before


async def test_binding_identifies_roster_destination_and_grants_not_credentials(wire, monkeypatch):
    monkeypatch.setattr(devices, "_control", AsyncMock(side_effect=devices.forbidden()))
    roster(DEVICE)
    [shown] = await devices.overview()
    monkeypatch.setenv(DEVICE["token_env"], secrets.token_hex(32))
    other_env = DEVICE["token_env"] + "2"
    monkeypatch.setenv(other_env, secrets.token_hex(32))
    roster(dict(DEVICE, token_env=other_env))
    [rotated] = await devices.overview()
    assert rotated["binding"] == shown["binding"]
    for change in ({"name": "Other"}, {"id": "desk"}, {"allow_management": True},
                   {"allow_inference": True}, {"allow_automatic": True}):
        roster({**DEVICE, **change})
        [updated] = await devices.overview()
        assert updated["binding"] != shown["binding"]


async def test_stale_dashboard_selection_does_not_retarget_chat_or_controls(app, ready, wire):
    local, calls = ready
    allowed = dict(DEVICE, allow_management=True, allow_inference=True, allow_automatic=True)
    roster(allowed)
    async with connection(app) as http:
        [shown] = (await http.get(LIST)).json()["devices"]
        headers = await page(http)
        save = dict(SAVE, device=shown["id"], binding=shown["binding"])
        for bad in (None, "", [], 1, shown["binding"] + "0"):
            result = await http.post(CONTROL, headers=headers, json=dict(save, binding=bad))
            assert 400 <= result.status_code < 500
        for change in ({"endpoint": "https://10.23.1.5:8443"}, {"sha256": "ab" * 32}, {"name": "New"}):
            roster({**allowed, **change})
            assert (await http.post(CONTROL, headers=headers, json=save)).status_code == 409
            for route in ({"X-Local-Device": "studio"}, {"X-Local-Route": "auto", "X-Local-Allow": "here,studio"}):
                route["X-Local-Bindings"] = "studio:" + shown["binding"]
                result = await http.post("/v1/chat/completions", headers=route, json=TURN)
                assert result.status_code == 409, result.text
    assert wire.calls == [GET] and not calls and local.state == "ready"


async def test_remote_controls_are_finite_and_never_check_a_url(app, incoming, monkeypatch):
    local = app.state.providers.local
    change = AsyncMock()
    monkeypatch.setattr(local, "change", change)
    async with connection(app) as http:
        for path in ("/local/check", "/local/devices", "/local/device", "/local/../settings", "/local/start?x",
                     "/local%2Fstart", "/v1/chat/completions", "/settings", "/local-peer", "https://10.1.1.1:443"):
            bad = dict(SAVE, path=path, body={})
            assert (await http.post(PEER, headers=AUTH, json=bad)).status_code == 403
        for settings in ({"mode": "external"}, {"mode": "managed", "url": BASE}, {"mode": "off", "token": "x"}):
            bad = dict(SAVE, body={"settings": settings})
            assert (await http.post(PEER, headers=AUTH, json=bad)).status_code == 403
        change.assert_not_called()
        for path, body, action in [("start", {"confirm": True}, "start"), ("stop", {}, "stop"),
                                  ("restart", {"confirm": True}, "restart"), ("download", {"confirm": True}, "download"),
                                  ("restore", {"confirm": True}, "restore"), ("update", {"confirm": True}, "update"),
                                  ("benchmark", {"objective": "generation", "extended": False}, "benchmark"),
                                  ("benchmark/cancel", {}, "cancel"), ("benchmark/apply", {"id": "abc"}, "apply")]:
            response = await http.post(PEER, headers=AUTH, json=dict(SAVE, path="/local/" + path, body=body))
            assert response.status_code == 200 and change.await_args.args == (action,)
        for path, body in [("detect", {}), ("plan", {"settings": {"mode": "managed"}})]:
            result = await http.post(PEER, headers=AUTH, json=dict(SAVE, path="/local/" + path, body=body))
            assert result.json()["hardware"]["platform"] == "Test"


async def test_no_cloud_unknown_fields_unverified_external_or_recursion(app, incoming, ready):
    local, calls = ready
    async with connection(app) as http:
        for more in ({"model": "qwen4-max"}, {"model": "local/other"}, {"model": "local/a/b"}, {"model": ""},
                     {"provider": "qwen"}, {"token": "key"}, {"local_device": "here"}, {"project_id": "x"}):
            response = await http.post(PEER, headers=AUTH, json={**INFER, "inference": {**TURN, **more}})
            assert response.status_code in (403, 503) and "SECRET" not in response.text
        local._worker.verified = False
        assert (await http.post(PEER, headers=AUTH, json=INFER)).status_code == 503
        local.config = Config(mode="external", model="other")
        assert (await http.post(PEER, headers=AUTH, json=INFER)).status_code == 503
    assert not calls


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_selection_end_to_end_without_forwarding_headers(app, ready, wire, stream, caplog):
    local, calls = ready
    roster(dict(DEVICE, allow_inference=True))
    async with connection(app) as http:
        headers = {"X-Local-Device": "studio", "X-Agent-Id": "host-only"}
        if stream:
            [shown] = (await http.get(LIST)).json()["devices"]
            headers["X-Local-Bindings"] = "studio:" + shown["binding"]
        response = await http.post("/v1/chat/completions", headers=headers, json=dict(TURN, stream=stream))
        assert response.status_code == 200, response.text
        assert "ok" in response.text and ("[DONE]" in response.text) == stream and "error" not in response.text
        assert all(value not in response.text + caplog.text for value in (TOKEN, "SECRET"))
    [sent] = [request for request in wire.calls if "inference" in request]
    assert sent["expected"]["revision"] == local._worker.revision and "host-only" not in str(sent)
    assert "binding" not in str(sent)
    assert len(calls) == 1 and calls[0]["messages"] == TURN["messages"] and local.active == 0
    assert wire.closed == len(wire.calls)


@pytest.mark.parametrize("automatic", [False, True])
async def test_legacy_peer_relays_with_exact_old_identity(app, ready, wire, monkeypatch, automatic):
    local, calls = ready
    roster(dict(DEVICE, allow_inference=True, allow_automatic=True))
    config = local.config = local.config.updated({"accelerator": "cpu"})
    worker = local._worker
    worker.requested = runtime_options.requested(config, "llama", "cpu")
    row = results.record(results.identity(config, {}, "llama", worker), config, "cpu", config, "generation",
                         False, {"generation_tps": 10, "ttft_ms": 50}, True)
    monkeypatch.setattr(local, "_measurements", lambda: {"busy": False, "results": [dict(row, stale=False)]})
    monkeypatch.setattr(service, "_details", lambda _: {"telemetry": {"ram_available_gb": 8}})
    snapshot = devices.snapshot

    def legacy(data):
        # The previous peer used the same settings shape for GET and the final identity check.
        value = snapshot(data)
        value.pop("config_stamp", None)
        for key in ("runtime_id", "weights_id"):
            value["settings"].pop(key, None)
        return value

    monkeypatch.setattr(devices, "snapshot", legacy)
    headers = {"X-Local-Route": "auto", "X-Local-Allow": "studio"} if automatic else {"X-Local-Device": "studio"}
    async with connection(app) as http:
        response = await http.post("/v1/chat/completions", headers=headers, json=TURN)
        assert response.status_code == 200, response.text
        assert len(calls) == 1 and wire.calls[:-1] == [GET, GET]
        sent = wire.calls[-1]
        assert sent["automatic"] is automatic and sent["expected"]["revision"] == worker.revision
        assert not {"runtime_id", "weights_id", "url"} & sent["expected"]["settings"].keys()
        worker.revision = "b" * 40
        monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
        monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_ALLOW", wire.scopes)
        assert (await http.post(PEER, headers=AUTH, json=sent)).status_code == 409
        assert len(calls) == 1


async def test_offline_or_redirect_does_not_disclose_errors_or_send_a_prompt(app, wire, caplog):
    roster(dict(DEVICE, allow_inference=True))
    async with connection(app) as http:
        for wire.offline, wire.status in ((True, None), (False, 307), (False, 403)):
            response = await http.get(LIST)
            [row] = response.json()["devices"]
            assert not row["online"] and row["error"] and row["snapshot"] is None
            assert "SECRET" not in response.text + caplog.text and TOKEN not in response.text + caplog.text
            with pytest.raises(ProviderError):
                await devices.infer("studio", TURN)
    assert wire.calls == [GET] * 6


async def test_rechecks_roster_and_model_before_disclosing_prompt(wire, ready):
    local, calls = ready
    permitted = dict(DEVICE, allow_inference=True)
    roster(permitted)
    [row] = await devices.overview()
    original = row["binding"]
    row["binding"] = "0" * 64
    with pytest.raises(ProviderError):
        await devices.infer("studio", TURN, expected=row)
    row["binding"] = original
    roster(dict(permitted, sha256="ab" * 32))
    with pytest.raises(ProviderError):
        await devices.infer("studio", TURN, expected=row)
    assert wire.calls == [GET]
    roster(permitted)
    local._worker.revision = "b" * 40
    with pytest.raises(ProviderError):
        await devices.infer("studio", TURN, expected=row)
    assert wire.calls == [GET, GET] and not calls


async def test_disconnect_during_first_send_closes_open_response(ready, wire):
    roster(dict(DEVICE, allow_inference=True))
    response = await devices.infer("studio", dict(TURN, stream=True))
    assert wire.closed == len(wire.calls) - 1
    started = asyncio.Event()

    async def receive():
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        started.set()
        await asyncio.Event().wait()

    await asyncio.wait_for(response({}, receive, send), 10)
    assert wire.closed == len(wire.calls)


async def test_peer_rechecks_expected_identity_at_execution(app, ready, wire, monkeypatch):
    local, calls = ready
    roster(dict(DEVICE, allow_inference=True, allow_automatic=True))
    wire.scopes = "inference"
    with pytest.raises(ProviderError):
        await devices.infer("studio", TURN, automatic=True)
    wire.scopes = "management"
    with pytest.raises(ProviderError):
        await devices.infer("studio", TURN)
    assert wire.calls == [GET, GET]
    wire.scopes = "inference,automatic"
    result = await devices.infer("studio", TURN, automatic=True)
    assert result.status_code == 200 and len(calls) == 1
    previous = wire.calls[-1]
    local._worker.revision = "f" * 40
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_ALLOW", wire.scopes)
    async with connection(app) as http:
        response = await http.post(PEER, headers=AUTH, json=previous)
        assert response.status_code == 409 and len(calls) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_cancelling_peer_request_releases_registry_slot(app, incoming, ready, monkeypatch, stream):
    local, _ = ready
    waiting, closed = asyncio.Event(), asyncio.Event()

    async def silent(*args, **kwargs):
        try:
            waiting.set()
            await asyncio.Event().wait()
            yield {}
        finally:
            closed.set()

    monkeypatch.setattr(adapter, "complete", silent)
    async with connection(app) as http:
        body = dict(INFER, inference=dict(TURN, stream=stream))
        active = asyncio.create_task(http.post(PEER, headers=AUTH, json=body))
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            assert local.active == 1
            assert (await http.post(PEER, headers=AUTH, json=body)).status_code == 429
        finally:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
    assert closed.is_set() and local.active == 0
