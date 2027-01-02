"""Neura's own ports as the page shows them, and the rules that Neura made.

Public API: Use, rows, firewall, own_rules, allow_plan, remove_plan.
"""

from __future__ import annotations

import ipaddress
import os
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import PurePosixPath
from typing import Any

from . import changes, check, doors, mac, rules, windows
from .changes import Plan
from .doors import _identifier
from .report import Report
from .report import shown as _shown

__all__ = ["Use", "rows", "firewall", "own_rules", "allow_plan", "remove_plan"]

_TITLES = {
    "local": ("ok", "Only this computer"), "ok": ("ok", "Allowed by the firewall"), "partial": ("info", "Allowed for some devices"),
    "open": ("info", "Firewall is off"), "missing": ("warn", "Not allowed by the firewall"), "blocked": ("bad", "Blocked by the firewall"),
    "taken": ("bad", "Port in use"), "waiting": ("info", "Waiting for WireGuard"), "closed": ("info", "Not listening"),
    "unknown": ("warn", "Could not be checked"), "not_checked": ("info", "Not checked here"),
}
_LISTENERS = list[tuple[int, str, str, int]]


@dataclass(frozen=True)
class Use:
    """A port that Neura uses or wants. ``network``: the address with its prefix where other devices are meant to reach it; ""
    for this computer only. ``ours``: this very process listens, not a program that Neura works with."""

    id: str
    name: str
    purpose: str
    address: str
    port: int
    network: str = ""
    wireguard: bool = True
    ours: bool = True


def _listeners() -> _LISTENERS | None:
    """Process, name, address and port; None where this is not checked."""
    if sys.platform == "win32":
        names = windows.Programs().names
        return [(one.pid, names.get(one.pid, ""), one.address, one.port) for one in windows.sockets()]
    return mac.listeners() if sys.platform == "darwin" else None


def rows(uses: Iterable[Use]) -> tuple[list[dict[str, Any]], dict[str, Report]]:
    """The rows, and the check behind each that can be allowed. Raises OSError."""
    there = _listeners()
    reports: dict[str, Report] = {}
    reach = cache(doors.reach)  # only read when something listens for others
    return [_row(use, there, reports, reach) for use in uses], reports


_WIDE = {  # a port that is not meant for a network, and is open to one: state, level, title and message
    "yes": ("ok", "warn", "Other devices can reach it", "It listens for other devices too, and the firewall lets them in."),
    "some": ("partial", "warn", "Some devices can reach it", "It listens for other devices too, and the firewall lets some of them in."),
    "unclear": ("unknown", "warn", "Could not be checked", "It listens for other devices too, and Neura cannot tell whether the firewall lets them in."),
    "no": ("local", "ok", "Only this computer", "It listens for other devices too, but the firewall turns them away."),
}


def _row(use: Use, there: _LISTENERS | None, reports: dict[str, Report], reach_of: Callable[[], Callable]) -> dict[str, Any]:
    from ..tunnel import has_address

    wide = ("0.0.0.0", "::") if ":" not in use.address else ("::",)
    mine, others = [], []
    for row in there or ():
        # Where a program that is not ours listens is what counts, not where Neura talks to it.
        if row[3] == use.port and (not use.ours or row[2] in (use.address, *wide)):
            (mine if not use.ours or row[0] == os.getpid() else others).append(row)
    listening = bool(mine) or there is None and use.ours
    outside = [] if use.network else [row for row in mine if not ipaddress.ip_address(row[2].partition("%")[0]).is_loopback]
    address = use.address if use.ours and not outside or not mine else doors._addresses(row[2] for row in outside or mine)
    holder, rule, message, then, word = None, None, "", "", ""
    actions: list[str] = []
    if use.network and not has_address(use.address):
        state, message = "waiting", f"This computer does not have the address {use.address} now."
        then = "Connect WireGuard on this computer. Neura then uses the port by itself." if use.wireguard else "Connect to that network again."
    elif not listening and others:
        holder = {"program": _shown(others[0][1]) or None, "pid": others[0][0]}
        state, message = "taken", f"{holder['program'] or 'Another program'} (process {holder['pid']}) uses port {use.port}."
        then = "Close that program. Neura then uses the port by itself."
    elif there is None and not use.ours:
        state, message = "not_checked", "Neura cannot see here which programs listen."
    elif not listening:
        state, message = "closed", "Nothing listens there now."
    elif outside:
        word = reach_of()(outside)
        state, message = _WIDE[word][0], _WIDE[word][3]
        if word != "no":
            actions.append("settings")
            then = "" if use.ours else ("If only this computer should use it, let that program listen on 127.0.0.1 only, or block the port "
                                        "under “Other open doors”.")
    elif not use.network:
        state, message = "local", "Other devices cannot reach it. The firewall plays no part."
    else:
        report = check(use.network, use.port, local=not use.wireguard)
        state, message, then = {"off": "open"}.get(report.state, report.state), report.message, report.next
        if report.rule:
            rule = {"name": _shown(report.rule), "neura": report.neura}
        if report.proposal:
            reports[use.id] = report
            actions.append("allow")
        if state in ("partial", "open", "missing", "blocked", "unknown"):
            actions.append("settings")
    level, title = _WIDE[word][1:3] if word else _TITLES[state]
    if state == "waiting" and not use.wireguard:
        title = "Waiting for the network"
    reach, reach_text = "here", "This computer only"
    if state in ("taken", "waiting", "closed"):
        reach, reach_text = "nobody", "Nobody"
    elif word not in ("", "no"):
        reach, reach_text = "lan", "Other devices in your networks"
    elif use.network:
        network = ipaddress.IPv4Interface(use.network).network
        reach, reach_text = ("wireguard", f"Your WireGuard network ({network})") if use.wireguard else ("lan", f"Your local network ({network})")
    return {"id": use.id, "name": use.name, "purpose": use.purpose, "address": address, "port": use.port, "listening": listening,
            "holder": holder, "reach": reach, "reach_text": reach_text, "state": state, "level": level, "title": title, "message": message,
            "rule": rule, "next": then or None, "actions": actions}


def firewall() -> dict[str, str]:
    """The state of the system's firewall as a whole. Raises OSError."""
    from ..windows_firewall import setting

    if sys.platform == "win32":
        active = sorted({windows.categories().get(one.guid.casefold(), "Public") for one in windows.adapters()}) or ["Public"]
        policies = {name: windows.profile(name) for name in active}
        off = [name.lower() for name, policy in policies.items() if setting(policy, "EnableFirewall") == 0]
        if windows.service_running() is False or len(off) == len(active):
            return {"state": "off", "title": "Windows Firewall is off", "message": "It turns nobody away. Another security program may."}
        if all(setting(policy, "DoNotAllowExceptions") == 1 for policy in policies.values()):
            return {"state": "block_all", "title": "Windows blocks all incoming connections", "message": "Rules that allow something do not count."}
        return {"state": "on", "title": "Windows Firewall is on",
                "message": f"It is off for {' and '.join(off)} networks." if off else "It lets in only what a rule allows."}
    if sys.platform == "darwin":
        state = mac.read()
        if state.on is None:
            return {"state": "unknown", "title": "The macOS firewall did not answer", "message": "Look in System Settings, Network, Firewall."}
        if not state.on:
            return {"state": "off", "title": "The macOS firewall is off", "message": "It turns nobody away."}
        if state.block_all is None:
            return {"state": "unknown", "title": "The macOS firewall is on", "message": "It did not say whether it blocks all incoming connections."}
        if state.block_all:
            return {"state": "block_all", "title": "macOS blocks all incoming connections", "message": "Programs that are allowed do not count."}
        return {"state": "on", "title": "The macOS firewall is on", "message": "It decides by program, not by port."}
    return {"state": "not_checked", "title": "Not checked here", "message": "Neura does not check the firewall of Linux."}


# ---------------------------------------------------------------------------
# What Neura made


def _own() -> list[rules.Rule]:
    """The rules with Neura's name that no change accounts for. Raises OSError."""
    if sys.platform != "win32":
        return []
    found = {name: rule for name, text in windows._values(windows.STORES["local"]).items() if name.startswith("Neura-") and (rule := rules.parse(name, text))}
    try:
        made = changes.standing(changes.load(), lambda name: found[name].raw if name in found else None)
    except changes.NoRecord:
        made = {}
    return [rule for name, rule in found.items() if name not in made]


def own_rules(uses: Sequence[Use]) -> list[dict[str, Any]]:
    """Raises OSError."""
    used, found = {(use.address, str(use.port)) for use in uses if use.network}, []
    for rule in _own():
        match, plain = changes.OWN.fullmatch(rule.id), changes.own(rule)
        mine = bool(match and plain and (match[3] or (match[1], match[2]) in used))
        if not plain or match is None:
            text, note = "A rule with Neura's name", "Somebody changed it, so Neura leaves it as it is."
        elif match[3]:
            text, note = f"Blocks {_shown(PurePosixPath(rule.program.replace(chr(92), '/')).name)}, port {match[3]}, from other computers", None
        else:
            text = f"Lets {ipaddress.ip_network(rule.one('RA4'), strict=False)} in to {match[1]}, port {match[2]}"
            note = None if mine else "Neura does not use this port now."
        found.append({"id": _identifier("r-", rule.id), "name": _shown(rule.id), "text": text, "used": mine, "note": note,
                      "actions": ["remove"] if plain else []})
    return sorted(found, key=lambda row: (row["used"], row["name"]))


def remove_plan(identifier: str) -> Plan | None:
    """Raises OSError."""
    rule = next((rule for rule in _own() if _identifier("r-", rule.id) == identifier), None)
    if rule is None or not changes.own(rule):
        return None
    says = ("Other computers may then reach this program again." if rule.blocks else
            "Your other devices may then no longer reach Neura on this port.")
    return Plan("remove", "remove", rule.id, rule.raw, "Remove this rule?", "Remove", "The rule is gone.",
                (("Rule", _shown(rule.id)), ("Program", _shown(rule.program, 1000)), ("Port", f"TCP {rule.one('LPort')}")), warning=says, undo="")


def allow_plan(report: Report) -> Plan:
    """On a Mac. Windows has a rule for exactly the port (``windows_firewall.apply``). Raises OSError."""
    path = report.proposal.split("\n")[1]
    name = PurePosixPath(path).name.removesuffix(".app")
    return Plan("allow", "allow", path, changes._now(path), f"Let other devices reach {name}?", "Allow",
                "The macOS firewall now lets incoming connections in for the program that runs Neura.",
                (("Program", _shown(path, 1000)), ("Ports", "Every port of this program: the macOS firewall cannot do less")),
                text=f"Allowed incoming connections for {name}",
                warning="Every device in your networks can then reach what this program offers, the Neura dashboard over WireGuard included, and "
                        "anything else that runs in the same Python. Allow it only if you trust them all.")
