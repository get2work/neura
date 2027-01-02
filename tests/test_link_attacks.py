"""What a review of linking found: a Cancel that did not hold, logins nobody offered, tries without end, a third computer's key, places
that a silent one holds. Two apps over real TLS, as in test_link_flow.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import ssl
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from account_fakes import ID_A, LoginChrome, browser_account, configure, fast_browsers
from link_fakes import HERE, NETWORK, Computer, post, two
from qwen_proxy import accounts
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.browser import BrowserTransport
from qwen_proxy.client import QwenClient
from qwen_proxy.local import link, pair_network, pairing
from qwen_proxy.nodes import client, page, store, wire
from qwen_proxy.server import accounts_api, link_api, node_peer
from qwen_proxy.settings import Settings, set_settings
from test_b_browser import Resp, quiet_captcha  # noqa: F401  (autouse fixture)
from test_integration_chat import fresh_state, qwen_sse  # noqa: F401  (autouse fixture)
from test_link_flow import CODED, PAIRING, WEB, by_code, given, linked, log_is_clean, pair, sees, states  # noqa: F401  (fixtures)
from test_link_listener import Asker, here  # noqa: F401  (fixture)
from test_moving import chat_limit


async def eventually(condition, seconds: float = 60) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


@pytest.fixture
async def third(pair, tmp_path):  # noqa: F811
    found = Computer("Third", "127.0.0.4", tmp_path / "third")
    found.port = pair[0].port
    await found.start()
    await found.listens()
    yield found
    await found.stop()


class Hole:
    """The computer sleeps behind the tunnel: a connection opens, and nothing ever comes. At the end all of them are lost."""

    def __init__(self, computer) -> None:
        self.computer, self.hit, self.writers = computer, asyncio.Event(), []

    async def __aenter__(self):
        self.rows, self.computer.rows = self.computer.rows, []
        await self.computer.listens(False)

        async def hold(reader, writer):
            self.writers.append(writer)
            self.hit.set()
            await asyncio.sleep(3600)

        self.server = await asyncio.start_server(hold, self.computer.address, self.computer.port)
        return self

    async def __aexit__(self, *_):
        self.server.close()
        for writer in self.writers:
            writer.transport.abort()
        self.computer.rows = self.rows
        await self.computer.listens()


# -- Cancel is the last word -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("known", [False, True])
async def test_a_cancel_holds_while_the_other_one_sleeps(pair, known):  # noqa: F811
    """And its later Allow, which wants the accounts here in return, brings nothing."""
    mac, z13 = pair
    if known:  # by a link, so at the same port
        await linked(mac, z13)
        [row] = await mac.until("online")
        await mac.call("DELETE", f"/ui/api/accounts/{row['id']}", {})
    added = (await mac.ask(z13, share_back=True))["added"]
    await z13.incoming()
    async with Hole(z13) as hole:
        await asyncio.wait_for(hole.hit.wait(), 60)
        assert mac.rows_of(await mac.call("DELETE", f"/{added}")) == []
    await asyncio.sleep(0.5)  # the question that was under way has failed by now
    assert mac.rows_of(await mac.call("GET", "/ui/api/accounts")) == [] and added not in mac.links._out
    await z13.allow(back=True)
    await asyncio.sleep(0.5)
    assert not any(given(mac)) and mac.rows_of(await mac.call("GET", "/ui/api/accounts")) == [] and (await mac.view())["incoming"] == []
    await mac.restart()
    await asyncio.sleep(0.3)
    assert not any(given(mac)) and mac.rows_of(await mac.call("GET", "/ui/api/accounts")) == []


POINTS = [(link, "post"), (pairing.Pairing, "adopt"), (client, "ask"), (client, "status"), (accounts_api, "joined"),
          (link_api.Links, "_default_logins"), (pairing.Pairing, "admit"), (link_api.Links, "_give_back"), (link_api.nodes_api, "_finish")]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("where, name", POINTS, ids=[name for _, name in POINTS])
@pytest.mark.parametrize("known", [False, True])
async def test_a_cancel_holds_at_each_place_where_the_link_waits(pair, monkeypatch, where, name, when, known):  # noqa: F811
    """Both want both ways. Cancel comes at the first such wait after the other side allowed it."""
    mac, z13 = pair
    if known:
        if name in ("post", "adopt"):
            pytest.skip("two that are paired do not need it")
        await by_code(mac, z13)
    armed, cancels, real = asyncio.Event(), [], getattr(where, name)

    async def cancel() -> None:
        cancels.append(asyncio.create_task(mac.call("DELETE", f"/{added}")))
        await asyncio.sleep(0.05)  # it waits for nothing that the link holds, but for what is being saved

    async def waits(*args, **more):
        mine = armed.is_set() and not cancels and HERE.get(None) is mac
        if mine and when == "before":
            await cancel()
        try:
            return await real(*args, **more)
        finally:
            if mine and when == "after":
                await cancel()

    gives, give = [], link_api._give

    def gave(*args):
        if HERE.get() is mac:
            gives.append(args)
        return give(*args)

    monkeypatch.setattr(where, name, waits)
    monkeypatch.setattr(link_api, "_give", gave)
    added = (await mac.ask(z13, share_back=True))["added"]
    if known:
        banner = await z13.incoming()
        banner = await z13.call("POST", f"/requests/{banner['id']}/open", {})
        armed.set()
        with z13:  # the Cancel can come first, and then there is nothing to allow any more
            reply = await z13.http.post(f"/ui/api/link/requests/{banner['id']}", headers=z13.safe, json={
                "answer": "allow", "manage": True, "back": True, "confirm": True,
                "accounts": [{key: a[key] for key in ("kind", "id", "stamp")} for a in banner["accounts"] if a["stamp"]]})
        assert reply.status_code == 200 or cancels
    else:
        await z13.allow(back=True)
        await mac.until("confirm")
        armed.set()
        with mac:
            await mac.http.post(f"/ui/api/link/{added}/confirm", json={"same": True}, headers=mac.safe)
    await eventually(lambda: cancels)
    await asyncio.wait_for(asyncio.gather(*cancels), 60)
    armed.clear()
    await asyncio.sleep(0.6)
    assert name != "admit" or gives == []  # not even for a moment
    for again in (False, True):
        if again:
            await mac.restart()
            await asyncio.sleep(0.3)
        assert mac.rows_of(await mac.call("GET", "/ui/api/accounts")) == [], "shown or used"
        assert not any(given(mac)) and (await mac.view())["incoming"] == [], "given"
    assert mac.file("nodes.json").get("members", []) == [] and not mac.links._out


async def test_a_cancel_from_a_page_that_is_behind_undoes_the_link(pair):  # noqa: F811
    mac, z13 = pair
    await mac.ask(z13, share_back=True)
    await z13.allow(back=True)
    [row] = await mac.until("confirm")
    await mac.call("POST", f"/{row['id']}/confirm", {"same": True})
    await eventually(lambda: any(given(mac)))
    await mac.call("DELETE", f"/{row['id']}")
    assert mac.rows_of(await mac.call("GET", "/ui/api/accounts")) == [] and not any(given(mac)) and not any(given(z13))


async def test_a_cancel_that_the_disk_refused_can_be_chosen_again(pair, monkeypatch):  # noqa: F811
    mac, z13 = pair
    await mac.ask(z13, share_back=True)
    await z13.allow(back=True)
    [row] = await mac.until("confirm")
    await mac.call("POST", f"/{row['id']}/confirm", {"same": True})
    await eventually(lambda: any(given(mac)))
    real, full = link_api.places.change, [True]

    def change(*args, **more):
        if full and HERE.get() is mac:
            raise pairing._error(pairing._STORAGE, 503)
        return real(*args, **more)

    monkeypatch.setattr(link_api.places, "change", change)
    await mac.call("DELETE", f"/{row['id']}", code=503)
    assert not any(given(mac))
    full.clear()
    await mac.call("DELETE", f"/{row['id']}")
    assert mac.rows_of(await mac.call("GET", "/ui/api/accounts")) == [] and not any(given(z13))


async def test_a_cancel_is_known_to_the_file_and_to_who_still_writes(pair):  # noqa: F811
    mac, z13 = pair
    added = (await mac.ask(z13))["added"]
    out = mac.links._out[added]
    await mac.call("DELETE", f"/{added}")
    with mac:
        assert await asyncio.to_thread(page.change_link, out.row) is False and await asyncio.to_thread(page.links) == ()
        with pytest.raises(link_api.ProviderError):  # also when there is nothing new to write
            await mac.links._show(out)
    assert mac.links._out == {}


async def test_a_cancel_keeps_what_was_used_before(pair):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    [account] = await mac.until("online")
    await mac.ask(z13)
    link_id = list(mac.links._done)[-1]
    await mac.call("DELETE", f"/{link_id}")
    assert [row["id"] for row in await mac.until("online")] == [account["id"]] and given(z13) == [(WEB,)]


async def test_a_kind_that_was_taken_off_the_page_does_not_come_by_itself(pair, monkeypatch):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    [row] = await mac.until("missing")
    real, gate, gone = client.status, asyncio.Event(), asyncio.Event()

    async def status(device, **more):
        found = await real(device, **more)
        if HERE.get(None) is mac and not gate.is_set() and any(a["kind"] == "code" for a in (found["status"] or {"accounts": ()})["accounts"]):
            gate.set()
            await mac.call("DELETE", f"/{row['id']}")
            gone.set()
        return found

    monkeypatch.setattr(client, "status", status)
    z13.login(code="code@example.com")
    await z13.allow()
    await asyncio.wait_for(gone.wait(), 30)
    await asyncio.sleep(0.6)
    assert states(mac, await mac.call("GET", "/ui/api/accounts")) == {"Flow Z13": "online"}


async def test_a_kind_that_is_taken_off_the_page_at_that_very_moment_does_not_come(pair, monkeypatch):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    [row] = await mac.until("missing")
    real, taken = page.drop_links, []

    def drop_links(*ids):
        if HERE.get() is mac and ids == (row["id"],) and not taken:
            taken.append(real(*ids))  # the click was a little faster
        return real(*ids)

    monkeypatch.setattr(page, "drop_links", drop_links)
    z13.login(code="code@example.com")
    await z13.allow()
    await eventually(lambda: taken)
    await asyncio.sleep(0.6)
    assert states(mac, await mac.call("GET", "/ui/api/accounts")) == {"Flow Z13": "online"}


async def test_who_left_takes_the_wish_for_the_way_back_along(pair):  # noqa: F811
    """The computer that was let in gives up before it lets this one in."""
    mac, z13 = pair
    await by_code(mac, z13)
    await mac.ask(z13)
    banner = await z13.incoming()
    await mac.call("DELETE", f"/{next(iter(mac.links._out))}")
    await eventually(lambda: not z13.links.inbox.waiting())
    assert (await z13.call("POST", f"/requests/{banner['id']}/open", {}, code=404))["code"] == "link_gone"
    device = mac.pairs()["outbound"][0]["id"]
    with mac:
        await client.ask(device, wire.ask_request(False), sends=False)
        await z13.allow(back=True)
        assert [row["device"]["state"] for row in await z13.until("waiting")] == ["waiting"]
        await client.ask(device, wire.leave_request(), sends=False)
    await sees(z13)
    assert not z13.links._out and not any(given(z13))


# -- only the logins that were offered ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["a restart", "nobody then", "another than was known"])
async def test_the_tick_gives_no_login_that_was_not_there_at_the_click(pair, case):  # noqa: F811
    mac, z13 = pair
    await by_code(mac, z13)
    if case == "nobody then":
        mac.web = None
    if case == "another than was known":
        with mac:
            await asyncio.to_thread(accounts.note_default_login, "before@example.com")
    await mac.ask(z13, share_back=True)
    banner = await z13.incoming()
    await eventually(lambda: mac.asked)
    await asyncio.sleep(0.2)
    if case == "a restart":
        await mac.restart()
    if case != "another than was known":
        mac.login(web="another@example.com")
    if case == "a restart":  # and Neura knows that one by now
        with mac:
            await asyncio.to_thread(accounts.note_default_login, "another@example.com")
    await z13.allow(banner, back=True)
    asked = await mac.incoming()
    assert asked["name"] == "Flow Z13" and mac.pairs()["inbound"] == []  # no key either
    await mac.allow(asked)
    await eventually(lambda: (WEB,) in given(mac))


async def test_a_login_that_came_since_is_not_given_with_the_others(pair):  # noqa: F811
    mac, z13 = pair
    await by_code(mac, z13)
    await mac.ask(z13, share_back=True)
    banner = await z13.incoming()
    await asyncio.wait_for(asyncio.shield(next(iter(mac.links._out.values())).logins), 60)
    mac.login(code="code@example.com")
    await z13.allow(banner, back=True)
    await eventually(lambda: any(given(mac)))
    assert given(mac) == [(WEB,)]
    assert (await mac.incoming())["add_to"] and CODED not in given(mac)[0]


# -- how often the number can be tried ---------------------------------------------------------------------------------------------------


async def test_a_flood_gets_few_numbers_and_leaves_who_is_linked_alone(pair, third):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    answers = []
    for n in range(10, 90):  # a hub has every address. None of them is ever shown to the person
        asker = Asker(z13, f"127.0.0.{n}")
        answers.append(await asker.ask())
        if answers[-1] == 200:
            await asker.wait(nonce="0" * 64)
    assert answers.count(200) == link.TRIES[0][0] - 1 and answers.count(429) == 80 - answers.count(200)  # with that of the Mac
    assert "use a code" in (await z13.view())["problem"] and (await z13.view())["incoming"] == []
    error = await third.ask(z13, code=429)
    assert error["code"] == "link_rate" and "Use a code" in error["message"]
    device = mac.pairs()["outbound"][0]["id"]
    with mac:
        assert (await client.status(device, max_age=0))["state"] == "online"
    await z13.restart()
    assert await Asker(z13, "127.0.0.99").ask() == 429
    found = (await z13.call("POST", "/accounts", {}))["accounts"]
    made = await z13.call("POST", "/code", {"accounts": [{key: a[key] for key in ("kind", "id", "stamp")} for a in found if a["stamp"]],
                                            "manage": False, "confirm": True})
    await third.call("POST", "", {"code": made["code"], "share_back": False})
    await third.until("online")


def test_the_chance_of_a_whole_day(monkeypatch):
    now = {"time": 1e9, "monotonic": 50.0}
    monkeypatch.setattr(link, "time", SimpleNamespace(time=lambda: now["time"], monotonic=lambda: now["monotonic"]))

    def go(seconds):
        now["time"] += seconds
        now["monotonic"] += seconds

    tries, made, worst = link.Tries(), [], 0
    for _ in range(3 * 24 * 6):  # every 10 minutes for three days, as many as there are, with a restart in between
        while not tries.full():
            tries.add()
            made.append(now["time"])
        worst = max(worst, sum(at > now["time"] - 86400 for at in made))
        go(600)
        tries = link.Tries(tries.times())
    assert worst == link.TRIES[1][0] and worst * 3 / 10**6 < 1 / 1000  # also against three numbers that this person's own tries show
    assert len(made) > 2 * worst


def test_no_clock_gives_new_tries(monkeypatch):
    now = {"time": 1e9, "monotonic": 50.0}
    monkeypatch.setattr(link, "time", SimpleNamespace(time=lambda: now["time"], monotonic=lambda: now["monotonic"]))
    tries = link.Tries()
    for _ in range(link.TRIES[0][0]):
        tries.add()
    now["time"] += 10 * 86400  # put forward
    assert tries.full()
    now["time"] -= 20 * 86400
    now["monotonic"] += 2 * 86400
    assert tries.full() and link.Tries(tries.times()).full()
    now["time"] += 20 * 86400
    assert not tries.full()


# -- another network ----------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("rows", [[("tun0", "127.0.0.6")], [("wg0", "127.0.0.6")], [("wg3", "127.0.0.2")]])
async def test_another_connection_than_the_confirmed_one_is_asked_about(here, rows):  # noqa: F811
    here.rows = rows
    await here.listens(False)
    await asyncio.sleep(0.5)
    shown = await here.view()
    [choice] = shown["network_choices"]
    assert not shown["listening"] and shown["network"] is None and "not the one you confirmed" in shown["problem"]
    assert (choice["interface"], choice["address"]) == rows[0]
    assert (await here.call("POST", "/search", {}, code=409))["code"] == "link_no_network"
    shown = await here.call("PUT", "/settings", choice)
    assert shown["problem"] is None and shown["network"] == NETWORK
    await here.listens()
    assert here.links.tunnel.address == rows[0][1]


async def test_of_two_with_one_range_the_person_says_which(here):  # noqa: F811
    here.rows = [("tun0", "127.0.0.6"), ("tun1", "127.0.0.7")]
    await here.listens(False)
    await here.call("PUT", "/settings", {"network": NETWORK}, code=409)
    await here.call("PUT", "/settings", {"network": NETWORK, "interface": "tun1", "address": "127.0.0.6"}, code=409)
    await here.call("PUT", "/settings", {"network": NETWORK, "interface": "tun1"})
    await here.listens()
    assert here.links.tunnel.address == "127.0.0.7"


# -- the key of a third one -----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["made up", "its own there"])
async def test_nobody_replaces_the_key_for_a_third_computer(pair, third, key):  # noqa: F811
    """Who was let in names the certificate of a third one, and passes on all that one says; also with a key that is good there."""
    _, z13 = pair
    await linked(z13, third)
    await z13.until("online")
    before, source, token = z13.pairs()["outbound"], "127.0.0.9", secrets.token_hex(32)
    if key == "its own there":
        friend = Asker(third, source)
        await third.allow(await friend.asked())
        token = (await friend.wait())[1]["token"]
    evil = Asker(z13, source, "Evil")
    await z13.allow(await evil.asked(), back=True)

    async def passes_on(reader, writer):
        to_reader, to_writer = await asyncio.open_connection(third.address, third.port)

        async def copy(a, b):
            try:
                while data := await a.read(65536):
                    b.write(data)
                    await b.drain()
            finally:
                b.close()
        await asyncio.gather(copy(reader, to_writer), copy(to_reader, writer), return_exceptions=True)

    relay = await asyncio.start_server(passes_on, source, 0)
    try:
        status, _ = await evil.post("/back", {"id": evil.id, "nonce": evil.nonce, "token": token, "sha256": third.links.pin,
                                              "port": relay.sockets[0].getsockname()[1]})
    finally:
        relay.close()
    assert status == 403 and z13.pairs()["outbound"] == before and (WEB,) in given(third)
    with z13:
        assert (await client.status(before[0]["id"], max_age=0))["state"] == "online"


async def test_a_key_is_only_confirmed_to_whom_it_goes(pair):  # noqa: F811
    mac, _ = pair
    mac.links._giving["ab" * 32] = "cd" * 32
    for body, status in (({"digest": "ab" * 32, "sha256": "cd" * 32}, 200), ({"digest": "ab" * 32, "sha256": "ce" * 32}, 403),
                         ({"digest": "ac" * 32, "sha256": "cd" * 32}, 403), ({"digest": "x", "sha256": "cd" * 32}, 400), ({}, 400)):
        assert (await post(mac.port, "/prove", body, to=mac.address, source="127.0.0.9"))[0] == status


async def test_the_way_back_to_a_computer_that_is_known_takes_the_new_key(pair):  # noqa: F811
    """z13 uses the Mac already; then the Mac links with it and both want both ways."""
    mac, z13 = pair
    await linked(z13, mac)
    [old] = z13.pairs()["outbound"]
    await linked(mac, z13, back=True, share_back=True)
    await eventually(lambda: z13.pairs()["outbound"][0]["token"] != old["token"])
    [new] = z13.pairs()["outbound"]
    assert new["id"] == old["id"]
    await z13.until("online")
    await eventually(lambda: sorted(given(mac)) == [(), (WEB,)])  # the old permission has no key any more, and is gone


# -- places ---------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("sources", [["127.0.0.9"], [f"127.0.0.{n}" for n in range(9, 15)], ["127.0.0.1"]], ids=["one", "six", "behind the same hub"])
@pytest.mark.parametrize("says", [None, b"", b"POST /ask HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 200\r\n\r\n{"],
                         ids=["no handshake", "nothing", "half a request"])
async def test_silent_connections_shut_nobody_out(pair, sources, says):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    held = []
    try:
        for n in range(48):
            held.append((await asyncio.open_connection(z13.address, z13.port, ssl=None if says is None else context,
                                                       local_addr=(sources[n % len(sources)], 0)))[1])
            held[-1].write(says or b"")
        await asyncio.sleep(0.2)
        assert (await post(z13.port, "/hello", {}, source="127.0.0.8"))[0] == 200
        with mac:
            for _ in range(5):
                assert (await client.status(mac.pairs()["outbound"][0]["id"], max_age=0))["state"] == "online"
        assert len(z13.links._listener._unread) <= (6 if len(sources) == 1 else 16)
    finally:
        for writer in held:
            writer.transport.abort()


async def test_who_waits_for_an_answer_is_no_silent_one(here, monkeypatch):  # noqa: F811
    real, came, go = link_api.Links._hello, asyncio.Event(), asyncio.Event()

    async def hello(self, source, body):
        came.set()
        await go.wait()
        return await real(self, source, body)

    monkeypatch.setattr(link_api.Links, "_hello", hello)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    asked, held = asyncio.create_task(post(here.port, "/hello", {}, to=here.address, source="127.0.0.9")), []
    try:
        await asyncio.wait_for(came.wait(), 60)
        for _ in range(12):
            held.append((await asyncio.open_connection(here.address, here.port, ssl=context, local_addr=("127.0.0.9", 0)))[1])
        await asyncio.sleep(0.2)
        go.set()
        assert (await asked)[0] == 200
    finally:
        for writer in held:
            writer.transport.abort()


@pytest.mark.parametrize("what", ["no handshake", "no request", "half a request"])
async def test_a_silent_connection_ends_soon(here, monkeypatch, what):  # noqa: F811
    for name in ("_HEADER_SECONDS", "_BODY_SECONDS"):
        monkeypatch.setattr(pair_network, name, 0.3, raising=False)
    context = None
    if what != "no handshake":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    reader, writer = await asyncio.open_connection(here.address, here.port, ssl=context, local_addr=("127.0.0.9", 0))
    if what == "half a request":
        writer.write(b"POST /ask HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 200\r\n\r\n{")
    began = time.monotonic()
    try:
        async with asyncio.timeout(20):
            await reader.read()
    except OSError:
        pass
    finally:
        writer.transport.abort()
    assert time.monotonic() - began < (6 if what == "no handshake" else 3) and pair_network._HANDSHAKE_SECONDS == 3
    await eventually(lambda: not here.links._listener._unread)


# -- what stays behind ------------------------------------------------------------------------------------------------------------------------


async def test_off_is_off_once_nobody_may_do_anything(pair):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    [row] = await mac.until("online")
    await mac.call("DELETE", f"/ui/api/accounts/{row['id']}", {})
    assert not any(given(z13))
    device = mac.pairs()["outbound"][0]["id"]
    with z13:
        await asyncio.to_thread(page.set_discoverable, False)
    with mac:  # before the listener has seen it
        with contextlib.suppress(client.NodeUnavailable, client.NodeRevoked):
            assert (await client.ask(device, wire.ask_request(False), sends=False))["state"] == "denied"
    assert (await z13.view())["incoming"] == []
    await z13.call("PUT", "/settings", {"discoverable": False})
    await z13.listens(False)
    assert not (await z13.view())["listening"]


async def test_off_stays_open_for_a_right_of_any_kind(pair):  # noqa: F811
    mac, z13 = pair
    await by_code(mac, z13)
    [row] = z13.pairs()["inbound"]
    await z13.call("PUT", "/settings", {"discoverable": False})
    await z13.listens(False)
    flags = {"allow_inference": True, "allow_management": False, "allow_automatic": False}
    await z13.call("POST", PAIRING + "/permissions", {"id": row["id"], "grants": flags, "expected": dict.fromkeys(flags, False)})
    await z13.listens()


@pytest.mark.parametrize("end", ["no", "silence"])
async def test_a_permission_nobody_used_goes_also_after_a_restart(pair, end):  # noqa: F811
    mac, z13 = pair
    await mac.ask(z13)
    await z13.allow()
    [row] = await mac.until("confirm")
    await z13.restart()
    assert given(z13) == [(WEB,)]
    if end == "no":
        await mac.call("POST", f"/{row['id']}/confirm", {"same": False})
        await eventually(lambda: not any(given(z13)))
    else:
        [(_, until)] = z13.links._unused.values()
        assert 3000 < until.left() <= 3600
        until._end = 0
    await eventually(lambda: not z13.pairs()["inbound"] and z13.file("nodes-page.json")["unused"] == {})
    assert (await z13.view())["computers"] == []


async def test_a_permission_that_cannot_be_taken_back_is_tried_again(pair, monkeypatch):  # noqa: F811
    mac, z13 = pair
    await mac.ask(z13)
    await z13.allow()
    [row] = await mac.until("confirm")
    real, tries = pairing.Pairing.revoke, []

    async def revoke(self, pair_id):
        tries.append(pair_id)
        if len(tries) < 3:
            raise pairing._error(pairing._STORAGE, 503)
        return await real(self, pair_id)

    monkeypatch.setattr(pairing.Pairing, "revoke", revoke)
    await mac.call("POST", f"/{row['id']}/confirm", {"same": False})
    await eventually(lambda: not z13.pairs()["inbound"] and z13.file("nodes-page.json").get("unused", {}) == {})
    assert len(tries) == 3 and not z13.links._owed


async def test_a_start_survives_pairings_that_cannot_be_read(pair, monkeypatch):  # noqa: F811
    mac, z13 = pair
    await mac.ask(z13)
    await z13.allow()
    real, blind = pairing.pair_store.read, [True]

    def read():
        if blind and HERE.get() is z13:
            blind.clear()
            raise pairing._error(pairing._STORAGE, 503)
        return real()

    await mac.until("confirm")
    with z13:
        await link_api.stop(z13.app)
        link_api.mount(z13.app)
        monkeypatch.setattr(link_api.pair_store, "read", read)
        await link_api.start(z13.app)
    await z13.listens()


async def test_a_permission_that_was_used_stays_after_a_restart(pair):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    assert z13.file("nodes-page.json")["unused"] == {}
    await z13.restart()
    assert not z13.links._unused and given(z13) == [(WEB,)]


@pytest.mark.parametrize("how", ["page", "unseen", "unseen, and clicked"])
async def test_the_question_of_a_pairing_that_is_gone_goes(pair, how, monkeypatch):  # noqa: F811
    mac, z13 = pair
    await by_code(mac, z13)
    await mac.ask(z13)
    banner = await z13.incoming()
    [row] = z13.pairs()["inbound"]
    if how == "page":
        await z13.call("POST", PAIRING + "/revoke", {"id": row["id"]})
    else:  # by another process
        if how == "unseen, and clicked":  # before the next look
            monkeypatch.setattr(link_api, "LOOK_SECONDS", 600.0)
            await asyncio.sleep(0.5)
        with z13:
            await asyncio.to_thread(pairing.pair_store.mutate, lambda data: data["inbound"].clear())
        if how == "unseen":
            await eventually(lambda: not z13.links.inbox.waiting())
            return
        shown = await z13.call("POST", f"/requests/{banner['id']}/open", {})
        chosen = [{key: a[key] for key in ("kind", "id", "stamp")} for a in shown["accounts"] if a["stamp"]]
        await z13.call("POST", f"/requests/{banner['id']}", {"answer": "allow", "accounts": chosen, "manage": True, "back": False, "confirm": True},
                       code=404)
    assert (await z13.view())["incoming"] == [] and link_api.waiting(z13.app) == 0


async def test_the_page_keeps_certificates_and_reads_a_file_without_them(here):  # noqa: F811
    device, pin, path = "d-" + "1" * 32, "ab" * 32, here.home / "local-pairing" / "nodes-page.json"
    with here:
        page.edit(lambda held: replace(held, pins={device: pin}))
        found = page.read()
        assert found.pins == {device: pin} and pin not in repr(found)
        data = json.loads(path.read_text(encoding="utf-8"))
        for pins in ([], {"x": pin}, {device: "ab"}, {device: None}):
            path.write_text(json.dumps({**data, "pins": pins}), encoding="utf-8")
            assert page.read().damaged
        path.write_text(json.dumps({key: value for key, value in data.items() if key != "pins"}), encoding="utf-8")
        assert page.read() == replace(found, pins={})


async def test_asking_and_leaving_again_and_again_takes_one_place(pair):  # noqa: F811
    mac, z13 = pair
    await linked(mac, z13)
    device = mac.pairs()["outbound"][0]["id"]
    with mac:
        for _ in range(20):
            await client.ask(device, wire.leave_request(), sends=False)
            await client.ask(device, wire.ask_request(False), sends=False)
    assert len(z13.links.inbox.requests) <= 3 and len((await z13.view())["incoming"]) == 1


# -- the way out of this computer -----------------------------------------------------------------------------------------------------------


def test_only_what_the_tunnel_leads_to(monkeypatch):
    """Linux and macOS choose the interface by the destination, also for a connection that is bound to the tunnel's address."""
    ways = {"10.77.0.6": "10.77.0.5", "10.77.0.7": "192.168.1.20", "10.77.0.8": None, "10.77.0.9": "10.77.1.5", "10.77.0.10": "192.168.1.20"}
    monkeypatch.setattr(link, "_way", ways.get)
    monkeypatch.setattr(pair_network, "interfaces", lambda: [("wg0", "10.77.0.5"), ("wg0", "10.77.1.5"), ("Ethernet", "192.168.1.20")])
    assert link.leaving_by("10.77.0.5", ways) == ["10.77.0.6", "10.77.0.9"]
    monkeypatch.setattr(pair_network, "interfaces", lambda: [])
    assert link.leaving_by("10.77.0.5", ways) == ["10.77.0.6"]


def test_the_way_is_what_this_system_says():
    assert link._way("127.0.0.1") == "127.0.0.1"


async def test_nothing_is_opened_to_an_address_that_leads_elsewhere(monkeypatch):
    opened = Mock(side_effect=AssertionError("a connection"))
    monkeypatch.setattr(asyncio, "open_connection", opened)
    monkeypatch.setattr(link.aiohttp, "ClientSession", opened)
    monkeypatch.setattr(link, "leaving_by", lambda source, addresses: [])
    for asks in (link.certificate("10.77.0.7", 47873, "10.77.0.5"), link.post("10.77.0.7", 47873, "ab" * 32, "/hello", {}, "10.77.0.5")):
        with pytest.raises(link.LinkError):
            await asks
    opened.assert_not_called()


async def test_the_search_leaves_out_what_the_tunnel_does_not_lead_to(pair, monkeypatch):  # noqa: F811
    mac, z13 = pair
    asked, real = [], link.certificate

    async def certificate(address, *args):
        asked.append(address)
        return await real(address, *args)

    monkeypatch.setattr(link, "certificate", certificate)
    mac.routed = lambda address: address in ("127.0.0.2", "127.0.0.3")
    found = await mac.call("POST", "/search", {})
    assert [row["name"] for row in found["devices"]] == ["Flow Z13"] and sorted(asked) == ["127.0.0.2", "127.0.0.3"]
    mac.routed, mac.links._found = lambda address: False, None
    asked.clear()
    found = await mac.call("POST", "/search", {})
    assert found["devices"] == [] and "does not send 127.0.0.0/24 through WireGuard" in found["problem"] and "use a code" in found["problem"]
    assert (await mac.ask(z13, code=409))["code"] == "link_not_routed" and asked == []


# -- a permission that is taken back while it is used -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["permission", "pairing"])
async def test_an_answer_that_runs_ends_at_once(monkeypatch, tmp_path, quiet_captcha, how):  # noqa: F811
    """The Mac's turn is being answered by the account on the Flow Z13 when the person there takes the permission back."""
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
            begun = asyncio.Event()

            def half(args):
                begun.set()
                return Resp(ct="text/event-stream", chunks=[qwen_sse("half").split('data: {"response_id": "resp-1", "usage"')[0]], stall=True)

            work.routes["/api/v2/chat/completions"] = half
            with mac:
                turn = asyncio.create_task(mac.http.post("/v1/chat/completions", json={"model": "qwen4-max", "messages": [{"role": "user", "content": "hi"}]}))
            await asyncio.wait_for(begun.wait(), 30)
            await asyncio.sleep(0.5)
            assert not turn.done()
            [pair_row] = z13.pairs()["inbound"]
            took = time.monotonic()
            if how == "pairing":
                await z13.call("POST", PAIRING + "/revoke", {"id": pair_row["id"]})
            else:
                with z13:
                    expected = (await asyncio.to_thread(store.grants, pair_row["id"])).expected
                await z13.call("PUT", "/ui/api/nodes/grant", {"device": pair_row["id"], "use": [], "manage": [], "tools": [], "expected": expected,
                                                              "logins": [], "confirm": True})
            reply = await asyncio.wait_for(turn, 60)
            assert time.monotonic() - took < 5 and reply.status_code >= 400, reply.text
            await eventually(lambda: work.tab().aborted)
            assert not any(given(z13))
            for computer in (mac, z13):
                with computer:
                    await node_peer.close(computer.app)
        await backend.close()
        await RUNTIMES.close()
    client.clear()
