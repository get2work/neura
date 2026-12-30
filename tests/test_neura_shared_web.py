"""Paired text via the host's registered backend. Only the browser and Qwen replies are synthetic."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from account_fakes import CODE_A, ID_A, ID_B, LoginChrome, browser_account, code_account, configure, fast_browsers
from qwen_proxy import accounts, browser, cdp, usage
from qwen_proxy.account_runtime import DEFAULT_WEB, RUNTIMES
from qwen_proxy.client import QwenClient
from qwen_proxy.contracts import DEFAULT_MODEL, ContentEvent, DoneEvent, ErrorEvent, MediaEvent, ReasoningEvent, ToolCallsEvent
from qwen_proxy.errors import ModelQuotaExhausted, QuotaExhausted, QwenError, UpstreamStalled
from qwen_proxy.local import pair_store
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import app as server, eventlog, shared_web
from qwen_proxy.settings import Settings, get_settings, set_settings
from test_b_browser import CHALLENGE, Resp, quiet_captcha  # noqa: F401
from test_integration_chat import qwen_sse
from test_local_devices import AUTH, PEER, TOKEN, connection, page
from test_neura_pair_api import offline, remote  # noqa: F401
from test_neura_pair_store import BIND, inbound

MESSAGES = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "previous"},
            {"role": "user", "content": "last"}]
POST = "/api/v2/chat/completions"
NEW = "/api/v2/chats/new"
END = 'data: {"choices":[{"delta":{"phase":"answer","status":"finished"}}]}\n\n'


async def yes():
    return True


def reply(chrome, end=END):
    def respond(args):
        chrome.sent.append(json.loads(args["body"]))
        stream = qwen_sse("plain", " answer", think="SECRET reasoning").replace("data: [DONE]", end + "data: [DONE]")
        return Resp(ct="text/event-stream", chunks=[stream])
    chrome.routes[POST] = respond


@pytest.fixture
async def host(monkeypatch, offline):
    set_settings(Settings(auto_login="password", project_id="private", code_mode="prefer", fallback_models="qwen3.8-max",
                          update_check=False, api_key="PRIVATE"))
    fast_browsers(monkeypatch)
    monkeypatch.setattr(eventlog, "_stopping", False)
    monkeypatch.setattr(shared_web, "_default", None)
    monkeypatch.setattr(cdp, "launch_chrome", AsyncMock(side_effect=AssertionError("launch")))
    monkeypatch.setattr(browser, "relogin", AsyncMock(side_effect=AssertionError("login")))
    async with LoginChrome("host") as chrome:
        tab = chrome.add_tab("https://chat.qwen.ai/")
        reply(chrome)
        backend = QwenClient(browser.BrowserTransport(port=chrome.port))
        factory = Mock(return_value=backend)
        app = server.create_app(factory)
        try:
            yield SimpleNamespace(chrome=chrome, tab=tab, app=app, backend=backend, factory=factory)
        finally:
            await RUNTIMES.close()
            await backend.close()
        browser.relogin.assert_not_called()
        cdp.launch_chrome.assert_not_called()


async def owner(host):
    await shared_web.refresh(host.app)
    [row] = await asyncio.to_thread(shared_web.available)
    assert row == {"id": "default", "label": "default", "identity": accounts.confirmed_login("default")}
    return row["identity"]


async def test_host_share_to_peer_through_both_apps_without_other_accounts(host):
    mac = dict(inbound(), digest=hashlib.sha256(TOKEN.encode()).hexdigest())
    pair_store.mutate(lambda data: data.update(BIND, inbound=[mac]))
    url = "/ui/api/paired-qwen"
    async with connection(host.app) as http, remote(host.app.state.pairing._app) as peer:
        headers = await page(http)
        [row] = (await http.get(url)).json()["accounts"]
        assert row["id"] == "default" and "identity" not in row
        grant = dict(account="default", device=mac["id"], stamp=row["stamp"], expected=None, confirm=True)
        assert (await http.post(url + "/share", headers=headers, json=grant)).status_code == 200
        status = (await peer.post(PEER, headers=AUTH, json={"qwen": "status"})).json()
        assert status["grant"] and status["model"] == DEFAULT_MODEL
        body = dict(status, qwen="chat", messages=MESSAGES)
        for _ in range(2):
            response = await peer.post(PEER, headers=AUTH, json=body)
            assert response.json() == {"text": "plain answer"}
    assert len(host.chrome.created) == len(host.chrome.sent) == 2
    assert len({post["chatId"] for post in host.chrome.sent}) == 2
    for create, post in zip(host.chrome.created, host.chrome.sent):
        assert create["models"] == [DEFAULT_MODEL] and not create["project_id"]
        assert post["model"] == DEFAULT_MODEL and create["chat_mode"] == post["chat_mode"] == "normal"
        [message] = post["messages"]
        assert message["chat_type"] == "t2t" and message["files"] == [] and message["parent_id"] is None
        assert message["feature_config"]["auto_search"] is False and message["feature_config"]["thinking_enabled"] is False
        assert all(m["content"] in message["content"] for m in MESSAGES)
    assert len(host.tab.started) == 4
    assert all(a["require_owner"] and a["local_token"] and "Authorization" not in a["headers"] for a in host.tab.started)
    assert all(a["redirect"] == "error" for a in host.tab.started)
    assert host.backend.transport.shared_send.get() is None and not browser.RUNNING_ONLY.get()


@pytest.mark.parametrize("failure", ["reload", "challenge", "create_challenge", "rate_limit"])
async def test_no_replay_below_the_client_send_budget(host, monkeypatch, failure):
    identity = await owner(host)
    human = AsyncMock()
    monkeypatch.setattr(browser, "wait_for_human", human)
    if failure == "reload":
        drain = host.tab.op_drain
        def lose_first(args):
            if len(host.chrome.requests(POST)) == 1:
                return None  # the page forgot it before we saw headers
            return drain(args)
        monkeypatch.setattr(host.tab, "op_drain", lose_first)
    elif failure == "rate_limit":
        host.chrome.routes[POST] = Resp(status=429)
    else:
        path = NEW if failure == "create_challenge" else POST
        host.chrome.routes[path] = Resp(ct="text/html", text=CHALLENGE, chunks=[CHALLENGE])
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", identity, MESSAGES, yes)
    assert len(host.chrome.requests(NEW)) == 1
    assert len(host.chrome.requests(POST)) == (0 if failure == "create_challenge" else 1)
    human.assert_not_awaited()


async def test_only_normal_admission_spends_a_due_model_probe(host, monkeypatch):
    identity = await owner(host)
    state = DEFAULT_WEB.usage
    now = 2_000_000_000.0
    monkeypatch.setattr(state, "_wall", lambda: now)
    state.note_model_limit(ModelQuotaExhausted("limited", model=DEFAULT_MODEL))
    admit = Mock(wraps=state.model_limit)
    monkeypatch.setattr(state, "model_limit", admit)
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", identity, MESSAGES, yes)
    assert not host.tab.started
    admit.assert_called_once_with(DEFAULT_MODEL)
    admit.reset_mock()
    now += usage.MODEL_PROBE_SECONDS + 1
    before = dict(state.model_limits[DEFAULT_MODEL])
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", identity, MESSAGES, AsyncMock(side_effect=[True, True, False]))
    assert state.model_limits[DEFAULT_MODEL] == before and not host.tab.started
    admit.assert_not_called()
    assert await shared_web.answer(host.app, "default", identity, MESSAGES, yes) == "plain answer"
    admit.assert_called_once_with(DEFAULT_MODEL)
    assert not state.model_limits and len(host.chrome.sent) == len(host.chrome.created) == 1


async def test_chat_limit_still_blocks_before_admission(host, monkeypatch):
    identity = await owner(host)
    state = DEFAULT_WEB.usage
    state.note_chat_limit(QuotaExhausted("limited"))
    admit = Mock(wraps=state.model_limit)
    monkeypatch.setattr(state, "model_limit", admit)
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", identity, MESSAGES, yes)
    admit.assert_not_called()
    assert not host.tab.started


async def test_status_uses_only_an_attached_page(host, monkeypatch):
    identity = await owner(host)
    host.factory.reset_mock()
    before = list(host.tab.cdp_log)
    monkeypatch.setattr(cdp, "probe", AsyncMock(side_effect=AssertionError("probe")))
    assert await shared_web.active(host.app, "default", identity)
    assert not await shared_web.active(host.app, "default", "0" * 64)
    assert host.tab.cdp_log == before
    await host.chrome.crash()
    assert not await shared_web.active(host.app, "default", identity)
    host.factory.assert_not_called()
    cdp.probe.assert_not_called()


async def test_known_logout_overrides_cached_default_owner(host):
    identity = await owner(host)
    DEFAULT_WEB.switches.logged_in = False
    assert not await shared_web.active(host.app, "default", identity)
    assert shared_web.available() == []


async def test_startup_checks_only_existing_default_grant(host, monkeypatch):
    monkeypatch.setattr(server, "_start_browser", AsyncMock())
    monkeypatch.setattr(server, "_watch_account", AsyncMock())
    async def start():
        await server._background(asyncio.Event(), host.app)
    await start()
    mac = inbound()
    pair_store.mutate(lambda data: data.update(BIND, inbound=[mac]))
    await start()
    host.factory.assert_not_called()
    assert host.chrome.asked() == 0
    identity = await owner(host)
    share = dict(account="default", identity=identity, grant="1" * 32)
    pair_store.mutate(lambda data: data["inbound"][0].update(qwen=share))
    shared_web._default = None
    assert shared_web.available() == []
    await start()
    assert shared_web.available()[0]["identity"] == identity
    host.tab.token = None
    await start()
    assert shared_web.available() == [] and not host.tab.started


async def test_only_verified_enabled_browser_ids_never_linked_code_or_labels(host):
    async with LoginChrome("work") as chrome:
        chrome.add_tab("https://chat.qwen.ai/")
        reply(chrome)
        work = browser_account(ID_A, "Work", chrome.port)
        second = browser_account(ID_B, "Other", host.chrome.port, enabled=False)
        code = code_account(CODE_A, "Code", ID_A)
        configure(work, second, code)
        accounts.check_login(code, chrome.email)
        accounts.check_login(second, "other@example.com")
        assert shared_web.available() == []
        accounts.check_login(work, chrome.email)
        identity = accounts.confirmed_login(ID_A)
        assert shared_web.available() == [{"id": ID_A, "label": "Work", "identity": identity}]
        for name in ("Work", ID_B, CODE_A, "default"):
            with pytest.raises(ProviderError):
                await shared_web.answer(host.app, name, accounts.confirmed_login(name) or identity, MESSAGES, yes)
        assert not await shared_web.active(host.app, ID_A, identity)
        assert ID_A not in RUNTIMES._web
        assert await shared_web.answer(host.app, ID_A, identity, MESSAGES, yes) == "plain answer"
        assert await shared_web.active(host.app, ID_A, identity)
        assert len(chrome.sent) == 1 and not RUNTIMES._code
        host.factory.assert_not_called()
        assert not host.tab.started
        accounts.mark_unverified(ID_A)
        assert not await shared_web.active(host.app, ID_A, identity)
        assert shared_web.available() == []
        with pytest.raises(ProviderError):
            await shared_web.answer(host.app, ID_A, identity, MESSAGES, yes)
        assert len(chrome.sent) == 1


@pytest.mark.parametrize("reason", ["grant", "account", "owner", "logout", "browser", "closing", "busy"])
async def test_refused_before_chat_creation(host, reason, monkeypatch):
    identity = await owner(host)
    if reason == "account":
        accounts.note_default_login("new@example.com")
    elif reason == "owner":
        host.tab.email = "new@example.com"  # the on-disk fingerprint is unchanged
    elif reason == "logout":
        host.tab.token = None
    elif reason == "browser":
        get_settings().browser = False
    elif reason == "closing":
        monkeypatch.setattr(eventlog, "_stopping", True)
    elif reason == "busy":
        providers = host.app.state.providers
        providers.choices = providers.choices.updated({"qwen_concurrency": 1})
        providers.adapters["qwen"].active = 1
    before = host.chrome.asked()
    with pytest.raises(ProviderError, match="Shared Qwen chat unavailable"):
        await shared_web.answer(host.app, "default", identity, MESSAGES, AsyncMock(return_value=reason != "grant"))
    if reason in ("grant", "busy"):
        assert host.chrome.asked() == before
    assert not host.tab.started


@pytest.mark.parametrize("reason", ["revoked", "changed", "signed_out", "tag", "account_disabled"])
async def test_guard_repeated_after_chat_created_before_prompt(host, reason, monkeypatch):
    async with LoginChrome("work") as chrome:
        tab = chrome.add_tab("https://chat.qwen.ai/")
        work = browser_account(ID_A, "Work", chrome.port)
        configure(work)
        accounts.check_login(work, chrome.email)
        def new(args):
            response = chrome._new_chat(args)
            if reason == "changed":
                tab.email = "other@example.com"
            elif reason == "signed_out":
                tab.token = None
            elif reason == "account_disabled":
                configure(replace(work, enabled=False))
            return response
        chrome.routes[NEW] = new
        start = tab.op_start
        def send(args):
            if reason == "tag" and POST in args["url"]:
                tab.token = "different"
            return start(args)
        monkeypatch.setattr(tab, "op_start", send)
        async def allowed():
            return not chrome.created or reason != "revoked"
        with pytest.raises(ProviderError):
            await shared_web.answer(host.app, ID_A, accounts.confirmed_login(ID_A), MESSAGES, allowed)
        assert len(chrome.created) == 1 and not chrome.sent and not host.tab.started
        assert not eventlog.REQUESTS.answering(ID_A)


@pytest.mark.parametrize("end", ["", 'data: {"choices":[{"finish_reason":"length"}]}\n\n' + END,
                                 'data: {"choices":[{"delta":{"role":"user","content":"echo"}}]}\n\n' + END,
                                 'data: {"choices":[{"delta":{"content":{"error":"SECRET"}}}]}\n\n' + END,
                                 'data: {"choices":[{"delta":{"function_call":{"name":"read"}}}]}\n\n' + END])
async def test_incomplete_or_native_call_is_not_a_completed_answer(host, end):
    reply(host.chrome, end)
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", await owner(host), MESSAGES, yes)
    assert len(host.chrome.sent) == 1 and not host.backend._background


@pytest.mark.parametrize("outcome", ["ok", "partial", "wrong_model", "reasoning_only", "oversize", "lost_grant",
                                     "changed_owner", "media", "tool", "error", "raised", "identity", "ui_token"])
async def test_registered_backend_only_completed_text(host, outcome, monkeypatch):
    identity = await owner(host)
    done = DoneEvent("private_chat", "private_parent", model=DEFAULT_MODEL)
    replies = {
        "ok": [ContentEvent("ok"), done], "partial": [ContentEvent("part")],
        "wrong_model": [ContentEvent("other"), replace(done, model="backup")], "reasoning_only": [done],
        "oversize": [ContentEvent("é" * 32769), done], "media": [MediaEvent("private"), done],
        "tool": [ToolCallsEvent(()), done], "error": [ContentEvent("partial"), ErrorEvent(QwenError("PRIVATE"))],
        "identity": [ContentEvent(identity), done], "ui_token": [ContentEvent(host.app.state.ui.token), done],
    }
    seen, closed = [], []
    async def create(request):
        seen.append(request)
        await request.may_send()
        try:
            yield ReasoningEvent("PRIVATE")
            if outcome == "raised":
                raise RuntimeError("PRIVATE")
            if outcome == "changed_owner":
                host.tab.token = "changed"
            for event in replies.get(outcome, replies["ok"]):
                yield event
        finally:
            closed.append(True)
    async def allowed():
        return not (closed and outcome == "lost_grant")
    monkeypatch.setattr(host.backend, "create_chat", create)
    answer = shared_web.answer(host.app, "default", identity, MESSAGES, allowed)
    if outcome == "ok":
        assert await answer == "ok"
    else:
        with pytest.raises(ProviderError) as error:
            await answer
        assert str(error.value) == "Shared Qwen chat unavailable."
    [request] = seen
    assert request.model == DEFAULT_MODEL and request.messages == MESSAGES
    assert not any((request.token, request.followup, request.conversation_id, request.parent_id, request.tools,
                    request.files, request.project_id, request.preface, request.fallback, request.history))
    assert closed and host.app.state.providers.adapters["qwen"].active == 0


async def test_stall_never_sends_a_background_stop_under_another_login(host, monkeypatch):
    async def stalled(*args, **kwargs):
        raise UpstreamStalled(response_id="id-1")
        yield

    stop = Mock()
    monkeypatch.setattr(host.backend, "_stop_later", stop)
    monkeypatch.setattr(host.backend.transport, "stream", stalled)
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", await owner(host), MESSAGES, yes)
    stop.assert_not_called()


@pytest.mark.parametrize("shutdown", [True, False])
async def test_cancel_holds_account_until_stream_closed(host, monkeypatch, shutdown):
    ready, closed = asyncio.Event(), asyncio.Event()
    async def create(request):
        try:
            yield ContentEvent("partial")
            ready.set()
            await asyncio.Future()
        finally:
            closed.set()
    monkeypatch.setattr(host.backend, "create_chat", create)
    count = eventlog.REQUESTS.running
    get_settings().code_mode = "off"
    async with host.app.router.lifespan_context(host.app):
        task = asyncio.create_task(shared_web.answer(host.app, "default", await owner(host), MESSAGES, yes))
        await asyncio.wait_for(ready.wait(), 10)
        assert eventlog.REQUESTS.answering("default") and eventlog.REQUESTS.running == count + 1
        assert task in host.app.state.shared_turns and host.app.state.providers.adapters["qwen"].active == 1
        if not shutdown:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not host.app.state.shared_turns
    assert task.cancelled()
    assert closed.is_set() and not eventlog.REQUESTS.answering("default") and eventlog.REQUESTS.running == count
    assert not host.app.state.shared_turns and not DEFAULT_WEB.turns.active


async def test_sign_out_after_preflight_never_selects_guest_or_automation(host, monkeypatch):
    identity = await owner(host)
    original = host.backend.create_chat

    def signed_out(request):
        host.tab.token = None
        return original(request)

    monkeypatch.setattr(host.backend, "create_chat", signed_out)
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", identity, MESSAGES, yes)
    assert not host.tab.started


async def test_closed_browser_is_never_launched_by_refresh_or_turn(host):
    identity = await owner(host)
    await host.chrome.crash()
    await shared_web.refresh(host.app)
    assert shared_web.available() == []
    with pytest.raises(ProviderError):
        await shared_web.answer(host.app, "default", identity, MESSAGES, yes)
    assert not host.chrome.created
