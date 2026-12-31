"""Dashboard consent and local-only runs for explicitly shared MCP tools."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Request

from ..errors import InvalidRequest
from ..local import devices, pair_store
from ..mcp import peer_tools, sharing
from ..mcp.config import _NAME_RE
from ..mcp.server import ToolError
from ..providers.errors import ProviderError
from ..settings import get_settings
from . import eventlog

MAX_BODY = 512 * 1024
_FIELDS = {
    "preview": {"server", "confirm"},
    "share": {"device", "expected", "tools", "confirm"},
    "run": {"device", "revision", "servers", "model", "task", "confirm"},
}
_ACTIVITY = ("at", "device", "name", "server", "tool", "direction", "status", "duration_ms")


@contextmanager
def turn(state, *, agent: bool = False) -> Iterator[None]:
    turns, task = state.shared_turns, asyncio.current_task()
    if turns is None or eventlog.stopping():
        raise ToolError("Paired tools unavailable during shutdown.")
    log = eventlog.REQUESTS
    local = state.providers.local if agent else None
    turns.add(task)
    log.running += 1
    if local is not None:
        # Prevent model changes between steps without occupying an inference slot.
        local._checking += 1
    try:
        yield
    finally:
        if local is not None:
            local._checking -= 1
        log.running -= 1
        turns.discard(task)


def ready_model(local) -> str | None:
    try:
        config, _, _ = local.target()
    except ProviderError:
        return None
    if (config.mode == "managed" and config.tools is True and local.state == "ready"
            and not local.queued and local.active < config.concurrency and not eventlog.stopping()):
        return config.model_id
    return None


def _row(row: dict, field: str) -> dict:
    tools = []
    for item in row["tools"]:
        tool = {"server": item["server"], "tool": item["tool"]}
        if field == "direction" and item.get("inactive") is True:
            tool["inactive"] = True
        tools.append(tool)
    return {"id": row["id"], "name": row["name"], field: row[field], "revision": row["revision"], "tools": tools}


def _server(value) -> bool:
    return pair_store.mcp_name(value) and bool(_NAME_RE.fullmatch(value))


def _revision(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{32}", value))


def _tools(rows, expected: str | None) -> bool:
    if not isinstance(rows, list) or len(rows) > pair_store.MAX_MCP_TOOLS:
        return False
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() not in ({"server", "tool"}, {"server", "tool", "stamp"})
                or not _server(row["server"]) or not pair_store.mcp_name(row["tool"])
                or "stamp" not in row and expected is None
                or "stamp" in row and (not isinstance(row["stamp"], str) or not re.fullmatch(r"[0-9a-f]{64}", row["stamp"]))):
            return False
        seen.add((row["server"], row["tool"]))
    return len(rows) == len(seen)


def _api(request: Request) -> str:
    # _direct_dashboard checked the socket. Never use Host, the advertised URL or a peer address.
    host, port = request.scope["server"]
    if host == "localhost":
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    if type(port) is not int or not 1 <= port <= 65535 or port != get_settings().port:
        raise devices.stale()
    return f"http://{host}:{port}/v1"


async def _run(request: Request, body: dict) -> dict:
    state = request.app.state
    bridge, local = state.tool_bridge, state.providers.local
    device, revision, servers = body["device"], body["revision"], body["servers"]
    task, model = body["task"], body["model"]
    if (not _revision(revision) or not isinstance(servers, list) or not 1 <= len(servers) <= pair_store.MAX_MCP_TOOLS
            or not all(_server(name) for name in servers) or len(set(servers)) != len(servers)
            or not isinstance(model, str) or not model.strip() or not isinstance(task, str) or not task.strip()
            or len(task.encode()) > 16 * 1024):
        raise InvalidRequest("Invalid paired tool task.")
    if model != ready_model(local):
        raise devices.stale()
    sources = [row for row in await bridge.sources() if row["id"] == device]
    if (len(sources) != 1 or sources[0]["online"] is not True or sources[0]["revision"] != revision
            or not set(servers) <= {tool["server"] for tool in sources[0]["tools"]}
            or eventlog.stopping() or state.shared_turns is None or model != ready_model(local)):
        raise devices.stale()
    keys = [f"paired:{device}:{revision}:{name}" for name in servers]
    result = await peer_tools.run(bridge, api=_api(request), model=model, task=task, servers=keys, max_steps=10)
    if (not isinstance(result["answer"], str) or not isinstance(result["calls"], list)
            or not all(isinstance(call, str) for call in result["calls"])):
        raise devices._failed()
    return {"answer": result["answer"], "calls": result["calls"]}


async def dashboard(request: Request, action: str, body: dict | None) -> dict:
    state = request.app.state
    bridge = state.tool_bridge
    if action == "status":
        grants = await asyncio.to_thread(sharing.grants, status=True)
        return {"peers": [_row(row, "direction") for row in grants.values()],
                "sources": [_row(row, "online") for row in await bridge.sources()],
                "activity": [{key: item[key] for key in _ACTIVITY} for item in bridge.activity()],
                "model": ready_model(state.providers.local)}
    if (not body or body.keys() != _FIELDS[action] or body["confirm"] is not True
            or action == "preview" and not _server(body["server"])
            or action != "preview" and (not isinstance(body["device"], str)
                                        or not re.fullmatch(r"d-[0-9a-f]{32}", body["device"]))):
        raise InvalidRequest("Invalid paired tools request.")
    with turn(state, agent=action == "run"):
        if action == "share":
            expected = body["expected"]
            if (expected is not None and not _revision(expected)) or not _tools(body["tools"], expected):
                raise InvalidRequest("Invalid paired tools grant.")
            await sharing.save(body["device"], expected, body["tools"])
            bridge.changed()
            return {"ok": True}
        if action == "preview":
            result = await sharing.preview(body["server"])
            if result["server"] != body["server"]:
                raise devices.stale()
            preview = {"server": body["server"], "tools": [
                {key: tool[key] for key in ("tool", "description", "stamp")} for tool in result["tools"]]}
            skipped = result.get("skipped")
            if type(skipped) is int and skipped > 0:
                preview["skipped"] = skipped
            return preview
        return await _run(request, body)
