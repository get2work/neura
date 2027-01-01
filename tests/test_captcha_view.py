"""The captcha view: who may open it, the person's events one to one, the release at a break, the picture, a reload.

Everything from the ASGI scope to the DevTools commands is real; the page in Chrome is fake (captcha_view_fakes).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import re
import socket
import time
from pathlib import Path

import aiohttp
import httpx
import pytest
import uvicorn

from captcha_view_fakes import LOCAL, PATH, PEER, PORT, ROOT, SOCKET, TUNNEL, Page, ViewChrome, reach, scope
from qwen_proxy import browser as browser_mod
from qwen_proxy import captcha, captcha_view, notify, settings_store
from qwen_proxy.account_runtime import DEFAULT_WEB, RUNTIMES
from qwen_proxy.breaker import BREAKER
from qwen_proxy.browser import BrowserTransport
from qwen_proxy.captcha import CaptchaState, wait_for_human
from qwen_proxy.client import QwenClient
from qwen_proxy.errors import QwenError
from qwen_proxy.local import devices
from qwen_proxy.server import captcha_view_api, guard
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, get_settings, load_settings, set_settings
from test_b_browser import fast
from test_fewer_challenges import FakeTime, moves
from test_tray_worker import worker

KEY = "QWEN_PROXY_CAPTCHA_VIEW"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name, value in {"_PICTURE_EVERY": 0.005, "_PAUSE": 0.001, "_WATCH_EVERY": 0.005, "_SETTLE": 0.05, "_RELOAD_WAIT": 0.5,
                        "_PATIENCE": 0.3, "_SILENT": 60, "_GONE": 60, "_UNCLEAR": 0.05}.items():  # a test that is about one of these sets it
        monkeypatch.setattr(captcha_view, name, value)
    monkeypatch.setattr(captcha, "_POLL", 0.005)
    monkeypatch.setattr(captcha, "_KEEP_POLL", 0.01)
    monkeypatch.setattr(captcha, "CAPTCHA", CaptchaState())
    monkeypatch.setattr(notify, "_focus_os_window", lambda title, page: None)
    notify.set_sound(False)
    notify.set_focus(False)
    BREAKER.clear()
    yield
    BREAKER.clear()
    captcha.CAPTCHA.unblock()
    notify.set_sound(None)
    notify.set_focus(None)


@pytest.fixture
async def tab():
    """A chat.qwen.ai tab with a slider, attached by the running app's transport."""
    set_settings(Settings(port=PORT, wireguard=TUNNEL, captcha_view=True, code_mode="off", update_check=False, chat_title=""))
    async with ViewChrome() as chrome:
        found = chrome.add_tab("https://chat.qwen.ai/c/abc")
        found.transport = fast(BrowserTransport(get_settings(), port=chrome.port))
        await found.transport.start()
        found.captcha = "slider"
        found.app = create_app(backend_factory=lambda: None)
        found.app.state.backend = QwenClient(found.transport)
        yield found
        await found.transport.close()


def client(app, root: str = LOCAL, peer: str = "127.0.0.1", **headers) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 40002)), base_url=root, headers=headers, timeout=30)


@contextlib.asynccontextmanager
async def browser(app, root: str = LOCAL, peer: str = "127.0.0.1"):
    """The dashboard page, with its token."""
    async with client(app, root, peer, Origin=root, **{"Sec-Fetch-Site": "same-origin"}) as http:
        http.headers["X-QP-Token"] = (await http.get("/ui/api/session")).json()["token"]
        yield http


def refused(response: httpx.Response, status: int, code: str) -> None:
    assert (response.status_code, response.json()["error"]["code"]) == (status, code), response.text


# -- the routes ----------------------------------------------------------------------------------


async def test_the_computer_and_its_wireguard_peers_see_what_there_is_to_solve(tab):
    for root, peer, here in ((LOCAL, "127.0.0.1", True), (ROOT, PEER, False)):
        async with client(tab.app, root, peer) as http:
            body = (await http.get(PATH)).json()
        name = body.pop("computer")
        assert isinstance(name, str) and name
        assert body == {"on": True, "can_change": here, "wireguard": True, "here": here,
                        "accounts": [{"id": "default", "label": "default", "kind": "slider"}]}
    assert tab.mouse_events == [] and tab.captures == []


@pytest.mark.parametrize("change,kind", [
    ({"captcha": "puzzle"}, "puzzle"), ({"captcha": "block"}, "elsewhere"), ({"field": True}, "elsewhere"), ({"nc": True}, "elsewhere"),
    ({"scale": 2}, "elsewhere"), ({"edges": [1300.0, 50.0, 1720.0, 370.0]}, "elsewhere"), ({"captcha": None}, None), ({"failing": -1}, None)])
async def test_the_kinds(tab, change, kind):
    vars(tab).update(change)
    async with client(tab.app) as http:
        assert [row["kind"] for row in (await http.get(PATH)).json()["accounts"]] == ([kind] if kind else [])


async def test_switched_off_the_page_in_chrome_is_not_even_read(tab):
    get_settings().captcha_view = False
    reads = len(tab.cdp_log)
    async with client(tab.app) as http:
        body = (await http.get(PATH)).json()
    assert body["on"] is False and body["accounts"] == [] and len(tab.cdp_log) == reads


STRANGERS = [
    (LOCAL, "192.168.1.7", {}),                                          # not a loopback peer
    (LOCAL, "127.0.0.1", {"X-Forwarded-For": "10.0.0.1"}),                # through a proxy
    (LOCAL, "127.0.0.1", {"Host": "neura.example.org"}),                  # an allowed host is not this computer
    (ROOT, "10.77.1.9", {}), (ROOT, "127.0.0.1", {}), (ROOT, PEER, {"X-Forwarded-For": PEER}), (ROOT, PEER, {"Origin": "http://evil.example"}),
    (ROOT, PEER, {"Sec-Fetch-Site": "cross-site"}), (LOCAL, "127.0.0.1", {"Sec-Fetch-Site": "cross-site"}),
]


@pytest.mark.parametrize("root,peer,headers", STRANGERS)
async def test_nobody_else_sees_or_switches_it(tab, root, peer, headers):
    get_settings().allowed_hosts = get_settings().allowed_origins = ("*",)
    async with browser(tab.app) as page:
        token = page.headers["X-QP-Token"]
    given = {"Origin": root, "Sec-Fetch-Site": "same-origin", "X-QP-Token": token, **headers}
    async with client(tab.app, root, peer) as http:
        for answer in (await http.get(PATH, headers=given), await http.put(PATH, headers=given, json={"on": False})):
            assert answer.status_code == 403 and "slider" not in answer.text
    assert get_settings().captcha_view


async def test_without_wireguard_a_peer_gets_nothing(tab):
    get_settings().wireguard = ""
    async with client(tab.app, ROOT, PEER) as http:
        assert (await http.get(PATH)).status_code == 403
    page = Page(tab.app, scope(ROOT, PEER))
    assert await page.end() is None and page.states == []


async def test_only_the_computer_itself_switches_it(tab):
    async with browser(tab.app, ROOT, PEER) as phone:
        refused(await phone.put(PATH, json={"on": False}), 403, "not_here")
        refused(await phone.post("/ui/api/settings", json={"key": KEY, "value": "false", "confirm": True}), 403, "not_allowed")
        rows = {row["key"]: row for group in (await phone.get("/ui/api/settings")).json()["groups"] for row in group["settings"]}
        assert rows[KEY]["locked_why"] == "not_allowed"
    assert get_settings().captcha_view and settings_store.stored_values() == {}
    async with browser(tab.app) as page:
        body = (await page.put(PATH, json={"on": False})).json()
        assert body["on"] is False and not get_settings().captcha_view and settings_store.stored_values() == {KEY: "0"}
        assert (await page.put(PATH, json={"on": True})).json()["on"] is True and load_settings().captcha_view
        for bad in ({}, {"on": 1}, {"on": "true"}, {"on": None}):
            refused(await page.put(PATH, json=bad), 400, "invalid_request")
        assert (await page.post("/ui/api/settings", json={"key": KEY, "value": "false"})).json()["applied"]
        assert not get_settings().captcha_view


@pytest.mark.parametrize("without,code", [("X-QP-Token", "bad_ui_token"), ("Sec-Fetch-Site", "forbidden")])
async def test_the_switch_needs_what_every_change_needs(tab, without, code):
    async with browser(tab.app) as page:
        del page.headers[without]
        refused(await page.put(PATH, json={"on": False}), 403, code)
    assert get_settings().captcha_view


async def test_a_value_from_outside_wins_and_says_so(tab, monkeypatch):
    monkeypatch.setenv(KEY, "1")
    set_settings(load_settings({"QWEN_PORT": str(PORT)}))
    async with browser(tab.app) as page:
        body = (await page.get(PATH)).json()
        assert body["on"] and body["here"] and not body["can_change"]
        refused(await page.put(PATH, json={"on": False}), 409, "overridden")
    assert settings_store.stored_values() == {}


def test_it_is_off_until_somebody_switches_it_on(monkeypatch):
    assert Settings().captcha_view is False and load_settings().captcha_view is False
    monkeypatch.setenv(KEY, "maybe")
    assert load_settings().captcha_view is False


# -- the routes of paired devices and nodes ----------------------------------------------------


async def test_a_paired_device_cannot_ask_for_it():
    for method, path, body in (("GET", "/captcha-view", {}), ("PUT", "/captcha-view", {"on": True}), ("POST", "/captcha-view", {"on": True}),
                               ("GET", "/captcha-view/socket", {}), ("POST", "/settings", {"key": KEY, "value": "1"})):
        with pytest.raises(QwenError) as error:
            devices.check_control({"method": method, "path": path, "body": body}, management=True)
        assert error.value.http_status == 403


async def test_a_call_made_for_another_computer_is_not_this_computer(tab):
    """How device_api and pair_api come back into the app: a loopback scope with the page's own token."""
    token = tab.app.state.ui.token.encode()
    for method in ("GET", "PUT"):
        sent: list[dict] = []

        async def receive():
            return {"type": "http.request", "body": b'{"on": false}'}

        async def send(message):
            sent.append(message)

        await tab.app({"type": "http", "http_version": "1.1", "scheme": "http", "app": tab.app, "local_peer": True, "method": method,
                       "path": PATH, "raw_path": PATH.encode(), "root_path": "", "query_string": b"", "server": ("127.0.0.1", PORT),
                       "client": ("127.0.0.1", 0), "headers": [(b"host", f"127.0.0.1:{PORT}".encode()), (b"content-type", b"application/json"),
                                                               (b"x-qp-token", token), (b"sec-fetch-site", b"same-origin")]}, receive, send)
        assert sent[0]["status"] == 403
    assert get_settings().captcha_view


async def test_the_listener_for_paired_devices_has_no_socket(tab):
    page = Page(tab.app.state.pairing._app, scope()).hello()
    assert await page.end() is None and page.states == []


# -- the guard ---------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/ui", "/ui/api/captcha-view", SOCKET + "/", SOCKET + "/x", "/mcp", "/v1/chat/completions",
                                  "/ui/api/logs/stream", "/ui/local-peer", "/health", "/UI/api/captcha-view/socket"])
@pytest.mark.parametrize("root,peer", [(LOCAL, "127.0.0.1"), (ROOT, PEER)])
async def test_every_other_socket_is_refused_by_the_guard(path, root, peer):
    await only_the_guard(scope(root, peer, path=path))


async def only_the_guard(handshake: dict, *, passes: bool = False, **settings) -> None:
    set_settings(Settings(**{"port": PORT, "wireguard": TUNNEL, "captcha_view": True, **settings}))
    came, sent = [], []

    async def app(scope, receive, send):
        came.append(scope)

    async def send(message):
        sent.append(message)

    await guard.RequestGuard(app)(handshake, None, send)
    assert (len(came), sent) == ((1, []) if passes else (0, [{"type": "websocket.close", "code": 1008}]))


def with_headers(root: str, **changes) -> list[tuple[str, str]]:
    given = {"Host": root.removeprefix("http://"), "Origin": root, **{name.replace("_", "-"): value for name, value in changes.items()}}
    return [(name, value) for name, value in given.items() if value is not None]


BAD = [
    {"Origin": None}, {"Origin": "null"}, {"Origin": "http://evil.example"}, {"Origin": "https://{host}"}, {"Origin": "http://{host}0"},
    {"Origin": "http://{host}/"}, {"Host": "evil.example"}, {"Host": None}, {"Host": "evil.example", "Origin": "http://evil.example"},
    {"Sec_Fetch_Site": "cross-site"}, {"Sec_Fetch_Site": "same-site"}, {"Sec_Fetch_Site": "none"}, {"X_Forwarded_For": "127.0.0.1"},
    {"X_Forwarded_Host": "{host}"}, {"Forwarded": "for=127.0.0.1"}, {"X_Real_IP": "127.0.0.1"},
]


@pytest.mark.parametrize("bad", BAD, ids=str)
@pytest.mark.parametrize("root,peer", [(LOCAL, "127.0.0.1"), (ROOT, PEER)])
async def test_a_socket_from_another_page_or_through_a_proxy_is_refused_whatever_is_allowed(root, peer, bad):
    host = root.removeprefix("http://")
    headers = with_headers(root, **{name: value and value.format(host=host) for name, value in bad.items()})
    await only_the_guard(scope(root, peer, headers=headers), allowed_hosts=("*",), allowed_origins=("*",), public_url="http://evil.example")


@pytest.mark.parametrize("handshake,settings", [
    (scope(LOCAL, "192.168.1.7"), {}), (scope(LOCAL, PEER), {}), (scope(ROOT, "127.0.0.1"), {}), (scope(ROOT, "10.77.1.9"), {}),
    (scope(ROOT, "10.77.0.255"), {}), (scope(ROOT, PEER), {"wireguard": ""}), (scope(ROOT, PEER), {"host": "0.0.0.0"}),
    (scope(f"http://10.77.0.6:{PORT}", PEER), {}), (scope(f"http://127.0.0.1:{PORT + 1}"), {}), (scope(LOCAL, scheme="wss"), {}),
    (scope(ROOT, PEER, scheme="wss"), {}), (scope(LOCAL, scheme="http"), {}), (scope(LOCAL, root_path="/x"), {}), (scope(), {"ui": False}),
    (scope(headers=[*with_headers(LOCAL), ("Origin", LOCAL)]), {}), (scope(headers=[*with_headers(LOCAL), ("Host", "evil.example")]), {}),
    (scope(ROOT, PEER, headers=[*with_headers(ROOT), ("Via", "1.1 proxy")]), {}),
])
async def test_a_socket_from_somewhere_else_is_refused(handshake, settings):
    await only_the_guard(handshake, **settings)


@pytest.mark.parametrize("handshake", [
    scope(), scope(f"http://localhost:{PORT}"), scope(ROOT, PEER), scope(headers=with_headers(LOCAL, Sec_Fetch_Site="same-origin")),
    scope(ROOT, PEER, headers=with_headers(ROOT, Sec_Fetch_Site="same-origin"))])
async def test_the_dashboard_page_gets_through(handshake):
    if handshake["server"][0] == "localhost":
        handshake["server"] = ("127.0.0.1", PORT)
    await only_the_guard(handshake, passes=True)


# -- opening it --------------------------------------------------------------------------------


@pytest.mark.parametrize("root,peer", [(LOCAL, "127.0.0.1"), (ROOT, PEER)])
async def test_the_first_state_and_picture(tab, root, peer):
    page = Page(tab.app, scope(root, peer)).hello()
    said = await page.until("live")
    assert said["account"] == said["label"] == "default" and said["computer"]
    assert await page.picture() == 1 and page.pictures == [({"picture": 1, "width": 420.0, "height": 320.0}, b"picture 1")]
    assert tab.captures[0]["clip"] == {"x": 100, "y": 50, "width": 420, "height": 320, "scale": 1}
    page.say({"t": "done"})
    assert await page.end() == "live" and not tab.transport.viewed


@pytest.mark.parametrize("hello", ["", "x", "[]", "1", "{}", '{"account": 1}', '{"account": null}', '{"account": "default", "key": null}',
                                   '{"account": "' + "x" * 2000 + '"}', "[" * 1000])
async def test_a_first_message_of_another_kind_is_refused(tab, hello):
    page = Page(tab.app)
    page.say(hello)
    assert await page.end() == "refused" and tab.captures == [] and captcha_view.VIEW._session is None


async def test_a_page_that_says_nothing_is_refused(tab, monkeypatch):
    monkeypatch.setattr(captcha_view_api, "HELLO_SECONDS", 0.05)
    assert await Page(tab.app).end() == "refused"


@pytest.mark.parametrize("change,account,state", [
    ("off", "default", "off"), ("none", "default", "gone"), ("slider", "browser-aaaaaaaaaaaa", "gone"), ("slider", "nobody", "gone"),
    ("closed", "default", "gone"), ("block", "default", "elsewhere"), ("field", "default", "elsewhere"), ("nc", "default", "blocked"),
    ("blocked", "default", "blocked"), ("signs in", "default", "elsewhere")])
async def test_what_cannot_be_solved_there_gets_no_picture(tab, change, account, state, monkeypatch):
    if change == "off":
        get_settings().captcha_view = False
        monkeypatch.setattr(captcha_view, "_WATCH_EVERY", 60)   # not even for the moment until that looks
    elif change == "closed":
        await tab.kill()
        await reach(lambda: not tab.transport.attached)
    elif change == "blocked":
        captcha.CAPTCHA.block(60, "300")
    elif change == "signs in":
        monkeypatch.setattr(type(DEFAULT_WEB), "signing_in", property(lambda self: True))
    elif change in ("field", "nc"):
        setattr(tab, change, True)
    else:
        tab.captcha = None if change == "none" else change
    page = Page(tab.app).hello(account)
    assert await page.end() == state
    assert page.pictures == [] and tab.mouse_events == [] and captcha_view.VIEW._session is None and not tab.transport.viewed


async def test_an_added_account_is_shown_by_its_own_chrome(tab, monkeypatch):
    from account_fakes import ID_A, browser_account, configure, fast_browsers

    fast_browsers(monkeypatch)
    async with ViewChrome() as chrome:
        other = chrome.add_tab("https://chat.qwen.ai/")
        config = browser_account(ID_A, "Work", chrome.port)
        configure(config)
        web = RUNTIMES.web(config)
        monkeypatch.setattr(web, "check_login", lambda email: asyncio.sleep(0, 1))
        transport = web.client().transport
        await transport.start()
        other.captcha, other.jpeg = "puzzle", b"another picture"
        async with client(tab.app) as http:
            assert (await http.get(PATH)).json()["accounts"] == [
                {"id": "default", "label": "default", "kind": "slider"}, {"id": ID_A, "label": "Work", "kind": "puzzle"}]
        page = Page(tab.app).hello(ID_A)
        said = await page.until("live")
        assert (said["account"], said["label"]) == (ID_A, "Work")
        number = await page.picture()
        page.event("down", 0.5, 0.5, 10, number)
        page.event("up", 0.5, 0.5, 20, number)
        await reach(lambda: len(other.mouse_events) == 2)
        assert page.pictures[0][1] == b"another picture" and tab.mouse_events == [] and tab.captures == []
        assert transport.viewed and not tab.transport.viewed
        page.leave()
        await page.done()


async def test_one_viewer_at_a_time(tab):
    first = Page(tab.app)
    await first.live()
    second = Page(tab.app, scope(ROOT, PEER)).hello()
    assert await second.end() == "busy" and second.pictures == []
    first.say({"t": "ping"})
    await reach(lambda: not first._out.empty())
    assert (await first.hear()) == {"pong": True}
    first.leave()
    await first.done()
    await Page(tab.app).live()


async def test_a_viewer_that_is_gone_makes_room(tab, monkeypatch):
    monkeypatch.setattr(captcha_view, "_GONE", 0.1)
    gone = Page(tab.app)
    await gone.live()
    assert await gone.end() == "expired"
    await Page(tab.app).live()


# -- the person's events -----------------------------------------------------------------------


def same(events: list[dict], sent: list[tuple], left=100.0, top=50.0, width=420.0, height=320.0) -> None:
    """Each event once, in order, at its own place, with its own time since the press."""
    assert [e["type"] for e in events] == [{"down": "mousePressed", "move": "mouseMoved", "up": "mouseReleased"}[what] for what, *_ in sent]
    for event, (what, u, v, at) in zip(events, sent, strict=True):
        assert event["x"] == pytest.approx(left + u * width) and event["y"] == pytest.approx(top + v * height)
        assert event["timestamp"] - events[0]["timestamp"] == pytest.approx((at - sent[0][3]) / 1000, abs=2e-6)
        assert event["button"] == "left" and event["buttons"] == (0 if what == "up" else 1)
        assert event.keys() == {"type", "x", "y", "button", "buttons", "timestamp"} | ({"clickCount"} if what != "move" else set())


async def test_each_event_goes_to_chrome_once_with_its_place_and_time(tab):
    page = Page(tab.app)
    number = await page.live()
    dice = random.Random(7)
    sent = [("down", 0.15, 0.6, 5000.25)]
    for _ in range(300):
        sent.append(("move", sent[-1][1] + dice.uniform(-0.002, 0.005), 0.6 + dice.uniform(-0.01, 0.01), sent[-1][3] + dice.choice([0.1, 1.3, 8.4, 16.7, 90.0])))
    sent.append(("up", sent[-1][1], 0.6, sent[-1][3] + 30))
    began = time.time()
    for what, u, v, at in sent:
        page.event(what, u, v, at, number)
    await reach(lambda: len(tab.mouse_events) >= len(sent))
    await asyncio.sleep(0.05)
    same(tab.mouse_events, sent)
    assert began <= tab.mouse_events[0]["timestamp"] <= time.time()
    assert {method for method, _ in tab.log} == {"Input.dispatchMouseEvent"}


async def test_an_event_waits_for_no_answer_of_chrome(tab):
    page = Page(tab.app)
    number = await page.live()
    command = tab.command
    tab.command = lambda conn, method, params: (command(conn, method, params), None)[1] if method.startswith("Input.") else command(conn, method, params)
    for at in range(20):
        page.event("down" if at == 0 else "move", 0.5, 0.5, at, number)
    await reach(lambda: len(tab.mouse_events) == 20, 2)


async def test_two_presses_keep_their_own_times_and_never_go_back(tab):
    page = Page(tab.app)
    number = await page.live()
    page.event("down", 0.1, 0.5, 1000, number)
    page.event("move", 0.2, 0.5, 900_000, number)       # its clock is far ahead of the arrival
    page.event("up", 0.2, 0.5, 900_010, number)
    page.event("down", 0.3, 0.5, 900_020, number)
    page.event("up", 0.3, 0.5, 900_025, number)
    await reach(lambda: len(tab.mouse_events) == 5)
    stamps = [e["timestamp"] for e in tab.mouse_events]
    assert stamps == sorted(stamps) and stamps[4] - stamps[3] == pytest.approx(0.005, abs=2e-6)


async def test_a_drag_may_leave_the_captcha_but_not_the_window(tab):
    page = Page(tab.app)
    number = await page.live()
    for what, u, v in (("down", 1, 0), ("move", 1.5, -0.1), ("move", 50, 50), ("move", -50, -50), ("move", 1e308, -1e308), ("up", 0, 1)):
        page.event(what, u, v, 1, number)
    await reach(lambda: len(tab.mouse_events) == 6)
    assert [(e["x"], e["y"]) for e in tab.mouse_events] == [(520, 50), (730, 18), (1200, 800), (0, 0), (1200, 0), (100, 370)]


async def test_a_press_needs_the_captcha_under_it_and_a_picture_of_it(tab):
    page = Page(tab.app)
    number = await page.live()
    for u, v in ((-0.01, 0.5), (1.01, 0.5), (0.5, -0.01), (0.5, 1.01)):
        page.event("down", u, v, 1, number)
    for picture in (None, 0, number + 1, "1", 1.0, True):
        page.event("down", 0.5, 0.5, 1, picture)
    page.event("move", 0.5, 0.5, 2, number)             # nothing is pressed
    page.event("up", 0.5, 0.5, 3, number)
    page.say({"t": "cancel"})
    page.say({"t": "ping"})
    while not page.pongs:
        await page.hear()
    await asyncio.sleep(0.02)
    assert tab.mouse_events == []
    page.event("down", 0.5, 0.5, 4, number)
    page.event("down", 0.6, 0.5, 5, number)             # it is down already
    page.event("up", 0.5, 0.5, 6, number)
    await reach(lambda: len(tab.mouse_events) == 2)
    same(tab.mouse_events, [("down", 0.5, 0.5, 4), ("up", 0.5, 0.5, 6)])


@pytest.mark.parametrize("change", [{"captcha": None}, {"captcha": "block"}, {"field": True}, {"mark": "second"}, {"load": 3000.5},
                                    {"edges": [110.0, 50.0, 530.0, 370.0]}, {"failing": 1}], ids=str)
async def test_a_press_where_the_captcha_was_goes_nowhere(tab, monkeypatch, change):
    """It went since the last look: only the one before the press can tell."""
    page = Page(tab.app)
    number = await page.live()
    monkeypatch.setattr(captcha_view, "_PICTURE_EVERY", 60)
    await asyncio.sleep(0.05)
    vars(tab).update(change)
    page.event("down", 0.5, 0.5, 1, number)
    page.event("move", 0.6, 0.5, 9, number)
    page.event("up", 0.6, 0.5, 60, number)
    page.say({"t": "ping"})
    while not page.pongs:
        await page.hear()
    await asyncio.sleep(0.05)
    assert tab.mouse_events == []


async def test_only_a_press_waits_for_a_look_and_keeps_its_own_time(tab, monkeypatch):
    page = Page(tab.app)
    number = await page.live()
    monkeypatch.setattr(captcha_view, "_PICTURE_EVERY", 60)
    await asyncio.sleep(0.05)
    looks, look = [], captcha_view.look

    async def slow(tab_page):
        looks.append(time.time())
        await asyncio.sleep(0.2)
        return await look(tab_page)

    monkeypatch.setattr(captcha_view, "look", slow)
    sent = [("down", 0.2, 0.5, 100), ("move", 0.3, 0.55, 108.5), ("move", 0.4, 0.5, 125), ("up", 0.4, 0.5, 180)]
    for event in sent:                                   # all of them while it looks
        page.event(*event, number)
    await reach(lambda: len(tab.mouse_events) == 4)
    same(tab.mouse_events, sent)
    assert len(looks) == 1 and abs(tab.mouse_events[0]["timestamp"] - looks[0]) < 0.1   # when it came, not when Chrome had answered


async def test_a_look_that_hangs_drops_the_press(tab, monkeypatch):
    page = Page(tab.app)
    number = await page.live()
    monkeypatch.setattr(captcha_view, "_PRESS_LOOK", 0.05)
    monkeypatch.setattr(captcha_view, "_PICTURE_EVERY", 60)
    await asyncio.sleep(0.05)
    monkeypatch.setattr(captcha_view, "look", lambda tab_page: asyncio.sleep(60))
    page.event("down", 0.5, 0.5, 1, number)
    page.say({"t": "ping"})
    while not page.pongs:
        await page.hear()
    assert tab.mouse_events == []


# -- each way it can break ---------------------------------------------------------------------


async def leaves(tab, page, monkeypatch): page.leave()
async def cancels(tab, page, monkeypatch): page.say({"t": "cancel"})
async def is_done(tab, page, monkeypatch): page.say({"t": "done"})
async def reloads(tab, page, monkeypatch): page.say({"t": "reload"})
async def writes_nonsense(tab, page, monkeypatch): page.say("nonsense")
async def writes_too_much(tab, page, monkeypatch): page.say(" " * 2000)
async def types(tab, page, monkeypatch): page.say({"t": "key", "key": "a"})
async def says_no_number(tab, page, monkeypatch): page.say('{"t": "move", "u": NaN, "v": 0, "at": 1, "picture": 1}')
async def falls_silent(tab, page, monkeypatch): monkeypatch.setattr(captcha_view, "_SILENT", 0.05)
async def is_gone(tab, page, monkeypatch): monkeypatch.setattr(captcha_view, "_GONE", 0.05)
async def does_nothing(tab, page, monkeypatch): monkeypatch.setattr(captcha_view, "IDLE", 0.05)
async def takes_too_long(tab, page, monkeypatch): monkeypatch.setattr(captcha_view, "WHOLE", 0.05)
async def switched_off(tab, page, monkeypatch): get_settings().captcha_view = False
async def solved(tab, page, monkeypatch): tab.captcha = None
async def blocks(tab, page, monkeypatch): tab.nc = True
async def blocked_elsewhere(tab, page, monkeypatch): captcha.CAPTCHA.block(60, "300")
async def asks_for_text(tab, page, monkeypatch): tab.field = True
async def is_replaced(tab, page, monkeypatch): tab.mark = "second"
async def moves_away(tab, page, monkeypatch): tab.edges = [110.0, 50.0, 530.0, 370.0]
async def page_loads(tab, page, monkeypatch): tab.failing = 3
async def signs_in(tab, page, monkeypatch): monkeypatch.setattr(type(DEFAULT_WEB), "signing_in", property(lambda self: True))
async def server_stops(tab, page, monkeypatch): await captcha_view.VIEW.close()


async def flood(tab, page, monkeypatch):
    for _ in range(2 * captcha_view._MAX_A_SECOND + 1):
        page.say({"t": "cancel"})


@pytest.mark.parametrize("breaks,state", [
    (leaves, None), (cancels, None), (is_done, None), (reloads, "loading"), (writes_nonsense, "refused"), (writes_too_much, "refused"),
    (types, "refused"), (says_no_number, "refused"), (falls_silent, None), (is_gone, "expired"), (does_nothing, "expired"),
    (takes_too_long, "expired"), (switched_off, "off"), (solved, "solved"), (blocks, "blocked"), (blocked_elsewhere, "blocked"),
    (asks_for_text, "elsewhere"), (is_replaced, "changed"), (moves_away, "changed"), (page_loads, "changed"), (signs_in, "elsewhere"),
    (server_stops, "off"), (flood, "refused")], ids=lambda value: getattr(value, "__name__", value))
async def test_a_break_while_pressed_gives_one_release_where_the_pointer_was(tab, monkeypatch, breaks, state):
    page = Page(tab.app)
    number = await page.live()
    sent = [("down", 0.2, 0.5, 100), ("move", 0.3, 0.55, 110), ("move", 0.4, 0.5, 125)]
    for event in sent:
        page.event(*event, number)
    await reach(lambda: len(tab.mouse_events) == 3)
    await breaks(tab, page, monkeypatch)
    await reach(lambda: tab.releases())
    page.event("move", 0.9, 0.9, 200, number)           # the finger is still on the phone: nothing more reaches Chrome
    page.event("up", 0.9, 0.9, 210, number)
    if state is not None:
        while state not in page.states:
            await page.hear()
    await asyncio.sleep(0.05)
    page.leave()
    await page.done()
    same(tab.mouse_events[:3], sent)
    [release] = tab.mouse_events[3:]
    assert (release["type"], release["x"], release["y"], release["button"], release["buttons"]) == (
        "mouseReleased", *(tab.mouse_events[2][axis] for axis in "xy"), "left", 0)
    assert release["timestamp"] >= tab.mouse_events[2]["timestamp"] and not tab.transport.viewed


@pytest.mark.parametrize("message", [{"t": "down", "u": 0.5, "v": 0.5, "at": 1, "picture": 1}, {"t": "reload"}], ids=str)
async def test_what_arrives_with_the_end_does_not_reach_chrome(tab, message):
    page = Page(tab.app)
    await page.live()
    page.say(message)
    captcha_view.VIEW.end("off")
    assert await page.end() == "off"
    await asyncio.sleep(0.05)
    assert tab.log == []


async def test_an_end_during_the_look_before_a_press_leaves_nothing_pressed(tab, monkeypatch):
    page = Page(tab.app)
    number = await page.live()
    monkeypatch.setattr(captcha_view, "_PICTURE_EVERY", 60)
    await asyncio.sleep(0.05)
    look = captcha_view.look

    async def last(tab_page):
        seen = await look(tab_page)
        captcha_view.VIEW.end("off")
        return seen

    monkeypatch.setattr(captcha_view, "look", last)
    page.event("down", 0.5, 0.5, 1, number)
    assert await page.end() == "off"
    await asyncio.sleep(0.05)
    assert tab.mouse_events == []


async def test_a_break_with_nothing_pressed_sends_nothing(tab, monkeypatch):
    for breaks in (leaves, switched_off):
        get_settings().captcha_view = True
        page = Page(tab.app)
        number = await page.live()
        if breaks is switched_off:
            page.event("down", 0.2, 0.5, 1, number)
            page.event("up", 0.2, 0.5, 2, number)       # the person let go already
            await reach(lambda: len(tab.mouse_events) == 2)
        await breaks(tab, page, monkeypatch)
        await page.done()
    assert len(tab.mouse_events) == 2


async def test_the_end_of_the_server_process_lets_go(tab):
    page = Page(tab.app)
    async with tab.app.router.lifespan_context(tab.app):
        number = await page.live()
        page.event("down", 0.2, 0.5, 1, number)
        await reach(lambda: tab.mouse_events)
    assert len(tab.releases()) == 1 and await page.end() == "off"


async def test_chrome_going_away_ends_it(tab):
    page = Page(tab.app)
    number = await page.live()
    page.event("down", 0.2, 0.5, 1, number)
    await reach(lambda: tab.mouse_events)
    await tab.kill()
    assert await page.end() == "lost" and not tab.transport.viewed


async def test_a_hanging_page_ends_it(tab):
    page = Page(tab.app)
    await page.live()
    tab.failing = -1
    assert await page.end() == "lost"


async def test_a_page_that_reads_nothing_is_let_go_of(tab):
    page = Page(tab.app)
    number = await page.live()
    page.event("down", 0.2, 0.5, 1, number)
    await reach(lambda: tab.mouse_events)
    session, held = captcha_view.VIEW._session, asyncio.Event()
    session._send = lambda message: held.wait()
    for _ in range(captcha_view._MAX_WAITING):
        page.say({"t": "ping"})
    await asyncio.sleep(0.05)
    assert not session._over.done()
    for _ in range(10):
        page.say({"t": "ping"})
    await reach(lambda: session._over.done())
    assert len(tab.releases()) == 1 and session._out.qsize() < captcha_view._MAX_WAITING + 5
    held.set()
    await page.done()


async def test_a_captcha_that_cannot_be_shown_for_a_moment_is_waited_for(tab, monkeypatch):
    monkeypatch.setattr(captcha_view, "_UNCLEAR", 60)
    tab.field = True                                     # as good as one that fades in
    page = Page(tab.app).hello()
    await asyncio.sleep(0.05)
    assert page._out.qsize() == 1 and tab.captures == []    # the socket was accepted, and nothing else
    tab.field = False
    await page.until("live")
    await page.picture()


async def test_after_a_change_a_press_needs_a_picture_of_the_new_one(tab):
    page = Page(tab.app)
    old = await page.live()
    tab.mark, tab.jpeg = "second", b"picture 2"
    await page.until("changed")
    page.event("down", 0.5, 0.5, 1, old)
    new = await page.picture()
    assert new == old + 1 and page.pictures[-1][1] == b"picture 2"
    page.event("down", 0.5, 0.5, 2, old)
    page.event("down", 0.25, 0.5, 3, new)
    page.event("up", 0.25, 0.5, 4, new)
    await page.until("live")                            # what the page said of the change is over
    await reach(lambda: len(tab.mouse_events) == 2)
    same(tab.mouse_events, [("down", 0.25, 0.5, 3), ("up", 0.25, 0.5, 4)])


async def test_a_puzzle_that_hides_for_a_moment_is_not_solved(tab, monkeypatch):
    monkeypatch.setattr(captcha_view, "_SETTLE", 5)
    tab.captcha = "puzzle"
    page = Page(tab.app)
    await page.live()
    tab.captcha = None
    await asyncio.sleep(0.05)
    tab.captcha, tab.mark = "puzzle", "second"
    await page.until("changed")


async def test_a_page_that_somebody_else_reloads_was_not_solved(tab):
    page = Page(tab.app)
    await page.live()
    tab.load, tab.captcha = 2000.5, None
    assert await page.end() == "gone"


# -- the picture -------------------------------------------------------------------------------


async def test_a_picture_goes_out_only_when_it_changed(tab):
    page = Page(tab.app)
    await page.live()
    taken = len(tab.captures)
    await reach(lambda: len(tab.captures) > taken + 10)
    tab.jpeg = b"picture 2"
    assert await page.picture() == 2
    assert [(head["picture"], jpeg) for head, jpeg in page.pictures] == [(1, b"picture 1"), (2, b"picture 2")]


@pytest.mark.parametrize("change", [{"captcha": None}, {"mark": "second"}, {"edges": [0.0, 0.0, 420.0, 320.0]}, {"load": 3000.5}, {"field": True},
                                    {"scroll": 40.0}])
async def test_what_came_while_it_was_captured_is_not_shown(tab, change):
    def once():
        tab.on_capture = lambda: None
        vars(tab).update(change)
        tab.jpeg = b"what is there now"

    tab.jpeg, tab.on_capture = b"who knows what", once
    page = Page(tab.app).hello()
    with contextlib.suppress(asyncio.TimeoutError):
        while True:
            await page.hear(0.3)
    assert all(jpeg == b"what is there now" for _, jpeg in page.pictures)


@pytest.mark.parametrize("zoom,scroll,clip,shown", [
    (1.0, 0.0, (100, 50, 420, 320), (420, 320)), (1.0, 300.0, (100, 350, 420, 320), (420, 320)),
    (0.8, 300.0, (80, 280, 336, 256), (420, 320)), (1.5, 20.0, (150, 105, 630, 480), (420, 320))])
async def test_zoom_and_scrolling(tab, zoom, scroll, clip, shown):
    tab.zoom, tab.scroll = zoom, scroll
    page = Page(tab.app)
    number = await page.live()
    assert [tab.captures[0]["clip"][name] for name in ("x", "y", "width", "height")] == pytest.approx(clip)
    head = page.pictures[0][0]
    assert (head["width"], head["height"]) == pytest.approx(shown)
    page.event("down", 0.5, 0.25, 1, number)
    await reach(lambda: tab.mouse_events)
    assert (tab.mouse_events[0]["x"], tab.mouse_events[0]["y"]) == pytest.approx((310, 130))   # CSS pixels, whatever the zoom


@pytest.mark.parametrize("edges,clip", [
    ([100.4, 50.6, 519.7, 369.5], (101, 51, 418, 318)),                    # no half pixel of what is beside it
    ([-20.0, -10.0, 400.0, 310.0], (0, 0, 400, 310)), ([900.0, 600.0, 1320.0, 920.0], (900, 600, 300, 200))])
async def test_only_the_part_in_the_window_is_captured(tab, edges, clip):
    tab.edges = edges
    await Page(tab.app).live()
    assert all([taken["clip"][name] for name in ("x", "y", "width", "height")] == list(clip) for taken in tab.captures)
    assert all(taken["captureBeyondViewport"] is False for taken in tab.captures)


@pytest.mark.parametrize("zoom,screen", [(1.0, 1.25), (1.0, 1.5), (1.25, 1.25), (1.1, 1.0), (0.8, 2.0)])
async def test_the_picture_is_whole_pixels_of_the_screen_inside_the_captcha(tab, zoom, screen):
    tab.zoom, tab.screen, tab.edges = zoom, screen, [100.4, 50.6, 519.7, 369.5]
    await Page(tab.app).live()
    x, y, width, height = (tab.captures[0]["clip"][name] * screen for name in ("x", "y", "width", "height"))
    assert [x, y, width, height] == pytest.approx([round(x), round(y), round(width), round(height)], abs=1e-3)
    drawn = zoom * screen
    for inside in (x - 100.4 * drawn, y - 50.6 * drawn, 519.7 * drawn - x - width, 369.5 * drawn - y - height):
        assert -1e-2 < inside < 1


async def test_a_slow_connection_gets_fewer_pictures_and_loses_no_event(tab):
    page = Page(tab.app)
    number = await page.live()
    session, held = captcha_view.VIEW._session, asyncio.Event()
    send = session._send

    async def slowly(message):
        if isinstance(message, bytes):
            await held.wait()
        await send(message)

    session._send = slowly
    tab.jpeg = b"picture 2"
    await reach(lambda: session._number == 2)
    for tick in range(5):
        tab.jpeg = b"later %d" % tick
        page.event("down" if tick == 0 else "move", 0.5, 0.5, tick, number)
        await asyncio.sleep(0.01)
    await reach(lambda: len(tab.mouse_events) == 5)
    assert session._number == 2
    held.set()
    while page.pictures[-1][1] != b"later 4":
        await page.hear()
    assert page.pictures[-1][0]["picture"] <= 4


# -- the simulated activity --------------------------------------------------------------------


async def test_nothing_of_the_simulated_activity_while_somebody_views(tab, monkeypatch):
    transport, clock = tab.transport, FakeTime(0.0)
    get_settings().activity = 20
    transport._activity.cancel()
    transport._sleep = clock.sleep
    seen = moves(transport, clock)
    transport._activity = asyncio.ensure_future(transport._keep_active())
    tab.captcha = None
    await clock.reach(60)
    assert seen and tab.focuses                          # it runs
    tab.captcha = "slider"
    page = Page(tab.app)
    await page.live()
    before = len(seen), len(tab.log), tab.focuses, list(tab.scrolls)

    async def none(page):
        return None

    with monkeypatch.context() as blind:                 # even when the tick itself sees no captcha
        blind.setattr(browser_mod, "visible_captcha", none)
        await clock.reach(clock.now + 300)
        async with asyncio.timeout(10):                  # a movement would wait for the clock
            await transport._warm_up(transport._page)
            await transport._move(transport._page)
    assert (len(seen) - 1, len(tab.log), tab.focuses, tab.scrolls) == before   # _move began once, by hand, and sent nothing
    page.leave()
    await page.done()
    tab.captcha = None
    await clock.reach(clock.now + 60)
    assert len(seen) > before[0] + 1


async def test_a_movement_stops_when_somebody_opens_the_view(tab):
    transport = tab.transport
    sent = len(tab.log)

    async def sleep(seconds):
        transport.viewed = True

    transport._sleep = sleep
    await transport._move(transport._page)
    assert len(tab.log) == sent + 1


async def test_the_warm_up_does_not_scroll_when_somebody_opens_the_view_at_its_last_movement(tab):
    command, before = tab.command, len(tab.scrolls)

    def counted(conn, method, params):
        result = command(conn, method, params)
        tab.transport.viewed = len(tab.mouse_events) >= 10
        return result

    tab.command = counted
    await tab.transport._warm_up(tab.transport._page)
    assert len(tab.mouse_events) == 10 and len(tab.scrolls) == before


# -- a reload ----------------------------------------------------------------------------------


async def test_a_reload_lets_go_and_shows_the_next_captcha(tab):
    page = Page(tab.app)
    number = await page.live()
    page.event("down", 0.2, 0.5, 1, number)
    await reach(lambda: tab.mouse_events)
    tab.after_reload = "slider"
    page.say({"t": "reload"})
    page.say({"t": "reload"})                            # once is enough
    await page.until("loading")
    await page.until("live")
    new = await page.picture()
    assert new > number and [method for method, _ in tab.log] == ["Input.dispatchMouseEvent"] * 2 + ["Page.reload"]
    assert tab.log[-1][1] == {} and len(tab.releases()) == 1


async def test_a_reload_without_a_captcha_after_it_is_no_solution(tab):
    page = Page(tab.app)
    await page.live()
    page.say({"t": "reload"})
    assert await page.end() == "gone" and page.states == ["live", "loading", "gone"]


async def waits(tab, **more) -> asyncio.Future:
    waiting = asyncio.ensure_future(wait_for_human(tab.transport._page, timeout=30, **more))
    await reach(lambda: captcha.CAPTCHA.handed_to_human)
    return waiting


def met() -> bool:
    return ("default", "captcha") in BREAKER._met


@pytest.mark.parametrize("kept", [False, True])
async def test_a_captcha_that_only_the_reload_took_away_was_not_solved(tab, kept):
    waiting = await waits(tab)
    if kept:
        captcha.CAPTCHA.keep(tab.transport._page, "slider")
    page = Page(tab.app)
    await page.live()
    tab.reload_fails = 40
    page.say({"t": "reload"})
    await waiting                                        # errors while it loads end nothing; then the request goes on
    await reach(lambda: not captcha.CAPTCHA.pending)
    assert captcha.CAPTCHA.last_outcome == "reloaded" and met() and tab.failing == 0


async def test_a_captcha_solved_after_a_reload_counts(tab):
    waiting = await waits(tab)
    page = Page(tab.app)
    await page.live()
    tab.after_reload = "slider"
    page.say({"t": "reload"})
    await page.until("loading")
    await page.until("live")
    await reach(lambda: captcha.CAPTCHA._reloaded is None)
    assert not waiting.done() and met()
    tab.captcha = None
    await waiting
    assert captcha.CAPTCHA.last_outcome == "solved" and not met()


async def test_solved_in_the_view_counts_as_ever(tab):
    waiting = await waits(tab)
    page = Page(tab.app)
    await page.live()
    tab.captcha = None
    await waiting
    assert captcha.CAPTCHA.last_outcome == "solved" and not met() and await page.end() == "solved"


async def test_an_error_without_a_reload_ends_the_wait_as_before(tab):
    waiting = await waits(tab)
    tab.failing = 1
    with pytest.raises(QwenError):
        await waiting


# -- what is written down, and a real server -----------------------------------------------------


def _private(text: str) -> list[str]:
    return [line for line in text.splitlines() if '"u"' in line or "0.4321" in line or "281.48" in line or "picture 1" in line]


async def test_a_real_server_serves_the_socket_and_logs_no_position(tab, caplog):
    """uvicorn with the WebSocket library it comes with, as the command and the tray app start it (ws="auto")."""
    for name in (None, "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):  # Config sets these levels; caplog puts them back
        caplog.set_level(logging.DEBUG, logger=name)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = get_settings().port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(tab.app, host="127.0.0.1", port=port, lifespan="off", log_config=None, log_level="debug"))
        serving = asyncio.ensure_future(server.serve(sockets=[sock]))
        try:
            await reach(lambda: server.started)
            root = f"http://127.0.0.1:{port}"
            async with aiohttp.ClientSession(trust_env=False) as http:
                for origin, path in (("http://evil.example", SOCKET), (root, "/ui/api/captcha-view/other"), (None, SOCKET)):
                    with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                        await http.ws_connect(root + path, origin=origin)
                    assert error.value.status == 403
                async with http.ws_connect(root + SOCKET, origin=root) as ws:
                    await ws.send_json({"account": "default"})
                    assert (await ws.receive_json())["state"] == "live" and (await ws.receive_json())["picture"] == 1
                    assert await ws.receive_bytes() == b"picture 1"
                    sent = [("down", 0.4321, 0.5, 10), ("move", 0.5, 0.5, 20), ("move", 0.6, 0.5, 31)]
                    for what, u, v, at in sent:
                        await ws.send_json({"t": what, "u": u, "v": v, "at": at, "picture": 1})
                    await ws.send_json({"t": "ping"})
                    assert await ws.receive_json() == {"pong": True}
                    await reach(lambda: len(tab.mouse_events) == 3)
                    same(tab.mouse_events, sent)
                await reach(lambda: len(tab.releases()) == 1)           # the connection was closed while pressed
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)
    assert "captcha view opened from 127.0.0.1, account default" in caplog.text and "captcha view closed" in caplog.text
    assert _private(caplog.text) == []


def said(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == captcha_view.__name__]


MEASURED = "window 1200x800, zoom 1, scale 1, pinch {pinch}; aliyunCaptcha-img 100,50 420x320"


@pytest.mark.parametrize("change,why", [
    ({"captcha": "block"}, "block page; block; " + MEASURED.format(pinch=1)),
    ({"field": True}, "text field; slider; " + MEASURED.format(pinch=1) + "; box 100,50 420x320"),
    ({"scale": 2}, "pinch zoom; slider; " + MEASURED.format(pinch=2) + "; box 100,50 420x320"),
    ({"edges": [1300.0, 50.0, 1720.0, 370.0]}, "no part in the window; slider; window 1200x800, zoom 1, scale 1, pinch 1; "
                                               "aliyunCaptcha-img 1300,50 420x320; box 1300,50 420x320"),
    ({"why": {"word": "covered", "box": [100, 50, 520.26, 370], "parts": [[100, 50, 520, 190], [100, 190, 520, 370]],
              "counts": {"filled": 3, "transparent": 5}, "points": 9, "of": 384, "by": "DIV"}},
     "covered; slider; " + MEASURED.format(pinch=1) + "; box 100,50 420.3x320; parts 100,50 420x140 + 100,190 420x180; "
     "elements: 3 filled, 5 transparent; 9 of 384 points under DIV"),
    ({"why": {"word": "covered", "points": 9, "of": 384, "by": "a name made of text"}}, "covered; slider; " + MEASURED.format(pinch=1) + "; 9 of 384 points"),
    ("sign-in", "sign-in; slider")], ids=str)
async def test_the_log_says_once_why_a_captcha_cannot_be_shown(tab, caplog, monkeypatch, change, why):
    caplog.set_level(logging.INFO)
    if change == "sign-in":
        monkeypatch.setattr(type(DEFAULT_WEB), "signing_in", property(lambda self: True))
    else:
        vars(tab).update(change)
    line = f"captcha view: cannot be shown, account default: {why}"
    assert await Page(tab.app).hello().end() == "elsewhere"
    assert [text for text in said(caplog) if "closed" not in text] == [line]
    caplog.clear()
    async with client(tab.app) as http:                  # the page has no button for it, so the list says it too
        await http.get(PATH)
        assert said(caplog) == []                        # it may still be fading in
        await asyncio.sleep(0.1)
        for _ in range(3):
            await http.get(PATH)
        assert said(caplog) == [line]
        tab.mark = "second"                              # another captcha
        await http.get(PATH)
        await asyncio.sleep(0.1)
        await http.get(PATH)
        assert said(caplog) == [line] * 2


async def test_the_log_has_only_our_words_whatever_the_page_makes_the_script_say(tab, caplog):
    caplog.set_level(logging.INFO)
    tab.why = {"word": "my chat\nERROR injected", "counts": {"filled": 3, "a name of the page": 1}}
    assert await Page(tab.app).hello().end() == "elsewhere"
    assert said(caplog)[0] == ("captcha view: cannot be shown, account default: unknown; slider; " + MEASURED.format(pinch=1) + "; elements: 3 filled")
    caplog.clear()
    tab.captcha = "my chat\nERROR injected"                # the kind of captcha
    async with client(tab.app) as http:
        assert (await http.get(PATH)).json()["accounts"] == []
    assert await Page(tab.app).hello().end() == "lost"
    assert "my chat" not in caplog.text


def test_the_log_knows_every_word_of_the_script():
    said_by = [line for line in captcha_view._LOOK_JS.splitlines() if re.search(r"\b(?:no|not|dim|cause) ?[(=]|look\.why|counts = ", line)]
    words = {word for line in said_by for word in re.findall(r"(?<!=== )'([a-z][^']+)'", line)} | {"filled"}
    assert words == set(captcha_view._WORDS)


async def test_the_log_says_nothing_of_it_while_it_works(tab, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    async with client(tab.app) as http:
        tab.why = {"word": "fading"}
        with monkeypatch.context() as soon:
            soon.setattr(captcha_view, "_UNCLEAR", 60)
            for _ in range(3):
                await http.get(PATH)
        tab.why = None
        for _ in range(3):
            await http.get(PATH)
    page = Page(tab.app)
    number = await page.live()
    page.event("down", 0.5, 0.5, 1, number)
    page.event("up", 0.5, 0.5, 2, number)
    await reach(lambda: len(tab.mouse_events) == 2)
    tab.captcha = None
    assert await page.end() == "solved"
    [closed] = said(caplog)
    assert closed.startswith("captcha view closed")


async def test_the_worker_of_the_tray_app_serves_the_socket():
    # The worker starts isolated, and would take the installed package for the one under test.
    source = str(Path(captcha_view.__file__).parents[1])
    script = f"import sys; sys.path.insert(0, {source!r}); from qwen_proxy import tray_worker; raise SystemExit(tray_worker.main())"

    def begin():
        running = worker(script=script)
        return running, running.__enter__()

    running, (child, ready) = await asyncio.to_thread(begin)
    root = f"http://127.0.0.1:{ready['port']}"
    try:
        async with aiohttp.ClientSession(trust_env=False) as http, http.ws_connect(root + SOCKET, origin=root) as ws:
            await ws.send_json({"account": "default"})
            assert (await ws.receive_json(timeout=30))["state"] == "off"
    finally:
        child.stdin.close()
        await asyncio.to_thread(child.wait, 30)
        await asyncio.to_thread(running.__exit__, None, None, None)
    assert child.returncode == 0


async def test_a_whole_view_writes_no_file(tab, isolated_home):
    before = {path for path in isolated_home.parent.rglob("*")}
    page = Page(tab.app)
    number = await page.live()
    page.event("down", 0.4321, 0.5, 1, number)
    tab.captcha = None
    assert await page.end() == "solved"
    assert {path for path in isolated_home.parent.rglob("*")} == before
