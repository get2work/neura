"""Whether Windows Firewall lets the WireGuard network in to one port of Neura, and the one rule that does. Call on a worker thread.

Reading is native (``ports.windows``) and needs no administrator. Only ``apply`` starts Windows PowerShell: it reads the same things
once more, and again behind the prompt of Windows, where the rule is made only if nothing changed.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import ipaddress
import json
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PureWindowsPath

from .ports import rules, windows
from .ports.report import Report
from .wireguard import interface

__all__ = ["Report", "inspect", "apply", "elevated", "read_back"]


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


_OFF = Report("off", "Windows firewall check not applicable.")
_CHANGED = Report("unknown", "The listener or firewall settings changed. Nothing was changed.", next="Check again.")
_SETTINGS = "Look at the inbound rules in Windows Defender Firewall with Advanced Security."
_ADMIN = "Ask the administrator of this computer."
_BUSY = threading.Lock()
_READ_SECONDS = 60
CANCELLED, CHANGED = 1223, 10  # ERROR_CANCELLED, and the exit code of our scripts


def _name(address: str, port: int) -> str:
    return f"Neura-WireGuard-{address.split('/')[0]}-TCP-{port}"


# The same read runs again inside the Windows consent boundary. No file, user
# module, interpreter from the app install or shell-expanded argument is run.
_HEAD = r"""& {
param([string]$packet)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$env:PSModulePath = $PSHOME + '\Modules'
$env:PATH = [Environment]::SystemDirectory
$q = ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($packet)))
$policy = 'SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy'
$group = 'SOFTWARE\Policies\Microsoft\WindowsFirewall'
function Hash([string]$text) {
    [Convert]::ToBase64String([Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($text)))
}
"""
_SNAPSHOT = _HEAD + r"""
function One([array]$items, [string]$what) {
    if ($items.Count -ne 1) { throw $what }
    return $items[0]
}
function Values([string]$path, [string[]]$only) {
    $out = [ordered]@{}
    $key = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey($path)
    if ($key) {
        try {
            $names = $key.GetValueNames()
            [Array]::Sort($names, [StringComparer]::Ordinal)
            foreach ($n in $names) { if (!$only -or $only -contains $n) { $out[$n] = $key.GetValue($n) } }
        } finally { $key.Close() }
    }
    return $out
}
function Endpoint {
    $ips = @(Get-NetIPAddress -AddressFamily IPv4 -PolicyStore ActiveStore | Where-Object IPAddress -eq $q.ip)
    $sockets = @(Get-NetTCPConnection -State Listen | Where-Object {
        $_.LocalPort -eq $q.port -and $_.LocalAddress -eq $q.ip -and $_.OwningProcess -eq $q.pid
    })
    if (!$ips.Count -or !$sockets.Count) { return }
    $ip = One $ips 'Address'
    $s = One $sockets 'Listener'
    if ([string]$ip.AddressState -ne 'Preferred') { return }
    # Win32_NetworkAdapter has no row for a WireGuard adapter.
    $nic = One @(Get-NetAdapter -IncludeHidden | Where-Object InterfaceIndex -eq $ip.InterfaceIndex) 'Adapter'
    $network = @(Get-NetConnectionProfile | Where-Object InterfaceIndex -eq $ip.InterfaceIndex)
    $category = 'Public'
    if ($network.Count) { $category = [string]$network[0].NetworkCategory }
    if ($category -eq 'DomainAuthenticated') { $category = 'Domain' }
    [ordered]@{
        ip=$s.LocalAddress; port=$s.LocalPort; owner=$s.OwningProcess
        started=(Get-Process -Id $s.OwningProcess).StartTime.ToFileTimeUtc()
        adapter=$nic.InterfaceGuid; alias=$nic.Name; kind=$nic.InterfaceType; profile=$category
    }
}
function Snapshot {
    $e = Endpoint
    if (!$e) { return @{waiting=$true} }
    $folders = @{Public=@('PublicProfile'); Private=@('StandardProfile','PrivateProfile'); Domain=@('DomainProfile')}[$e.profile]
    $names = 'EnableFirewall','DefaultInboundAction','DoNotAllowExceptions','AllowLocalPolicyMerge','DisabledInterfaces'
    $p = [ordered]@{local=[ordered]@{}; mdm=[ordered]@{}; group=[ordered]@{}}
    foreach ($store in @(@('local',$policy),@('mdm',($policy + '\Mdm')),@('group',$group))) {
        foreach ($folder in $folders) {
            $found = Values ($store[1] + '\' + $folder) $names
            foreach ($n in $found.Keys) { $p[$store[0]][$n] = $found[$n] }
        }
    }
    $r = [ordered]@{
        local=(Values ($policy + '\FirewallRules')); group=(Values ($group + '\FirewallRules'))
        mdm=(Values ($policy + '\Mdm\FirewallRules'))
    }
    $running = [string](Get-Service -Name MpsSvc).Status -eq 'Running'
    $now = Endpoint
    if ((ConvertTo-Json $e -Compress) -cne (ConvertTo-Json $now -Compress)) { throw 'Changed' }
    [ordered]@{endpoint=$e; running=$running; policy=$p; rules=$r}
}
$json = ConvertTo-Json (Snapshot) -Depth 6 -Compress
"""
_READ = _SNAPSHOT + r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::WriteLine($json)
}"""
_CREATE = _SNAPSHOT + r"""
if ((Hash $json) -cne $q.digest -or [DateTime]::UtcNow.Ticks -gt $q.until) { exit 10 }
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
    """What Windows PowerShell reads, without an administrator: what has to be the same behind the prompt."""
    system = _system32()
    env = dict(SystemRoot=str(system.parent), WINDIR=str(system.parent), PATH=str(system),
               PSModulePath=str(system / "WindowsPowerShell" / "v1.0" / "Modules"))
    result = subprocess.run(_command(_READ, request), cwd=str(system), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=_READ_SECONDS,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if len(result.stdout) > 16 << 20:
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


def elevated(script: str, request: dict, live: Callable[[], bool] | None) -> int:
    """Run one of our fixed scripts as an administrator, after Windows asked. Its exit code; 1223: the person said no. TimeoutError:
    nobody saw its end."""
    # Windows may wait indefinitely for a UAC response. Limit both our wait and
    # the lifetime of consent in the elevated process, even if the tray exits.
    request["until"] = (int(time.time()) + 90 + 11644473600) * 10_000_000
    command = _command(script, request)
    status = []

    def ask() -> None:
        try:
            # Stop or Quit can also arrive while this thread is being scheduled.
            status.append(CHANGED if live is not None and not live() else _runas(command))
        except TimeoutError:
            pass  # it may still run
        except Exception:
            status.append(-1)

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(95)
    if not status:
        raise TimeoutError
    return status[0]


# ---------------------------------------------------------------------------
# What is there


def _facts(address: str, port: int, pid: int) -> dict:
    """The endpoint, the settings of its profile and every rule. ``waiting``: why there is nothing to check yet. Raises OSError."""
    ip = address.split("/")[0]
    adapter = next((a for a in windows.adapters() if ip in (one for one, _ in a.addresses)), None)
    if adapter is None:
        return {"waiting": f"This computer does not have the address {ip} now. Connect WireGuard."}
    there = [s for s in windows.sockets() if s.port == port and s.address in (ip, "0.0.0.0", "::")]
    mine = [s for s in there if s.pid == pid]
    if not mine or all(s.address != ip for s in mine) and any(s.address == ip for s in there):
        other = next((s.pid for s in there if s.pid != pid), None)
        if other is None:
            return {"waiting": f"Nothing of Neura listens on {ip}, port {port}, yet."}
        name = windows.Programs().names.get(other) or "Another program"
        return {"waiting": f"{name} (process {other}) uses port {port} on {ip}."}
    profile = windows.categories().get(adapter.guid.casefold(), "Public")
    return {
        "endpoint": {"ip": ip, "port": port, "owner": pid, "started": windows.Programs.started(pid),
                     "program": windows.Programs.path(pid) or "",
                     "adapter": adapter.guid, "alias": adapter.name, "kind": adapter.kind, "tunnel": adapter.tunnel, "profile": profile,
                     # A tunnel often has /32, and then Windows alone knows what it takes for the local network.
                     "subnet": "" if adapter.network(ip).endswith("/32") else adapter.network(ip)},
        "running": windows.service_running(), "policy": windows.profile(profile), "rules": windows.raw_rules(),
    }


def setting(policy: dict, name: str) -> int | str | None:
    """The value that counts: a policy of the organisation wins."""
    return next((policy[store][name] for store in ("group", "mdm", "local") if name in policy.get(store, {})), None)


def in_force(found: list[rules.Rule], policy: dict) -> list[rules.Rule]:
    """Without this computer's own rules where a policy says that they do not count."""
    return found if _own_rules_count(policy) else [rule for rule in found if rule.store != "local"]


def _own_rules_count(policy: dict) -> bool:
    return next((policy[store]["AllowLocalPolicyMerge"] for store in ("group", "mdm") if "AllowLocalPolicyMerge" in policy.get(store, {})), 1) != 0


def _peers(address: str) -> tuple[rules.Span, ...]:
    network = ipaddress.IPv4Interface(address).network
    low, high = int(network.network_address), int(network.broadcast_address)
    return ((low, high) if network.prefixlen >= 31 else (low + 1, high - 1),)


def _exact(rule: rules.Rule | None, scope: _Scope) -> bool:
    """Whether a rule is the very one that ``apply`` makes."""
    if rule is None:
        return False
    tunnel = ipaddress.IPv4Interface(scope.address)
    try:
        return (rule.id == scope.name == rule.one("Name") and rule.store == "local" and rule.active and rule.inbound
                and rule.one("Action") == "Allow" and rule.protocol == 6 and rule.all("Profile") == [scope.profile]
                and rule.all("LPort") == [str(scope.port)] and not rule.all("LPort2_10") and rule.program.casefold() == scope.program.casefold()
                and [g.casefold() for g in rule.all("IF")] == [scope.adapter.casefold()] and not rule.all("RA6", "LA6", "RPort", "RPort2_10")
                and [ipaddress.ip_network(a) for a in rule.all("LA4")] == [ipaddress.ip_network(tunnel.ip)]
                and [ipaddress.ip_network(a) for a in rule.all("RA4")] == [tunnel.network])
    except ValueError:
        return False


def read_back(rule: str) -> rules.Rule | None:
    """One of this computer's own rules as it is now. Raises OSError."""
    raw = windows._values(windows.STORES["local"]).get(rule)
    return None if raw is None else rules.parse(rule, raw)


def _scope(facts: dict, address: str, port: int, pid: int) -> tuple[_Scope, str]:
    """With the reason why no rule can be offered for it; "": one can."""
    e = facts["endpoint"]
    if e["ip"] != address.split("/")[0] or e["port"] != port or e["owner"] != pid:
        raise ValueError
    scope = _Scope(address, port, pid, e["started"], e["program"], e["adapter"], e["alias"], e["profile"])
    if not e["tunnel"]:
        return scope, "This address is not on a VPN adapter, so Neura offers no rule for it."
    if not scope.started or not re.fullmatch(r"[A-Za-z]:\\[^%*?\[\]`\"<>|:]{1,250}", scope.program) or not scope.program.isprintable():
        return scope, "Windows does not say exactly which program this is, so Neura offers no rule for it."
    if not scope.alias or not scope.alias.isprintable() or re.search(r"[*?\[\]`]", scope.alias):
        return scope, "The name of the WireGuard adapter has characters that Windows reads as a pattern. Rename it, then check again."
    return scope, ""


def _evaluate(facts: dict, address: str, port: int, pid: int) -> Report:
    if "waiting" in facts:
        return Report("waiting", facts["waiting"] if isinstance(facts["waiting"], str) else "Waiting for WireGuard and the dashboard.")
    scope, why_not = _scope(facts, address, port, pid)
    policy, whose = facts["policy"], "WireGuard" if facts["endpoint"]["tunnel"] else "local"
    if facts["running"] is False:
        return Report("off", "The service of Windows Firewall does not run, so it turns nobody away.")
    if setting(policy, "EnableFirewall") == 0:
        return Report("off", f"Windows Firewall is off for {scope.profile.lower()} networks such as {scope.alias}. "
                             "Another security program may still turn devices away.")
    if scope.adapter.casefold() in str(setting(policy, "DisabledInterfaces") or "").casefold():
        return Report("off", f"Windows Firewall is switched off for {scope.alias}.")
    if setting(policy, "DoNotAllowExceptions") == 1:
        return Report("blocked", f"Windows blocks all incoming connections on {scope.profile.lower()} networks, whatever the rules say.",
                      next="Switch that off in Windows Security, Firewall & network protection.")
    found = windows.parsed(facts["rules"])
    target = rules.Target(port=port, address=scope.address.split("/")[0], peers=_peers(address), profile=scope.profile, adapter=scope.adapter,
                          program=scope.program or None, name=PureWindowsPath(scope.program).name, sids=windows.sids(pid),
                          package=windows.package_of(scope.program), subnet=facts["endpoint"]["subnet"])
    default_open = setting(policy, "DefaultInboundAction") == 0
    answer = rules.decide(in_force(found, policy), target, default_open=default_open, first=scope.name)
    rule = answer.rule
    name = windows.title(rule.one("Name"))[:120] if rule else ""
    if answer.state == "open":
        if rule is None:
            return Report("off", f"Windows Firewall lets everything in on {scope.profile.lower()} networks unless a rule blocks it.")
        mine = _exact(rule, scope)
        return Report("ok", f"Windows Firewall lets your {whose} network in.", scope=scope if mine else None, rule=name, neura=mine)
    if answer.state == "some":
        return Report("partial", f"Windows Firewall lets only some devices of your {whose} network in.", rule=name,
                      next="To let all of them in, change that rule in the firewall settings.")
    if answer.state == "unclear":
        verb = "block" if rule.blocks else "allow"
        return Report("unknown", f"The rule “{name}” may {verb} this port. It depends on something Neura cannot check ({answer.why}).",
                      rule=name, next="Look at that rule in the firewall settings.")
    if rule is not None:
        managed = rule.store != "local"
        return Report("blocked", f"The rule “{name}” blocks this port" + (", set by your organisation." if managed else "."), rule=name,
                      next=_ADMIN if managed else "Turn that rule off if you do not need it. Windows makes one when its own question "
                                                  "about a program is declined.")
    missing = f"No rule lets your {whose} network in, so Windows turns it away."
    if not _own_rules_count(policy):
        return Report("blocked", missing + " Your organisation does not let this computer add rules.", next=_ADMIN)
    taken = next((one for one in found if one.store == "local" and scope.name in (one.id, one.one("Name"))), None)
    if taken is not None:
        return Report("unknown", f"There is a rule with the name {scope.name} that does not fit any more.", rule=scope.name,
                      next="Remove it, then check again.")
    if why_not:
        return Report("missing", missing, next=f"{why_not} {_SETTINGS}")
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
    return Report("missing", missing, proposal, scope, next="Allow this port. Windows asks for an administrator.")


def inspect(address: str, port: int, pid: int, *, local: bool = False) -> Report:
    """Pass the address and port that the running server really uses, never what a browser or a saved setting says. ``local``: it
    may also be an address of an ordinary network, for which no rule is offered."""
    if sys.platform != "win32" or not address or not pid:
        return _OFF
    try:
        tunnel = ipaddress.IPv4Interface(address) if local else interface(address)
        if not tunnel or tunnel.network.prefixlen == 32:
            return Report("off", "With /32 the WireGuard address is for no other device.")
        if type(port) is not int or not 0 < port <= 65535 or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            raise ValueError
    except ValueError:
        return Report("unknown", "The WireGuard address or port in the settings cannot be used.", next="Check the WireGuard address in Settings.")
    try:
        return _evaluate(_facts(address, port, pid), address, port, pid)
    except Exception as exc:  # the kind alone: its text can name a program or a file
        return Report("unknown", f"Windows did not let Neura read its firewall ({type(exc).__name__}).",
                      next=f"Check again. {_SETTINGS}")


def _offer(report: Report) -> dict | None:
    """The request for ``_CREATE``, if PowerShell sees what the check saw."""
    scope = report.scope
    request = dict(ip=scope.address.split("/")[0], port=scope.port, pid=scope.pid, name=scope.name)
    raw = _snapshot(request)
    facts = json.loads(raw)
    if "endpoint" not in facts:
        return None
    endpoint = facts["endpoint"]
    # Which file a process runs and what kind of adapter it is are not in the packet's read; the process and the adapter are.
    endpoint.update(program=scope.program, tunnel=endpoint["kind"] == 53, subnet="")
    if _evaluate(facts, scope.address, scope.port, scope.pid) != report:
        return None
    return request | dict(remote=str(ipaddress.IPv4Interface(scope.address).network), profile=scope.profile, alias=scope.alias,
                          program=scope.program, digest=base64.b64encode(hashlib.sha256(raw).digest()).decode())


def apply(report: Report, *, confirm: bool = False, live: Callable[[], bool] | None = None) -> Report:
    """Only the local confirmation of this exact proposal can start Windows consent."""
    if sys.platform != "win32":
        return _OFF
    scope = report.scope
    if confirm is not True or report.state != "missing" or not scope:
        return report
    if type(scope) is not _Scope or type(report) is not Report:
        return _CHANGED
    if not _BUSY.acquire(blocking=False):
        return Report("waiting", "Another firewall update is in progress.")
    try:
        current = inspect(scope.address, scope.port, scope.pid)
        if current.state != "missing":
            return current
        if current != report or (live is not None and not live()):
            return _CHANGED
        try:
            request = _offer(report)
        except Exception:
            return Report("unknown", "Windows PowerShell could not read the firewall, so nothing was changed.", next=f"Try again. {_SETTINGS}")
        if request is None:
            return _CHANGED
        try:
            code = elevated(_CREATE, request, live)
        except Exception:
            code = -1
        if code == CANCELLED:
            return Report("unknown", "Administrator approval cancelled. No firewall change made.")
        if code == CHANGED:
            return _CHANGED
        if code == 0:
            after = inspect(scope.address, scope.port, scope.pid)
            if after.state == "ok" and after.scope == scope:
                return Report("ok", f"Verified Windows Firewall rule {scope.name}.", scope=scope, rule=scope.name, neura=True)
        return Report("unknown", f"Could not confirm the change. Ask an administrator to check {scope.name} in Inbound Rules.")
    finally:
        _BUSY.release()
