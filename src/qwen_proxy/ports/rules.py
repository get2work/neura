"""A rule of Windows Firewall as the registry keeps it, and what all of them say about one port.

Public API: Rule, Target, Answer, parse, decide, same, names_port, covers, spans_of, whole.

The format is documented in [MS-GPFAS] 2.2.2.19. Pure: nothing here reads the system. A rule that depends on something that cannot
be told is ``unclear`` with a reason, and only counts where the clear rules leave the question open.
"""

from __future__ import annotations

import ipaddress
import ntpath
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property

__all__ = ["Rule", "Target", "Answer", "parse", "decide", "same", "names_port", "covers", "spans_of", "whole"]

Span = tuple[int, int]

_TCP = 6
# Say nothing about whether the rule fits a port, or are read by name below.
_PLAIN = {"Action", "Active", "Dir", "Name", "Desc", "EmbedCtxt", "Edge", "Defer", "LSM", "LOM", "PCross", "Platform", "Platform2",
          "AuthByPassOut", "ICMP4", "ICMP6", "Profile", "Protocol", "LPort", "LPort2_10", "LPort2_20", "RPort", "RPort2_10", "App", "Svc",
          "LA4", "LA6", "RA4", "RA6", "RA42", "RA62", "IF", "PFN", "AppPkgId", "LUOwn", "LUAuth"}
_AUTHENTICATED = {"Security", "Security2", "Security2_9", "RMauth", "RMAuth", "RUAuth"}
_UNCLEAR = {"IFType": "the kind of network", "NNm": "the name of the network", "LUAuth2_24": "who runs the program",
            "TTK": "a device nearby", "TTK2_22": "a device nearby", "TTK2_27": "a device nearby", "TTK2_28": "a device nearby"}
_PORTS = {"RPC-EPMap": 135, "IPHTTPSIn": 443, "IPTLSIn": 443}
_ELSEWHERE = {"RPC", "RPC-EPMap", "IPHTTPSIn", "IPTLSIn", "Teredo", "Ply2Disc", "mDNS", "CDPSvc"}  # other ports of Windows itself
_NETWORKS = {"Public", "Private", "Domain"}
_ROLES = {"DNS", "DHCP", "WINS", "DefaultGateway", "Ply2Renders"}  # single servers, never "the devices of a network"
_SIDS = {"WD": "S-1-1-0", "AU": "S-1-5-11", "IU": "S-1-5-4", "BU": "S-1-5-32-545", "BA": "S-1-5-32-544", "SY": "S-1-5-18",
         "LS": "S-1-5-19", "NS": "S-1-5-20"}


@dataclass(frozen=True)
class Rule:
    id: str
    raw: str
    store: str  # local, group (policy) or mdm
    fields: tuple[tuple[str, str], ...]

    def all(self, *keys: str) -> list[str]:
        return [value for key, value in self.fields if key in keys]

    def one(self, key: str) -> str:
        return next((value for name, value in self.fields if name == key), "")

    @cached_property
    def active(self) -> bool:
        return self.one("Active").upper() == "TRUE"

    @cached_property
    def inbound(self) -> bool:
        return self.one("Dir") == "In"

    @cached_property
    def blocks(self) -> bool:
        return self.one("Action") == "Block"

    @cached_property
    def profiles(self) -> frozenset[str]:
        return frozenset(self.all("Profile")) or frozenset(("Public", "Private", "Domain"))

    @cached_property
    def protocol(self) -> int | None:
        value = self.one("Protocol")
        return int(value) if value.isascii() and value.isdigit() else None

    @cached_property
    def program(self) -> str:
        """Its program with the variables of Windows resolved, or "System"; "" for any."""
        return ntpath.expandvars(self.one("App"))

    @cached_property
    def keys(self) -> frozenset[str]:
        return frozenset(key for key, _ in self.fields)


@dataclass(frozen=True)
class Target:
    """One listener on one adapter, and the devices the question is about."""

    port: int
    address: str
    peers: tuple[Span, ...]
    profile: str = "Public"
    adapter: str = ""
    program: str | None = None      # None: the system does not tell
    name: str = ""                  # the file name alone, which it does tell
    services: frozenset[str] = frozenset()
    sids: frozenset[str] | None = None
    package: str = ""
    subnet: str = ""                # what "LocalSubnet" is on this adapter
    ours: bool = True               # one of Neura's: no port that Windows hands out (RPC)

    @property
    def version(self) -> int:
        return 6 if ":" in self.address else 4


@dataclass(frozen=True)
class Answer:
    """``state``: open, some (of the devices), closed or unclear. ``rule`` is the one that decides, if one does."""

    state: str
    rule: Rule | None = None
    why: str = ""
    spans: tuple[Span, ...] = field(default=(), compare=False)


def parse(identifier: str, raw: str, store: str = "local") -> Rule | None:
    if not isinstance(raw, str) or not re.match(r"v\d{1,3}\.\d{1,3}\|", raw):
        return None
    fields = [part.partition("=")[::2] for part in raw.split("|")[1:] if part]
    return Rule(identifier, raw, store, tuple(fields))


def same(a: Rule | None, b: Rule | None, *, but: Iterable[str] = ()) -> bool:
    """Whether two states of a rule say the same. Windows rewrites the version, and may order the fields anew."""
    if a is None or b is None:
        return a is b
    return sorted(f for f in a.fields if f[0] not in but) == sorted(f for f in b.fields if f[0] not in but)


# ---------------------------------------------------------------------------
# Sets of addresses


def whole(version: int = 4) -> tuple[Span, ...]:
    """Every other device. Loopback never passes the firewall, and some rules leave it out."""
    if version == 6:
        return ((2, 2 ** 128 - 1),)
    return ((0, 0x7EFFFFFF), (0x80000000, 0xFFFFFFFF))


def covers(spans: Sequence[Span], wanted: Sequence[Span]) -> bool:
    return not _without(wanted, spans)


def _without(spans: Sequence[Span], taken: Sequence[Span]) -> list[Span]:
    left = list(spans)
    for low, high in taken:
        left = [piece for start, end in left for piece in ((start, min(end, low - 1)), (max(start, high + 1), end))
                if piece[0] <= piece[1]]
    return list(dict.fromkeys(left))


def _common(spans: Sequence[Span], wanted: Sequence[Span]) -> list[Span]:
    return [(max(a, c), min(b, d)) for a, b in spans for c, d in wanted if max(a, c) <= min(b, d)]


def spans_of(values: Iterable[str], version: int, subnet: str = "") -> tuple[list[Span], str]:
    """The addresses, and why some of them cannot be told."""
    spans, doubt = [], ""
    for value in values:
        if value.startswith("LocalSubnet"):
            if not subnet or ipaddress.ip_network(subnet, strict=False).num_addresses == 1:  # /32 or /128: only Windows knows
                doubt = "which devices are in the local network"
                continue
            value = subnet
        elif value in _ROLES:
            continue
        try:
            low, dash, high = value.partition("-")
            if dash:
                first, last = ipaddress.ip_address(low), ipaddress.ip_address(high)
            else:
                network = ipaddress.ip_network(value, strict=False)
                first, last = network.network_address, network.broadcast_address
        except ValueError:
            doubt = "a group of addresses that only Windows knows"
            continue
        if first.version == last.version == version and first <= last:
            spans.append((int(first), int(last)))
    return spans, doubt


# ---------------------------------------------------------------------------
# One rule and one port


_NO = (None, "")


def _who(rule: Rule, target: Target) -> bool | str:
    """Whether the rule is for the program behind the port: yes, no, or why that cannot be told."""
    if packages := rule.all("PFN", "AppPkgId"):
        return bool(target.package) and target.package.casefold() in (name.casefold() for name in packages)
    service = rule.one("Svc")
    if service and not (target.services if service == "*" else service.casefold() in target.services):
        return False
    doubt = ""
    if program := rule.program:
        if target.program is None:
            if ntpath.basename(program).casefold() != target.name.casefold():
                return False
            doubt = "which program this is"
        elif program.casefold() != target.program.casefold():
            return False
    if owner := rule.one("LUOwn"):
        if target.sids is None and not (target.services and owner.startswith("S-1-5-21-")):
            return "who runs the program"
        if owner not in (target.sids or ()):
            return False
    if users := rule.one("LUAuth"):
        allowed = _users(users, target)
        if allowed is not True:
            return allowed
    return doubt or True


def _users(text: str, target: Target) -> bool | str:
    """The user list is a security descriptor: O:LSD:(A;;CC;;;<SID>)…"""
    entries = re.findall(r"\(([^()]*)\)", text)
    parts = [entry.split(";") for entry in entries]
    if not parts or any(len(part) != 6 or part[0] not in ("A", "D") for part in parts):
        return "who runs the program"
    named = [(part[0], _SIDS.get(part[5], part[5])) for part in parts]
    if any(not sid.startswith("S-1-") for _, sid in named):
        return "who runs the program"
    if target.sids is None:
        # Services do not run as one of the people of this computer.
        if target.services and all(sid.startswith("S-1-5-21-") for _, sid in named):
            return False
        return "who runs the program"
    mine = [kind for kind, sid in named if sid in target.sids]
    return "A" in mine and "D" not in mine


def _port(rule: Rule, target: Target) -> bool | str:
    values = rule.all("LPort", "LPort2_10", "LPort2_20")
    if not values:
        return True
    doubt = ""
    for value in values:
        if match := re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", value):
            if int(match[1]) <= target.port <= int(match[2] or match[1]):
                return True
        elif value in _PORTS:
            if _PORTS[value] == target.port:
                return True
        elif value not in _ELSEWHERE:
            doubt = "a kind of port that this version of Neura does not know"
        elif not target.ours:
            doubt = "a port that Windows hands out"
    return doubt or False


def names_port(rule: Rule, port: int) -> bool:
    """Whether a rule is for this port, by its number, in a range or because it is for every port."""
    return _port(rule, Target(port, "127.0.0.1", ())) is True


def _fits(rule: Rule, target: Target) -> tuple[list[Span] | None, str]:
    """The devices a rule is about for this port; None: it is not about it. With a reason where that cannot be told."""
    strange = not rule.profiles <= _NETWORKS
    if target.profile not in rule.profiles and not strange or rule.protocol not in (_TCP, None):
        return _NO
    doubts = ["the kind of network"] if strange else ["its protocol"] if rule.one("Protocol") and rule.protocol is None else []
    for answer in (_port(rule, target), _who(rule, target)):
        if answer is False:
            return _NO
        if answer is not True:
            doubts.append(answer)
    adapters = rule.all("IF")
    if adapters and target.adapter.casefold() not in (name.casefold() for name in adapters):
        return _NO
    sources = rule.all("RPort", "RPort2_10")
    if sources and not any(value in ("0-65535", "1-65535") for value in sources):
        return _NO  # Another device never picks the port it comes from.

    local, remote, other = (("LA4", "RA4", "RA6") if target.version == 4 else ("LA6", "RA6", "RA4"))
    for key, twin in ((local, "LA6" if local == "LA4" else "LA4"), (remote, other)):
        if rule.all(twin) and not rule.all(key):
            return _NO  # It is about the other kind of address.
    if rule.all(local):
        here = int(ipaddress.ip_address(target.address))
        spans, doubt = spans_of(rule.all(local), target.version, target.subnet)
        if not any(low <= here <= high for low, high in spans):
            if not doubt:
                return _NO
            doubts.append(doubt)
    if _AUTHENTICATED & rule.keys:
        if not rule.blocks:
            return _NO  # Lets in only who proves itself with IPsec, which no browser does.
        doubts.append("how a device proves itself")
    values = rule.all(remote, "RA42" if target.version == 4 else "RA62")
    spans, doubt = spans_of(values, target.version, target.subnet) if values else (list(whole(target.version)), "")
    if values and not values[0].isdigit() and rule.blocks and _ROLES & set(values):
        doubt = "what a device does in the network"
    spans = _common(spans, target.peers)
    if doubt and not covers(spans, target.peers):
        doubts.append(doubt)
    elif not spans:
        return _NO
    for key in rule.keys - _PLAIN - _AUTHENTICATED:
        if key.startswith("TTK") and not rule.blocks:
            return _NO
        doubts.append(_UNCLEAR.get(key, "something newer than this version of Neura"))
    return spans, doubts[0] if doubts else ""


def decide(rules: Iterable[Rule], target: Target, *, default_open: bool = False, first: str = "") -> Answer:
    """Microsoft's order: a rule that blocks wins over one that allows, and without any the default counts. ``first``: the id
    of a rule to name before others that say the same."""
    me = int(ipaddress.ip_address(target.address))  # a rule for this computer alone lets nobody else in
    target = replace(target, peers=tuple(_without(target.peers, [(me, me)])))
    allowing: list[tuple[Rule, list[Span]]] = []
    blocking: list[tuple[Rule, list[Span]]] = []
    doubts: dict[bool, tuple[Rule, str]] = {}
    for rule in rules:
        action = rule.one("Action")
        if not rule.active or not rule.inbound or action.casefold() == "bypass":  # only for who proves itself with IPsec
            continue
        spans, doubt = _fits(rule, target)
        if action not in ("Allow", "Block") and (spans or doubt):
            doubts.setdefault(True, (rule, "what it does"))
            continue
        if doubt:
            doubts.setdefault(rule.blocks, (rule, doubt))
        elif spans:
            (blocking if rule.blocks else allowing).append((rule, spans))

    shut = [span for _, spans in blocking for span in spans]
    if covers(shut, target.peers):
        rule = next((rule for rule, spans in blocking if covers(spans, target.peers)), blocking[0][0])
        return Answer("closed", rule)
    let = list(target.peers) if default_open else [span for _, spans in allowing for span in spans]
    let = _without(let, shut)
    if let and True in doubts:
        return Answer("unclear", *doubts[True])
    if covers(let, target.peers):
        allowing.sort(key=lambda pair: (pair[0].id != first, not covers(pair[1], target.peers)))
        return Answer("open", allowing[0][0] if allowing else None, spans=tuple(let))
    if let:
        return Answer("some", (allowing or blocking)[0][0], spans=tuple(let))
    if False in doubts:
        return Answer("unclear", *doubts[False])
    return Answer("closed", blocking[0][0] if blocking else None)
