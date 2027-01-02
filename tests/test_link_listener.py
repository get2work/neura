"""What the link listener says to another computer of the WireGuard network, and to whom (server/link_api.py, local/link.py), by raw
requests over real TLS. Everything that nobody asked for, comes twice, late, or from elsewhere."""

from __future__ import annotations

import asyncio
import ipaddress
import secrets
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from link_fakes import BASE, LINK, NETWORK, post, two
from qwen_proxy import accounts
from qwen_proxy.local import devices, link, pair_network
from qwen_proxy.nodes import client, page, store, wire
from qwen_proxy.server import link_api
from qwen_proxy.settings import Settings, get_settings, set_settings
from test_integration_chat import fresh_state  # noqa: F401  (autouse fixture)

GRANT = ("browser", "default")


@pytest.fixture
async def here(monkeypatch, tmp_path):
    """The Flow Z13, which listens; the test is the other computer, and can come from any loopback address."""
    client.clear()
    async with two(monkeypatch, tmp_path, start=False) as (_, z13):
        await z13.start()
        await z13.listens()
        yield z13
    client.clear()


class Asker:
    """Another computer that asks."""

    def __init__(self, computer, source: str = "127.0.0.9", name: str = "Mac mini") -> None:
        self.computer, self.source, self.name = computer, source, name
        self.nonce = secrets.token_hex(32)

    async def post(self, path, body, **more):
        return await post(self.computer.port, path, body, **{"to": self.computer.address, "source": self.source, **more})

    async def ask(self, **more) -> int:
        status, reply = await self.post("/ask", {"name": self.name, "commit": link.commitment(self.nonce), "share_back": False, **more})
        if status == 200:
            assert reply.keys() == {"id", "nonce"}
            self.id, self.theirs = reply["id"], reply["nonce"]
        return status

    async def wait(self, **more):
        return await self.post("/wait", {"id": self.id, "nonce": self.nonce, **more})

    async def asked(self) -> dict:
        """The whole way until the person is asked; the banner."""
        assert await self.ask() == 200
        assert (await self.wait())[0] == 200
        return next(row for row in (await self.computer.view())["incoming"] if row["address"] == self.source)


# -- who may ask, and what is said -----------------------------------------------------------------------------------------


async def test_hello_says_the_name_and_nothing_else(here):
    assert await post(here.port, "/hello", {}, source="127.0.0.9") == (200, {"neura": 1, "name": "Flow Z13"})
    for path in ("/", "/pair", "/hello/", "/hello?x=1", "/ui", "/ui/api/link", "/health", "/v1/chat/completions"):
        assert (await post(here.port, path, {}, source="127.0.0.9"))[0] == 404, path
    for body in ({"x": 1}, [], b"{", b'{"a":1,"a":2}'):
        assert (await post(here.port, "/hello", body, source="127.0.0.10"))[0] == 400
    assert (await post(here.port, "/ask", {"name": "x" * 20_000, "commit": "0" * 64, "share_back": False}, source="127.0.0.11"))[0] == 413
    for header in ("Origin", "Cookie", "X-Forwarded-For", "Authorization", devices.PEER_HEADER):
        assert (await post(here.port, "/hello", {}, source="127.0.0.12", headers={header: "x"}))[0] == 403


@pytest.mark.parametrize("source", ["127.0.1.9", "127.9.0.1", "127.0.0.255"])
async def test_an_address_outside_the_network_is_cut_off(here, source):
    assert await post(here.port, "/hello", {}, source=source) == (0, {})


async def test_a_paired_path_needs_the_key(here):
    assert (await post(here.port, devices.PEER_PATH, {"node": {"v": 1, "op": "status"}}))[0] == 403
    assert (await post(here.port, devices.PEER_PATH, {"node": {"v": 1, "op": "ask", "share_back": False}}, headers={devices.PEER_HEADER: "f" * 64}))[0] == 403
    assert (await here.view())["incoming"] == []


async def test_how_often_one_may_ask(here, monkeypatch):
    for _ in range(5):
        assert (await post(here.port, "/hello", {}, source="127.0.0.9"))[0] == 200
    monkeypatch.setattr(link, "HELLOS", (5, 600.0))
    assert (await post(here.port, "/hello", {}, source="127.0.0.9"))[0] == 429
    assert (await post(here.port, "/hello", {}, source="127.0.0.8"))[0] == 200
    monkeypatch.setattr(link, "ALIVE_SECONDS", 0.0)
    asker = Asker(here)
    assert [await asker.ask() for _ in range(4)] == [200, 200, 200, 429] and await Asker(here, "127.0.0.8").ask() == 200


async def test_three_wait_at_most_and_one_per_computer(here):
    askers = [Asker(here, f"127.0.0.{n}") for n in (11, 12, 13)]
    for asker in askers:
        await asker.asked()
    assert await Asker(here, "127.0.0.14").ask() == 409
    assert await Asker(here, "127.0.0.11").ask() == 409  # its first one still waits and keeps its number
    assert len((await here.view())["incoming"]) == 3 and (await askers[0].wait())[1] == {"state": "waiting", "why": None}
    await here.refuse(row=(await here.view())["incoming"][1])
    assert await Asker(here, "127.0.0.14").ask() == 200


async def test_who_went_away_without_a_word_can_ask_again_in_its_own_place(here, monkeypatch):
    first, again = Asker(here), Asker(here)
    old = await first.asked()
    monkeypatch.setattr(link, "ALIVE_SECONDS", 0.0)
    new = await again.asked()
    assert [row["id"] for row in (await here.view())["incoming"]] == [new["id"]] and new["number"] != old["number"]
    # A click that was meant for the number before finds nothing.
    assert (await here.call("POST", f"/requests/{old['id']}", {"answer": "allow", "accounts": [{"kind": "browser", "id": "default", "stamp": None}],
                                                              "manage": True, "back": False, "confirm": True}, code=404))["code"] == "link_gone"
    assert (await first.wait())[1] == {"state": "expired"} and not here.pairs()["inbound"]


@pytest.mark.parametrize("change", [{"name": ""}, {"name": " x"}, {"name": "a\u202eb"}, {"name": "x" * 65}, {"name": 1}, {"commit": "0" * 63}, {"commit": "G" * 64},
                                    {"share_back": 1}, {"more": 1}])
async def test_a_question_in_another_form(here, change):
    assert await Asker(here).ask(**change) == 400 and not here.links.inbox.requests


# -- the number --------------------------------------------------------------------------------------------------------------


async def test_the_number_is_of_the_certificate_and_both_values(here):
    asker = Asker(here)
    assert await asker.ask() == 200
    assert (await here.view())["incoming"] == [] and link_api.waiting(here.app) == 0  # there is no number yet to compare
    assert (await asker.wait())[1] == {"state": "waiting", "why": None}
    [row] = (await here.view())["incoming"]
    pin = await link.certificate(here.address, here.port, "127.0.0.9")
    assert row["number"] == link.number(pin, asker.nonce, asker.theirs) and link_api.waiting(here.app) == 1
    others = {link.number("ab" * 32, asker.nonce, asker.theirs), link.number(pin, "ab" * 32, asker.theirs), link.number(pin, asker.nonce, "ab" * 32)}
    assert row["number"] not in others
    assert link.number("00" * 32, "11" * 32, "22" * 32) == "{:06d}".format(int(__import__("hashlib").sha256(
        b"neura-link-1" + bytes(32) + b"\x11" * 32 + b"\x22" * 32).hexdigest(), 16) % 10**6)


async def test_another_value_than_the_one_that_was_fixed_ends_it(here):
    asker = Asker(here)
    await asker.ask()
    assert (await asker.wait(nonce=secrets.token_hex(32)))[0] == 403
    assert (await asker.wait())[1] == {"state": "expired"} and (await here.view())["incoming"] == []


async def test_later_a_wrong_value_hears_nothing_and_changes_nothing(here):
    asker = Asker(here)
    banner = await asker.asked()
    assert (await asker.wait(nonce=secrets.token_hex(32)))[0] == 403
    assert (await asker.wait(nonce="x"))[0] == 400 and (await asker.wait(more=1))[0] == 400
    assert (await asker.wait(id="0" * 32))[0] == 404
    assert (await asker.post("/wait", {"id": asker.id, "nonce": asker.nonce}, source="127.0.0.8"))[0] == 404  # another computer
    [row] = (await here.view())["incoming"]
    looked = {"accounts", "blocked_reason"}  # the accounts here are looked at again while the banner shows
    assert row.keys() == banner.keys() and all(row[key] == banner[key] for key in row.keys() - looked)


async def test_the_same_value_twice_gives_another_number(here, monkeypatch):
    monkeypatch.setattr(link, "ALIVE_SECONDS", 0.0)
    asker, numbers = Asker(here), set()
    for _ in range(3):
        numbers.add((await asker.asked())["number"])
    assert len(numbers) == 3


async def test_one_that_never_shows_its_value_takes_no_place(here, monkeypatch):
    monkeypatch.setattr(link, "REVEAL_SECONDS", 0.0)
    for n in (11, 12, 13, 14, 15):
        assert await Asker(here, f"127.0.0.{n}").ask() == 200
        here.links.inbox.sweep()


# -- what Allow gives ------------------------------------------------------------------------------------------------------------


async def test_the_key_is_handed_over_once_and_only_to_who_asked(here):
    asker = Asker(here)
    await here.allow(await asker.asked())
    assert (await asker.wait(nonce=secrets.token_hex(32)))[0] == 403
    assert (await asker.post("/wait", {"id": asker.id, "nonce": asker.nonce}, source="127.0.0.8"))[0] == 404
    status, reply = await asker.wait()
    assert status == 200 and reply == {"state": "allowed", "name": "Flow Z13", "token": reply["token"], "back": False,
                                       "missing": [{"kind": "code", "why": "signed_out"}]}
    key = {devices.PEER_HEADER: reply["token"]}
    status, found = await asker.post(devices.PEER_PATH, wire.status_request(), headers=key)
    assert status == 200 and [row["id"] for row in found["accounts"]] == ["default"]
    for _ in range(2):  # a replay after it came with the key: nothing more, and nothing is lost
        assert (await asker.wait())[1] == {"state": "expired"}
    assert (await asker.post(devices.PEER_PATH, wire.status_request(), headers=key))[0] == 200 and len(here.pairs()["inbound"]) == 1
    assert (await asker.post("/cancel", {"id": asker.id, "nonce": asker.nonce}))[1] == {"ok": True} and len(here.pairs()["inbound"]) == 1


async def test_a_key_that_is_asked_for_twice_is_good_for_nobody(here):
    """Either the first answer was lost, or somebody else has it."""
    asker = Asker(here)
    await here.allow(await asker.asked())
    _, reply = await asker.wait()
    assert (await asker.wait())[1] == {"state": "expired"}
    assert (await asker.post(devices.PEER_PATH, wire.status_request(), headers={devices.PEER_HEADER: reply["token"]}))[0] == 403
    assert here.pairs()["inbound"] == [] and (await here.view())["computers"] == []


@pytest.mark.parametrize("taken", [False, True], ids=["never fetched", "never used"])
async def test_a_permission_that_nobody_used_in_its_time_is_taken_back(here, taken):
    asker = Asker(here)
    await here.allow(await asker.asked())
    if taken:
        await asker.wait()
    [request] = here.links.inbox.requests
    request.until._end = 0
    async with asyncio.timeout(15):
        while here.pairs()["inbound"]:
            await asyncio.sleep(0.02)


async def test_a_stop_takes_back_what_nobody_fetched(here):
    asker = Asker(here)
    await here.allow(await asker.asked())
    assert len(here.pairs()["inbound"]) == 1
    with here:
        await link_api.stop(here.app)
    assert here.pairs()["inbound"] == []


async def test_nothing_is_given_when_the_login_changed_since_the_question(here):
    asker = Asker(here)
    await asker.asked()
    row = await here.incoming()
    opened = await here.call("POST", f"/requests/{row['id']}/open", {})
    chosen = [{key: a[key] for key in ("kind", "id", "stamp")} for a in opened["accounts"] if a["stamp"]]
    here.login(web="another@example.com")
    body = {"answer": "allow", "accounts": chosen, "manage": True, "back": False, "confirm": True}
    assert (await here.call("POST", f"/requests/{row['id']}", body, code=409))["code"] == "local_stale"
    assert here.pairs()["inbound"] == [] and (await asker.wait())[1]["state"] == "waiting"
    here.web = None
    assert (await here.call("POST", f"/requests/{row['id']}", body, code=409))["code"] in ("local_stale", "node_grant")
    here.login(web="another@example.com")
    await here.allow()  # with what is seen now
    with here:
        [pair] = here.pairs()["inbound"]
        assert store.grants(pair["id"]).use.items == (GRANT,)


async def test_a_grant_that_fails_leaves_no_pairing(here, monkeypatch):
    asker = Asker(here)
    await asker.asked()
    monkeypatch.setattr(store, "set_grant", Mock(side_effect=devices.stale()))
    await here.allow(code=409)
    assert here.pairs()["inbound"] == [] and (await asker.wait())[1]["state"] == "waiting"


async def test_who_leaves_while_the_person_clicks_gets_nothing(here, monkeypatch):
    asker, real = Asker(here), link_api._give
    await asker.asked()
    loop = asyncio.get_running_loop()

    def give(*args):
        asyncio.run_coroutine_threadsafe(asker.post("/cancel", {"id": asker.id, "nonce": asker.nonce}), loop).result(15)
        return real(*args)

    monkeypatch.setattr(link_api, "_give", give)
    assert (await here.allow(code=404))["code"] == "link_gone" and here.pairs()["inbound"] == []


async def test_two_clicks_make_one_pairing(here):
    asker = Asker(here)
    await asker.asked()
    row = await here.incoming()
    opened = await here.call("POST", f"/requests/{row['id']}/open", {})
    body = {"answer": "allow", "accounts": [{key: a[key] for key in ("kind", "id", "stamp")} for a in opened["accounts"] if a["stamp"]],
            "manage": True, "back": False, "confirm": True}
    with here:
        found = await asyncio.gather(*(here.http.post(f"{LINK}/requests/{row['id']}", json=body, headers=here.safe) for _ in range(3)))
    assert sorted(reply.status_code for reply in found) == [200, 404, 404] and len(here.pairs()["inbound"]) == 1


async def test_nobody_signed_in(here):
    here.web = None
    asker = Asker(here)
    row = await asker.asked()
    assert row["blocked_reason"] == "Sign in to Qwen here first." and [(a["kind"], a["stamp"]) for a in row["accounts"]] == [("browser", None), ("code", None)]
    assert all(a["reason"] for a in row["accounts"]) and (await asker.wait())[1] == {"state": "waiting", "why": "signed_out"}


@pytest.mark.parametrize("change", [{"accounts": []}, {"accounts": [{"kind": "browser", "id": "node-0123456789ab", "stamp": None}]}, {"confirm": False}, {"back": 1},
                                    {"answer": "yes"}, {"more": 1}, {"answer": "deny"}])
async def test_an_answer_in_another_form(here, change):
    await Asker(here).asked()
    row = await here.incoming()
    body = {"answer": "allow", "accounts": [{"kind": "browser", "id": "default", "stamp": "0" * 64}], "manage": True, "back": False, "confirm": True, **change}
    await here.call("POST", f"/requests/{row['id']}", body, code=400)
    assert not here.pairs()["inbound"] and len((await here.view())["incoming"]) == 1


async def test_back_is_only_for_who_was_asked_to(here):
    asker, other = Asker(here), Asker(here, "127.0.0.8")
    await here.allow(await asker.asked())
    body = {"id": asker.id, "nonce": asker.nonce, "token": secrets.token_hex(32), "sha256": "ab" * 32, "port": here.port}
    assert (await asker.post("/back", body))[0] == 403  # the person did not tick it
    await here.allow(await other.asked(), back=True)
    body |= {"id": other.id, "nonce": other.nonce}
    assert (await asker.post("/back", body))[0] == 404 and (await other.post("/back", {**body, "nonce": "0" * 64}))[0] == 403
    for change in ({"port": 80}, {"port": "47873"}, {"sha256": "x"}, {"token": "0" * 64}, {"more": 1}):
        assert (await other.post("/back", {**body, **change}))[0] == 400
    assert (await other.post("/back", body))[0] == 502  # nothing with that certificate is there
    assert not here.pairs()["outbound"]


# -- refused ------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["deny", "block"])
async def test_who_was_refused_stays_silent_over_a_restart(here, answer, monkeypatch):
    asker = Asker(here)
    await asker.asked()
    shown = await here.refuse(answer)
    assert [row["name"] for row in shown["blocked"]] == ["Mac mini"] and (await asker.wait())[1] == {"state": "denied"}
    with here:
        await link_api.stop(here.app)
        link_api.mount(here.app)
        await link_api.start(here.app)
    await here.listens()
    assert await Asker(here).ask() == 403 and await Asker(here, "127.0.0.8").ask() == 200
    real = page.time.time
    monkeypatch.setattr(page.time, "time", lambda: real() + 25 * 3600)
    assert await Asker(here).ask() == (200 if answer == "deny" else 403)


async def test_without_the_list_of_the_refused_nobody_is_let_through(here):
    (here.home / "local-pairing" / "nodes-page.json").write_text("{", encoding="utf-8")
    async with asyncio.timeout(15):
        while await Asker(here).ask() == 200:
            await asyncio.sleep(0.02)
    assert (await here.view())["incoming"] == [] and (await here.view())["problem"]


# -- only from this computer's own page -------------------------------------------------------------------------------------------------


async def test_only_the_dashboard_of_this_computer_answers(here):
    await Asker(here).asked()
    row = await here.incoming()
    routes = [("GET", ""), ("POST", ""), ("PUT", "/settings"), ("DELETE", "/l-000000000000"), ("DELETE", "/blocked/x-000000000000"),
              *(("POST", path) for path in ("/search", "/accounts", "/allow", "/code", f"/requests/{row['id']}", f"/requests/{row['id']}/open",
                                            "/l-000000000000/again", "/l-000000000000/confirm"))]
    set_settings(Settings(wireguard="10.77.0.5/24"))
    tunnel = httpx.AsyncClient(transport=httpx.ASGITransport(app=here.app, client=("10.77.0.6", 5)), base_url="http://10.77.0.5:8090",
                               headers={**here.safe, "Origin": "http://10.77.0.5:8090"})
    with here:
        async with tunnel:
            assert (await tunnel.get("/ui/api/accounts")).status_code == 200  # which a phone in that network may see
            for method, path in routes:
                assert (await tunnel.request(method, LINK + path, json={})).status_code == 403, path
        for extra in ({"Via": "x"}, {"X-Forwarded-For": "127.0.0.1"}, {devices.PEER_HEADER: "x"}, {"Origin": "http://localhost:8090"}):
            for method, path in routes:
                assert (await here.http.request(method, LINK + path, headers={**here.safe, **extra}, json={})).status_code == 403
        for method, path in routes[1:]:
            assert (await here.http.request(method, LINK + path, json={})).status_code == 403  # without the page's token
            assert (await here.http.request(method, LINK + path + "?x=1", headers=here.safe, json={})).status_code == 403
    assert (await here.view())["incoming"] and not here.pairs()["inbound"] and BASE


# -- where it listens ---------------------------------------------------------------------------------------------------------------------


async def test_an_address_that_goes_to_another_interface_is_not_answered(here, monkeypatch):
    """At once: the socket is still open until the next look."""
    monkeypatch.setattr(link_api, "LOOK_SECONDS", 600.0)
    await asyncio.sleep(0.3)
    here.rows = [("Ethernet", here.address)]
    status, _ = await post(here.port, "/hello", {})
    assert status == 503
    await here.listens(False)
    assert (await post(here.port, "/hello", {}))[0] == 0


async def test_it_goes_and_comes_back_with_the_tunnel(here):
    """Sleep and wake."""
    here.rows = []
    await here.listens(False)
    shown = await here.view()
    assert not shown["listening"] and shown["network"] == NETWORK and "not connected" in shown["problem"]
    here.rows = [("Ethernet", "127.0.5.1"), ("wg0", here.address)]
    await here.listens()
    assert (await here.view())["problem"] is None and (await post(here.port, "/hello", {}))[0] == 200


async def test_switched_off_and_still_there_for_the_ones_that_are_linked(here):
    await here.call("PUT", "/settings", {"discoverable": False})
    await here.listens(False)
    await here.call("PUT", "/settings", {"discoverable": True})
    await here.listens()
    asker = Asker(here)
    await here.allow(await asker.asked())
    _, reply = await asker.wait()
    await here.call("PUT", "/settings", {"discoverable": False})
    assert (await asker.post(devices.PEER_PATH, wire.status_request(), headers={devices.PEER_HEADER: reply["token"]}))[0] == 200
    assert (await post(here.port, "/hello", {}))[0] == 404 and await Asker(here, "127.0.0.8").ask() == 404
    for bad in ({}, {"discoverable": 1}, {"network": 5}, {"discoverable": True, "network": NETWORK}):
        await here.call("PUT", "/settings", bad, code=400)


async def test_a_port_that_is_taken_is_said(here, monkeypatch):
    await here.call("PUT", "/settings", {"discoverable": False})
    await here.listens(False)
    server = await asyncio.start_server(lambda r, w: None, here.address, here.port)
    try:
        await here.call("PUT", "/settings", {"discoverable": True})
        async with asyncio.timeout(15):
            while not ((shown := await here.view())["problem"] or "").startswith("Neura cannot listen on port"):
                await asyncio.sleep(0.02)
        assert not shown["listening"]
    finally:
        server.close()
        await server.wait_closed()


async def test_without_a_network_nothing_listens_until_the_person_confirms_one(monkeypatch, tmp_path):
    async with two(monkeypatch, tmp_path, start=False) as (mac, z13):
        z13.rows = [("Ethernet", "127.0.7.1"), ("wg0", z13.address)]
        await z13.start(network=None)
        await asyncio.sleep(0.5)
        shown = await z13.view()
        assert (shown["listening"], shown["network"], shown["network_choices"]) == (False, None, [{"network": NETWORK, "interface": "wg0", "address": z13.address}])
        assert not (z13.home / "local-pairing" / "identity.pem").exists()
        assert (await z13.call("POST", "/search", {}, code=409))["code"] == "link_no_network"
        assert (await z13.ask(mac, code=409))["code"] == "link_no_network"
        await z13.call("PUT", "/settings", {"network": "127.0.7.0/24"}, code=409)
        assert (await z13.call("PUT", "/settings", {"network": NETWORK}))["network"] == NETWORK
        await z13.listens()
        for address in ("127.0.1.5", z13.address, "10.0.0.1", "8.8.8.8", "localhost", "127.0.0.9:80", ""):
            await z13.call("POST", "", {"address": address, "share_back": False}, code=400)
        assert (await z13.call("POST", "", {"address": "127.0.0.77", "share_back": False}, code=502))["code"] == "link_unreachable"
        found = await z13.call("POST", "/search", {})
        assert found["devices"] == [] and "No other computer found" in found["problem"]


TUNNEL, LAN = ("WireGuard Tunnel #2", "10.77.0.5"), ("Ethernet", "10.77.0.5")


@pytest.mark.parametrize("setting, confirmed, rows, tunnel, network, choices", [
    ("10.77.0.5/24", None, [TUNNEL], "10.77.0.0/24", "10.77.0.0/24", []),
    ("10.77.0.5/28", None, [("utun4", "10.77.0.5")], "10.77.0.0/28", "10.77.0.0/28", []),
    ("10.77.0.5/24", None, [LAN], None, None, [("10.77.0.5/24", "Ethernet")]),                         # set, but on what looks like a LAN
    ("10.77.0.5/24", ("10.77.0.5/24", "Ethernet"), [LAN], "10.77.0.0/24", "10.77.0.0/24", []),         # and that the person confirmed
    ("10.77.0.5/24", ("10.77.0.9/24", "Ethernet"), [LAN], None, None, [("10.77.0.5/24", "Ethernet")]),
    ("10.77.0.5/24", ("10.77.0.5/24", "Home"), [LAN], None, None, [("10.77.0.5/24", "Ethernet")]),
    ("10.77.0.5/24", None, [("wg0", "10.77.0.9")], None, "10.77.0.0/24", []),                          # another address: not connected
    ("", None, [("wg0", "10.8.0.2"), ("Ethernet", "192.168.1.5"), ("vEthernet (wg)", "172.20.0.1")], None, None, [("10.8.0.2/24", "wg0")]),
    ("", ("10.8.0.2/24", "wg0"), [("wg0", "10.8.0.2")], "10.8.0.0/24", "10.8.0.0/24", []),
    ("", ("10.8.0.2/24", "wg0"), [("tun0", "10.8.0.6"), ("wg0", "10.8.0.2")], "10.8.0.0/24", "10.8.0.0/24", []),
    ("", ("10.8.0.2/24", "wg0"), [("Wi-Fi", "10.8.0.2")], None, "10.8.0.0/24", []),                    # the same range in a cafe
    ("", ("10.8.0.2/24", "wg0"), [("tun0", "10.8.0.2")], None, None, [("10.8.0.2/24", "tun0")]),       # another VPN with it: asked again
    ("", ("10.8.0.2/24", "wg0"), [("tun0", "10.8.0.6")], None, None, [("10.8.0.6/24", "tun0")]),
    ("", ("10.8.0.2/24", "wg0"), [("wg0", "10.9.0.2")], None, None, [("10.9.0.2/24", "wg0")]),
    ("", ("10.8.0.2/24", "wg0"), [("tun0", "10.9.0.2")], None, "10.8.0.0/24", []),                     # nothing to do with it
    ("", None, [("Ethernet", "192.168.1.5")], None, None, []),
])
def test_which_network_is_used(monkeypatch, setting, confirmed, rows, tunnel, network, choices):
    monkeypatch.setattr(pair_network, "interfaces", lambda: rows)
    found = link.networks(setting, confirmed)
    assert (found.tunnel and str(found.tunnel.network), found.network, list(found.choices)) == (tunnel, network, choices)


def test_who_is_in_the_network():
    tunnel = link.Tunnel("10.77.0.5", ipaddress.IPv4Network("10.77.0.0/24"), "wg0")
    assert [tunnel.accepts(a) for a in ("10.77.0.1", "10.77.0.0", "10.77.0.255", "10.77.1.1", "::1", "x")] == [True, False, False, False, False, False]
    assert len(tunnel.others()) == 253 and "10.77.0.5" not in tunnel.others()


async def test_the_search_asks_each_address_once_and_not_too_many_at_a_time(monkeypatch):
    tunnel, running, most, asked = link.Tunnel("10.77.0.5", ipaddress.IPv4Network("10.77.0.0/24"), "wg0"), 0, 0, []

    async def certificate(address, to, source, seconds):
        nonlocal running, most
        running, most = running + 1, max(most, running + 1)
        asked.append(address)
        assert (to, source, seconds) == (link.PORT, "10.77.0.5", 1.0)
        await asyncio.sleep(0)
        running -= 1
        if address not in ("10.77.0.6", "10.77.0.7"):
            raise link.LinkError
        return "ab" * 32

    async def hello(address, to, pin, source, seconds):
        if address == "10.77.0.7":
            raise link.LinkError(404)
        return "Flow Z13"

    monkeypatch.setattr(link, "certificate", certificate)
    monkeypatch.setattr(link, "hello", hello)
    assert await link.search(tunnel) == [link.Found("10.77.0.6", link.PORT, "ab" * 32, "Flow Z13")]
    assert sorted(asked) == sorted(tunnel.others()) and most == link.SEARCH_AT_ONCE


def test_the_port(monkeypatch):
    assert link.port() == 47873
    for text, found in (("50000", 50000), ("80", 47873), ("x", 47873), ("70000", 47873)):
        monkeypatch.setenv("NEURA_LINK_PORT", text)
        assert link.port() == found


@pytest.mark.parametrize("clock", ["time", "monotonic"])
def test_an_hour_is_over_when_either_clock_says_so(monkeypatch, clock):
    """While the computer sleeps one of them can stand still, and the other can be put back."""
    now = {"time": 1e9, "monotonic": 50.0}
    monkeypatch.setattr(link, "time", SimpleNamespace(time=lambda: now["time"], monotonic=lambda: now["monotonic"]))
    request = link.Request("Mac mini", source="10.77.0.5", commit="0" * 64)
    request.theirs = "1" * 64
    inbox = link.Inbox()
    inbox.requests.append(request)
    assert request.shown and not inbox.sweep()
    now[clock] += 3601
    now["time" if clock == "monotonic" else "monotonic"] -= 20
    assert not request.shown and inbox.find(request.id) is None and not inbox.sweep() and request.state == "expired"


def test_the_ops_take_only_their_own_form():
    from qwen_proxy.errors import InvalidRequest, TransportError

    assert wire.parse(wire.ask_request(True)) == wire.AskRequest(True) and wire.parse(wire.leave_request()) == wire.LeaveRequest()
    back = wire.parse(wire.back_request("a" * 64, "b" * 64, "10.77.0.5", 47873))
    assert back == wire.BackRequest("a" * 64, "b" * 64, "10.77.0.5", 47873) and "a" * 64 not in repr(back)
    for node in ({"op": "ask"}, {"op": "ask", "share_back": 1}, {"op": "leave", "x": 1}, {"op": "back", "token": "x", "sha256": "b" * 64, "address": "10.77.0.5",
                                                                                            "port": 47873}):
        with pytest.raises(InvalidRequest):
            wire.parse({"node": {"v": 1, **node}})
    asked = wire.Asked("allowed", True, (("code", "signed_out"),))
    assert wire.parse_ask_reply(wire.ask_reply(asked)) == asked
    for change in ({"state": "yes"}, {"back": 1}, {"missing": [{"kind": "code"}]}, {"missing": [{"kind": "code", "why": "no"}]}, {"x": 1}):
        with pytest.raises(TransportError):
            wire.parse_ask_reply({**wire.ask_reply(asked), **change})
    wire.parse_ok_reply(wire.ok_reply())


async def test_the_default_settings_start_nothing(monkeypatch, tmp_path):
    """Without WireGuard nobody is listened to, and no certificate is made."""
    assert get_settings().wireguard == "" and accounts is not None
    async with two(monkeypatch, tmp_path, start=False) as (mac, _):
        mac.rows = [("Ethernet", "192.168.1.5")]
        await mac.start(network=None)
        await asyncio.sleep(0.4)
        shown = await mac.view()
        assert not shown["listening"] and shown["network_choices"] == [] and shown["problem"] is None and shown["discoverable"]
