"""Changes of other programs' entries and their undo, over a fake Windows and a fake Mac whose administrator only follows the packet."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from firewall_fakes import ALLOW, BLOCK, OTHER, PYTHON, Mac, Windows
from qwen_proxy import windows_firewall as fw
from qwen_proxy.ports import changes, doors, windows
from qwen_proxy.settings import config_dir

WIREGUARD = "10.77.0.5/24"
NODE = "TCP Query User{21234567-1234-5678-90AB-AABBCCDDEEFF}C:\\tools\\node.exe"
_RUN = subprocess.run


@pytest.fixture
def pc(monkeypatch):
    fake = Windows(monkeypatch)
    fake.sockets += [windows.Socket("0.0.0.0", 3000, 5120), windows.Socket("::", 3000, 5120)]
    fake.rules["local"][NODE] = PYTHON
    monkeypatch.setattr(doors, "_gone", lambda path: "gone" in path)
    return fake


@pytest.fixture
def mac(monkeypatch):
    fake = Mac(monkeypatch)
    monkeypatch.setattr(doors.os.path, "exists", lambda path: "gone" not in str(path))
    return fake


def look():
    return doors.look([os.getpid()], [8090], WIREGUARD)


def plan(action, identifier):
    return doors.plan(action, identifier, [os.getpid()], [8090], WIREGUARD)


def entry(name="Node"):
    return next(one for one in look().entries if one.name == name)


def port():
    return look().programs[0].ports[0]


def taken_back(change=None):
    return doors.undo(change or changes.load()[-1], [8090], WIREGUARD)


def undo():
    return changes.perform(taken_back())


def put(*rows):
    """What any program of this user can write."""
    path = config_dir() / "firewall-changes.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([{
        "id": f"c-{number}", "at": "2026-01-01T10:00:00-05:00", "action": "turn_off", "platform": changes.sys.platform, "rule": "x", "before": None,
        "after": None, "text": "Turned off the rule “Node”", "open": False, "remote": [], "program": "", "port": 0} | row
        for number, row in enumerate(rows)]), encoding="utf-8")


def later(monkeypatch, seconds):
    monkeypatch.setattr(changes, "_age", lambda change: seconds)


def test_what_others_keep_open(pc):
    pc.rules["local"] |= {"svc": ALLOW + r"Protocol=6|LPort=445|App=System|Name=Files|EmbedCtxt=@FirewallAPI.dll,-28502|",
                          "old": ALLOW + r"App=C:\gone\x.exe|Name=Old|", "all": ALLOW + "Name=Everything|",
                          "core": ALLOW + r"Protocol=17|LPort=68|Svc=dhcp|Name=DHCP|EmbedCtxt=@FirewallAPI.dll,-25000|",
                          "store": ALLOW + "Name=App|PFN=Maker.App_x|LUOwn=" + OTHER + "|", "off": ALLOW.replace("TRUE", "FALSE") + "Name=Off|",
                          "block": BLOCK + "Protocol=6|LPort=99|Name=Blocks|", "Neura-WireGuard-10.77.0.5-TCP-8090": ALLOW + "Name=Mine|"}
    pc.rules["group"]["managed"] = ALLOW + "Protocol=6|LPort=7|Name=Managed|"
    pc.sockets += [windows.Socket("0.0.0.0", 445, 4), windows.Socket("127.0.0.1", 999, 5120)]
    seen = look()
    assert [(p.name, p.system, p.level, [(one.port, one.open) for one in p.ports]) for p in seen.programs] == [
        ("node.exe", False, "info", [(3000, "yes")]), ("Windows (System)", True, "info", [(445, "yes")])]
    assert [(e.name, e.reason, e.level, e.actions, bool(e.why_not)) for e in seen.entries] == [
        ("Everything", "Any program on any port.", "look", ("turn_off", "only_wireguard", "only_lan"), False),
        ("Old", "This program is no longer on this computer.", "look", ("turn_off", "only_wireguard", "only_lan"), False),
        ("Node", "Any port of this program, also on public networks.", "info", ("turn_off", "only_wireguard", "only_lan"), False),
        ("App", "Open to everybody, also on public networks.", "info", (), True),
        ("Managed", "Open to everybody, also on public networks.", "info", (), True),
        ("DHCP", "Open to everybody, also on public networks.", "info", (), True),
        ("Files", "Open to everybody, also on public networks.", "info", ("turn_off", "only_wireguard", "only_lan"), False)]
    pc.categories = {key: "Public" for key in pc.categories}
    assert look().programs[0].level == "look" and "public networks" in look().programs[0].reason


@pytest.mark.parametrize("store,why", [("group", "organisation"), ("mdm", "organisation")])
def test_rules_that_are_not_ours_to_change(pc, store, why):
    pc.rules[store]["x"] = pc.rules["local"].pop(NODE)
    assert why in entry().why_not and plan("turn_off", entry().id) is None


def test_core_services_and_unknown_files_get_no_button(pc):
    pc.services[5120] = frozenset(("dhcp",))
    assert port().actions == () and "several services" in port().why_not and plan("block", port().id) is None
    pc.services.clear()
    pc.paths[5120] = None
    pc.rules["local"] = {"a": ALLOW + "Name=All|"}
    assert port().actions == () and "which file" in port().why_not


@pytest.mark.parametrize("action,after", [
    ("turn_off", "Active=FALSE"), ("only_wireguard", "RA4=10.77.0.0/255.255.255.0"), ("only_lan", "RA4=LocalSubnet|RA6=LocalSubnet")])
def test_one_change_of_a_rule_and_back(pc, action, after):
    before = dict(pc.rules["local"])
    made = plan(action, entry().id)
    assert made.before == PYTHON and made.warning and ("Rule", "Node") in made.details
    assert changes.perform(made) == ("done", made.done)
    raw = pc.rules["local"][NODE]
    assert after in raw and list(pc.rules["local"]) == [NODE] and len(pc.asked) == 1
    request = pc.asked[0]
    assert request["rule"] == NODE and request["digest"] == base64.b64encode(hashlib.sha256(PYTHON.encode()).digest()).decode()
    assert not any(word in pc.scripts[0] for word in ("node.exe", "Query User", "10.77"))
    change, = changes.load()
    assert (change.action, change.before, change.after, change.open) == (action, PYTHON, raw, False) and entry().changed == change
    assert doors.why_not_undo(change, [change]) == "" and undo() == ("done", "It is as it was before.")
    assert {name: text.partition("|")[2] for name, text in pc.rules["local"].items()} == {name: text.partition("|")[2] for name, text in before.items()}
    assert changes.load() == [] and entry().changed is None


def test_a_restricted_rule_gets_its_addresses_back(pc):
    pc.rules["local"][NODE] = raw = PYTHON + "RA4=10.0.0.0/255.0.0.0|RA4=192.168.1.5|RA6=fe80::1|"
    assert entry().actions == ("turn_off", "only_wireguard")  # it does not let the local network in now, so it never will
    assert changes.perform(plan("only_wireguard", entry().id))[0] == "done" and "192.168.1.5" not in pc.rules["local"][NODE]
    assert undo()[0] == "done" and fw.rules.same(fw.rules.parse("", pc.rules["local"][NODE]), fw.rules.parse("", raw))


@pytest.mark.parametrize("remote", ["RA4=Intranet|", "RA4=LocalSubnet|", "RA42=Ply2Renders|", "RA4=10.77.0.3|", "RA4=10.77.0.0/255.255.255.0|",
                                    "RA4=LocalSubnet|RA4=10.0.0.0/255.0.0.0|"])
def test_no_narrowing_that_widens_or_cannot_be_put_back(pc, remote):
    pc.rules["local"][NODE] = PYTHON + remote
    assert entry().actions == ("turn_off",)


def test_block_a_program_and_allow_it_again(pc):
    made = plan("block", port().id)
    name = changes.block_name(r"C:\tools\node.exe", 3000)
    assert ("Port", "TCP 3000") in made.details and "no longer work" in made.warning and not made.strong and made.rule == name
    assert changes.perform(made)[0] == "done" and port().open == "no" and port().actions == ("unblock",) and port().changed.text.startswith("Blocked node.exe")
    assert pc.asked[0]["program"] == r"C:\tools\node.exe" and pc.rules["local"][name].startswith("v2.33|Action=Block|")
    again = plan("unblock", port().id)
    assert again.button == "Allow again" and changes.perform(again)[0] == "done"
    assert list(pc.rules["local"]) == [NODE] and port().open == "yes" and changes.load() == []


def test_turn_on_is_the_undo_of_turn_off_also_after_a_restart(pc):
    changes.perform(plan("turn_off", entry().id))
    path = config_dir() / "firewall-changes.json"
    assert json.loads(path.read_text(encoding="utf-8"))[0]["before"] == PYTHON
    assert entry().reason == "Turned off by Neura." and entry().actions == ("turn_on",) and not entry().on
    assert changes.perform(plan("turn_on", entry().id))[0] == "done" and entry().on and changes.load() == []


def test_undo_says_why_it_cannot(pc):
    changes.perform(plan("only_lan", entry().id))
    changes.perform(plan("turn_off", entry().id))
    first, second = changes.load()
    assert "newer change" in doors.why_not_undo(first, [first, second]) and doors.why_not_undo(second, [first, second]) == ""
    pc.rules["local"][NODE] = pc.rules["local"][NODE].replace("Name=Node", "Name=Theirs")
    assert "Somebody else" in doors.why_not_undo(second, [first, second]) and not any(one.name == "Theirs" for one in look().entries)
    del pc.rules["local"][NODE]
    assert "gone" in doors.why_not_undo(second, [first, second])


@pytest.mark.parametrize("code,result", [(1223, "cancelled"), (10, "changed"), (11, "failed"), (-1, "failed"), (1, "failed")])
def test_nothing_is_kept_of_a_change_that_did_not_happen(pc, code, result):
    pc.answer = code
    assert changes.perform(plan("turn_off", entry().id))[0] == result and changes._read() == [] and pc.rules["local"] == {NODE: PYTHON}


def test_a_rule_that_changed_since_it_was_shown_is_left_alone(pc):
    made = plan("turn_off", entry().id)
    pc.meanwhile = lambda: pc.rules["local"].update({NODE: PYTHON.replace("Public", "Private")})
    assert changes.perform(made)[0] == "changed" and changes._read() == []  # the packet no longer fits: the script did nothing, somebody else did
    assert pc.rules["local"] == {NODE: PYTHON.replace("Public", "Private")}
    pc.meanwhile = None
    assert changes.perform(made)[0] == "changed" and len(pc.asked) == 1


def test_windows_changing_more_than_asked_is_told(pc):
    pc.twist = lambda raw: raw.replace("Profile=Public|", "")
    result, message = changes.perform(plan("turn_off", entry().id))
    assert result == "failed" and "not as it was asked" in message and len(changes.load()) == 1
    pc.twist = None
    assert undo()[0] == "failed" and "Profile" not in pc.rules["local"][NODE]


def test_without_a_record_there_is_no_change(pc, monkeypatch):
    def full(*_):
        raise OSError

    monkeypatch.setattr(changes, "_write", full)
    assert changes.perform(plan("turn_off", entry().id)) == ("failed", changes.NO_WRITE) and not pc.asked


def test_a_change_is_told_also_when_its_record_cannot_be_finished(pc, monkeypatch):
    def full(*_):
        raise OSError

    write = changes._write
    pc.meanwhile = lambda: monkeypatch.setattr(changes, "_write", full)
    assert changes.perform(plan("turn_off", entry().id))[0] == "done" and changes._read()[0].open
    monkeypatch.setattr(changes, "_write", write)
    pc.meanwhile = None
    later(monkeypatch, 130)
    assert not changes.load()[0].open and undo()[0] == "done"


def test_a_server_that_ended_while_windows_asked_finds_out_later(pc, monkeypatch):
    class Killed(BaseException):
        pass

    def killed():
        raise Killed

    pc.meanwhile = killed
    monkeypatch.setattr(fw, "elevated", lambda script, request, live: pc.runas(fw._command(script, request)))
    for happened in (False, True):
        with pytest.raises(Killed):
            changes.perform(plan("turn_off", entry().id))
        # The question is still on the screen: the new server waits with the answer.
        later(monkeypatch, 60)
        assert changes.load()[0].open and entry().changed is None and taken_back() is None
        if happened:
            pc.rules["local"][NODE] = PYTHON.replace("TRUE", "FALSE")
            assert changes.load()[0].open
        later(monkeypatch, 130)
        assert [one.open for one in changes.load()] == [False] * happened == [one.open for one in changes._read()]
    pc.meanwhile = None
    assert not changes.load()[0].open and undo()[0] == "done"


def test_stopping_the_server_or_the_switch_ends_it_before_the_prompt(pc):
    assert changes.perform(plan("turn_off", entry().id), lambda: False)[0] == "changed" and not pc.asked


@pytest.mark.parametrize("raw,port_,word,strong", [
    (r"Protocol=6|LPort=3389|App=C:\tools\node.exe|Name=Node|", 0, "Remote Desktop", True), (r"Protocol=6|LPort=22|Name=Node|", 0, "SSH", True),
    (r"Protocol=6|LPort=445|App=System|Name=Node|EmbedCtxt=@FirewallAPI.dll,-28502|", 0, "shared folders", False),
    (r"Protocol=17|App=C:\Program Files\WireGuard\wireguard.exe|Name=Node|", 0, "WireGuard network", True),
    (r"Protocol=6|LPort=8090|Name=Node|", 0, "reach Neura", True), (r"App=C:\Program Files\Python\python.exe|Name=Node|", 0, "reach Neura", True),
    (r"App=C:\gone\x.exe|Name=Node|", 0, "nothing should stop working", False)])
def test_warnings_name_the_consequence(pc, raw, port_, word, strong):
    pc.rules["local"] = {"x": ALLOW + raw}
    made = plan("turn_off", entry().id)
    assert word in made.warning and made.strong is strong
    pc.connected = True
    assert ("lock yourself out" in plan("turn_off", entry().id).warning) is (word in ("Remote Desktop", "SSH"))


def test_texts_of_other_programs_stay_data(pc):
    evil = "x'; Remove-Item C:\\ -Recurse #\n<script>$(calc)</script>"
    pc.rules["local"] = {evil: ALLOW + f"Name={evil}|"}
    one = entry(doors._shown(evil))
    made = plan("turn_off", one.id)
    assert "\n" not in one.name and changes.perform(made)[0] == "done"
    assert pc.asked[0]["rule"] == evil and "Remove-Item" not in pc.scripts[0] and made.details[0][1] == one.name


# ---------------------------------------------------------------------------
# The record is a file that any program of this user can write


RDP = ALLOW.replace("TRUE", "FALSE") + "Protocol=6|LPort=3389|Name=Far control|"


def words(made):
    return " ".join([made.title, made.warning or "", *(f"{label}: {text}" for label, text in made.details)])


def test_a_forged_undo_says_what_it_really_does(pc):
    pc.rules["local"]["RDP"] = RDP
    put({"rule": "RDP", "before": RDP.replace("FALSE", "TRUE"), "after": RDP})
    change, = changes.load()
    assert change.text == "Turned off the rule “Far control”"  # the list, too, takes the words from the rule
    made = taken_back()
    assert ("Rule", "Far control") in made.details and ("From now on", "On: it lets in Anyone") in made.details and ("Ports", "3389 (TCP)") in made.details
    assert made.strong and "reach Remote Desktop on this computer again" in made.warning and "Node" not in words(made) and "turn this rule on" in made.title.lower()


def test_a_forged_undo_removes_no_rule_of_others(pc):
    theirs = BLOCK + "Protocol=6|LPort=445|Name=Company block SMB|"
    name = changes.block_name(r"C:\tools\node.exe", 3000)
    for rule, raw in {"SMB": theirs, name: theirs, name + "0": theirs.replace("Company block SMB", name + "0"),
                      "Neura-Block-TCP-445-01234567": BLOCK + "Protocol=6|LPort=445|App=System|Name=Neura-Block-TCP-445-01234567|"}.items():
        pc.rules["local"] = {rule: raw}
        put({"action": "block", "rule": rule, "after": raw, "text": "Blocked node.exe, port 3000, from other computers"})
        assert taken_back() is None and "did not make this rule" in doors.why_not_undo(changes.load()[0], changes.load())


def test_a_forged_undo_names_every_address_it_lets_in(pc):
    narrow = ALLOW + "Protocol=6|LPort=5985|RA4=10.0.0.9|Name=WinRM|"
    pc.rules["local"]["W"] = narrow
    put({"action": "only_lan", "rule": "W", "before": narrow.replace("RA4=10.0.0.9|", ""), "after": narrow})
    made = taken_back()
    assert made.remote == ("Any",) and ("Now", "10.0.0.9") in made.details and ("From now on", "Anyone") in made.details
    assert "lets in: Anyone" in made.warning and "remote management" in made.warning and made.strong
    many = "".join(f"RA4=10.0.0.{n}|" for n in range(20, 29)) + "RA4=8.0.0.0-9.255.255.255|"
    put({"action": "only_lan", "rule": "W", "before": narrow.replace("RA4=10.0.0.9|", many), "after": narrow})
    made = taken_back()
    assert "8.0.0.0-9.255.255.255" in dict(made.details)["From now on"] and "more" not in dict(made.details)["From now on"]
    assert "remote management" in made.warning and "no longer be managed" in made.warning  # 10.0.0.9 itself loses it
    long = "2001:0db8:1111:2222:3333:4444:5555:6666-2001:0db8:ffff:ffff:ffff:ffff:ffff:fffe"
    for way, before, after in ((1, f"RA6={long}|", "RA4=10.0.0.9|"), (0, "RA4=10.0.0.9|", f"RA6={long}|")):
        pc.rules["local"]["W"] = narrow.replace("RA4=10.0.0.9|", after)
        put({"action": "only_lan", "rule": "W", "before": narrow.replace("RA4=10.0.0.9|", before), "after": pc.rules["local"]["W"]})
        made = taken_back()
        assert dict(made.details)[("Now", "From now on")[way]] == long and (long in made.warning) is bool(way)
    pc.rules["local"]["W"] = narrow
    halves = "RA4=0.0.0.0/1|RA4=128.0.0.0/1|"
    put({"action": "only_lan", "rule": "W", "before": narrow.replace("RA4=10.0.0.9|", halves), "after": narrow})
    assert dict(taken_back().details)["From now on"] == "Anyone"


@pytest.mark.parametrize("raw,change", [
    (BLOCK + "Name=Company|", {"action": "turn_on"}), (BLOCK.replace("TRUE", "FALSE") + "Name=Company|", {}),  # never a rule that blocks
    (ALLOW.replace("Dir=In", "Dir=Out") + "Name=Out|", {"action": "turn_on"}), (ALLOW + "Name=On already|", {}),
    (ALLOW.replace("TRUE", "FALSE") + "Protocol=17|LPort=68|Svc=dhcp|Name=DHCP|", {}), (ALLOW.replace("TRUE", "FALSE") + f"Name=X|LUOwn={OTHER}|", {}),
    (ALLOW + "Name=X|RA4=10.0.0.9|", {"action": "only_lan", "before": ALLOW + "Name=X|RA4=Internet|"}),
    (ALLOW + "Name=X|RA4=10.0.0.9|", {"action": "only_lan", "before": "nonsense"}), (ALLOW + "Name=X|", {"action": "block"})])
def test_a_forged_undo_of_what_neura_never_changes(pc, raw, change):
    pc.rules["local"]["x"] = raw
    put({"after": raw, "before": raw.replace("TRUE", "*").replace("FALSE", "TRUE").replace("*", "FALSE")} | change)
    assert taken_back() is None and doors.why_not_undo(changes.load()[0], changes.load())


@pytest.mark.parametrize("row", [
    {"id": 5}, {"id": "../x"}, {"rule": None}, {"before": 5}, {"open": "no"}, {"port": "3"}, {"remote": "10.0.0.1"}, {"remote": [5]}, {"at": "soon"},
    {"at": "2027-01-01T10:00:00"}, {"action": "format"}, {"platform": "linux"}, {"text": ["x"]}])
def test_rows_that_are_no_change_are_left_out_and_kept_in_the_file(pc, row):
    put(row, {"rule": NODE, "before": PYTHON, "after": PYTHON.replace("TRUE", "FALSE"), "new_field": 1})
    assert [one.rule for one in changes._read()] == [NODE]
    assert changes.perform(plan("turn_off", entry().id))[0] == "done"
    saved = json.loads((config_dir() / "firewall-changes.json").read_text(encoding="utf-8"))
    assert len(saved) == 2 and row.items() <= saved[0].items()  # the stale one of the same rule is over


def test_an_unreadable_record_is_never_written_over(pc, monkeypatch):
    changes.perform(plan("turn_off", entry().id))
    pc.rules["local"]["b"] = PYTHON.replace("Name=Node", "Name=B")
    made, path, real, times = plan("turn_off", entry("B").id), config_dir() / "firewall-changes.json", Path.read_text, []
    before = path.read_bytes()

    def locked(self, *args, **options):
        if self.name == path.name and len(times) < most:
            times.append(1)
            raise PermissionError(13, "sharing violation")
        return real(self, *args, **options)

    monkeypatch.setattr(Path, "read_text", locked)
    most = 1  # another server writes it this moment
    assert len(changes._read()) == 1
    most = 999
    assert changes.perform(made) == ("failed", changes.no_record()) and path.read_bytes() == before and len(pc.asked) == 1
    with pytest.raises(changes.NoRecord):
        changes.load()
    seen = look()  # the list is there all the same, and says so
    assert changes.no_record() in seen.notes and seen.programs and all(one.changed is None for one in seen.entries)
    most = 0
    path.write_text("[{", encoding="utf-8")
    assert changes.perform(made) == ("failed", changes.no_record()) and path.read_text(encoding="utf-8") == "[{"


@pytest.mark.parametrize("text", ["[" * 200000, "[" * 200000 + "]" * 200000, "null", ""])
def test_a_file_that_is_no_record_is_named_with_its_folder(pc, text):
    path = config_dir() / "firewall-changes.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    note, = [note for note in look().notes if "cannot read what it changed" in note]
    assert str(path) in note and "Move this file" in note and "check again" in note
    assert changes.perform(plan("turn_off", entry().id)) == ("failed", note) and path.read_text(encoding="utf-8") == text and not pc.asked
    path.rename(path.with_name("moved.json"))  # what it says, and it works again
    assert changes.perform(plan("turn_off", entry().id))[0] == "done"


def test_a_prompt_nobody_saw_the_end_of_stays_open(pc, monkeypatch):
    def late(script, request, live):
        raise TimeoutError

    monkeypatch.setattr(fw, "elevated", late)
    result, message = changes.perform(plan("turn_off", entry().id))
    assert result == "failed" and "no answer in time" in message and changes.load()[0].open
    pc.rules["local"][NODE] = PYTHON.replace("TRUE", "FALSE")
    later(monkeypatch, 130)
    assert entry().reason == "Turned off by Neura." and taken_back() is not None


def test_what_was_put_back_by_hand_is_told_for_a_day(pc, monkeypatch):
    changes.perform(plan("turn_off", entry().id))
    pc.rules["local"][NODE] = PYTHON
    change, = changes.load()
    assert "already as it was" in doors.why_not_undo(change, [change]) and entry().changed is None and "turn_off" in entry().actions
    later(monkeypatch, 90000)
    assert changes.load() == [] == changes._read()


def test_a_record_of_a_rule_that_is_gone_leaves_by_itself(pc, monkeypatch):
    changes.perform(plan("turn_off", entry().id))
    pc.rules["local"] = {"other": ALLOW + "Name=Other|"}
    change, = changes.load()
    assert "gone" in doors.why_not_undo(change, [change])  # told for a day
    later(monkeypatch, 90000)

    def refused(path):
        raise PermissionError

    real = windows._values
    answers = [real, refused]
    monkeypatch.setattr(windows, "_values", lambda path: answers.pop(0)(path))
    assert len(changes.load()) == 1 and not answers  # the second reading failed: not certain
    back = {NODE: PYTHON.replace("TRUE", "FALSE")}
    answers = [lambda path: {}, lambda path: back]
    assert len(changes.load()) == 1 and not answers  # or it is there again
    monkeypatch.setattr(windows, "_values", real)
    assert changes.load() == [] == changes._read()


# ---------------------------------------------------------------------------
# The state is always what the firewall does now


_LAN6 = (("2001:db8:1::16", 128), ("2001:db8:1:0:9ed3:c870:bffe:5695", 64), ("fe80::31fb:1b27:bb53:520b", 64))


@pytest.mark.parametrize("addresses,rule,opened", [
    (_LAN6, "RA4=LocalSubnet|RA6=LocalSubnet|", "some"), (_LAN6, "LA6=fe80::/64|", "yes"), (_LAN6, "RA6=fe80::/64|", "some"),
    (_LAN6, "LA6=2001:db8:2::/64|", "no"), (_LAN6[:1], "RA4=LocalSubnet|RA6=LocalSubnet|", "unclear"), (_LAN6, "RA4=LocalSubnet|", "no")])
def test_every_ipv6_address_of_an_adapter_counts(pc, addresses, rule, opened):
    pc.adapters = [replace(pc.adapters[1], addresses=(*addresses, ("192.168.1.20", 24)))]
    pc.sockets = [windows.Socket("::", 3000, 5120)]
    pc.rules["local"] = {NODE: ALLOW + r"Protocol=6|App=C:\tools\node.exe|Name=Node|" + rule}
    assert port().open == opened


def test_the_local_network_of_a_single_address_is_unclear(pc):
    pc.adapters = pc.adapters[:1]  # the tunnel, 10.77.0.5/32
    pc.rules["local"][NODE] = PYTHON + "RA4=LocalSubnet|"
    assert port().open == "unclear"


def test_a_block_that_was_removed_by_hand(pc):
    changes.perform(plan("block", port().id))
    name = changes.block_name(r"C:\tools\node.exe", 3000)
    was = pc.rules["local"].pop(name)
    one = port()
    assert (one.open, one.actions, one.changed) == ("yes", ("block",), None) and "already as it was" in doors.why_not_undo(changes.load()[0], changes.load())
    assert changes.perform(plan("block", one.id))[0] == "done" and port().open == "no" and len(changes.load()) == 1
    # Changed instead: no second rule with the same name, and the way out is said.
    pc.rules["local"][name] = was.replace("TRUE", "FALSE")
    one = port()
    assert (one.open, one.actions, one.changed) == ("yes", (), None) and "Remove it first" in one.why_not


def test_a_block_while_the_firewall_is_off(pc):
    changes.perform(plan("block", port().id))
    pc.profile["local"]["EnableFirewall"] = 0
    assert port().open == "yes" and port().actions == ("unblock",) and "can reach" in look().programs[0].reason


def test_an_adapter_without_firewall_is_open(pc):
    pc.rules["local"] = {}
    assert port().open == "no"
    pc.profile["local"]["DisabledInterfaces"] = pc.adapters[1].guid.lower()
    assert port().open == "yes"


@pytest.mark.parametrize("raw,named,strong", [
    ("Protocol=6|LPort2_10=20-25|", ["SSH"], True), ("Protocol=6|LPort=3000-4000|", ["Remote Desktop"], True),
    ("Protocol=6|LPort=8000-9000|", ["reach Neura"], True), ("Protocol=6|LPort=400-500|", ["shared folders"], False),
    ("Protocol=17|LPort=8000-9000|", [], False), ("Protocol=17|LPort=51000-52000|", ["WireGuard"], True),
    ("Protocol=6|", ["Neura", "Remote Desktop", "SSH", "shared folders", "remote management"], True),
    ("", ["Neura", "WireGuard", "Remote Desktop", "SSH", "shared folders", "remote management"], True),
    (r"App=C:\tools\node.exe|", [], False), ("PFN=Maker.App_x|", [], False)])
def test_warnings_look_at_what_a_rule_covers(pc, raw, named, strong):
    pc.rules["local"] = {"x": ALLOW + raw + "Name=Rule|"}
    made = plan("turn_off", entry("Rule").id)
    assert all(word in made.warning for word in named) and made.strong is strong and (named or "Rule may then" in made.warning)
    pc.connected = True
    assert ("lock yourself out" in plan("turn_off", entry("Rule").id).warning) is bool({"SSH", "Remote Desktop"} & set(named))
    narrowed = plan("only_lan", entry("Rule").id)
    assert all(word in narrowed.warning for word in named) is (strong or not named)


_STUBS = r"""
function Raw { if ($q.test -eq 'gone') { return $null }; if ($script:reads++ -ge 1 -and $q.test -eq 'later') { return 'other' }; return $q.raw }
function Fake-Get-NetFirewallRule($PolicyStore,[switch]$All) {
    if ($PolicyStore -ne 'PersistentStore') { throw 'store' }
    [pscustomobject]@{Name='other'}; [pscustomobject]@{Name=$q.rule.ToUpper() + 'x'}; [pscustomobject]@{Name=$q.rule}
    if ($q.test -eq 'two') { [pscustomobject]@{Name=$q.rule} }
}
function Fake-Set-NetFirewallRule { param([Parameter(ValueFromPipeline)]$InputObject,$Enabled,[string[]]$RemoteAddress)
    process { [Console]::WriteLine((ConvertTo-Json @{set=$InputObject.Name; enabled=$Enabled; remote=$RemoteAddress} -Compress)) } }
function Fake-Remove-NetFirewallRule { param([Parameter(ValueFromPipeline)]$InputObject)
    process { [Console]::WriteLine((ConvertTo-Json @{removed=$InputObject.Name} -Compress)) } }
function Fake-New-NetFirewallRule { param($PolicyStore,$Name,$DisplayName,$Enabled,$Direction,$Action,$Protocol,$LocalPort,$Program)
    [Console]::WriteLine((ConvertTo-Json $PSBoundParameters -Compress)) }
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell")
def test_the_real_powershell_runs_the_script_with_stubbed_commands():
    """Binding, pipelines, exact names with wildcard characters, and every exit, without one real cmdlet of the firewall."""
    rule, blocks = "TCP [x]*'; exit 0 #", "Neura-Block-TCP-3000-0123abcd"
    allow, block = ALLOW + "Name=x|", BLOCK + f"Protocol=6|LPort=3000|App=C:\\n.exe|Name={blocks}|"
    allows = "Neura-WireGuard-10.77.0.5-TCP-8090"

    def run(**request):
        text = re.sub(r"function Raw \{.*?\n\}\n", "", changes._CHANGE, count=1, flags=re.S)
        text = re.sub(r"\b(?:Get|Set|New|Remove)-Net", r"Fake-\g<0>", text)
        text = text.replace("function Seen {", _STUBS + "\nfunction Seen {")
        assert "function Raw" in text and not re.search(r"(?<!Fake-)\b(?:Get|Set|New|Remove)-(?!Object)", text)
        full = {"rule": rule, "raw": allow, "until": 999999999999999999, "remote": [], "test": ""} | request
        full = {"digest": base64.b64encode(hashlib.sha256(full["raw"].encode()).digest()).decode()} | full
        command = fw._command(text, full)
        done = _RUN(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW, check=False, timeout=60)
        return done.returncode, json.loads(done.stdout) if done.stdout.strip() else None

    assert run(do="off") == (0, {"set": rule, "enabled": "False", "remote": None}) and run(do="on")[1]["enabled"] == "True"
    assert run(do="from", remote=["10.77.0.0/24"])[1]["remote"] == ["10.77.0.0/24"] and run(do="from", remote=["10.0.0.1", "fe80::1"])[1]["remote"] == ["10.0.0.1", "fe80::1"]
    assert run(do="from", remote=["Any"])[1]["remote"] == ["Any"] and run(do="from", remote=["10.0.0.0/255.0.0.0", "1.1.1.1-1.1.1.9", "LocalSubnet"])[0] == 0
    assert run(do="remove", rule=blocks, raw=block) == (0, {"removed": blocks})
    ours = ALLOW + f"Protocol=6|LPort=8090|Name={allows}|"
    assert run(do="remove", rule=allows, raw=ours) == (0, {"removed": allows})
    assert run(do="block", rule=blocks, port=3000, program="C:\\x y\\n.exe", test="gone") == (0, dict(
        PolicyStore="PersistentStore", Name=blocks, DisplayName=blocks, Enabled="True", Direction="Inbound", Action="Block", Protocol="TCP",
        LocalPort=3000, Program="C:\\x y\\n.exe"))
    assert run(do="block", rule=blocks, port=3000, program="C:\\n.exe") == run(do="off", digest="x") == run(do="off", until=1) == run(do="off", test="gone") == (10, None)
    assert run(do="off", test="later") == (10, None) and run(do="off", test="two") == run(do="format") == (11, None)
    # Nothing but the short list, whatever the server was made to ask for.
    for request in (dict(do="remove"), dict(do="remove", rule="SMB", raw=block), dict(do="remove", rule=blocks + "0", raw=block),
                    dict(do="remove", rule=blocks, raw=block.replace("LPort=3000", "LPort=445")), dict(do="remove", rule=blocks, raw=block.replace("=Block", "=Allow")),
                    dict(do="remove", rule=blocks, raw=block.replace(f"Name={blocks}", "Name=Company")), dict(do="remove", rule=allows, raw=ours.replace("=Allow", "=Block")),
                    dict(do="off", raw=block), dict(do="on", raw=allow.replace("Dir=In", "Dir=Out")), dict(do="from"), dict(do="from", remote=["Any", "10.0.0.1"]),
                    dict(do="from", remote=["Internet"]), dict(do="from", remote=["10.0.0.1", "x y"]), dict(do="from", remote=["10.0.0.1"], raw=block),
                    dict(do="block", port=3000, program="C:\\n.exe", test="gone"), dict(do="block", rule=blocks, port=445, program="C:\\n.exe", test="gone"),
                    dict(do="ON")):
        assert run(**request) == (11, None), request


# ---------------------------------------------------------------------------
# Mac


def test_mac_block_counts_for_the_program_and_is_undone(mac):
    mac.apps["/usr/local/bin/node"] = True
    seen = look()
    assert [(p.name, p.ports[0].open, p.ports[0].actions) for p in seen.programs] == [("node", "yes", ("block",))]
    assert [(e.name, e.actions) for e in seen.entries] == [("node", ("block",))] and any("pf" in note for note in seen.notes)
    made = plan("block", port().id)
    assert any("Every port of this program" in text for _, text in made.details)
    assert changes.perform(made)[0] == "done" and mac.apps == {"/usr/local/bin/node": False} and port().open == "no"
    assert changes.perform(plan("unblock", entry("node").id))[0] == "done" and mac.apps == {"/usr/local/bin/node": True}


def test_mac_undo_removes_an_entry_that_was_not_there(mac):
    assert port().open == "unclear" and changes.perform(plan("block", port().id))[0] == "done"
    assert undo()[0] == "done" and mac.apps == {} and mac.asked == [("block", "/usr/local/bin/node"), ("forget", "/usr/local/bin/node")]


def test_mac_no_and_a_change_meanwhile(mac):
    mac.says_no = True
    assert changes.perform(plan("block", port().id))[0] == "cancelled" and changes.load() == []
    mac.says_no, mac.meanwhile = False, lambda: mac.apps.update({"/usr/local/bin/node": True})
    assert changes.perform(plan("block", port().id))[0] == "changed" and mac.apps == {"/usr/local/bin/node": True}


def test_mac_lists_old_entries_and_keeps_its_own(mac):
    mac.apps |= {"/Applications/gone.app": True, "/usr/sbin/mDNSResponder": True, "/Applications/Other.app": False}
    assert [(e.name, e.level, e.actions, bool(e.why_not)) for e in look().entries] == [
        ("gone", "look", ("block",), False), ("mDNSResponder", "info", (), True)]


def test_mac_state_is_what_the_firewall_does_now(mac):
    mac.apps["/usr/local/bin/node"] = True
    changes.perform(plan("block", port().id))
    mac.apps["/usr/local/bin/node"] = True  # by hand, in System Settings
    assert (port().open, port().actions, port().changed) == ("yes", ("block",), None) and plan("unblock", port().id) is None
    mac.apps["/usr/local/bin/node"] = False
    mac.on = False
    assert port().open == "yes" and port().actions == ("unblock",)


def test_mac_undo_says_what_it_really_does(mac):
    mac.apps["/Applications/Remote.app"] = False
    put({"action": "block", "rule": "/Applications/Remote.app", "before": "allow", "after": "block", "text": "Blocked node from other computers"})
    assert changes.load()[0].text == "Blocked Remote from other computers"
    made = taken_back()
    assert ("Program", "/Applications/Remote.app") in made.details and ("Now", "Blocked") in made.details and ("From now on", "Allowed") in made.details
    assert made.do == "allow" and "reach Remote" in made.warning and "node" not in words(made)
    put({"action": "block", "rule": "/Applications/Remote.app", "before": "anything", "after": "block"})
    assert taken_back() is None


def test_mac_block_warns_about_neuras_own_program(mac):
    mac.apps["/opt/Python.app"] = True
    made = plan("block", entry("Python").id)
    assert made.strong and "reach Neura" in made.warning


def test_mac_asks_only_about_what_was_shown(mac, monkeypatch):
    mac.apps["/usr/local/bin/node"] = True
    made, real = plan("block", port().id), changes.mac.digest

    def meanwhile(path):
        mac.apps[path] = False
        return real(path)

    monkeypatch.setattr(changes.mac, "digest", meanwhile)
    assert changes.perform(made)[0] == "changed" and not mac.asked and changes._read() == []
