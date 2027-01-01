"""The dashboard's routes of Freebuff (_scratch contract of 2027-01-01) through create_app, with a fake page."""

from __future__ import annotations

import asyncio
import json

import pytest

from freebuff_fakes import World, tool
from qwen_proxy.errors import UpstreamTimeout
from qwen_proxy.freebuff.page import FreebuffError, NotSent, PageState
from qwen_proxy.freebuff.store import Store
from qwen_proxy.settings import config_dir, config_file_path, get_settings

API = "/ui/api/freebuff"
VIEW = {"on", "can_change", "here", "state", "message", "until", "model", "waiting", "visible", "connected", "confirmed", "projects",
        "last_error"}


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


async def act(world, method: str, path: str = "", body=None, **client):
    async with world.client(**client) as http:
        token = (await http.get("/ui/api/session")).json().get("token", "")
        response = await http.request(method, API + path, json=body, headers={"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"})
    return response.status_code, response.json()


async def test_the_switch(monkeypatch):
    world = World(monkeypatch, freebuff=False)
    status, view = await act(world, "GET")
    assert status == 200 and view.keys() == VIEW and view["state"] == "off" and view["on"] is False and view["can_change"] and view["here"]
    assert await act(world, "POST", "/open", {}) == (409, {"error": (await act(world, "POST", "/open", {}))[1]["error"]})
    assert (await act(world, "PUT", "", {"on": "yes"}))[0] == 400
    status, view = await act(world, "PUT", "", {"on": True})
    assert status == 200 and view["on"] and view["state"] == "closed" and get_settings().freebuff and world.launches == []
    assert "QWEN_PROXY_FREEBUFF='1'" in config_file_path().read_text(encoding="utf-8")
    assert (await act(world, "POST", "/open", {}))[1]["state"] == "ready" and len(world.launches) == 1
    status, view = await act(world, "PUT", "", {"on": False})
    assert view["state"] == "off" and world.closed == [9333] and not get_settings().freebuff


async def test_a_value_from_outside_wins(world):
    get_settings().sources["QWEN_PROXY_FREEBUFF"] = "env"
    assert (await act(world, "GET"))[1]["can_change"] is False
    status, body = await act(world, "PUT", "", {"on": False})
    assert status == 409 and body["error"]["code"] == "overridden" and get_settings().freebuff


async def test_looking_starts_and_asks_nothing(world):
    for _ in range(3):
        assert (await act(world, "GET"))[1]["state"] == "closed"
    assert world.launches == [] and world.page.log == []


@pytest.mark.parametrize("state,until", [("signed_out", None), ("limit", 1234.5), ("verification", None), ("unknown", None)])
async def test_what_the_window_shows(world, state, until):
    await act(world, "POST", "/open", {})
    world.page.shown = PageState(state, "Neura's words", until, True)
    view = (await act(world, "GET"))[1]
    assert (view["state"], view["message"], view["until"]) == (state, "Neura's words", until) and view["visible"] is True


async def signed_in(world, services) -> dict:
    """Somebody signs in while the card looks; the view once the services were read."""
    world.page.shown, world.page.services = PageState("signed_out", visible=True), services
    view = (await act(world, "POST", "/open", {}))[1]
    assert view["state"] == "signed_out" and world.page.log.count("connected") == 0
    world.page.shown = PageState("ready", visible=True)
    for state in ("starting", "ready", "ready", "ready"):  # the card looks again soon while it is not ready
        view = (await act(world, "GET"))[1]
        assert view["state"] == state and ("services" in (view["message"] or "")) == (state == "starting")
        await world.session._reading
    return view


@pytest.mark.parametrize("services", [(), ("Gmail",), None])
async def test_the_services_are_read_once_after_a_sign_in(world, services):
    view = await signed_in(world, services)
    assert view["connected"] == (None if services is None else list(services)) and world.page.log.count("connected") == 1


@pytest.mark.parametrize("failure", [None, FreebuffError("freebuff_unclear", "x")])
@pytest.mark.parametrize("confirmed", [False, True])
async def test_after_a_failed_reading_of_the_card_a_request_with_tools_reads_by_itself(world, monkeypatch, failure, confirmed):
    world.page.services, reads = None, world.page.connected

    async def connected():
        world.page.log.append("connected")
        raise failure

    await act(world, "POST", "/open", {})
    if confirmed:
        world.session.store.confirm(None)
    await world.session.close()
    world.page.log.clear()
    await world.session._ready()
    if failure is not None:
        monkeypatch.setattr(world.page, "connected", connected)
    for _ in range(3):  # the card tries once
        await act(world, "GET")
        await world.session._reading
    assert world.page.log.count("connected") == 1 and (await act(world, "GET"))[1]["state"] == "ready"
    monkeypatch.setattr(world.page, "connected", reads)
    world.page.replies = ["fine", "fine"]
    for _ in range(2):  # the list still cannot be read: one reading for both
        response = await world.ask(tools=[tool()])
        assert response.status_code == (200 if confirmed else 409) and world.page.log.count("connected") == 2, response.text
    world.page.services, world.page.replies = (), ["fine"]
    world.session._connected_at -= 31
    response = await world.ask(tools=[tool()])
    assert response.status_code == 200 and world.page.log.count("connected") == (2 if confirmed else 3)


async def test_a_request_with_tools_right_after_a_failed_reading_goes_through(world):
    await signed_in(world, None)
    world.page.services, world.page.replies = (), ["fine"]
    assert (await world.ask(tools=[tool()])).status_code == 200 and world.session.connected == ()


def test_the_hash_of_a_text_that_is_stuck_is_kept_beside_the_rest():
    store = Store()
    store.instruct("Work", "Be short.")
    store.leave("abc")
    store.confirm(("Gmail",))
    again = Store()
    assert again.left == "abc" and again.instructions == {"Work": "Be short."} and again.confirmed(("Gmail",))
    again.leave("")
    assert Store().left == "" and "left" not in json.loads((config_dir() / "freebuff.json").read_text("utf-8")) and Store().confirmed(("Gmail",))


async def test_while_somebody_writes_the_window_stays_ready(world, monkeypatch):
    from qwen_proxy.freebuff.page import NotSent

    async def connected():
        raise NotSent("somebody writes")

    await act(world, "POST", "/open", {})
    world.session._connected_at = None
    monkeypatch.setattr(world.page, "connected", connected)
    states = []
    for _ in range(3):
        states.append((await act(world, "GET"))[1]["state"])
        await world.session._reading
    assert states == ["starting", "ready", "ready"]


async def test_another_account_has_its_services_read_again(world):
    assert (await signed_in(world, ()))["connected"] == []
    world.page.shown = PageState("signed_out")
    assert (await act(world, "GET"))[1]["connected"] is None
    world.page.shown, world.page.services = PageState("ready"), ("Slack",)
    await act(world, "GET")
    await world.session._reading
    assert (await act(world, "GET"))[1]["connected"] == ["Slack"]


@pytest.mark.parametrize("failure", [FreebuffError("freebuff_unclear", "x"), UpstreamTimeout("slow"), NotSent("somebody writes"), None])
@pytest.mark.parametrize("between", ["closed", "open_window", "ten_minutes"])
async def test_an_old_list_does_not_outlive_a_reading_that_failed(world, monkeypatch, between, failure):
    """Nothing was connected, then something is, and the next reading fails; None: it is cancelled."""
    world.page.replies = ["fine", "never"]
    assert (await world.ask("go", tools=[tool()])).status_code == 200 and world.session.connected == ()
    world.page.services, reads, reading = ("Gmail",), world.page.connected, asyncio.Event()

    async def connected():
        reading.set()
        if failure is None:
            await asyncio.sleep(60)
        raise failure

    monkeypatch.setattr(world.page, "connected", connected)
    if between == "closed":
        await world.session.close()
        assert (await act(world, "GET"))[1]["connected"] is None
    if between == "ten_minutes":
        world.session._connected_at -= 700
    step = asyncio.create_task(world.ask("more", tools=[tool()]) if between == "ten_minutes" else act(world, "POST", "/open", {}))
    await reading.wait()
    if failure is None:
        step.cancel()
    await asyncio.wait([step])
    assert world.session.connected is None
    for _ in range(0 if failure is None else 2):  # the card looks, and its reading fails too
        await act(world, "GET")
        await world.session._reading
    view = (await act(world, "GET"))[1]
    assert view["connected"] is None and not view["confirmed"]
    if world.session._reading is not None and not world.session._reading.done():
        world.session._reading.cancel()
        await asyncio.wait([world.session._reading])
    monkeypatch.setattr(world.page, "connected", reads)
    response = await world.ask("more", tools=[tool()])
    assert response.json()["error"]["code"] == "freebuff_unconfirmed" and len(world.page.sent) == 1


async def test_a_window_that_was_closed_and_opens_again_has_its_services_read_again(world):
    world.page.replies = ["fine", "never"]
    await world.ask("go", tools=[tool()])
    world.page.services, world.page.closed, world.running = ("Gmail",), True, False
    response = await world.ask("more", tools=[tool()])
    assert response.json()["error"]["code"] == "freebuff_unconfirmed" and len(world.launches) == 2 and len(world.page.sent) == 1


async def test_the_services_are_not_read_while_a_message_runs(world):
    from qwen_proxy.freebuff.stream import Delta

    release = asyncio.Event()
    world.page.replies = [[release, Delta("a")]]
    running = asyncio.create_task(world.ask())
    while not world.page.sent:
        await asyncio.sleep(0.01)
    assert (await act(world, "GET"))[1]["state"] == "busy" and world.session._reading is None
    release.set()
    await running
    assert world.page.log.count("connected") == 0


async def test_the_services_are_read_once_in_a_covered_window_too(world):
    world.page.shown = PageState("signed_out", visible=True)
    await act(world, "POST", "/open", {})
    world.page.shown = PageState("ready", visible=False)
    for state in ("starting", "ready", "ready"):
        view = (await act(world, "GET"))[1]
        assert view["state"] == state and view["visible"] is False
        await world.session._reading
    assert view["connected"] == [] and world.page.log.count("connected") == 1


async def test_open_window_goes_back_from_another_view(world):
    world.page.shown, world.page.elsewhere = PageState("unknown", visible=True), True
    assert (await act(world, "POST", "/open", {}))[1]["state"] == "ready" and world.page.log.count("back") == 1


async def test_confirming_exactly_what_was_shown(world):
    world.page.services = ("Gmail", "Slack")
    view = (await act(world, "POST", "/open", {}))[1]
    assert view["connected"] == ["Gmail", "Slack"] and view["confirmed"] is False
    for other in (["Gmail"], None, []):
        status, body = await act(world, "POST", "/confirm", {"connected": other})
        assert status == 409 and body["error"]["code"] == "stale"
    assert (await act(world, "POST", "/confirm", {}))[0] == 400
    assert (await act(world, "POST", "/confirm", {"connected": ["Gmail", "Slack"]}))[1]["confirmed"] is True
    assert Store().confirmed(("Gmail", "Slack"))  # also after a restart
    world.page.services = ("Gmail",)
    assert (await act(world, "POST", "/open", {}))[1]["confirmed"] is False


async def test_cannot_be_read_is_confirmed_until_something_can(world):
    world.page.services = None
    await act(world, "POST", "/open", {})
    assert (await act(world, "POST", "/confirm", {"connected": None}))[1]["confirmed"] is True
    world.page.services = ()
    await act(world, "POST", "/open", {})
    world.page.services = None
    assert (await act(world, "POST", "/open", {}))[1]["confirmed"] is True  # an empty list did not end it
    world.page.services = ("Gmail",)
    await act(world, "POST", "/open", {})
    world.page.services = None
    assert (await act(world, "POST", "/open", {}))[1]["confirmed"] is False


async def test_projects_and_their_instructions(world):
    status, view = await act(world, "PUT", "/project", {"name": "Work", "instructions": " Be short. "})
    assert status == 200 and view["projects"] == [{"name": "Work", "instructions": "Be short.", "files": None}]
    world.page.replies = ["a"]
    await world.ask(model="freebuff/chat@Work")
    assert "Be short." in world.page.sent[0][2]
    for body, field in (({"name": "a/b", "instructions": "x"}, "name"), ({"name": "a", "instructions": 5}, "instructions"),
                        ({"name": "a", "instructions": "x" * 20_001}, "instructions")):
        status, answer = await act(world, "PUT", "/project", body)
        assert status == 400 and field in answer["error"]["fields"]
    view = (await act(world, "PUT", "/project", {"name": "Work", "instructions": ""}))[1]
    assert view["projects"] == [{"name": "Work", "instructions": "", "files": None}] and world.session.store.instructions == {}


async def test_who_may_do_what(world, monkeypatch):
    from qwen_proxy import wireguard

    for method, path, body in (("GET", "", None), ("PUT", "", {"on": False}), ("PUT", "/project", {"name": "a", "instructions": "b"})):
        assert (await act(world, method, path, body, peer="192.168.1.9"))[0] == 403
    monkeypatch.setattr(wireguard, "trusted", lambda scope, settings: True)  # a peer on the WireGuard address
    there = {"peer": "10.9.0.2"}
    view = (await act(world, "GET", **there))[1]
    assert view["here"] is False and view["can_change"] is False
    for method, path, body in (("PUT", "", {"on": False}), ("POST", "/open", {}), ("POST", "/confirm", {"connected": None})):
        status, answer = await act(world, method, path, body, **there)
        assert status == 403 and answer["error"]["code"] == "not_here"
    assert (await act(world, "PUT", "/project", {"name": "a", "instructions": "b"}, **there))[0] == 200
    async with world.client(**there) as http:
        token = (await http.get("/ui/api/session")).json()["token"]
        response = await http.post("/ui/api/settings", json={"key": "QWEN_PROXY_FREEBUFF", "value": "0"},
                                   headers={"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 403 and get_settings().freebuff and world.launches == []


async def test_the_general_settings_page_switches_it_off_too(world):
    await act(world, "POST", "/open", {})
    async with world.client() as http:
        token = (await http.get("/ui/api/session")).json()["token"]
        response = await http.post("/ui/api/settings", json={"key": "QWEN_PROXY_FREEBUFF", "value": "0"},
                                   headers={"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 200 and world.closed == [9333]


async def test_the_last_error_and_model(world):
    world.page.services = None
    await world.ask("private words", tools=[tool()])
    world.page.replies = ["fine"]
    await world.ask("private words")
    view = (await act(world, "GET"))[1]
    assert view["model"] == "fbc/some-model" and "Confirm" in view["last_error"]["message"] and view["last_error"]["at"] > 1e9
    assert "private words" not in json.dumps(view)


def test_a_file_that_cannot_be_read_confirms_nothing(caplog):
    (config_dir()).mkdir(parents=True, exist_ok=True)
    for text in ("{broken", "[1]", '{"confirmed": [5]}', '{"instructions": 5}'):
        (config_dir() / "freebuff.json").write_text(text, encoding="utf-8")
        store = Store()
        assert store.instructions == {} and not store.confirmed(None) and not store.confirmed(())
    assert "cannot be read" in caplog.text
