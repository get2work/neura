"""What Neura changed in the firewall for other programs, one change at a time, and how each is undone.

Public API: Plan, Change, NoRecord, perform, load, standing, why_not_undo, own, block_name, narrowable, BUSY.

Each change is one fixed script behind the system's own prompt. The names, paths and rule texts of other programs only go into its
data packet. What an entry was before is saved first (``firewall-changes.json``), so a server that ends meanwhile can still undo it.

Any program of this user can write that file, and an undo ends with an administrator. So nothing in it is believed: what an undo says
and does comes from the entry as it is now (``doors.undo``), and the script behind the prompt does only what is on its own short list.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import ntpath
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import settings, settings_store, windows_firewall
from . import mac, rules, windows
from .report import shown

__all__ = ["Plan", "Change", "NoRecord", "perform", "load", "standing", "why_not_undo", "own", "block_name", "narrowable", "BUSY"]

BUSY = threading.Lock()
_FILE = threading.Lock()
_MAX = 200
_REMOTE = ("RA4", "RA6", "RA42", "RA62")
_ACTIONS = ("allow", "block", "turn_off", "turn_on", "only_wireguard", "only_lan")
_CONSENT = 120  # seconds after which no answer to the system's question can change anything any more
_DAY = 86400
OWN = re.compile(r"Neura-WireGuard-(\d+\.\d+\.\d+\.\d+)-TCP-(\d{1,5})|Neura-Block-TCP-(\d{1,5})-[0-9a-f]{8}")
NO_WRITE = "Neura could not save how to undo this, so nothing was changed. Check the free space and the folder of Neura's settings."

# One rule, found by its exact id, and only while its text is the one that was shown. The registry holds that text. ``Listed`` is all
# that an administrator ever does for Neura here: turn a rule that lets something in on or off, name the addresses it is for, block one
# port of a program, and remove a rule that has Neura's own name and shape.
_CHANGE = windows_firewall._HEAD + r"""
function Raw {
    $key = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey($policy + '\FirewallRules')
    if (!$key) { throw 'No rules' }
    try { return $key.GetValue($q.rule) } finally { $key.Close() }
}
function Seen {
    $script:text = Raw
    if ($q.do -eq 'block') { return $null -eq $script:text }
    return $null -ne $script:text -and (Hash $script:text) -ceq $q.digest
}
function Field([string]$name) {
    foreach ($part in ([string]$script:text).Split('|')) {
        if ($part.StartsWith($name + '=', [StringComparison]::Ordinal)) { return $part.Substring($name.Length + 1) }
    }
}
function Listed {
    if ($q.do -ceq 'block') { return $q.rule -cmatch '^Neura-Block-TCP-([0-9]{1,5})-[0-9a-f]{8}\z' -and $Matches[1] -ceq [string]$q.port }
    if ($q.do -cnotin @('on','off','from','remove') -or (Field 'Dir') -cne 'In') { return $false }
    if ($q.do -ceq 'remove') {
        if ($q.rule -cmatch '^Neura-Block-TCP-([0-9]{1,5})-[0-9a-f]{8}\z') { $action = 'Block' }
        elseif ($q.rule -cmatch '^Neura-WireGuard-[0-9.]{7,15}-TCP-([0-9]{1,5})\z') { $action = 'Allow' }
        else { return $false }
        return $Matches[1] -ceq (Field 'LPort') -and (Field 'Name') -ceq $q.rule -and (Field 'Protocol') -ceq '6' -and (Field 'Action') -ceq $action
    }
    if ((Field 'Action') -cne 'Allow') { return $false }
    if ($q.do -cne 'from') { return $true }
    $from = @($q.remote)
    if ($from.Count -eq 1 -and $from[0] -ceq 'Any') { return $true }
    return $from.Count -gt 0 -and !@($from | Where-Object { $_ -cnotmatch '^(?:LocalSubnet|[0-9A-Fa-f.:]+(?:[-/][0-9A-Fa-f.:]+)?)\z' }).Count
}
if ([DateTime]::UtcNow.Ticks -gt $q.until -or !(Seen)) { exit 10 }
if (!(Listed)) { exit 11 }
if ($q.do -eq 'block') {
    New-NetFirewallRule -PolicyStore PersistentStore -Name $q.rule -DisplayName $q.rule -Enabled True -Direction Inbound `
        -Action Block -Protocol TCP -LocalPort $q.port -Program $q.program | Out-Null
    exit 0
}
$found = @(Get-NetFirewallRule -PolicyStore PersistentStore -All | Where-Object { $_.Name -ceq $q.rule })
if ($found.Count -ne 1) { exit 11 }
if (!(Seen)) { exit 10 }
switch ($q.do) {
    'on' { $found[0] | Set-NetFirewallRule -Enabled True }
    'off' { $found[0] | Set-NetFirewallRule -Enabled False }
    'from' { $found[0] | Set-NetFirewallRule -RemoteAddress ([string[]]@($q.remote)) }
    'remove' { $found[0] | Remove-NetFirewallRule }
}
exit 0
}"""


@dataclass(frozen=True)
class Plan:
    """One change as the person is shown it. ``rule``: the id of a Windows rule, or the program on a Mac. ``before``: its text (on
    a Mac none, allow or block); None: there is none yet. ``undoes``: the change this one takes back."""

    action: str
    do: str
    rule: str
    before: str | None
    title: str
    button: str
    done: str
    details: tuple[tuple[str, str], ...]
    text: str = ""
    warning: str | None = None
    strong: bool = False
    undo: str = "You can undo it here at any time."
    remote: tuple[str, ...] = ()
    program: str = ""
    port: int = 0
    undoes: str = ""
    to: str | None = None  # what an undo has to bring back


@dataclass(frozen=True)
class Change:
    id: str
    at: str
    action: str
    platform: str
    rule: str
    before: str | None
    after: str | None  # None with ``open``: it is not known yet whether the system did it
    text: str
    open: bool = False
    remote: tuple[str, ...] = ()
    program: str = ""
    port: int = 0


# ---------------------------------------------------------------------------
# The record


class NoRecord(OSError):
    """``firewall-changes.json`` is there and cannot be read. Saving now would lose what it holds."""


def _path() -> Path:
    return settings.config_dir() / "firewall-changes.json"


def no_record() -> str:
    return ("Neura cannot read what it changed in the firewall before, so it offers no Undo and changes nothing now. "
            f"Move this file to another folder, then check again: {_path()}")


def _rows() -> list[Any]:
    """Raises NoRecord."""
    for attempt in range(3):
        try:
            rows = json.loads(_path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except OSError:  # another server may be writing it this moment
            if attempt < 2:
                time.sleep(0.05)
                continue
            raise NoRecord from None
        except (ValueError, RecursionError):
            raise NoRecord from None
        if isinstance(rows, list):
            return rows
        break
    raise NoRecord


def _change(row: Any) -> Change | None:
    """One row, if it is a change of this system as Neura saves it. A newer version may save more about it."""
    if not isinstance(row, dict):
        return None
    given = {one.name: row[one.name] for one in fields(Change) if one.name in row}
    remote = given.get("remote", [])
    try:
        change = Change(**given | {"remote": tuple(remote)})
        made = datetime.fromisoformat(change.at)
    except (TypeError, ValueError):
        return None
    texts = (change.id, change.rule, change.text, change.program, *change.remote)
    if (not all(isinstance(text, str) for text in texts) or not all(isinstance(text, str | None) for text in (change.before, change.after))
            or not re.fullmatch(r"c-[0-9A-Za-z-]{1,60}", change.id) or change.action not in _ACTIONS or change.platform != sys.platform
            or type(change.open) is not bool or type(change.port) is not int or not isinstance(remote, list) or made.tzinfo is None):
        return None
    return change


def _read() -> list[Change]:
    """Raises NoRecord."""
    return [change for row in _rows() if (change := _change(row)) is not None]


def _write(rows: list[Any]) -> None:
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings_store._write_atomic(path, json.dumps(rows[-_MAX:], indent=1) + "\n")


def _save(change: Change, over: Iterable[str] = ()) -> None:
    """Add or replace a change, and drop those that are ``over``. What is not understood stays. Raises OSError."""
    gone = {change.id, *over}
    with _FILE:
        _write([*(row for row in _rows() if not (isinstance(row, dict) and row.get("id") in gone)), asdict(change)])


def _forget(identifier: str) -> None:
    with _FILE:
        rows = _rows()
        kept = [row for row in rows if not (isinstance(row, dict) and row.get("id") == identifier)]
        if len(kept) < len(rows):
            _write(kept)


def _age(change: Change) -> float:
    """Seconds since it was made, or until then for a clock that was set back."""
    return abs((datetime.now().astimezone() - datetime.fromisoformat(change.at)).total_seconds())


def load() -> list[Change]:
    """The changes, oldest first, each with the words for its entry as it is now. One whose end nobody saw stays open until no
    answer can come any more, and then the entry tells what happened. Raises OSError; NoRecord if only the file cannot be read."""
    changes, made = [], _read()
    now_of = _entries() if made else None
    for change in made:
        try:
            now = now_of(change.rule)
        except OSError:  # this one entry cannot be told: no Undo now, and nothing is settled
            changes.append(replace(change, text=shown(change.text)))
            continue
        if change.open and _age(change) > _CONSENT:
            if now == change.before:
                with suppress(OSError):
                    _forget(change.id)
                continue
            change = replace(change, open=False, after=now if _fits(change, now) else change.before)
            with suppress(OSError):
                _save(change)
        elif not change.open and _age(change) > _DAY and (_equal(now, change.before) or now in (None, "none") and _gone(change.rule)):
            with suppress(OSError):  # put back or removed by hand, and told for a day
                _forget(change.id)
            continue
        changes.append(replace(change, text=_words(change, now)))
    return changes


def standing(made: Iterable[Change], now_of: Callable[[str], str | None]) -> dict[str, Change]:
    """By entry, the change that it still shows. A record says nothing about an entry that somebody changed or removed since."""
    return {change.rule: change for change in made if not change.open and _stands(change, now_of(change.rule))}


# ---------------------------------------------------------------------------
# What an entry is, and what it was to become


def block_name(program: str, port: int) -> str:
    return f"Neura-Block-TCP-{port}-{hashlib.sha256(program.casefold().encode('utf-8', 'surrogatepass')).hexdigest()[:8]}"


def state(apps: tuple[tuple[str, bool | None], ...] | None, path: str) -> str:
    """On a Mac: none, allow or block. Raises OSError when macOS does not say."""
    entry = mac.entry_of(apps, path)
    if apps is None or entry is not None and entry[1] is None:
        raise OSError("socketfilterfw")
    return "none" if entry is None else "allow" if entry[1] else "block"


def _entries() -> Callable[[str], str | None]:
    """From one reading, what each entry is now. Raises OSError."""
    if sys.platform == "darwin":
        apps = mac.read().apps
        return lambda rule: state(apps, rule)
    raw = windows._values(windows.STORES["local"])
    return lambda rule: text if isinstance(text := raw.get(rule), str) else None


def _now(rule: str) -> str | None:
    """The entry as it is. Raises OSError."""
    return _entries()(rule)


def _gone(rule: str) -> bool:
    """Whether an entry is certainly not there any more: a second reading says so, too."""
    try:
        return _now(rule) in (None, "none")
    except OSError:
        return False


def own(rule: rules.Rule | None) -> bool:
    """Whether a rule has exactly the name and the shape that Neura gives its own, whatever its addresses are."""
    match = OWN.fullmatch(rule.id) if rule else None
    if match is None or rule.one("Name") != rule.id or not rule.inbound or rule.protocol != 6 or not rule.program:
        return False
    if rule.all("LPort") != [match[2] or match[3]] or rule.all("LPort2_10", "LPort2_20", "Svc", "RPort", "LUAuth"):
        return False
    if match[3]:
        return rule.blocks and rule.id == block_name(rule.program, int(match[3]))
    return rule.one("Action") == "Allow" and len(rule.all("LA4")) == len(rule.all("RA4")) == len(rule.all("IF")) == 1


def _words(change: Change, now: str | None) -> str:
    """What was done, with the name that the entry has now. Only for one that is gone, and has no Undo, the file's own words."""
    if sys.platform == "darwin":
        name = shown(change.rule.rstrip("/").rpartition("/")[2].removesuffix(".app"))
        return f"Blocked {name} from other computers" if change.action == "block" else f"Allowed incoming connections for {name}"
    rule = None if now is None else rules.parse(change.rule, now)
    if rule is None:
        return shown(change.text)
    if change.action == "block" and own(rule):
        return f"Blocked {shown(ntpath.basename(rule.program))}, port {rule.one('LPort')}, from other computers"
    verb = {"turn_off": "Turned off", "turn_on": "Turned on", "block": "Made"}.get(change.action, "Narrowed")
    return f"{verb} the rule “{shown(windows.title(rule.one('Name')))}”"


def _rule(raw: str | None) -> rules.Rule | None:
    return None if raw is None else rules.parse("", raw)


def _equal(a: str | None, b: str | None) -> bool:
    return a == b if sys.platform == "darwin" else rules.same(_rule(a), _rule(b))


def narrowable(rule: rules.Rule) -> bool:
    """Whether the addresses can be changed and put back exactly: cmdlets write LocalSubnet for both kinds of address at once."""
    four, six = rule.all("RA4"), rule.all("RA6")
    if rule.all("RA42", "RA62") or ("LocalSubnet" in four) != ("LocalSubnet" in six):
        return False
    return not rules.spans_of([a for a in four if a != "LocalSubnet"], 4)[1] and not rules.spans_of([a for a in six if a != "LocalSubnet"], 6)[1]


def _addresses(raw: str | None) -> tuple[str, ...]:
    rule = _rule(raw)
    return tuple(dict.fromkeys(rule.all(*_REMOTE))) if rule else ()


def _fits(change: Change, now: str | None) -> bool:
    """Whether the system did this, and nothing else."""
    if sys.platform == "darwin":
        return now == {"block": "block", "allow": "allow"}.get(change.action)
    before, after = _rule(change.before), _rule(now)
    if change.action == "remove":
        return after is None
    if after is None:
        return False
    if change.action == "block":
        return (after.active and after.inbound and after.blocks and after.protocol == 6 and after.all("LPort") == [str(change.port)]
                and after.program.casefold() == change.program.casefold()
                and not after.keys & {"RA4", "RA6", "LA4", "LA6", "IF", "Svc", "RPort", "LPort2_10", "Profile", "LUAuth"})
    if before is None:
        return False
    if change.action in ("turn_on", "turn_off"):
        return rules.same(before, after, but=("Active",)) and after.active is (change.action == "turn_on")
    if change.action not in ("only_wireguard", "only_lan") or not rules.same(before, after, but=_REMOTE):
        return False
    if change.remote == ("LocalSubnet",):
        return after.all("RA4") == after.all("RA6") == ["LocalSubnet"]
    try:
        wanted = [ipaddress.ip_network(one) for one in change.remote]
        return [ipaddress.ip_network(one) for one in after.all("RA4")] == wanted and not after.all("RA6", "RA42", "RA62")
    except ValueError:
        return False


def _stands(change: Change, now: str | None) -> bool:
    return now not in (None, "none") and _equal(now, change.after)


def why_not_undo(change: Change, changes: list[Change], now: str | None) -> str:
    """Why Neura leaves an entry as it is ``now``; "": it can be put back."""
    if now == change.before or now is not None and change.before is not None and _equal(now, change.before):
        return "It is already as it was before."
    if now in (None, "none"):
        return "It is gone: somebody removed it since."
    if not _equal(now, change.after):
        later = changes[[one.id for one in changes].index(change.id) + 1:]
        if any(one.rule == change.rule and _stands(one, now) for one in later):
            return "Undo the newer change of the same entry first."
        return "Somebody else changed this entry since. Neura leaves it as it is now."
    if sys.platform == "darwin":
        return "" if change.before in ("none", "allow", "block") else "Neura does not know how it was before."
    rule = rules.parse(change.rule, now)
    if change.action == "block":
        return "" if own(rule) and rule.blocks else "Neura did not make this rule, so it does not remove it."
    if rule is None or not rule.inbound or rule.one("Action") != "Allow":
        return "Neura only changes rules that let something in."
    if change.action in ("turn_off", "turn_on"):
        return "" if rule.active is (change.action == "turn_on") else "Somebody else changed this entry since. Neura leaves it as it is now."
    before = _rule(change.before)
    return "" if change.action.startswith("only_") and before is not None and narrowable(before) else "Neura does not know how it was before."


# ---------------------------------------------------------------------------
# Doing it


def perform(plan: Plan, live: Callable[[], bool] | None = None) -> tuple[str, str]:
    """done, cancelled, changed or failed, with what to tell the person. Blocks until the system's prompt was answered."""
    try:
        if _now(plan.rule) != plan.before:
            return "changed", "Something changed meanwhile. Nothing was changed. Look again and try once more."
    except OSError:
        return "failed", "The firewall could not be read, so nothing was changed."
    change, over = None, []
    if not plan.undoes and plan.action != "remove":  # Neura's own old rule: nothing to put back
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        change = Change("c-" + secrets.token_hex(12), now, plan.action, sys.platform, plan.rule, plan.before, None, plan.text, True,
                        plan.remote, plan.program, plan.port)
        try:
            over = [one.id for one in _read() if one.rule == plan.rule and not one.open and not _equal(plan.before, one.after)]
            _save(change)
        except NoRecord:
            return "failed", no_record()
        except OSError:
            return "failed", NO_WRITE
    result = _ask(plan, live)
    try:
        now = _now(plan.rule)
    except OSError:
        return "failed", "It could not be confirmed: the firewall cannot be read now. Check again."
    if now == plan.before and result == "late":
        return "failed", "The system's question had no answer in time. Look again in two minutes."  # load() settles the open record
    if now == plan.before or result in ("cancelled", "changed"):  # then whatever is different now, somebody else did it
        if change is not None:
            with suppress(OSError):  # load() forgets it, too
                _forget(change.id)
        if result == "cancelled":
            return "cancelled", "You did not agree. Nothing was changed."
        if result == "changed":
            return "changed", "Something changed meanwhile, or the answer took too long. Nothing was changed. Try once more."
        return "failed", "The system did not do it. Nothing was changed."
    if plan.undoes:
        if _equal(now, plan.to):
            with suppress(OSError):  # the change is made; its record only stays
                _forget(plan.undoes)
            return "done", plan.done
        return "failed", "It was changed, but it is not exactly as it was before. Look at it in the firewall settings."
    if change is None:
        return ("done", plan.done) if now is None else ("failed", "The rule changed, but it is still there. Look at it in the firewall settings.")
    with suppress(OSError):  # the change is made, and load() settles its open record
        _save(replace(change, open=False, after=now), over)
    if _fits(change, now):
        return "done", plan.done
    return "failed", "The entry changed, but not as it was asked for. You can undo it, or look at it in the firewall settings."


def _ask(plan: Plan, live: Callable[[], bool] | None) -> str:
    if sys.platform == "darwin":
        seen = mac.digest(plan.rule)
        if seen is None:
            return "failed"
        # What is compared behind the prompt has to be what was shown, not what came after it.
        try:
            return mac.change(plan.do, plan.rule, seen, live) if _now(plan.rule) == plan.before else "changed"
        except OSError:
            return "failed"
    request: dict[str, Any] = {"do": plan.do, "rule": plan.rule, "digest": "", "remote": list(plan.remote)}
    if plan.before is not None:
        request["digest"] = base64.b64encode(hashlib.sha256(plan.before.encode("utf-8", "surrogatepass")).digest()).decode()
    if plan.do == "block":
        if not re.fullmatch(r"(?:[A-Za-z]:\\[^%*?<>|\"]{1,1000}|System)", plan.program):
            return "failed"
        request.update(program=plan.program, port=plan.port)
    try:
        code = windows_firewall.elevated(_CHANGE, request, live)
    except TimeoutError:
        return "late"
    except Exception:
        return "failed"
    return {0: "done", windows_firewall.CANCELLED: "cancelled", windows_firewall.CHANGED: "changed"}.get(code, "failed")
