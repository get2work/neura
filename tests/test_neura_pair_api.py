"""Pairing through the dashboard and the ASGI app given to the private listener. No sockets."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from qwen_proxy.local import adapter, devices, pair_network, pair_store, pairing
from qwen_proxy.server import app as server
from qwen_proxy.settings import Settings, get_settings, set_settings
from test_local_devices import (AUTH, GET, INFER, PEER, SAVE, TOKEN, TURN, app, connection, page, ready)  # noqa: F401

PAIR = "/ui/api/local/pairing"
ADDRESS = "10.1.0.2"
ENDPOINT = "https://10.1.0.2:8443"
GRANTS = {"allow_inference": True, "allow_management": False, "allow_automatic": False}
INVITE = {"name": "Studio", "address": "", "grants": GRANTS}


class Listener:
    running = False
    app = None

    async def start(self, address, port, context, app):
        assert address == ADDRESS
        self.running = True
        self.app = app
        return 8443

    async def close(self):
        self.running = False


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    listener = Listener()
    monkeypatch.setattr(pair_network, "addresses", lambda: [ADDRESS])
    monkeypatch.setattr(pair_network, "Listener", lambda: listener)
    monkeypatch.setattr(pair_network, "exchange", AsyncMock(side_effect=AssertionError("network")))
    monkeypatch.setattr(pair_store, "identity", lambda: (None, "ab" * 32))
    return listener


def remote(callback):
    http = httpx.ASGITransport(app=callback, client=("10.1.0.3", 5678))
    return httpx.AsyncClient(transport=http, base_url=ENDPOINT)


async def test_real_invite_redeem_once_permissions_revoke(app, offline, caplog):
    async with app.router.lifespan_context(app), connection(app) as http:
        headers = await page(http)
        status = await http.get(PAIR)
        assert status.headers["cache-control"] == "no-store" and status.json()["inbound"] == []
        assert not offline.running
        invite = await http.post(PAIR + "/invite", headers=headers, json=INVITE)
        code = invite.json()["code"]
        assert invite.headers["cache-control"] == "no-store" and offline.running
        secret = pairing._decode(code)[-1]
        body = {"name": "Laptop", "secret": secret}
        assert (await http.post("/pair", json=body)).status_code == 404
        async with remote(offline.app) as peer:
            response = await peer.post("/pair", json=body)
            assert response.headers["cache-control"] == "no-store" and response.json()["name"] == "Studio"
            token = response.json()["token"]
            auth = {devices.PEER_HEADER: token}
            replay = await peer.post("/pair", json=body)
            assert replay.status_code == 403
            status = await http.get(PAIR)
            [row] = status.json()["inbound"]
            assert row == {"id": row["id"], "name": "Laptop", **GRANTS}
            assert (await http.post(PEER, headers=auth, json=GET)).status_code == 403
            info = await peer.post(PEER, headers=auth, json=GET)
            assert info.status_code == 200 and info.headers["x-qp-local-allow"] == "inference"
            assert (await peer.post(PEER, headers=auth, json=SAVE)).status_code == 403
            change = {"id": row["id"], "grants": dict(GRANTS, allow_management=True), "expected": GRANTS}
            updated = await http.post(PAIR + "/permissions", headers=headers, json=change)
            assert updated.status_code == 200
            saved = await peer.post(PEER, headers=auth, json=SAVE)
            assert saved.status_code == 200 and saved.json()["settings"]["mode"] == "managed"
            remove = {"id": row["id"], "grants": GRANTS, "expected": change["grants"]}
            assert (await http.post(PAIR + "/permissions", headers=headers, json=remove)).status_code == 200
            stale = dict(remove, grants=dict(change["grants"], allow_automatic=True))
            conflict = await http.post(PAIR + "/permissions", headers=headers, json=stale)
            assert conflict.status_code == 409
            assert (await http.get(PAIR)).json()["inbound"] == [row]
            assert (await peer.post(PEER, headers=auth, json=SAVE)).status_code == 403
            revoked = await http.post(PAIR + "/revoke", headers=headers, json={"id": row["id"]})
            assert revoked.json()["inbound"] == [] and not offline.running
            assert (await peer.post(PEER, headers=auth, json=GET)).status_code == 403
            for text in (replay.text, status.text, info.text, updated.text, saved.text, conflict.text, revoked.text, caplog.text):
                assert all(value not in text for value in (secret, token, code, headers["X-QP-Token"]))


async def test_dashboard_direct_loopback_only(app, offline):
    async with connection(app) as http:
        safe = await page(http)
        for extra in (AUTH, {"Via": "intermediary"}, {"X-Forwarded": "other"}, {"Forwarded": "for=127.0.0.1"},
                      {"X-Forwarded-For": "127.0.0.1"}, {"X-Real-IP": "127.0.0.1"}, {"Origin": "http://localhost:8090"}):
            assert (await http.get(PAIR, headers=extra)).status_code == 403, extra.keys()
            assert (await http.post(PAIR + "/invite", headers={**safe, **extra}, json=INVITE)).status_code == 403
        for headers in ({}, {"Sec-Fetch-Site": "same-origin"}, {"X-QP-Token": safe["X-QP-Token"]},
                        [*safe.items(), ("X-QP-Token", "second")]):
            assert (await http.post(PAIR + "/invite", headers=headers, json=INVITE)).status_code == 403
        assert (await http.get(PAIR + "?x=1")).status_code == 403
        assert (await http.post(PAIR + "/invite?x=1", headers=safe, json=INVITE)).status_code == 403
    get_settings().wireguard = "10.2.0.1/24"
    tunnel = "http://10.2.0.1:8090"
    transport = httpx.ASGITransport(app=app, client=("10.2.0.2", 6789))
    async with httpx.AsyncClient(transport=transport, base_url=tunnel, headers={**safe, "Origin": tunnel}) as http:
        assert (await http.get("/ui/api/providers")).status_code == 200
        assert (await http.get(PAIR)).status_code == 403
        assert (await http.post(PAIR + "/invite", json=INVITE)).status_code == 403
    assert offline.app is None


async def test_exact_dashboard_actions_and_safe_errors(app, monkeypatch, caplog):
    api = app.state.pairing
    async with connection(app) as http:
        safe = await page(http)
        invalid = await http.post(PAIR + "/join", json={"code": TOKEN, "name": "Me"}, headers=safe)
        assert invalid.status_code == 400 and "code" in invalid.json()["error"]["message"]
        for action, data in (("invite", INVITE), ("cancel", {}), ("join", {"code": TOKEN, "name": "Me"}),
                             ("permissions", {"id": "pc", "grants": GRANTS, "expected": dict.fromkeys(GRANTS, False)}),
                             ("revoke", {"id": "pc"}), ("forget", {"id": "pc"})):
            handler = AsyncMock(return_value={"result": action})
            monkeypatch.setattr(api, action, handler)
            path = PAIR + "/" + action
            for bad in [dict(data, extra=True), *({k: v for k, v in data.items() if k != field} for field in data),
                        *(dict(data, **{field: 1}) for field in data)]:
                assert (await http.post(path, headers=safe, json=bad)).status_code == 400
            for field in {"grants", "expected"} & data.keys():
                for grants in ({}, dict(GRANTS, allow_management=1), dict(GRANTS, extra=False)):
                    assert (await http.post(path, headers=safe, json={**data, field: grants})).status_code == 400
            handler.assert_not_awaited()
            ok = await http.post(path, headers=safe, json=data)
            assert ok.json() == {"result": action}
            handler.assert_awaited_once_with(*data.values())
            handler.side_effect = OSError(TOKEN)
            error = await http.post(path, headers=safe, json=data)
            assert error.status_code == 503 and TOKEN not in error.text
        assert TOKEN not in caplog.text


@pytest.fixture
def authorized(app, monkeypatch):
    api = app.state.pairing
    scopes = {"inference", "management", "automatic"}
    monkeypatch.setattr(api, "authorize", Mock(side_effect=lambda token: scopes if token == TOKEN else None))
    return scopes


async def test_only_exact_tls_post_and_unambiguous_headers(app, authorized, monkeypatch):
    api = app.state.pairing
    redeem = AsyncMock(return_value={})
    monkeypatch.setattr(api, "redeem", redeem)
    async with remote(api._app) as peer:
        for path in ("/", "/ui", "/ui/api/session", PAIR, "/health", "/v1/chat/completions", "/pair/", "/%70air",
                     "/pair?token=bad", PEER + "?x=1", PEER + "/", "/ui/%6cocal-peer"):
            assert (await peer.post(path, headers=AUTH, json=GET)).status_code == 404
        for path in ("/pair", PEER):
            assert (await peer.get(path)).status_code == 404
            assert (await peer.post("http://10.1.0.2:8443" + path, headers=AUTH, json=GET)).status_code == 403
            for key in ("Authorization", "Cookie", "Forwarded", "Via", "X-Real-IP", "X-Forwarded-For", "Origin",
                        "X-QP-Token", "X-Local-Device", "X-Local-Route", "X-API-Key"):
                headers = {**(AUTH if path == PEER else {}), key: "ambient"}
                assert (await peer.post(path, headers=headers, json=GET)).status_code == 403
            for key in ("host", "content-type", "content-length", devices.PEER_HEADER):
                headers = [*(AUTH.items() if path == PEER else []), (key, "one"), (key, "two")]
                assert (await peer.post(path, headers=headers, json=GET)).status_code == 403
        assert (await peer.post("/pair", json={}, headers=AUTH)).status_code == 403
        assert (await peer.post(PEER, json=GET)).status_code == 403
        api.authorize.assert_not_called()
        assert (await peer.post(PEER, json=GET, headers={devices.PEER_HEADER: "bad"})).status_code == 403
        redeem.assert_not_awaited()


async def test_strict_bounded_json_and_sanitized_redeem(app, monkeypatch, caplog):
    api = app.state.pairing
    redeem = AsyncMock(side_effect=RuntimeError(TOKEN))
    monkeypatch.setattr(api, "redeem", redeem)
    async with connection(app) as http, remote(api._app) as peer:
        safe = await page(http)
        for client, path, headers in ((http, PAIR + "/join", safe), (peer, "/pair", {})):
            assert (await client.post(path, headers=headers, content=b"{}")).status_code == 415
            for raw in (b'[]', b'{"code":"a","code":"b","name":"n"}', b'{"x":{"a":0,"a":1}}',
                        b'{"x":NaN}', b'{"x":1e9999}', b'{"x":"\\ud800"}', b'{"x":"\xff"}', b'{}{}', b'{'):
                result = await client.post(path, headers={**headers, "Content-Type": "application/json"}, content=raw)
                assert result.status_code == 400
            assert (await client.post(path, headers=headers, json={"data": "x" * 32768})).status_code == 413
        redeem.assert_not_awaited()
        error = await peer.post("/pair", json={"secret": TOKEN, "name": "Me"})
        assert error.status_code == 502 and TOKEN not in error.text + caplog.text
        redeem.assert_awaited_once()


async def test_check_before_upload_and_after_revocation(app, authorized, monkeypatch):
    api = app.state.pairing
    change = AsyncMock()
    monkeypatch.setattr(app.state.providers.local, "change", change)
    reads = []

    async def upload():
        reads.append(True)
        authorized.remove("management")
        yield json.dumps(SAVE).encode()

    async with remote(api._app) as peer:
        headers = {"content-type": "application/json"}
        denied = await peer.post(PEER, headers={**headers, devices.PEER_HEADER: "bad"}, content=upload())
        assert denied.status_code == 403 and not reads
        late = await peer.post(PEER, headers={**headers, **AUTH}, content=upload())
        assert late.status_code == 403 and reads
        change.assert_not_awaited()


async def test_remote_config_never_gets_host_privileges_or_another_hop(app, authorized, monkeypatch):
    local = app.state.providers.local
    change = AsyncMock()
    monkeypatch.setattr(local, "change", change)
    async with remote(app.state.pairing._app) as peer:
        for path in ("/local/remove", "/local/remove/preview", "/local/check", "/local/pairing/invite", "/local/device"):
            assert (await peer.post(PEER, headers=AUTH, json=dict(SAVE, path=path, body={}))).status_code == 403
        for settings in ({"mode": "external"}, {"mode": "managed", "runtime_id": "specific"}):
            bad = dict(SAVE, body={"settings": settings, "confirm": True})
            assert (await peer.post(PEER, headers=AUTH, json=bad)).status_code == 403
        change.assert_not_awaited()
        stamp = "a" * 64
        saved = await peer.post(PEER, headers=AUTH, json=dict(SAVE, body=dict(SAVE["body"], config_stamp=stamp)))
        assert saved.status_code == 200 and "can_remove" not in saved.json()
        change.assert_awaited_once_with("save", settings={"mode": "managed"}, confirm=True, remote=True, config_stamp=stamp)


async def test_peer_internal_error_not_logged_or_returned(app, authorized, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="qwen_proxy.server")
    monkeypatch.setattr(app.state.providers.local, "snapshot", AsyncMock(side_effect=RuntimeError(TOKEN)))
    async with remote(app.state.pairing._app) as peer:
        failed = await peer.post(PEER, headers=AUTH, json=GET)
        assert failed.status_code == 502 and TOKEN not in failed.text + caplog.text


@pytest.mark.parametrize("stream", [False, True])
async def test_private_inference_scopes_and_disconnect(app, authorized, ready, stream, monkeypatch):
    local, calls = ready
    body = {"inference": dict(TURN, stream=stream), "automatic": True}
    async with remote(app.state.pairing._app) as peer:
        authorized.remove("automatic")
        assert (await peer.post(PEER, headers=AUTH, json=body)).status_code == 403
        authorized.clear()
        assert (await peer.post(PEER, headers=AUTH, json=INFER)).status_code == 403
        authorized.update(("automatic", "inference"))
        for turn in (dict(TURN, provider="qwen"), dict(TURN, model="qwen"), dict(TURN, device="studio")):
            assert (await peer.post(PEER, headers=AUTH, json=dict(body, inference=turn))).status_code == 403
        assert not calls
        result = await peer.post(PEER, headers=AUTH, json=body)
        assert result.status_code == 200 and "ok" in result.text and len(calls) == 1
        assert ("data: [DONE]" in result.text) is stream
        assert TOKEN not in result.text + str(calls) and local.active == 0

    waiting, closed = asyncio.Event(), asyncio.Event()

    async def silent(*args, **kwargs):
        try:
            waiting.set()
            await asyncio.Event().wait()
            yield {}
        finally:
            closed.set()

    monkeypatch.setattr(adapter, "complete", silent)
    scope = {"type": "http", "scheme": "https", "method": "POST", "path": PEER, "raw_path": PEER.encode(),
             "query_string": b"", "headers": [(b"host", b"10.1.0.2:8443"), (b"content-type", b"application/json"),
                                              (b"x-qp-local-peer", TOKEN.encode())]}
    incoming = [{"type": "http.request", "body": json.dumps(body).encode()}]

    async def receive():
        if incoming:
            return incoming.pop()
        await waiting.wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(app.state.pairing._app(scope, receive, AsyncMock()), 10)
    assert closed.is_set() and local.active == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_inference_never_returns_credentials(app, authorized, ready, stream, monkeypatch):
    async def echo(*args, **kwargs):
        part = "delta" if stream else "message"
        yield {"choices": [{part: {"content": TOKEN + " trailing text"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(adapter, "complete", echo)
    body = dict(INFER, inference=dict(TURN, stream=stream))
    async with remote(app.state.pairing._app) as peer:
        error = await peer.post(PEER, headers=AUTH, json=body)
        assert TOKEN not in error.text and "local_peer" in error.text
        assert error.headers["cache-control"] == "no-store"
        assert error.status_code == (200 if stream else 502)
    assert ready[0].active == 0


@pytest.mark.parametrize("enabled,slow", [(True, False), (True, True), (False, False)])
async def test_lifespan_isolated_and_bounded(monkeypatch, caplog, enabled, slow):
    set_settings(Settings(ui=enabled))
    api = Mock(start=AsyncMock(side_effect=RuntimeError(TOKEN)), close=AsyncMock(side_effect=RuntimeError(TOKEN)))
    monkeypatch.setattr(pairing, "Pairing", lambda callback: api)
    app = server.create_app(Mock(side_effect=AssertionError("Qwen")))
    cancelled = asyncio.Event()
    if slow:
        async def late():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        api.close.side_effect = late
        monkeypatch.setattr(server, "SHUTDOWN_SECONDS", 0.2)
    async with app.router.lifespan_context(app):
        assert api.start.await_count == int(enabled)
    assert api.close.await_count == int(enabled) and cancelled.is_set() is slow
    assert TOKEN not in caplog.text
