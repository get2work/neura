"""Review paired MCP descriptions. Only the receiving dashboard can add a local server."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import secrets
from pathlib import Path

from fastapi import Request

from ..errors import InvalidRequest
from ..local import devices, pair_store
from ..mcp import config, portable, sharing
from ..providers.errors import ProviderError
from ..settings import config_dir
from ..tools import _DIRECT_DECODER, _valid_strings
from . import eventlog, paired_mcp
from .dashboard import _entry_from_form

MAX_BODY = 128 * 1024
_FIELDS = {
    "preview": {"device", "server", "confirm"},
    "send": {"device", "server", "stamp", "confirm"},
    "dismiss": {"device", "id", "stamp", "confirm"},
    "accept": {"device", "id", "stamp", "confirm", "config"},
}
_FORM = {"name", "transport", "command", "args", "cwd", "url", "timeout", "env", "headers", "disabled"}


class CopyIssue(ProviderError):
    """Only fixed local explanations, never errors from storage, validated fields or the bridge."""


def _check(action: str, body: dict | None) -> None:
    if (not body or body.keys() != _FIELDS[action] or body["confirm"] is not True
            or not isinstance(body["device"], str) or not re.fullmatch(r"d-[0-9a-f]{32}", body["device"])
            or "server" in body and not paired_mcp._server(body["server"])
            or "id" in body and not paired_mcp._revision(body["id"])
            or "stamp" in body and (not isinstance(body["stamp"], str) or not re.fullmatch(r"[0-9a-f]{64}", body["stamp"]))):
        raise InvalidRequest("Invalid MCP copy request.")


def _values(fields: dict) -> bool:
    return isinstance(fields, dict) and all(
        isinstance(v, str) and v.strip() not in ("", "...") and not config.is_mask(v.strip()) for v in fields.values())


def _local(form: dict) -> config.ServerEntry:
    if (not isinstance(form, dict) or form.keys() != _FORM or not isinstance(form["args"], list)
            or type(form["timeout"]) not in (float, int) or not _values(form["env"]) or not _values(form["headers"])):
        raise InvalidRequest("Invalid local MCP configuration.")
    # This is an add, never a merge with the offer or a previous local entry.
    fields = form.copy()
    cwd = fields.pop("cwd")
    try:
        entry = _entry_from_form(fields, None)
    except ValueError:
        raise InvalidRequest("Invalid MCP target.") from None
    if (not paired_mcp._server(entry.name) or sharing._recursive(entry.name)
            or cwd is not None and (not isinstance(cwd, str) or not cwd.strip() or entry.transport != "stdio")
            or entry.transport != "stdio" and (form["command"] is not None or entry.env)
            or entry.transport == "stdio" and form["url"] is not None
            or any("\x00" in text for text in (entry.command or "", *entry.args, cwd or "", entry.url or ""))
            or any("\r" in v or "\n" in v for v in entry.headers.values())):
        raise InvalidRequest("Invalid local MCP configuration.")
    entry.cwd = cwd
    return entry


def _available(path: Path, name: str, *, taken: bool = False) -> dict:
    try:
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            return {"mcpServers": {}}
        doc = _DIRECT_DECODER.decode(text)
        if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers"), dict) or not _valid_strings(doc):
            raise ValueError
    except FileNotFoundError:
        return {"mcpServers": {}}
    except (ValueError, RecursionError):
        message = "Check the local MCP configuration for invalid JSON or duplicate keys."
        if taken:
            message += " Ask the sender to share again."
        raise CopyIssue("mcp_copy_destination", message, 409) from None
    if name in doc["mcpServers"]:
        message = ("That name was just added. Ask the sender to share again and choose another name." if taken else
                   "That name is already in use. Choose another name or dismiss this copy.")
        raise CopyIssue("mcp_exists", message, 409)
    return doc


def _pairs() -> dict:
    data = pair_store.read()
    return {row["id"]: (side, row) for side in ("inbound", "outbound") for row in data[side]}


def _export(server: str) -> dict:
    try:
        entry = portable.validate(portable.export(server))
    except ValueError:
        raise CopyIssue("mcp_copy_unsafe", "Check for private values or unsupported server options.", 409) from None
    if entry["name"] != server:
        raise devices.stale()
    return entry


class Copies:
    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._review = asyncio.Lock()

    def _stamp(self, pair: tuple, entry: dict, offer: str | None = None) -> str:
        # One review stamp covers both decisions about an offer, never an outgoing send.
        local = [str(config_dir()), str(config.config_path().absolute())]
        data = ["review" if offer else "send", local, pair, offer, entry]
        raw = json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))
        return hmac.digest(self._key, raw.encode(), "sha256").hex()

    def _verify(self, state, body: dict, entry: dict) -> None:
        pair = _pairs().get(body["device"])
        if (state.shared_turns is None or eventlog.stopping() or not pair
                or not hmac.compare_digest(body["stamp"], self._stamp(pair, entry, body.get("id")))):
            raise devices.stale()

    async def _pending(self, transfers, *, unavailable: list[str] | None = None) -> list[dict]:
        rows = await transfers.pending(unavailable=unavailable)
        if not rows:
            return []
        pairs = await asyncio.to_thread(_pairs)
        result = []
        for row in rows:
            device, offer = row["device"], row["id"]
            pair = pairs.get(device)
            if not pair or pair[1]["name"] != row["name"] or not paired_mcp._revision(offer):
                continue
            try:
                entry = portable.validate(row["entry"])
            except ValueError:
                continue
            result.append({"device": device, "name": pair[1]["name"], "id": offer,
                           "entry": entry, "stamp": self._stamp(pair, entry, offer)})
        return result

    async def dashboard(self, request: Request, action: str, body: dict | None) -> dict:
        state = request.app.state
        with paired_mcp.turn(state):
            transfers = state.tool_bridge.transfers
            if action == "status":
                unavailable = []
                rows = await self._pending(transfers, unavailable=unavailable)
                if unavailable:
                    return {"pending": rows, "unavailable": unavailable}
                return {"pending": rows}
            _check(action, body)
            device = body["device"]
            if action in ("preview", "send"):
                entry = await asyncio.to_thread(_export, body["server"])
                if action == "preview":
                    pair = (await asyncio.to_thread(_pairs)).get(device)
                    if not pair:
                        raise devices.stale()
                    return {"entry": entry, "stamp": self._stamp(pair, entry)}
                self._verify(state, body, entry)
                offer = await transfers.send(device, entry)
                self._verify(state, body, entry)
                if not paired_mcp._revision(offer):
                    raise devices._failed()
                return {"ok": True, "id": offer}

            local = _local(body["config"]) if action == "accept" else None
            async with self._review:
                rows = [r for r in await self._pending(transfers) if r["device"] == device and r["id"] == body["id"]]
                if len(rows) != 1:
                    raise devices.stale()
                entry = rows[0]["entry"]
                self._verify(state, body, entry)
                if local:
                    if (local.transport != entry["transport"] or local.env.keys() != set(entry["env_keys"])
                            or local.headers.keys() != set(entry["header_keys"])):
                        raise InvalidRequest("Check the local transport and missing credentials.")
                    _available(config.config_path(), local.name)
                await transfers.take(device, body["id"], entry)
                self._verify(state, body, entry)
                if not local:
                    return {"ok": True}
                # Recheck after take and write that exact document, without a permissive reread or another await.
                path = config.config_path()
                doc = _available(path, local.name, taken=True)
                config.validate(local)
                doc["mcpServers"][local.name] = config._entry_json(local, None)
                config._write_doc(path, doc)
                return {"ok": True, "name": local.name}
