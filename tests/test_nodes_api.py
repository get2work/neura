"""/ui/api/nodes through the real app, with real files for the pairings, rights and settings. The connection to the other device
(nodes/client.py) is a fake of its published status() and manage()."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from account_fakes import CODE_A, ID_A, ID_B, browser_account, code_account, configure
from qwen_proxy import accounts, nodes
from qwen_proxy.account_runtime import DEFAULT_CODE
from qwen_proxy.accounts import Group
from qwen_proxy.code.auth import AuthUnavailable, CodeAuth, Credentials
from qwen_proxy.errors import AccountConflict, InvalidRequest, TransportError
from qwen_proxy.local import pair_store
from qwen_proxy.mcp import config as mcp
from qwen_proxy.nodes import store, wire
from qwen_proxy.nodes.wire import NodeBusy, NodeRevoked, NodeUnavailable
from qwen_proxy.server import nodes_api, shared_web
from qwen_proxy.settings import config_dir, config_file_path, get_settings, load_settings, set_settings
from test_local_devices import AUTH, app, connection, page  # noqa: F401  (fixture)
from test_neura_pair_api import offline  # noqa: F401  (autouse fixture)
from test_neura_pair_store import BIND, inbound, outbound
from test_nodes_store import TOKEN, servers

URL = "/ui/api/nodes"
MAC, FLOW = dict(inbound(), name="Mac"), dict(outbound(), name="Flow Z13")
WEB, DEFAULT, CODED = ("browser", ID_A), ("browser", "default"), ("code", CODE_A)
WORK, NEW, CODER = browser_account(ID_A, "Work", 23456), browser_account(ID_B, "Home", 23457, enabled=False), code_account(CODE_A, "Coder")
EMAILS = ("me@example.com", "work@example.com", "code@example.com")
PLAIN = ("code", "default")
NONE = dict.fromkeys(store.RIGHTS)
MEMBER = {"device": FLOW["id"], "kind": "browser", "account": "default", "group": None, "position": None}
KEY = "QWEN_PROXY_FALLBACK_MODELS"
FURTHER = {"devices": True, "devices_can_change": True}
ROW = {"id": "default", "kind": "browser", "label": "default", "use": True, "manage": True, "enabled": True, "signed_in": True,
       "running": True, "captcha": False, "signin": {"state": "waiting", "reason": None}, "limits": [], "models": [],
       "weekly_left_pct": None, "estimate": []}
STATUS = {"v": 1, "now": 1.0, "name": "Flow Z13", "busy": 0, "grant": {"use": "a" * 32, "manage": "b" * 32, "tools": None}, "servers": [],
          "accounts": [ROW]}


def pairs(*, came=(MAC,), went=(FLOW,)) -> None:
    pair_store.mutate(lambda data: data.update(BIND, inbound=list(came), outbound=list(went)))


@pytest.fixture
def node(monkeypatch):
    """The other device, as nodes/client.py tells of it."""
    fake = SimpleNamespace(asked=[], sent=[], fails=None, state="online", reply=STATUS)

    async def status(device, *, max_age=None):
        fake.asked.append(device)
        return {"id": device, "name": "Flow Z13", "state": fake.state, "seen": 5.0, "status": fake.reply}

    async def manage(device, payload):
        fake.sent.append((device, payload))
        if fake.fails is not None:
            raise fake.fails
        return {"signin": None}

    module = SimpleNamespace(status=status, manage=manage, clear=lambda: None, row_of=lambda *account: None)
    monkeypatch.setitem(sys.modules, "qwen_proxy.nodes.client", module)
    monkeypatch.setattr(nodes, "client", module, raising=False)
    return fake


@pytest.fixture
async def desk(app, node, monkeypatch):  # noqa: F811
    """This computer: three confirmed logins, one that is not, MCP servers and a pairing in each direction."""
    config_dir().mkdir(parents=True, exist_ok=True)
    pairs()
    configure(WORK, NEW, CODER, groups=(Group("office", (ID_A,)),))
    accounts.check_login(WORK, EMAILS[1])
    accounts.check_login(CODER, EMAILS[2])
    accounts.note_default_login(EMAILS[0])
    servers(files={"command": "files-server"}, off={"command": "x", "disabled": True}, me={"command": "neura", "args": ["mcp"]},
            **{"n" * 65: {"command": "x"}, "later": {"command": "${NOT_SET_ANYWHERE}"}})

    async def refresh(app) -> None:
        shared_web._default = accounts.confirmed_login("default")

    monkeypatch.setattr(shared_web, "_default", None)
    monkeypatch.setattr(shared_web, "refresh", AsyncMock(side_effect=refresh))
    callbacks = list(store._callbacks)
    async with connection(app) as http:
        safe = await page(http)

        async def call(what: str = "", body=None, *, code: int = 200, method: str = "PUT"):
            reply = await (http.get(URL) if not what else http.request(method, f"{URL}/{what}", headers=safe, json=body))
            assert reply.status_code == code, reply.text
            assert not any(secret in reply.text for secret in (
                *EMAILS, *filter(None, map(accounts.confirmed_login, ("default", ID_A, CODE_A))), FLOW["token"], FLOW["endpoint"],
                MAC["digest"], safe["X-QP-Token"], str(config_dir()), "files-server"))
            return reply.json() if code == 200 else reply.json()["error"]

        yield SimpleNamespace(http=http, app=app, safe=safe, call=call, node=node)
    store._callbacks[:] = callbacks


def named(*items) -> list[dict]:
    return [{"kind": kind, "id": account} for kind, account in items]


async def grant(desk, *, use=(), manage=(), tools=(), expected=None, code=200, stamps=None, **more):
    shown = await desk.call()
    [row] = shown["inbound"]
    known = {(r["kind"], r["id"]): r["stamp"] for r in shown["local"]} | (stamps or {})
    body = {"device": MAC["id"], "use": named(*use), "manage": named(*manage), "tools": list(tools),
            "expected": expected or {right: row[right]["rev"] for right in store.RIGHTS},
            "logins": [{"kind": kind, "id": account, "stamp": known.get((kind, account))} for kind, account in {*use, *manage}],
            "confirm": True, **more}
    return await desk.call("grant", body, code=code)


# -- who may look, and what a look does --------------------------------------------------------------------


async def test_only_the_dashboard_on_this_computer_may_look_or_change(desk):
    routes = [("GET", ""), ("POST", "/manage"), ("POST", "/confirm"), *(("PUT", "/" + what) for what in ("main", "members", "grant", "fallback"))]
    for extra in (AUTH, {"Via": "x"}, {"X-Forwarded-For": "127.0.0.1"}, {"Forwarded": "for=127.0.0.1"}, {"Origin": "http://localhost:8090"}):
        for method, path in routes:
            reply = await desk.http.request(method, URL + path, headers={**desk.safe, **extra}, json=None if method == "GET" else {})
            assert reply.status_code == 403, (extra, method, path)
    async with connection(desk.app, "10.77.0.6") as other:
        for method, path in routes:
            assert (await other.request(method, URL + path, headers=desk.safe, json={})).status_code == 403
    assert (await desk.http.get(URL + "?x=1")).status_code == 403
    for method, path in routes[1:]:
        assert (await desk.http.request(method, URL + path, json={"on": True})).status_code == 403
    assert store.config() == store.NodesConfig() and store.grants(MAC["id"]) is None and not desk.node.asked and not desk.node.sent


async def test_a_look_before_anything_was_set_asks_no_device_and_writes_nothing(desk):
    folder = config_dir() / "local-pairing"
    before = {path: path.read_bytes() for path in folder.iterdir()}
    shown = await desk.call()
    assert shown["main"] is None and shown["damaged"] is False and shown["notice"] is None and shown["members"] == []
    assert shown["name"] and shown["fallback"] == {"on": False, "can_change": True, "rule": None, "message": None, "models": [], **FURTHER}
    [out] = shown["outbound"]
    assert out == {"id": FLOW["id"], "name": "Flow Z13", "state": "not_asked", "seen": None, "status": None, "message": out["message"]}
    assert desk.node.asked == [] and {path: path.read_bytes() for path in folder.iterdir()} == before
    assert get_settings().fallback_models == "" and not config_file_path().exists()


def confirm(desk):
    """The person opens what the Mac may use here."""
    return desk.call("confirm", {"device": MAC["id"]}, method="POST")


def row_of(shown, account) -> dict:
    [row] = [row for row in shown["local"] if (row["kind"], row["id"]) == account]
    return row


@pytest.mark.parametrize("granted", [False, True])
async def test_a_page_that_stays_open_never_asks_qwen_who_is_signed_in(desk, coder, monkeypatch, granted):
    """Neither for an old pairing that may use nothing here nor for one that may; hours pass between the looks."""
    coder.sign_in(EMAILS[0])
    if granted:
        await grant(desk, use=[DEFAULT, PLAIN], stamps={PLAIN: row_of(await confirm(desk), PLAIN)["stamp"]})
    asked, passed, real = (shared_web.refresh.await_count, len(coder.asked)), 0.0, time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + passed)
    for _ in range(20):
        await desk.call()
        passed += 3600.0
    await desk.call("main", {"main": "self"})
    await desk.call("fallback", {"on": True})
    assert (shared_web.refresh.await_count, len(coder.asked)) == asked == ((2, 1) if granted else (0, 0))


async def test_opening_the_tab_asks_once_as_it_did_before_there_were_nodes(desk, coder):
    """The card for text chats through another computer is read once per opening, and asks while any device is paired."""
    pairs(went=())                                                                    # that card would look for the other device
    for opened in range(1, 4):
        assert (await desk.http.get("/ui/api/paired-qwen")).status_code == 200
        for _ in range(5):
            shown = await desk.call()
        assert shared_web.refresh.await_count == opened and coder.asked == []
    assert row_of(shown, DEFAULT)["reason"] is None                                   # a look shows what is known by then


async def test_the_default_login_is_asked_for_when_the_person_shares_it_and_the_page_says_so(desk):
    row = row_of(await desk.call(), DEFAULT)
    assert "when you change what a device may use" in row["reason"] and row["stamp"]
    assert row_of(await confirm(desk), DEFAULT)["reason"] is None and shared_web.refresh.await_count == 1
    assert row_of(await desk.call(), DEFAULT)["reason"] is None and shared_web.refresh.await_count == 1
    await grant(desk, use=[WEB])
    assert shared_web.refresh.await_count == 1
    await grant(desk, use=[WEB, DEFAULT])
    assert shared_web.refresh.await_count == 2                                         # it can be another one since
    await grant(desk, use=[DEFAULT])
    assert shared_web.refresh.await_count == 2

    async def closed(app) -> None:
        shared_web._default = None

    shared_web.refresh.side_effect = closed
    for shown in (await confirm(desk), await desk.call()):
        assert "cannot confirm whose" in row_of(shown, DEFAULT)["reason"]


# -- what can be granted -----------------------------------------------------------------------------------


async def test_each_account_and_server_says_whether_it_can_be_granted(desk):
    shown = await confirm(desk)
    rows = {(row["kind"], row["id"]): row for row in shown["local"]}
    assert {key: (row["label"], row["enabled"]) for key, row in rows.items()} == {
        DEFAULT: ("default", True), WEB: ("Work", True), ("browser", ID_B): ("Home", False), ("code", "default"): ("default", True),
        CODED: ("Coder", True)}
    assert {key for key, row in rows.items() if row["reason"] is None} == {DEFAULT, WEB, CODED}
    assert "not confirmed" in rows["browser", ID_B]["reason"] and "Nobody is signed in" in rows["code", "default"]["reason"]
    assert [key for key, row in rows.items() if not row["manageable"]] == [PLAIN]
    assert [key for key, row in rows.items() if row["stamp"] is None] == [("browser", ID_B), ("code", "default")]
    assert len({row["stamp"] for row in rows.values()}) == 4
    tools = {row["name"]: row["reason"] for row in shown["servers"]}
    assert tools["files"] is None and "switched off" in tools["off"] and "Neura itself" in tools["me"] and "64 characters" in tools["n" * 65]


async def test_the_mcp_servers_are_those_of_now_and_a_look_logs_nothing_of_them(desk, caplog):
    for _ in range(3):
        await desk.call()
    assert "NOT_SET_ANYWHERE" not in caplog.text
    servers(aaaa={"command": "x"})
    path = mcp.config_path()
    was = path.stat()
    assert (await desk.call())["servers"] == [{"name": "aaaa", "reason": None}]
    servers(bbbb={"command": "x"})
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))  # both writes in one tick of the clock, and as long
    assert (path.stat().st_mtime_ns, path.stat().st_size) == (was.st_mtime_ns, was.st_size)
    assert (await desk.call())["servers"] == [{"name": "bbbb", "reason": None}]


@pytest.mark.parametrize(("what", "words"), [
    ("unconfirmed", "has not confirmed whose"), ("default code", "Nobody is signed in"), ("default not seen", "cannot confirm whose"),
    ("neura", "me: This is Neura itself"), ("off", "off: It is switched off"), ("no server", "gone: There is no such MCP server")])
async def test_what_cannot_be_granted_is_refused_with_the_reason(desk, what, words):
    if what == "default not seen":
        shared_web.refresh.side_effect = None  # its Chrome does not run
    more = {"unconfirmed": {"use": [("browser", ID_B)]}, "default code": {"use": [PLAIN]},
            "default not seen": {"use": [DEFAULT]}, "neura": {"use": [WEB], "tools": ["me"]}, "off": {"use": [WEB], "tools": ["off"]},
            "no server": {"use": [WEB], "tools": ["gone"]}}[what]
    error = await grant(desk, code=409, **more)
    assert error["code"] == "node_grant" and words in error["message"] and store.grants(MAC["id"]) is None


@pytest.fixture
def coder(monkeypatch):
    """The default Qwen Code login: ``sign_in(email)``; Qwen says whose a token is, or nothing (None)."""
    coder = SimpleNamespace(asked=[], emails={})

    def sign_in(email: str | None) -> None:
        token = f"token-{len(coder.emails)}"
        coder.emails[token] = email
        DEFAULT_CODE.route.auth.save(Credentials(token, "refresh", time.time() + 3600))

    async def userinfo(self):
        coder.asked.append(self.load().access_token)
        email = coder.emails[self.load().access_token]
        if email is None:
            raise AuthUnavailable("no answer")
        return {"email": email}

    monkeypatch.setattr(CodeAuth, "userinfo", userinfo)
    coder.sign_in = sign_in
    return coder


def plain(shown) -> dict:
    [row] = [row for row in shown["local"] if (row["kind"], row["id"]) == PLAIN]
    return row


async def test_the_default_qwen_code_login_is_asked_for_only_when_it_is_to_be_granted(desk, coder):
    coder.sign_in("me@example.com")
    accounts_file = accounts.accounts_path().read_bytes()
    row = plain(await desk.call())
    assert row["stamp"] is None and "when you change what a device may use" in row["reason"]
    await grant(desk, use=[WEB])
    assert coder.asked == [] and not (config_dir() / "accounts" / "default-code").exists()
    await desk.call("confirm", {"device": FLOW["id"]}, method="POST", code=409)
    await desk.call("confirm", {}, method="POST", code=400)
    assert coder.asked == []
    row = plain(await desk.call("confirm", {"device": MAC["id"]}, method="POST"))
    assert row["reason"] is None and row["stamp"] and coder.asked == ["token-0"]
    [pair] = (await grant(desk, use=[WEB, PLAIN]))["inbound"]
    assert pair["use"]["accounts"] == named(WEB, PLAIN) and coder.asked == ["token-0"]
    store.check(TOKEN, "use", *PLAIN, pair["use"]["rev"])
    record = (config_dir() / "accounts" / "default-code" / "login.json").read_text(encoding="utf-8")
    assert json.loads(record) == {"login": accounts.code_fingerprint("me@example.com")}
    assert accounts.accounts_path().read_bytes() == accounts_file
    assert "not managed" in (await grant(desk, use=[WEB], manage=[PLAIN], code=409))["message"]


@pytest.mark.parametrize(("email", "matter", "todo"), [
    (None, "The request to Qwen", "internet connection"), ("", "did not say whose", "log out of Qwen Code on the Overview tab and log in again"),
    ("nobody", "Nobody is signed in to Qwen Code", "Log in to Qwen Code on the Overview tab"), ("disk", "could not save", "disk is not full")])
async def test_a_default_qwen_code_login_nobody_knows_is_not_granted_and_the_page_says_what_to_do(desk, coder, email, matter, todo, monkeypatch):
    if email == "disk":
        monkeypatch.setattr(accounts, "_keep_login", Mock(side_effect=OSError("full")))
    if email != "nobody":
        coder.sign_in("me@example.com" if email == "disk" else email)
    row = plain(await desk.call("confirm", {"device": MAC["id"]}, method="POST"))
    assert row["stamp"] is None and matter in row["reason"] and todo in row["reason"]
    error = await grant(desk, use=[PLAIN], code=409)
    assert error["code"] == "node_grant" and error["message"] == row["reason"] and store.grants(MAC["id"]) is None


async def test_a_default_qwen_code_login_that_changed_after_the_page_was_read_is_a_409(desk, coder):
    coder.sign_in("me@example.com")
    seen = plain(await desk.call("confirm", {"device": MAC["id"]}, method="POST"))["stamp"]
    coder.sign_in("other@example.com")
    assert plain(await desk.call())["stamp"] is None                                  # the record is of the login before it
    assert (await grant(desk, use=[PLAIN], stamps={PLAIN: seen}, code=409))["code"] == "local_stale"
    assert coder.asked == ["token-0", "token-1"] and store.grants(MAC["id"]) is None


async def test_what_was_granted_of_the_default_qwen_code_login_while_qwen_says_nothing(desk, coder):
    coder.sign_in("me@example.com")
    await desk.call("confirm", {"device": MAC["id"]}, method="POST")
    await grant(desk, use=[WEB, PLAIN])
    since = store.check(TOKEN, "use", *PLAIN, store.grants(MAC["id"]).use.rev)
    coder.sign_in(None)
    [pair] = (await grant(desk, use=[PLAIN]))["inbound"]                              # another one can be taken away, and it stays
    assert pair["use"]["accounts"] == named(PLAIN)
    store.still(since)
    coder.sign_in("other@example.com")
    [pair] = (await desk.call("confirm", {"device": MAC["id"]}, method="POST"))["inbound"]
    assert pair["use"]["void"] == named(PLAIN)
    coder.sign_in(None)                                                               # who that is nobody knows: not "other" again
    assert (await grant(desk, use=[PLAIN], code=409))["code"] == "node_grant"
    assert store.granted(TOKEN).use.live is None


async def test_a_grant_is_kept_shown_and_taken_away(desk):
    [row] = (await grant(desk, use=[WEB, DEFAULT], manage=[CODED], tools=["files"]))["inbound"]
    assert row["use"]["accounts"] == named(WEB, DEFAULT) and row["manage"]["accounts"] == named(CODED)
    assert row["tools"]["servers"] == ["files"] and row["problem"] is None
    given = store.grants(MAC["id"])
    assert {right: row[right]["rev"] for right in store.RIGHTS} == given.expected
    held = store.check(TOKEN, "use", *WEB, given.use.rev)
    withdrawn = []
    store.on_revoke(withdrawn.append)
    shared_web._default = None  # the default account's Chrome was closed: what it has stays
    [row] = (await grant(desk, use=[DEFAULT], tools=["files"]))["inbound"]
    assert row["use"]["accounts"] == named(DEFAULT) and row["manage"]["accounts"] == [] and withdrawn == [MAC["id"]]
    with pytest.raises(NodeRevoked):
        store.still(held)
    [row] = (await grant(desk, tools=["files"]))["inbound"]  # without an account no tools, and that is no error
    assert not (row["use"]["accounts"] or row["manage"]["accounts"] or row["tools"]["servers"])
    assert store.granted(TOKEN).tools.live is None


async def test_what_the_person_did_not_see_is_a_409(desk):
    first = await grant(desk, use=[WEB])
    [row] = first["inbound"]
    stamps = {(r["kind"], r["id"]): r["stamp"] for r in first["local"]}
    kept = store.grants(MAC["id"])
    assert (await grant(desk, use=[WEB, CODED], expected=NONE, code=409))["code"] == "local_stale"
    assert (await grant(desk, use=[WEB, CODED], expected={**row["use"], "use": None}, code=400))["code"] == "invalid_request"
    accounts._keep_login(CODE_A, accounts._fingerprint(CODE_A, "other@example.com"))
    assert (await grant(desk, use=[WEB, CODED], stamps={CODED: stamps[CODED]}, code=409))["code"] == "local_stale"
    assert (await grant(desk, use=[WEB, CODED], stamps={CODED: None}, code=409))["code"] == "local_stale"
    assert (await grant(desk, use=[WEB, CODED], stamps={CODED: "é"}, code=409))["code"] == "local_stale"
    assert store.grants(MAC["id"]) == kept
    pairs(came=())
    body = {"device": MAC["id"], "use": [], "manage": [], "tools": [], "expected": kept.expected, "logins": [], "confirm": True}
    assert (await desk.call("grant", body, code=409))["code"] == "local_stale"


async def test_another_login_voids_a_grant_and_naming_it_again_is_a_new_one(desk):
    before = (await grant(desk, use=[WEB]))["inbound"][0]["use"]["rev"]
    accounts._keep_login(ID_A, accounts._fingerprint(ID_A, "other@example.com"))
    [row] = (await desk.call())["inbound"]
    assert row["use"] == {"rev": before, "accounts": [], "void": named(WEB)}
    [row] = (await grant(desk, use=[WEB]))["inbound"]
    assert row["use"]["accounts"] == named(WEB) and row["use"]["void"] == [] and row["use"]["rev"] != before


@pytest.mark.parametrize("change", [
    {"confirm": False}, {"confirm": 1}, {"device": None}, {"use": None}, {"use": [{"kind": "browser"}]}, {"use": [["browser", "default"]]},
    {"use": [{"kind": "browser", "id": 1}]}, {"use": named(("browser", "node-0123456789ab"))}, {"use": named(DEFAULT), "logins": []},
    {"tools": "files"}, {"tools": [1]}, {"expected": None}, {"expected": {}}, {"logins": None}, {"logins": [{"kind": "browser", "id": "default"}]},
    {"more": 1}])
async def test_a_grant_in_another_form_is_a_400(desk, change):
    body = {"device": MAC["id"], "use": [], "manage": [], "tools": [], "expected": NONE, "confirm": True,
            "logins": [{"kind": "browser", "id": i, "stamp": None} for i in ("default", "node-0123456789ab")], **change}
    await desk.call("grant", body, code=400)
    assert store.grants(MAC["id"]) is None


async def test_a_right_is_taken_away_even_when_the_page_is_closed_meanwhile(desk, monkeypatch):
    shown = await grant(desk, use=[WEB])
    began, go_on, real = threading.Event(), threading.Event(), store.set_grant

    def slow(*args, **more):
        began.set()
        assert go_on.wait(60)
        return real(*args, **more)

    monkeypatch.setattr(store, "set_grant", slow)
    expected = {right: shown["inbound"][0][right]["rev"] for right in store.RIGHTS}
    body = {"device": MAC["id"], "use": [], "manage": [], "tools": [], "expected": expected, "logins": [], "confirm": True}
    task = asyncio.create_task(nodes_api._grant(desk.app, body))
    await asyncio.to_thread(began.wait, 60)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.granted(TOKEN).use.live is None


async def test_rights_that_cannot_be_read_are_none_and_are_not_written_over(desk):
    await grant(desk, use=[WEB])
    path = config_dir() / "local-pairing" / "node-grants.json"
    path.write_text("{", encoding="utf-8")
    [row] = (await desk.call())["inbound"]
    assert "cannot be read" in row["problem"] and row["use"] == {"rev": None, "accounts": [], "void": []}
    await grant(desk, use=[WEB], code=503)
    assert path.read_text(encoding="utf-8") == "{"


# -- the main one, and the ways a pairing runs -------------------------------------------------------------


async def test_the_main_computer_is_chosen_from_what_is_paired(desk):
    for value in (MAC["id"], FLOW["id"], "self", None):
        assert (await desk.call("main", {"main": value}))["main"] == value == store.config().main
    await desk.call("main", {"main": "self"})
    assert (await desk.call("main", {"main": "d-" + "e" * 32}, code=409))["code"] == "local_stale"
    for bad in ({"main": 1}, {"main": ["self"]}, {}, {"main": None, "x": 1}):
        await desk.call("main", bad, code=400)
    assert store.config().main == "self"


@pytest.mark.parametrize(("came", "went", "main", "code", "words"), [
    ((MAC,), (FLOW,), "self", None, ()),
    ((MAC,), (), "self", "wrong_way", ("cannot use Mac yet", "pairing code on Mac and enter it here")),
    ((), (), "self", "no_device", ("on the other device and enter it here",)),
    ((MAC,), (FLOW,), MAC["id"], None, ()),
    ((), (FLOW,), FLOW["id"], "wrong_way", ("Flow Z13 is the main one", "pairing code here and enter it on Flow Z13")),
    ((dict(MAC, name="Flow Z13"),), (FLOW,), FLOW["id"], None, ()),
    ((MAC,), (), FLOW["id"], "unpaired", ("not paired any more",)),
])
async def test_a_pairing_that_runs_the_wrong_way_is_said_in_words(desk, came, went, main, code, words):
    store.set_main(main)
    pairs(came=came, went=went)
    notice = (await desk.call())["notice"]
    assert (notice and notice["code"]) == code and all(word in notice["message"] for word in words)


async def test_a_device_that_only_reaches_this_computer_says_so(desk):
    [row] = (await desk.call())["inbound"]
    assert "Mac can use this computer, but this computer cannot use Mac" in row["reverse"] and "enter it on this computer" in row["reverse"]
    pairs(went=(dict(FLOW, name="Mac"),))
    assert (await desk.call())["inbound"][0]["reverse"] is None


async def test_a_damaged_list_is_said_and_never_written_over(desk):
    store.set_main("self")
    path = config_dir() / "local-pairing" / "nodes.json"
    path.write_text("{}", encoding="utf-8")
    shown = await desk.call()
    assert shown["damaged"] is True and shown["notice"]["code"] == "damaged" and shown["main"] is None and desk.node.asked == []
    await desk.call("main", {"main": "self"}, code=503)
    await desk.call("members", {"members": []}, code=503)
    assert path.read_text(encoding="utf-8") == "{}"


async def test_pairings_that_cannot_be_read(desk):
    store.set_main("self")
    (config_dir() / "local-pairing" / "pairs.json").write_text("{", encoding="utf-8")
    shown = await desk.call()
    assert shown["notice"]["code"] == "roster" and shown["inbound"] == shown["outbound"] == [] and shown["local"]


# -- the other device --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("state", "shown", "words"), [
    ("online", "online", None), ("offline", "offline", "does not answer"), ("not_granted", "not_granted", "Allow it there"),
    ("unsupported", "unsupported", "too old"), ("unpaired", "unpaired", "does not know this computer"),
    ("error", "error", "did not answer as it should"), ("something new", "error", "did not answer as it should")])
async def test_the_state_of_the_other_device(desk, state, shown, words):
    store.set_main("self")
    desk.node.state = state
    [row] = (await desk.call())["outbound"]
    assert row["state"] == shown and row["seen"] == 5.0 and desk.node.asked == [FLOW["id"]]
    assert row["message"] is None if words is None else words in row["message"] and "Flow Z13" in row["message"]
    if shown in ("online", "offline"):
        assert row["status"] == {"name": "Flow Z13", "busy": 0, "servers": [], "accounts": [ROW],
                                 "grant": {"use": True, "manage": True, "tools": False}}
    else:
        assert row["status"] is None


async def test_with_the_real_client(desk, monkeypatch):
    """nodes/client.py itself; only what goes over the network is replaced."""
    monkeypatch.delitem(sys.modules, "qwen_proxy.nodes.client")
    client = importlib.import_module("qwen_proxy.nodes.client")
    client.clear()
    bodies, sign_in = [], wire.SignInState("waiting")

    async def answer(pair, body, seconds):
        bodies.append(body["node"])
        if body["node"]["op"] == "manage":
            return wire.manage_reply(sign_in)
        account = wire.NodeAccount("default", "browser", "default", True, True, signin=sign_in, limits=(wire.Limit("chat", None, 5.0, 9.0),))
        return wire.status_reply("Flow", [account], now=time.time(), use="a" * 32, manage="b" * 32)

    monkeypatch.setattr(client, "_json", answer)
    store.set_main("self")
    body = {"device": FLOW["id"], "kind": "browser", "account": "default", "action": "signin"}
    [row] = (await desk.call("manage", body, method="POST"))["outbound"]
    assert row["state"] == "online" and row["name"] == "Flow Z13" and row["seen"] > 1.7e9
    assert row["status"]["accounts"][0]["signin"] == {"state": "waiting", "reason": None}
    assert row["status"]["grant"] == {"use": True, "manage": True, "tools": False}
    [sent] = [b for b in bodies if b["op"] == "manage"]
    assert (sent["grant"], sent["account"], sent["action"]) == ("b" * 32, "default", "signin") and bodies[-1]["op"] == "status"
    client.clear()


@pytest.mark.parametrize(("action", "managed", "words"), [
    ("cancel_signin", True, "This computer cannot cancel this sign-in. It can only be cancelled on Flow Z13."),
    ("cancel_signin", False, "This computer cannot cancel this sign-in. It can only be cancelled on Flow Z13."),
    ("signin", True, "does not let this computer manage this account")])
async def test_why_a_sign_in_there_cannot_be_cancelled_from_here(desk, monkeypatch, action, managed, words):
    """The real nodes/client.py and what the device says to such a request (test_node_peer has the device's side)."""
    monkeypatch.delitem(sys.modules, "qwen_proxy.nodes.client")
    client = importlib.import_module("qwen_proxy.nodes.client")
    client.clear()
    sent = []

    async def answer(pair, body, seconds):
        if body["node"]["op"] == "manage":
            sent.append(body["node"]["action"])
            return wire.error_reply(NodeRevoked("SECRET"))
        rows = [wire.NodeAccount("default", "browser", "default", True, managed, signin=wire.SignInState("waiting")),
                wire.NodeAccount(ID_A, "browser", "Work", True, True)]
        return wire.status_reply("Flow", rows, now=time.time(), use="a" * 32, manage="b" * 32)

    monkeypatch.setattr(client, "_json", answer)
    store.set_main("self")
    body = {"device": FLOW["id"], "kind": "browser", "account": "default", "action": action}
    error = await desk.call("manage", body, method="POST", code=403)
    assert error["code"] == "not_granted" and words in error["message"] and "SECRET" not in error["message"] and sent == [action]
    client.clear()


async def test_a_computer_that_is_not_the_main_asks_nobody(desk):
    store.set_main(FLOW["id"])
    assert (await desk.call())["outbound"][0]["state"] == "not_asked" and desk.node.asked == []


async def test_the_accounts_of_other_devices_to_use(desk):
    store.set_main("self")
    more = [MEMBER, {**MEMBER, "kind": "code", "account": CODE_A, "group": "office", "position": 0}]
    shown = await desk.call("members", {"members": more})
    assert [row["id"] for row in shown["members"]] == [m.id for m in store.config().members] and len(shown["members"]) == 2
    assert {key: shown["members"][0][key] for key in MEMBER} == MEMBER and shown["members"][0]["problem"] is None
    assert "does not let this computer use" in shown["members"][1]["problem"]
    for change in ({"device": MAC["id"]}, {"device": "d-" + "e" * 32}, {"group": "gone"}):
        assert (await desk.call("members", {"members": [*more, {**MEMBER, "account": ID_A, **change}]}, code=409))["code"] == "local_stale"
    for bad in (None, [1], [{}], [{**MEMBER, "x": 1}], [{**MEMBER, "device": 1}], [{**MEMBER, "account": "node-0123456789ab"}],
                [{**MEMBER, "group": []}], [MEMBER, MEMBER], [{**MEMBER, "position": -1}]):
        error = await desk.call("members", {"members": bad}, code=409 if bad == [{**MEMBER, "device": 1}] else 400)
        assert error["message"]
    assert len(store.config().members) == 2
    # What is gone may stay in the list, and says why it is not used.
    configure(WORK, CODER)
    pairs(went=())
    shown = await desk.call("members", {"members": more[::-1]})
    assert all("not paired any more" in row["problem"] for row in shown["members"])
    pairs()
    assert "office does not exist" in (await desk.call())["members"][0]["problem"]
    assert (await desk.call("members", {"members": []}))["members"] == []


async def test_only_the_main_manages_and_only_what_it_asks(desk):
    body = {"device": FLOW["id"], "kind": "browser", "account": ID_A, "action": "disable"}
    assert (await desk.call("manage", body, method="POST", code=409))["code"] == "not_main"
    store.set_main(FLOW["id"])
    await desk.call("manage", body, method="POST", code=409)
    assert desk.node.sent == []
    store.set_main("self")
    shown = await desk.call("manage", {**body, "action": "signin"}, method="POST")
    assert shown["outbound"][0]["status"]["accounts"][0]["signin"] == {"state": "waiting", "reason": None}
    assert desk.node.sent == [(FLOW["id"], {"kind": "browser", "account": ID_A, "action": "signin"})]
    order = {"device": FLOW["id"], "kind": "browser", "action": "order", "group": "Work", "accounts": ["default", ID_A]}
    for bad in ({**body, "url": "x"}, order, {"device": FLOW["id"]}):
        await desk.call("manage", bad, method="POST", code=400)
    for device in (MAC["id"], "studio", None):
        assert (await desk.call("manage", {**body, "device": device}, method="POST", code=409))["code"] == "local_stale"
    assert len(desk.node.sent) == 1


@pytest.mark.parametrize(("fails", "status", "code", "words"), [
    (NodeRevoked("SECRET"), 403, "not_granted", "Allow it there"), (NodeUnavailable("SECRET"), 503, "offline", "Nothing was changed"),
    (TransportError("SECRET"), 504, "unknown", "not known whether"), (InvalidRequest("action"), 400, "invalid_request", "action"),
    (NodeBusy("it is busy"), 409, "node", "it is busy"), (AccountConflict("Work is being removed"), 409, "node", "Work is being removed"),
    (RuntimeError("SECRET"), 503, "nodes", "not available now")])
async def test_what_became_of_a_change_on_the_other_device(desk, fails, status, code, words):
    store.set_main("self")
    desk.node.fails = fails
    body = {"device": FLOW["id"], "kind": "browser", "account": ID_A, "action": "enable"}
    error = await desk.call("manage", body, method="POST", code=status)
    assert error["code"] == code and words in error["message"] and "SECRET" not in json.dumps(error) and len(desk.node.sent) == 1


async def test_a_body_that_is_too_long(desk):
    await desk.call("members", {"members": ["x" * 70_000]}, code=413)


# -- qwen3.8-max when qwen4-max is used up -----------------------------------------------------------------


def stored() -> str | None:
    from qwen_proxy.settings_store import stored_values

    return stored_values().get(KEY)


def rules(text: str | None, **environ) -> None:
    path = config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("" if text is None else f"{KEY}='{text}'\n", encoding="utf-8")
    set_settings(load_settings(environ=environ, config_path=path))


@pytest.mark.parametrize(("before", "on"), [
    (None, "qwen4-max=qwen3.8-max"),
    ("qwen3.7-max=qwen3.7-plus", "qwen3.7-max=qwen3.7-plus;qwen4-max=qwen3.8-max"),
    ("qwen3.7-max = qwen3.7-plus,qwen3.8-max ;", "qwen3.7-max = qwen3.7-plus,qwen3.8-max ;qwen4-max=qwen3.8-max")])
async def test_the_switch_adds_one_rule_and_takes_only_that_away(desk, before, on):
    rules(before)
    assert (await desk.call())["fallback"] == {"on": False, "can_change": True, "rule": None, "message": None, "models": [], **FURTHER}
    for _ in range(2):
        shown = (await desk.call("fallback", {"on": True}))["fallback"]
        assert shown == {"on": True, "can_change": True, "rule": "qwen4-max=qwen3.8-max", "message": None, "models": ["qwen3.8-max"], **FURTHER}
        assert stored() == get_settings().fallback_models == on
    for _ in range(2):
        assert (await desk.call("fallback", {"on": False}))["fallback"]["on"] is False
        assert get_settings().fallback_models == (stored() or "") == (before or "").rstrip("; ")


@pytest.mark.parametrize(("text", "on"), [
    ("qwen3.8-max", True), ("qwen3.7-max,qwen3.8-max", False), ("*=qwen3.8-max", True), ("*=qwen3.7-max;qwen3.7-max=qwen3.8-max", False),
    ("qwen4-max=qwen3.8-max,qwen3.7-max", True), ("qwen4-max=qwen3.7-max", False), ("QWEN4-Max=;*=qwen3.8-max", False)])
async def test_a_rule_of_the_users_that_decides_it_is_named_and_left_alone(desk, text, on):
    rules(text)
    shown = (await desk.call())["fallback"]
    assert shown["on"] is on and shown["can_change"] is False and shown["rule"] and repr(shown["rule"]) in shown["message"]
    await desk.call("fallback", {"on": on})
    error = await desk.call("fallback", {"on": not on}, code=409)
    assert repr(shown["rule"]) in error["message"] and stored() == get_settings().fallback_models == text


async def test_the_switch_and_where_the_setting_comes_from(desk):
    rules(None, QWEN_PROXY_FALLBACK_MODELS="qwen4-max=qwen3.8-max")
    shown = (await desk.call())["fallback"]
    assert shown["on"] is True and shown["can_change"] is False and "the environment" in shown["message"]
    await desk.call("fallback", {"on": False}, code=409)
    rules(None)
    get_settings().fallback_on = "refusal"
    shown = (await desk.call("fallback", {"on": True}))["fallback"]
    assert shown["on"] is True and shown["can_change"] is True and "rate_limit" in shown["message"]
    get_settings().fallback_models = "a;b"
    shown = (await desk.call())["fallback"]
    assert shown["can_change"] is False and shown["on"] is False and "cannot be read" in shown["message"]
    for bad in ({"on": 1}, {}, {"on": None}, {"on": True, "x": 1}):
        await desk.call("fallback", bad, code=400)


@pytest.mark.parametrize(("text", "when", "models"), [
    ("qwen4-max=qwen3.7-plus,qwen3.8-max", None, ["qwen3.7-plus", "qwen3.8-max"]), ("qwen3.7-plus,qwen4-max", None, ["qwen3.7-plus"]),
    ("*=qwen3.8-max", None, ["qwen3.8-max"]), ("qwen4-max=;*=qwen3.8-max", None, []), ("qwen3.7-max=qwen3.8-max", None, []),
    ("qwen4-max=qwen3.8-max", "refusal", []), ("qwen4-max=qwen3.8-max", "off", []), ("a=b=c", None, [])])
async def test_the_models_that_stand_in_whatever_rule_gives_them(desk, text, when, models):
    rules(None, **{KEY: text}, **({"QWEN_PROXY_FALLBACK_ON": when} if when else {}))
    assert (await desk.call())["fallback"]["models"] == models


async def test_the_switch_for_the_backup_on_other_devices(desk):
    from qwen_proxy.settings_store import stored_values

    name = "QWEN_PROXY_ROTATE_BACKUP_DEVICES"
    rules("qwen3.7-max=qwen3.7-plus")
    for on in (False, False, True):
        shown = (await desk.call("fallback", {"devices": on}))["fallback"]
        assert (shown["devices"], shown["devices_can_change"], shown["on"]) == (on, True, False)
        assert get_settings().rotate_backup_devices is on and stored_values()[name] == ("1" if on else "0") and stored() == "qwen3.7-max=qwen3.7-plus"
    for bad in ({"devices": 1}, {"devices": None}, {"devices": True, "on": True}, {"devices": True, "x": 1}):
        await desk.call("fallback", bad, code=400)
    rules(None, **{name: "0"})
    shown = (await desk.call())["fallback"]
    assert shown["devices"] is False and shown["devices_can_change"] is False and shown["can_change"] is True
    await desk.call("fallback", {"devices": False})
    assert f"{name} comes from the environment" in (await desk.call("fallback", {"devices": True}, code=409))["message"]


async def test_a_rule_written_into_the_file_since_the_start_is_not_lost(desk):
    rules(None)
    config_file_path().write_text(f"{KEY}='qwen3.7-max=qwen3.7-plus'\n", encoding="utf-8")
    await desk.call("fallback", {"on": True})
    assert stored() == "qwen3.7-max=qwen3.7-plus;qwen4-max=qwen3.8-max"
    rules(None)
    config_file_path().write_text(f"{KEY}='qwen4-max=qwen3.7-max'\n", encoding="utf-8")
    assert "decides this already" in (await desk.call("fallback", {"on": True}, code=409))["message"]
    assert stored() == "qwen4-max=qwen3.7-max"
