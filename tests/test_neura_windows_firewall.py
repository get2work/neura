"""Only simulated Windows snapshots and consent. Never touch network or firewall settings."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import threading
from dataclasses import FrozenInstanceError, replace
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qwen_proxy import tray, tray_firewall, tray_process, windows_firewall as fw


_WORKER = r"C:\Program Files\Python\pythonw.exe"
_SYSTEM = PureWindowsPath(r"C:\Windows\System32")
_NAME = "Neura-WireGuard-10.77.0.5-TCP-8090"
_TARGET = ("10.77.0.5/24", 8090, 1224)


def rule(**changes):
    return dict(name=_NAME, display=_NAME, profile="Public", action="Allow", status="OK", enforcement="Full",
                edge="Block", protocol="TCP", ports=["8090"], sourcePorts=["Any"], local=["10.77.0.5"],
                remote=["10.77.0.0/255.255.255.0"], interfaces=["Office 1"], program=_WORKER, service="Any",
                package="Any", type="Any", auth="NotRequired", override="False", localUser="Any", remoteUser="Any",
                machine="Any", dynamic="Any", keywords="") | changes


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    data = dict(endpoint=dict(ip="10.77.0.5", port=8090, owner=1224, parent=os.getpid(), program=_WORKER,
                              started=638281728050000000, adapter="{01234567-1234-5678-90ab-aabbccddeeff}",
                              alias="Office 1", service="WireGuard", description="WireGuard Tunnel #2", profile="Public"),
                policy=dict(enabled="True", excluded=[], inbound="NotConfigured", merge="True", default="NotConfigured",
                            effective=0, modify=0), rules=[], named=0, persistent=0)
    run = Mock(side_effect=lambda *a, **kw: SimpleNamespace(stdout=json.dumps(data).encode() + b"\r\n"))
    consent = Mock(return_value=1223)
    monkeypatch.setattr(fw, "sys", SimpleNamespace(platform="win32", prefix="venv", base_prefix="base",
                                                 executable=r"C:\Neura\pythonw.exe", _base_executable=_WORKER))
    real_run, system32 = subprocess.run, fw._system32
    monkeypatch.setattr(fw, "_system32", lambda: _SYSTEM)
    monkeypatch.setattr(fw.subprocess, "run", run)
    monkeypatch.setattr(fw, "_runas", consent)
    return SimpleNamespace(data=data, run=run, consent=consent, real_run=real_run, system32=system32)


@pytest.mark.parametrize("args", [("", 8090, 1224), ("10.77.0.5/32", 8090, 1224), ("10.77.0.0/24", 8090, 1224),
                                  ("10.77.0.5/12", 8090, 1224), ("8.8.8.8/24", 8090, 1224), ("0.0.0.0", 8090, 1224),
                                  ("10.77.0.5/24", True, 1224), ("10.77.0.5/24", 65536, 1224), ("10.77.0.5/24", 8090, 0)])
def test_invalid_or_no_peers_skips_windows(windows, args):
    assert fw.inspect(*args).state in ("unknown", "off")
    windows.run.assert_not_called()


def test_off_windows(windows):
    fw.sys.platform = "darwin"
    assert fw.inspect(*_TARGET).state == fw.apply(fw.Report("missing", ""), confirm=True).state == "off"
    windows.run.assert_not_called()
    windows.consent.assert_not_called()


def test_waiting(windows):
    windows.data.clear()
    windows.data.update(waiting=True)
    assert fw.inspect(*_TARGET).state == "waiting"
    windows.consent.assert_not_called()


@pytest.mark.parametrize("changes", [dict(owner=42), dict(parent=-1), dict(ip="0.0.0.0"), dict(port=8080),
                                     dict(program="pythonw.exe"), dict(program=r"C:\Neura\pythonw.exe"),
                                     dict(service="Wintun"), dict(description="Generic VPN"), dict(description="Ethernet"),
                                     dict(alias="Any"), dict(alias="Office [1]"), dict(alias="*"), dict(alias="Office\n1"),
                                     dict(alias="Office;exit"), dict(profile="Any"), dict(adapter=""), dict(started=None)])
def test_only_verified_tunnel_and_exact_listener(windows, changes):
    windows.data["endpoint"].update(changes)
    result = fw.inspect(*_TARGET)
    assert result.state == "unknown" and not result.proposal
    fw.apply(result, confirm=True)
    windows.consent.assert_not_called()


@pytest.mark.parametrize("changes,state", [(dict(enabled="False"), "off"), (dict(default="Allow", effective=1), "off"),
                                           (dict(inbound="False"), "blocked"), (dict(merge="False"), "blocked"),
                                           (dict(modify=1), "blocked"), (dict(modify=2), "blocked"),
                                           (dict(excluded=["Office 1"]), "unknown"), (dict(default="Allow"), "unknown"),
                                           (dict(effective=None), "unknown"), (dict(inbound=""), "unknown")])
def test_policy(windows, changes, state):
    windows.data["policy"].update(changes)
    result = fw.inspect(*_TARGET)
    assert result.state == state and not result.proposal
    fw.apply(result, confirm=True)
    windows.consent.assert_not_called()


@pytest.mark.parametrize("restriction", [dict(merge="False"), dict(modify=1), dict(merge="False", modify=1)])
@pytest.mark.parametrize("default,rules,state", [
    ("Block", [rule(name="Managed", display="Managed")], "ok"), ("Allow", [], "off"),
    ("Allow", [rule(action="Block")], "blocked"), ("Block", [], "blocked"),
    ("Block", [rule(enforcement="Inactive")], "unknown"),
])
def test_managed_policy_checks_access_but_never_offers_changes(windows, restriction, default, rules, state):
    approved = fw.inspect(*_TARGET)
    assert approved.state == "missing"
    windows.data["policy"].update(restriction, default=default, effective=int(default == "Allow"))
    windows.data["rules"] = rules
    report = fw.inspect(*_TARGET)
    assert report.state == state and not report.proposal
    assert fw.apply(approved, confirm=True) == report
    windows.consent.assert_not_called()
    app = SimpleNamespace(icon=Mock())
    check = tray_firewall.Firewall()
    check.target = SimpleNamespace(snapshot=SimpleNamespace(wireguard=_TARGET[0]), port=_TARGET[1])
    check.report = report
    check._notify(app)
    assert not check.actionable and app.icon.notify.call_count == int(state == "blocked")


@pytest.mark.parametrize("changes,state", [
    (dict(ports=["Any"], protocol="Any", local=["Any"], remote=["Any"], profile="Any", interfaces=["Any"], program="Any"), "ok"),
    (dict(profile="Private, Public", ports=["443", "8000-8100"], local=["10.77.0.0/24"], remote=["10.0.0.0/8"]), "ok"),
    (dict(remote=["10.77.0.0-10.77.0.255"]), "ok"), (dict(interfaces=["Wi-Fi", "office 1"]), "ok"),
    (dict(remote=["10.77.0.2"]), "unknown"), (dict(remote=["LocalSubnet"]), "unknown"), (dict(ports=["RPC"]), "unknown"),
    (dict(interfaces=["Off*"]), "unknown"), (dict(program=r"%LOCALAPPDATA%\pythonw.exe"), "unknown"),
    (dict(keywords="dynamic"), "unknown"), (dict(auth="Required"), "unknown"), (dict(enforcement="Inactive"), "unknown"),
    (dict(program=r"%LOCALAPPDATA%\pythonw.exe", ports=["445"]), "missing"),
    (dict(program="Any", local=["LocalSubnet"], remote=["DNS"], ports=["445"]), "missing"),
    (dict(profile="Private"), "missing"), (dict(ports=["22", "443-445"]), "missing"), (dict(protocol="UDP"), "missing"),
    (dict(interfaces=["Ethernet"]), "missing"), (dict(remote=["192.168.2.0/24"]), "missing"),
    (dict(program=r"C:\Windows\example.exe"), "missing"), (dict(local=["127.0.0.1"]), "missing"),
])
def test_other_active_rules(windows, changes, state):
    windows.data["rules"] = [rule(name="Existing", display="Other", **changes)]
    assert fw.inspect(*_TARGET).state == state
    windows.consent.assert_not_called()


@pytest.mark.parametrize("default,effective", [("Allow", 1), ("Block", 0)])
def test_explicit_block_wins_even_over_permission(windows, default, effective):
    windows.data["policy"].update(default=default, effective=effective)
    windows.data.update(rules=[rule(), rule(action="Block", remote=["10.77.0.2"], program="Any", ports=["Any"])])
    result = fw.inspect(*_TARGET)
    assert result.state == "blocked" and not result.proposal
    fw.apply(result, confirm=True)
    windows.consent.assert_not_called()


@pytest.mark.parametrize("key", ["persistent", "named"])
def test_rule_collision_never_replaces(windows, key):
    windows.data[key] = 1
    assert fw.inspect(*_TARGET).state == "unknown"


def test_consent_shows_exact_scope_declining_does_nothing(windows):
    report = fw.inspect(*_TARGET)
    assert report.state == "missing"
    for word in (_NAME, "10.77.0.0/24", "10.77.0.5:8090", "TCP", "Public", "Office 1", _WORKER, "inbound Allow",
                 "fully control", "persistent", "another app", "administrator", "undo", "Inbound Rules"):
        assert word in report.proposal
    with pytest.raises(FrozenInstanceError):
        report.scope.pid = 0
    assert fw.apply(report) == fw.apply(report, confirm=1) == report
    windows.run.assert_called_once()
    windows.consent.assert_not_called()


@pytest.mark.parametrize("changes", [dict(alias="Other"), dict(profile="Private"), dict(owner=1234), dict(started=123),
                                     dict(adapter="{11234567-1234-5678-90ab-aabbccddeeff}")])
def test_approval_stale(windows, changes):
    report = fw.inspect(*_TARGET)
    windows.data["endpoint"].update(changes)
    assert fw.apply(report, confirm=True).state == "unknown"
    windows.consent.assert_not_called()


def test_reinspect_before_uac(windows):
    report = fw.inspect(*_TARGET)
    assert fw.apply(replace(report, proposal="More access"), confirm=True).state == "unknown"
    windows.data["rules"] = [rule(action="Block")]
    assert fw.apply(report, confirm=True).state == "blocked"
    windows.data["rules"] = [rule(program="Any")]
    assert fw.apply(report, confirm=True).state == "ok"
    windows.consent.assert_not_called()


@pytest.mark.parametrize("action", ["stop", "quit", "child", "dispatch", "unchanged"])
def test_tray_rechecks_ownership_before_elevation(windows, monkeypatch, action):
    monkeypatch.setattr(tray_firewall, "sys", fw.sys)
    origin = "http://127.0.0.1:8090"
    snapshot = tray_process.ProxyStatus("running", "", origin + "/ui", origin, _TARGET[0])
    owner = tray_process.ProxyProcess()
    owner._status = snapshot
    owner._proc = Mock(spec=subprocess.Popen, pid=_TARGET[2], stdin=Mock())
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

    create = Mock(wraps=fw._create)
    monkeypatch.setattr(fw, "_create", create)
    monkeypatch.setattr(fw, "_command", pause)
    check.start(app, confirmed=check.report)
    try:
        assert entered.wait(5)
        if action in ("stop", "quit"):
            app.busy, app.closing = action, action == "quit"
            check.sync(app)
            assert target.cancelled.is_set()
            if app.closing:
                owner.close()
            else:
                owner.stop()
        elif action == "child":
            owner._proc = Mock(spec=subprocess.Popen, pid=_TARGET[2])
            owner._proc.poll.return_value = None
        elif action == "dispatch":
            check.clear()
    finally:
        release.set()
    done, result = check.results.get(timeout=5)
    assert done is target and result.state == "unknown" and not result.proposal
    assert windows.consent.call_count == int(action == "unchanged")
    assert create.call_count == int(action in ("dispatch", "unchanged"))


def test_yes_passes_only_data_to_system_powershell_then_verifies_and_is_idempotent(windows):
    before = json.dumps(windows.data).encode()

    def simulate(command):
        windows.data.update(named=1, persistent=1, rules=[rule()])
        return 0

    windows.consent.side_effect = simulate
    report = fw.inspect(*_TARGET)
    result = fw.apply(report, confirm=True)
    assert result.state == "ok" and _NAME in result.message
    assert windows.run.call_count == 3
    assert fw.apply(report, confirm=True).state == "ok"
    windows.consent.assert_called_once()
    read = windows.run.call_args.args[0]
    create, = windows.consent.call_args.args
    assert create[:5] == read[:5] == [str(_SYSTEM / "WindowsPowerShell/v1.0/powershell.exe"), "-NoLogo", "-NoProfile",
                                     "-NonInteractive", "-Command"]
    assert windows.run.call_args.kwargs["timeout"] > 0
    assert "New-NetFirewallRule" not in read[5]
    assert create[5].count("New-NetFirewallRule") == 1
    for text in ("-PolicyStore PersistentStore", "-Direction Inbound -Action Allow", "-LocalAddress $q.ip",
                 "-Protocol TCP -LocalPort $q.port", "-RemoteAddress $q.remote", "-InterfaceAlias $q.alias",
                 "-Profile $q.profile", "-Program $q.program", "-OverrideBlockRules $false", "-cne $q.digest"):
        assert text in create[5]
    assert _WORKER not in create[5] and "Office 1" not in create[5]
    request = json.loads(base64.b64decode(create[6], validate=True))
    assert request.pop("until") > 0
    assert request == dict(ip="10.77.0.5", port=8090, pid=1224, name=_NAME, remote="10.77.0.0/24", profile="Public", alias="Office 1",
                           program=_WORKER, digest=base64.b64encode(hashlib.sha256(before).digest()).decode())


@pytest.mark.parametrize("code", [1223, 10, 1, 0])
def test_cancel_or_no_exact_verification_never_claims_success(windows, code):
    report = fw.inspect(*_TARGET)

    def simulate(command):
        windows.data.update(named=1, persistent=1, rules=[rule(program="Any")])
        return code

    windows.consent.side_effect = simulate
    result = fw.apply(report, confirm=True)
    assert result.state == "unknown" and not result.proposal
    if code == 1223:
        assert "cancelled" in result.message


def test_sanitized_failures(windows):
    report = fw.inspect(*_TARGET)
    windows.consent.side_effect = OSError("sensitive")
    assert "sensitive" not in str(fw.apply(report, confirm=True))
    windows.run.side_effect = subprocess.TimeoutExpired("sensitive", 25)
    assert fw.inspect(*_TARGET).state == "unknown" and "sensitive" not in str(fw.inspect(*_TARGET))


# Replace every Windows query and write with a separate, fake command name
# before letting Windows PowerShell exercise binding, pipelines and JSON.
_STUBS = r"""
function Fake-Get-NetIPAddress {
    [pscustomobject]@{IPAddress='10.77.0.5'; AddressState='Preferred'; InterfaceIndex=19; InterfaceAlias='Office 1'}
}
function Fake-Get-NetTCPConnection {
    [pscustomobject]@{LocalAddress='10.77.0.5'; LocalPort=8090; OwningProcess=1224}
}
function Fake-Get-CimInstance($class, $Filter) {
    if ($class -eq 'Win32_NetworkAdapter' -and $Filter -eq 'InterfaceIndex=19') {
        return [pscustomobject]@{NetConnectionID='Office 1'; NetConnectionStatus=2; ServiceName='WireGuard';
            GUID='{01234567-1234-5678-90ab-aabbccddeeff}'; Description='WireGuard Tunnel'}
    }
    if ($class -eq 'Win32_Process' -and $Filter -eq 'ProcessId=1224') {
        return [pscustomobject]@{ParentProcessId=12345; CreationDate=[datetime]::new(638281728050000000,1);
            ExecutablePath='C:\Program Files\Python\pythonw.exe'}
    }
    throw 'Unexpected CIM request'
}
function Fake-Get-NetConnectionProfile($InterfaceIndex) {
    if ($InterfaceIndex -ne 19) { throw 'Wrong adapter' }
    [pscustomobject]@{NetworkCategory='Public'; InterfaceAlias='Office 1'}
}
function Fake-Get-NetFirewallProfile($PolicyStore,$Name) {
    if ($Name -ne 'Public' -or $PolicyStore -ne 'ActiveStore') { throw 'Wrong profile' }
    [pscustomobject]@{Enabled='True'; AllowInboundRules='True'; AllowLocalFirewallRules='NotConfigured'; DefaultInboundAction='Block'}
}
function Fake-New-Object($ComObject) {
    if ($ComObject -ne 'HNetCfg.FwPolicy2') { throw 'Unexpected object' }
    $p = [pscustomobject]@{CurrentProfileTypes=6; LocalPolicyModifyState=0}
    $p | Add-Member ScriptMethod DefaultInboundAction { param($bit) if ($bit -ne 4) { throw 'Profile' }; 0 }
    $p
}
function Fake-Get-NetFirewallRule($PolicyStore,[switch]$All) {
    if ($PolicyStore -eq 'ActiveStore') {
        [pscustomobject]@{Name='Other'; DisplayName='Other'; Enabled='True'; Direction='Inbound'; Profile='Private, Public';
            Action='Allow'; PrimaryStatus='OK'; EnforcementStatus='Full'; EdgeTraversalPolicy='Block'}
    }
}
function Fake-Get-NetFirewallApplicationFilter { process { [pscustomobject]@{Program='Any';Package='Any'} } }
function Fake-Get-NetFirewallPortFilter { process {
    if ($_.Name -ne 'Other') { throw 'Lost pipeline' }
    [pscustomobject]@{Protocol='TCP'; LocalPort=@('445'); RemotePort=@('Any'); DynamicTarget='Any'}
} }
function Fake-Get-NetFirewallAddressFilter { process { [pscustomobject]@{LocalAddress='LocalSubnet'; RemoteAddress='Any'} } }
function Fake-Get-NetFirewallServiceFilter { process { [pscustomobject]@{Service='Any'} } }
function Fake-Get-NetFirewallInterfaceFilter { process { [pscustomobject]@{InterfaceAlias='Any'} } }
function Fake-Get-NetFirewallInterfaceTypeFilter { process { [pscustomobject]@{InterfaceType='Any'} } }
function Fake-Get-NetFirewallSecurityFilter { process {
    [pscustomobject]@{Authentication='NotRequired'; OverrideBlockRules=$false; LocalUser='Any'; RemoteUser='Any'; RemoteMachine='Any'}
} }
function Fake-New-NetFirewallRule {
    param($PolicyStore,$Name,$DisplayName,$Enabled,$Direction,$Action,$EdgeTraversalPolicy,[bool]$OverrideBlockRules,
          $Protocol,$LocalPort,$LocalAddress,$RemoteAddress,$InterfaceAlias,$Profile,$Program)
    [Console]::WriteLine((ConvertTo-Json $PSBoundParameters -Compress))
}
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell argument and pipeline binding")
def test_windows_powershell_with_only_stubbed_commands(windows, monkeypatch):
    system = windows.system32()
    monkeypatch.setattr(fw, "_system32", lambda: system)

    stubs = _STUBS

    def simulated(command, **kwargs):
        script = re.sub(r"\b(?:Get|New)-[A-Za-z0-9]+", r"Fake-\g<0>", command[5])
        script = script.replace("param([string]$packet)", "param([string]$packet)\n" + stubs)
        assert not re.search(r"(?<!Fake-)\b(?:Get|New)-", script)
        kwargs.update(stderr=subprocess.PIPE, check=False)
        result = windows.real_run([*command[:5], script, command[6]], **kwargs)
        assert result.returncode in (0, 10), result.stderr.decode(errors="replace")
        return result

    windows.run.side_effect = simulated
    request = dict(ip="10.77.0.5", port=8090, pid=1224, name=_NAME)
    raw = fw._snapshot(request)
    data = json.loads(raw)
    assert data["rules"][0]["ports"] == ["445"] and data["rules"][0]["local"] == ["LocalSubnet"]
    assert data["endpoint"]["parent"] == 12345
    data["endpoint"]["parent"] = os.getpid()
    assert fw._evaluate(data, *_TARGET).state == "missing"
    request.update(remote="10.77.0.0/24", profile="Public", alias="Office 1", program=_WORKER,
                   digest=base64.b64encode(hashlib.sha256(raw).digest()).decode(), until=999999999999999999)
    kwargs = windows.run.call_args.kwargs
    result = simulated(fw._command(fw._CREATE, request), **kwargs)
    assert result.returncode == 0
    assert json.loads(result.stdout) == dict(PolicyStore="PersistentStore", Name=_NAME, DisplayName=_NAME, Enabled="True",
                                            Direction="Inbound", Action="Allow", EdgeTraversalPolicy="Block", OverrideBlockRules=False,
                                            Protocol="TCP", LocalPort=8090, LocalAddress="10.77.0.5", RemoteAddress="10.77.0.0/24",
                                            InterfaceAlias="Office 1", Profile="Public", Program=_WORKER)
    request["digest"] = "changed"
    stale = simulated(fw._command(fw._CREATE, request), **kwargs)
    assert stale.returncode == 10 and not stale.stdout

    stubs = stubs.replace("@('445')", "@('8090')").replace("'LocalSubnet'", "'Any'")
    allowed = json.loads(fw._snapshot(request))
    allowed["endpoint"]["parent"] = os.getpid()
    assert fw._evaluate(allowed, *_TARGET).state == "ok"
    stubs = stubs.replace("Action='Allow'", "Action='Block'")
    blocked = json.loads(fw._snapshot(request))
    blocked["endpoint"]["parent"] = os.getpid()
    assert fw._evaluate(blocked, *_TARGET).state == "blocked"
