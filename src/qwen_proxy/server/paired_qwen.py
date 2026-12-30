"""Explicit one-account grants on the private pairing listener, never the legacy peer."""

from __future__ import annotations

import asyncio
import hmac
import re
import secrets

from fastapi import FastAPI

from ..accounts import DEFAULT
from ..errors import InvalidRequest
from ..local import devices, pair_store, pairing, transport
from ..settings import get_settings
from . import eventlog, shared_web

_MAX_TEXT = 64 * 1024
MAX_BODY = 6 * _MAX_TEXT + 4096  # JSON escaping and message fields
_TURN_SECONDS = 150  # Leave room for preflight and transport within the dashboard's 180 s.
_REFRESH_SECONDS = 5


def _hex(value, size: int) -> bool:
    return isinstance(value, str) and len(value) == size and bool(re.fullmatch("[0-9a-f]+", value))


def _available() -> list[dict]:
    try:
        rows = shared_web.available()
        if all(pair_store.browser_id(row["id"]) and _hex(row["identity"], 64) and isinstance(row["label"], str)
               for row in rows) and len({row["id"] for row in rows}) == len(rows):
            return rows
    except Exception:
        pass
    return []  # Still allow revocation and use of another device.


def _stamp(app: FastAPI, row: dict) -> str:
    data = f"paired-qwen\0{row['id']}\0{row['identity']}".encode()
    return hmac.digest(app.state.ui.token.encode(), data, "sha256").hex()


def _revision(row: dict) -> str | None:
    return row["qwen"]["grant"] if "qwen" in row else row.get("qwen_revoked")


async def _share(app: FastAPI, body: dict) -> dict:
    account, stamp, expected = body["account"], body["stamp"], body["expected"]
    if (expected is not None and not _hex(expected, 32) or account is None and stamp is not None
            or account is not None and (not pair_store.browser_id(account) or not _hex(stamp, 64))):
        raise InvalidRequest("Invalid sharing fields.")

    def target(data):
        row = next((r for r in data["inbound"] if r["id"] == body["device"]), None)
        if row is None or _revision(row) != expected:
            raise devices.stale()
        return row

    def edit(data):
        row = target(data)
        if account is None:
            row.pop("qwen", None)
            # Never return to the initial revision: a pending grant could still expect it.
            row["qwen_revoked"] = secrets.token_hex(16)
        else:
            # Re-read inside the same locked edit as the revision comparison.
            match = next((r for r in _available() if r["id"] == account), None)
            if match is None or not hmac.compare_digest(stamp, _stamp(app, match)):
                raise devices.stale()
            row.pop("qwen_revoked", None)
            row["qwen"] = {"account": account, "identity": match["identity"], "grant": secrets.token_hex(16)}
        return {"ok": True}

    if account is not None:
        target(await asyncio.to_thread(pair_store.read))
        if not await _refresh(app) and account == DEFAULT:
            raise devices.stale()
    return await pairing._store(pair_store.mutate, edit)


def _turn(body: dict) -> None:
    messages = body["messages"]
    if (not _hex(body["grant"], 32) or body["model"] != shared_web.MODEL or not isinstance(messages, list)
            or not 1 <= len(messages) <= 32 or len(messages) % 2 != 1):
        raise InvalidRequest("Invalid paired chat.")
    total = 0
    for index, message in enumerate(messages):
        if (not isinstance(message, dict) or message.keys() != {"role", "content"}
                or message["role"] != ("assistant" if index % 2 else "user")):
            raise InvalidRequest("Expected alternating messages.")
        text = message["content"]
        if not isinstance(text, str) or not text.strip():
            raise InvalidRequest("Expected text.")
        total += len(text.encode())
        if total > _MAX_TEXT:
            raise InvalidRequest("Chat exceeds the text limit.")


def _check_text(app: FastAPI, text: str, token: str) -> None:
    private = (token, app.state.ui.token, app.state.providers.local.api_key)
    if any(key and key in text for key in private) or eventlog.mask(text) != text:
        raise devices.forbidden()


def _reply(app: FastAPI, text: str, token: str) -> dict:
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > _MAX_TEXT:
        raise devices._failed()
    _check_text(app, text, token)
    return {"text": text}


def _current(app: FastAPI, token: str) -> dict | None:
    if not get_settings().ui:
        raise devices.forbidden()
    # Account lookup may block; check for a concurrent revoke *after* it.
    accounts = _available()
    app.state.pairing.authorize(token)
    digest = pairing._digest(token)
    for row in pair_store.read()["inbound"]:
        if hmac.compare_digest(row["digest"], digest):
            share = row.get("qwen")
            if share and any(r["id"] == share["account"] and r["identity"] == share["identity"] for r in accounts):
                return share
            return None
    raise devices.forbidden()


async def peer(app: FastAPI, token: str, body: dict) -> dict:
    """Only after the dedicated TLS listener has authenticated this pair."""
    if body == {"qwen": "status"}:
        share = await asyncio.to_thread(_current, app, token)
        if (share and await shared_web.active(app, share["account"], share["identity"]) is True
                and await asyncio.to_thread(_current, app, token) == share):
            return {"grant": share["grant"], "model": shared_web.MODEL}
        return {"grant": None, "model": None}
    if body.keys() != {"qwen", "grant", "model", "messages"} or body["qwen"] != "chat":
        raise devices.forbidden()
    _turn(body)
    share = await asyncio.to_thread(_current, app, token)
    if not share or not hmac.compare_digest(share["grant"], body["grant"]):
        raise devices.forbidden()
    for message in body["messages"]:
        _check_text(app, message["content"], token)

    async def allowed() -> bool:
        try:
            return await asyncio.to_thread(_current, app, token) == share
        except Exception:
            return False

    turn = shared_web.answer(app, share["account"], share["identity"], body["messages"], allowed)
    text = await asyncio.wait_for(turn, _TURN_SECONDS)
    if not await allowed():
        raise devices.forbidden()
    result = _reply(app, text, token)
    if share["identity"] in text:
        raise devices.forbidden()
    return result


async def _probe(device: devices._Device) -> dict:
    async with devices._request(device, {"qwen": "status"}, timeout=3) as response:
        data = await transport._json(response, 1024, device.token)
        if data == {"grant": None, "model": None} or (data.keys() == {"grant", "model"}
                and _hex(data["grant"], 32) and data["model"] == shared_web.MODEL):
            return data
        raise devices._failed()


async def _outbound(device: devices._Device) -> dict:
    row = {"id": device.id, "name": device.name, "binding": device.public_binding()}
    try:
        return dict(row, online=True, **await _probe(device))
    except Exception:
        return dict(row, online=False, grant=None, model=None)


async def _refresh(app: FastAPI) -> bool:
    try:
        await asyncio.wait_for(shared_web.refresh(app), _REFRESH_SECONDS)
        return True
    except Exception:
        return False


async def _status(app: FastAPI) -> dict:
    has_hubs = bool((await asyncio.to_thread(pair_store.read))["inbound"])
    refreshed = not has_hubs or await _refresh(app)
    roster_error = False
    try:
        roster = await asyncio.to_thread(devices._roster)
    except Exception:
        roster_error = True
        roster = []
    outbound = await asyncio.gather(*(_outbound(d) for d in roster if d.paired))
    rows = await asyncio.to_thread(_available)
    accounts = [{"id": r["id"], "label": r["label"], "stamp": _stamp(app, r)}
                for r in rows if refreshed or r["id"] != DEFAULT]
    identities = {r["id"]: r["identity"] for r in rows}
    inbound = []
    for row in (await asyncio.to_thread(pair_store.read))["inbound"]:
        share = row.get("qwen", {})
        account = share.get("account")
        if account in identities and identities[account] != share["identity"]:
            account = None  # Never label a replacement login as already shared.
        inbound.append({"id": row["id"], "name": row["name"], "account": account,
                        "grant": share.get("grant"), "revision": _revision(row)})
    return {"accounts": accounts, "inbound": inbound, "outbound": outbound, "roster_error": roster_error}


async def _chat(app: FastAPI, body: dict) -> dict:
    _turn(body)
    turns, task = app.state.shared_turns, asyncio.current_task()
    if turns is None or eventlog.stopping():
        raise devices._failed(503)
    # Hub requests participate in restart and shutdown but use no local provider slot.
    log = eventlog.REQUESTS
    turns.add(task)
    log.running += 1
    try:
        device = await asyncio.to_thread(devices._select, body["device"])
        if not device.paired or body["binding"] != device.public_binding():
            raise devices.stale()
        for message in body["messages"]:
            _check_text(app, message["content"], device.token)
        # No prompt leaves before a live preflight and a second credential-sensitive roster read.
        expected = {"grant": body["grant"], "model": body["model"]}
        if await _probe(device) != expected or await asyncio.to_thread(devices._select, device.id) != device:
            raise devices.stale()
        if turns is not app.state.shared_turns or eventlog.stopping():
            raise devices._failed(503)
        payload = {"qwen": "chat", **expected, "messages": body["messages"]}
        async with devices._request(device, payload, timeout=_TURN_SECONDS + 15) as response:
            result = await transport._json(response, MAX_BODY, device.token)
            if result.keys() != {"text"}:
                raise devices._failed()
        if await asyncio.to_thread(devices._select, device.id) != device:
            raise devices.stale()
        return _reply(app, result["text"], device.token)
    finally:
        log.running -= 1
        turns.discard(task)


async def dashboard(app: FastAPI, action: str, body: dict | None) -> dict:
    if action == "status":
        return await _status(app)
    fields = {"account", "stamp", "expected"} if action == "share" else {"binding", "grant", "model", "messages"}
    if (not body or body.keys() != {"device", "confirm", *fields} or body["confirm"] is not True
            or not isinstance(body["device"], str) or not re.fullmatch("d-[0-9a-f]{32}", body["device"])):
        raise InvalidRequest("Invalid paired Qwen request.")
    if action == "share":
        return await _share(app, body)
    if not _hex(body["binding"], 64):
        raise InvalidRequest("Invalid device binding.")
    return await _chat(app, body)
