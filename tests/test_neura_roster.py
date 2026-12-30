"""Persisted outbound devices through the dashboard and dispatch. No sockets or real credentials."""

import asyncio
import hashlib
import secrets
import threading
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse

from qwen_proxy.local import devices, pair_store
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import config_dir
from test_local_devices import (  # noqa: F401
    CONTROL, DEVICE, GET, LIST, SAVE, TOKEN, TURN, app, connection, page, ready, roster, wire,
)
from test_local_dispatch import AUTO, BODY, CHAT, host

PAIR_ID = "d-" + "1" * 32
FLAGS = {"allow_inference": True, "allow_management": True, "allow_automatic": True}
PAIR = {**{k: v for k, v in DEVICE.items() if k != "token_env"}, **FLAGS, "id": PAIR_ID, "token": TOKEN}
MANUAL = dict(DEVICE, endpoint="https://192.168.1.4:8443", name="Manual")


def save(*rows):
    pair_store.mutate(lambda data: data.update(outbound=list(rows)))


def test_join_and_poll_share_one_limit_and_uniqueness(monkeypatch):
    other = secrets.token_hex(32)
    monkeypatch.setenv(MANUAL["token_env"], other)
    roster(MANUAL)
    assert devices.validate_add(PAIR) is None
    assert not pair_store.read()["outbound"]
    for patch in ({"token": other}, {"endpoint": MANUAL["endpoint"]}, {"name": other}):
        row = {**PAIR, **patch}
        with pytest.raises(ProviderError) as conflict:
            devices.validate_add(row)
        assert conflict.value.http_status == 409
        save(row)
        with pytest.raises(ProviderError) as bad:
            devices._roster()
        assert bad.value.http_status == 503
        assert other not in str(conflict.value) + str(bad.value)
        save()
    for patch in ({"id": PAIR_ID}, {"name": "Device " + TOKEN}, {"id": TOKEN}):
        roster({**MANUAL, **patch})
        with pytest.raises(ProviderError):
            devices.validate_add(PAIR)
        save(PAIR)
        with pytest.raises(ProviderError):
            devices._roster()
        save()
    roster(MANUAL)
    pairs = [dict(PAIR, id=f"d-{i:032x}", endpoint=f"https://10.1.1.{i}:9000", token=secrets.token_hex(32))
             for i in range(2, 33)]
    save(*pairs)
    assert len(devices._roster()) == 32
    with pytest.raises(ProviderError):
        devices.validate_add(PAIR)
    save(*pairs, PAIR)
    with pytest.raises(ProviderError):
        devices._roster()


def test_invalid_pair_or_reused_listener_token_cannot_join(monkeypatch):
    for patch in ({"id": "here"}, {"endpoint": "https://localhost:9000"}, {"allow_management": 1},
                  {"token_env": DEVICE["token_env"]}, {"token": "a" * 64}, {"sha256": "bad"}):
        with pytest.raises(ProviderError):
            devices.validate_add({**PAIR, **patch})
    monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", TOKEN)
    with pytest.raises(ProviderError):
        devices.validate_add(PAIR)
    save(PAIR)
    with pytest.raises(ProviderError):
        devices._roster()


def test_no_local_inbound_credential_can_be_used_for_a_destination(monkeypatch):
    inbound = dict(FLAGS, name="Hub", id="d-" + "2" * 32, digest=hashlib.sha256(TOKEN.encode()).hexdigest())
    pair_store.mutate(lambda data: data.update(address="10.1.1.1", port=8443, inbound=[inbound]))
    with pytest.raises(ProviderError):
        devices.validate_add(PAIR)
    monkeypatch.setenv(MANUAL["token_env"], TOKEN)
    roster(MANUAL)
    with pytest.raises(ProviderError):
        devices._roster()


async def test_corrupt_pair_store_never_falls_back_to_manual(app, wire, caplog):
    roster(MANUAL)
    save()
    (config_dir() / "local-pairing" / "pairs.json").write_text(TOKEN, encoding="utf-8")
    async with connection(app) as http:
        response = await http.get(LIST)
        assert response.status_code == 503 and TOKEN not in response.text + caplog.text
    assert not wire.calls


async def test_paired_permissions_need_live_scopes_and_do_not_leak(app, wire, monkeypatch, caplog):
    save(PAIR)
    assert TOKEN not in repr(devices._roster())
    thread = threading.get_ident()
    read = pair_store.read

    def off_loop():
        assert threading.get_ident() != thread
        return read()

    monkeypatch.setattr(pair_store, "read", off_loop)
    wire.scopes = "inference"
    async with connection(app) as http:
        headers = await page(http)
        result = await http.get(LIST)
        [row] = result.json()["devices"]
        assert row["paired"] and row["online"] and row["allow_inference"]
        assert not row["allow_automatic"] and not row["allow_management"]
        action = dict(SAVE, device=PAIR_ID, binding=row["binding"])
        assert (await http.post(CONTROL, headers=headers, json=action)).status_code == 403
        with pytest.raises(ProviderError):
            await devices.infer(PAIR_ID, TURN, automatic=True)
        wire.offline = True
        offline = await http.get(LIST)
        [down] = offline.json()["devices"]
        assert down["paired"] and not down["online"] and not any(down[k] for k in FLAGS)
        assert (await http.post(CONTROL, headers=headers, json=action)).status_code == 503
        assert wire.calls == [GET] * 5
        wire.offline, wire.scopes = False, "management"
        saved = await http.post(CONTROL, headers=headers, json=action)
        assert saved.status_code == 200 and wire.calls[-2:] == [GET, SAVE]
        assert TOKEN not in result.text + offline.text + saved.text + caplog.text


async def test_pair_binding_expected_identity_and_no_retargeting(app, wire, ready, caplog):
    local, calls = ready
    save(PAIR)
    [shown] = await devices.overview()
    headers = {"X-Local-Device": PAIR_ID, "X-Local-Bindings": PAIR_ID + ":" + shown["binding"]}
    async with connection(app) as http:
        reply = await http.post(CHAT, headers=headers, json=TURN)
        assert reply.status_code == 200 and TOKEN not in reply.text + caplog.text
        assert wire.calls[-1]["expected"]["revision"] == local._worker.revision
        assert TOKEN not in str(wire.calls)
        local._worker.revision = "b" * 40
        with pytest.raises(ProviderError):
            await devices.infer(PAIR_ID, TURN, expected=shown)
        before = len(wire.calls)
        save(dict(PAIR, token=secrets.token_hex(32)))
        assert devices._roster()[0].public_binding() == shown["binding"]
        with pytest.raises(ProviderError):
            await devices.infer(PAIR_ID, TURN, expected=shown)
        save(dict(PAIR, sha256="ab" * 32))
        assert (await http.post(CHAT, headers=headers, json=TURN)).status_code == 409
        with pytest.raises(ProviderError) as stale:
            await devices.manage(PAIR_ID, SAVE, binding=shown["binding"])
        assert stale.value.http_status == 409 and len(wire.calls) == before and len(calls) == 1


async def test_pair_removed_during_scope_check_never_receives_write_or_prompt(monkeypatch):
    async def remove(device, action):
        assert action == GET
        save()
        return host()["snapshot"], FLAGS

    monkeypatch.setattr(devices, "_control", remove)
    monkeypatch.setattr(devices, "_request", None)
    for function, request in ((devices.manage, SAVE), (devices.infer, BODY)):
        save(PAIR)
        with pytest.raises(ProviderError) as missing:
            await function(PAIR_ID, request)
        assert missing.value.http_status == 404


async def test_short_status_deadlines_are_concurrent(monkeypatch):
    monkeypatch.setenv(MANUAL["token_env"], secrets.token_hex(32))
    roster(MANUAL)
    save(PAIR)
    started = asyncio.Event()

    @asynccontextmanager
    async def silent(device, action, *, timeout):
        assert action == GET and 0 < timeout <= 3
        if device.paired:
            started.set()
        else:
            await started.wait()
        raise devices._failed(504)
        yield

    monkeypatch.setattr(devices, "_request", silent)
    rows = await asyncio.wait_for(devices.overview(), 60)
    assert len(rows) == 2 and all(not row["online"] for row in rows)


async def test_auto_skips_offline_pair_only_not_denied_peers(app, monkeypatch):
    monkeypatch.setenv(MANUAL["token_env"], secrets.token_hex(32))
    roster({**MANUAL, **FLAGS})
    save(PAIR)
    offline = True

    async def status(device, action):
        assert action == GET
        if device.paired and offline:
            raise devices.forbidden()
        return host()["snapshot"], dict(FLAGS, allow_inference=not device.paired)

    infer = AsyncMock(return_value=JSONResponse({"model": BODY["model"]}))
    monkeypatch.setattr(devices, "_control", status)
    monkeypatch.setattr(devices, "infer", infer)
    headers = {**AUTO, "X-Local-Allow": "studio," + PAIR_ID}
    async with connection(app) as http:
        manual, pair = (await http.get(LIST)).json()["devices"]
        assert "paired" not in manual and pair["paired"] and not pair["online"]
        assert (await http.post(CHAT, headers={"X-Local-Device": PAIR_ID}, json=BODY)).status_code == 403
        infer.assert_not_awaited()
        assert (await http.post(CHAT, headers=headers, json=BODY)).status_code == 200
        assert infer.await_count == 1 and infer.await_args.args[0] == "studio"
        offline = False
        assert (await http.post(CHAT, headers=headers, json=BODY)).status_code == 403
        assert infer.await_count == 1
