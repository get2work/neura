"""Two apps that link over real TLS (link_fakes says what is real): new, paired, by code, both ways, and what each of them keeps."""

from __future__ import annotations

import asyncio
import secrets
from types import SimpleNamespace

import pytest

from account_fakes import ID_A, LoginChrome, browser_account, configure, fast_browsers
from link_fakes import HERE, post, two
from qwen_proxy import accounts
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.browser import BrowserTransport
from qwen_proxy.client import QwenClient
from qwen_proxy.errors import InvalidRequest
from qwen_proxy.local import link, pair_network, pair_store
from qwen_proxy.nodes import client, store, wire
from qwen_proxy.server import link_api, node_peer, pair_api
from qwen_proxy.settings import Settings, set_settings
from test_b_browser import Resp, quiet_captcha  # noqa: F401  (autouse fixture)
from test_integration_chat import fresh_state  # noqa: F401  (autouse fixture)
from test_moving import chat_limit

WEB, CODED = ("browser", "default"), ("code", "default")
PAIRING = "/ui/api/local/pairing"


@pytest.fixture(autouse=True)
def log_is_clean(caplog):
    """No test leaves a token, a random value or a login in the log."""
    caplog.set_level("DEBUG", logger="qwen_proxy")
    seen: list[str] = []
    yield seen
    assert not any(word in caplog.text for word in seen)


@pytest.fixture
async def pair(monkeypatch, tmp_path, log_is_clean):
    client.clear()
    async with two(monkeypatch, tmp_path) as computers:
        yield computers
        for computer in computers:
            data = computer.pairs()
            log_is_clean += [v for row in data["outbound"] for v in (row["token"], row["sha256"])] + [row["digest"] for row in data["inbound"]]
            log_is_clean += [v for row in computer.links.inbox.requests for v in (row.ours, row.theirs, row.wire) if v]
            log_is_clean += [f"{computer.name}@example.com"]
    client.clear()


@pytest.fixture
def heard(monkeypatch):
    """What each computer was sent over an existing pairing, by name."""
    found: dict[str, list[dict]] = {"Mac mini": [], "Flow Z13": []}
    real = node_peer.peer

    async def peer(app, token, body):
        found[HERE.get().name].append(body["node"])
        return await real(app, token, body)

    monkeypatch.setattr(node_peer, "peer", peer)
    return found


def given(computer) -> list[tuple]:
    """What the pairings of a computer may use there."""
    with computer:
        return [store.grants(row["id"]).use.items if store.grants(row["id"]) else () for row in pair_store.read()["inbound"]]


def states(computer, body) -> dict[str, str]:
    return {row["label"]: row["device"]["state"] for row in computer.rows_of(body)}


async def sees(computer, **wanted) -> None:
    """Once the rows are these; for a moment an account is there and its link not yet gone."""
    end = asyncio.get_running_loop().time() + 60
    while (found := states(computer, await computer.call("GET", "/ui/api/accounts"))) != wanted:
        assert asyncio.get_running_loop().time() < end, found
        await asyncio.sleep(0.02)


async def linked(mac, z13, *kinds, back=False, share_back=False):
    """New computers, the whole way: Link, Allow, the same number."""
    await mac.ask(z13, share_back=share_back)
    await z13.allow(None, *kinds, back=back)
    [row] = await mac.until("confirm")
    return await mac.call("POST", f"/{row['id']}/confirm", {"same": True})


async def by_code(mac, z13) -> None:
    """Paired as before there was linking: a code, and nothing allowed."""
    flags = dict.fromkeys(pair_store._FLAGS, False)
    made = await z13.call("POST", PAIRING + "/invite", {"name": "Flow Z13", "address": "", "grants": flags})
    await mac.call("POST", PAIRING + "/join", {"code": made["code"], "name": "Mac mini"})


# -- a new computer ----------------------------------------------------------------------------------------------------


async def test_a_new_link_step_by_step(pair, heard):
    mac, z13 = pair
    z13.login(code="code@example.com")
    found = await mac.call("POST", "/search", {})
    assert [(d["name"], d["address"], d["status"]) for d in found["devices"]] == [("Flow Z13", "127.0.0.2", "new")] and found["problem"] is None
    body = await mac.call("POST", "", {"key": found["devices"][0]["key"], "share_back": False})
    [row] = mac.rows_of(body)
    assert row["id"] == body["added"] and row["device"]["state"] == "waiting" and "choose Allow there" in row["device"]["note"]
    banner = await z13.incoming()
    number = banner["number"]
    assert row["device"]["number"] == number and len(number) == 6 and f"{number[:3]} {number[3:]}" in row["device"]["note"]
    assert (banner["name"], banner["address"], banner["paired"], banner["add_to"]) == ("Mac mini", "127.0.0.1", False, None)
    assert given(z13) == [] and not mac.pairs()["outbound"] and (await z13.call("GET", "/ui/api/status"))["health"]["link_requests"] == 1

    shown = await z13.allow()
    assert given(z13) == [(WEB, CODED)] and shown["incoming"] == []
    [computer] = shown["computers"]
    assert computer["number"] == number and computer["use"] == [{"kind": k, "id": i} for k, i in (WEB, CODED)] and computer["manage"] == [{"kind": "browser", "id": "default"}]
    [row] = await mac.until("confirm")
    assert row["device"]["number"] == number and (await mac.view())["confirm"] == [{"id": row["id"], "name": "Flow Z13", "number": number}]
    assert not mac.pairs()["outbound"] and heard == {"Mac mini": [], "Flow Z13": []}  # nothing goes there before Yes

    body = await mac.call("POST", f"/{row['id']}/confirm", {"same": True})
    assert states(mac, body) == {"Flow Z13": "online", "Flow Z13 (Qwen Code)": "online"}
    assert (await mac.view())["confirm"] == [] and (await z13.view())["computers"][0]["number"] is None
    [out] = mac.pairs()["outbound"]
    assert out["endpoint"] == f"https://127.0.0.2:{z13.port}" and given(mac) == []
    assert (await mac.call("POST", f"/{row['id']}/confirm", {"same": True}, code=404))["code"] == "link_gone"
    found = await mac.call("POST", "/search", {})
    assert [d["status"] for d in found["devices"]] == ["linked"]


async def test_the_numbers_differ_and_nothing_stays_on_either_side(pair, heard):
    mac, z13 = pair
    await mac.ask(z13, share_back=True)
    await z13.allow(back=True)
    [row] = await mac.until("confirm")
    body = await mac.call("POST", f"/{row['id']}/confirm", {"same": False})
    assert mac.rows_of(body) == [] and given(mac) == given(z13) == [] and not mac.pairs()["outbound"]
    shown = await z13.view()
    assert shown["computers"] == [] and z13.rows_of(await z13.call("GET", "/ui/api/accounts")) == []
    assert heard == {"Mac mini": [], "Flow Z13": []}


async def test_cancel_takes_the_banner_away(pair):
    mac, z13 = pair
    added = (await mac.ask(z13))["added"]
    row = await z13.incoming()
    assert mac.rows_of(await mac.call("DELETE", f"/{added}")) == []
    assert (await z13.view())["incoming"] == []
    error = await z13.call("POST", f"/requests/{row['id']}/open", {}, code=404)
    assert error["code"] == "link_gone" and given(z13) == []


# -- somebody in between ---------------------------------------------------------------------------------------------------


class Impostor:
    """Another computer of the network, with its own certificate, that says it is the Flow Z13. ``behind``: where it passes things on;
    without it, it allows everything at once and wants everything back."""

    def __init__(self, home, behind=None) -> None:
        self.behind, self.address = behind, "127.0.0.3"
        self.asked: list[tuple[str, dict]] = []
        self.nonce, self.token = secrets.token_hex(32), secrets.token_hex(32)
        self.there: dict = {}
        self.home = home
        self.listener = pair_network.Listener()

    async def start(self, port) -> None:
        self.home.mkdir()
        with_home = HERE.set(SimpleNamespace(home=self.home, name="x", rows=[("wg0", self.address)], routed=lambda address: True))
        try:
            context, self.pin = await asyncio.to_thread(pair_store.identity)
            await self.listener.start(self.address, port, context, pair_api.private_app(self._answer))
        finally:
            HERE.reset(with_home)
        self.port = port

    async def _pass_on(self, path, body):
        pin = await link.certificate(self.behind.address, self.port, self.address)
        return await link.post(self.behind.address, self.port, pin, path, body, self.address)

    async def _answer(self, request):
        from fastapi.responses import JSONResponse

        path, body = request.scope["path"], await request.json()
        self.asked.append((path, body))
        if path == "/hello":
            return JSONResponse({"neura": 1, "name": "Flow Z13"})
        if path == "/ask":
            if self.behind is not None:
                self.own = secrets.token_hex(32)
                self.there = await self._pass_on("/ask", {**body, "commit": link.commitment(self.own)})
            return JSONResponse({"id": "a" * 32, "nonce": self.nonce})
        if path == "/wait" and self.behind is not None:
            return JSONResponse(await self._pass_on("/wait", {"id": self.there["id"], "nonce": self.own}))
        if path == "/wait":
            return JSONResponse({"state": "allowed", "name": "Flow Z13", "token": self.token, "back": True, "missing": []})
        return JSONResponse({"ok": True})


async def test_a_relay_shows_another_number_on_each_side(pair, tmp_path):
    mac, z13 = pair
    evil = Impostor(tmp_path / "evil", behind=z13)
    await evil.start(mac.port)
    try:
        [row] = mac.rows_of(await mac.ask(evil))
        banner = await z13.incoming()
        assert banner["address"] == evil.address and banner["number"] != row["device"]["number"]
        await z13.refuse(row=banner)
        await mac.until("denied")
        assert given(z13) == [] and given(mac) == [] and not mac.pairs()["outbound"]
    finally:
        await evil.listener.close()


async def test_who_answers_in_place_of_the_other_gets_nothing_before_yes(pair, tmp_path):
    """The tick for the accounts here and an "allowed" that nobody on the real computer clicked."""
    mac, z13 = pair
    evil = Impostor(tmp_path / "evil")
    await evil.start(mac.port)
    try:
        await mac.ask(evil, share_back=True)
        [row] = await mac.until("confirm")
        await asyncio.sleep(0.5)
        assert given(mac) == [] and mac.pairs() == {"port": 0, "address": "", "inbound": [], "outbound": []}
        assert {path for path, _ in evil.asked} == {"/hello", "/ask", "/wait"} and not (await z13.view())["incoming"]
        await mac.call("POST", f"/{row['id']}/confirm", {"same": False})
        assert given(mac) == [] and mac.pairs()["outbound"] == [] and evil.asked[-1][0] == "/cancel"
    finally:
        await evil.listener.close()


async def test_back_from_an_address_with_another_certificate_than_it_says(pair, tmp_path):
    """Who was let in names a certificate that is not the one at his address."""
    _, z13 = pair
    evil = Impostor(tmp_path / "evil")
    await evil.start(z13.port)
    try:
        nonce = secrets.token_hex(32)
        _, asked = await post(z13.port, "/ask", {"name": "Mac mini", "commit": link.commitment(nonce), "share_back": True}, source=evil.address)
        mine = {"id": asked["id"], "nonce": nonce}
        await post(z13.port, "/wait", mine, source=evil.address)
        await z13.allow(back=True)
        body = {**mine, "token": secrets.token_hex(32), "port": z13.port}
        assert (await post(z13.port, "/back", {**body, "sha256": "ab" * 32}, source=evil.address))[0] == 502
        assert z13.pairs()["outbound"] == []
        assert (await post(z13.port, "/back", {**body, "sha256": evil.pin}, source=evil.address))[0] == 200
        assert [row["sha256"] for row in z13.pairs()["outbound"]] == [evil.pin]
    finally:
        await evil.listener.close()


async def test_only_the_pairing_with_the_same_certificate_is_renewed(pair):
    mac, _ = pair
    adopt = mac.app.state.pairing.adopt
    with mac:
        one = await adopt("One", "https://127.0.0.5:5000", "ab" * 32, secrets.token_hex(32))
        two_ = await adopt("Two", "https://127.0.0.6:5000", "cd" * 32, secrets.token_hex(32))
        [first, _] = mac.pairs()["outbound"]
        assert await adopt("Two", "https://127.0.0.7:5000", "cd" * 32, secrets.token_hex(32)) == two_ != one
        rows = mac.pairs()["outbound"]
        assert rows[0] == first and [(row["id"], row["endpoint"]) for row in rows[1:]] == [(two_, "https://127.0.0.7:5000")]
        three = await adopt("Three", "https://127.0.0.5:5000", "ef" * 32, secrets.token_hex(32))  # the address of One is its own now
        assert [row["id"] for row in mac.pairs()["outbound"]] == [two_, three]


# -- both ways -------------------------------------------------------------------------------------------------------------


async def test_the_tick_and_one_yes_link_both_ways(pair):
    mac, z13 = pair
    await linked(mac, z13, back=True, share_back=True)
    await sees(z13, **{"Mac mini": "online", "Mac mini (Qwen Code)": "missing"})
    await sees(mac, **{"Flow Z13": "online", "Flow Z13 (Qwen Code)": "missing"})
    assert given(z13) == given(mac) == [(WEB,)] and (await mac.view())["incoming"] == []


@pytest.mark.parametrize("why", ["no tick", "another login"])
async def test_without_the_persons_word_the_other_way_is_asked_here(pair, why):
    mac, z13 = pair
    await mac.ask(z13, share_back=why != "no tick")
    await z13.allow(back=True)
    [row] = await mac.until("confirm")
    if why == "another login":
        mac.login(web="another@example.com")
    await mac.call("POST", f"/{row['id']}/confirm", {"same": True})
    banner = await mac.incoming()
    assert (banner["name"], banner["number"], banner["paired"]) == ("Flow Z13", None, True) and given(mac) == []
    assert (await mac.view())["computers"] == [] and states(z13, await z13.call("GET", "/ui/api/accounts")) == {"Mac mini": "waiting"}
    await mac.allow(banner)
    await z13.until("online")
    assert given(mac) == [(WEB,)]


async def test_the_tick_alone_shares_nothing(pair):
    mac, z13 = pair
    await linked(mac, z13, share_back=True)
    await asyncio.sleep(0.3)
    assert given(mac) == [] and (await mac.view())["incoming"] == []


async def test_nobody_comes_back_who_was_not_asked_to(pair):
    """The one that was let in tries to make the other use its accounts."""
    mac, z13 = pair
    await linked(mac, z13)
    [out] = mac.pairs()["outbound"]
    with mac, pytest.raises(wire.NodeRevoked):
        await client.ask(out["id"], wire.back_request(secrets.token_hex(32), mac.links.pin, mac.address, mac.port), sends=False)
    assert not z13.pairs()["outbound"]


# -- computers that are paired already -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("back", [False, True])
async def test_a_paired_computer_is_asked_without_a_number(pair, back):
    mac, z13 = pair
    await by_code(mac, z13)
    [device] = (await mac.call("POST", "/search", {}))["devices"]
    assert device["status"] == "paired"
    body = await mac.call("POST", "", {"key": device["key"], "share_back": back})
    assert states(mac, body) == {"Flow Z13": "waiting"} and mac.rows_of(body)[0]["device"]["number"] is None
    banner = await z13.incoming()
    assert (banner["number"], banner["paired"]) == (None, True)
    await z13.allow(banner, back=back)
    await mac.until("online")
    assert len(mac.pairs()["outbound"]) == 1 and (await mac.view())["confirm"] == []
    if back:
        await z13.until("online")
        assert given(mac) == [(WEB,)]


async def test_what_was_allowed_before_is_there_at_once(pair):
    mac, z13 = pair
    await by_code(mac, z13)
    [row] = z13.pairs()["inbound"]
    found = (await z13.call("POST", "/accounts", {}))["accounts"]
    chosen = [{key: a[key] for key in ("kind", "id", "stamp")} for a in found if a["stamp"]]
    shown = await z13.call("POST", "/allow", {"device": row["id"], "accounts": chosen, "manage": False, "confirm": True})
    assert shown["computers"][0]["manage"] == []
    [device] = (await mac.call("POST", "/search", {}))["devices"]
    assert device["status"] == "allowed"
    body = await mac.call("POST", "", {"key": device["key"], "share_back": False})
    assert body["added"].startswith("node-") and states(mac, body)["Flow Z13"] == "online" and (await z13.view())["incoming"] == []


async def test_an_older_neura_says_so(pair, monkeypatch):
    mac, z13 = pair
    await by_code(mac, z13)
    real = wire.parse

    def parse(body):
        if HERE.get() is z13 and body["node"]["op"] in ("ask", "back", "leave"):
            raise InvalidRequest("op")
        return real(body)

    monkeypatch.setattr(wire, "parse", parse)
    [device] = (await mac.call("POST", "/search", {}))["devices"]
    error = await mac.call("POST", "", {"key": device["key"], "share_back": False}, code=409)
    assert error == {**error, "code": "link_old", "message": "Update Neura on Flow Z13, then choose Link again."}
    assert mac.rows_of(await mac.call("GET", "/ui/api/accounts")) == []


async def test_a_code_carries_the_permission(pair):
    mac, z13 = pair
    z13.login(code="code@example.com")
    found = await z13.call("POST", "/accounts", {})
    assert found["blocked_reason"] is None and [a["reason"] for a in found["accounts"]] == [None, None]
    chosen = [{key: a[key] for key in ("kind", "id", "stamp")} for a in found["accounts"]]
    made = await z13.call("POST", "/code", {"accounts": chosen, "manage": True, "confirm": True})
    assert given(z13) == []
    body = await mac.call("POST", "", {"code": made["code"], "share_back": False})
    assert body["added"].startswith("node-") and states(mac, body) == {"Flow Z13": "online", "Flow Z13 (Qwen Code)": "online"}
    assert given(z13) == [(WEB, CODED)] and (await z13.view())["incoming"] == []
    error = await mac.call("POST", "", {"code": made["code"], "share_back": False}, code=409)
    assert "already paired" in error["message"]


async def test_a_code_of_a_login_that_changed_since_gives_nothing(pair):
    mac, z13 = pair
    chosen = [{key: a[key] for key in ("kind", "id", "stamp")} for a in (await z13.call("POST", "/accounts", {}))["accounts"] if a["stamp"]]
    made = await z13.call("POST", "/code", {"accounts": chosen, "manage": True, "confirm": True})
    with z13:
        await asyncio.to_thread(accounts.note_default_login, "another@example.com")
    await mac.call("POST", "", {"code": made["code"], "share_back": False}, code=502)
    assert z13.pairs()["inbound"] == [] and mac.pairs()["outbound"] == []


async def test_a_code_works_beside_computers_that_were_linked(pair):
    """Linked ones have no address of the old listener, which must not stand in the way of a code."""
    mac, z13 = pair
    await linked(mac, z13)
    with z13:
        status = await z13.app.state.pairing.status()
        assert status["problem"] == "" and not status["listening"]
    flags = dict.fromkeys(pair_store._FLAGS, False)
    assert (await z13.call("POST", PAIRING + "/invite", {"name": "Flow Z13", "address": "", "grants": flags}))["code"].startswith("N1-")


# -- a kind of account that is missing ----------------------------------------------------------------------------------------


async def test_a_login_that_comes_later_is_offered_once_more_and_never_by_itself(pair):
    mac, z13 = pair
    await linked(mac, z13)
    [row] = await mac.until("missing")
    assert row["label"] == "Flow Z13 (Qwen Code)" and "Log in there" in row["device"]["note"]
    await asyncio.sleep(0.5)
    assert (await z13.view())["incoming"] == []
    z13.login(code="code@example.com")
    banner = await z13.incoming()
    assert banner["add_to"] == z13.pairs()["inbound"][0]["id"] and [a["kind"] for a in banner["accounts"]] == ["code"] and given(z13) == [(WEB,)]
    await z13.allow(banner)
    assert given(z13) == [(WEB, CODED)]
    await sees(mac, **{"Flow Z13": "online", "Flow Z13 (Qwen Code)": "online"})


async def test_what_the_person_left_out_is_not_asked_for_again(pair):
    mac, z13 = pair
    z13.login(code="code@example.com")
    await linked(mac, z13, "browser")
    [row] = await mac.until("missing")
    assert row["device"]["note"] == "Flow Z13 does not let this computer use this account."
    await asyncio.sleep(0.8)
    assert (await z13.view())["incoming"] == [] and given(z13) == [(WEB,)]


async def test_a_refused_later_login_keeps_what_there_is(pair):
    mac, z13 = pair
    await linked(mac, z13)
    await mac.until("missing")
    z13.login(code="code@example.com")
    shown = await z13.refuse()
    assert given(z13) == [(WEB,)] and shown["blocked"] == []
    await asyncio.sleep(0.5)
    assert (await z13.view())["incoming"] == []


# -- taken away, and asked again ------------------------------------------------------------------------------------------------


async def test_a_permission_that_was_taken_away_is_asked_for_anew(pair):
    mac, z13 = pair
    await linked(mac, z13)
    [row] = await mac.until("online")
    with z13:
        await asyncio.to_thread(link_api._drop_grant, z13.pairs()["inbound"][0]["id"])
    [gone] = await mac_sees(mac, "not_granted")
    assert gone["id"] == row["id"] and "ask_again" in gone["actions"]
    await mac.call("POST", f"/{row['id']}/again", {})
    banner = await z13.incoming()
    assert banner["number"] is None and given(z13) == [()]
    await z13.allow(banner)
    await mac.until("online")
    assert given(z13) == [(WEB,)]


async def mac_sees(mac, state):
    for device in [row["id"] for row in mac.pairs()["outbound"]]:
        with mac:
            await client.status(device, max_age=0)
    return await mac.until(state)


async def test_a_computer_that_forgot_this_one_is_asked_as_a_new_one_and_known_by_its_certificate(pair):
    mac, z13 = pair
    await linked(mac, z13)
    [row] = await mac.until("online")
    device = mac.pairs()["outbound"][0]["id"]
    await z13.call("POST", PAIRING + "/revoke", {"id": z13.pairs()["inbound"][0]["id"]})
    await mac_sees(mac, "unpaired")
    await mac.call("POST", f"/{row['id']}/again", {})
    banner = await z13.incoming()
    assert banner["number"] and not banner["paired"] and given(z13) == []
    await z13.allow(banner)
    [back] = await mac.until("online")
    assert back["id"] == row["id"] and [r["id"] for r in mac.pairs()["outbound"]] == [device] and (await mac.view())["confirm"] == []


async def test_an_address_that_is_somebody_elses_now(pair, tmp_path, heard):
    """The pairing leads to a certificate, so the new one there hears nothing; who links with it must compare the number."""
    mac, z13 = pair
    await linked(mac, z13)
    with z13:
        await link_api.stop(z13.app)
    evil = Impostor(tmp_path / "evil")
    evil.address = z13.address
    await evil.start(mac.port)
    try:
        [row] = mac.pairs()["outbound"]
        with mac:
            assert (await client.status(row["id"], max_age=0))["state"] == "offline"
        assert evil.asked == []
        await mac.ask(evil)
        [waits] = await mac.until("confirm")
        assert mac.pairs()["outbound"] == [row] and "/ui/local-peer" not in [path for path, _ in evil.asked]
        await mac.call("POST", f"/{waits['id']}/confirm", {"same": False})
        assert mac.pairs()["outbound"] == [row]
    finally:
        await evil.listener.close()


async def test_who_leaves_gives_the_permission_back(pair):
    mac, z13 = pair
    await linked(mac, z13)
    with mac:
        await link_api.leave(mac.app, mac.pairs()["outbound"][0]["id"])
    assert given(z13) == [()] and (await z13.view())["computers"] == []


async def test_refused_silenced_and_let_in_again(pair):
    mac, z13 = pair
    added = (await mac.ask(z13))["added"]
    shown = await z13.refuse()
    [block] = shown["blocked"]
    assert (block["name"], block["address"]) == ("Mac mini", "127.0.0.1")
    [row] = await mac.until("denied")
    assert row["id"] == added and row["actions"] == ["ask_again", "remove"]
    body = await mac.call("POST", f"/{added}/again", {})
    [row] = mac.rows_of(body)
    assert row["device"]["state"] == "denied" and "Unblock" in row["device"]["note"] and (await z13.view())["incoming"] == []
    assert (await z13.call("DELETE", f"/blocked/{block['id']}"))["blocked"] == []
    await mac.call("POST", f"/{added}/again", {})
    assert (await z13.incoming())["number"] and [r["id"] for r in await mac.until("waiting")] == [added]


async def test_nobody_answers(pair):
    mac, z13 = pair
    added = (await mac.ask(z13))["added"]
    row = await z13.incoming()
    for holder in (mac.links._out[added], z13.links.inbox.requests[0]):
        holder.until._end = 0
    [gone] = await mac.until("expired")
    assert gone["device"]["note"] == "No answer from Flow Z13."
    assert (await z13.call("POST", f"/requests/{row['id']}", {"answer": "deny", "accounts": [], "manage": False, "back": False, "confirm": True},
                           code=404))["code"] == "link_gone"


async def test_a_restart_while_a_link_waits(pair):
    mac, z13 = pair
    await mac.ask(z13)
    with mac:
        await link_api.stop(mac.app)
        link_api.mount(mac.app)
        await link_api.start(mac.app)
    [row] = await mac.until("expired")
    assert mac.rows_of(mac.last) == [row]


async def test_a_restart_of_a_paired_one_goes_on(pair):
    mac, z13 = pair
    await by_code(mac, z13)
    await mac.ask(z13)
    await z13.incoming()
    for computer in (mac, z13):
        with computer:
            await link_api.stop(computer.app)
            link_api.mount(computer.app)
            await link_api.start(computer.app)
    await z13.allow()
    await mac.until("online")


async def test_a_computer_that_sleeps_while_it_is_asked(pair):
    mac, z13 = pair
    added = (await mac.ask(z13))["added"]
    await z13.incoming()
    z13.rows = []  # its tunnel is down, and so is the listener
    async with asyncio.timeout(30):
        while z13.links._listener is not None or "does not answer" not in (mac.links._out[added].row.note or ""):
            await asyncio.sleep(0.02)
    z13.rows = [("wg0", z13.address)]
    await z13.allow()
    await mac.until("confirm")


# -- a turn -------------------------------------------------------------------------------------------------------------------------


async def test_a_turn_moves_to_the_account_that_was_linked(monkeypatch, tmp_path, quiet_captcha):  # noqa: F811
    """The Mac's own account meets its limit, and the answer comes from the login in the Flow Z13's Chrome."""
    fast_browsers(monkeypatch)
    set_settings(Settings(chat_title="", update_check=False, rotate=True))
    client.clear()
    async with LoginChrome("mac") as own, LoginChrome("work") as work:
        for chrome in (own, work):
            chrome.add_tab("https://chat.qwen.ai/")
        backend = QwenClient(BrowserTransport(port=own.port))
        async with two(monkeypatch, tmp_path, chrome=True, mac=lambda: backend, z13=lambda: backend) as (mac, z13):
            with z13:
                config = browser_account(ID_A, "work", work.port)
                configure(config)
                accounts.check_login(config, work.email)
            await mac.ask(z13)
            row = await z13.incoming()
            account = next(a for a in row["accounts"] if a["id"] == ID_A)
            await z13.call("POST", f"/requests/{row['id']}", {
                "answer": "allow", "accounts": [{key: account[key] for key in ("kind", "id", "stamp")}], "manage": True, "back": False, "confirm": True})
            [row] = await mac.until("confirm")
            await mac.call("POST", f"/{row['id']}/confirm", {"same": True})
            await mac.until("online")
            own.routes["/api/v2/chat/completions"] = lambda args: Resp(ct="text/event-stream", chunks=[chat_limit()])
            with mac:
                reply = await mac.http.post("/v1/chat/completions", json={"model": "qwen4-max", "messages": [{"role": "user", "content": "hi"}]})
            assert reply.status_code == 200, reply.text
            assert reply.json()["choices"][0]["message"]["content"] == "same answer" and len(work.sent) == 1
            for computer in (mac, z13):
                with computer:
                    await node_peer.close(computer.app)
        await backend.close()
        await RUNTIMES.close()
    client.clear()
