"""Local Windows firewall check for the running tray child. Call on a worker thread."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PureWindowsPath

from .wireguard import interface

__all__ = ["Report", "inspect", "apply"]


@dataclass(frozen=True)
class _Scope:
    address: str
    port: int
    pid: int
    started: int
    program: str
    adapter: str
    alias: str
    profile: str

    @property
    def name(self) -> str:
        return _name(self.address, self.port)


@dataclass(frozen=True)
class Report:
    state: str
    message: str
    proposal: str = ""
    scope: _Scope | None = None


_OFF = Report("off", "Windows firewall check not applicable.")
_WAITING = Report("waiting", "Waiting for the WireGuard adapter and Neura dashboard listener.")
_UNKNOWN = Report("unknown", "Could not verify Windows Firewall for this WireGuard dashboard. Check Inbound Rules manually.")
_CHANGED = Report("unknown", "The listener or firewall settings changed. Check again before making any change.")
_BUSY = threading.Lock()
_READ_SECONDS = 25


def _name(address: str, port: int) -> str:
    return f"Neura-WireGuard-{address.split('/')[0]}-TCP-{port}"


# The same read runs again inside the Windows consent boundary. No file, user
# module, interpreter from the app install or shell-expanded argument is run.
_SNAPSHOT = r"""& {
param([string]$packet)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$env:PSModulePath = $PSHOME + '\Modules'
$env:PATH = [Environment]::SystemDirectory
$q = ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($packet)))
function One([array]$items) {
    if ($items.Count -ne 1) { throw 'Ambiguous result' }
    return $items[0]
}
function Endpoint {
    $ips = @(Get-NetIPAddress -AddressFamily IPv4 -PolicyStore ActiveStore | Where-Object IPAddress -eq $q.ip)
    $sockets = @(Get-NetTCPConnection -State Listen | Where-Object {
        $_.LocalPort -eq $q.port -and $_.LocalAddress -in @($q.ip,'0.0.0.0','::')
    })
    if (!$ips.Count -or !$sockets.Count) { return }
    $ip = One $ips
    $s = One $sockets
    if ($s.LocalAddress -ne $q.ip -or $s.OwningProcess -ne $q.pid) { throw 'Listener' }
    if ([string]$ip.AddressState -ne 'Preferred') { return }
    $index = [uint32]$ip.InterfaceIndex
    $nic = One @(Get-CimInstance Win32_NetworkAdapter -Filter ('InterfaceIndex=' + $index))
    if ($nic.NetConnectionStatus -ne 2) { return }
    if ($nic.ServiceName -ne 'WireGuard') { throw 'Adapter' }
    $network = One @(Get-NetConnectionProfile -InterfaceIndex $index)
    if ($ip.InterfaceAlias -cne $nic.NetConnectionID -or $network.InterfaceAlias -cne $nic.NetConnectionID) { throw 'Alias' }
    $category = [string]$network.NetworkCategory
    if ($category -eq 'DomainAuthenticated') { $category = 'Domain' }
    $proc = One @(Get-CimInstance Win32_Process -Filter ('ProcessId=' + [uint32]$s.OwningProcess))
    [ordered]@{
        ip=$s.LocalAddress; port=$s.LocalPort; owner=$s.OwningProcess; parent=$proc.ParentProcessId
        program=$proc.ExecutablePath; started=$proc.CreationDate.ToUniversalTime().Ticks
        adapter=$nic.GUID; alias=$nic.NetConnectionID; service=$nic.ServiceName; description=$nic.Description
        profile=$category
    }
}
function Policy($profile) {
    $bit = @{Domain=1; Private=2; Public=4}[$profile]
    if (!$bit) { throw 'Profile' }
    $p = One @(Get-NetFirewallProfile -PolicyStore ActiveStore -Name $profile)
    $fw = New-Object -ComObject HNetCfg.FwPolicy2
    if (!($fw.CurrentProfileTypes -band $bit)) { throw 'Inactive' }
    [ordered]@{
        enabled=[string]$p.Enabled; excluded=@($p.DisabledInterfaceAliases | Where-Object { $_ })
        inbound=[string]$p.AllowInboundRules; merge=[string]$p.AllowLocalFirewallRules
        default=[string]$p.DefaultInboundAction; effective=$fw.DefaultInboundAction($bit)
        modify=$fw.LocalPolicyModifyState
    }
}
function Filters($rules) {
    foreach ($r in $rules) {
        if ([string]$r.Enabled -eq 'False' -or [string]$r.Direction -eq 'Outbound') { continue }
        if ([string]$r.Enabled -ne 'True' -or [string]$r.Direction -ne 'Inbound') { throw 'Rule' }
        $app = One @($r | Get-NetFirewallApplicationFilter)
        if ($app.Program -eq 'System' -or $app.Program -match '\\(?!pythonw\.exe$)[^\\%*?]+\.exe$') { continue }
        if ($app.Package -match '^S-1-15-2-') { continue }
        $port = One @($r | Get-NetFirewallPortFilter)
        if ($port.Protocol -in @('UDP','ICMPv4','ICMPv6')) { continue }
        $svc = One @($r | Get-NetFirewallServiceFilter)
        if ($svc.Service -and $svc.Service -ne 'Any' -and $svc.Service -notmatch '[*?]') { continue }
        $addr = One @($r | Get-NetFirewallAddressFilter)
        $nic = One @($r | Get-NetFirewallInterfaceFilter)
        $type = One @($r | Get-NetFirewallInterfaceTypeFilter)
        $sec = One @($r | Get-NetFirewallSecurityFilter)
        [ordered]@{
            name=$r.Name; display=$r.DisplayName; profile=[string]$r.Profile; action=[string]$r.Action
            status=[string]$r.PrimaryStatus; enforcement=[string]$r.EnforcementStatus; edge=[string]$r.EdgeTraversalPolicy
            protocol=[string]$port.Protocol; ports=@($port.LocalPort); sourcePorts=@($port.RemotePort)
            local=@($addr.LocalAddress); remote=@($addr.RemoteAddress); interfaces=@($nic.InterfaceAlias)
            program=[string]$app.Program; service=[string]$svc.Service; package=[string]$app.Package; type=[string]$type.InterfaceType
            auth=[string]$sec.Authentication; override=[string]$sec.OverrideBlockRules
            localUser=[string]$sec.LocalUser; remoteUser=[string]$sec.RemoteUser; machine=[string]$sec.RemoteMachine
            dynamic=[string]$port.DynamicTarget; keywords=[string]$r.RemoteDynamicKeywordAddresses
        }
    }
}
function Snapshot {
    $e = Endpoint
    if (!$e) { return @{waiting=$true} }
    $all = @(Get-NetFirewallRule -PolicyStore ActiveStore -All)
    if (!$all.Count) { throw 'No active policy' }
    $persistent = @(Get-NetFirewallRule -PolicyStore PersistentStore -All | Where-Object {
        $_.Name -eq $q.name -or $_.DisplayName -eq $q.name
    })
    $named = @($all | Where-Object { $_.Name -eq $q.name -or $_.DisplayName -eq $q.name })
    $rules = @(Filters $all | Sort-Object { $_.name })
    $policy = Policy $e.profile
    $now = Endpoint
    if ((ConvertTo-Json $e -Compress) -cne (ConvertTo-Json $now -Compress)) { throw 'Changed' }
    [ordered]@{endpoint=$e; policy=$policy; rules=$rules; named=$named.Count; persistent=$persistent.Count}
}
$json = ConvertTo-Json (Snapshot) -Depth 6 -Compress
"""
_READ = _SNAPSHOT + r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::WriteLine($json)
}"""
_CREATE = _SNAPSHOT + r"""
$hash = [Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($json))
if ([Convert]::ToBase64String($hash) -cne $q.digest -or [DateTime]::UtcNow.Ticks -gt $q.until) { exit 10 }
New-NetFirewallRule -PolicyStore PersistentStore -Name $q.name -DisplayName $q.name `
    -Enabled True -Direction Inbound -Action Allow -EdgeTraversalPolicy Block -OverrideBlockRules $false `
    -Protocol TCP -LocalPort $q.port -LocalAddress $q.ip -RemoteAddress $q.remote `
    -InterfaceAlias $q.alias -Profile $q.profile -Program $q.program | Out-Null
exit 0
}"""


def _system32() -> PureWindowsPath:
    folder = ctypes.create_unicode_buffer(32768)
    if not 0 < ctypes.windll.kernel32.GetSystemDirectoryW(folder, len(folder)) < len(folder):
        raise OSError
    return PureWindowsPath(folder.value)


def _command(script: str, request: dict) -> list[str]:
    # Only an opaque alphanumeric/base64 data argument follows the fixed command.
    packet = base64.b64encode(json.dumps(request, separators=(",", ":")).encode()).decode("ascii")
    shell = _system32() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script, packet]


def _snapshot(request: dict) -> bytes:
    system = _system32()
    env = dict(SystemRoot=str(system.parent), WINDIR=str(system.parent), PATH=str(system),
               PSModulePath=str(system / "WindowsPowerShell" / "v1.0" / "Modules"))
    result = subprocess.run(_command(_READ, request), cwd=str(system), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=_READ_SECONDS,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if len(result.stdout) > 4 << 20:
        raise ValueError
    return result.stdout.strip()


def _runas(command: list[str]) -> int:
    import _winapi
    from ctypes import byref, c_uint32, c_void_p, c_wchar_p

    class ExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("size", c_uint32), ("mask", c_uint32), ("window", c_void_p), ("verb", c_wchar_p),
            ("file", c_wchar_p), ("parameters", c_wchar_p), ("directory", c_wchar_p), ("show", ctypes.c_int),
            ("instance", c_void_p), ("items", c_void_p), ("kind", c_wchar_p), ("key", c_void_p),
            ("hotkey", c_uint32), ("icon", c_void_p), ("process", c_void_p),
        ]

    info = ExecuteInfo(size=ctypes.sizeof(ExecuteInfo), mask=0x40 | 0x100 | 0x400, verb="runas", file=command[0],
                       parameters=subprocess.list2cmdline(command[1:]), directory=str(_system32()))
    ole = ctypes.WinDLL("ole32")
    if ole.CoInitializeEx(None, 2 | 4) < 0:
        raise OSError
    try:
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        if not shell.ShellExecuteExW(byref(info)):
            if ctypes.get_last_error() == 1223:  # ERROR_CANCELLED
                return 1223
            raise OSError
        if not info.process:
            raise OSError
        try:
            if _winapi.WaitForSingleObject(info.process, 95000) != _winapi.WAIT_OBJECT_0:
                raise TimeoutError
            return _winapi.GetExitCodeProcess(info.process)
        finally:
            _winapi.CloseHandle(info.process)
    finally:
        ole.CoUninitialize()


def _create(request: dict, live: Callable[[], bool] | None) -> int:
    # Windows may wait indefinitely for a UAC response. Limit both our wait and
    # the lifetime of consent in the elevated process, even if the tray exits.
    request["until"] = (int(time.time()) + 90 + 11644473600) * 10_000_000
    command = _command(_CREATE, request)
    status = []

    def ask() -> None:
        try:
            # Stop or Quit can also arrive while this thread is being scheduled.
            status.append(10 if live is not None and not live() else _runas(command))
        except Exception:
            status.append(-1)

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(95)
    if not status:
        raise TimeoutError
    return status[0]


def _worker() -> str:
    # tray_process._executable bypasses the venv redirector on Windows.
    python = sys.executable if sys.prefix == sys.base_prefix else sys._base_executable
    return str(PureWindowsPath(python).with_name("pythonw.exe"))


def _scope(address: str, port: int, pid: int, endpoint: dict) -> _Scope:
    program, alias, profile = endpoint["program"], endpoint["alias"], endpoint["profile"]
    if (any(type(endpoint[k]) is not int for k in ("port", "owner", "parent", "started"))
            or endpoint["ip"] != address.split("/")[0] or endpoint["port"] != port or endpoint["owner"] != pid
            or endpoint["parent"] != os.getpid() or endpoint["started"] <= 0
            or not program.isprintable() or not re.fullmatch(r"[A-Za-z]:\\[^%*?\[\]`\"<>|:]{1,250}", program)
            or program.casefold() != _worker().casefold()
            or endpoint["service"].lower() != "wireguard"
            or not re.fullmatch(r"WireGuard Tunnel(?: #\d+)?", endpoint["description"], re.I)
            or not re.fullmatch(r"\{[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\}", endpoint["adapter"], re.I)
            or not re.fullmatch(r"[a-zA-Z0-9_=+.-][a-zA-Z0-9 _=+.-]{0,63}", alias)
            or alias.strip() != alias or alias.lower() in ("any", "all", "none", "notconfigured")
            or profile not in ("Public", "Private", "Domain")):
        raise ValueError
    return _Scope(address, port, pid, endpoint["started"], program, endpoint["adapter"], alias, profile)


def _policy(p: dict) -> Report | None:
    if p["enabled"] == "False":
        return Report("off", "Windows Firewall is off for the WireGuard profile.")
    if p["enabled"] != "True" or p["excluded"] not in ([], ["NotConfigured"]):
        return _UNKNOWN
    if p["inbound"] == "False" or p["modify"] == 2:
        return Report("blocked", "Windows policy restricts inbound rules. Ask your administrator to review it.")
    if (p["merge"] not in ("True", "False", "NotConfigured") or p["inbound"] not in ("True", "NotConfigured")
            or type(p["modify"]) is not int or p["modify"] not in (0, 1) or type(p["effective"]) is not int):
        return _UNKNOWN
    default = {0: "Block", 1: "Allow"}.get(p["effective"])
    if not default or p["default"] not in (default, "NotConfigured"):
        return _UNKNOWN
    return None


def _ports(values: list, port: int) -> bool:
    if not isinstance(values, list) or not values:
        raise ValueError
    for value in values:
        if value == "Any":
            return True
        if not re.fullmatch(r"[0-9]+(?:-[0-9]+)?", value):
            raise ValueError
        start, _, end = value.partition("-")
        if not 1 <= int(start) <= int(end or start) <= 65535:
            raise ValueError
        if int(start) <= port <= int(end or start):
            return True
    return False


def _addresses(values: list, target: ipaddress.IPv4Network) -> str:
    if not isinstance(values, list) or not values:
        raise ValueError
    match = "none"
    for value in values:
        if value == "Any":
            return "full"
        if "-" in value:
            lo, hi = map(ipaddress.ip_address, value.split("-"))
            if lo > hi:
                raise ValueError
        else:
            net = ipaddress.ip_network(value)
            lo, hi = net.network_address, net.broadcast_address
        if lo.version == 6:
            continue
        if lo <= target.network_address and hi >= target.broadcast_address:
            return "full"
        if lo <= target.broadcast_address and hi >= target.network_address:
            match = "partial"
    return match


def _match(rule: dict, scope: _Scope) -> str:
    """Exclude only disjoint rules. Partial or unsupported permits must also stop an offer."""
    profiles = {p.strip() for p in rule["profile"].split(",")}
    if not profiles <= {"Any", "Private", "Domain", "Public"}:
        return "unknown"
    if not profiles.intersection(("Any", scope.profile)):
        return "none"
    protocol = rule["protocol"]
    if protocol not in ("TCP", "Any", "6", "256"):
        if protocol in ("UDP", "ICMPv4", "ICMPv6") or protocol.isdecimal() and int(protocol) < 256:
            return "none"
        return "unknown"
    if not _ports(rule["ports"], scope.port):
        return "none"
    program = rule["program"]
    if program != "Any" and program.casefold() != scope.program.casefold():
        if program == "System" or re.search(r"\\(?!pythonw\.exe$)[^\\%*?]+\.exe$", program, re.I):
            return "none"
        return "unknown"
    aliases = rule["interfaces"]
    if not isinstance(aliases, list) or not aliases:
        return "unknown"
    if not any(a.casefold() in ("any", scope.alias.casefold()) for a in aliases):
        return "unknown" if any(re.search(r"[*?\[\]`]", a) for a in aliases) else "none"
    tunnel = ipaddress.IPv4Interface(scope.address)
    if _addresses(rule["local"], ipaddress.IPv4Network(tunnel.ip)) == "none":
        return "none"
    if rule["keywords"]:
        return "unknown"
    peers = _addresses(rule["remote"], tunnel.network)
    if peers == "none":
        return "none"
    if rule["action"] == "Block":
        return "blocked"
    if (rule["action"] != "Allow" or peers != "full" or rule["status"] != "OK" or rule["enforcement"] != "Full"
            or rule["sourcePorts"] != ["Any"] or rule["auth"] != "NotRequired" or rule["override"] != "False"
            or any(rule[key] != "Any" for key in ("type", "dynamic", "service", "package", "localUser", "remoteUser", "machine"))):
        return "unknown"
    return "ok"


def _exact(rule: dict, scope: _Scope) -> bool:
    tunnel = ipaddress.IPv4Interface(scope.address)
    return (rule["name"] == rule["display"] == scope.name and rule["interfaces"] == [scope.alias]
            and rule["profile"] == scope.profile and rule["program"].casefold() == scope.program.casefold()
            and rule["protocol"] in ("TCP", "6") and rule["ports"] == [str(scope.port)] and rule["edge"] == "Block"
            and len(rule["local"]) == len(rule["remote"]) == 1
            and ipaddress.ip_network(rule["local"][0]) == ipaddress.IPv4Network(tunnel.ip)
            and ipaddress.ip_network(rule["remote"][0]) == tunnel.network)


def _evaluate(data: dict, address: str, port: int, pid: int) -> Report:
    if data == {"waiting": True}:
        return _WAITING
    scope = _scope(address, port, pid, data["endpoint"])
    if result := _policy(data["policy"]):
        return result
    if not isinstance(data["rules"], list) or any(type(data[k]) is not int for k in ("named", "persistent")):
        return _UNKNOWN
    allowed = ambiguous = exact = False
    for rule in data["rules"]:
        try:
            match = _match(rule, scope)
            if match == "blocked":
                return Report("blocked", "An explicit Windows Firewall block may cover this dashboard. Review Inbound Rules manually.")
            if match == "ok":
                allowed = True
                exact |= _exact(rule, scope)
            ambiguous |= match == "unknown"
        except (TypeError, KeyError, ValueError, AttributeError):
            ambiguous = True
    if ambiguous:
        return _UNKNOWN
    if allowed:
        verified = exact and data["named"] == data["persistent"] == 1
        return Report("ok", "Windows Firewall has a matching inbound rule.", scope=scope if verified else None)
    if data["policy"]["effective"] == 1:
        return Report("off", "The WireGuard profile does not block inbound traffic by default.")
    # Managed rules can already grant access even when local changes are disabled.
    missing = "Windows Firewall blocks inbound connections by default. No matching dashboard rule was found."
    if data["policy"]["merge"] == "False" or data["policy"]["modify"] == 1:
        return Report("blocked", missing + " Local rules are restricted. Ask your administrator to review inbound rules.")
    if data["named"] or data["persistent"]:
        return Report("unknown", "A rule with this name already exists. Check Windows Firewall manually.")
    tunnel = ipaddress.IPv4Interface(address)
    proposal = (
        f'Add one persistent Windows Firewall inbound Allow rule: {scope.name}\n'
        f'TCP from {tunnel.network} to {tunnel.ip}:{port}\n'
        f'WireGuard interface: {scope.alias} ({scope.profile} profile only)\n'
        f'Program: {scope.program}\n\n'
        'Only agree if you trust every peer in this subnet. They can fully control the Neura dashboard. '
        'This rule survives restarts and can also allow another app using this same Python executable and endpoint.\n\n'
        'Windows may ask for administrator approval for Windows PowerShell. '
        'To undo, remove this rule in Windows Defender Firewall with Advanced Security > Inbound Rules.'
    )
    return Report("missing", missing, proposal, scope)


def _check(address: str, port: int, pid: int) -> tuple[Report, dict]:
    if sys.platform != "win32" or not address or not pid:
        return _OFF, {}
    try:
        tunnel = interface(address)
        if not tunnel or tunnel.network.prefixlen == 32:
            return _OFF, {}
        if type(port) is not int or not 0 < port <= 65535 or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            return _UNKNOWN, {}
        request = dict(ip=str(tunnel.ip), port=port, pid=pid, name=_name(address, port))
        raw = _snapshot(request)
        report = _evaluate(json.loads(raw), address, port, pid)
        if report.state == "missing" and report.scope:
            request.update(remote=str(tunnel.network), profile=report.scope.profile, alias=report.scope.alias,
                           program=report.scope.program, digest=base64.b64encode(hashlib.sha256(raw).digest()).decode())
        return report, request
    except Exception:
        return _UNKNOWN, {}


def inspect(address: str, port: int, pid: int) -> Report:
    """Pass the active tray snapshot (never settings from the browser or pending restart)."""
    return _check(address, port, pid)[0]


def apply(report: Report, *, confirm: bool = False, live: Callable[[], bool] | None = None) -> Report:
    """Only the local confirmation of this exact proposal can start Windows consent."""
    if sys.platform != "win32":
        return _OFF
    scope = report.scope
    if confirm is not True or report.state != "missing" or not scope:
        return report
    if type(scope) is not _Scope or type(report) is not Report:
        return _UNKNOWN
    if not _BUSY.acquire(blocking=False):
        return Report("waiting", "Another firewall update is in progress.")
    try:
        current, request = _check(scope.address, scope.port, scope.pid)
        if current.state != "missing":
            return current
        if current != report or (live is not None and not live()):
            return _CHANGED
        try:
            code = _create(request, live)
        except Exception:
            code = -1
        if code == 1223:
            return Report("unknown", "Administrator approval cancelled. No firewall change made.")
        if code == 10:
            return _CHANGED
        if code == 0:
            after = inspect(scope.address, scope.port, scope.pid)
            if after.state == "ok" and after.scope == scope:
                return Report("ok", f"Verified Windows Firewall rule {scope.name}.")
        return Report("unknown", f"Could not confirm the change. Ask an administrator to check {scope.name} in Inbound Rules.")
    finally:
        _BUSY.release()
