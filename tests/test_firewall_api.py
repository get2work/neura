"""The routes of the ports and firewall manager through create_app, over a fake Windows or Mac (firewall_fakes)."""

from __future__ import annotations

import logging
import os
import threading

import pytest

from account_fakes import local
from firewall_fakes import ADDRESS, ALLOW, PYTHON, Mac, Windows
from qwen_proxy import cli, restarting, settings_store
from qwen_proxy.ports import changes, check, switch, windows
from qwen_proxy.server import eventlog, firewall_api
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, config_file_path, get_settings, set_settings
from qwen_proxy.tunnel import TUNNEL

API = "/ui/api/ports"
NODE = "TCP Query User{21234567}C:\\tools\\node.exe"
ROUTES = [("GET", ""), ("GET", "/others"), ("POST", "/offer"), ("POST", "/apply"), ("POST", "/system-settings")]


class Page:
    def __init__(self, app, base="http://127.0.0.1:8090", client="127.0.0.1") -> None:
        self.app, self.base, self.client = app, base, client

    async def __call__(self, method, path="", body=None, headers=None, token=True):
        async with local(self.app, client=(self.client, 50000), base=self.base) as http:
            given = {"Sec-Fetch-Site": "same-origin"} | ({"Origin": self.base} if self.client != "127.0.0.1" else {}) | (headers or {})
            if token:
                given["X-QP-Token"] = (await http.get("/ui/api/session", headers={"Sec-Fetch-Site": "same-origin"})).json().get("token", "")
            reply = await http.request(method, API + path, json=body if method != "GET" else None, headers=given)
        return reply.status_code, reply.json()

    async def offer(self, action, identifier):
        return await self("POST", "/offer", {"action": action, "id": identifier})

    async def apply(self, offer):
        return await self("POST", "/apply", {"offer": offer["offer"], "confirm": True})


def started(on=True):
    set_settings(Settings(port=8090, wireguard=ADDRESS, browser=False, code_mode="off", update_check=False))
    if on:
        settings_store.set_value(switch.KEY, "1")
    TUNNEL.begin("10.77.0.5", 8090, None, None)
    return Page(create_app())


@pytest.fixture(autouse=True)
def running(monkeypatch):
    """These apps run without their lifespan, which would clear what an earlier test's stopped server left."""
    monkeypatch.setattr(eventlog, "_stopping", False)


@pytest.fixture
def pc(monkeypatch):
    fake = Windows(monkeypatch)
    fake.sockets.append(windows.Socket("0.0.0.0", 3000, 5120))
    fake.rules["local"][NODE] = PYTHON
    return fake


@pytest.fixture
def page(pc):
    return started()


def code(reply):
    return reply[0], reply[1]["error"]["code"]


# ---------------------------------------------------------------------------
# Who, and when


async def test_off_by_default_does_nothing(pc, monkeypatch):
    page = started(on=False)
    for name in ("adapters", "sockets", "raw_rules", "_values"):
        monkeypatch.setattr(windows, name, lambda *_: pytest.fail("read"))
    for method, path in ROUTES:
        assert code(await page(method, path, {"action": "allow", "id": "wireguard"})) == (403, "port_manager_off")
    status, said = await page("GET", "/switch")
    assert status == 200 and said == {"here": True, "on": False, "app": False,
                                      "message": "To see ports and firewall here, run: neura config set NEURA_PORT_MANAGER on"}
    monkeypatch.setattr(restarting.APP, "started", True)
    assert "in the Neura app" in (await page("GET", "/switch"))[1]["message"]


async def test_the_switch_counts_at_once_and_no_page_can_turn_it(pc):
    page = started(on=False)
    assert cli.main(["config", "set", "NEURA_PORT_MANAGER", "on"]) == 0 and switch.state() == (True, "")
    assert (await page("GET", "/switch"))[1] == {"here": True, "on": True, "app": False, "message": None} and (await page("GET"))[0] == 200
    switch.turn(False)
    assert code(await page("GET")) == (403, "port_manager_off")
    async with local(page.app) as http:
        token = (await http.get("/ui/api/session")).json()["token"]
        reply = await http.post("/ui/api/settings", json={"key": switch.KEY, "value": "1"}, headers={"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"})
        assert reply.status_code == 403 and reply.json()["error"]["code"] == "setting_locked" and not switch.state()[0]
        switch.turn(True)
        rows = {row["key"]: row for group in (await http.get("/ui/api/settings")).json()["groups"] for row in group["settings"]}
        assert rows[switch.KEY]["locked"] and rows[switch.KEY]["value"] == "1" and rows[switch.KEY]["pending"] is None
        switch.turn(False)
        assert (await http.get("/ui/api/control")).json()["waiting"] == []  # nothing that a restart would bring


def test_a_bad_or_foreign_value_keeps_it_off(pc, monkeypatch):
    settings = Settings()
    config_file_path().parent.mkdir(parents=True, exist_ok=True)
    config_file_path().write_text("QWEN_PROXY_PORT_MANAGER=perhaps\n", encoding="utf-8")
    assert not switch.follow(settings) and switch.state() == (False, "")
    monkeypatch.setenv("NEURA_PORT_MANAGER", "1")
    assert switch.state() == (True, "in the environment")
    with pytest.raises(switch.ConfigError, match="environment"):
        switch.turn(False)
    settings.port_manager, settings.sources[switch.KEY] = True, "env"
    assert switch.follow(settings)


@pytest.mark.parametrize("who", [dict(base="http://10.77.0.5:8090", client="10.77.0.7"), dict(client="10.77.0.7"), dict(client="203.0.113.9")])
@pytest.mark.parametrize("on", [True, False])
async def test_no_other_device(pc, who, on):
    page = Page(started(on).app, **who)
    for method, path in ROUTES:
        status, said = await page(method, path, {"action": "allow", "id": "wireguard"})
        assert status == 403 and said["error"]["code"] != "port_manager_off" and not pc.asked
    status, said = await page("GET", "/switch")
    assert status == 403 or said == {"here": False, "on": False, "app": False, "message": None}


@pytest.mark.parametrize("on", [True, False])
async def test_the_settings_do_not_tell_another_device_how_the_switch_stands(pc, on):
    app = started(on).app
    for base, client in (("http://127.0.0.1:8090", "127.0.0.1"), ("http://10.77.0.5:8090", "10.77.0.7")):
        async with local(app, client=(client, 50000), base=base) as http:
            reply = (await http.get("/ui/api/settings", headers={"Sec-Fetch-Site": "same-origin"})).json()
        row = next(row for group in reply["groups"] for row in group["settings"] if row["key"] == switch.KEY)
        said = [row[name] for name in ("value", "source", "pending", "overridden", "locked")]
        assert said == (["1" if on else "0", "config" if on else "default", None, False, True] if client == "127.0.0.1" else [None, None, None, False, True])


@pytest.mark.parametrize("headers", [{"X-Forwarded-For": "10.0.0.1"}, {"Via": "1.1 proxy"}, {"Forwarded": "for=10.0.0.1"}])
async def test_not_through_a_proxy_nor_without_the_token(page, pc, headers):
    for method, path in ROUTES:
        assert code(await page(method, path, {}, headers)) == (403, "not_here")
    for method, path in ROUTES[2:]:
        assert (await page(method, path, {}, token=False))[0] == 403
        assert (await page(method, path, {}, {"Sec-Fetch-Site": "cross-site"}))[0] == 403
    assert not pc.asked


# ---------------------------------------------------------------------------
# Neura's ports


async def test_neuras_ports_and_the_rule_for_one(page, pc):
    status, said = await page("GET")
    assert status == 200 and said["platform"] == "windows" and said["firewall"]["state"] == "on" and said["changes"] == said["rules"] == []
    here, tunnel = said["ports"]
    assert (here["id"], here["state"], here["level"], here["reach"], here["actions"]) == ("dashboard", "local", "ok", "here", [])
    assert (tunnel["id"], tunnel["state"], tunnel["level"], tunnel["reach"], tunnel["actions"], tunnel["listening"]) == (
        "wireguard", "missing", "warn", "wireguard", ["allow", "settings"], True) and "10.77.0.0/24" in tunnel["reach_text"]
    status, offer = await page.offer("allow", "wireguard")
    assert status == 200 and offer["title"] == "Allow port 8090 for your WireGuard network?" and ["To", "10.77.0.5, TCP port 8090"] in offer["details"]
    assert not pc.asked and pc.reads == 0
    status, result = await page.apply(offer)
    assert status == 200 and result["result"] == "done" and len(pc.asked) == 1
    row, = [one for one in result["ports"]["ports"] if one["id"] == "wireguard"]
    assert row["state"] == "ok" and row["rule"] == {"name": "Neura-WireGuard-10.77.0.5-TCP-8090", "neura": True} and row["next"] is None
    own, = result["ports"]["rules"]
    assert own["used"] and own["actions"] == ["remove"] and "10.77.0.0/24" in own["text"]
    assert code(await page.apply(offer)) == (409, "offer_gone") and len(pc.asked) == 1
    status, result = await page.apply((await page.offer("remove", own["id"]))[1])
    assert result["result"] == "done" and list(pc.rules["local"]) == [NODE] and result["ports"]["rules"] == []


@pytest.mark.parametrize("change,state,level", [
    (lambda pc: pc.sockets.__setitem__(1, windows.Socket("10.77.0.5", 8090, 5120)), "taken", "bad"),
    (lambda pc: pc.adapters.pop(0), "waiting", "info"), (lambda pc: pc.sockets.pop(1), "closed", "info"),
    (lambda pc: pc.profile["local"].update(EnableFirewall=0), "open", "info"),
    (lambda pc: pc.rules["local"].update(x=ALLOW + "RA4=10.77.0.7|Name=Phone|"), "partial", "info"),
    (lambda pc: pc.rules["local"].update(x=ALLOW.replace("Allow", "Block") + "Name=No|"), "blocked", "bad"),
    (lambda pc: pc.rules["local"].update(x=ALLOW.replace("Allow", "Block") + "IFType=Lan|Name=Office|", y=ALLOW + "Name=All|"), "unknown", "warn")])
async def test_each_state_of_a_row(page, pc, change, state, level):
    change(pc)
    row = next(one for one in (await page("GET"))[1]["ports"] if one["id"] == "wireguard")
    assert (row["state"], row["level"]) == (state, level) and row["message"] and "allow" not in row["actions"]
    assert row["holder"] == ({"program": "node.exe", "pid": 5120} if state == "taken" else None)
    assert code(await page.offer("allow", "wireguard")) == (409, "not_offered")


async def test_other_ports_that_neura_knows(page, pc, monkeypatch):
    page.app.state.link_port = (ADDRESS, 47873)
    page.app.state.pairing._address, page.app.state.pairing._port = "192.168.1.20", 50123
    pc.sockets += [windows.Socket("10.77.0.5", 47873, os.getpid()), windows.Socket("192.168.1.20", 50123, os.getpid()), windows.Socket("127.0.0.1", 9333, 77)]
    get_settings().freebuff = True
    rows = {row["id"]: row for row in (await page("GET"))[1]["ports"]}
    assert rows["linking"]["state"] == "missing" and rows["linking"]["actions"] == ["allow", "settings"]
    assert rows["pairing"]["reach"] == "lan" and rows["pairing"]["state"] == "missing" and rows["pairing"]["actions"] == ["settings"]
    assert rows["freebuff"]["state"] == "local" and rows["freebuff"]["listening"]
    assert "control the Neura dashboard" not in (await page.offer("allow", "linking"))[1]["warning"]


@pytest.mark.parametrize("addresses,shown,state,level,reach", [
    (["0.0.0.0"], "0.0.0.0", "ok", "warn", "lan"), (["::"], "::", "ok", "warn", "lan"), (["127.0.0.1", "192.168.1.20"], "192.168.1.20", "ok", "warn", "lan"),
    (["::1"], "::1", "local", "ok", "here"), (["127.0.0.1"], "127.0.0.1", "local", "ok", "here"), ([], "127.0.0.1", "closed", "info", "nobody")])
async def test_where_a_local_model_server_really_listens(page, pc, addresses, shown, state, level, reach):
    from dataclasses import replace

    pc.adapters[1] = replace(pc.adapters[1], addresses=(("192.168.1.20", 24), ("2001:db8::5", 64)))
    get_settings().mlx_mode, get_settings().mlx_port = "external", 1234
    pc.sockets, pc.rules["local"] = [windows.Socket(address, 1234, 5120) for address in addresses], {"a": ALLOW + "Name=All|"}
    row = next(row for row in (await page("GET"))[1]["ports"] if row["id"] == "assistant")
    assert (row["address"], row["state"], row["level"], row["reach"]) == (shown, state, level, reach)
    if reach == "lan":
        assert "Other devices can reach" in row["title"] and "127.0.0.1" in row["next"] and row["actions"] == ["settings"]
        assert next(one for one in (await page("GET", "/others"))[1]["programs"])["ports"][0]["open"] == "yes"
        pc.rules["local"] = {"b": ALLOW.replace("Allow", "Block") + "Name=B|"}
        row = next(row for row in (await page("GET"))[1]["ports"] if row["id"] == "assistant")
        assert (row["state"], row["reach"], row["title"]) == ("local", "here", "Only this computer") and "turns them away" in row["message"]


async def test_a_dashboard_on_an_ipv6_network_is_not_called_local(page, pc):
    get_settings().host = "2001:db8::5"
    from dataclasses import replace

    pc.adapters[1] = replace(pc.adapters[1], addresses=(("2001:db8::5", 64),))
    pc.sockets, pc.rules["local"] = [windows.Socket("2001:db8::5", 8090, os.getpid())], {"a": ALLOW + "Name=All|"}
    row = (await page("GET"))[1]["ports"][0]
    assert (row["id"], row["address"], row["reach"], row["state"]) == ("dashboard", "2001:db8::5", "lan", "ok")


async def test_old_and_changed_rules_of_neura(page, pc):
    name = "Neura-WireGuard-10.77.0.9-TCP-8091"
    pc.rules["local"][name] = ALLOW + (f"Protocol=6|Profile=Public|LPort=8091|LA4=10.77.0.9|RA4=10.77.0.0/255.255.255.0|IF={{0}}|App=C:\\p.exe|Name={name}|")
    pc.rules["local"]["Neura-WireGuard-10.77.0.9-TCP-8092"] = ALLOW + "Name=Neura-WireGuard-10.77.0.9-TCP-8092|"
    rules = (await page("GET"))[1]["rules"]
    assert [(one["used"], one["actions"], bool(one["note"])) for one in rules] == [(False, ["remove"], True), (False, [], True)]
    assert code(await page.offer("remove", rules[1]["id"])) == (409, "not_offered")


# ---------------------------------------------------------------------------
# Other programs


async def test_others_change_and_undo(page, pc, caplog):
    caplog.set_level(logging.DEBUG)
    status, said = await page("GET", "/others")
    program, rule = said["programs"][0], said["rules"][0]
    assert status == 200 and program["program"] == "node.exe" and program["folder"] == "C:\\tools" and program["ports"][0]["actions"] == ["block"]
    assert NODE not in str(said) and rule["actions"] == ["turn_off", "only_wireguard", "only_lan"] and rule["from"] == "Anyone" and rule["on"]
    offer = (await page.offer("turn_off", rule["id"]))[1]
    assert offer["button"] == "Turn off" and offer["warning"] and "administrator" in offer["system"]
    result = (await page.apply(offer))[1]
    change, = result["ports"]["changes"]
    assert result["result"] == "done" and change["actions"] == ["undo"] and change["action"] == "turn_off" and change["note"] is None
    rule = (await page("GET", "/others"))[1]["rules"][0]
    assert rule["changed"]["id"] == change["id"] and rule["actions"] == ["turn_on"] and not rule["on"]
    result = (await page.apply((await page.offer("undo", change["id"]))[1]))[1]
    assert result["result"] == "done" and result["ports"]["changes"] == [] and "Active=TRUE" in pc.rules["local"][NODE]
    said = [record.getMessage() for record in caplog.records if record.name.startswith("qwen_proxy")]
    assert not any(word in line for line in said for word in ("node", "Node", "Query User", "C:\\tools"))
    assert sum("one change of the firewall: done" in line for line in said) == 2


async def test_a_record_written_by_somebody_else(page, pc):
    """Any program of this user can write the file, and the undo ends with an administrator."""
    import json

    from qwen_proxy.settings import config_dir

    rule = ALLOW.replace("TRUE", "FALSE") + "Protocol=6|LPort=3389|Name=Far control|"
    pc.rules["local"]["RDP"] = rule
    row = {"id": "c-1", "at": "2027-01-01T10:00:00-05:00", "action": "turn_off", "platform": "win32", "rule": "RDP", "before": rule.replace("FALSE", "TRUE"),
           "after": rule, "text": "Turned off the rule “Node”", "open": False, "remote": [], "program": "", "port": 0}
    (config_dir() / "firewall-changes.json").write_text(json.dumps([row]), encoding="utf-8")
    assert (await page("GET"))[1]["changes"][0]["text"] == "Turned off the rule “Far control”"
    status, offer = await page.offer("undo", "c-1")
    assert status == 200 and "Remote Desktop" in offer["warning"] and offer["strong"] and ["Rule", "Far control"] in offer["details"] and "Node" not in str(offer)
    (config_dir() / "firewall-changes.json").write_text("{", encoding="utf-8")
    status, said = await page("GET")
    assert status == 200 and said["changes"] == [] and any(str(config_dir() / "firewall-changes.json") in note for note in said["notes"]) and len(said["ports"]) == 2
    offer = (await page.offer("turn_off", (await page("GET", "/others"))[1]["rules"][0]["id"]))[1]
    assert (await page.apply(offer))[1]["result"] == "failed" and not pc.asked


async def test_each_offer_is_for_what_was_shown(page, pc, monkeypatch):
    rule = (await page("GET", "/others"))[1]["rules"][0]
    for body in ({}, {"action": "turn_off"}, {"action": "format", "id": rule["id"]}, {"action": "turn_off", "id": 5},
                 {"action": "turn_off", "id": rule["id"], "more": 1}):
        assert code(await page("POST", "/offer", body)) == (400, "invalid_request")
    assert code(await page.offer("turn_on", rule["id"])) == code(await page.offer("undo", "c-x")) == (409, "not_offered")
    offer = (await page.offer("turn_off", rule["id"]))[1]
    for body in ({"offer": offer["offer"]}, {"offer": offer["offer"], "confirm": 1}, {"offer": offer["offer"], "confirm": True, "x": 1}):
        assert code(await page("POST", "/apply", body)) == (400, "invalid_request")
    assert code(await page("POST", "/apply", {"offer": "x", "confirm": True})) == (409, "offer_gone")
    pc.rules["local"][NODE] = PYTHON.replace("Public", "Private")
    assert (await page.apply(offer))[1]["result"] == "changed" and not pc.asked
    offer = (await page.offer("turn_off", (await page("GET", "/others"))[1]["rules"][0]["id"]))[1]
    now = firewall_api.time.monotonic()
    monkeypatch.setattr(firewall_api.time, "monotonic", lambda: now + 301)
    assert code(await page.apply(offer)) == (409, "offer_gone")


async def test_cancelled_and_one_at_a_time(page, pc):
    rule = (await page("GET", "/others"))[1]["rules"][0]
    first, second = (await page.offer("turn_off", rule["id"]))[1], (await page.offer("only_lan", rule["id"]))[1]
    entered, release = threading.Event(), threading.Event()
    pc.meanwhile, pc.answer = lambda: (entered.set(), release.wait(20)), 1223
    import asyncio

    asking = asyncio.create_task(page.apply(first))
    try:
        assert await asyncio.to_thread(entered.wait, 20)
        assert code(await page.apply(second)) == (409, "busy")
        assert (await page("GET"))[1]["changes"][0]["note"].startswith("Waiting for your answer")
    finally:
        release.set()
    status, result = await asking
    assert result["result"] == "cancelled" and "Nothing was changed" in result["message"] and result["ports"]["changes"] == []
    pc.meanwhile, pc.answer = None, 0
    assert (await page.apply(second))[1]["result"] == "done"


async def test_switched_off_or_stopping_while_it_waits(page, pc, monkeypatch):
    offer = (await page.offer("turn_off", (await page("GET", "/others"))[1]["rules"][0]["id"]))[1]
    monkeypatch.setattr(eventlog, "stopping", lambda: True)
    assert (await page.apply(offer))[1]["result"] == "changed" and not pc.asked and not changes.BUSY.locked()


async def test_what_cannot_be_read_is_an_answer(page, pc, monkeypatch):
    def refused():
        raise PermissionError("C:/secret")

    monkeypatch.setattr(windows, "sockets", refused)
    status, said = await page("GET")
    assert (status, said["error"]["code"]) == (409, "not_readable") and "PermissionError" in said["error"]["message"] and "secret" not in str(said)


async def test_system_settings(page, pc, monkeypatch):
    opened = []
    monkeypatch.setattr(firewall_api, "_open_settings", lambda: opened.append(1))
    assert await page("POST", "/system-settings", {}) == (200, {"opened": True}) and opened == [1]

    def no():
        raise OSError

    monkeypatch.setattr(firewall_api, "_open_settings", no)
    status, said = await page("POST", "/system-settings", {})
    assert (status, said["error"]["code"]) == (409, "not_opened") and "Windows Security" in said["error"]["message"]


# ---------------------------------------------------------------------------
# The other systems, and the light check


async def test_mac(monkeypatch):
    fake = Mac(monkeypatch)
    page = started()
    said = (await page("GET"))[1]
    row = next(one for one in said["ports"] if one["id"] == "wireguard")
    assert said["platform"] == "mac" and row["state"] == "missing" and row["actions"] == ["allow", "settings"] and "pf" in said["notes"][0]
    offer = (await page.offer("allow", "wireguard"))[1]
    assert dict(offer["details"])["Ports"].startswith("Every port of this program") and "macOS then asks" in offer["system"]
    result = (await page.apply(offer))[1]
    assert result["result"] == "done" and fake.apps == {"/opt/Python.app": True} and result["ports"]["changes"][0]["actions"] == ["undo"]
    assert (await page.apply((await page.offer("undo", result["ports"]["changes"][0]["id"]))[1]))[1]["result"] == "done" and fake.apps == {}
    others = (await page("GET", "/others"))[1]
    assert others["programs"][0]["program"] == "node" and others["programs"][0]["folder"] == "/usr/local/bin"


async def test_linux_says_so_without_an_error(monkeypatch):
    from firewall_fakes import platform
    from qwen_proxy import tunnel

    platform(monkeypatch, "linux")
    monkeypatch.setattr(tunnel, "has_address", lambda address: True)
    page = started()
    status, said = await page("GET")
    assert status == 200 and said["platform"] == "other" and said["firewall"]["state"] == "not_checked" and not said["can_open_settings"]
    assert [(row["id"], row["state"], row["actions"]) for row in said["ports"]] == [("dashboard", "local", []), ("wireguard", "not_checked", [])]
    assert (await page("GET", "/others"))[1]["notes"] == ["Not checked on Linux."]
    assert check(ADDRESS, 8090).state == "not_checked"


def test_the_light_check_needs_no_switch_and_never_raises(pc, monkeypatch):
    pc.sockets.append(windows.Socket("10.77.0.5", 47873, os.getpid()))
    assert check(ADDRESS, 47873).state == "missing" and check("nonsense", 1).state == "unknown" and not pc.asked
    monkeypatch.setattr(windows, "adapters", lambda: 1 / 0)
    assert check(ADDRESS, 47873).state == "unknown"
