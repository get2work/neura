"""The Mac side over published output of Apple's tools. NOT TRIED ON A MAC: what these fakes say is what others printed there."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from firewall_fakes import ADDRESS, Mac
from qwen_proxy.ports import mac

PYTHON = "/opt/Python.app/Contents/MacOS/Python"


# socketfilterfw: devnote-macos-firewall-enablement, munkireport/firewall, apple.stackexchange 342673 (10.14) and the CIS benchmark.
@pytest.mark.parametrize("text,on", [
    ("Firewall is enabled. (State = 1)\n", True), ("Firewall is disabled. (State = 0)\n", False), ("Firewall is on for essential services (State = 2)", True),
    ("Firewall has block all state set to disabled.\n", False), ("Firewall has block all state set to enabled.\n", True),
    ("Firewall is blocking all non-essential incoming connections.\n", True), ("Block all DISABLED!\n", False),
    ("Stealth mode enabled\n", True), ("Firewall stealth mode is on\n", True), ("Firewall stealth mode is off\n", False),
    ("Automatically allow built-in signed software ENABLED.\nAutomatically allow downloaded signed software DISABLED.\n", False),
    ("Automatically allow signed built-in software DISABLED.\nAutomatically allow downloaded signed software ENABLED.\n", True), ("", None), ("socketfilterfw: what?", None),
    ("Firewall is set to block all non-essential incoming connections\n", True), ("Block all INCOMING ENABLED!", True), ("Block all ENABLED! ", True),
    ("Firewall is blocking all non-essential incoming connections. (State = 2)", True),
    # Words nobody has seen yet, or that say two things.
    ("Firewall is not blocking all incoming connections", None), ("Firewall is enabled. (State = 0)", None), ("Firewall is enabled. (State = 7)", None),
    ("Block all is disabled while the tunnel is on", None), ("Error: Firewall is disabled", None)])
def test_states(text, on):
    assert mac.parse_state(text) is on


def test_published_list_of_programs():
    # serverfault 312526 and apple.stackexchange 327062
    text = ("ALF: total number of apps = 3 \n\n1 :  /Applications/some.app \n ( Allow incoming connections ) \n\n2 :  /Applications/another one.app \n"
            " ( Block incoming connections ) \n\n3 :  /System/Library/PrivateFrameworks/ApplePushService.framework/apsd \n     ( Block incoming connections )\n")
    assert mac.parse_apps(text) == (("/Applications/some.app", True), ("/Applications/another one.app", False),
                                    ("/System/Library/PrivateFrameworks/ApplePushService.framework/apsd", False))
    odd = text.replace("( Allow incoming connections )", "( Allow incoming connections from Apple )")
    assert mac.parse_apps(odd)[0] == ("/Applications/some.app", None) and len(mac.parse_apps(odd)) == 3
    assert mac.parse_apps(text.replace("apps = 3", "apps = 4")) is mac.parse_apps(text.partition("\n")[2]) is None  # cut short, or no list at all
    assert mac.parse_apps("ALF: total number of apps = 0 \n") == () and mac.parse_apps("") is mac.parse_apps("Not allowed") is None


def test_field_output_of_lsof():
    # lsof(8), OUTPUT FOR OTHER PROGRAMS: p starts a process, f a file; the name is that of lsof's table.
    text = "p501\ncControlCenter\nf9\nn*:7000\nf10\nn*:7000\np82109\ncpython3.12\nf15\nn127.0.0.1:8090\nf16\nn[::1]:8090\nf17\nn[fe80::1%en0]:22\nnjunk\n"
    assert mac.parse_listeners(text) == [(501, "ControlCenter", "0.0.0.0", 7000), (82109, "python3.12", "127.0.0.1", 8090),
                                         (82109, "python3.12", "::1", 8090), (82109, "python3.12", "fe80::1%en0", 22)]


@pytest.fixture
def computer(monkeypatch):
    return Mac(monkeypatch)


def check():
    return mac.inspect(ADDRESS, 8090, os.getpid())


def test_every_state(computer):
    report = check()
    assert report.state == "missing" and "may ask you once" in report.message and "/opt/Python.app\n" in report.proposal
    computer.apps["/opt/Python.app"] = False
    assert check().state == "blocked" and check().proposal and "administrator" in check().next
    computer.apps["/opt/Python.app"] = True
    assert (check().state, check().rule, check().proposal) == ("ok", "Python", "")
    computer.block_all = True
    assert check().state == "blocked" and not check().proposal and "Block all" in check().next
    computer.on = False
    assert check().state == "off"
    computer.listeners[1] = (700, "node", "10.77.0.5", 8090)
    assert check().state == "waiting" and "node (process 700)" in check().message
    del computer.listeners[1]
    assert check().state == "waiting" and "Nothing of Neura" in check().message
    assert mac.inspect("", 8090, 5).state == mac.inspect("nonsense", 8090, 5).state == "off"


def test_only_a_clear_yes_is_allowed():
    def judge(on=True, block_all=False, apps=(("/opt/Python.app", True),)):
        return mac.judge(mac.Firewall(on, block_all, False, True, apps), PYTHON)

    assert judge().state == "ok" and judge(block_all=None).state == "unknown" == judge(on=None).state == judge(apps=None).state
    assert judge(apps=(("/opt/Python.app", None),)).state == "unknown" and judge(block_all=True).state == "blocked"
    both = (("/opt/Python.app", True), (PYTHON, False))
    assert judge(apps=both).state == "unknown" and judge(block_all=None).next and not judge(block_all=None).proposal


@pytest.mark.parametrize("whole,blocks,state", [
    ("Firewall is enabled. (State = 2)", "what?", "blocked"), ("Firewall is enabled. (State = 1)", "what?", "unknown"),
    ("Firewall is enabled. (State = 1)", "Firewall is set to block all non-essential incoming connections", "blocked")])
def test_state_two_blocks_all(computer, monkeypatch, whole, blocks, state):
    from qwen_proxy.ports import doors, neura

    computer.apps |= {"/opt/Python.app": True, "/usr/local/bin/node": True}
    real = mac._run
    monkeypatch.setattr(mac, "_run", lambda args, **options: SimpleNamespace(returncode=0, stderr="", stdout={
        "--getglobalstate": whole, "--getblockall": blocks}[args[1]]) if args[1] in ("--getglobalstate", "--getblockall") else real(args, **options))
    assert check().state == state and doors.look([os.getpid()], [8090], ADDRESS).programs[0].ports[0].open == ("no" if state == "blocked" else "unclear")
    assert neura.firewall()["state"] == ("block_all" if state == "blocked" else "unknown")


def test_lsof_that_fails_is_not_nothing(computer, monkeypatch):
    real = mac._run
    monkeypatch.setattr(mac, "_run", lambda args, **options: SimpleNamespace(returncode=1, stdout="", stderr="lsof: no pwd entry") if args[0] == mac._LSOF
                        else real(args, **options))
    computer.apps["/opt/Python.app"] = True
    assert mac.listeners() is None and check().state == "unknown" and "did not list" in check().message


def test_silent_tools_give_a_reason(computer, monkeypatch):
    monkeypatch.setattr(mac, "_run", lambda args, **_: None)
    report = check()
    assert report.state == "unknown" and "did not list" in report.message and report.next
    report = mac.judge(mac.read(), PYTHON)
    assert report.state == "unknown" and "did not say" in report.message and report.next


def test_allow_reads_back_and_passes_the_path_as_an_argument(computer):
    report = check()
    assert mac.apply(report) is report and not computer.asked
    assert mac.apply(report, confirm=True).state == "ok" and computer.asked == [("allow", "/opt/Python.app")]
    computer.apps.clear()
    computer.says_no = True
    assert "cancelled" in mac.apply(report, confirm=True).message and not computer.apps
    computer.says_no, computer.apps = False, {"/opt/Python.app": False}
    assert "Nothing was changed" in mac.apply(report, confirm=True).message and len(computer.asked) == 2


@pytest.mark.parametrize("what,path,seen", [("format", "/a", "0" * 64), ("allow", "a", "0" * 64), ("allow", "/a\nb", "0" * 64), ("allow", "/a", "$(x)")])
def test_nothing_odd_reaches_the_prompt(computer, what, path, seen):
    assert mac.change(what, path, seen) == "failed" and not computer.asked


def test_the_script_quotes_its_data_and_looks_again():
    assert "quoted form of item 2 of argv" in mac._CHANGE and mac._CHANGE.index("exit 10") < mac._CHANGE.index("do shell script")
    assert mac._CHANGE.count("do shell script") == 1 and "with administrator privileges" in mac._CHANGE


@pytest.mark.skipif(sys.platform != "darwin", reason="reads this Mac")
def test_this_mac_answers(monkeypatch):
    import subprocess

    monkeypatch.setattr(mac, "_run", lambda args, seconds=10: subprocess.run(args, capture_output=True, text=True, timeout=seconds, check=False))
    monkeypatch.setattr(mac, "sys", SimpleNamespace(platform="darwin"))
    assert mac.read().on is not None and mac.read().apps is not None and mac.path_of(os.getpid())
