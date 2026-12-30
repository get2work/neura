"""Read-only verification status. In-process dashboards and private listener, no browser or sockets."""

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qwen_proxy import accounts, captcha
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.local import devices, pairing
from qwen_proxy.settings import get_settings
from test_local_devices import (  # noqa: F401
    AUTH, CONTROL, GET, LIST, PEER, SAVE, TURN, app, connection, incoming, page, ready, roster, wire,
)
from test_neura_pair_api import INVITE, PAIR, authorized, offline, remote  # noqa: F401
from test_neura_roster import MANUAL, PAIR as HOST, save

FIELD = "qwen_verification"
LOCAL = "/ui/api/local"


@pytest.fixture
def state(monkeypatch):
    current = captcha.CaptchaState()
    monkeypatch.setattr(captcha, "CAPTCHA", current)
    return current


async def test_only_after_manual_handoff_on_an_existing_browser_account(app, state, monkeypatch):
    get_settings().share_verification = True
    added = RUNTIMES.web(accounts.BrowserAccount("browser-0123456789ab", "Private", "private-profile", 12345))
    monkeypatch.setattr(accounts, "load", Mock(side_effect=AssertionError("no account discovery")))
    async with connection(app) as http:
        async def check(value):
            result = await http.get(LOCAL)
            assert result.json()[FIELD] is value
            assert all(text not in result.text for text in (added.id, added.label, "private-profile", "SECRET"))

        await check(False)
        state.begin()
        await check(False)
        state.hand_to_human()
        await check(True)
        state._solve = asyncio.get_running_loop().create_future()
        await check(False)
        state._solve.cancel()
        state.block(60, "blocked", "SECRET")
        await check(False)
        state.end("blocked")
        added.captcha.begin()
        added.captcha.hand_to_human()
        await check(True)
        added.captcha.end("solved")
        await check(False)
        added.captcha.begin()
        await check(False)
        added.captcha._handed = 1
        assert FIELD not in (await http.get(LOCAL)).json()
        added.captcha._handed = False
        added.captcha.hand_to_human()
        with monkeypatch.context() as missing:
            missing.setattr(captcha, "CAPTCHA", None)
            await check(True)
        RUNTIMES.drop(added.id)
        await check(False)
        assert not added.started
        accounts.load.assert_not_called()


async def test_only_opted_in_authenticated_pair_gets_one_bit(app, state, offline, incoming, monkeypatch):
    state.begin()
    state.hand_to_human()
    state.last_tab = {"value": "SECRET"}
    async with app.router.lifespan_context(app), connection(app) as http:
        safe = await page(http)
        invitation = await http.post(PAIR + "/invite", headers=safe, json=INVITE)
        secret = pairing._decode(invitation.json()["code"])[-1]
        async with remote(offline.app) as peer:
            joined = await peer.post("/pair", json={"name": "Laptop", "secret": secret})
            auth = {devices.PEER_HEADER: joined.json()["token"]}
            assert FIELD not in (await peer.post(PEER, headers=auth, json=GET)).json()
            assert FIELD not in (await http.get(LOCAL)).json()
            get_settings().share_verification = True
            wrong = await peer.post(PEER, headers=AUTH, json=GET)
            assert wrong.status_code == 403 and FIELD not in wrong.text
            manual = await http.post(PEER, headers=AUTH, json=GET)
            assert manual.status_code == 200 and FIELD not in manual.text
            assert FIELD not in (await http.get(LOCAL, headers=AUTH)).text
            response = await peer.post(PEER, headers=auth, json=GET)
            assert response.json()[FIELD] is True and response.headers["cache-control"] == "no-store"
            assert not {"captcha", "accounts", "can_remove", "fallback"} & response.json().keys()
            assert "SECRET" not in response.text
            assert (await peer.post(PEER, headers=auth, json=SAVE)).status_code == 403
            state.end("solved")
            assert (await peer.post(PEER, headers=auth, json=GET)).json()[FIELD] is False
            for disabled in (False, 1, "true", None):
                get_settings().share_verification = disabled
                assert FIELD not in (await peer.post(PEER, headers=auth, json=GET)).text
            get_settings().share_verification = True
            monkeypatch.setattr(captcha, "CAPTCHA", None)
            missing = await peer.post(PEER, headers=auth, json=GET)
            assert missing.status_code == 200 and FIELD not in missing.text


async def test_revoked_during_status_read(app, state, authorized, monkeypatch):
    get_settings().share_verification = True
    state.begin()
    state.hand_to_human()

    async def slow():
        app.state.pairing.authorize.side_effect = devices.forbidden()
        return {"hardware": {}, "state": "off"}

    monkeypatch.setattr(app.state.providers.local, "snapshot", slow)
    async with remote(app.state.pairing._app) as peer:
        response = await peer.post(PEER, headers=AUTH, json=GET)
        assert response.status_code == 403 and FIELD not in response.text


async def test_paired_hub_drops_malformed_missing_offline_and_manual_status(app, monkeypatch):
    save(HOST)
    roster(MANUAL)
    monkeypatch.setenv(MANUAL["token_env"], secrets.token_hex(32))
    payload = {"hardware": {FIELD: "SECRET"}, "state": "off", "accounts": ["SECRET"]}

    @asynccontextmanager
    async def response(device, action, *, timeout):
        assert action == GET
        if not payload:
            raise devices.forbidden()

        async def chunks(size):
            yield json.dumps(payload).encode()

        yield SimpleNamespace(headers={"X-QP-Local-Allow": "management"}, content=SimpleNamespace(iter_chunked=chunks))

    monkeypatch.setattr(devices, "_request", response)
    async with connection(app) as http:
        for value in (True, 1, 0, "true", "false", None, {"name": "SECRET"}, [True], True, False):
            payload[FIELD] = value
            result = await http.get(LIST)
            manual, paired = result.json()["devices"]
            assert paired["online"] and manual["online"] and "SECRET" not in result.text
            assert FIELD not in manual["snapshot"]
            if type(value) is bool:
                assert paired["snapshot"][FIELD] is value
            else:
                assert FIELD not in paired["snapshot"]
        payload[FIELD] = True
        action = dict(GET, device=HOST["id"])
        headers = await page(http)
        assert (await http.post(CONTROL, headers=headers, json=action)).json()[FIELD] is True
        assert FIELD not in (await http.get(LIST, headers=AUTH)).text
        assert FIELD not in (await http.post(CONTROL, headers={**headers, **AUTH}, json=action)).text
        del payload[FIELD]
        assert FIELD not in (await http.get(LIST)).text
        payload.clear()
        assert all(not row["online"] and row["snapshot"] is None for row in (await http.get(LIST)).json()["devices"])


async def test_status_changes_do_not_change_inference_identity(app, wire, ready, monkeypatch):
    save(HOST)
    read = devices.transport._json

    async def status(*args):
        data = await read(*args)
        if "hardware" in data:
            data[FIELD] = len(wire.calls) == 1
        return data

    monkeypatch.setattr(devices.transport, "_json", status)
    [shown] = await devices.overview()
    assert shown["snapshot"][FIELD] is True
    result = await devices.infer(HOST["id"], TURN, expected=shown)
    assert result.status_code == 200 and len(ready[1]) == 1
    assert wire.calls[:-1] == [GET, GET] and FIELD not in wire.calls[-1]["expected"]
