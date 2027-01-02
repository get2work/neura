"""The dashboard's routes of the ports and firewall manager (``ports``).

Public API: add_routes.

Only this computer's own dashboard, and only while the app's switch or ``config set`` has the manager on: it lists programs and can
change the firewall after the system asked for an administrator. Every change is first an offer that says what it does; an offer
counts once, for a few minutes. Nothing about a program or a rule goes into the log. In no list of what a paired device, a node or
``/mcp`` may ask for.
"""

from __future__ import annotations

import asyncio
import logging
import ntpath
import os
import posixpath
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, Request

from .. import restarting, windows_firewall
from ..errors import InvalidRequest, QwenError
from ..local import pair_network
from ..mcp.http import _loopback_ip
from ..ports import changes, doors, mac, neura, switch
from ..ports.changes import Change, Plan
from ..ports.neura import Use
from ..ports.report import Report
from ..settings import get_settings
from ..tunnel import TUNNEL
from ..wireguard import interface
from . import eventlog, link_api
from .captcha_view_api import NotHere
from .local_api import _direct_dashboard

__all__ = ["add_routes"]

log = logging.getLogger("qwen_proxy.server")

_PATH = "/ui/api/ports"
_OFFER_SECONDS = 300.0
_MAX_OFFERS = 20
_COMMAND = "neura config set NEURA_PORT_MANAGER on"
_ACTIONS = ("allow", "remove", "block", "unblock", "turn_off", "turn_on", "only_wireguard", "only_lan", "undo")
_LINKING = "Your other computers find and link to this one here."


class Off(QwenError):
    http_status = 403
    error_type = "invalid_request_error"
    code = "port_manager_off"


class Refused(QwenError):
    http_status = 409
    error_type = "invalid_request_error"

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _Offer:
    until: float
    plan: Plan | None
    report: Report | None  # Neura's own port on Windows: windows_firewall.apply has a check of its own


@dataclass
class _State:
    offers: dict[str, _Offer] = field(default_factory=dict)

    def add(self, plan: Plan | None, report: Report | None = None) -> str:
        now, key = time.monotonic(), secrets.token_hex(16)
        kept = [(one, offer) for one, offer in self.offers.items() if offer.until > now][-_MAX_OFFERS + 1:]
        self.offers = {**dict(kept), key: _Offer(now + _OFFER_SECONDS, plan, report)}
        return key

    def take(self, key: str) -> _Offer:
        offer = self.offers.pop(key, None)
        if offer is None or offer.until <= time.monotonic():
            raise Refused("offer_gone", "This offer is over. Look again and press the button once more.")
        return offer


def _off_message() -> str:
    return ("Switch on “Ports and firewall manager” in the Neura app on this computer." if restarting.APP.started and not restarting.APP.gone else
            f"To see ports and firewall here, run: {_COMMAND}")


def _port_of(url: str) -> int:
    """The port of a server on this computer; 0: it is elsewhere, or none."""
    try:
        parts = urlsplit(url)
        here = parts.hostname == "localhost" or _loopback_ip(parts.hostname or "")
        return (parts.port or (443 if parts.scheme == "https" else 80)) if here else 0
    except ValueError:
        return 0


def _uses(app: FastAPI) -> list[Use]:
    """The ports that Neura uses or wants now, from what runs rather than from what is saved."""
    settings = get_settings()
    host = "127.0.0.1" if settings.host == "localhost" else settings.host
    if _loopback_ip(host):
        found = [Use("dashboard", "Dashboard on this computer", "You and the programs of this computer use Neura here.", host, settings.port)]
    else:  # QWEN_HOST opens it to an ordinary network
        address = next(iter(pair_network.addresses()), "") if host in ("0.0.0.0", "::") else host
        says = "QWEN_HOST opens Neura to your local network here."
        found = [Use("dashboard", "Dashboard", says, address, settings.port, address + "/24", False) if address and ":" not in address else
                 Use("dashboard", "Dashboard", says, host, settings.port)]
    tunnel = None
    if settings.wireguard and TUNNEL.state != "off":
        tunnel = interface(settings.wireguard)
    if tunnel is not None:
        found.append(Use("wireguard", "Dashboard over WireGuard", "Your phone and your other devices open Neura here.", str(tunnel.ip), settings.port,
                         settings.wireguard))
    link = getattr(app.state, "link_port", None) or link_api.wanted(app)  # the second: another program has the port
    if link:
        address, port = link
        found.append(Use("linking", "Linking computers", _LINKING, address.partition("/")[0], port, address))
    pairing = app.state.pairing
    address, port = (pairing._address, pairing._port) if pairing is not None else ("", 0)
    if address and port:
        inside = tunnel is not None and address == str(tunnel.ip)
        found.append(Use("pairing", "Pairing devices", "Devices that you paired reach the models of this computer here.", address, port,
                         settings.wireguard if inside else address + "/24", inside))
    local = app.state.providers.local
    worker = getattr(local, "_worker", None)
    if port := _port_of(getattr(worker, "url", "") or (local.config.url if local.config.mode == "external" else "")):
        found.append(Use("engine", "Local models", "Neura talks to the program that runs your local models here.", "127.0.0.1", port, ours=False))
    if settings.mlx_mode == "external" and (port := _port_of(settings.mlx_url) if settings.mlx_url else settings.mlx_port):
        found.append(Use("assistant", "Local assistant", "Neura asks your local model for help with tool calls here.", "127.0.0.1", port, ours=False))
    if settings.browser:
        found.append(Use("browser", "Qwen's browser", "Neura works the Qwen page in its browser through this port.", "127.0.0.1", 9222, ours=False))
    if settings.freebuff:
        found.append(Use("freebuff", "Freebuff's browser", "Neura works the Freebuff page in its browser through this port.", "127.0.0.1",
                         settings.freebuff_port, ours=False))
    return found


def _change_row(change: Change, made: list[Change]) -> dict[str, Any]:
    try:
        note = "Waiting for your answer to the system's question." if change.open else doors.why_not_undo(change, made)
    except OSError:
        note = "The firewall cannot be read now."
    return {"id": change.id, "at": change.at, "action": change.action, "text": change.text, "note": note or None,
            "actions": [] if note else ["undo"]}


def _mark(change: Change | None) -> dict[str, str] | None:
    return change and {"id": change.id, "at": change.at, "text": change.text}


def _overview(uses: list[Use]) -> dict[str, Any]:
    notes = [mac.PF_NOTE] if sys.platform == "darwin" else []
    try:
        made = changes.load()
    except changes.NoRecord:
        made = []
        notes.append(changes.no_record())
    return {
        "platform": {"win32": "windows", "darwin": "mac"}.get(sys.platform, "other"),
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "firewall": neura.firewall(), "notes": notes,
        "ports": neura.rows(uses)[0], "changes": [_change_row(change, made) for change in reversed(made)],
        "rules": neura.own_rules(uses), "can_open_settings": sys.platform in ("win32", "darwin"),
    }


def _others(uses: list[Use]) -> dict[str, Any]:
    seen = _look(uses)
    path = posixpath if sys.platform == "darwin" else ntpath
    return {
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "programs": [{
            "program": one.name and doors._shown(one.name), "path": one.path and doors._shown(one.path, 1000),
            "folder": doors._shown(path.dirname(one.path), 1000) or None if one.path else None, "pids": one.pids,
            "service": ", ".join(map(doors._shown, one.services)) or None,
            "ports": [{"id": port.id, "address": port.address, "port": port.port, "open": port.open, "changed": _mark(port.changed),
                       "actions": list(port.actions), "why_not": port.why_not or None} for port in one.ports],
            "system": one.system, "level": one.level, "reason": one.reason,
        } for one in seen.programs],
        "rules": [{
            "id": one.id, "name": one.name, "program": one.program and doors._shown(one.program, 1000), "ports": doors._shown(one.ports),
            "protocol": one.protocol, "from": one.source, "networks": one.networks, "on": one.on, "system": one.system, "level": one.level,
            "reason": one.reason, "changed": _mark(one.changed), "actions": list(one.actions), "why_not": one.why_not or None,
        } for one in seen.entries],
        "notes": seen.notes, "can_open_settings": sys.platform in ("win32", "darwin"),
    }


def _about(uses: list[Use]) -> tuple[list[int], list[int], str]:
    wireguard = next((use.network for use in uses if use.network and use.wireguard), "")
    return [os.getpid()], [use.port for use in uses], wireguard


def _look(uses: list[Use]) -> doors.Doors:
    return doors.look(*_about(uses))


def _plan(action: str, identifier: str, uses: list[Use]) -> tuple[Plan | None, Report | None]:
    """What a button would do now, looked up afresh. Raises OSError."""
    if action == "allow":
        report = neura.rows([use for use in uses if use.id == identifier])[1].get(identifier)
        return (None, report) if report is None or sys.platform == "win32" else (neura.allow_plan(report), None)
    if action == "remove":
        return neura.remove_plan(identifier), None
    if action == "undo":
        change = next((one for one in changes.load() if one.id == identifier), None)
        _, ports, wireguard = _about(uses)
        return (None if change is None else doors.undo(change, ports, wireguard)), None
    return doors.plan(action, identifier, *_about(uses)), None


def _allow_words(report: Report, identifier: str) -> dict[str, Any]:
    scope = report.scope
    network = str(interface(scope.address).network)
    if identifier == "wireguard":
        warning = ("Every device in this network can then open and control the Neura dashboard. Allow it only if you trust them all. "
                   "Another program that runs in the same Python could use the rule too.")
    else:
        warning = ("Every device in this network can then reach this port. What it may do there is still up to Neura. Another program that runs "
                   "in the same Python could use the rule too.")
    return {"action": "allow", "title": f"Allow port {scope.port} for your WireGuard network?", "details": [
        ["Rule", scope.name], ["From", f"{network} (your WireGuard network)"], ["To", f"{scope.address.partition('/')[0]}, TCP port {scope.port}"],
        ["Network", f"{doors._shown(scope.alias)}, only while it is {scope.profile}"], ["Program", doors._shown(scope.program, 1000)]],
        "warning": warning, "strong": False, "undo": "You can remove the rule here at any time.", "button": "Allow"}


def _system_words() -> str:
    return ("macOS then asks for an administrator, for “osascript”." if sys.platform == "darwin" else
            "Windows then asks for an administrator, for “Windows PowerShell”.")


def _run(offer: _Offer, live: Callable[[], bool]) -> tuple[str, str]:
    if offer.plan is not None:
        return changes.perform(offer.plan, live)
    assert offer.report is not None
    after = windows_firewall.apply(offer.report, confirm=True, live=live)
    if after.state == "ok":
        return "done", "The firewall now lets your WireGuard network in."
    if "cancelled" in after.message:
        return "cancelled", "You did not agree. Nothing was changed."
    return ("changed" if "Nothing was changed" in after.message else "failed"), " ".join(filter(None, (after.message, after.next)))


def _open_settings() -> None:
    """Raises OSError."""
    if sys.platform == "win32":
        os.startfile("windowsdefender://network/")  # noqa: S606 - a fixed address
    else:
        # Before macOS 13 the same settings were a pane of System Preferences; `open` ends with 1 for an address it does not know.
        for address in ("x-apple.systempreferences:com.apple.Network-Settings.extension?Firewall",
                        "x-apple.systempreferences:com.apple.preference.security?Firewall"):
            if not subprocess.run(["/usr/bin/open", address], stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=10).returncode:
                return
        raise OSError("open")


def add_routes(app: FastAPI, router: APIRouter, writes: Sequence[Any]) -> None:
    from .dashboard import _body

    state = _State()

    def allowed(request: Request) -> None:
        if not _direct_dashboard(request):
            raise NotHere("Ports and firewall are only for the dashboard on this computer itself.")
        if not switch.follow(get_settings()):
            raise Off(_off_message())

    async def read(work: Callable[..., dict[str, Any]], *arguments: Any) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(work, *arguments)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("ports: the system could not be read (%s)", type(exc).__name__)
            raise Refused("not_readable", f"The system did not let Neura read its ports or its firewall ({type(exc).__name__}). Check again.") from None

    @router.get(_PATH + "/switch")
    async def shown(request: Request) -> dict[str, Any]:
        if not _direct_dashboard(request):
            return {"here": False, "on": False, "app": False, "message": None}
        on = switch.follow(get_settings())
        return {"here": True, "on": on, "app": restarting.APP.started and not restarting.APP.gone, "message": None if on else _off_message()}

    @router.get(_PATH)
    async def overview(request: Request) -> dict[str, Any]:
        allowed(request)
        return await read(_overview, _uses(request.app))

    @router.get(_PATH + "/others")
    async def others(request: Request) -> dict[str, Any]:
        allowed(request)
        return await read(_others, _uses(request.app))

    @router.post(_PATH + "/offer", dependencies=list(writes))
    async def offer(request: Request) -> dict[str, Any]:
        allowed(request)
        body = await _body(request)
        action, identifier = body.get("action"), body.get("id")
        if body.keys() != {"action", "id"} or action not in _ACTIONS or not isinstance(identifier, str) or len(identifier) > 64:
            raise InvalidRequest("Name one action and the id of the entry it is for.")
        uses = _uses(request.app)

        def words() -> dict[str, Any]:
            plan, report = _plan(action, identifier, uses)
            if plan is None and report is None:
                raise Refused("not_offered", "There is nothing to change there now. Look again.")
            about = _allow_words(report, identifier) if report is not None else {
                "action": action, "title": plan.title, "details": [list(pair) for pair in plan.details], "warning": plan.warning,
                "strong": plan.strong, "undo": plan.undo or None, "button": plan.button}
            return {"offer": state.add(plan, report), **about, "system": _system_words()}

        return await read(words)

    @router.post(_PATH + "/apply", dependencies=list(writes))
    async def apply(request: Request) -> dict[str, Any]:
        allowed(request)
        body = await _body(request)
        if body.keys() != {"offer", "confirm"} or body["confirm"] is not True or not isinstance(body["offer"], str):
            raise InvalidRequest("Send the offer that was shown, and confirm it.")
        if not changes.BUSY.acquire(blocking=False):
            raise Refused("busy", "Another change is waiting for your answer. Answer the system's question first.")

        def work() -> tuple[str, str]:
            # Released by who does it: the page may leave while the system still asks.
            try:
                return _run(offered, lambda: not eventlog.stopping() and switch.follow(get_settings()))
            except Exception as exc:
                log.warning("ports: a change failed (%s)", type(exc).__name__)
                return "failed", "It could not be confirmed. Check again, and look at the firewall settings."
            finally:
                changes.BUSY.release()

        try:
            offered = state.take(body["offer"])
            doing = asyncio.get_running_loop().run_in_executor(None, work)
        except BaseException:
            changes.BUSY.release()
            raise
        result, message = await asyncio.shield(doing)
        log.info("ports: one change of the firewall: %s", result)
        return {"result": result, "message": message, "ports": await read(_overview, _uses(request.app))}

    @router.post(_PATH + "/system-settings", dependencies=list(writes))
    async def system_settings(request: Request) -> dict[str, bool]:
        allowed(request)
        if await _body(request):
            raise InvalidRequest("This takes no fields.")
        if sys.platform in ("win32", "darwin"):
            try:
                await asyncio.to_thread(_open_settings)
                return {"opened": True}
            except (OSError, subprocess.SubprocessError):
                pass
        where = {"win32": "Windows Security, Firewall & network protection", "darwin": "System Settings, Network, Firewall"}.get(sys.platform)
        raise Refused("not_opened", f"It could not be opened. Look in {where}." if where else "Look in the settings of your Linux.")
