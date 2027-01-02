"""The application firewall of macOS and the ports of a Mac, read with Apple's own tools as an ordinary user.

Public API: Firewall, read, entry_of, listeners, path_of, subject, parse_state, parse_apps, parse_listeners, inspect, apply, change, digest.

NOT TRIED ON A MAC. The parsers follow socketfilterfw(8), lsof(8) and published output. The firewall knows programs, never ports, and a
second filter, pf, is readable only for an administrator (/dev/pf), so nothing here claims to know it.
"""

from __future__ import annotations

import ctypes
import hashlib
import ipaddress
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath

from .report import Report

__all__ = ["Firewall", "read", "entry_of", "listeners", "path_of", "subject", "parse_state", "parse_apps", "parse_listeners", "inspect",
           "apply", "change", "digest"]

_TOOL = "/usr/libexec/ApplicationFirewall/socketfilterfw"
_LSOF, _OSASCRIPT = "/usr/sbin/lsof", "/usr/bin/osascript"
_SECONDS = 10
_CONSENT_SECONDS = 90
PF_NOTE = "macOS has a second filter, pf. Only an administrator can read it, so Neura does not check it."
OWN_NOTE = "macOS shows an ordinary user only his own programs."

# The script is fixed; the values come as arguments, and AppleScript itself quotes the path for the shell. Behind the prompt the
# entry is read again: one that changed, or an answer that took too long, changes nothing.
_CHANGE = """on run argv
  set tool to "/usr/libexec/ApplicationFirewall/socketfilterfw"
  set what to item 1 of argv
  set thePath to quoted form of item 2 of argv
  set seen to quoted form of item 3 of argv
  set until to quoted form of item 4 of argv
  set guard to "[ \\"$(/bin/date +%s)\\" -le " & until & " ] && [ \\"$(" & tool & " --getappblocked " & thePath & " 2>&1 | /usr/bin/shasum -a 256 | /usr/bin/cut -c1-64)\\" = " & seen & " ] || exit 10; "
  if what is "allow" then
    set act to tool & " --add " & thePath & " && " & tool & " --unblockapp " & thePath
  else if what is "block" then
    set act to tool & " --add " & thePath & " && " & tool & " --blockapp " & thePath
  else if what is "forget" then
    set act to tool & " --remove " & thePath
  else
    error "unknown change" number 11
  end if
  do shell script guard & act with administrator privileges
end run"""
_BUSY = threading.Lock()


@dataclass(frozen=True)
class Firewall:
    """``apps``: each entry's path and whether it is allowed. None anywhere: macOS did not say, or not in words that are known."""

    on: bool | None
    block_all: bool | None
    stealth: bool | None
    signed: bool | None  # lets in signed downloaded programs by itself
    apps: tuple[tuple[str, bool | None], ...] | None


def _run(args: list[str], *, seconds: float = _SECONDS) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", check=False, timeout=seconds,
                              env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C", "HOME": os.environ.get("HOME", "/")})
    except (OSError, subprocess.TimeoutExpired):
        return None


# ---------------------------------------------------------------------------
# What the tools print


def parse_state(text: str) -> bool | None:
    """The answer of --getglobalstate, --getblockall, --getstealthmode or --getallowsigned. The words changed between versions:
    "Firewall is enabled. (State = 1)", "Firewall has block all state set to disabled.", "Block all DISABLED!", "Stealth mode enabled",
    "Firewall stealth mode is on", "Automatically allow downloaded signed software ENABLED.", "Firewall is set to block all non-essential
    incoming connections". None for anything else: what is not understood is never taken for a yes or a no."""
    lines = [line for line in text.splitlines() if line.strip()]
    downloaded = [line for line in lines if "downloaded" in line.lower()]
    line = (downloaded or lines or [""])[0].lower()
    if re.search(r"\b(?:not|no|cannot|error|failed)\b", line):
        return None
    said = {word in ("enabled", "on") for word in re.findall(r"\b(enabled|disabled|on|off)\b", line)}
    if re.search(r"\bis (?:set to block|blocking) all\b", line):
        said.add(True)
    if "state =" in line:
        number = re.search(r"\(state = ([012])\)", line)
        said.add(number[1] != "0" if number else None)
    return said.pop() if len(said) == 1 else None


def parse_apps(text: str) -> tuple[tuple[str, bool | None], ...] | None:
    """--listapps: a numbered path, then "( Allow incoming connections )" or "( Block incoming connections )". An entry with other
    words is None; the whole list is None if it is not as long as it says."""
    found, path = [], None
    for line in text.splitlines():
        if match := re.match(r"\s*\d+\s*:\s*(/.*?)\s*$", line):
            path = match[1]
            found.append((path, None))
        elif (match := re.fullmatch(r"\s*\(\s*(Allow|Block) incoming connections?\s*\)\s*", line, re.I)) and path:
            found[-1] = (path, match[1].lower() == "allow")
            path = None
    total = re.search(r"number of apps\s*=\s*(\d+)\b", text)
    return tuple(found) if total and int(total[1]) == len(found) else None


def parse_listeners(text: str) -> list[tuple[int, str, str, int]]:
    """``lsof -F pcn``: a line for the process, its name, then one for each socket: process, name, address, port."""
    rows, pid, name = [], 0, ""
    for line in text.splitlines():
        kind, value = line[:1], line[1:]
        if kind == "p" and value.isdigit():
            pid, name = int(value), ""
        elif kind == "c":
            name = value
        elif kind == "n" and pid:
            address, _, port = value.removesuffix(" (LISTEN)").rpartition(":")
            if port.isdigit():
                rows.append((pid, name, {"*": "0.0.0.0"}.get(address, address.strip("[]")), int(port)))
    return list(dict.fromkeys(rows))


# ---------------------------------------------------------------------------
# What is there


def _ask(option: str) -> str:
    done = _run([_TOOL, option])
    return done.stdout if done is not None and not done.returncode else ""


def read() -> Firewall:
    whole = _ask("--getglobalstate")
    # 2 is "on for essential services": nothing but those gets in, whatever --getblockall says in this version.
    only_essential = bool(re.search(r"\(state = 2\)", whole, re.I))
    return Firewall(parse_state(whole), only_essential or parse_state(_ask("--getblockall")), parse_state(_ask("--getstealthmode")),
                    parse_state(_ask("--getallowsigned")), parse_apps(_ask("--listapps")))


def listeners() -> list[tuple[int, str, str, int]] | None:
    """The TCP ports that this user's programs listen on; None: lsof did not answer. It ends with 1 when it finds none."""
    done = _run([_LSOF, "-nP", "+c", "0", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"])
    if done is None or done.returncode not in (0, 1) or done.returncode and done.stderr.strip() and not done.stdout.strip():
        return None
    return parse_listeners(done.stdout)


def path_of(pid: int) -> str | None:
    """The file of a program: proc_pidpath of libproc."""
    if sys.platform != "darwin":
        return None
    try:
        text = ctypes.create_string_buffer(4096)
        size = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, text, len(text))
    except (OSError, AttributeError):
        return None
    return text.value.decode("utf-8", "replace") if size > 0 else None


def subject(path: str) -> str:
    """What the firewall lists for a program: its app, if it is inside one."""
    match = re.match(r"(.*?\.app)/Contents/MacOS/[^/]+$", path)
    return match[1] if match else path


def entry_of(apps: tuple[tuple[str, bool | None], ...] | None, path: str) -> tuple[str, bool | None] | None:
    """The entry for a program or its app. Two that say different things: None for whether it is allowed."""
    found = [entry for entry in apps or () if entry[0].rstrip("/") in (path, subject(path))]
    if len({allowed for _, allowed in found}) > 1:
        return found[0][0], None
    return found[0] if found else None


def digest(path: str) -> str | None:
    """What --getappblocked says about a program now, for the look behind the prompt."""
    done = _run([_TOOL, "--getappblocked", path])
    return None if done is None else hashlib.sha256((done.stdout + done.stderr).encode("utf-8", "surrogateescape")).hexdigest()


# ---------------------------------------------------------------------------
# Neura's own port


def inspect(address: str, port: int, pid: int, *, local: bool = False) -> Report:
    """As ``windows_firewall.inspect``. The firewall of macOS decides by program, so the port only counts for the listener."""
    from ..wireguard import interface
    try:
        tunnel = (ipaddress.IPv4Interface(address) if local else interface(address)) if address else None
    except ValueError:
        tunnel = None
    if sys.platform != "darwin" or tunnel is None or not pid:
        return Report("off", "macOS firewall check not applicable.")
    try:
        return _evaluate(str(tunnel.ip), port, pid)
    except Exception as exc:
        return Report("unknown", f"macOS did not let Neura read its firewall ({type(exc).__name__}).", next="Check again.")


def _evaluate(ip: str, port: int, pid: int) -> Report:
    from ..tunnel import has_address
    if not has_address(ip):
        return Report("waiting", f"This Mac does not have the address {ip} now. Connect WireGuard.")
    rows = listeners()
    if rows is None:
        return Report("unknown", "macOS did not list the open ports.", next="Check again.")
    there = [row for row in rows if row[3] == port and row[2] in (ip, "0.0.0.0", "::")]
    if not any(row[0] == pid for row in there):
        if not there:
            return Report("waiting", f"Nothing of Neura listens on {ip}, port {port}, yet.")
        return Report("waiting", f"{there[0][1] or 'Another program'} (process {there[0][0]}) uses port {port} on {ip}.")
    return judge(read(), path_of(pid))


def judge(firewall: Firewall, path: str | None) -> Report:
    if firewall.on is False:
        return Report("off", "The macOS firewall is off, so it turns nobody away.")
    if firewall.on is None:
        return Report("unknown", "The macOS firewall did not say whether it is on.", next="Look in System Settings, Network, Firewall.")
    if firewall.block_all:
        return Report("blocked", "The macOS firewall blocks all incoming connections.",
                      next="Switch “Block all incoming connections” off in System Settings, Network, Firewall, Options.")
    if firewall.block_all is None:
        return Report("unknown", "The macOS firewall did not say whether it blocks all incoming connections.",
                      next="Look in System Settings, Network, Firewall, Options.")
    if path is None:
        return Report("unknown", "macOS did not say which program runs Neura.", next="Look in System Settings, Network, Firewall, Options.")
    name, entry = PurePosixPath(subject(path)).name.removesuffix(".app"), entry_of(firewall.apps, path)
    if entry is not None and entry[1] is None:
        return Report("unknown", f"The macOS firewall has an entry for {name}, which runs Neura, but Neura cannot tell what it does.", rule=name,
                      next="Look in System Settings, Network, Firewall, Options.")
    if entry is not None and entry[1]:
        return Report("ok", f"The macOS firewall lets incoming connections in for {name}, which runs Neura.", rule=name)
    if firewall.apps is None:
        return Report("unknown", "The macOS firewall did not list its programs.", next="Look in System Settings, Network, Firewall, Options.")
    if entry is not None:
        said = f"The macOS firewall blocks incoming connections for {name}, which runs Neura."
        return Report("blocked", said, _proposal(subject(path)), rule=name, next="Allow it. macOS asks for an administrator.")
    return Report("missing", f"The macOS firewall has no entry for {name}, which runs Neura. It may ask you once, or let it in by itself.",
                  _proposal(subject(path)), next="Allow it. macOS asks for an administrator.")


def _proposal(path: str) -> str:
    return (f"Let the macOS firewall accept incoming connections for:\n{path}\n\n"
            "The macOS firewall knows programs, not ports: this counts for every port of this program, and for everything else that runs "
            "in the same Python. Only agree if you trust every device in your networks.\n\n"
            "macOS asks for an administrator. To undo, remove the entry in System Settings > Network > Firewall > Options.")


def change(what: str, path: str, seen: str, live: Callable[[], bool] | None = None) -> str:
    """``allow``, ``block`` or ``forget`` the entry of one program, after macOS asked. done, cancelled, changed, failed, or late: nobody saw the end."""
    if (sys.platform != "darwin" or what not in ("allow", "block", "forget") or not path.startswith("/") or not path.isprintable()
            or not re.fullmatch("[0-9a-f]{64}", seen)):
        return "failed"
    if live is not None and not live():
        return "changed"
    done = _run([_OSASCRIPT, "-e", _CHANGE, what, path, seen, str(int(time.time()) + _CONSENT_SECONDS)], seconds=_CONSENT_SECONDS + 15)
    if done is None:
        return "late"
    if not done.returncode:
        managed = "cannot be modified from command line" in done.stdout
        return "failed" if managed else "done"
    number = re.search(r"\((-?\d+)\)\s*$", done.stderr)
    return {"-128": "cancelled", "10": "changed"}.get(number[1] if number else "", "failed")


def apply(report: Report, *, confirm: bool = False, live: Callable[[], bool] | None = None) -> Report:
    """As ``windows_firewall.apply``: what was shown has to be what is there, and the result is read back."""
    if sys.platform != "darwin" or confirm is not True or not report.proposal or report.state not in ("missing", "blocked"):
        return report
    path = report.proposal.split("\n")[1]
    if not _BUSY.acquire(blocking=False):
        return Report("waiting", "Another firewall update is in progress.")
    try:
        seen = digest(path)
        current = judge(read(), path)
        if current != report or seen is None:
            return Report("unknown", "The firewall settings changed. Nothing was changed.", next="Check again.")
        result = change("allow", path, seen, live)
        if result == "cancelled":
            return Report("unknown", "Administrator approval cancelled. No firewall change made.")
        if result == "changed":
            return Report("unknown", "The firewall settings changed. Nothing was changed.", next="Check again.")
        after = judge(read(), path)
        return after if after.state == "ok" else Report(
            "unknown", "Could not confirm the change. Look in System Settings, Network, Firewall, Options.")
    finally:
        _BUSY.release()
