"""The light check of Neura's own port and the one rule that opens it, over a fake Windows. Never touch the real firewall."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import threading
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from firewall_fakes import ADDRESS, ALLOW, BLOCK, LAN_ID, OTHER, PROGRAM, TUNNEL_ID, Windows
from qwen_proxy import tray, tray_firewall, tray_process, windows_firewall as fw
from qwen_proxy.ports import windows

_NAME = "Neura-WireGuard-10.77.0.5-TCP-8090"
_TARGET = (ADDRESS, 8090, os.getpid())
_REAL = {name: getattr(windows, name) for name in ("adapters", "sockets", "categories", "raw_rules", "_values", "profile", "service_running",
                                                 "sids", "Programs", "title", "connected")}
_SYSTEM32, _RUN = fw._system32, subprocess.run


@pytest.fixture(autouse=True)
def pc(monkeypatch):
    return Windows(monkeypatch)


@pytest.mark.parametrize("args,state", [
    (("", 8090, 1224), "off"), (("10.77.0.5/24", 8090, 0), "off"), (("10.77.0.5/32", 8090, 1224), "off"), (("10.77.0.0/24", 8090, 1224), "unknown"),
    (("8.8.8.8/24", 8090, 1224), "unknown"), (("0.0.0.0", 8090, 1224), "unknown"), (("10.77.0.5/24", True, 1224), "unknown"),
    (("10.77.0.5/24", 65536, 1224), "unknown")])
def test_settings_that_cannot_be_checked(pc, monkeypatch, args, state):
    monkeypatch.setattr(windows, "adapters", Mock(side_effect=AssertionError("read")))
    assert fw.inspect(*args).state == state


def test_off_windows(pc):
    fw.sys.platform = "linux"
    assert fw.inspect(*_TARGET).state == fw.apply(fw.Report("missing", ""), confirm=True).state == "off"
    assert not pc.asked


def test_a_rule_that_windows_reports_as_enforced_is_enough(pc):
    """The cause of "status unknown": the old check asked WMI for the adapter, which has no WireGuard adapters, and then wanted an
    enforcement state that Windows never gives. A plain allowing rule is a clear answer, and needs neither."""
    pc.rules["local"]["x"] = ALLOW + f"Protocol=6|Profile=Public|App={PROGRAM.upper()}|Name=Python|Defer=User|"
    report = fw.inspect(*_TARGET)
    assert (report.state, report.rule, report.neura, report.scope) == ("ok", "Python", False, None) and "WireGuard network" in report.message
    assert pc.reads == 0 and not pc.asked  # no PowerShell for a look


def test_rules_of_others_neither_block_nor_blur(pc):
    """The rules that decided on the PC where it was seen: a sandbox user's block of everything, and Store apps."""
    pc.rules["local"] = {"sandbox": BLOCK + f"Name=sandbox|LUAuth=O:LSD:(A;;CC;;;{OTHER})|",
                         "store": ALLOW + "Name=Store|PFN=Microsoft.WindowsStore_8wekyb3d8bbwe|LUOwn=S-1-5-18|Platform=2:6:2|Platform2=GTEQ|"}
    assert fw.inspect(*_TARGET).state == "missing"
    pc.rules["local"]["python"] = ALLOW + f"App={PROGRAM}|Name=Python|"
    assert fw.inspect(*_TARGET).state == "ok"


def test_an_unclear_rule_is_named_with_its_reason(pc):
    pc.rules["local"] = {"a": ALLOW + f"App={PROGRAM}|Name=Python|", "b": BLOCK + "IFType=Wireless|Name=Office lockdown|"}
    report = fw.inspect(*_TARGET)
    assert report.state == "unknown" and report.rule == "Office lockdown" and report.next
    assert "“Office lockdown” may block" in report.message and "the kind of network" in report.message and not report.proposal


@pytest.mark.parametrize("change,says", [
    (lambda pc: pc.adapters.pop(0), "does not have the address 10.77.0.5"), (lambda pc: pc.sockets.pop(), "Nothing of Neura listens"),
    (lambda pc: pc.sockets.__setitem__(1, windows.Socket("10.77.0.5", 8090, 5120)), "node.exe (process 5120) uses port 8090"),
    (lambda pc: pc.sockets.__setitem__(1, windows.Socket("0.0.0.0", 8090, 5120)), "node.exe (process 5120) uses port 8090")])
def test_waiting_says_for_what(pc, change, says):
    change(pc)
    report = fw.inspect(*_TARGET)
    assert report.state == "waiting" and says in report.message


def test_another_program_on_all_addresses_does_not_matter(pc):
    pc.sockets.append(windows.Socket("0.0.0.0", 8090, 5120))
    assert fw.inspect(*_TARGET).state == "missing"


@pytest.mark.parametrize("stores,state", [
    ({"local": {"EnableFirewall": 0}}, "off"), ({"group": {"EnableFirewall": 0}}, "off"), ({"group": {"EnableFirewall": 1}, "local": {"EnableFirewall": 0}}, "missing"),
    ({"local": {"DefaultInboundAction": 0}}, "off"), ({"local": {"DoNotAllowExceptions": 1}}, "blocked"),
    ({"local": {"DisabledInterfaces": TUNNEL_ID.lower()}}, "off"), ({"local": {"DisabledInterfaces": LAN_ID}}, "missing"),
    ({"group": {"AllowLocalPolicyMerge": 0}}, "blocked"), ({}, "missing")])
def test_policy(pc, stores, state):
    pc.profile.update(stores)
    report = fw.inspect(*_TARGET)
    assert report.state == state and bool(report.proposal) is (state == "missing")
    pc.running = False
    assert fw.inspect(*_TARGET).state == "off"


def test_a_managed_computer_is_read_but_gets_no_offer(pc):
    pc.profile["group"]["AllowLocalPolicyMerge"] = 0
    pc.rules["local"]["mine"] = ALLOW + "Name=Does not count|"
    report = fw.inspect(*_TARGET)
    assert report.state == "blocked" and not report.proposal and "organisation" in report.message and "administrator" in report.next
    pc.rules["group"]["theirs"] = ALLOW + "Name=Managed|"
    assert fw.inspect(*_TARGET).state == "ok"
    pc.rules["group"] = {"theirs": BLOCK + "Name=Managed|"}
    report = fw.inspect(*_TARGET)
    assert report.state == "blocked" and "set by your organisation" in report.message


@pytest.mark.parametrize("change", [
    lambda pc: pc.adapters.__setitem__(0, replace(pc.adapters[0], kind=6, physical=True)),
    lambda pc: pc.adapters.__setitem__(0, replace(pc.adapters[0], name="Office [1]")),
    lambda pc: pc.adapters.__setitem__(0, replace(pc.adapters[0], name="Office\n1")), lambda pc: pc.paths.update({os.getpid(): None}),
    lambda pc: pc.paths.update({os.getpid(): r"\\server\share\pythonw.exe"}), lambda pc: setattr(pc, "started", 0)])
def test_no_offer_without_a_tunnel_or_an_exact_program(pc, change):
    change(pc)
    report = fw.inspect(*_TARGET)
    assert report.state == "missing" and not report.proposal and report.next
    assert fw.apply(report, confirm=True) == report and not pc.asked and pc.reads == 0


def test_any_adapter_of_a_tunnel_and_any_python_will_do(pc):
    """Other WireGuard apps, a server from a terminal and Python from the Store were all "unknown"."""
    pc.adapters[0] = replace(pc.adapters[0], name="Büro VPN", description="Wintun Userspace Tunnel")
    pc.paths[os.getpid()] = r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.Python.3.12_3.12.2800.0_x64__qbz5n2kfra8p0\python3.12.exe"
    report = fw.inspect(*_TARGET)
    assert report.state == "missing" and "Büro VPN" in report.proposal and "python3.12.exe" in report.proposal


def test_reading_fails_with_the_kind_of_failure_only(pc, monkeypatch):
    monkeypatch.setattr(windows, "raw_rules", Mock(side_effect=PermissionError("C:/secret")))
    report = fw.inspect(*_TARGET)
    assert report.state == "unknown" and "PermissionError" in report.message and "secret" not in str(report) and report.next


def test_consent_shows_exact_scope_and_nothing_happens_without_it(pc):
    report = fw.inspect(*_TARGET)
    for word in (_NAME, "10.77.0.0/24", "10.77.0.5:8090", "TCP", "Public", "Office 1", PROGRAM, "inbound Allow", "fully control", "persistent",
                 "another app", "administrator", "undo", "Inbound Rules"):
        assert word in report.proposal
    with pytest.raises(FrozenInstanceError):
        report.scope.pid = 0
    assert fw.apply(report) == fw.apply(report, confirm=1) == report
    assert pc.reads == 0 and not pc.asked


def test_yes_passes_only_data_to_system_powershell_then_verifies_and_is_idempotent(pc):
    before = pc.snapshot(dict(ip="10.77.0.5", port=8090, pid=os.getpid()))
    report = fw.inspect(*_TARGET)
    result = fw.apply(report, confirm=True)
    assert result.state == "ok" and result.neura and _NAME in result.message and list(pc.rules["local"]) == [_NAME]
    assert fw.inspect(*_TARGET) == fw.Report("ok", "Windows Firewall lets your WireGuard network in.", scope=report.scope, rule=_NAME, neura=True)
    assert fw.apply(report, confirm=True).state == "ok" and len(pc.asked) == 1 and pc.reads == 1
    script, request = pc.scripts[0], pc.asked[0]
    assert "New-NetFirewallRule" not in fw._READ and script.count("New-NetFirewallRule") == 1
    for text in ("-PolicyStore PersistentStore", "-Direction Inbound -Action Allow", "-LocalAddress $q.ip", "-Protocol TCP -LocalPort $q.port",
                 "-RemoteAddress $q.remote", "-InterfaceAlias $q.alias", "-Profile $q.profile", "-Program $q.program",
                 "-OverrideBlockRules $false", "-cne $q.digest"):
        assert text in script
    assert PROGRAM not in script and "Office 1" not in script and "Win32_NetworkAdapter -" not in script
    assert request.pop("until") > 0
    assert request == dict(ip="10.77.0.5", port=8090, pid=os.getpid(), name=_NAME, remote="10.77.0.0/24", profile="Public", alias="Office 1",
                           program=PROGRAM, digest=base64.b64encode(hashlib.sha256(before).digest()).decode())


@pytest.mark.parametrize("change", [
    lambda pc: setattr(pc, "started", 5), lambda pc: pc.adapters.__setitem__(0, replace(pc.adapters[0], name="Other")),
    lambda pc: pc.categories.update({TUNNEL_ID.casefold(): "Private"}), lambda pc: pc.adapters.__setitem__(0, replace(pc.adapters[0], guid=LAN_ID)),
    lambda pc: pc.paths.update({os.getpid(): r"C:\x\python.exe"})])
def test_an_old_approval_counts_for_nothing(pc, change):
    report = fw.inspect(*_TARGET)
    change(pc)
    assert fw.apply(report, confirm=True).state == "unknown" and not pc.asked


def test_what_changed_before_the_prompt_is_answered_first(pc):
    report = fw.inspect(*_TARGET)
    assert fw.apply(replace(report, proposal="More access"), confirm=True).state == "unknown"
    pc.rules["local"] = {"b": BLOCK + "Name=Block|"}
    assert fw.apply(report, confirm=True).state == "blocked"
    pc.rules["local"] = {"a": ALLOW + "Name=Allow|"}
    assert fw.apply(report, confirm=True).state == "ok" and not pc.asked


def test_powershell_must_see_what_the_check_saw(pc):
    report = fw.inspect(*_TARGET)
    native = pc.snapshot
    pc.snapshot = lambda request: json.dumps(json.loads(native(request)) | {"rules": {"local": {"b": BLOCK + "Name=B|"}}}).encode()
    assert fw.apply(report, confirm=True) == fw._CHANGED and pc.reads == 1 and not pc.asked
    pc.snapshot = lambda request: b'{"waiting":true}'
    assert fw.apply(report, confirm=True) == fw._CHANGED
    pc.snapshot = Mock(side_effect=subprocess.TimeoutExpired("secret", 60))
    failed = fw.apply(report, confirm=True)
    assert failed.state == "unknown" and "PowerShell could not read" in failed.message and "secret" not in str(failed) and not pc.asked


def test_a_rule_made_while_windows_asks_stops_the_change(pc):
    report = fw.inspect(*_TARGET)
    pc.meanwhile = lambda: pc.rules["local"].update(new=ALLOW + "Protocol=17|Name=New|")
    assert fw.apply(report, confirm=True) == fw._CHANGED and list(pc.rules["local"]) == ["new"] and len(pc.asked) == 1


@pytest.mark.parametrize("code", [1223, 10, 1, -1])
def test_no_success_is_claimed(pc, code):
    report = fw.inspect(*_TARGET)
    pc.answer = code
    result = fw.apply(report, confirm=True)
    assert result.state == "unknown" and not result.proposal and ("cancelled" in result.message) is (code == 1223) and not pc.rules["local"]


def test_a_rule_that_came_out_different_is_not_confirmed(pc):
    report = fw.inspect(*_TARGET)
    pc.twist = lambda raw: raw.replace(f"App={PROGRAM}|", "")
    result = fw.apply(report, confirm=True)
    assert result.state == "unknown" and "Could not confirm" in result.message


def test_a_leftover_with_neuras_name_is_never_replaced(pc):
    pc.rules["local"][_NAME] = ALLOW.replace("TRUE", "FALSE") + f"Name={_NAME}|"
    report = fw.inspect(*_TARGET)
    assert report.state == "unknown" and report.rule == _NAME and not report.proposal


@pytest.mark.parametrize("action", ["stop", "quit", "child", "dispatch", "unchanged"])
def test_tray_rechecks_ownership_before_elevation(pc, monkeypatch, action):
    monkeypatch.setattr(tray_firewall, "sys", SimpleNamespace(platform="win32"))
    origin = "http://127.0.0.1:8090"
    snapshot = tray_process.ProxyStatus("running", "", origin + "/ui", origin, ADDRESS)
    owner = tray_process.ProxyProcess()
    owner._status = snapshot
    owner._proc = Mock(spec=subprocess.Popen, pid=os.getpid(), stdin=Mock())
    owner._proc.poll.return_value = None
    view = tray._View(snapshot=snapshot, links=(("Dashboard", snapshot.url),))
    app = SimpleNamespace(view=view, process=owner, busy="", closing=False)
    check = tray_firewall.Firewall()
    check.sync(app)
    target = check.target
    check.report = fw.inspect(*_TARGET)
    assert target and check.actionable
    entered, release = threading.Event(), threading.Event()
    command = fw._command

    def pause(script, request):
        if script == (fw._CREATE if action == "dispatch" else fw._READ):
            entered.set()
            assert release.wait(10)
        return command(script, request)

    monkeypatch.setattr(fw, "_command", pause)
    pc.answer = 1223
    check.start(app, confirmed=check.report)
    try:
        assert entered.wait(5)
        if action in ("stop", "quit"):
            app.busy, app.closing = action, action == "quit"
            check.sync(app)
            assert target.cancelled.is_set()
            owner.close() if app.closing else owner.stop()
        elif action == "child":
            owner._proc = Mock(spec=subprocess.Popen, pid=os.getpid())
            owner._proc.poll.return_value = None
        elif action == "dispatch":
            check.clear()
    finally:
        release.set()
    done, result = check.results.get(timeout=5)
    assert done is target and result.state == "unknown" and not result.proposal
    assert len(pc.asked) == int(action == "unchanged")


# ---------------------------------------------------------------------------
# The real Windows, read only


@pytest.fixture
def real(monkeypatch, pc):
    for name, value in _REAL.items():
        monkeypatch.setattr(windows, name, value)
    monkeypatch.setattr(windows, "sys", SimpleNamespace(platform="win32"))


@pytest.mark.skipif(os.name != "nt", reason="reads this Windows")
def test_native_readers_know_this_very_process(real):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert windows.Socket("127.0.0.1", port, os.getpid()) in windows.sockets()
    assert windows.Programs.path(os.getpid()).lower().endswith(".exe") and windows.Programs.started(os.getpid()) > 0
    assert windows.Programs().names[os.getpid()].lower() in windows.Programs.path(os.getpid()).lower()
    assert windows._image(os.getpid()).casefold() == windows.Programs.path(os.getpid()).casefold()
    assert "S-1-1-0" in windows.sids(os.getpid())
    assert all(re.fullmatch(r"\{[0-9A-Fa-f-]{36}\}", a.guid) for a in windows.adapters())
    assert set(windows.categories().values()) <= {"Public", "Private", "Domain"} and windows.service_running("no such service") is None
    assert windows.title("@FirewallAPI.dll,-25000") != "@FirewallAPI.dll,-25000" and windows.title("Plain") == "Plain"
    found = windows.rules()
    assert found and {rule.store for rule in found} <= {"local", "group", "mdm"} and "EnableFirewall" in windows.profile("Public")["local"]


_STUBS = r"""
function Fake-Get-NetIPAddress {
    [pscustomobject]@{IPAddress='10.77.0.5'; AddressState='Preferred'; InterfaceIndex=19; InterfaceAlias='Office 1'}
}
function Fake-Get-NetTCPConnection {
    [pscustomobject]@{LocalAddress='0.0.0.0'; LocalPort=8090; OwningProcess=9}
    [pscustomobject]@{LocalAddress='10.77.0.5'; LocalPort=8090; OwningProcess=@PID@}
}
function Fake-Get-NetAdapter([switch]$IncludeHidden) {
    [pscustomobject]@{InterfaceIndex=3; InterfaceGuid='{}'; Name='Ethernet'; InterfaceType=6}
    [pscustomobject]@{InterfaceIndex=19; InterfaceGuid='{01234567-1234-5678-90AB-AABBCCDDEEFF}'; Name='Office 1'; InterfaceType=53}
}
function Fake-Get-NetConnectionProfile { @() }
function Fake-Get-Process($Id) { [pscustomobject]@{StartTime=[DateTime]::FromFileTimeUtc(134433308732379476)} }
function Fake-Get-Service($Name) { [pscustomobject]@{Status='Running'} }
function Fake-New-NetFirewallRule {
    param($PolicyStore,$Name,$DisplayName,$Enabled,$Direction,$Action,$EdgeTraversalPolicy,[bool]$OverrideBlockRules,
          $Protocol,$LocalPort,$LocalAddress,$RemoteAddress,$InterfaceAlias,$Profile,$Program)
    [Console]::WriteLine((ConvertTo-Json $PSBoundParameters -Compress))
}
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell argument and pipeline binding")
def test_windows_powershell_with_only_stubbed_commands(pc, monkeypatch):
    """The real interpreter runs the real script; its cmdlets are stand-ins, and it reads the real registry without changing it."""
    system = _SYSTEM32()
    monkeypatch.setattr(fw, "_system32", lambda: system)

    def simulated(command, **options):
        script = re.sub(r"\b(?:Get|New)-(?:Net|Process|Service)[A-Za-z0-9]*", r"Fake-\g<0>", command[5])
        script = script.replace("param([string]$packet)", "param([string]$packet)\n" + _STUBS.replace("@PID@", str(os.getpid())), 1)
        assert not re.search(r"(?<!Fake-)\b(?:Get|New)-(?!Object)", script)
        options.update(stderr=subprocess.PIPE, check=False)
        result = _RUN([*command[:5], script, command[6]], **options)
        assert result.returncode in (0, 10), result.stderr.decode(errors="replace")
        return result

    monkeypatch.setattr(fw, "subprocess", SimpleNamespace(run=simulated, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
                                                          CREATE_NO_WINDOW=subprocess.CREATE_NO_WINDOW))
    request = dict(ip="10.77.0.5", port=8090, pid=os.getpid(), name=_NAME)
    raw = fw._snapshot(request)
    data = json.loads(raw)
    assert data["endpoint"] == dict(ip="10.77.0.5", port=8090, owner=os.getpid(), started=134433308732379476, adapter=TUNNEL_ID,
                                    alias="Office 1", kind=53, profile="Public")
    assert data["running"] is True and data["rules"]["local"] and data["rules"] == _REAL_RULES()
    request.update(remote="10.77.0.0/24", profile="Public", alias="Office 1", program=PROGRAM,
                   digest=base64.b64encode(hashlib.sha256(raw).digest()).decode(), until=999999999999999999)
    options = dict(stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
    result = simulated(fw._command(fw._CREATE, request), **options)
    assert result.returncode == 0
    assert json.loads(result.stdout) == dict(PolicyStore="PersistentStore", Name=_NAME, DisplayName=_NAME, Enabled="True", Direction="Inbound",
                                            Action="Allow", EdgeTraversalPolicy="Block", OverrideBlockRules=False, Protocol="TCP",
                                            LocalPort=8090, LocalAddress="10.77.0.5", RemoteAddress="10.77.0.0/24", InterfaceAlias="Office 1",
                                            Profile="Public", Program=PROGRAM)
    for stale in (dict(digest="changed"), dict(until=1)):
        result = simulated(fw._command(fw._CREATE, request | stale), **options)
        assert result.returncode == 10 and not result.stdout


def _REAL_RULES():
    return {store: _REAL["_values"](path) for store, path in windows.STORES.items()}
