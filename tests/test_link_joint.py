"""What two complete servers showed about linking: another login in B's Chrome, a sign-in nobody tells Neura of, an older Neura, one card for
"Ask again", and tries that were refused. Two apps over real TLS, as in test_link_flow.py."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from account_fakes import LoginChrome, fast_browsers
from link_fakes import HERE, two
from qwen_proxy import account, captcha
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.browser import BrowserTransport
from qwen_proxy.client import QwenClient
from qwen_proxy.errors import InvalidRequest
from qwen_proxy.local import link
from qwen_proxy.nodes import client, page, wire
from qwen_proxy.server import link_api, node_peer
from qwen_proxy.settings import Settings, set_settings
from test_b_browser import Resp, quiet_captcha  # noqa: F401  (autouse fixture)
from test_integration_chat import fresh_state  # noqa: F401  (autouse fixture)
from test_link_attacks import eventually
from test_link_flow import CODED, PAIRING, WEB, Impostor, by_code, given, linked, log_is_clean, mac_sees, pair, states  # noqa: F401  (fixtures)
from test_link_listener import Asker
from test_moving import chat_limit


@contextlib.asynccontextmanager
async def with_chromes(monkeypatch, tmp_path):
    """Each computer has one account, the default one in a Chrome of its own, and no accounts.json."""
    fast_browsers(monkeypatch)
    monkeypatch.setattr(node_peer, "LOGIN_SECONDS", 0.1, raising=False)
    set_settings(Settings(chat_title="", update_check=False, rotate=True))
    client.clear()
    async with LoginChrome("mac") as own, LoginChrome("z13") as there:
        for chrome in (own, there):
            chrome.add_tab("https://chat.qwen.ai/")
        backends = [QwenClient(BrowserTransport(port=chrome.port)) for chrome in (own, there)]
        async with two(monkeypatch, tmp_path, chrome=True, mac=lambda: backends[0], z13=lambda: backends[1]) as (mac, z13):
            try:
                yield mac, z13, own, there
            finally:
                for computer in (mac, z13):
                    with computer:
                        await node_peer.close(computer.app)
        for backend in backends:
            await backend.close()
        await RUNTIMES.close()
    client.clear()


async def test_another_login_in_the_chrome_there_is_not_allowed_at_the_next_look(monkeypatch, tmp_path, quiet_captcha):  # noqa: F811
    """Nobody at B does anything in Neura: the person signs in to another Qwen account in the window."""
    async with with_chromes(monkeypatch, tmp_path) as (mac, z13, own, there):
        await linked(mac, z13)
        [card] = await mac.until("online")
        tab = there.tab()
        mine = tab.email, tab.token
        tab.email, tab.token = "somebody@example.com", "another-token"
        asked = there.asked()
        await asyncio.sleep(0.2)  # past node_peer.LOGIN_SECONDS
        device = mac.pairs()["outbound"][0]["id"]
        with mac:
            assert (await client.status(device, max_age=0))["state"] == "not_granted"
            for _ in range(5):
                await client.status(device, max_age=0)
        assert there.asked() - asked <= 2  # Qwen is asked about a new login, not at each look
        [row] = await mac.until("not_granted")
        assert row["id"] == card["id"] and "ask_again" in row["actions"]
        own.routes["/api/v2/chat/completions"] = lambda args: Resp(ct="text/event-stream", chunks=[chat_limit()])
        with mac:
            reply = await mac.http.post("/v1/chat/completions", json={"model": "qwen4-max", "messages": [{"role": "user", "content": "hi"}]})
        assert reply.status_code >= 400 and there.sent == [] and there.created == []
        tab.email, tab.token = mine  # and back: that login was allowed
        await asyncio.sleep(0.2)
        with mac:
            await client.status(device, max_age=0)
        assert [r["id"] for r in await mac_sees(mac, "online")] == [card["id"]]


async def test_the_look_starts_no_chrome_and_holds_nothing_up(monkeypatch, tmp_path, quiet_captcha):  # noqa: F811
    async with with_chromes(monkeypatch, tmp_path) as (mac, z13, _, there):
        await linked(mac, z13)
        device = mac.pairs()["outbound"][0]["id"]
        never = asyncio.Event()

        async def hangs(self, *args, **more):
            await never.wait()

        monkeypatch.setattr(BrowserTransport, "logged_in", hangs)
        await asyncio.sleep(0.2)
        began = asyncio.get_running_loop().time()
        with mac:
            assert (await client.status(device, max_age=0))["state"] == "online"
        assert asyncio.get_running_loop().time() - began < client.STATUS_SECONDS
        never.set()
        monkeypatch.setattr(BrowserTransport, "running", lambda self: asyncio.sleep(0, False))
        asked = []
        monkeypatch.setattr(BrowserTransport, "logged_in", lambda self: asked.append(self) or asyncio.sleep(0, True))
        await asyncio.sleep(0.3)
        with mac:
            assert (await client.status(device, max_age=0))["state"] == "online"
        assert asked == []


async def test_the_banner_for_the_way_back_sees_a_sign_in_too(monkeypatch, tmp_path, quiet_captcha):  # noqa: F811
    """Nobody comes to ask how that one stands: only the page looks."""
    async with with_chromes(monkeypatch, tmp_path) as (mac, z13, own, there):
        tab = own.tab()
        mine, tab.token = tab.token, None
        await linked(mac, z13, back=True)
        there.tab().token = None  # the two share one process, and with it whether somebody is signed in
        await asyncio.sleep(0.5)
        account.ACCOUNT.logged_in = False
        assert (await mac.incoming())["blocked_reason"]
        tab.token = mine
        end = asyncio.get_running_loop().time() + 60
        while (row := (await mac.view())["incoming"][0])["blocked_reason"]:
            assert asyncio.get_running_loop().time() < end, row
            await asyncio.sleep(0.05)


async def test_a_sign_in_in_the_window_itself_is_seen_while_the_banner_waits(monkeypatch, tmp_path, quiet_captcha):  # noqa: F811
    async with with_chromes(monkeypatch, tmp_path) as (mac, z13, _, there):
        tab = there.tab()
        mine, tab.token = tab.token, None
        await mac.ask(z13)
        banner = await z13.incoming()
        opened = await z13.call("POST", f"/requests/{banner['id']}/open", {})
        assert opened["blocked_reason"]
        await asyncio.sleep(0.5)
        assert (await z13.view())["incoming"][0]["blocked_reason"]
        tab.token = mine
        end = asyncio.get_running_loop().time() + 60
        while (row := (await z13.view())["incoming"][0])["blocked_reason"]:  # only looked at, as the page does
            assert asyncio.get_running_loop().time() < end, row
            await asyncio.sleep(0.05)
        await z13.allow()
        assert given(z13) == [(WEB,)]


@pytest.mark.parametrize("trouble", ["captcha", "no Chrome", "no answer"])
async def test_an_account_that_could_not_be_checked_comes_back_by_itself(monkeypatch, tmp_path, quiet_captcha, trouble):  # noqa: F811
    """Somebody is signed in all the time. The page opens the banner once, so what comes after that must show in what it looks at."""
    async with with_chromes(monkeypatch, tmp_path) as (mac, z13, _, there):
        with z13:
            await node_peer.see_default(z13.app)
        assert account.ACCOUNT.logged_in is True
        if trouble == "captcha":
            captcha.CAPTCHA.block(600, "RGV587_ERROR")
        elif trouble == "no Chrome":
            await there.crash()
        else:
            there.tab().says = 503, {}
        await mac.ask(z13)
        banner = await z13.incoming()
        assert (await z13.call("POST", f"/requests/{banner['id']}/open", {}))["blocked_reason"]
        await asyncio.sleep(1)
        assert (await z13.view())["incoming"][0]["blocked_reason"] and account.ACCOUNT.logged_in is True
        if trouble == "captcha":
            captcha.CAPTCHA.unblock()
        elif trouble == "no Chrome":
            there.alive = True
            there.add_tab("https://chat.qwen.ai/")
        else:
            there.tab().says = None
        end = asyncio.get_running_loop().time() + 60
        while (row := (await z13.view())["incoming"][0])["blocked_reason"]:
            assert asyncio.get_running_loop().time() < end, row
            await asyncio.sleep(0.05)
        await z13.allow()
        assert given(z13) == [(WEB,)]


async def test_what_an_older_neura_allowed_is_used_without_an_update(pair, monkeypatch):  # noqa: F811
    mac, z13 = pair
    await by_code(mac, z13)
    real = wire.parse

    def parse(body):
        if HERE.get() is z13 and body["node"]["op"] in ("ask", "back", "leave"):
            raise InvalidRequest("op")
        return real(body)

    monkeypatch.setattr(wire, "parse", parse)
    [row] = z13.pairs()["inbound"]
    found = (await z13.call("POST", "/accounts", {}))["accounts"]
    chosen = [{key: a[key] for key in ("kind", "id", "stamp")} for a in found if a["stamp"]]
    await z13.call("POST", "/allow", {"device": row["id"], "accounts": chosen, "manage": False, "confirm": True})
    [device] = (await mac.call("POST", "/search", {}))["devices"]
    assert device["status"] == "allowed"
    body = await mac.call("POST", "", {"key": device["key"], "share_back": False})
    assert body["added"].startswith("node-") and states(mac, body) == {"Flow Z13": "online"}


# -- one card --------------------------------------------------------------------------------------------------------------------------------


async def not_allowed_any_more(mac, z13) -> list[dict]:
    """Both kinds were linked, and the person at the Flow Z13 took them back."""
    z13.login(code="code@example.com")
    await linked(mac, z13)
    await mac.until("online", 2)
    with z13:
        await asyncio.to_thread(link_api._drop_grant, z13.pairs()["inbound"][0]["id"])
    return await mac_sees(mac, "not_granted")


async def test_ask_again_is_shown_on_the_card_itself(pair):  # noqa: F811
    mac, z13 = pair
    cards = await not_allowed_any_more(mac, z13)
    body = await mac.call("POST", f"/{cards[0]['id']}/again", {})
    shown = mac.rows_of(body)
    assert [row["id"] for row in shown] == [card["id"] for card in cards]
    assert all(row["device"]["state"] == "waiting" and row["actions"] == ["cancel"] and "choose Allow there" in row["device"]["note"] for row in shown)
    await z13.incoming()

    shown = mac.rows_of(await mac.call("DELETE", f"/{cards[0]['id']}"))  # Cancel, by the card
    assert [(row["id"], row["device"]["state"]) for row in shown] == [(card["id"], "not_granted") for card in cards]
    assert (await z13.view())["incoming"] == []
    assert (await mac.call("DELETE", f"/{cards[0]['id']}", code=404))["code"] == "link_gone"

    await mac.call("POST", f"/{cards[1]['id']}/again", {})
    await z13.refuse()
    await eventually(lambda: not mac.links._out)
    shown = mac.rows_of(await mac.call("GET", "/ui/api/accounts"))
    assert [(row["id"], row["device"]["state"]) for row in shown] == [(card["id"], "not_granted") for card in cards]
    assert all("did not allow it" in row["device"]["note"] and "ask_again" in row["actions"] for row in shown)

    [block] = (await z13.view())["blocked"]
    await z13.call("DELETE", f"/blocked/{block['id']}")
    await mac.call("POST", f"/{cards[0]['id']}/again", {})
    with mac:
        assert len(await asyncio.to_thread(page.links)) == 1  # in the place of the refused one
    await z13.allow()
    assert [row["id"] for row in await mac.until("online", 2)] == [card["id"] for card in cards]
    await eventually(lambda: not mac.links._out)
    for card in cards:  # a page that is behind: that link is no more
        assert (await mac.call("DELETE", f"/{card['id']}", code=404))["code"] == "link_gone"
        assert (await mac.call("POST", f"/{card['id']}/confirm", {"same": False}, code=404))["code"] == "link_gone"
    assert len(await mac.until("online", 2)) == 2 and given(z13) == [(WEB, CODED)]


async def test_a_card_that_was_allowed_meanwhile_is_not_cancelled(pair, monkeypatch):  # noqa: F811
    """The page still shows that it waits."""
    mac, z13 = pair
    cards = await not_allowed_any_more(mac, z13)
    await mac.call("POST", f"/{cards[0]['id']}/again", {})
    await z13.incoming()

    async def nothing_yet(self, out):
        return []

    monkeypatch.setattr(link_api.Links, "_settle", nothing_yet)
    [out] = mac.links._out.values()
    async with out.lock:
        pass
    await z13.allow()
    with mac:
        assert (await client.status(mac.pairs()["outbound"][0]["id"], max_age=0))["state"] == "online"
    assert (await mac.call("DELETE", f"/{cards[0]['id']}", code=404))["code"] == "link_gone"
    assert list(mac.links._out.values()) == [out] and given(z13) == [(WEB, CODED)]


async def test_a_pairing_that_was_revoked_is_asked_on_its_card_with_a_number(pair):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    [card] = await mac.until("online")
    await z13.call("POST", PAIRING + "/revoke", {"id": z13.pairs()["inbound"][0]["id"]})
    await mac_sees(mac, "unpaired")
    await mac.call("POST", f"/{card['id']}/again", {})
    banner = await z13.incoming()
    [row] = await mac.until("waiting")
    assert row["id"] == card["id"] and row["device"]["number"] == banner["number"] is not None
    await mac.call("DELETE", f"/{card['id']}")
    assert (await z13.view())["incoming"] == [] and states(mac, await mac.call("GET", "/ui/api/accounts"))["Flow Z13"] == "unpaired"


async def test_a_stranger_with_the_same_name_has_a_row_of_its_own(pair, tmp_path):  # noqa: F811
    """And what is clicked on the card never reaches the stranger's link."""
    mac, z13 = pair
    cards = await not_allowed_any_more(mac, z13)
    evil = Impostor(tmp_path / "evil")
    await evil.start(mac.port)
    try:
        await mac.ask(evil)
        [row] = await mac.until("confirm")
        assert row["id"].startswith("l-") and row["device"]["number"] and row["label"] == "Flow Z13"
        rest = [r for r in mac.rows_of(mac.last) if r["id"] != row["id"]]
        assert [(r["id"], r["device"]["state"]) for r in rest] == [(card["id"], "not_granted") for card in cards]
        for path, body in (("", None), ("/confirm", {"same": True})):
            assert (await mac.call("DELETE" if body is None else "POST", f"/{cards[0]['id']}{path}", body, code=404))["code"] == "link_gone"
        assert [r["id"] for r in await mac.until("confirm")] == [row["id"]]
        await mac.call("POST", f"/{cards[0]['id']}/again", {})
        assert len(await mac.until("waiting", 2)) == 2 and [r["id"] for r in await mac.until("confirm")] == [row["id"]]
    finally:
        await evil.listener.close()


@pytest.mark.parametrize("device, pin, ours, theirs, same", [
    ("d-1", "ab", "d-1", "ab", True), (None, "ab", "d-1", "ab", True),
    (None, "cd", "d-1", "ab", False), ("d-2", "ab", "d-1", "ab", False), ("d-1", "cd", "d-1", "ab", False), (None, "", "d-1", "", False), ("d-1", "", "d-1", "ab", False),
])
def test_whose_a_link_is(device, pin, ours, theirs, same):
    row = page.Link("l-" + "1" * 12, "browser", "Flow Z13", "waiting", address="127.0.0.2:5000", pin=pin, device=device)
    assert page.belongs(row, ours, theirs) is same


# -- tries that were none ---------------------------------------------------------------------------------------------------------------------


async def test_after_a_restart_one_can_ask_at_once(pair):  # noqa: F811
    mac, z13 = pair
    added = (await mac.ask(z13))["added"]
    await z13.incoming()
    await mac.restart()
    assert (await z13.view())["incoming"] == []
    await mac.until("expired")
    await mac.call("POST", f"/{added}/again", {})
    assert (await z13.incoming())["number"] and [row["id"] for row in await mac.until("waiting")] == [added]


async def test_a_refused_question_is_no_try(pair, monkeypatch):  # noqa: F811
    _, z13 = pair
    first = Asker(z13)
    await first.asked()
    used = len(z13.links.tries._made) if hasattr(z13.links, "tries") else 1
    assert [await Asker(z13).ask() for _ in range(5)] == [409] * 5
    monkeypatch.setattr(link, "ALIVE_SECONDS", 0.0)
    assert [await Asker(z13).ask() for _ in range(3)] == [200, 200, 429]  # three in all, as before
    assert used == 1 and len(z13.links.tries._made) == 3
