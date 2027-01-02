"""The accounts of other computers as rows of GET /ui/api/accounts, of its usage estimate and of /health.

Public API: View, view, fill, health, estimates.

Where each one is comes from ``nodes.places``, what is known of it from its computer (``nodes.client``), which is asked for its status
and for nothing else. The page waits a moment for that answer, /health never does. No address, token or email is in a row.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import accounts
from ..accounts import BROWSER, CODE, DEFAULT, Accounts
from ..errors import ConfigError
from ..local import pair_store
from ..nodes import members, page, places
from ..nodes.places import Draft, Seat
from ..providers.errors import ProviderError

LOOK_SECONDS = 1.0  # a computer that sleeps must not hold up the page; what it says later is there at the next look
HEALTH_SECONDS = 30.0  # /health is read every few seconds, by more than the dashboard
DAMAGED = ("What is kept about the accounts of other computers cannot be read, so nothing is sent to them. Remove nodes.json and "
           "nodes-page.json from the local-pairing folder to begin again.")
_ASKING: set[asyncio.Future[Any]] = set()
_WAITS = ("opening", "waiting")


@dataclass(frozen=True)
class View:
    """``devices``: what each computer said (``client.status``). ``names``: of those that are paired, and ``pins``: their certificates."""

    draft: Draft
    devices: Mapping[str, Mapping[str, Any]]
    names: Mapping[str, str]
    links: tuple[page.Link, ...]
    pins: Mapping[str, str]


def _ask(device: str, max_age: float | None = None) -> asyncio.Future[Any]:
    from ..nodes import client

    asking = asyncio.ensure_future(client.status(device, max_age=max_age))
    _ASKING.add(asking)
    asking.add_done_callback(_ASKING.discard)
    return asking


async def _look(device: str) -> Mapping[str, Any]:
    from ..nodes import client

    asking = _ask(device)
    done, _ = await asyncio.wait({asking}, timeout=LOOK_SECONDS)
    return asking.result() if done else await client.status(device, max_age=math.inf)


async def view(known: Accounts) -> View:
    def read() -> tuple[Draft, list[dict[str, Any]], tuple[page.Link, ...]]:
        try:
            pairs = pair_store.read()["outbound"]
        except ProviderError:
            pairs = []
        return places.look(known), pairs, page.links()

    draft, pairs, links = await asyncio.to_thread(read)
    devices = list(dict.fromkeys(seat.device for seat in draft.seats.values()))
    return View(draft, dict(zip(devices, await asyncio.gather(*map(_look, devices)), strict=True)), {row["id"]: row["name"] for row in pairs}, links,
                {row["id"]: row["sha256"].lower() for row in pairs})


# ---------------------------------------------------------------------------
# One account


def _label(draft: Draft, seat: Seat, device: str, account: str) -> str:
    """Its name here, else that of its computer, with its own one behind it where that says too little."""
    if (given := draft.aliases.get(seat.id)) is not None:
        return given
    alone = sum((s.device, s.kind) == (seat.device, seat.kind) for s in draft.seats.values()) == 1
    said = device if alone or seat.account == DEFAULT else f"{device} · {account}"
    return f"{said} (Qwen Code)" if seat.kind == CODE else said


def _row_there(view: View, seat: Seat) -> Mapping[str, Any] | None:
    status = view.devices[seat.device].get("status") or {"accounts": []}
    return next((row for row in status["accounts"] if (row["kind"], row["id"]) == (seat.kind, seat.account)), None)


def _state(view: View, seat: Seat, name: str, row: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """And a sentence where the state alone does not say what is the matter."""
    state = view.devices[seat.device]["state"]
    if seat.device not in view.names and state != "error":
        return "unpaired", None
    if state == "online" and (row is None or not row["use"]):
        return "not_granted", None
    if state not in ("online", "offline", "not_granted", "unsupported", "unpaired"):
        return "offline", f"{name} did not answer as it should. Update Neura on both computers."
    if state != "online" or row is None:
        return state, None
    if seat.where and view.draft.group_of(seat.id) is None:
        return state, f"The group {seat.where} does not exist any more, so nothing is sent to it. Put it into another group."
    if row["enabled"] is None:
        return state, f"{name} cannot say what state this account is in now. Look at it there."
    return state, None if row["enabled"] else f"It is switched off on {name}."


def _asked(view: View, seat: Seat, state: str) -> page.Link | None:
    """The link that asks for an account which is not allowed any more: it is shown on the card of that account."""
    if state not in ("not_granted", "unpaired"):
        return None
    pin = view.pins.get(seat.device, "")
    return next((link for link in view.links if link.state != "missing" and page.belongs(link, seat.device, pin)), None)


def _name(view: View, seat: Seat) -> str:
    return view.names.get(seat.device) or view.draft.names.get(seat.device) or "Another computer"


def _actions(seat: Seat, state: str, row: Mapping[str, Any] | None) -> list[str]:
    found = ["toggle", "rename", "remove"]
    if state in ("not_granted", "unpaired"):
        found.append("ask_again")
    if state == "online" and row is not None and row["manage"] and seat.on and (seat.kind, seat.account) != (CODE, DEFAULT):
        found.append("signin")
        if row["signin"] is not None and row["signin"]["state"] in _WAITS:
            found.append("signin_cancel")
    return found


def _limits(seat: Seat, state: str, row: Mapping[str, Any]) -> list[dict[str, Any]]:
    from ..nodes import client
    from .accounts_api import _row

    found = [_row(limit["kind"], limit["model"], limit["since"], limit["until"]) for limit in row["limits"]]
    if seat.kind == BROWSER and state == "online":
        captcha = client.runtime(seat.device, seat.account).captcha  # a turn can have said so since
        if captcha.pending:
            found.append(_row("captcha", since=captcha.since))
    return found


def _account(view: View, seat: Seat, *, actions: bool) -> dict[str, Any]:
    from .accounts_api import _utc

    draft, device, row = view.draft, view.devices[seat.device], _row_there(view, seat)
    name = _name(view, seat)
    state, note = _state(view, seat, name, row)
    number, may = None, _actions(seat, state, row)
    if (link := _asked(view, seat, state)) is not None:
        note = link.note
        if link.state in _LINK_ACTIONS:
            state, number, may = link.state, link.number, _LINK_ACTIONS[link.state]
    signin = None if row is None or row["signin"] is None else {
        **row["signin"], "message": None, "since": None, "until": None, "url": None, "code": None}
    label = _label(draft, seat, name, draft.names.get(seat.id, seat.account) if row is None else row["label"])
    about: dict[str, Any] = {
        "id": seat.id, "label": label, "default": False, "enabled": seat.on, "group": draft.group_of(seat.id),
        "device": {"id": seat.device, "name": name, "state": state, "seen": _utc(device["seen"]), "number": number, "note": note},
        "actions": may if actions else [], "limits": [] if row is None else _limits(seat, state, row),
        "signin": signin, "deletable": False}
    signed_in = None if row is None else row["signed_in"]
    if seat.kind == CODE:
        return {**about, "logged_in": signed_in, "verified": None, "linked_browser": None,
                "weekly_left_pct": None if row is None else row["weekly_left_pct"]}
    return {**about, "running": row["running"] if row is not None and state == "online" else None, "signed_in": signed_in,
            "login_problem": None, "chats": 0, "models": [] if row is None else list(row["models"]),
            "estimate": [] if row is None else list(row["estimate"])}


_LINK_ACTIONS = {"waiting": ["cancel"], "confirm": ["confirm", "cancel"], "missing": ["remove"]}


def _link(link: page.Link, *, actions: bool) -> dict[str, Any]:
    """A computer that was asked, or what a linked one does not give."""
    about = {
        "id": link.id, "label": f"{link.name} (Qwen Code)" if link.kind == CODE else link.name, "default": False, "enabled": True, "group": None,
        "device": {"id": link.device or link.id, "name": link.name, "state": link.state, "seen": None, "number": link.number, "note": link.note},
        "actions": _LINK_ACTIONS.get(link.state, ["ask_again", "remove"]) if actions else [], "limits": [], "signin": None, "deletable": False}
    if link.kind == CODE:
        return {**about, "logged_in": None, "verified": None, "linked_browser": None, "weekly_left_pct": None}
    return {**about, "running": None, "signed_in": None, "login_problem": None, "chats": 0, "models": [], "estimate": []}


# ---------------------------------------------------------------------------
# The answers


def fill(body: dict[str, Any], view: View, *, actions: bool) -> dict[str, Any]:
    """``body`` of GET /ui/api/accounts with the accounts of other computers. ``actions`` False: for a caller who may only look."""
    draft = view.draft
    on_cards = {link.id for seat in draft.seats.values()
                if (link := _asked(view, seat, _state(view, seat, _name(view, seat), _row_there(view, seat))[0])) is not None}
    for kind in places.KINDS:
        line = [i for group in (*draft.known.groups, None) for i in draft.line(group.name if group else members.NO_GROUP, kind)]
        seats = sorted((seat for seat in draft.seats.values() if seat.kind == kind), key=lambda s: line.index(s.id) if s.id in line else math.inf)
        body[kind] += [_account(view, seat, actions=actions) for seat in seats]
        body[kind] += [_link(link, actions=actions) for link in view.links if link.kind == kind and link.id not in on_cards]
    for group in body["groups"]:
        group |= {kind: draft.line(group["name"], kind) for kind in places.KINDS}
    body["configured"] = body["configured"] or bool(draft.seats or view.links)
    if (loose := draft.loose()) is not None:
        body["loose"] = loose
    if not draft.usable:
        body["devices_error"] = DAMAGED
    return body


def _draft() -> Draft:
    """For the event loop."""
    try:
        known = accounts.load()
    except ConfigError:
        known = Accounts()
    return Draft(known, members._config(), page.current())


def _name_now(draft: Draft, seat: Seat) -> str:
    from ..nodes import client

    return draft.names.get(seat.device) or client.runtime(seat.device, DEFAULT).name


def health() -> dict[str, list[dict[str, Any]]]:
    """Rows for ``/health.accounts``. A computer that is used here is asked for its state now and then, in the background: else
    nobody here would hear of a captcha there."""
    from ..nodes import client

    draft = _draft()
    found: dict[str, list[dict[str, Any]]] = {BROWSER: [], CODE: []}
    for seat in draft.seats.values():
        row, name = client.row_of(seat.device, seat.kind, seat.account), _name_now(draft, seat)
        found[seat.kind].append({
            "id": seat.id, "label": _label(draft, seat, name, row.label if row is not None else draft.names.get(seat.id, seat.account)),
            "enabled": seat.on, "device": {"id": seat.device, "name": name},
            "captcha": {"pending": seat.kind == BROWSER and seat.on and client.runtime(seat.device, seat.account).captcha.pending}})
    with contextlib.suppress(RuntimeError):  # not on an event loop
        asyncio.get_running_loop()
        for device in dict.fromkeys(seat.device for seat in draft.seats.values() if seat.on and seat.where is not None):
            _ask(device, HEALTH_SECONDS)
    return found


def estimates() -> Iterable[dict[str, Any]]:
    """Rows as ``SendLog.estimates`` has them. Each computer counts what goes through it, also for others."""
    from ..nodes import client

    draft = _draft()
    for seat in draft.seats.values():
        row = client.row_of(seat.device, seat.kind, seat.account) if seat.kind == BROWSER else None
        for guess in row.estimate if row is not None else ():
            yield {"account": seat.id, "route": "web", "model": guess.model, "period_start": None, "sends": None, "prompt_tokens": None,
                   "limit": None, "used_pct": None if guess.used_pct is None else list(guess.used_pct), "at_least": guess.at_least,
                   "confidence": guess.confidence,
                   "reason": f"Counted on {_name_now(draft, seat)}, with what it sends for this computer."}


__all__ = ["View", "view", "fill", "health", "estimates"]
