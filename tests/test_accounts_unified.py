"""One list of accounts: those of other computers beside those of this one (nodes/page.py, nodes/places.py, server/device_rows.py, the
account routes of server/accounts_api.py). create_app with real accounts.json, nodes.json, nodes-page.json and pairs.json. Fake are
the answers of the other computers to status and manage (client._json), and in the routing tests Qwen and the turn there
(test_node_routing.pair). Not here: linking (link_api), TLS, the other computer's own side and the page."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from account_fakes import CODE_A, ID_A, ID_B, browser_account, code_account, configure, local
from qwen_proxy import account_changes, accounts, cli
from qwen_proxy.accounts import BROWSER, CODE, DEFAULT, Accounts, Group
from qwen_proxy.client import QwenClient
from qwen_proxy.live_check import Kit, Stop
from qwen_proxy.local import pair_store
from qwen_proxy.nodes import client, members, page, places, store, wire
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.rotation import moving_groups
from qwen_proxy.server import accounts_api, device_rows, link_api
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, config_dir, set_settings
from link_fakes import two
from test_integration_chat import FakeQwen
from test_moving import ask, fresh, said, talk  # noqa: F401  (fresh: autouse)
from test_neura_pair_store import BIND, outbound
from test_node_routing import DEVICE, STRONG, pair

FLOW, LAPTOP = dict(outbound(0), name="Flow Z13"), dict(outbound(1), name="Laptop", sha256="cd" * 32)
URL = "/ui/api/accounts"
WEB, SPARE, CODER = (BROWSER, DEFAULT), (BROWSER, ID_A), (CODE, DEFAULT)
Z13, Z13_SPARE, Z13_CODE = (store.member_id(FLOW["id"], *account) for account in (WEB, SPARE, CODER))
LAP = store.member_id(LAPTOP["id"], *WEB)
ONE, TWO = browser_account(ID_A, "one", 9301), browser_account(ID_B, "two", 9302)
HERE = {"device", "actions", "id", "label", "default", "enabled", "group", "limits", "signin", "deletable"}
LATER = 2_000_000_000.0


def granted(account=WEB, **about) -> wire.NodeAccount:
    kind, name = account
    return wire.NodeAccount(name, kind, {ID_A: "Work"}.get(name, name), **{"use": True, "manage": account != CODER, "signed_in": True} | about)


class Computer:
    """Another one: what it says of the accounts it lets this one use."""

    def __init__(self, *rows: wire.NodeAccount) -> None:
        self.rows, self.state, self.asked, self.sent, self.fails = list(rows), "online", 0, [], None

    def answer(self, body: dict) -> dict:
        node = body["node"]
        if node["op"] == "manage":
            self.sent.append((node["action"], node["kind"], node["account"]))
            return wire.manage_reply(wire.SignInState("waiting")) if self.fails is None else wire.error_reply(self.fails)
        self.asked += 1
        if self.state == "offline":
            raise wire.NodeUnavailable("it cannot be reached")
        return wire.status_reply("SAYS ITS OWN NAME", self.rows, now=time.time(), **{
            right: letter * 32 for right, letter in (("use", "a"), ("manage", "b")) if any(getattr(row, right) for row in self.rows)})


@pytest.fixture
async def desk(monkeypatch):
    config_dir().mkdir(parents=True, exist_ok=True)
    pair_store.mutate(lambda data: data.update(BIND, outbound=[FLOW, LAPTOP]))
    computers = {FLOW["id"]: Computer(granted(), granted(SPARE), granted(CODER)), LAPTOP["id"]: Computer(granted())}

    async def answer(pair, body, seconds):
        return computers[pair.device].answer(body)

    left = []

    async def leave(app, device):
        left.append(device)

    monkeypatch.setattr(client, "_json", answer)
    monkeypatch.setattr(client, "FRESH_SECONDS", 0.0)
    monkeypatch.setattr(client, "SILENT_SECONDS", 0.0)
    monkeypatch.setattr(link_api, "leave", leave)
    set_settings(Settings(update_check=False))
    backend = QwenClient(FakeQwen())
    app = create_app(backend_factory=lambda: backend)
    async with local(app) as http:
        token = (await http.get("/ui/api/session")).json()["token"]
        safe = {"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"}

        async def call(method: str = "GET", path: str = "", body=None, *, code: int = 200, there=None):
            reply = await (there or http).request(method, URL + path, json=body, headers=safe)
            assert reply.status_code == code, reply.text
            assert not any(secret in reply.text for row in (FLOW, LAPTOP) for secret in (row["token"], row["endpoint"], row["sha256"]))
            return reply.json() if code == 200 else reply.json()["error"]

        async def joined(*named, device=FLOW, **more):
            return await accounts_api.joined(app, device["id"], list(named), **more)

        yield SimpleNamespace(app=app, http=http, safe=safe, call=call, joined=joined, flow=computers[FLOW["id"]],
                              laptop=computers[LAPTOP["id"]], left=left)
    await client.close()


def member(account=WEB, *, device=FLOW, group=None, position=None) -> dict:
    return {"device": device["id"], "kind": account[0], "account": account[1], "group": group, "position": position}


def saved(*rows: dict, main: str | None = "self") -> None:
    """As an older version left it."""
    store.set_members(rows)
    store.set_main(main)


def row_of(body: dict, account_id: str) -> dict:
    return next(row for kind in (BROWSER, CODE) for row in body[kind] if row["id"] == account_id)


def far(body: dict) -> dict[str, dict]:
    return {row["id"]: row for kind in (BROWSER, CODE) for row in body[kind] if row["device"]}


def used() -> set[tuple[str, str]]:
    """Which account of another computer gets what: (a project, or "*" for the other requests; its id). As the requests see it now."""
    known = accounts.load()
    return reach(known, lambda group, kind: [m.id for m in members.members(known, group, kind) if m.remote])


def used_by_older() -> set[tuple[str, str]]:
    """The same for a version that does not know nodes-page.json."""
    known, config = accounts.load(), store.config()
    return reach(known, lambda group, kind: [m.id for m in config.members if config.routes and m.kind == kind and (m.group or "") == group.name])


def reach(known: Accounts, of) -> set[tuple[str, str]]:
    found = set()
    for group in known.groups:
        for project in (*group.projects, *(["*"] if group.other_projects else [])):
            found |= {(project, i) for kind in (BROWSER, CODE) for i in of(group, kind)}
    if known.rest is None:
        found |= {("*", i) for kind in (BROWSER, CODE) for i in of(members._MADE, kind)}
    return found


# -- rows ------------------------------------------------------------------------------------------------------


async def test_an_account_of_another_computer_is_a_row_like_the_others(desk):
    desk.flow.rows = [granted(limits=(wire.Limit("chat", None, 1_700_000_000.0, LATER), wire.Limit("model", STRONG, None, LATER)), captcha=True,
                              running=True, models=(wire.Model(STRONG, 1000, 10),), estimate=(wire.Estimate(STRONG, (20, 30), False, "low"),),
                              signin=wire.SignInState("waiting")),
                      granted(CODER, weekly_left_pct=41.0, limits=(wire.Limit("reserve", None, None, LATER),))]
    assert await desk.joined(WEB, CODER) == [Z13, Z13_CODE]
    body = await desk.call()
    web, code = row_of(body, Z13), row_of(body, Z13_CODE)
    assert web["device"].pop("seen").endswith("Z")
    assert web["device"] == {"id": FLOW["id"], "name": "Flow Z13", "state": "online", "number": None, "note": None}
    assert web.keys() == HERE | {"running", "signed_in", "login_problem", "chats", "models", "estimate"}
    assert code.keys() == HERE | {"logged_in", "verified", "linked_browser", "weekly_left_pct"}
    assert (web["label"], web["enabled"], web["group"], web["default"], web["running"], web["signed_in"], web["deletable"], web["chats"]) == (
        "Flow Z13", True, "main", False, True, True, False, 0)
    assert [(r["kind"], r["model"], r["until"] is None) for r in web["limits"]] == [
        ("chat", None, False), ("model", STRONG, False), ("captcha", None, True)]
    assert web["limits"][0]["since"] == "2023-11-14T22:13:20Z" and web["limits"][2]["since"]
    assert web["models"] == [{"id": STRONG, "context": 1000, "output": 10}]
    assert web["estimate"] == [{"model": STRONG, "used_pct": [20, 30], "at_least": False, "confidence": "low"}]
    assert web["signin"] == {"state": "waiting", "reason": None, **dict.fromkeys(("message", "since", "until", "url", "code"))}
    assert web["actions"] == ["toggle", "rename", "remove", "signin", "signin_cancel"]
    assert (code["label"], code["logged_in"], code["weekly_left_pct"], code["linked_browser"], code["verified"]) == (
        "Flow Z13 (Qwen Code)", True, 41.0, None, None)
    assert code["actions"] == ["toggle", "rename", "remove"] and code["limits"][0]["kind"] == "reserve"
    assert body["groups"] == [{"name": "main", "browser": [DEFAULT, Z13], "code": [DEFAULT, Z13_CODE], "projects": [], "other_projects": True}]
    assert body["configured"] is True and body["error"] is None and "loose" not in body and "devices_error" not in body
    [guess] = [row for row in (await desk.http.get("/ui/api/usage/estimate")).json()["rows"] if row["account"] == Z13]
    assert (guess["model"], guess["used_pct"], guess["sends"]) == (STRONG, [20, 30], None) and "Counted on Flow Z13" in guess["reason"]


async def test_the_rows_of_this_computer_say_what_their_buttons_are(desk):
    configure(ONE, browser_account(ID_B, "two", 9302, enabled=False), code_account(CODE_A, "coder", None))
    body = await desk.call()
    assert {(kind, row["id"]): row["actions"] for kind in (BROWSER, CODE) for row in body[kind]} == {
        WEB: ["signin"], CODER: ["signin"], SPARE: ["toggle", "rename", "remove", "signin", "code_add"],
        (BROWSER, ID_B): ["toggle", "rename", "remove", "signin"], (CODE, CODE_A): ["toggle", "rename", "remove", "signin"]}
    assert far(body) == {} and "loose" not in body
    configure(ONE, code_account(CODE_A, "coder", ID_A))
    assert "code_add" not in row_of(await desk.call(), ID_A)["actions"]


async def test_names_of_several_accounts_of_one_computer(desk):
    await desk.joined(SPARE)
    assert row_of(await desk.call(), Z13_SPARE)["label"] == "Flow Z13"
    await desk.joined(WEB, CODER)
    assert {i: row["label"] for i, row in far(await desk.call()).items()} == {
        Z13: "Flow Z13", Z13_SPARE: "Flow Z13 · Work", Z13_CODE: "Flow Z13 (Qwen Code)"}
    desk.flow.state = "offline"
    client.clear()                                                             # Neura was started again: the names are still known
    assert far(await desk.call())[Z13_SPARE]["label"] == "Flow Z13 · Work"


@pytest.mark.parametrize(("what", "state", "note", "asks"), [
    ("offline", "offline", None, False), ("taken away", "not_granted", None, True), ("only managed", "not_granted", None, True),
    ("another one is there", "not_granted", None, True), ("not paired", "unpaired", None, True), ("off there", "online", "switched off on Flow Z13", False),
    ("unknown there", "online", "cannot say what state", False), ("older", "unsupported", None, False), ("nonsense", "offline", "Update Neura", False)])
async def test_why_an_account_there_cannot_be_used(desk, monkeypatch, what, state, note, asks):
    await desk.joined(WEB)
    if what == "offline":
        desk.flow.state = "offline"
    elif what == "not paired":
        pair_store.mutate(lambda data: data.update(outbound=[LAPTOP]))
    elif what in ("older", "nonsense"):
        monkeypatch.setattr(desk.flow, "answer", lambda body: wire.version_reply() if what == "older" else {"v": 1, "x": 1})
    else:
        desk.flow.rows = {"taken away": [], "only managed": [granted(use=False)], "another one is there": [granted(SPARE)],
                          "off there": [granted(enabled=False)], "unknown there": [granted(enabled=None)]}[what]
    row = row_of(await desk.call(), Z13)
    assert (row["device"]["state"], row["device"]["name"], row["enabled"]) == (state, "Flow Z13", True)
    assert row["device"]["note"] is None if note is None else note in row["device"]["note"]
    assert ("ask_again" in row["actions"]) is asks and "remove" in row["actions"] and ("signin" in row["actions"]) is (state == "online")


async def test_a_computer_that_sleeps_does_not_hold_up_the_page(desk, monkeypatch):
    await desk.joined(WEB)
    await desk.call()
    monkeypatch.setattr(device_rows, "LOOK_SECONDS", 0.05)
    slow = asyncio.Event()

    async def hangs(pair, body, seconds):
        await slow.wait()
        raise wire.NodeUnavailable("gone")

    monkeypatch.setattr(client, "_json", hangs)
    try:
        assert row_of(await asyncio.wait_for(desk.call(), 20), Z13)["device"]["state"] == "online"           # as it was known
    finally:
        slow.set()


async def test_a_link_that_waits_and_a_kind_that_is_missing(desk):
    await desk.joined(WEB)
    page.put_links(page.Link("l-" + "1" * 12, BROWSER, "Laptop", "waiting", "10.0.0.9:47873", "cd" * 32, number="482915"),
                   page.Link("l-" + "2" * 12, CODE, "Flow Z13", "missing", device=FLOW["id"], note="Not logged in on Flow Z13."),
                   page.Link("l-" + "3" * 12, BROWSER, "Old", "denied"), page.Link("l-" + "4" * 12, BROWSER, "New", "confirm", number="111111"))
    body = await desk.call()
    waiting, missing, denied, confirm = (row_of(body, f"l-{n * 12}") for n in "1234")
    assert waiting["device"] == {"id": waiting["id"], "name": "Laptop", "state": "waiting", "seen": None, "number": "482915", "note": None}
    assert [row["actions"] for row in (waiting, missing, denied, confirm)] == [["cancel"], ["remove"], ["ask_again", "remove"], ["confirm", "cancel"]]
    assert waiting in body["browser"] and missing in body["code"] and missing["device"]["id"] == FLOW["id"] and missing["device"]["note"]
    assert (waiting["signed_in"], waiting["limits"], waiting["group"], missing["logged_in"]) == (None, [], None, None)
    assert "10.0.0.9" not in json.dumps(body) and "cdcd" not in json.dumps(body)
    assert not any("l-" in i for group in body["groups"] for kind in (BROWSER, CODE) for i in group[kind])
    health = (await desk.http.get("/health")).json()["accounts"]
    assert [row["id"] for row in health["browser"]] == [Z13] and health["code"] == []


async def test_who_else_sees_them(desk):
    await desk.joined(WEB)
    async with local(desk.app, client=("192.168.1.9", 5)) as stranger:
        body = (await stranger.get(URL)).json()
        assert "node-" not in json.dumps(body) and [row["actions"] for row in body["browser"]] == [[]]
        assert "accounts" not in (await stranger.get("/health")).json()
        assert "node-" not in (await stranger.get("/ui/api/usage/estimate")).text


@asynccontextmanager
async def phone(desk, monkeypatch):
    """The dashboard over WireGuard, as the person's phone has it."""
    from qwen_proxy.server import app as app_module

    monkeypatch.setattr(app_module, "_trusted_caller", lambda request, *, reads=False: True)
    async with local(desk.app, client=("10.77.0.9", 5)) as http:
        yield http


async def test_a_phone_looks_and_changes_nothing_of_them(desk, monkeypatch):
    configure(ONE, groups=(Group("office", (DEFAULT, ID_A), (DEFAULT,), ("app",)),))
    await desk.joined(WEB)
    before = store.config(), page.read(), accounts.load()
    group = {"browser": [DEFAULT, ID_A, Z13], "code": [DEFAULT], "projects": ["app"], "other_projects": False}
    async with phone(desk, monkeypatch) as there:
        body = await desk.call(there=there)
        assert far(body)[Z13]["actions"] == [] and far(body)[Z13]["label"] == "Flow Z13" and row_of(body, ID_A)["actions"]
        for method, path, asked in (
                ("PATCH", f"/{Z13}", {"enabled": False}), ("DELETE", f"/{Z13}", {}), ("POST", f"/{Z13}/login", None), ("POST", f"/{Z13}/login/cancel", None),
                ("PUT", "/groups/office", {**group, "browser": [DEFAULT, ID_A]}), ("PUT", "/groups/new", {**group, "browser": [Z13], "code": [], "projects": []}),
                ("DELETE", "/groups/office", None), ("PUT", "/loose", {"browser": [DEFAULT], "code": [DEFAULT]})):
            assert (await desk.call(method, path, asked, code=403, there=there))["code"] == "account_forbidden", path
        assert (store.config(), page.read(), accounts.load()) == before and desk.flow.sent == []
        body = await desk.call("PUT", "/groups/office", {**group, "browser": [ID_A, DEFAULT, Z13]}, there=there)      # the order, as before
        assert body["groups"][0]["browser"] == [ID_A, DEFAULT, Z13]


# -- joining, on and off, a name, and away ----------------------------------------------------------------------------


async def test_it_joins_last_where_a_spare_of_this_computer_would(desk):
    configure(ONE, TWO, groups=(Group("office", (ID_A,), (), ("app",)), Group("rest", (DEFAULT, ID_B), (DEFAULT,), other_projects=True)))
    await desk.joined(WEB, CODER)
    body = await desk.call()
    assert body["groups"][1] == {"name": "rest", "browser": [DEFAULT, ID_B, Z13], "code": [DEFAULT, Z13_CODE], "projects": [], "other_projects": True}
    assert body["groups"][0]["browser"] == [ID_A] and store.config().main == "self"
    assert used() == used_by_older() == {("*", Z13), ("*", Z13_CODE)}
    configure(ONE, TWO, groups=(Group("office", (ID_A,), (), ("app",)), Group("others", (ID_B,), other_projects=True)))
    store.set_members([])
    await desk.joined(WEB)
    assert (await desk.call())["groups"][1]["browser"] == [ID_B, Z13]


async def test_nothing_comes_back_by_itself_after_remove(desk):
    await desk.joined(WEB, SPARE)
    page.put_links(page.Link("l-" + "2" * 12, CODE, "Flow Z13", "missing", device=FLOW["id"]))
    body = await desk.call("DELETE", f"/{Z13}", {})
    assert set(far(body)) == {Z13_SPARE, "l-" + "2" * 12} and desk.left == [] and used() == used_by_older() == {("*", Z13_SPARE)}
    page._seen = None                                                         # after a restart
    assert await desk.joined(WEB, SPARE, CODER, asked=False) == [Z13_SPARE, Z13_CODE] and Z13 not in far(await desk.call())
    await desk.call("DELETE", f"/{Z13_CODE}", {})
    body = await desk.call("DELETE", f"/{Z13_SPARE}", {})
    assert far(body) == {} and desk.left == [FLOW["id"]] and body["groups"] == [] and page.links() == () and used() == set()
    assert (await desk.call("DELETE", f"/{Z13}", {}, code=400))["code"] == "unknown_account"
    assert await desk.joined(WEB) == [Z13] and Z13 in far(await desk.call())                       # the person chose Link again


async def test_remove_deletes_nothing_there(desk):
    await desk.joined(WEB)
    await desk.call("DELETE", f"/{Z13}", {"delete_profile": True}, code=400)
    assert Z13 in far(await desk.call()) and desk.left == []


async def test_off_is_only_here_and_survives_a_restart(desk):
    configure(ONE, groups=(Group("office", (DEFAULT, ID_A), (DEFAULT,), other_projects=True),))
    await desk.joined(WEB, SPARE)
    await desk.call("PUT", "/groups/office", {"browser": [DEFAULT, Z13, Z13_SPARE, ID_A], "code": [DEFAULT], "projects": [], "other_projects": True})
    row = row_of(await desk.call("PATCH", f"/{Z13}", {"enabled": False}), Z13)
    assert row["enabled"] is False and row["group"] == "office" and "signin" not in row["actions"]
    assert desk.flow.sent == [] and [m.id for m in store.config().members] == [Z13_SPARE]              # an older version sends nothing either
    assert used() == used_by_older() == {("*", Z13_SPARE)}
    page._seen = members._read = None
    body = await desk.call()
    assert body["groups"][0]["browser"] == [DEFAULT, Z13, Z13_SPARE, ID_A] and far(body)[Z13]["enabled"] is False
    known = accounts.load()
    assert [m.id for m in members.members(known, known.groups[0], BROWSER)] == [DEFAULT, Z13_SPARE, ID_A]
    await desk.call("PATCH", f"/{Z13}", {"enabled": True})
    assert [m.id for m in members.members(known, known.groups[0], BROWSER)] == [DEFAULT, Z13, Z13_SPARE, ID_A] and page.read().kept == ()


async def test_another_name_is_only_here_and_belongs_to_one_account(desk):
    configure(ONE)
    await desk.joined(WEB, SPARE)
    assert row_of(await desk.call("PATCH", f"/{Z13}", {"label": " Big one "}), Z13)["label"] == "Big one"
    for label in ("ONE", "default", "Flow Z13 (Qwen Code)", "me@home", "", "x" * 41, Z13_SPARE, ID_B):
        error = await desk.call("PATCH", f"/{Z13_SPARE}", {"label": label}, code=400)
        assert "label" in error["fields"]
    assert (await desk.call("PATCH", f"/{Z13_SPARE}", {"label": "big ONE"}, code=400))["fields"]["label"] == "Another account already has this name."
    assert (await desk.call("PATCH", f"/{ID_A}", {"label": "Big One"}, code=400))["fields"]["label"] == "Another account already has this name."
    assert (await desk.call("POST", "", {"kind": "code", "label": "big one"}, code=400))["fields"]["label"] == "Another account already has this name."
    await desk.call("PATCH", f"/{Z13}", {"label": "Big one"})                                   # its own
    assert desk.flow.sent == [] and not [a for a in accounts.load() if a.kind == CODE]
    await desk.call("DELETE", f"/{Z13}", {})
    await desk.call("PATCH", f"/{ID_A}", {"label": "Big one"})                                 # free again


async def test_out_of_every_group_and_back(desk):
    await desk.joined(WEB)
    row = row_of(await desk.call("PATCH", f"/{Z13}", {"take_over": False}), Z13)
    assert (row["enabled"], row["group"]) == (True, None) and used() == used_by_older() == set()
    body = await desk.call("PATCH", f"/{Z13}", {"take_over": True})
    assert row_of(body, Z13)["group"] == "main" and used() == {("*", Z13)}


async def test_what_a_change_may_not_be(desk):
    await desk.joined(WEB)
    before = store.config(), page.read()
    for body in ({}, {"enabled": 1}, {"port": 1}, {"label": 5}):
        await desk.call("PATCH", f"/{Z13}", body, code=400)
    assert (await desk.call("PATCH", "/node-000000000000", {"enabled": True}, code=400))["code"] == "unknown_account"
    group = {"browser": [DEFAULT, "node-000000000000"], "code": [], "projects": [], "other_projects": False}
    assert (await desk.call("PUT", "/groups/x", group, code=400))["code"] == "unknown_account"
    assert (await desk.call("PUT", "/groups/x", {**group, "browser": [], "code": [Z13]}, code=400))["code"] == "unknown_account"
    await desk.call("PUT", "/groups/x@y", {**group, "browser": [Z13]}, code=400)
    await desk.call("PUT", "/groups/x", {**group, "browser": [Z13], "projects": ["a/b"]}, code=400)
    with accounts.changing():
        pass
    assert (store.config(), page.read()) == before


async def test_a_sign_in_runs_on_its_own_computer(desk):
    await desk.joined(WEB)
    await desk.call("POST", f"/{Z13}/login")
    await desk.call("POST", f"/{Z13}/login/cancel")
    assert desk.flow.sent == [("signin", *WEB), ("cancel_signin", *WEB)]
    for fails, status, code in ((wire.NodeRevoked("SECRET"), 403, "not_granted"), (wire.NodeUnavailable("SECRET"), 503, "offline"),
                                (wire.NodeBusy("it is busy"), 409, "node")):
        desk.flow.fails = fails
        error = await desk.call("POST", f"/{Z13}/login", code=status)
        assert error["code"] == code and "SECRET" not in error["message"]
    sent = len(desk.flow.sent)
    await desk.call("PATCH", f"/{Z13}", {"enabled": False})
    assert (await desk.call("POST", f"/{Z13}/login", code=409))["code"] == "account_conflict" and len(desk.flow.sent) == sent


# -- groups with both kinds --------------------------------------------------------------------------------------------


async def test_a_group_holds_both_in_one_order(desk):
    configure(ONE, TWO)
    await desk.joined(WEB, SPARE)
    await desk.joined(WEB, device=LAPTOP)
    order = [LAP, ID_B, Z13, ID_A]
    body = await desk.call("PUT", "/groups/office", {"browser": order, "code": [], "projects": ["app"], "other_projects": False})
    office = next(g for g in body["groups"] if g["name"] == "office")
    assert office["browser"] == order and accounts.load().group("office").browser == (ID_B, ID_A)
    known = accounts.load()
    assert [m.id for m in members.members(known, known.group("office"), BROWSER)] == order
    assert next(g for g in body["groups"] if g["name"] == "main")["browser"] == [DEFAULT, Z13_SPARE]
    assert used() == used_by_older() == {("app", LAP), ("app", Z13), ("*", Z13_SPARE)}
    # The same group in another case, one of them switched off, the other first.
    await desk.call("PATCH", f"/{LAP}", {"enabled": False})
    body = await desk.call("PUT", "/groups/OFFICE", {"browser": [Z13, LAP, ID_A, ID_B], "code": [], "projects": ["app"], "other_projects": False})
    assert next(g for g in body["groups"] if g["name"] == "office")["browser"] == [Z13, LAP, ID_A, ID_B]
    assert [m.id for m in members.members(accounts.load(), accounts.load().group("office"), BROWSER)] == [Z13, ID_A, ID_B]
    # What is left out is in no group, and gets nothing.
    body = await desk.call("PUT", "/groups/office", {"browser": [ID_A], "code": [], "projects": ["app"], "other_projects": False})
    assert far(body)[Z13]["group"] is None and far(body)[LAP]["group"] is None and used() == used_by_older() == {("*", Z13_SPARE)}


async def test_changes_of_this_computers_accounts_keep_the_others_in_their_place(desk, capsys):
    configure(ONE, TWO, groups=(Group("office", (DEFAULT, ID_A, ID_B), (DEFAULT,), other_projects=True),))
    await desk.joined(WEB, SPARE)
    await desk.call("PUT", "/groups/office", {"browser": [DEFAULT, ID_A, Z13, ID_B, Z13_SPARE], "code": [DEFAULT], "projects": [], "other_projects": True})
    await desk.call("PATCH", f"/{Z13_SPARE}", {"enabled": False})
    body = await desk.call("PATCH", f"/{ID_A}", {"take_over": False})
    assert body["groups"][0]["browser"] == [DEFAULT, Z13, ID_B, Z13_SPARE]
    body = await desk.call("PATCH", f"/{ID_A}", {"take_over": True})
    assert body["groups"][0]["browser"] == [DEFAULT, Z13, ID_B, Z13_SPARE, ID_A]
    settings = Settings(update_check=False)
    assert await asyncio.to_thread(cli.main, ["accounts", "group", "use", "office", "two", "default"]) == 0           # which knows nothing of them
    set_settings(settings)
    assert (await desk.call())["groups"][0]["browser"] == [ID_B, Z13_SPARE, DEFAULT, Z13]                  # each behind the one it was behind
    for account in (ID_A, ID_B):
        body = await desk.call("DELETE", f"/{account}", {})
    assert body["groups"][0]["browser"] == [Z13_SPARE, DEFAULT, Z13] and used() == {("*", Z13)}          # the group stays for them


async def test_a_group_that_is_deleted_leaves_them_to_the_home_group(desk):
    configure(ONE, groups=(Group("main", (DEFAULT,), (DEFAULT,), other_projects=True), Group("office", (ID_A,), (), ("app",))))
    await desk.joined(WEB, SPARE)
    await desk.call("PUT", "/groups/office", {"browser": [Z13, ID_A, Z13_SPARE], "code": [], "projects": ["app"], "other_projects": False})
    await desk.call("PATCH", f"/{Z13_SPARE}", {"enabled": False})
    body = await desk.call("DELETE", "/groups/office")
    assert body["groups"][0]["browser"] == [DEFAULT, Z13, Z13_SPARE] and "in group main now" in body["notice"]
    assert far(body)[Z13_SPARE]["enabled"] is False and used() == used_by_older() == {("*", Z13)}
    body = await desk.call("DELETE", "/groups/main")                          # the last one: nothing makes it again at once
    assert body["groups"] == [] and "nothing goes there" in body["notice"] and used() == used_by_older() == set()


async def test_the_order_of_requests_in_no_group(desk):
    saved(member(), member(SPARE, position=0), member(CODER))
    body = await desk.call()
    assert body["loose"] == {"browser": [Z13_SPARE, DEFAULT, Z13], "code": [DEFAULT, Z13_CODE]} and body["groups"] == []
    wanted = {"browser": [Z13, DEFAULT, Z13_SPARE], "code": [Z13_CODE, DEFAULT]}
    assert (await desk.call("PUT", "/loose", wanted))["loose"] == wanted
    assert [m.id for m in members.members(Accounts(), members._MADE, BROWSER)] == wanted["browser"]
    for change, status, code in (({"browser": [Z13, DEFAULT]}, 409, "account_conflict"), ({"browser": [*wanted["browser"], ID_A]}, 409, "account_conflict"),
                                 ({"browser": [*wanted["browser"], LAP]}, 400, "unknown_account"), ({"code": "x"}, 400, "invalid_request"),
                                 ({"x": []}, 400, "invalid_request")):
        assert (await desk.call("PUT", "/loose", {**wanted, **change}, code=status))["code"] == code
    assert (await desk.call())["loose"] == wanted
    await desk.call("PATCH", f"/{Z13}", {"enabled": False})
    assert (await desk.call())["loose"] == wanted and used() == used_by_older() == {("*", Z13_SPARE), ("*", Z13_CODE)}


@pytest.mark.parametrize("how", ["a link", "an account here"])
async def test_a_further_spare_takes_no_requests_from_those_in_no_group(desk, how):
    """A new group "main" would take every request that is in none, and the account that had them would get nothing."""
    saved(member(), member(SPARE, position=0))
    if how == "a link":
        assert await desk.joined(WEB, device=LAPTOP) == [LAP]
        assert (await desk.call())["loose"]["browser"] == [Z13_SPARE, DEFAULT, Z13, LAP] and used() == {("*", i) for i in (Z13, Z13_SPARE, LAP)}
        return
    configure(ONE)
    body = await desk.call("PATCH", f"/{ID_A}", {"take_over": True})
    assert body["groups"][0]["browser"] == [Z13_SPARE, DEFAULT, Z13, ID_A] and "loose" not in body and used() == {("*", Z13), ("*", Z13_SPARE)}


# -- what an older version left -------------------------------------------------------------------------------------------


async def test_what_was_in_use_stays_in_use_and_nothing_is_written_to_look(desk):
    configure(ONE, groups=(Group("office", (DEFAULT, ID_A), (DEFAULT,), ("app",)),))
    saved(member(group="office", position=1), member(CODER), member(device=LAPTOP, group="gone"))
    folder = config_dir() / "local-pairing"
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    body = await desk.call()
    await desk.http.get("/health")
    assert body["groups"][0]["browser"] == [DEFAULT, Z13, ID_A] and body["loose"] == {"browser": [DEFAULT], "code": [DEFAULT, Z13_CODE]}
    rows = far(body)
    assert {i: (row["enabled"], row["group"]) for i, row in rows.items()} == {Z13: (True, "office"), Z13_CODE: (True, None), LAP: (True, None)}
    assert "gone does not exist" in rows[LAP]["device"]["note"]
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before and used() == {("app", Z13), ("*", Z13_CODE)}
    assert row_of(await desk.call("PATCH", f"/{LAP}", {"enabled": True}), LAP)["group"] == "office"


@pytest.mark.parametrize("main", [None, LAPTOP["id"]])
async def test_what_was_saved_but_not_used_is_shown_off_and_starts_only_when_asked(desk, main):
    """ "main" was nobody or another computer. The first link makes this one the main, which alone would start all of them."""
    saved(member(), member(CODER), main=main)
    body = await desk.call()
    assert {i: row["enabled"] for i, row in far(body).items()} == {Z13: False, Z13_CODE: False} and used() == set()
    assert await desk.joined(WEB, device=LAPTOP) == [LAP]
    assert store.config().main == "self" and {i: row["enabled"] for i, row in far(await desk.call()).items()} == {Z13: False, Z13_CODE: False, LAP: True}
    assert used() == used_by_older() == {("*", LAP)}
    await desk.call("PATCH", f"/{Z13}", {"enabled": True})
    assert {row for _, row in used()} == {LAP, Z13} and not far(await desk.call())[Z13_CODE]["enabled"]


async def test_switching_one_on_is_enough_to_make_this_computer_the_main(desk):
    saved(member(), member(CODER), main=None)
    await desk.call("PATCH", f"/{Z13}", {"label": "Big one"})
    assert store.config().main is None and len(store.config().members) == 2 and used() == set()                   # a name starts nothing
    await desk.call("PATCH", f"/{Z13_CODE}", {"enabled": True})
    assert store.config().main == "self" and used() == used_by_older() == {("*", Z13_CODE)}


async def test_linking_the_computer_again_switches_its_saved_accounts_on(desk):
    saved(member(), main=None)
    assert await desk.joined(WEB) == [Z13] and used() == {("*", Z13)}


async def test_a_permission_that_was_not_used_stays_unused(desk):
    saved()
    body = await desk.call()
    assert far(body) == {} and used() == set() and desk.flow.asked == 0


async def test_only_a_look_at_a_text_chat_share_makes_no_account(desk):
    share = {"account": DEFAULT, "identity": "1" * 64, "grant": "e" * 32}
    from test_neura_pair_store import inbound

    pair_store.mutate(lambda data: data.update(inbound=[{**inbound(), "qwen": share}]))
    assert far(await desk.call()) == {} and store.config() == store.NodesConfig() and store.grants(inbound()["id"]) is None


async def test_a_new_pairing_with_the_same_computer_takes_the_old_card_away(desk):
    await desk.joined(WEB)
    await desk.call("PATCH", f"/{Z13}", {"label": "Big one"})
    again = {**FLOW, "id": "d-" + "9" * 32}
    pair_store.mutate(lambda data: data.update(outbound=[again]))
    [new] = await desk.joined(WEB, device=again)
    assert {row.id for row in store.config().members} == {new} and page.read().aliases == {new: "Big one"}


SECRET = Group("secret", (DEFAULT,), (DEFAULT,), ("Secret",))
AGAIN = {**FLOW, "id": "d-" + "9" * 32}
NEW = store.member_id(AGAIN["id"], *WEB)


def paired(*rows) -> None:
    pair_store.mutate(lambda data: data.update(outbound=list(rows)))


async def test_the_persons_group_stays_when_the_account_of_another_computer_goes(desk):
    configure(groups=(SECRET,))
    await desk.joined(WEB)
    assert used() == {("Secret", Z13)}
    body = await desk.call("DELETE", f"/{Z13}", {})
    assert accounts.load().groups == (SECRET,) and body["groups"][0]["projects"] == ["Secret"] and "notice" not in body
    await desk.joined(WEB)
    assert used() == used_by_older() == {("Secret", Z13)} and [g.name for g in accounts.load().groups] == ["secret"]


@pytest.mark.parametrize("group", [Group("main", (DEFAULT,), (DEFAULT,), ("Secret",), True), Group("mine", (DEFAULT,), (DEFAULT,), other_projects=True),
                                   Group("main", (DEFAULT,), (), other_projects=True)])
async def test_only_the_group_that_a_link_made_goes_with_its_last_account(desk, group):
    await desk.joined(WEB)
    assert (await desk.call("DELETE", f"/{Z13}", {}))["groups"] == []
    configure(groups=(group,))
    await desk.joined(WEB)
    await desk.call("DELETE", f"/{Z13}", {})
    assert accounts.load().groups == (group,)


async def test_removing_one_gives_no_requests_to_another_that_waits_in_no_group(desk):
    configure(groups=(MAIN,))
    saved(member(group="main"), member(device=LAPTOP))
    assert used() == {("*", Z13)}
    await desk.call("DELETE", f"/{Z13}", {})
    assert used() == used_by_older() == set() and accounts.load().groups == (MAIN,)


@pytest.mark.parametrize("on", [True, False])
async def test_a_computer_that_is_paired_anew_has_its_place_again(desk, on):
    configure(ONE, groups=(MAIN, Group("secret", (ID_A,), (), ("Secret",))))
    await desk.joined(WEB, CODER)
    await desk.call("PUT", "/groups/secret", {"browser": [Z13, ID_A], "code": [Z13_CODE], "projects": ["Secret"], "other_projects": False})
    await desk.call("PATCH", f"/{Z13}", {"label": "Big one"})
    await desk.call("PATCH", f"/{Z13}", {"enabled": on})
    known = accounts.load()
    paired(AGAIN, LAPTOP)
    assert await desk.joined(WEB, device=AGAIN, asked=on) == [NEW]
    body = await desk.call()
    secret = body["groups"][1]
    coder = store.member_id(AGAIN["id"], *CODER)                              # not given now, and still in its place
    assert (secret["browser"], secret["code"], secret["projects"]) == ([NEW, ID_A], [coder], ["Secret"]) and accounts.load() == known
    assert set(far(body)) == {NEW, coder} and far(body)[NEW]["label"] == "Big one" and far(body)[NEW]["enabled"] is on
    assert used() == used_by_older() == {("Secret", coder)} | ({("Secret", NEW)} if on else set())
    assert FLOW["id"] not in page.read().pins and page.read().pins[AGAIN["id"]] == AGAIN["sha256"]


async def test_another_computer_of_the_same_name_gets_nothing_that_was_the_first_ones(desk):
    configure(ONE, groups=(MAIN, Group("secret", (ID_A,), (), ("Secret",))))
    await desk.joined(WEB)
    await desk.call("PUT", "/groups/secret", {"browser": [Z13, ID_A], "code": [], "projects": ["Secret"], "other_projects": False})
    paired({**AGAIN, "sha256": "ef" * 32}, LAPTOP)
    await desk.joined(WEB, device=AGAIN)
    body = await desk.call()
    assert used() == {("Secret", Z13), ("*", NEW)}                            # the old one is not paired, so nothing goes there
    assert {i: row["label"] for i, row in far(body).items()} == {Z13: "Flow Z13", NEW: "Flow Z13 (2)"} and far(body)[Z13]["device"]["state"] == "unpaired"


async def test_ask_again_keeps_the_place(desk):
    configure(ONE, groups=(MAIN, Group("secret", (ID_A,), (), ("Secret",))))
    await desk.joined(WEB)
    await desk.call("PUT", "/groups/secret", {"browser": [Z13, ID_A], "code": [], "projects": ["Secret"], "other_projects": False})
    before = accounts.load(), used()
    desk.flow.rows = []
    await desk.call()
    desk.flow.rows = [granted()]
    await desk.joined(WEB)
    assert (accounts.load(), used()) == before and (await desk.call())["groups"][1]["browser"] == [Z13, ID_A]


@pytest.mark.parametrize("how", ["removed", "off", "out of every group", "moved to another group"])
async def test_a_group_that_lost_its_only_account_says_what_that_means(desk, how):
    configure(groups=(MAIN, Group("secret", (), (), ("Secret",))))
    await desk.joined(WEB)
    group = {"browser": [Z13], "code": [], "projects": ["Secret"], "other_projects": False}
    assert "no browser account" not in (await desk.call("PUT", "/groups/secret", group)).get("notice", "")          # it has one
    call = {"removed": ("DELETE", f"/{Z13}", {}), "off": ("PATCH", f"/{Z13}", {"enabled": False}),
            "out of every group": ("PATCH", f"/{Z13}", {"take_over": False}),
            "moved to another group": ("PUT", "/groups/main", {"browser": [DEFAULT, Z13], "code": [DEFAULT], "projects": [], "other_projects": True})}[how]
    body = await desk.call(*call)
    assert body["notice"] == "Group secret has no account that is on for the web chat now, so its projects get no answer there."
    assert accounts.load().group("secret").projects == ("Secret",) and not [row for row in used() if row[0] == "Secret"]


async def test_two_computers_of_one_name_have_two_names_here(desk):
    paired(FLOW, {**LAPTOP, "name": "Flow Z13"})
    await desk.joined(WEB, CODER)
    await desk.joined(WEB, device=LAPTOP)
    labels = {Z13: "Flow Z13", Z13_CODE: "Flow Z13 (Qwen Code)", LAP: "Flow Z13 (2)"}
    body = await desk.call()
    assert {i: row["label"] for i, row in far(body).items()} == labels and {row["device"]["name"] for row in far(body).values()} == {"Flow Z13"}
    health = (await desk.http.get("/health")).json()["accounts"]
    assert {row["id"]: row["label"] for kind in (BROWSER, CODE) for row in health[kind]} == labels
    paired({**LAPTOP, "name": "Flow Z13"}, FLOW)                              # pairings change places when one is renewed
    assert {i: row["label"] for i, row in far(await desk.call()).items()} == labels
    for i in (Z13, Z13_CODE):
        await desk.call("DELETE", f"/{i}", {})
    assert row_of(await desk.call(), LAP)["label"] == "Flow Z13 (2)"


async def test_computers_of_one_name_from_an_older_version(desk):
    paired(FLOW, {**LAPTOP, "name": "Flow Z13"})
    saved(member(), member(device=LAPTOP))
    assert {row["label"] for row in far(await desk.call()).values()} == {"Flow Z13", "Flow Z13 (2)"}


async def test_an_account_here_and_a_card_never_have_one_name(desk):
    configure(ONE)
    await desk.joined(WEB, CODER)
    await desk.joined(WEB, device=LAPTOP)
    for method, path, body in (("PATCH", f"/{ID_A}", {"label": "flow z13"}), ("PATCH", f"/{ID_A}", {"label": "Laptop"}),
                               ("POST", "", {"kind": "code", "label": "Flow Z13"}), ("PATCH", f"/{Z13}", {"label": "Laptop"})):
        assert (await desk.call(method, path, body, code=400))["fields"]["label"] == "Another account already has this name."
    assert accounts.load().find("one") and not accounts.load().code
    configure(browser_account(ID_A, "Laptop", 9301))                          # by a command, or before that computer was linked
    assert row_of(await desk.call(), LAP)["label"] == "Laptop (2)"
    await desk.call("PATCH", f"/{ID_A}", {"label": "Laptop"})                 # its own


async def test_a_computer_nobody_knows_yet_is_being_checked(desk, monkeypatch):
    """The first look after a start, while it sleeps: 3 s is what the question to it may take."""
    await desk.joined(WEB)
    client.clear()
    monkeypatch.setattr(device_rows, "LOOK_SECONDS", 0.05)
    slow, real = asyncio.Event(), client._json

    async def waits(pair, body, seconds):
        await slow.wait()
        return await real(pair, body, seconds)

    monkeypatch.setattr(client, "_json", waits)
    try:
        row = row_of(await asyncio.wait_for(desk.call(), 20), Z13)
        assert row["device"]["state"] == "checking" and "asking Flow Z13" in row["device"]["note"] and row["enabled"] is True
        assert client.trouble(FLOW["id"], *WEB)[0] == "offline"               # nothing is sent there meanwhile
    finally:
        slow.set()
    for _ in range(200):
        if (row := row_of(await desk.call(), Z13))["device"]["state"] == "online":
            break
        await asyncio.sleep(0.01)
    assert row["device"]["state"] == "online" and row["device"]["note"] is None


async def test_the_old_routes_still_work_and_what_they_name_is_in_use(desk):
    await desk.joined(WEB)
    await desk.call("PATCH", f"/{Z13}", {"enabled": False})
    reply = await desk.http.put("/ui/api/nodes/members", headers=desk.safe, json={"members": [member()]})
    assert reply.status_code == 200 and used() == {("*", Z13)} or accounts.load().rest  # "main" takes what is in no group
    assert page.read().kept == () and far(await desk.call())[Z13]["enabled"] is True


# -- files that are damaged, and writes that stop half-way -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["nodes.json", "nodes-page.json"])
async def test_a_damaged_file_sends_nothing_and_is_not_written_over(desk, name):
    configure(ONE)
    await desk.joined(WEB)
    (config_dir() / "local-pairing" / name).write_text("{", encoding="utf-8")
    body = await desk.call()
    assert far(body) == {} and "nothing is sent to them" in body["devices_error"] and used() == set() and row_of(body, ID_A)
    shown = (await desk.http.get("/ui/api/nodes")).json()
    assert shown["damaged"] is True and shown["notice"]["code"] == "damaged"
    assert (await desk.call("PATCH", f"/{Z13}", {"enabled": True}, code=503))["code"] == "nodes_store"
    with pytest.raises(ProviderError):
        await desk.joined(SPARE)
    await desk.call("PATCH", f"/{ID_A}", {"label": "mine"})                                     # those of this computer go on
    assert (config_dir() / "local-pairing" / name).read_text(encoding="utf-8") == "{" and accounts.load().find("mine")


class Killed(BaseException):
    """The process ends here."""


FILES = ("accounts.json", "local-pairing/nodes.json", "local-pairing/nodes-page.json")
OFFICE = Group("office", (ID_A,), (), ("app",))
MAIN = Group("main", (DEFAULT,), (DEFAULT,), other_projects=True)


def with_lists(name: str, projects: tuple[str, ...], *ids: str):
    def edit(draft: places.Draft) -> None:
        mine = tuple(i for i in ids if not i.startswith("node-"))
        draft.local(lambda known: account_changes.with_group(known, Group(name, mine, (), projects)))
        draft.order(name, BROWSER, ids)
    return edit


def paired_anew(draft: places.Draft) -> None:
    draft.pins[FLOW["id"]] = FLOW["sha256"]
    draft.renew("d-" + "9" * 32, FLOW["sha256"], ())
    draft.join("d-" + "9" * 32, *WEB, asked=True)


CHANGES = {
    "paired anew": ([member(group="office")], "self", paired_anew),
    "comes in, a project goes": ([member(group="main")], "self", with_lists("office", (), ID_A, Z13)),
    "comes in, a project comes": ([member(group="main")], "self", with_lists("office", ("app", "new"), Z13, ID_A)),
    "goes out, a project comes": ([member(group="office")], "self", with_lists("office", ("app", "private"), ID_A)),
    "one comes, one goes, projects change": (
        [member(group="office"), member(SPARE, group="main")], "self", with_lists("office", ("private",), Z13_SPARE, ID_A)),
    "the group is deleted": ([member(group="office")], "self", lambda draft: draft.local(lambda known: account_changes.without_group(known, "office"))),
    "off": ([member(group="office")], "self", lambda draft: draft.switch(Z13, False)),
    "removed": ([member(group="office")], "self", lambda draft: draft.remove(Z13)),
    "the first link": ([member(group="office"), member(SPARE)], None, lambda draft: draft.join(LAPTOP["id"], *WEB, asked=True)),
    "on for the first time": ([member(group="office"), member(SPARE, group="office")], None, lambda draft: draft.switch(Z13, True)),
}


@pytest.mark.parametrize("what", CHANGES)
@pytest.mark.parametrize("breaks", ["killed", "disk full"])
async def test_a_change_that_stops_half_way_lets_no_account_send_what_it_should_not(desk, monkeypatch, what, breaks):
    rows, main, edit = CHANGES[what]
    configure(ONE, TWO, groups=(MAIN, OFFICE))
    saved(*rows, main=main)
    start = {name: (config_dir() / name).read_bytes() for name in FILES[:2]}

    def put_back() -> None:
        (config_dir() / FILES[2]).unlink(missing_ok=True)
        for name, raw in start.items():
            (config_dir() / name).write_bytes(raw)
        accounts._cache = page._seen = members._read = None

    def seen() -> list[set]:
        accounts._cache = page._seen = members._read = None
        return [used(), used_by_older()]

    before = seen()
    places.change(edit)
    after = seen()
    assert after[0] == after[1] and before != after
    left, real = 0, (store._save, accounts.save)

    def write(function):
        def run(*args):
            nonlocal left
            if left == 0:
                raise Killed if breaks == "killed" else OSError("the disk is full")
            left -= 1
            return function(*args)
        return run

    monkeypatch.setattr(store, "_save", write(real[0]))
    monkeypatch.setattr(accounts, "save", write(real[1]))
    for stop in range(10):
        put_back()
        left = stop
        try:
            places.change(edit)
        except (Killed, OSError, ProviderError):
            left = -1
            now = seen()
            for state, old, new in zip(now, before, after, strict=True):
                assert state <= old | new, (stop, state - (old | new))
            # It can be said again, and then it is done; what was to go on can be off.
            left = 100
            if Z13 not in places.look(accounts.load()).seats or what == "the group is deleted" and not accounts.load().group("office"):
                continue  # here it is done already
            places.change(edit)
            again = seen()
            assert again[0] == again[1] <= after[0], stop
            if what in ("off", "removed", "the first link", "on for the first time", "goes out, a project comes"):
                assert again == after, stop
        else:
            assert stop >= 1 and seen() == after
            return
    pytest.fail("it never got to its end")


async def test_a_failed_change_of_a_group_leaves_all_as_it_was(desk, monkeypatch):
    configure(ONE, TWO, groups=(MAIN, OFFICE))
    saved(member(group="main"))
    before = store.config(), accounts.load(), used()
    monkeypatch.setattr(accounts, "save", lambda known: (_ for _ in ()).throw(OSError("full")))
    error = await desk.call("PUT", "/groups/office", {"browser": [Z13, ID_A], "code": [], "projects": ["x"], "other_projects": False}, code=502)
    assert "nothing was changed" in error["message"] and (store.config(), accounts.load(), used()) == before and page.read().kept == ()


async def test_a_command_says_in_words_that_their_place_cannot_be_written(desk, monkeypatch, capsys):
    configure(ONE, groups=(MAIN, OFFICE))
    saved(member(group="office"))
    before, settings = (store.config(), accounts.load()), Settings(update_check=False)
    monkeypatch.setattr(store, "_save", lambda *_: (_ for _ in ()).throw(OSError("full")))
    assert await asyncio.to_thread(cli.main, ["accounts", "group", "remove", "office"]) == 1
    set_settings(settings)
    assert "Cannot verify or save the accounts shared between devices" in capsys.readouterr().err and (store.config(), accounts.load()) == before


async def test_links_that_come_meanwhile_are_not_lost(desk, monkeypatch):
    """piece by piece: the accounts' part of nodes-page.json is written, and the rest of it stays as it is then."""
    await desk.joined(WEB)
    await desk.call("PATCH", f"/{Z13}", {"enabled": False})
    real = store._save

    def slow(folder, name, data):
        if name == "nodes.json":
            path = folder / "nodes-page.json"
            held = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(json.dumps({**held, "discoverable": False}), encoding="utf-8")
        real(folder, name, data)

    monkeypatch.setattr(store, "_save", slow)
    await desk.call("PATCH", f"/{Z13}", {"enabled": True})
    assert page.discoverable() is False and used() == {("*", Z13)}


# -- /health, and who acts on the accounts of this computer -------------------------------------------------------------------


async def test_a_captcha_there_is_in_the_health_here(desk, monkeypatch):
    await desk.joined(WEB, CODER)
    desk.flow.rows[0] = granted(captcha=True)
    await desk.call("PATCH", f"/{Z13}", {"label": "Big one"})
    client.clear()
    monkeypatch.setattr(device_rows, "HEALTH_SECONDS", 0.0)
    asked = desk.flow.asked
    for _ in range(200):                                                      # asked in the background, by /health itself
        found = (await desk.http.get("/health")).json()["accounts"]
        if found["browser"][0]["captcha"]["pending"]:
            break
        await asyncio.sleep(0.01)
    assert found == {"browser": [{"id": Z13, "label": "Big one", "enabled": True, "device": {"id": FLOW["id"], "name": "Flow Z13"}, "captcha": {"pending": True}}],
                     "code": [{"id": Z13_CODE, "label": "Flow Z13 (Qwen Code)", "enabled": True, "device": {"id": FLOW["id"], "name": "Flow Z13"},
                               "captcha": {"pending": False}}]}
    assert desk.flow.asked > asked
    status = (await desk.http.get("/ui/api/status")).json()["health"]["accounts"]
    assert [row["id"] for row in status["browser"]] == [Z13]
    await desk.call("PATCH", f"/{Z13}", {"enabled": False})
    await desk.call("PATCH", f"/{Z13_CODE}", {"enabled": False})
    await asyncio.gather(*device_rows._ASKING)
    asked = desk.flow.asked
    found = (await desk.http.get("/health")).json()["accounts"]["browser"][0]
    await asyncio.sleep(0.05)
    assert (found["enabled"], found["captcha"]) == (False, {"pending": False}) and desk.flow.asked == asked            # nobody waits for it


async def test_requests_to_link_are_counted_in_the_health(desk, monkeypatch):
    assert not {"link_requests", "link_confirms"} & (await desk.http.get("/health")).json().keys()
    monkeypatch.setattr(link_api, "waiting", lambda app: 2)
    monkeypatch.setattr(link_api, "confirming", lambda app: 1)
    health = (await desk.http.get("/health")).json()
    assert (health["link_requests"], health["link_confirms"]) == (2, 1) and "accounts" not in health
    async with local(desk.app, client=("192.168.1.9", 5)) as stranger:
        assert "link_requests" not in (await stranger.get("/health")).json()


async def test_the_live_check_sees_only_the_accounts_of_this_computer(desk):
    configure(ONE, groups=(Group("office", (DEFAULT, ID_A), (DEFAULT,), other_projects=True),))
    await desk.joined(WEB, CODER)
    body, health = await desk.call(), (await desk.http.get("/health")).json()
    it = SimpleNamespace(health=health, proxy=SimpleNamespace(get=lambda path: SimpleNamespace(data=body)))
    assert [row["id"] for row in Kit.added(it)] == [ID_A]
    shown = Kit.page(it)
    assert [row["id"] for row in shown["browser"]] == [DEFAULT, ID_A] and [row["id"] for row in shown["code"]] == [DEFAULT]
    [group] = shown["groups"]
    assert (group["browser"], group["code"], group["others"]) == ([DEFAULT, ID_A], [DEFAULT], True)
    with pytest.raises(Stop, match="another computer"):
        Kit.alone(group)
    for account in (Z13, Z13_CODE):
        body = await desk.call("PATCH", f"/{account}", {"enabled": False})
    Kit.alone(Kit.page(it)["groups"][0])


async def test_chats_and_captcha_buttons_do_not_know_them(desk):
    await desk.joined(WEB)
    owners = (await desk.http.get("/ui/api/chats")).json()
    assert Z13 not in json.dumps(owners)
    for what, answer in (("focus", {"ok": False}), ("recheck", {"state": "unavailable"})):
        assert (await desk.http.post(f"/ui/api/captcha/{what}", headers=desk.safe, json={"account": Z13})).json() == answer


# -- turns ------------------------------------------------------------------------------------------------------------------


NODE = store.member_id(DEVICE, *WEB)


async def test_an_account_that_is_off_or_removed_gets_no_turn(monkeypatch):
    async with pair(monkeypatch) as it:
        it.default.out = {STRONG}
        assert said(await ask(it, *talk("1"))) == "z13-1"
        for edit in (lambda draft: draft.switch(NODE, False), lambda draft: (draft.switch(NODE, True), draft.take_over(NODE, False)),
                     lambda draft: draft.remove(NODE)):
            await asyncio.to_thread(places.change, edit)
            turns, asked = len(it.z13.turns), it.z13.asked
            assert (await ask(it, *talk("new"))).status_code == 429 and len(it.z13.turns) == turns and it.z13.asked == asked
        await asyncio.to_thread(places.change, lambda draft: draft.join(DEVICE, *WEB, asked=True))
        assert said(await ask(it, *talk("newer"))).startswith("z13-")


@pytest.mark.parametrize("how", ["switched off", "removed"])
async def test_a_project_whose_group_has_no_account_left_goes_nowhere(monkeypatch, how):
    async with pair(monkeypatch, group="secret") as it:
        configure(groups=(Group("secret", (), (), ("work",)), MAIN))
        await asyncio.to_thread(places.change, lambda draft: draft.switch(NODE, False) if how == "switched off" else draft.remove(NODE))
        assert accounts.load().group("secret") is not None
        reply = await ask(it, *talk("1"), headers={"X-Qwen-Project": "work"})
        assert reply.status_code >= 400 and it.trace == [] and it.z13.turns == [], reply.text


@pytest.mark.parametrize("how", ["switched off", "removed"])
async def test_a_half_written_change_stops_it_all_the_same(monkeypatch, how):
    """nodes.json still has it."""
    async with pair(monkeypatch) as it:
        it.default.out = {STRONG}
        kept = page.Kept(DEVICE, *WEB)
        page.edit(lambda now: page.Page(kept=(kept,)) if how == "switched off" else page.Page(removed=(NODE,)))
        assert (await ask(it, *talk("1"))).status_code == 429 and it.z13.turns == [] and it.z13.asked == 0


async def test_a_computer_whose_number_is_not_confirmed_gets_no_turn(monkeypatch):
    async with pair(monkeypatch) as it:
        it.default.out = {STRONG}
        page.put_links(page.Link("l-" + "1" * 12, BROWSER, "Flow Z13", "confirm", device=DEVICE, number="482915"))
        assert (await ask(it, *talk("1"))).status_code == 429 and it.z13.turns == []
        page._seen = None
        assert page.links()[0].state == "confirm" and page.links()[0].number == "482915"                       # also after a restart
        page.drop_links("l-" + "1" * 12)
        assert said(await ask(it, *talk("1"))) == "z13-1"


async def test_one_switched_off_while_the_turn_waits_gets_nothing(monkeypatch):
    async with pair(monkeypatch) as it:
        def then(asked: int) -> None:
            if asked == 2:
                page.edit(lambda now: page.Page(kept=(page.Kept(DEVICE, *WEB),)))

        it.default.out, it.z13.then = {STRONG}, then
        assert (await ask(it, *talk("1"))).status_code == 429 and it.z13.asked >= 2 and it.z13.turns == []


async def test_a_new_spare_takes_a_turn_at_a_limit(monkeypatch):
    async with pair(monkeypatch, "two", main=None) as it:                      # as it was before: saved, for requests in no group, not used
        it.a.out = it.b.out = {STRONG}
        assert (await ask(it, *talk("1"))).status_code == 429 and it.z13.turns == []
        await asyncio.to_thread(places.change, lambda draft: draft.join(DEVICE, *WEB, asked=True))
        assert said(await ask(it, *talk("2"))) == "z13-1" and store.config().members[0].group == "office"


# -- with the other pieces ---------------------------------------------------------------------------------------------------------


async def test_link_allow_yes_and_remove_between_two_apps(monkeypatch, tmp_path):
    """Two real apps with their link listeners (link_fakes), and only their routes."""
    client.clear()
    async with two(monkeypatch, tmp_path) as (mac, z13):
        z13.login(code="code@example.com")

        def permitted() -> bool:
            with z13:
                return any(store.grants(row["id"]).use.items for row in pair_store.read()["inbound"])

        await mac.ask(z13)
        await z13.allow()
        [row] = await mac.until("confirm")
        with mac:
            assert used() == set() and moving_groups() == [] and permitted()
        body = await mac.call("POST", f"/{row['id']}/confirm", {"same": True})
        [web, code] = mac.rows_of(body)
        assert [(r["label"], r["device"]["state"], r["enabled"], r["group"]) for r in (web, code)] == [
            ("Flow Z13", "online", True, "main"), ("Flow Z13 (Qwen Code)", "online", True, "main")]
        assert body["groups"][0]["browser"] == [DEFAULT, web["id"]] and body["groups"][0]["code"] == [DEFAULT, code["id"]]
        with mac:
            assert used() == {("*", web["id"]), ("*", code["id"])} and [group.name for group in moving_groups()] == ["main"]
        await mac.call("DELETE", f"{URL}/{web['id']}", {})
        assert permitted()
        body = await mac.call("DELETE", f"{URL}/{code['id']}", {})
        assert mac.rows_of(body) == [] and not permitted()                          # the other computer was told
        with mac:
            assert used() == set() and moving_groups() == []
    client.clear()


@pytest.mark.parametrize("fails", [False, True])
async def test_the_server_starts_and_stops_linking(monkeypatch, fails):
    seen = []

    async def start(app) -> None:
        seen.append(("start", app))
        if fails:
            raise OSError("no port")

    async def stop(app) -> None:
        seen.append(("stop", app))

    monkeypatch.setattr(link_api, "start", start)
    monkeypatch.setattr(link_api, "stop", stop)
    set_settings(Settings(update_check=False))
    app = create_app(backend_factory=lambda: QwenClient(FakeQwen()))
    async with app.router.lifespan_context(app), local(app) as http:
        assert (await http.get("/health")).status_code == 200 and seen == [("start", app)]
    assert seen == [("start", app), ("stop", app)]


# -- nodes-page.json ------------------------------------------------------------------------------------------------------------


def test_blocked_computers():
    config_dir().mkdir(parents=True, exist_ok=True)
    day = page.block("One", "10.0.0.5", until=time.time() + 60)
    assert page.blocks() == (day,)
    good = page.block("One", "10.0.0.5")
    page.block("Old", "10.0.0.6", until=time.time() - 1)
    paired = page.block("Mac", "", pair=FLOW["id"])
    assert page.blocks() == (good, paired) and good.id != day.id
    assert page.unblock(good.id) is True and page.unblock(good.id) is False and page.blocks() == (paired,)
    for n in range(80):
        page.block(f"n{n}", f"10.0.1.{n}", until=time.time() + 60)
    assert paired in page.blocks() and len(page.blocks()) == 64
    assert "10.0.1" not in repr(page.blocks())


def test_being_found_and_the_network():
    config_dir().mkdir(parents=True, exist_ok=True)
    assert page.discoverable() is True and page.network() is None and not (config_dir() / "local-pairing").exists()
    page.set_discoverable(False)
    page.set_network("10.8.0.0/24", "wg0")
    assert page.discoverable() is False and page.network() == ("10.8.0.0/24", "wg0")
    page.set_network(None)
    assert page.network() is None
    with pytest.raises(ProviderError):
        page.set_network("nonsense")
    path = config_dir() / "local-pairing" / "nodes-page.json"
    path.write_text("[]", encoding="utf-8")
    assert page.discoverable() is False and page.links() == ()                 # he may have switched it off
    with pytest.raises(ProviderError):
        page.blocks()
    with pytest.raises(ProviderError):
        page.set_discoverable(True)
    assert path.read_text(encoding="utf-8") == "[]"


@pytest.mark.parametrize("change", [
    {"v": 2}, {"x": 1}, {"kept": [{}]}, {"kept": [{**member(), "on": 1, "loose": False}]}, {"removed": ["browser-x"]}, {"aliases": {Z13: "me@home"}},
    {"aliases": {ID_A: "x"}}, {"names": {"x": "y"}}, {"links": [{"id": "l-1"}]}, {"blocked": None}, {"discoverable": 1}, {"network": ["10.0.0.0/24"]}])
def test_a_file_in_another_form_is_damaged(change):
    config_dir().mkdir(parents=True, exist_ok=True)
    page.set_discoverable(False)
    path = config_dir() / "local-pairing" / "nodes-page.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **change}), encoding="utf-8")
    assert page.read() == page.Page(damaged=True)


def test_without_other_computers_nothing_is_written_for_them():
    config_dir().mkdir(parents=True, exist_ok=True)
    account_changes.change(lambda known: account_changes.with_group(known, MAIN))
    assert not (config_dir() / "local-pairing").exists() and accounts.load().groups == (MAIN,)
