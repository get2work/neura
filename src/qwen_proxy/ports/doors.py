"""The doors that other programs keep open on this computer, and what may be changed about each.

Public API: Program, Port, Entry, Doors, look, reach, plan, undo, why_not_undo.

Only read when the page asks. Names, paths and rule texts come from other programs: they go out as data and into no log.
"""

from __future__ import annotations

import hashlib
import ipaddress
import ntpath
import os
import posixpath
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from . import changes, mac, rules, windows
from .changes import Change, Plan
from .report import shown as _shown

__all__ = ["Program", "Port", "Entry", "Doors", "look", "reach", "plan", "undo", "why_not_undo"]

_NETWORK = "Windows needs this for the network itself. Neura does not change it."
_SHARED = "Part of Windows that several services share. Blocking it could break the network."
_POLICY = "Set by your organisation. Only its administrator can change it."
_OTHER = "It belongs to another account on this computer."
_UNKNOWN = "The system does not say which file this program is, so Neura cannot make a rule for exactly it."
_CORE_GROUPS = ("@firewallapi.dll,-25000",)  # Core Networking: DHCP, IPv6, neighbour discovery
_CORE_SERVICES = {"dhcp", "dnscache", "iphlpsvc", "rpcss", "rpceptmapper", "netlogon", "ikeext", "policyagent", "bfe", "mpssvc", "nsi",
                  "netprofm", "wlansvc", "dot3svc", "w32time"}
_CORE_PROGRAMS = {"lsass.exe", "wininit.exe", "services.exe", "winlogon.exe", "csrss.exe", "smss.exe"}
_CORE_PORTS = {53, 67, 68, 135, 546, 547}
_MAC_CORE = ("mDNSResponder", "configd", "launchd", "bootpd", "netbiosd")
_SYSTEM_MAC = ("/System/", "/usr/libexec/", "/usr/sbin/", "/usr/bin/", "/sbin/", "/bin/")
_MICROSOFT = ("microsoft.", "microsoftwindows.", "windows.")

_MAC_NETWORK = "macOS needs this for the network itself. Neura does not change it."


@dataclass(frozen=True)
class _Known:
    """Something that people use from other devices, and how a rule or a program shows that it is about it."""

    name: str
    says: str  # what stops working
    ports: frozenset[int]
    protocols: tuple[int, ...] = (6,)
    services: frozenset[str] = frozenset()
    groups: tuple[str, ...] = ()
    files: frozenset[str] = frozenset()
    controls: bool = False  # whoever gets in can work this computer
    busy: int = 0  # the port to look at for somebody who would lock himself out


_KNOWN = (
    _Known("Remote Desktop", "Remote Desktop can then no longer reach this computer.", frozenset((3389,)), (6, 17), frozenset(("termservice",)),
           ("@firewallapi.dll,-28752",), controls=True, busy=3389),
    _Known("SSH", "SSH can then no longer reach this computer.", frozenset((22,)), (6,), frozenset(("sshd",)), (), frozenset(("sshd.exe", "sshd")),
           True, 22),
    _Known("screen sharing", "Screen sharing can then no longer reach this computer.", frozenset((5900,)), files=frozenset(("screensharingd",)),
           controls=True, busy=5900),
    _Known("shared folders and printers", "Other computers can then no longer open shared folders and printers of this computer.",
           frozenset((137, 138, 139, 445, 548)), (6, 17), frozenset(("lanmanserver",)), ("@firewallapi.dll,-28502", "@firewallapi.dll,-28672"),
           frozenset(("smbd",))),
    _Known("remote management", "This computer can then no longer be managed from another one.", frozenset((5985, 5986)), (6,),
           frozenset(("winrm",)), ("@firewallapi.dll,-30267",), controls=True),
)
_WIREGUARD = _Known("your WireGuard network", "Your WireGuard network may then stop working, and with it every device that reaches this computer through it.",
                    frozenset((51820,)), (17,), files=frozenset(("wireguard.exe", "wireguard-go", "tailscaled.exe", "tailscaled")))
_NEURA = _Known("Neura", "Your other devices may then no longer reach Neura on this computer.", frozenset())


def _identifier(kind: str, *parts: object) -> str:
    return kind + hashlib.sha256("\0".join(map(str, parts)).encode("utf-8", "surrogatepass")).hexdigest()[:24]


@dataclass(frozen=True)
class Port:
    id: str
    address: str
    port: int
    open: str
    changed: Change | None = None
    actions: tuple[str, ...] = ()
    why_not: str = ""


@dataclass
class Program:
    name: str | None
    path: str | None
    pids: list[int]
    services: list[str]
    system: bool
    level: str = "info"
    reason: str = ""
    ports: list[Port] = field(default_factory=list)
    keys: frozenset[str] = frozenset()  # of its services

    @property
    def title(self) -> str:
        return _shown(self.name or "This program")


@dataclass
class Entry:
    """One rule of Windows, or one entry of the application firewall of a Mac."""

    id: str
    name: str
    program: str | None
    ports: str
    protocol: str
    source: str
    networks: list[str]
    on: bool
    system: bool
    level: str
    reason: str
    order: int
    rule: rules.Rule | None = None
    changed: Change | None = None
    actions: tuple[str, ...] = ()
    why_not: str = ""


@dataclass
class Doors:
    programs: list[Program] = field(default_factory=list)
    entries: list[Entry] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def look(own: Iterable[int], ports: Iterable[int], wireguard: str) -> Doors:
    """``own``: Neura's processes, whose ports have a list of their own. ``ports``: those it uses. Raises OSError."""
    mine = frozenset(own)
    if sys.platform == "win32":
        return _windows(mine, frozenset(ports), wireguard)
    if sys.platform == "darwin":
        return _mac(mine)
    return Doors(notes=["Not checked on Linux."])


def _made(now_of: Callable[[str], str | None], notes: list[str]) -> dict[str, Change]:
    """By entry, what Neura changed and is still so."""
    try:
        return changes.standing(changes.load(), now_of)
    except changes.NoRecord:
        notes.append(changes.no_record())
        return {}


def _word(states: Iterable[str]) -> str:
    seen = set(states)
    return next((word for state, word in (("open", "yes"), ("some", "some"), ("unclear", "unclear")) if state in seen), "no")


def reach() -> Callable[[Iterable[tuple[int, str, str, int]]], str]:
    """From one reading, whether other devices get to listeners (process, name, address, port): yes, some, no or unclear. Raises OSError."""
    if sys.platform == "win32":
        pc = _Windows()
        return lambda rows: _word(state for pid, name, address, port in rows if not ipaddress.ip_address(address).is_loopback
                                  for state, _ in pc.states(windows.Socket(address, port, pid), pc.programs.path(pid), name))
    firewall = mac.read()
    return lambda rows: _word({"yes": "open", "no": "closed"}.get(_mac_open(firewall, mac.path_of(pid)), "unclear") for pid, _, _, _ in rows)


# ---------------------------------------------------------------------------
# Windows


class _Windows:
    """One reading of the rules, the programs and the networks."""

    def __init__(self) -> None:
        from ..windows_firewall import in_force

        self.found, self.programs, categories = windows.rules(), windows.Programs(), windows.categories()
        self.adapters = [(adapter, categories.get(adapter.guid.casefold(), "Public")) for adapter in windows.adapters()]
        self.policies = {profile: windows.profile(profile) for profile in windows.PROFILES}
        self.running = windows.service_running() is not False
        relevant = [rule for rule in self.found if rule.active and rule.inbound and rule.protocol in (6, None) and not rule.all("ICMP4", "ICMP6")]
        self.rules = {profile: in_force(relevant, policy) for profile, policy in self.policies.items()}

    def states(self, listener: windows.Socket, path: str | None, name: str | None) -> Iterable[tuple[str, bool]]:
        """For each address that leads to a listener: open, some, closed or unclear, and whether it is on an ordinary public network."""
        from ..windows_firewall import setting

        sids = windows.sids(listener.pid)
        for adapter, profile, address in ((*pair, one) for pair in self.adapters for one in _on(listener.address, pair[0])):
            policy = self.policies[profile]
            if (not self.running or setting(policy, "EnableFirewall") == 0
                    or adapter.guid.casefold() in str(setting(policy, "DisabledInterfaces") or "").casefold()):
                state = "open"
            elif setting(policy, "DoNotAllowExceptions") == 1:
                state = "closed"
            else:
                state = rules.decide(self.rules[profile], rules.Target(
                    port=listener.port, address=address, peers=rules.whole(6 if ":" in address else 4), profile=profile, adapter=adapter.guid,
                    program=path, name=name or "", services=self.programs.services.get(listener.pid, frozenset()), sids=sids,
                    package=windows.package_of(path or ""), subnet=adapter.network(address), ours=False,
                ), default_open=setting(policy, "DefaultInboundAction") == 0).state
            yield state, profile == "Public" and not adapter.tunnel


def _windows(own: frozenset[int], ports: frozenset[int], wireguard: str) -> Doors:
    pc, doors = _Windows(), Doors(notes=["Only TCP is listed."])
    local = {rule.id: rule for rule in pc.found if rule.store == "local"}
    made = _made(lambda name: local[name].raw if name in local else None, doors.notes)
    groups: dict[tuple[str, str], Program] = {}
    sockets: dict[tuple[str, str], dict[int, list[windows.Socket]]] = {}
    for one in windows.sockets():
        if one.pid in own or ipaddress.ip_address(one.address).is_loopback:
            continue
        path, name = pc.programs.path(one.pid), pc.programs.names.get(one.pid)
        services = pc.programs.services.get(one.pid, frozenset())
        key = (path or name or str(one.pid)).casefold(), ",".join(sorted(services)) if (name or "").casefold() == "svchost.exe" else ""
        program = groups.setdefault(key, Program(name if one.pid != 4 else "Windows (System)", path, [], [], _of_windows(path, name, one.pid),
                                                 keys=services))
        if one.pid not in program.pids:
            program.pids.append(one.pid)
            program.services += [title for title in pc.programs.titles.get(one.pid, ()) if title not in program.services]
        sockets.setdefault(key, {}).setdefault(one.port, []).append(one)

    for key, program in groups.items():
        public = False
        for port, listeners in sorted(sockets[key].items()):
            states = [pair for listener in listeners for pair in pc.states(listener, program.path, program.name)]
            public |= ("open", True) in states
            program.ports.append(_port(program, _addresses(one.address for one in listeners), port, _word(state for state, _ in states), made, local))
        _say(program, public)
    doors.programs = sorted(groups.values(), key=_rank)
    if any(port.open == "unclear" for program in doors.programs for port in program.ports):
        doors.notes.append("“Unclear”: a rule depends on something that only Windows knows.")
    doors.entries = _rules(pc.found, pc.adapters, made, wireguard)
    return doors


def _addresses(listening: Iterable[str]) -> str:
    """Where it listens, for the page: all addresses in one word, else the ones of IPv4 if there are any."""
    found = list(dict.fromkeys(listening))
    wide = next((one for one in ("0.0.0.0", "::") if one in found), None)
    return wide or ", ".join([one for one in found if ":" not in one] or found)


def _on(address: str, adapter: windows.Adapter) -> list[str]:
    """The addresses at which a listener is reached through an adapter. Each can have rules of its own."""
    return [one for one, _ in adapter.addresses if one == address or address == ("::" if ":" in one else "0.0.0.0")]


def _of_windows(path: str | None, name: str | None, pid: int) -> bool:
    root = os.environ.get("SystemRoot", r"C:\Windows").casefold() + "\\"
    return pid == 4 or (path or "").casefold().startswith(root) or path is None and (name or "").casefold() in _CORE_PROGRAMS | {"svchost.exe"}


def _port(program: Program, address: str, port: int, opened: str, made: dict[str, Change], local: dict[str, rules.Rule]) -> Port:
    """``opened`` is what the firewall does now, whatever Neura did before."""
    identifier, name = _identifier("p-", program.path, port), changes.block_name(program.path, port) if program.path else ""
    why, actions = "", ()
    if name in made:
        return Port(identifier, address, port, opened, made[name], ("unblock",))
    if opened != "no":
        if program.path is None:
            why = _UNKNOWN
        elif program.keys & _CORE_SERVICES or (program.name or "").casefold() in _CORE_PROGRAMS or port in _CORE_PORTS:
            why = _SHARED
        elif name in local:
            why = "There is a rule with Neura's name for this port already. Remove it first, above or in the firewall settings."
        else:
            actions = ("block",)
    return Port(identifier, address, port, opened, None, actions, why)


def _say(program: Program, public: bool) -> None:
    states = {port.open for port in program.ports}
    if "yes" in states:
        program.reason = "Other devices can reach it, also on public networks." if public else "Other devices can reach it on your private networks."
        program.level = "look" if public and not program.system else "info"
    elif "some" in states:
        program.reason = "Only some devices can reach it."
    elif "unclear" in states:
        program.reason = "Neura cannot tell whether other devices can reach it."
    else:
        program.reason = "The firewall turns other devices away."


def _rank(program: Program) -> tuple:
    best = min((("yes", "some", "unclear", "no").index(port.open) for port in program.ports), default=3)
    return program.system, program.level != "look", best, (program.name or "").casefold()


def _gone(path: str) -> bool:
    """Whether the file is not there; not when its drive is missing, or Windows does not let us look."""
    if not ntpath.isabs(path) or not os.path.exists(ntpath.splitdrive(path)[0] + "\\"):
        return False
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        pass
    return False


def _rules(found: list[rules.Rule], adapters: Sequence[tuple[windows.Adapter, str]], made: dict[str, Change],
           wireguard: str) -> list[Entry]:
    user, entries = windows.sids(os.getpid()) or frozenset(), []
    local = any(not adapter.tunnel and any(":" not in ip for ip, _ in adapter.addresses) for adapter, _ in adapters)
    for rule in found:
        change = made.get(rule.id) if rule.store == "local" else None
        if change is not None and not rule.active and change.action != "turn_off":
            change = None
        if (not rule.inbound or rule.blocks or not (rule.active or change) or rule.protocol not in (6, 17, None)
                or rule.id.startswith("Neura-")):
            continue
        package, service = _package(rule), rule.one("Svc")
        program, group = rule.program, rule.one("EmbedCtxt").casefold()
        system = (program == "System" or program.casefold().startswith(os.environ.get("SystemRoot", r"C:\Windows").casefold() + "\\")
                  or bool(service) or group.startswith("@") or package.casefold().startswith(_MICROSOFT))
        anyone, listed = _anyone(rule), _listed(rule)
        public = "Public" in rule.profiles
        if not rule.active:
            order, reason = 6, "Turned off by Neura."
        elif not (program or service or package or listed) and anyone:
            order, reason = 0, "Any program on any port."
        elif program and not package and _gone(program):
            order, reason = 1, "This program is no longer on this computer."
        elif public and anyone and not listed and not package:
            order, reason = 2, "Any port of this program, also on public networks."
        elif public and anyone:
            order, reason = 3, "Open to everybody, also on public networks."
        elif anyone:
            order, reason = 4, "Open on private networks."
        else:
            order, reason = 5, "Open only to some devices."
        entry = Entry(
            _identifier("r-", rule.store, rule.id), _shown(windows.title(rule.one("Name"))) or "(no name)", program or package or None,
            ", ".join(listed) or "Any", _protocol(rule), "Anyone" if anyone else _from(rule),
            sorted(rule.profiles), rule.active, system, "look" if order < 2 and not system else "info", reason, order, rule, change)
        if rule.store != "local":
            entry.why_not = _POLICY
        elif why := _protected(rule, user):
            entry.why_not = why
        elif not rule.active:
            entry.actions = ("turn_on",)
        else:
            entry.actions = ("turn_off", *_narrower(rule, wireguard, local))
        entries.append(entry)
    return sorted(entries, key=lambda entry: (entry.system, entry.level != "look", entry.order, entry.name.casefold()))


def _protected(rule: rules.Rule, user: frozenset[str]) -> str:
    """Why Neura never changes one of this computer's own rules; "": it may."""
    if rule.one("EmbedCtxt").casefold() in _CORE_GROUPS or rule.one("Svc").casefold() in _CORE_SERVICES:
        return _NETWORK
    return _OTHER if (owner := rule.one("LUOwn")) and owner not in user else ""


def _package(rule: rules.Rule) -> str:
    return (rule.all("PFN", "AppPkgId") or [""])[0]


def _listed(rule: rules.Rule) -> list[str]:
    return rule.all("LPort", "LPort2_10", "LPort2_20")


def _protocol(rule: rules.Rule) -> str:
    return {6: "TCP", 17: "UDP"}.get(rule.protocol, "Any")


def _anyone(rule: rules.Rule) -> bool:
    """Whether its addresses are all of them, also where they are written in parts."""
    return not rule.all("RA4", "RA6", "RA42", "RA62") or any(
        rules.covers(rules.spans_of(rule.all(key), version)[0], rules.whole(version)) for key, version in (("RA4", 4), ("RA6", 6)))


def _from(rule: rules.Rule, *, every: bool = False) -> str:
    """``every``: a question to the person names each one, and whole."""
    words = list(dict.fromkeys("Your local network" if one == "LocalSubnet" else _shown(one, len(one) if every else 100)
                               for one in rule.all("RA4", "RA6", "RA42", "RA62")))
    return ", ".join(words) if every or len(words) <= 4 else ", ".join(words[:4]) + f" and {len(words) - 4} more"


def _narrower(rule: rules.Rule, wireguard: str, local: bool) -> list[str]:
    """The networks a rule can be cut down to. It only ever lets in less than before."""
    if not changes.narrowable(rule) or rule.all("LA6") and not rule.all("LA4"):
        return []
    now = rules.spans_of(rule.all("RA4"), 4)[0] if rule.all("RA4", "RA6") else list(rules.whole())
    offered = []
    if wireguard:
        network = ipaddress.IPv4Interface(wireguard).network
        span = (int(network.network_address), int(network.broadcast_address))
        if network.prefixlen < 32 and now != [span] and rules.covers(now, [span]):
            offered.append("only_wireguard")
    if local and "LocalSubnet" not in rule.all("RA4") and rules.covers(now, rules.whole()):
        offered.append("only_lan")
    return offered


# ---------------------------------------------------------------------------
# Mac


def _mac(own: frozenset[int]) -> Doors:
    firewall, rows = mac.read(), mac.listeners()
    doors = Doors(notes=["Only TCP is listed.", mac.OWN_NOTE, mac.PF_NOTE])

    def now_of(path: str) -> str | None:
        try:
            return changes.state(firewall.apps, path)
        except OSError:
            return None

    made = _made(now_of, doors.notes)
    if rows is None:
        doors.notes.insert(0, "macOS did not list the open ports.")
    programs: dict[str, Program] = {}
    for pid, name, address, port in rows or ():
        if pid in own or ipaddress.ip_address(address.partition("%")[0]).is_loopback:
            continue
        path = mac.path_of(pid)
        program = programs.setdefault(path or name, Program(name or None, path, [], [], (path or "").startswith(_SYSTEM_MAC)))
        if pid not in program.pids:
            program.pids.append(pid)
        if any(one.port == port for one in program.ports):
            continue
        program.ports.append(_mac_port(program, address, port, _mac_open(firewall, path), made))
    for program in programs.values():
        _say(program, False)
        if "yes" in {port.open for port in program.ports}:
            program.reason = "Other devices can reach it."
            program.level = "info" if program.system else "look"
    doors.programs = sorted(programs.values(), key=_rank)
    for path, allowed in firewall.apps or ():
        change, system = made.get(path), path.startswith(_SYSTEM_MAC)
        if not allowed and change is None:  # also None: nobody knows what it does
            continue
        gone = not os.path.exists(path)
        order, reason = (6, "Blocked by Neura.") if not allowed else (1, "This program is no longer on this computer.") if gone else (
            3, "Incoming connections are allowed for this program.")
        entry = Entry(_identifier("r-", path), _shown(posixpath.basename(path.rstrip("/")).removesuffix(".app")), path, "Any", "Any", "Anyone", [],
                      allowed, system, "look" if gone else "info", reason, order, None, change)
        if any(word in path for word in _MAC_CORE):
            entry.why_not = _MAC_NETWORK
        else:
            entry.actions = ("block",) if allowed else ("unblock",)
        doors.entries.append(entry)
    doors.entries.sort(key=lambda entry: (entry.system, entry.order, entry.name.casefold()))
    return doors


def _mac_open(firewall: mac.Firewall, path: str | None) -> str:
    """Whether the firewall lets others in to a program: only what it clearly says is a yes or a no."""
    if firewall.on is not True:
        return "unclear" if firewall.on is None else "yes"
    entry = mac.entry_of(firewall.apps, path) if path else None
    if firewall.block_all or entry is not None and entry[1] is False:
        return "no"
    if firewall.block_all is False and entry is not None and entry[1]:
        return "yes"
    return "unclear"  # no entry: macOS asks, or lets a signed program in by itself


def _mac_port(program: Program, address: str, port: int, opened: str, made: dict[str, Change]) -> Port:
    identifier = _identifier("p-", program.path, port)
    change = made.get(mac.subject(program.path)) if program.path else None
    if change is not None and change.action == "block":
        return Port(identifier, address, port, opened, change, ("unblock",))
    if opened == "no":
        return Port(identifier, address, port, opened)
    if program.path is None:
        return Port(identifier, address, port, opened, None, (), _UNKNOWN)
    if any(word in program.path for word in _MAC_CORE):
        return Port(identifier, address, port, opened, None, (), _MAC_NETWORK)
    return Port(identifier, address, port, opened, None, ("block",))


# ---------------------------------------------------------------------------
# What a button would do


def _about(rule: rules.Rule, used: frozenset[int], wireguard: str) -> list[_Known]:
    """What a rule really covers, by its ports, its program or its service."""
    file, listed = ntpath.basename(rule.program).casefold(), _listed(rule)
    service, group = rule.one("Svc").casefold(), rule.one("EmbedCtxt").casefold()
    # A rule for one program on every port says nothing about the ports of others.
    by_port = bool(listed) or not (rule.program or service or _package(rule))

    def covers(ports: Iterable[int], protocols: Iterable[int]) -> bool:
        return by_port and rule.protocol in (None, *protocols) and any(rules.names_port(rule, port) for port in ports)

    mine = (windows.Programs.path(os.getpid()) or "").casefold()
    found = []
    # The app runs pythonw.exe, a server from a terminal python.exe, from the same folder.
    if covers(used, (6,)) or mine and rule.protocol in (6, None) and ntpath.dirname(rule.program).casefold() == ntpath.dirname(mine):
        found.append(_NEURA)
    if file in _WIREGUARD.files or service.startswith("wireguardtunnel$") or wireguard and covers(_WIREGUARD.ports, _WIREGUARD.protocols):
        found.append(_WIREGUARD)
    return found + [one for one in _KNOWN if covers(one.ports, one.protocols) or service in one.services or group in one.groups or file in one.files]


def _of_program(path: str, ports: Iterable[int], services: frozenset[str] = frozenset()) -> list[_Known]:
    """The same for a program and the ports it listens on."""
    file, numbers = posixpath.basename(path.replace("\\", "/")).casefold(), set(ports)
    found = [_NEURA] if sys.platform == "darwin" and path == mac.subject(mac.path_of(os.getpid()) or "") else []
    if file in _WIREGUARD.files or any(key.startswith("wireguardtunnel$") for key in services):
        found.append(_WIREGUARD)
    return found + [one for one in _KNOWN if numbers & one.ports or services & one.services or file in one.files]


def _and(names: Sequence[str]) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else "".join(names)


def _stops(name: str, about: Sequence[_Known]) -> tuple[str, bool]:
    """What stops working, and whether that can lock the person out."""
    if not about:
        return f"{name} may then no longer work for other devices.", False
    says = about[0].says if len(about) == 1 else f"Other devices may then no longer reach any of this here: {_and([one.name for one in about])}."
    strong = any(one.busy or one in (_NEURA, _WIREGUARD) for one in about)
    if sys.platform == "win32" and any(one.busy and windows.connected(one.busy) for one in about):
        says += " Somebody is connected right now: if that is you, you lock yourself out."
    return says, strong


def _opens(name: str, about: Sequence[_Known]) -> tuple[str, bool]:
    """What others can reach again, and whether they can then work this computer with it."""
    says = f"Other devices can then reach {_and([one.name for one in about]) or name} on this computer again."
    controls = [one.name for one in about if one.controls]
    return says + (f" With {_and(controls)}, whoever can log in works this computer from elsewhere." if controls else ""), bool(controls)


def plan(action: str, identifier: str, own: Iterable[int], ports: Iterable[int], wireguard: str) -> Plan | None:
    """What a button of this list would do now; None: it is not offered. Raises OSError."""
    used = frozenset(ports)
    doors = look(own, used, wireguard)
    for program in doors.programs:
        for port in program.ports:
            if port.id == identifier and action in port.actions:
                return undo(port.changed, used, wireguard, action) if port.changed else _block(program, port)
    entry = next((entry for entry in doors.entries if entry.id == identifier and action in entry.actions), None)
    if entry is None:
        return None
    if action in ("turn_on", "unblock"):
        return undo(entry.changed, used, wireguard, action) if entry.changed else None
    if entry.rule is None:
        return _block_app(entry.program or "", entry.name, [port.port for program in doors.programs if program.path
                                                          and mac.subject(program.path) == entry.program for port in program.ports])
    return _change(action, entry, used, wireguard)


def _block(program: Program, port: Port) -> Plan:
    assert program.path is not None
    if sys.platform == "darwin":
        return _block_app(mac.subject(program.path), program.title, [one.port for one in program.ports])
    says, strong = _stops(program.title, _of_program(program.path, [port.port], program.keys))
    name = changes.block_name(program.path, port.port)
    return Plan("block", "block", name, changes._now(name), f"Block {program.title} from other computers?", "Block",
                "Other computers can no longer reach this port.",
                (("Program", _shown(program.path, 1000)), ("Port", f"TCP {port.port}"), ("From", "Every other device, in every network"), ("New rule", name)),
                text=f"Blocked {program.title}, port {port.port}, from other computers", warning=says + " It goes on working on this computer.",
                strong=strong, program=program.path, port=port.port)


_EVERY_PORT = ("Ports", "Every port of this program: the macOS firewall cannot do less")


def _block_app(path: str, name: str, ports: Iterable[int]) -> Plan:
    says, strong = _stops(name, _of_program(path, ports))
    return Plan("block", "block", path, changes._now(path), f"Block {name} from other computers?", "Block", "Other computers can no longer reach it.",
                (("Program", _shown(path, 1000)), _EVERY_PORT), text=f"Blocked {name} from other computers",
                warning=says + " It goes on working on this computer.", strong=strong, program=path)


def _details(rule: rules.Rule) -> list[tuple[str, str]]:
    """Which rule it is, as it is now."""
    about = [("Rule", _shown(windows.title(rule.one("Name"))) or "(no name)"), ("Program", _shown(rule.program or _package(rule) or "Any", 1000)),
             ("Ports", f"{_shown(', '.join(_listed(rule)) or 'Any')} ({_protocol(rule)})")]
    return about + ([("Service", _shown(rule.one("Svc")))] if rule.one("Svc") else [])


def _change(action: str, entry: Entry, ports: frozenset[int], wireguard: str) -> Plan:
    rule = entry.rule
    assert rule is not None
    says, strong = _stops(entry.name, _about(rule, ports, wireguard))
    if entry.order == 1:
        says, strong = "The program is not on this computer any more, so nothing should stop working.", False
    details, source = _details(rule), "Anyone" if _anyone(rule) else _from(rule, every=True)
    if action == "turn_off":
        return Plan(action, "off", rule.id, rule.raw, "Turn off this rule?", "Turn off", "The rule is off.", (*details, ("From", source)),
                    text=f"Turned off the rule “{entry.name}”", warning=says, strong=strong)
    if action == "only_wireguard":
        network = str(ipaddress.IPv4Interface(wireguard).network)
        remote, new = (network,), f"{network} (your WireGuard network)"
    else:
        remote, new = ("LocalSubnet",), "Only devices in the same local network as this computer"
    return Plan(action, "from", rule.id, rule.raw, "Let in only this network?", "Change", "The rule now lets in only this network.",
                (*details, ("From now on", new), ("Until now", source)), text=f"Narrowed the rule “{entry.name}”",
                warning="Devices anywhere else can then no longer reach it. Nothing else of the rule changes." + (" " + says if strong else ""),
                strong=strong, remote=remote)


# ---------------------------------------------------------------------------
# Undo


def why_not_undo(change: Change, made: list[Change], now: str | None = None) -> str:
    """Why Neura leaves an entry as it is; "": it can be put back. Raises OSError."""
    now = changes._now(change.rule) if now is None else now
    why = changes.why_not_undo(change, made, now)
    if why or sys.platform == "darwin" or change.action == "block":
        return why
    rule = rules.parse(change.rule, now or "")
    return _protected(rule, windows.sids(os.getpid()) or frozenset()) if rule else ""


def undo(change: Change, ports: Iterable[int], wireguard: str, action: str = "undo") -> Plan | None:
    """Put an entry back. What it says and does comes from the entry as it is now: anybody can write the record (see ``changes``). Only
    the addresses from before are the record's, and the dialog names every one. Raises OSError."""
    made, now = changes.load(), changes._now(change.rule)
    if now is None or change.open or why_not_undo(change, made, now):
        return None
    button = {"turn_on": "Turn on", "unblock": "Allow again"}.get(action, "Undo")
    same = dict(rule=change.rule, before=now, button=button, done="It is as it was before.", undo="", undoes=change.id, to=change.before)
    if sys.platform == "darwin":
        return _undo_app(change, now, same)
    rule = rules.parse(change.rule, now)
    assert rule is not None
    about, details = _about(rule, frozenset(ports), wireguard), _details(rule)
    name, source = details[0][1], "Anyone" if _anyone(rule) else _from(rule, every=True)
    networks = ("Networks", ", ".join(sorted(rule.profiles)))
    if change.action == "block":
        file, port = _shown(ntpath.basename(rule.program)), int(rule.one("LPort"))
        says, strong = _opens(f"{file}, port {port},", _of_program(rule.program, [port]))
        return Plan("undo", "remove", title="Remove this block?", warning=says.replace(" again.", " again, where another rule lets them in.", 1), strong=strong,
                    details=(("Rule", name), ("Program", _shown(rule.program, 1000)), ("Port", f"TCP {port}"), ("Now", "Blocked from other computers"),
                             ("From now on", "Not blocked by Neura. The other rules decide")), **same)
    if change.action == "turn_off":
        says, strong = _opens(name, about)
        return Plan("undo", "on", title="Turn this rule on again?", warning=says, strong=strong, details=(
            *details, networks, ("Now", "Off: it lets nobody in"), ("From now on", f"On: it lets in {source}")), **same)
    if change.action == "turn_on":
        says, strong = _stops(name, about)
        return Plan("undo", "off", title="Turn this rule off again?", warning=says, strong=strong, details=(
            *details, networks, ("Now", f"On: it lets in {source}"), ("From now on", "Off: it lets nobody in")), **same)
    before = rules.parse(change.rule, change.before or "")
    assert before is not None
    return _undo_addresses(rule, before, about, (*details, networks), same)


def _undo_addresses(rule: rules.Rule, before: rules.Rule, about: list[_Known], details: tuple, same: dict) -> Plan:
    remote = tuple(dict.fromkeys(before.all("RA4", "RA6")))
    old, new = ("Anyone" if _anyone(one) else _from(one, every=True) for one in (rule, before))
    says, strong = [f"The rule then lets in: {new}. Nothing else of it changes."], False
    for words, one, other in ((_opens, rule, before), (_stops, before, rule)):  # may be both: other devices than now
        if not _within(other, one):
            more, serious = words(details[0][1], about)
            says.append(more)
            strong |= serious
    return Plan("undo", "from", title="Change who this rule lets in?", warning=" ".join(says), strong=strong, remote=remote or ("Any",),
                details=(*details, ("Now", old), ("From now on", new)), **same)


def _within(rule: rules.Rule, other: rules.Rule) -> bool:
    """Whether ``rule`` lets in nobody whom ``other`` does not. In doubt it does."""
    for key, twin, version in (("RA4", "RA6", 4), ("RA6", "RA4", 6)):
        mine, theirs = rule.all(key), other.all(key)
        if not theirs and not other.all(twin):
            continue  # everybody
        if not mine and rule.all(twin):
            continue  # nobody with this kind of address
        spans = rules.spans_of(mine, version)[0] if mine else list(rules.whole(version))
        if not rules.covers(rules.spans_of(theirs, version)[0], spans) or "LocalSubnet" in mine and "LocalSubnet" not in theirs:
            return False
    return True


def _undo_app(change: Change, now: str, same: dict) -> Plan:
    words = {"allow": "Allowed", "block": "Blocked", "none": "No entry: macOS asks again, or lets a signed program in by itself"}
    path, then = change.rule, change.before or "none"
    name = _shown(posixpath.basename(path.rstrip("/")).removesuffix(".app"))
    about = _of_program(path, [port for _, _, _, port in _ports_of(path)])
    says, strong = _stops(name, about) if then == "block" or then == "none" and now == "allow" else _opens(name, about)
    return Plan("undo", {"none": "forget"}.get(then, then), title="Change this entry of the macOS firewall?", warning=says, strong=strong,
                details=(("Program", _shown(path, 1000)), _EVERY_PORT, ("Now", words[now]), ("From now on", words[then])), program=path, **same)


def _ports_of(path: str) -> list[tuple[int, str, str, int]]:
    return [row for row in mac.listeners() or () if mac.subject(mac.path_of(row[0]) or "") == path]
