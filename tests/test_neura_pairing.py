"""Two isolated pairing stores and a synthetic listener. No network or private keys."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from qwen_proxy import identity
from qwen_proxy.local import devices, pair_network, pair_store, pairing
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import pair_api

HOST = "10.0.0.15"
OTHER = "192.168.0.16"
HUB = "10.0.0.17"
PORT = 54212
PIN = "ba" * 32
VIEW = {"allow_inference": False, "allow_management": False, "allow_automatic": False}
FULL = dict.fromkeys(VIEW, True)
TOKEN = bytes(range(32)).hex()


@contextmanager
def hub():
    token = _hub.set(True)
    try:
        yield
    finally:
        _hub.reset(token)


_hub = ContextVar("hub", default=False)


class Listener:
    running = False
    fail = False
    closes = 0

    def __init__(self):
        self.binds = []
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.failed = asyncio.Event()

    async def start(self, address, port, context, app):
        assert not self.running and context == "TLS" and callable(app)
        self.binds.append((address, port))
        if self.fail:
            self.failed.set()
            raise OSError("PRIVATE bind details")
        self.app = app
        self.running = True
        self.started.set()
        return port or PORT

    async def close(self):
        self.running = False
        self.closes += 1
        self.stopped.set()


@pytest.fixture
async def lab(monkeypatch, isolated_home):
    state = SimpleNamespace(addresses=[HOST, OTHER], calls=[], pairs=[])

    def config_dir():
        return isolated_home / ("hub" if _hub.get() else "host")

    monkeypatch.setattr(pair_store.settings, "config_dir", config_dir)
    monkeypatch.setattr(devices, "config_dir", config_dir)
    monkeypatch.setattr(pair_store, "identity", Mock(return_value=("TLS", PIN)))
    monkeypatch.setattr(pair_network, "Listener", Listener)
    monkeypatch.setattr(pair_network, "addresses", lambda: [HUB] if _hub.get() else state.addresses)
    monkeypatch.setattr(identity.socket, "gethostname", lambda: "Test.local")

    def create():
        app = FastAPI()
        coordinator = app.state.pairing = pair_api.create_pairing(app)
        assert isinstance(coordinator, pairing.Pairing)
        state.pairs.append(coordinator)
        return coordinator

    state.create = create
    state.host, state.hub = create(), create()
    state.listener = state.host._listener

    async def exchange(endpoint, pin, body):
        assert _hub.get() and endpoint == f"https://{HOST}:{PORT}" and pin == PIN
        assert body.keys() == {"name", "secret"} and body["name"] == "Mac"
        state.calls.append(body)
        assert state.listener.running
        token = _hub.set(False)
        try:
            transport = httpx.ASGITransport(app=state.listener.app, client=(HUB, 53721))
            async with httpx.AsyncClient(transport=transport, base_url=endpoint) as http:
                response = await http.post("/pair", json=body)
                assert response.status_code == 200 and state.listener.running
                assert response.headers["cache-control"] == "no-store"
                return response.json()
        finally:
            _hub.reset(token)

    monkeypatch.setattr(pair_network, "exchange", exchange)
    yield state
    for coordinator in state.pairs:
        await coordinator.close()


def request(invite):
    code = invite["code"]
    assert re.fullmatch("N1-[a-zA-Z0-9_-]{72}", code)
    return {"name": "Mac", "secret": base64.urlsafe_b64decode(code[3:])[-16:].hex()}


async def test_default_start_is_read_only(lab):
    await lab.host.start()
    await asyncio.wait_for(lab.host._watcher, 10)
    assert await lab.host.status() == {"name": "Test", "addresses": [HOST, OTHER], "address": "",
                                      "listening": False, "problem": "", "expires_at": None,
                                      "inbound": [], "outbound": []}
    await lab.host.close()
    await lab.host.close()
    assert not lab.listener.binds and not pair_store.settings.config_dir().exists()
    pair_store.identity.assert_not_called()


async def test_gui_to_peer_asgi_and_live_permissions(lab, monkeypatch, caplog):
    grants = dict(VIEW, allow_management=True)
    before = time.time()
    offer = await lab.host.invite("Z13", "", grants)
    grants.update(FULL)
    assert offer.keys() == {"code", "expires_at"} and before + 300 <= offer["expires_at"] <= time.time() + 300
    assert lab.listener.binds == [(HOST, 0)]
    assert (await lab.host.status())["expires_at"] == offer["expires_at"]
    with hub():
        result = await lab.hub.join(offer["code"], "Mac")
        assert not result["listening"] and not result["inbound"]
        [device] = result["outbound"]
        assert device == {"id": device["id"], "name": "Z13", **FULL}
        [stored] = pair_store.read()["outbound"]
        token = stored["token"]
        assert devices.valid_token(token) and len(token) == 64
        assert devices._select(device["id"]).token == token
        assert stored["sha256"] == PIN and stored["endpoint"] == f"https://{HOST}:{PORT}"
        with pytest.raises(ProviderError):
            await lab.hub.join(offer["code"], "Mac")
        assert lab.calls == [request(offer)]
    status = await lab.host.status()
    assert status["expires_at"] is None and status["listening"] and not status["outbound"]
    [access] = status["inbound"]
    key = access["id"]
    assert access == {"name": "Mac", "id": key, **VIEW, "allow_management": True}
    assert all(re.fullmatch("d-[0-9a-f]{32}", value) for value in (key, device["id"]))
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    assert pair_store.read() == {"address": HOST, "port": PORT, "inbound": [{**access, "digest": digest}], "outbound": []}
    public = json.dumps([status, result]) + caplog.text
    assert not any(value in public for value in (digest, token, PIN, offer["code"], request(offer)["secret"]))
    assert lab.host.authorize(token) == {"management"}
    monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", TOKEN)
    for bad in (TOKEN, None, [], "", token.upper(), token + "0", digest):
        with pytest.raises(ProviderError, match="not permitted"):
            lab.host.authorize(bad)
    await lab.host.permissions(key, FULL, dict(VIEW, allow_management=True))
    assert lab.host.authorize(token) == {"management", "inference", "automatic"}
    await lab.host.permissions(key, VIEW, FULL)
    assert lab.host.authorize(token) == set()
    with pytest.raises(ProviderError):
        await lab.host.forget(key)
    status = await lab.host.revoke(key)
    assert not status["listening"] and not status["inbound"] and not pair_store.read()["port"]
    with pytest.raises(ProviderError):
        lab.host.authorize(token)
    with hub():
        assert not (await lab.hub.forget(device["id"]))["outbound"]
        assert not devices._roster()


async def test_permissions_compare_inside_store_edit(lab, monkeypatch):
    reply = await lab.host.redeem(request(await lab.host.invite("Z13", HOST, FULL)))
    [row] = (await lab.host.status())["inbound"]
    for bad in (None, {}, dict(FULL, allow_management=1), dict(FULL, extra=True)):
        with pytest.raises(ProviderError) as error:
            await lab.host.permissions(row["id"], VIEW, bad)
        assert error.value.http_status == 400

    mutate = pair_store.mutate

    def revoke_first(edit):
        mutate(lambda data: data["inbound"][0].update(allow_management=False))
        return mutate(edit)

    monkeypatch.setattr(pair_store, "mutate", revoke_first)
    with pytest.raises(ProviderError) as stale:
        await lab.host.permissions(row["id"], dict(FULL, allow_automatic=False), FULL)
    assert stale.value.http_status == 409
    assert lab.host.authorize(reply["token"]) == {"inference", "automatic"}


async def test_single_use_and_no_hub_grant_input(lab):
    body = request(await lab.host.invite("Z13", HOST, {}))
    for bad in (None, {}, {**body, "grants": FULL}, dict(body, name=body["secret"]), dict(body, secret="Z" * 32),
                dict(body, secret="0" * 32), dict(body, name="a\nb"), dict(body, allow_management=True)):
        with pytest.raises(ProviderError):
            await lab.host.redeem(bad)
    results = await asyncio.gather(*(lab.host.redeem(body) for _ in range(8)), return_exceptions=True)
    [reply] = [item for item in results if isinstance(item, dict)]
    assert sum(isinstance(item, ProviderError) and item.http_status == 403 for item in results) == 7
    assert reply.keys() == {"name", "token"} and lab.host.authorize(reply["token"]) == set()
    assert len(pair_store.read()["inbound"]) == 1
    with pytest.raises(ProviderError):
        await lab.host.redeem(body)


async def test_supersession_expiry_cancel_and_close(lab, monkeypatch):
    first = request(await lab.host.invite("Z13", "", FULL))
    second = request(await lab.host.invite("Z13", "", VIEW))
    with pytest.raises(ProviderError):
        await lab.host.redeem(first)
    assert not (await lab.host.cancel())["listening"]
    with pytest.raises(ProviderError):
        await lab.host.redeem(second)
    lab.listener.stopped.clear()
    monkeypatch.setattr(pairing, "_TTL", 0.02)
    third = request(await lab.host.invite("Z13", "", FULL))
    await asyncio.wait_for(lab.listener.stopped.wait(), 10)
    with pytest.raises(ProviderError):
        await lab.host.redeem(third)
    assert (await lab.host.status())["expires_at"] is None
    fourth = request(await lab.host.invite("Z13", "", VIEW))
    await lab.host.close()
    with pytest.raises(ProviderError):
        await lab.host.redeem(fourth)
    assert not lab.listener.running and not pair_store.read()["inbound"]


async def test_reconnect_waits_for_saved_address_and_port(lab, monkeypatch):
    offer = await lab.host.invite("Z13", OTHER, VIEW)
    reply = await lab.host.redeem(request(offer))
    await lab.host.close()
    lab.addresses = [HOST]
    monkeypatch.setattr(pairing, "_RETRY", 0.01)
    restored = lab.create()
    listener = restored._listener
    listener.fail = True
    await restored.start()
    assert not listener.binds

    async def unavailable():
        while not (await restored.status())["problem"]:
            await asyncio.sleep(0)

    await asyncio.wait_for(unavailable(), 10)
    assert not listener.binds
    with pytest.raises(ProviderError):
        await restored.invite("Z13", "", VIEW)
    lab.addresses.append(OTHER)
    await asyncio.wait_for(listener.failed.wait(), 10)
    assert "PRIVATE" not in str(await restored.status())
    listener.fail = False
    await asyncio.wait_for(listener.started.wait(), 10)
    status = await restored.status()
    assert set(listener.binds) == {(OTHER, PORT)}
    assert status["address"] == OTHER and status["listening"] and not status["problem"]
    assert restored.authorize(reply["token"]) == set()
    with pytest.raises(ProviderError):
        await restored.invite("Z13", HOST, VIEW)
    assert pairing._decode((await restored.invite("Z13", "", VIEW))["code"])[:2] == (OTHER, PORT)
    assert (await restored.cancel())["listening"]
    second = await restored.invite("Z13", "", FULL)
    assert (await restored.revoke(status["inbound"][0]["id"]))["listening"]
    new = await restored.redeem(request(second))
    assert restored.authorize(new["token"]) == {"inference", "automatic", "management"}
    assert pair_store.read()["address"] == OTHER


async def test_invalid_input_never_binds(lab):
    for name in (None, 0, [], "", " Mac", "a\nb", "z" * 65):
        with pytest.raises(ProviderError):
            await lab.host.invite(name, HOST, VIEW)
    for grants in (None, [], {"allow_management": 1}, {"allow_automatic": True}, {"unknown": True}):
        with pytest.raises(ProviderError):
            await lab.host.invite("Z13", HOST, grants)
    lab.addresses += ["127.0.0.1", "8.8.8.8"]
    for address in (None, [], HUB, "127.0.0.1", "8.8.8.8", "0.0.0.0"):
        with pytest.raises(ProviderError):
            await lab.host.invite("Z13", address, VIEW)
    lab.addresses = []
    assert (await lab.host.status())["problem"]
    with pytest.raises(ProviderError):
        await lab.host.invite("Z13", "", VIEW)
    assert not lab.listener.binds
    pair_store.identity.assert_not_called()


async def test_no_self_or_arbitrary_exchange(lab, monkeypatch):
    code = (await lab.host.invite("Z13", HOST, VIEW))["code"]
    exchange = AsyncMock()
    monkeypatch.setattr(pair_network, "exchange", exchange)
    for bad in (None, [], "", code, code + "=", code[1:], "N2-" + code[3:], "https://10.0.0.5:8000"):
        with pytest.raises(ProviderError):
            await lab.host.join(bad, "Mac")
    with hub():
        for address, port in (("8.8.8.8", PORT), ("127.0.0.1", PORT), ("169.254.0.1", PORT), (HOST, 0), (HOST, 443)):
            raw = ipaddress.IPv4Address(address).packed + port.to_bytes(2, "big") + b"a" * 48
            with pytest.raises(ProviderError):
                await lab.hub.join("N1-" + base64.urlsafe_b64encode(raw).decode(), "Mac")
    exchange.assert_not_called()


@pytest.mark.parametrize("count,manual", [(32, False), (31, True), (0, True)])
async def test_roster_conflict_preserves_invitation(lab, monkeypatch, count, manual):
    offer = await lab.host.invite("Z13", HOST, FULL)
    with hub():
        rows = [dict(FULL, id=f"d-{i:032x}", name="Other", endpoint=f"https://10.1.1.{i}:9000",
                     sha256="ab" * 32, token=hashlib.sha256(str(i).encode()).hexdigest())
                for i in range(1, count + 1)]
        pair_store.mutate(lambda data: data.update(outbound=rows))
        if manual:
            endpoint = "https://10.2.1.1:9000" if count else f"https://{HOST}:{PORT}"
            device = dict(id="manual", name="Manual", endpoint=endpoint, sha256="cd" * 32,
                          token_env="NEURA_LOCAL_DEVICE_TEST")
            monkeypatch.setenv(device["token_env"], TOKEN)
            path = devices.config_dir() / "local-devices.json"
            path.write_text(json.dumps({"devices": [device]}), encoding="utf-8")
        with pytest.raises(ProviderError) as error:
            await lab.hub.join(offer["code"], "Mac")
        assert error.value.http_status == 409 and not lab.calls
        assert pair_store.read()["outbound"] == rows
    status = await lab.host.status()
    assert not status["inbound"] and status["expires_at"] == offer["expires_at"]
    with hub():
        if count:
            await lab.hub.forget(rows[0]["id"])
        else:
            path.unlink()
        await lab.hub.join(offer["code"], "Mac")
        assert len(devices._roster()) == (32 if count else 1)
    assert lab.calls == [request(offer)]


async def test_response_contract_and_roster_rejection(lab, monkeypatch):
    offer = await lab.host.invite("Z13", HOST, FULL)
    code = offer["code"]
    good = {"name": "Z13", "token": TOKEN}
    with hub():
        for reply in (None, [], {}, dict(good, name=TOKEN), dict(good, name=request(offer)["secret"]),
                      dict(good, name="\t"), dict(good, name="a" * 65), dict(good, token="a" * 64),
                      dict(good, token=TOKEN + "ff"), dict(good, endpoint="PRIVATE"), dict(good, allow_management=True),
                      OSError("PRIVATE " + code)):
            monkeypatch.setattr(pair_network, "exchange", AsyncMock(side_effect=[reply]))
            with pytest.raises(ProviderError) as error:
                await lab.hub.join(code, "Mac")
            assert not any(secret in str(error.value) for secret in (code, "PRIVATE", TOKEN))
        monkeypatch.setattr(pair_network, "exchange", AsyncMock(return_value=good))
        monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", TOKEN)
        with pytest.raises(ProviderError):
            await lab.hub.join(code, "Mac")
        assert not pair_store.read()["outbound"]


async def test_shutdown_during_join_and_no_parallel_retry(lab, monkeypatch):
    code = (await lab.host.invite("Z13", HOST, FULL))["code"]
    started, release = asyncio.Event(), asyncio.Event()

    async def wait(*args):
        started.set()
        await release.wait()
        return {"name": "Z13", "token": TOKEN}

    monkeypatch.setattr(pair_network, "exchange", wait)
    with hub():
        pending = asyncio.create_task(lab.hub.join(code, "Mac"))
        try:
            await asyncio.wait_for(started.wait(), 10)
            with pytest.raises(ProviderError, match="progress"):
                await lab.hub.join(code, "Mac")
            await lab.hub.close()
        finally:
            release.set()
        with pytest.raises(ProviderError):
            await pending
        assert not pair_store.read()["outbound"]


async def test_store_failure_fails_closed(lab, monkeypatch):
    body = request(await lab.host.invite("Z13", HOST, FULL))
    monkeypatch.setattr(pair_store, "mutate", Mock(side_effect=OSError("PRIVATE path")))
    with pytest.raises(ProviderError) as error:
        await lab.host.redeem(body)
    assert "PRIVATE" not in str(error.value)
    await asyncio.wait_for(lab.listener.stopped.wait(), 10)
    with pytest.raises(ProviderError):
        await lab.host.redeem(body)
    monkeypatch.setattr(pair_store, "read", Mock(side_effect=OSError("PRIVATE path")))
    with pytest.raises(ProviderError, match="not permitted"):
        lab.host.authorize(TOKEN)


async def test_disconnect_during_redemption_waits_for_atomic_commit(lab, monkeypatch):
    import threading

    body = request(await lab.host.invite("Z13", HOST, VIEW))
    mutate = pair_store.mutate
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def paused(edit):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(30)
        return mutate(edit)

    monkeypatch.setattr(pair_store, "mutate", paused)
    pending = asyncio.create_task(lab.host.redeem(body))
    try:
        await asyncio.wait_for(started.wait(), 10)
        pending.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not pending.done()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    assert pending.cancelled()
    status = await lab.host.status()
    assert status["listening"] and len(status["inbound"]) == 1 and not lab.listener.closes
    with pytest.raises(ProviderError):
        await lab.host.redeem(body)


async def test_address_lost_while_still_bound(lab, monkeypatch):
    monkeypatch.setattr(pairing, "_CHECK", 0.05)
    monkeypatch.setattr(pairing, "_RETRY", 0.02)
    await lab.host.redeem(request(await lab.host.invite("Z13", HOST, VIEW)))
    lab.addresses = [OTHER]
    status = await lab.host.status()
    assert not status["listening"] and status["problem"] and status["address"] == HOST
    await asyncio.wait_for(lab.listener.stopped.wait(), 10)
    lab.listener.started.clear()
    lab.addresses.append(HOST)
    await asyncio.wait_for(lab.listener.started.wait(), 10)
    assert lab.listener.binds == [(HOST, 0), (HOST, PORT)]
    assert not (await lab.host.status())["problem"]


async def test_cancel_during_invite_leaves_no_open_listener(lab, monkeypatch):
    async def paused(*args):
        lab.listener.running = True
        lab.listener.started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(lab.listener, "start", paused)
    pending = asyncio.create_task(lab.host.invite("Z13", HOST, VIEW))
    try:
        await asyncio.wait_for(lab.listener.started.wait(), 10)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    status = await lab.host.status()
    assert not lab.listener.running and status["expires_at"] is None and not status["inbound"]
