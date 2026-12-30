"""Paired Qwen through both ASGI apps. No real network, browser or provider."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from account_fakes import ID_A, browser_account, configure
from qwen_proxy import accounts, settings
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.errors import AccountNotSignedIn
from qwen_proxy.server import eventlog, paired_qwen, shared_web
from qwen_proxy.contracts import DEFAULT_MODEL
from qwen_proxy.local import devices, pair_store
from qwen_proxy.providers.errors import ProviderError
from test_local_devices import AUTH, DEVICE, PEER, TOKEN, app, connection, page, roster  # noqa: F401
from test_neura_pair_api import PAIR, offline, remote  # noqa: F401
from test_neura_pair_store import BIND, inbound, outbound

URL = "/ui/api/paired-qwen"
ACCOUNT = {"id": "default", "label": "My login", "identity": "f" * 64}
SECOND = {"id": "browser-123456abcdef", "label": "Work", "identity": "e" * 64}
PERMIT = {"account": ACCOUNT["id"], "identity": ACCOUNT["identity"], "grant": "c" * 32}
MAC = dict(inbound(), digest=hashlib.sha256(TOKEN.encode()).hexdigest(), allow_management=True)
HOST = dict(outbound(), token=TOKEN)
MESSAGES = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "yes"},
            {"role": "user", "content": "another?"}]
STATUS = {"qwen": "status"}
CHAT = {"qwen": "chat", "grant": PERMIT["grant"], "model": DEFAULT_MODEL, "messages": MESSAGES}
OFF = {"grant": None, "model": None}
DISABLE = {"device": MAC["id"], "expected": PERMIT["grant"], "account": None, "stamp": None, "confirm": True}
SEND = {"device": HOST["id"], "binding": devices._device(HOST, paired=True).public_binding(), "confirm": True,
        "model": DEFAULT_MODEL, "messages": MESSAGES, "grant": PERMIT["grant"]}


@pytest.fixture
def web(monkeypatch):
    rows = [ACCOUNT, SECOND]
    monkeypatch.setattr(shared_web, "available", lambda: list(rows))
    monkeypatch.setattr(shared_web, "refresh", AsyncMock())
    monkeypatch.setattr(shared_web, "active", AsyncMock(return_value=True))
    monkeypatch.setattr(shared_web, "answer", AsyncMock(return_value="hello"))
    monkeypatch.setattr(shared_web, "rows", rows, raising=False)
    return shared_web


def store(**extra):
    pair_store.mutate(lambda data: data.update(BIND, inbound=[dict(MAC, **extra)]))


def test_private_strict_grant():
    store(qwen=PERMIT)
    saved = pair_store.read()
    assert saved["inbound"][0]["qwen"] == PERMIT and PERMIT["identity"] not in repr(saved)
    for bad in (None, {}, True, dict(PERMIT, extra=True), dict(PERMIT, account="code-123456abcdef"),
                dict(PERMIT, account="My login"), dict(PERMIT, identity="email"), dict(PERMIT, identity="A" * 64),
                dict(PERMIT, grant="a" * 31), dict(PERMIT, grant="F" * 32), dict(PERMIT, grant=None)):
        with pytest.raises(ProviderError):
            store(qwen=bad)
    with pytest.raises(ProviderError):
        pair_store.mutate(lambda data: data.update(outbound=[dict(HOST, qwen=PERMIT)]))
    for bad in (None, True, "a" * 31, "A" * 32, "g" * 32):
        with pytest.raises(ProviderError):
            store(qwen_revoked=bad)
    with pytest.raises(ProviderError):
        store(qwen=PERMIT, qwen_revoked="a" * 32)
    with pytest.raises(ProviderError):
        pair_store.mutate(lambda data: data.update(outbound=[dict(HOST, qwen_revoked="a" * 32)]))
    assert pair_store.read() == saved


async def test_explicit_consent_fresh_identity_cas_and_revoke(app, web, offline):
    store()
    async with connection(app) as http, remote(app.state.pairing._app) as peer:
        safe = await page(http)
        assert (await peer.post(PEER, headers=AUTH, json=STATUS)).json() == OFF
        assert (await peer.post(PEER, headers=AUTH, json=CHAT)).status_code == 403
        web.refresh.assert_not_awaited()
        local = await http.get(URL)
        assert local.headers["cache-control"] == "no-store"
        first, second = local.json()["accounts"]
        assert first == {"id": "default", "label": "My login", "stamp": first["stamp"]}
        assert first["stamp"] != second["stamp"] and ACCOUNT["identity"] not in local.text
        assert local.json()["roster_error"] is False
        assert local.json()["inbound"] == [{"id": MAC["id"], "name": MAC["name"], "account": None,
                                           "grant": None, "revision": None}]
        web.refresh.assert_awaited_once_with(app)
        change = dict(DISABLE, account="default", stamp=first["stamp"], expected=None)
        web.rows[0] = dict(ACCOUNT, identity="1" * 64)
        assert (await http.post(URL + "/share", headers=safe, json=change)).status_code == 409
        web.rows[0] = ACCOUNT
        a, b = await asyncio.gather(*(http.post(URL + "/share", headers=safe, json=change) for _ in range(2)))
        assert sorted([a.status_code, b.status_code]) == [200, 409]
        grant = pair_store.read()["inbound"][0]["qwen"]["grant"]
        assert re.fullmatch(r"[0-9a-f]{32}", grant)
        result = await peer.post(PEER, headers=AUTH, json=STATUS)
        assert result.json() == {"grant": grant, "model": DEFAULT_MODEL}
        assert result.headers["cache-control"] == "no-store"
        assert (await http.get(PAIR)).json()["inbound"] == [{k: v for k, v in MAC.items() if k != "digest"}]
        replace = dict(change, account=SECOND["id"], stamp=second["stamp"], expected=grant)
        assert (await http.post(URL + "/share", headers=safe, json=replace)).json() == {"ok": True}
        assert (await peer.post(PEER, headers=AUTH, json=dict(CHAT, grant=grant))).status_code == 403
        assert (await http.post(URL + "/share", headers=safe, json=dict(DISABLE, expected=grant))).status_code == 409
        web.rows.clear()
        web.refresh.side_effect = RuntimeError("SECRET")
        [row] = (await http.get(URL)).json()["inbound"]
        assert row["revision"] == row["grant"] != grant and row["account"] == SECOND["id"]
        assert (await peer.post(PEER, headers=AUTH, json=STATUS)).json() == OFF
        assert (await http.post(URL + "/share", headers=safe, json=dict(DISABLE, expected=row["grant"]))).json() == {"ok": True}
        [off] = (await http.get(URL)).json()["inbound"]
        assert off["grant"] is off["account"] is None and off["revision"] != row["grant"]
        assert re.fullmatch(r"[0-9a-f]{32}", off["revision"])
        assert pair_store.read()["inbound"] == [dict(MAC, qwen_revoked=off["revision"])]
        assert (await peer.post(PEER, headers=AUTH, json=STATUS)).json() == OFF
        store(qwen=PERMIT)
        assert (await http.post(PAIR + "/revoke", headers=safe, json={"id": MAC["id"]})).status_code == 200
        assert pair_store.read()["inbound"] == []
        assert (await peer.post(PEER, headers=AUTH, json=STATUS)).status_code == 403
    web.answer.assert_not_awaited()


async def test_attached_signed_out_account_only_allows_revocation(app, offline, monkeypatch):
    store()
    monkeypatch.setattr(shared_web, "refresh", AsyncMock())
    work = browser_account(ID_A, "Work", 23456)
    configure(work)
    runtime = RUNTIMES.web(work)
    await runtime.check_login("work@example.invalid")
    transport = runtime.client().transport
    tab = SimpleNamespace(closed=False, evaluate=AsyncMock(return_value=None))
    monkeypatch.setattr(transport, "_page", tab)
    async with connection(app) as http, remote(app.state.pairing._app) as peer:
        safe = await page(http)
        [row] = (await http.get(URL)).json()["accounts"]
        enable = dict(DISABLE, account=ID_A, stamp=row["stamp"], expected=None)
        assert (await http.post(URL + "/share", headers=safe, json=enable)).status_code == 200
        grant = (await peer.post(PEER, headers=AUTH, json=STATUS)).json()["grant"]
        assert grant

        with pytest.raises(AccountNotSignedIn):
            await transport._check_who(tab)
        assert runtime.switches.logged_in is False and transport.attached
        tab.evaluate.reset_mock()
        assert not await shared_web.active(app, ID_A, accounts.confirmed_login(ID_A))
        assert (await peer.post(PEER, headers=AUTH, json=STATUS)).json() == OFF
        status = (await http.get(URL)).json()
        assert status["accounts"] == [] and status["inbound"][0]["revision"] == grant
        assert (await http.post(URL + "/share", headers=safe, json=dict(enable, expected=grant))).status_code == 409
        assert (await http.post(URL + "/share", headers=safe, json=dict(DISABLE, expected=grant))).status_code == 200
        assert "qwen" not in pair_store.read()["inbound"][0]
        tab.evaluate.assert_not_awaited()


async def test_pending_grant_cannot_restore_revoked_access(app, web):
    store()
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow_first(app):
        if not started.is_set():
            started.set()
            await resume.wait()

    async with connection(app) as http:
        headers = await page(http)
        account = (await http.get(URL)).json()["accounts"][0]
        enable = dict(DISABLE, account=account["id"], stamp=account["stamp"], expected=None)
        web.refresh.side_effect = slow_first

        async def change(body):
            return (await http.post(URL + "/share", headers=headers, json=body)).status_code

        pending = asyncio.create_task(change(enable))
        try:
            await asyncio.wait_for(started.wait(), 10)
            assert await change(enable) == 200
            grant = pair_store.read()["inbound"][0]["qwen"]["grant"]
            assert await change(dict(DISABLE, expected=grant)) == 200
        finally:
            resume.set()
            late = await pending
        assert late == 409 and "qwen" not in pair_store.read()["inbound"][0]
        revision = (await http.get(URL)).json()["inbound"][0]["revision"]
        assert await change(dict(enable, expected=revision)) == 200
        [row] = (await http.get(URL)).json()["inbound"]
        assert row["revision"] == row["grant"] not in (None, grant, revision)
        assert "qwen_revoked" not in pair_store.read()["inbound"][0]
        assert await change(dict(DISABLE, expected=row["revision"])) == 200
        assert await change(dict(enable, expected=revision)) == 409


async def test_roster_error_preserves_revocation(app, web):
    store(qwen=PERMIT)
    roster({"invalid": "SECRET"})
    async with connection(app) as http:
        result = await http.get(URL)
        assert result.json()["roster_error"] is True and result.json()["outbound"] == []
        assert "SECRET" not in result.text
        [row] = result.json()["inbound"]
        assert row["revision"] == DISABLE["expected"]
        assert (await http.post(URL + "/share", headers=await page(http), json=DISABLE)).status_code == 200
        assert (await http.get(URL)).json()["inbound"][0]["grant"] is None


async def test_peer_status_checks_only_current_granted_browser(app, web):
    store()
    async with remote(app.state.pairing._app) as peer:
        async def status():
            return (await peer.post(PEER, headers=AUTH, json=STATUS)).json()

        assert await status() == OFF
        store(qwen=PERMIT)
        assert (await peer.post(PEER, json=STATUS)).status_code == 403
        web.active.assert_not_awaited()
        web.active.return_value = False
        assert await status() == OFF
        web.active.assert_awaited_once_with(app, ACCOUNT["id"], ACCOUNT["identity"])

        async def revoke(*args):
            store()
            return True

        web.active.side_effect = revoke
        assert await status() == OFF
        web.refresh.assert_not_awaited()
        web.answer.assert_not_awaited()


async def test_loopback_and_exact_requests_only(app, web, monkeypatch):
    store(qwen=PERMIT)
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_ALLOW", "inference,management,automatic")
    async with connection(app) as http, remote(app.state.pairing._app) as peer:
        safe = await page(http)
        for extra in (AUTH, {"Via": "edge"}, {"Forwarded": "for=127.0.0.1"}):
            assert (await http.get(URL, headers=extra)).status_code == 403
            for path, data in (("/share", DISABLE), ("/chat", SEND)):
                assert (await http.post(URL + path, headers={**safe, **extra}, json=data)).status_code == 403
        for path, data in (("/share", DISABLE), ("/chat", SEND)):
            assert (await http.post(URL + path, json=data)).status_code == 403
            for bad in (dict(data, confirm=1), dict(data, url="private"), *({k: v for k, v in data.items() if k != key}
                                                                           for key in data)):
                assert (await http.post(URL + path, headers=safe, json=bad)).status_code == 400
        enable = dict(DISABLE, account="default", stamp="1" * 64)
        for bad in (dict(enable, account="code-123456abcdef"), dict(enable, stamp=None),
                    dict(enable, expected=1), dict(DISABLE, stamp="1" * 64)):
            assert (await http.post(URL + "/share", headers=safe, json=bad)).status_code == 400
        unknown = dict(enable, device=HOST["id"])
        assert (await http.post(URL + "/share", headers=safe, json=unknown)).status_code == 409
        assert (await http.post(PEER, headers=AUTH, json=CHAT)).status_code == 403
        assert (await peer.post(PEER, json=CHAT)).status_code == 403
        for bad in (dict(CHAT, model="other"), dict(CHAT, tools=[]), dict(CHAT, project="x"), dict(CHAT, stream=True),
                    dict(CHAT, token=TOKEN), dict(CHAT, qwen="status"), dict(STATUS, grant=None)):
            assert (await peer.post(PEER, headers=AUTH, json=bad)).status_code in (400, 403)
        for messages in ([], MESSAGES[:2], [MESSAGES[1]], [MESSAGES[0]] * 3, MESSAGES[:2] * 16 + MESSAGES[:1],
                         [{"role": "system", "content": "hello"}], [dict(MESSAGES[0], other=True)],
                         *([dict(MESSAGES[0], content=v)] for v in (1, " ", "é" * 32769, [{"type": "text", "text": "data"}],
                                                                    [{"type": "image_url", "image_url": "https://example.org"}]))):
            assert (await peer.post(PEER, headers=AUTH, json=dict(CHAT, messages=messages))).status_code in (400, 403, 413)
            assert (await http.post(URL + "/chat", headers=safe, json=dict(SEND, messages=messages))).status_code in (400, 413)
    web.refresh.assert_not_awaited()
    web.answer.assert_not_awaited()


async def test_live_grant_only_no_error_or_secret_echo(app, web, caplog):
    store(qwen=PERMIT)
    pair_store.mutate(lambda data: data["inbound"].append(inbound(1)))
    async with remote(app.state.pairing._app) as peer:
        other = {devices.PEER_HEADER: hashlib.sha256(b"in:1").hexdigest()}
        assert (await peer.post(PEER, headers=other, json=STATUS)).json() == OFF
        assert (await peer.post(PEER, headers=other, json=CHAT)).status_code == 403
        web.rows[0] = dict(ACCOUNT, identity="0" * 64)
        assert (await peer.post(PEER, headers=AUTH, json=CHAT)).status_code == 403
        web.answer.assert_not_awaited()
        web.rows[0] = ACCOUNT
        seen = []

        async def revoke(app, account, identity, messages, allowed):
            seen.append(await allowed())
            store(qwen=dict(PERMIT, grant="d" * 32))
            seen.append(await allowed())
            return "SECRET"

        web.answer.side_effect = revoke
        result = await peer.post(PEER, headers=AUTH, json=CHAT)
        assert seen == [True, False] and result.status_code == 403 and "SECRET" not in result.text
        store(qwen=PERMIT)
        web.answer.side_effect = [RuntimeError("SECRET"), TOKEN, app.state.ui.token, ACCOUNT["identity"], "x" * 524288]
        for _ in range(5):
            result = await peer.post(PEER, headers=AUTH, json=CHAT)
            assert result.status_code >= 400
            assert all(value not in result.text + caplog.text for value in (TOKEN, app.state.ui.token, "SECRET"))
    web.refresh.assert_not_awaited()


@pytest.fixture
def wire(app, monkeypatch):
    # Both roles use real private stores; only the pinned HTTPS hop is replaced.
    home = settings.config_dir()
    host = ContextVar("host", default=False)
    monkeypatch.setattr(settings, "config_dir", lambda: home.with_name("host") if host.get() else home)
    reset = host.set(True)
    store(qwen=PERMIT, allow_inference=False, allow_management=False, allow_automatic=False)
    host.reset(reset)
    pair_store.mutate(lambda data: data.update(outbound=[HOST]))
    state = SimpleNamespace(calls=[], error=False, change=False, reply=None)

    @asynccontextmanager
    async def post(session, url, *, data, headers, ssl, allow_redirects):
        state.calls.append(json.loads(data))
        assert not allow_redirects and not session.trust_env and not session.auto_decompress
        assert url == HOST["endpoint"] + PEER and ssl.fingerprint.hex() == HOST["sha256"]
        assert headers == {**AUTH, "Accept": "application/json", "Accept-Encoding": "identity",
                           "Content-Type": "application/json"}
        assert 0 < session.timeout.total <= 600
        if state.error:
            raise OSError("SECRET")
        reset = host.set(True)
        try:
            async with remote(app.state.pairing._app) as peer:
                result = await peer.post(PEER, headers=headers, content=data)
        finally:
            host.reset(reset)
        if state.change:
            pair_store.mutate(lambda data: data["outbound"].clear())

        async def chunks(size):
            yield result.content if state.reply is None else state.reply

        yield SimpleNamespace(status=result.status_code, headers=result.headers, content_type="application/json",
                              content=SimpleNamespace(iter_chunked=chunks))

    monkeypatch.setattr(aiohttp.ClientSession, "post", post)
    return state


async def test_paired_only_pin_preflight_no_fallback_or_retries(app, web, wire, monkeypatch, caplog):
    count = eventlog.REQUESTS.running
    monkeypatch.setenv(DEVICE["token_env"], hashlib.sha256(b"manual").hexdigest())
    roster(DEVICE)
    async with connection(app) as http:
        safe = await page(http)
        status = await http.get(URL)
        assert status.json()["outbound"] == [{"id": HOST["id"], "name": HOST["name"], "online": True,
                                             **{k: SEND[k] for k in ("grant", "model", "binding")}}]
        web.refresh.assert_not_awaited()
        assert wire.calls == [STATUS]
        for changes in ({"device": DEVICE["id"]}, {"binding": "a" * 64}, {"model": "x"}):
            response = await http.post(URL + "/chat", headers=safe, json={**SEND, **changes})
            assert response.status_code >= 400
        assert wire.calls == [STATUS]
        stale = await http.post(URL + "/chat", headers=safe, json=dict(SEND, grant="b" * 32))
        assert stale.status_code >= 400 and wire.calls == [STATUS, STATUS]
        response = await http.post(URL + "/chat", headers=safe, json=SEND)
        assert response.json() == {"text": "hello"} and wire.calls == [STATUS] * 3 + [CHAT]
        assert web.answer.await_args.args[:4] == (app, "default", ACCOUNT["identity"], MESSAGES)
        web.refresh.assert_not_awaited()
        for wire.reply in (b'{"grant":null,"model":null,"token":"SECRET"}', b"x" * 1000000):
            assert (await http.get(URL)).json()["outbound"][0]["online"] is False
        wire.reply = None
        wire.error = True
        failed = await http.post(URL + "/chat", headers=safe, json=SEND)
        assert failed.status_code >= 400 and "SECRET" not in failed.text + caplog.text
        wire.error, wire.change = False, True
        assert (await http.post(URL + "/chat", headers=safe, json=SEND)).status_code >= 400
        assert wire.calls[4:] == [STATUS] * 4
        web.answer.assert_awaited_once()
        assert not app.state.shared_turns and eventlog.REQUESTS.running == count


async def test_replaced_login_not_shown_as_current_and_grant_still_revocable(app, web):
    store(qwen=PERMIT)
    web.rows[0] = dict(ACCOUNT, identity="a" * 64)
    async with connection(app) as http:
        [row] = (await http.get(URL)).json()["inbound"]
        assert row["grant"] == PERMIT["grant"] and row["account"] is None
        assert (await http.post(URL + "/share", headers=await page(http), json=DISABLE)).json() == {"ok": True}


async def test_revoke_during_final_identity_read_blocks_response(app, web):
    store(qwen=PERMIT)

    def revoke():
        store()
        return [ACCOUNT]

    async def answer(*args):
        web.available = revoke
        return "late answer"

    web.answer.side_effect = answer
    async with remote(app.state.pairing._app) as peer:
        response = await peer.post(PEER, headers=AUTH, json=CHAT)
        assert response.status_code == 403 and "late answer" not in response.text


async def test_stopping_during_preflight_rejects_dispatch(app, web, wire, monkeypatch):
    count = eventlog.REQUESTS.running

    async def probe(device):
        monkeypatch.setattr(eventlog, "_stopping", True)
        return {key: SEND[key] for key in ("grant", "model")}

    check = AsyncMock(side_effect=probe)
    monkeypatch.setattr(paired_qwen, "_probe", check)
    async with connection(app) as http:
        headers = await page(http)
        for _ in range(2):
            result = await http.post(URL + "/chat", headers=headers, json=SEND)
            assert result.status_code == 503 and not wire.calls
            assert not app.state.shared_turns and eventlog.REQUESTS.running == count
        check.assert_awaited_once()


async def test_shutdown_cancels_hub_preflight(app, web, wire, monkeypatch):
    count = eventlog.REQUESTS.running
    probing = asyncio.Event()

    async def wait(device):
        probing.set()
        await asyncio.Future()

    monkeypatch.setattr(paired_qwen, "_probe", wait)
    settings.get_settings().code_mode = "off"
    async with connection(app) as http:
        async with app.router.lifespan_context(app):
            turns = app.state.shared_turns
            posting = asyncio.create_task(http.post(URL + "/chat", headers=await page(http), json=SEND))
            await asyncio.wait_for(probing.wait(), 10)
            running = (await http.get("/ui/api/control")).json()["running_requests"]
            tracked = len(turns)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(posting, 5)
    assert running == count + 1 and tracked == 1 and not wire.calls
    assert not turns and eventlog.REQUESTS.running == count


async def test_stop_while_probing_does_not_send_prompt(app, web, wire, monkeypatch):
    count = eventlog.REQUESTS.running
    probing, stopped = asyncio.Event(), asyncio.Event()

    async def wait(device):
        try:
            probing.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(paired_qwen, "_probe", wait)
    async with connection(app) as http:
        safe = await page(http)
    path = URL + "/chat"
    scope = {"type": "http", "http_version": "1.1", "scheme": "http", "method": "POST", "path": path,
             "raw_path": path.encode(), "query_string": b"", "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8090),
             "headers": [(b"host", b"127.0.0.1:8090"), (b"content-type", b"application/json"),
                         *((k.lower().encode(), v.encode()) for k, v in safe.items())]}
    incoming = [{"type": "http.request", "body": json.dumps(SEND).encode()}]

    async def receive():
        if incoming:
            return incoming.pop()
        await probing.wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(app(scope, receive, AsyncMock()), 5)
    assert stopped.is_set() and not wire.calls
    assert not app.state.shared_turns and eventlog.REQUESTS.running == count


async def test_refresh_before_enable_not_revoke_and_never_block_on_default(app, web, monkeypatch):
    store(qwen=PERMIT)
    async with connection(app) as http:
        safe = await page(http)
        account, second = (await http.get(URL)).json()["accounts"]
        web.refresh.reset_mock()

        async def changed(app):
            web.rows[0] = dict(ACCOUNT, identity="9" * 64)

        web.refresh.side_effect = changed
        data = dict(DISABLE, account=account["id"], stamp=account["stamp"])
        assert (await http.post(URL + "/share", headers=safe, json=data)).status_code == 409
        web.refresh.assert_awaited_once_with(app)
        web.refresh.reset_mock()
        never = asyncio.Event()

        async def slow(app):
            await never.wait()

        web.refresh.side_effect = slow
        monkeypatch.setattr(paired_qwen, "_REFRESH_SECONDS", 0.01)
        result = await asyncio.wait_for(http.get(URL), 5)
        assert result.json()["accounts"] == [second]
        assert result.json()["inbound"][0]["grant"] == PERMIT["grant"]
        assert (await http.post(URL + "/share", headers=safe, json=DISABLE)).json() == {"ok": True}
        web.refresh.assert_awaited_once_with(app)


async def test_inert_text_links_limits_expiry_no_retry(app, web, wire, monkeypatch):
    async with connection(app) as http:
        safe = await page(http)
        messages = [MESSAGES[0], dict(MESSAGES[1], content="See https://example.org"), MESSAGES[-1]]
        for content in (messages, [{"role": "user", "content": "é" * 32768}]):
            result = await http.post(URL + "/chat", headers=safe, json=dict(SEND, messages=content))
            assert result.json() == {"text": "hello"}
            assert wire.calls[-1] == dict(CHAT, messages=content)
        async def hang(*args):
            await asyncio.Event().wait()

        monkeypatch.setattr(paired_qwen, "_TURN_SECONDS", 0.01)
        web.answer.side_effect = hang
        failed = await asyncio.wait_for(http.post(URL + "/chat", headers=safe, json=SEND), 5)
        assert failed.status_code >= 400 and "SECRET" not in failed.text
        assert wire.calls[4:] == [STATUS, CHAT] and web.answer.await_count == 3
        for text in (TOKEN, safe["X-QP-Token"]):
            secret = dict(SEND, messages=[dict(MESSAGES[0], content=text)])
            assert (await http.post(URL + "/chat", headers=safe, json=secret)).status_code >= 400
        assert len(wire.calls) == 6
