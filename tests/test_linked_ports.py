"""Linking and the manager of ports and firewall together (server/link_ports.py, server/link_api.py, server/firewall_api.py), and how the app
ends with both. Real listeners on 127.0.0.x; what the firewall says is fake, so nothing of this computer's is read or changed."""

from __future__ import annotations

import asyncio
import os
import threading
from collections import Counter

import pytest

import link_fakes
from firewall_fakes import Windows
from link_fakes import two
from qwen_proxy.nodes import client
from qwen_proxy.ports import windows
from qwen_proxy.ports.report import Report
from qwen_proxy.server import app as app_module
from qwen_proxy.server import link_api
from qwen_proxy.settings import Settings, set_settings
from test_firewall_api import ADDRESS, running, started  # noqa: F401  (running: autouse fixture)
from test_integration_chat import fresh_state  # noqa: F401  (autouse fixture)

NOBODY = "127.0.0.77"  # nothing listens there


@pytest.fixture
def checked(monkeypatch):
    """What the firewall was asked; ``checked.says``: its state."""
    class Asked(list):
        says = "missing"

    asked = Asked()

    def firewall(address, port):
        assert threading.current_thread() is not threading.main_thread()  # it reads the registry or starts a program
        asked.append((address, port))
        return Report(asked.says, "Windows Firewall has no rule for it.")

    monkeypatch.setattr(link_fakes, "firewall", firewall)
    return asked


async def test_the_port_is_told_while_the_listener_runs(monkeypatch, tmp_path, checked):
    async with two(monkeypatch, tmp_path) as (mac, z13):
        assert z13.app.state.link_port == ("127.0.0.2/24", z13.port) == link_api.wanted(z13.app)
        z13.rows = []  # the tunnel is down
        await z13.listens(False)
        assert z13.app.state.link_port is None is link_api.wanted(z13.app)
        z13.rows = [("wg0", z13.address)]
        await z13.listens()
        assert z13.app.state.link_port == ("127.0.0.2/24", z13.port)
    assert mac.app.state.link_port is None is z13.app.state.link_port and checked == []


@pytest.mark.parametrize("state, said", [("missing", True), ("blocked", True), ("ok", False), ("partial", False), ("unknown", False),
                                         ("not_checked", False), ("off", False)])
async def test_when_nothing_answers_the_own_port_is_looked_at(monkeypatch, tmp_path, checked, state, said):
    checked.says = state
    async with two(monkeypatch, tmp_path) as (mac, _):
        error = await mac.call("POST", "", {"address": NOBODY, "share_back": False}, code=502)
        assert error["code"] == "link_unreachable" and error["message"].startswith(f"Nothing answered at {NOBODY}.")
        found = f"This computer cannot be reached on port {mac.port} either: Windows Firewall has no rule for it."
        assert (found in error["message"]) is said and checked == [("127.0.0.1/24", mac.port)]


async def test_a_search_that_finds_nothing_says_it_too(monkeypatch, tmp_path, checked):
    async with two(monkeypatch, tmp_path, start=False) as (mac, _):
        await mac.start()
        await mac.listens()
        problem = (await mac.call("POST", "/search", {}))["problem"]
        assert problem.startswith("No other computer found.") and f"on port {mac.port} either" in problem


async def test_who_answers_needs_no_look_at_the_firewall(monkeypatch, tmp_path, checked):
    async with two(monkeypatch, tmp_path) as (mac, z13):
        assert (await mac.call("POST", "/search", {}))["problem"] is None
        await mac.ask(z13)
        assert checked == []


@pytest.mark.parametrize("by", ["Neura", "another program"])
async def test_the_manager_shows_the_port_of_linking(monkeypatch, by):
    pc = Windows(monkeypatch)
    page = started()
    assert not [row for row in (await page("GET"))[1]["ports"] if row["id"] == "linking"]
    page.app.state.link.wants = ADDRESS, 47873
    if by == "Neura":
        page.app.state.link_port = ADDRESS, 47873
    pc.sockets.append(windows.Socket("10.77.0.5", 47873, os.getpid() if by == "Neura" else 5120))
    [row] = [row for row in (await page("GET"))[1]["ports"] if row["id"] == "linking"]
    assert (row["port"], row["address"]) == (47873, "10.77.0.5") and (row["state"] == "taken") is (by != "Neura")


async def test_linking_stops_before_what_it_needs(monkeypatch):
    """It takes back pairings that nobody came for, and tells other computers that a link is over."""
    set_settings(Settings(chat_title="", update_check=False))
    seen: list[str] = []
    app = app_module.create_app(backend_factory=lambda: None)
    pairing = app.state.pairing
    real = {"pairing": pairing.close, "devices": client.close, "link": link_api.stop, "start": link_api.start, "pair": pairing.start}

    def noted(name):
        async def work(*args):
            seen.append(name)
            if name == "link":
                await asyncio.sleep(0.2)
            await real[name](*args)
            seen.append(f"{name} over")
        return work

    monkeypatch.setattr(pairing, "close", noted("pairing"))
    monkeypatch.setattr(pairing, "start", noted("pair"))
    monkeypatch.setattr(client, "close", noted("devices"))
    monkeypatch.setattr(link_api, "stop", noted("link"))
    monkeypatch.setattr(link_api, "start", noted("start"))
    async with app.router.lifespan_context(app):
        assert seen == ["pair", "pair over", "start", "start over"]
        seen.clear()
    assert seen[:2] == ["link", "link over"] and Counter(seen) == Counter(
        ["link", "link over", "pairing", "pairing over", "devices", "devices over"])


def test_every_route_of_the_three_is_there_once():
    app = app_module.create_app(backend_factory=lambda: None)
    routes = [route for entry in app.routes for route in (entry.original_router.routes if hasattr(entry, "original_router") else [entry])]
    found = Counter((method, route.path) for route in routes for method in getattr(route, "methods", None) or ())
    assert [key for key, count in found.items() if count > 1] == []
    assert {("GET", "/ui/api/link"), ("POST", "/ui/api/link"), ("GET", "/ui/api/ports"), ("GET", "/ui/api/ports/switch"),
            ("POST", "/ui/api/ports/apply"), ("GET", "/ui/api/nodes"), ("PUT", "/ui/api/accounts/loose")} <= set(found)
    paths = [route.path for route in routes if hasattr(route, "path")]
    assert paths.index("/ui/{rest:path}") > max(n for n, path in enumerate(paths) if path.startswith("/ui/api/"))  # it would hide them
