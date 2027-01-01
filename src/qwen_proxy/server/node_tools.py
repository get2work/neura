"""MCP tools of this computer for the turns that a paired main sends here: a call runs where the reply that asks for it came from.

Public API: MAX_RUNS, MAX_CALLS, IDLE, ready, emitted, run, end, revoked, close.

The main sends the id of a call and nothing else. Only a call that a turn on this computer made in that run is run, each once, and
only while its server is granted to the pair and the tool is set to Always allow here: nobody is asked, so what needs approval is
refused at once. Whatever goes wrong once a tool was called ends as "may have run".
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from ..contracts import ToolCall
from ..errors import AccountDisabled, TransportError
from ..mcp import config, sharing
from ..mcp.agent import truncate
from ..mcp.manager import McpManager, ToolInfo
from ..nodes import store, wire
from . import eventlog

if TYPE_CHECKING:
    from .node_peer import Call, Peer

log = logging.getLogger("qwen_proxy.server")

MAX_RUNS = 4  # open for one pair
MAX_CALLS = 4  # at once for one pair
IDLE = 600.0
LOOK = 2.0  # seconds: a server that is switched off in mcp.json, or a pairing another program removed, is told to nobody
_LONGEST = 600.0  # seconds for one call, whatever the server's own timeout is
_START = 20.0  # the main waits 40 s for the first byte
_NEVER_RAN = (-32601, -32602)  # JSON-RPC: no such method, invalid params


@dataclass
class _Made:
    """A call that a turn on this computer made, with the account whose grant it runs under."""

    tool: wire.HostTool
    arguments: dict[str, Any] = field(repr=False)
    kind: str
    account: str


@dataclass
class _Run:
    pair: str
    id: str
    servers: frozenset[str]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    manager: McpManager | None = None
    grants: dict[str, store.GrantedAccount] = field(default_factory=dict)
    calls: dict[str, _Made] = field(default_factory=dict)
    taken: set[str] = field(default_factory=set)
    turn: asyncio.Task[Any] | None = None
    active: int = 0
    used: float = field(default_factory=time.monotonic)
    closed: bool = False
    watch: asyncio.Task[None] | None = None


_runs: dict[tuple[str, str], _Run] = {}
_slots: dict[str, asyncio.Semaphore] = {}
_closing: set[asyncio.Task[None]] = set()


async def ready(call: Call, host: wire.HostTools) -> str | None:
    """Make sure, before the turn goes to Qwen, that every tool it offers runs here as it is offered. Returns what a new chat is
    told when the conversation has results from another computer. NodeTools says which tool does not and why."""
    servers = frozenset(tool.server for tool in host.tools)
    pair, key = call.peer.pair, (call.peer.pair, host.run)
    grants = {}
    for server in sorted(servers):
        try:
            grants[server] = await call.grant("tools", call.found.kind, call.found.id, server=server)
        except wire.NodeRevoked:
            raise wire.NodeTools(f'has no MCP server "{server}" that this computer may use') from None
    run = _runs.get(key)
    if run is None:
        if sum(open_pair == pair for open_pair, _ in _runs) >= MAX_RUNS:
            raise wire.NodeBusy("has as many tool runs open as it may")
        run = _runs[key] = _Run(pair, host.run, servers)
    run.turn = asyncio.current_task()
    try:
        async with run.lock:
            if run.servers != servers:
                raise wire.NodeTools("was asked for other tools in the same run")
            if run.manager is None:
                await _start(run, call)
            run.grants.update(grants)
            allowed = await asyncio.to_thread(_entries, servers)
            _still_open(run)
            for tool in host.tools:
                _info(run, tool, allowed)
    except BaseException:
        await _close(run)
        raise
    run.used = time.monotonic()
    if host.earlier is None:
        return None
    return (f"Tools now run on {host.here}. Its files, paths, repositories and running programs may differ from those on "
            f"{host.earlier}, where earlier results came from; check before changing anything.")


def emitted(call: Call, host: wire.HostTools, calls: Sequence[ToolCall]) -> None:
    """Keep the calls of this turn's reply, before the main learns their ids. A run that was closed meanwhile keeps none."""
    run = _runs.get((call.peer.pair, host.run))
    if run is None:
        return
    offered = {tool.name: tool for tool in host.tools}
    for made in calls:
        if made.name in offered and made.id not in run.taken:
            run.calls.setdefault(made.id, _Made(offered[made.name], deepcopy(made.arguments), call.found.kind, call.found.id))
    run.used = time.monotonic()


async def run(call: Call, asked: wire.ToolRequest) -> None:
    """Run one call and send its result. An error before ``Running`` says that it did not run."""
    from .node_peer import _private

    found = _runs.get((call.peer.pair, asked.run))
    made = found.calls.get(asked.call) if found is not None else None
    if found is None or made is None:
        if found is not None and asked.call in found.taken:
            await _again(call)
        raise wire.NodeTools("no turn on this device asked for this call, so it was not run")
    # A main that does not know the present grant may ask again with it, so nothing is taken yet.
    await call.grant("tools", made.kind, made.account, asked.grant, server=made.tool.server)
    if found.calls.pop(asked.call, None) is None:
        await _again(call)
    found.taken.add(asked.call)
    found.active += 1
    try:
        async with _slots.setdefault(call.peer.pair, asyncio.Semaphore(MAX_CALLS)):
            info = _info(found, made.tool, await asyncio.to_thread(_entries, found.servers))
            await call.still()
            _still_open(found)
            await call.send(wire.Running())
            text = await _call(found, info, made)
        private = (*_private(call.peer.app, call.peer.token), found.grants[made.tool.server].identity)
        text = await asyncio.to_thread(_clean, text, private)
        await call.send(wire.ToolResult(text, text.startswith("Error: ")))
    finally:
        found.active -= 1
        found.used = time.monotonic()


async def end(peer: Peer, run: str) -> None:
    """The main is done with the run."""
    if (found := _runs.get((peer.pair, run))) is not None:
        await _close(found)


async def revoked(pair: str) -> None:
    """Close each run of the pair that holds something which is not granted any more."""
    for run in [run for (owner, _), run in list(_runs.items()) if owner == pair]:
        if not await asyncio.to_thread(_granted, list(run.grants.values())):
            await _close(run)


async def close() -> None:
    """Neura stops."""
    await asyncio.gather(*(_close(run) for run in list(_runs.values())))
    await asyncio.gather(*_closing)
    _slots.clear()


async def _again(call: Call) -> None:
    # Its first run may have gone through, and what comes after Running is never taken for "did not run".
    await call.send(wire.Running())
    raise TransportError("this call was taken before, and it is not run a second time")


def _granted(grants: list[store.GrantedAccount]) -> bool:
    try:
        for grant in grants:
            store.still(grant)
    except AccountDisabled:
        return False
    return True


def _still_open(run: _Run) -> None:
    if run.closed:
        raise wire.NodeRevoked("the tools are not granted to this device any more")


def _entries(servers: frozenset[str]) -> dict[str, config.ServerEntry]:
    return {entry.name: entry for entry in config.load_servers(config.config_path(), errors=[]) if entry.name in servers}


async def _start(run: _Run, call: Call) -> None:
    entries = await asyncio.to_thread(_entries, run.servers)
    # What was read is what was granted: a grant is for what the server runs.
    await call.still()
    _still_open(run)  # closed before it had a manager: nobody would close this one
    run.manager = McpManager([replace(entry, timeout=min(entry.timeout, _LONGEST)) for entry in entries.values()],
                             log_path=config.log_path_for(config.config_path()), connect_timeout=_START)
    run.watch = asyncio.create_task(_watch(run))
    await run.manager.start()


def _info(run: _Run, tool: wire.HostTool, entries: dict[str, config.ServerEntry]) -> ToolInfo:
    """The tool of this computer that is the same as ``tool``, when it may run without asking."""
    assert run.manager is not None
    if not run.manager.report().get(tool.server, "").startswith("ready"):
        raise wire.NodeTools(f'cannot start the MCP server "{tool.server}"')
    found = next((i for i in run.manager.tools(include_blocked=True) if (i.server, i.tool) == (tool.server, tool.tool)), None)
    if found is None:
        raise wire.NodeTools(f"has no tool {tool.name}")
    if sharing._recursive(tool.tool) or sharing._recursive(tool.server):
        raise wire.NodeTools(f"{tool.name} is Neura itself, which is not run for another computer")
    if wire.tool_fingerprint(found.server, found.tool, found.schema) != tool.fp:
        raise wire.NodeTools(f"{tool.name} has another input schema there")
    # As the file has it now: the manager still knows what was allowed when it started.
    entry, names = entries.get(tool.server), {found.tool, found.name}
    if (entry is None or entry.disabled or names.isdisjoint(entry.auto_approve)
            or entry.allowed_tools is not None and names.isdisjoint(entry.allowed_tools)):
        raise wire.NodeTools(f"{tool.name} needs approval there")
    return found


async def _call(run: _Run, info: ToolInfo, made: _Made) -> str:
    assert run.manager is not None
    name = made.tool.name
    try:
        return await run.manager.call(info.name, made.arguments)
    except TimeoutError:
        raise TransportError(f"{name} did not finish in time, and it may have run") from None
    except Exception as exc:
        if getattr(getattr(exc, "error", None), "code", None) in _NEVER_RAN:
            return f"Error: {exc}"
        log.warning("%s for a paired device: %s", name, type(exc).__name__)
        raise TransportError(f"the MCP server of {name} was lost, and the tool may have run") from None


def _clean(text: str, private: tuple[str, ...]) -> str:
    text = text.encode("utf-8", "replace").decode()
    if any(secret in text for secret in private):
        return "Error: the tool ran, but its result holds a key of Neura and is not sent"
    text = eventlog.mask(text)
    # The note that it was cut counts too.
    return text if len(text) <= wire.MAX_RESULT else truncate(text, wire.MAX_RESULT - 100)


async def _watch(run: _Run) -> None:
    while True:
        busy = run.active or run.turn is not None and not run.turn.done()
        left = IDLE if busy else run.used + IDLE - time.monotonic()
        if left <= 0 or not await asyncio.to_thread(_granted, list(run.grants.values())):
            break
        await asyncio.sleep(min(left, LOOK))
    run.watch = None  # it must not cancel itself
    await _close(run)


async def _close(run: _Run) -> None:
    if not run.closed:
        run.closed = True
        if _runs.get((run.pair, run.id)) is run:
            del _runs[run.pair, run.id]
        if run.watch is not None:
            run.watch.cancel()
        if run.manager is not None:
            # A task of its own: whoever closes it may be cancelled, and then its programs would stay.
            task = asyncio.create_task(run.manager.close())
            _closing.add(task)
            task.add_done_callback(_closing.discard)
            await asyncio.shield(task)
