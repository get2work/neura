"""Where the MCP tools of a ``qwen_agent`` run are called: on the computer whose Qwen asked for them.

Public API: Run, run_of, answering, host_of, replied, no_reply, skipped, add_routes, clear.

The agent loop registers the tools of its run here (``POST /v1/node_tools/run``) and asks after each reply where its calls belong
(``/calls``). Those of a paired device are run there, by their ids alone; those of an account here stay with the loop. Once a call
may have been taken it is never asked for again, on no computer: its outcome is reported as unknown, and the run ends.

Whose reply it was is known from where this computer sent the turn, never from what the reply says: a turn that goes to a device
makes the reply that device's (:func:`host_of`), until it is certain that nothing of it is used (:func:`no_reply`). A reply is of an
account here only when it came whole through :func:`answering` and no device had the turn. Of any other nothing runs.

A ``qwen_agent`` that registered nothing (it reads another nodes.json, is older, or its run was forgotten) runs every call by itself. It
is known by the id in the body of its requests, and no device gets one of those that offers tools (:class:`_Unknown`).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from typing import Any

from fastapi import FastAPI, Request

from ..errors import InvalidRequest, QwenError, TransportError
from ..identity import computer_name
from ..nodes import store, wire
from ..providers.errors import ProviderError
from . import eventlog

log = logging.getLogger("qwen_proxy.server")

MAX_RUNS = 256
_AT_ONCE = 4  # as many as mcp.agent runs, and as a device takes
_BODY = 2 * 1024 * 1024
_FORGET = 5.0  # seconds a device has to hear that a run is over
# What only this computer may say of where a tool ran (mcp.agent, Run.moved).
_OURS = re.compile(r"\[\s*ran\s+on\b|\btools\s+(?:now\s+)?r[au]n\s+on\b", re.I)


class _Turn:
    """One request of a run. ``device``: whose reply it gets, None: an account's of this computer. ``known``: that is certain."""

    def __init__(self, *, alone: bool) -> None:
        self.alone = alone  # no other request of the run was still open
        self.open = True
        self.known = False
        self.device: str | None = None
        self.calls: set[str] = set()  # the ids in the reply of ``device``


class Run:
    """One registered run. ``servers``: the MCP servers of the tools it offers."""

    def __init__(self, id: str, tools: tuple[wire.HostTool, ...]) -> None:
        self.id = id
        self.tools = tools
        self.servers = frozenset(tool.server for tool in tools)
        self.used = time.monotonic()
        self.names: dict[str, str] = {}  # the devices that were sent a turn
        self.turn: _Turn | None = None  # the latest request, until its calls were asked about
        self.asked: dict[str, str] = {}  # call id -> the device whose reply has it
        self.taken: set[str] = set()  # call ids: none is let run twice
        self.ran: dict[str, str | None] = {}  # call id -> where it ran or may have, None: here
        self.given: dict[str, str] = {}  # call id -> the device that took it and says it did not run it
        self.skips: dict[str, None] = {}
        self.at: tuple[str | None] | None = None  # where the model knows its tools to run; None: nothing was called yet
        self.sent: dict[str, str | None] = {}  # device -> ``earlier`` of the turn it was sent last
        self.told: dict[str, str | None] = {}  # device -> the ``earlier`` its chat began with

    def lacks(self, servers: Collection[str]) -> str | None:
        """Why a device that grants ``servers`` cannot take a turn of this run, for a person; None when it may be asked."""
        if missing := sorted(self.servers - set(servers)):
            return f'has no MCP server "{missing[0]}" that this computer may use'
        if len(self.tools) > wire.MAX_TOOLS:
            return f"takes at most {wire.MAX_TOOLS} tools, and this run offers {len(self.tools)}"
        odd = next((t.name for t in self.tools if not (wire._MCP.fullmatch(t.server) and wire._MCP.fullmatch(t.tool))), None)
        return None if odd is None else f"cannot be asked for {odd}: the name of the tool has other characters than A-Z, 0-9, _, . and -"

    def trouble(self, servers: Collection[str]) -> wire.NodeTools | None:
        """:meth:`lacks` as an error that gives the reason also where all accounts are named."""
        if (why := self.lacks(servers)) is None:
            return None
        exc = wire.NodeTools(why)
        exc.said = why
        return exc

    def name(self, device: str | None) -> str:
        return _here() if device is None else self.names.get(device, "the paired device")

    def moved(self, device: str | None) -> str | None:
        """A reply from ``device`` calls tools. What the model has to hear before one runs there: None unless they ran elsewhere until
        now. A device tells it by itself when its chat begins with other ``earlier`` results (``node_tools.ready``), but a chat
        that goes on there is told nothing, nor is one on this computer."""
        left, self.at = self.at, (device,)
        told = device is not None and self.sent.get(device) not in (None, self.told.get(device))
        if device is not None:
            self.told[device] = self.sent.get(device)
        if left is None or left == self.at or told:
            return None
        return (f"Error: not run yet. Tools now run on {self.name(device)}, no longer on {self.name(left[0])}. Its files, paths, "
                "repositories and running programs may differ from those behind the last results. Check that this call is still right "
                "there, then ask for it again.")


class _Unknown(Run):
    """A tool run that this request does not show to be registered here: whoever sent it may run a device's calls on its own computer."""

    def __init__(self) -> None:
        super().__init__("", ())

    def lacks(self, servers: Collection[str]) -> str:
        return ("is not used for this tool run, because Neura on this computer does not know the run and cannot tell where its "
                "tools belong")


_runs: dict[str, Run] = {}
_unknown: ContextVar[_Unknown | None] = ContextVar("unknown_tool_run", default=None)
_ending: set[asyncio.Task[None]] = set()


def _here() -> str:
    return computer_name() or "this computer"


def run_of(agent_id: str | None = None) -> Run | None:
    """The run that ``agent_id`` registered; without one, the run of the request that is served now. None: its client runs its
    own tools."""
    if agent_id is None:
        from ..providers import scope

        if (unknown := _unknown.get()) is not None:
            return unknown
        agent_id = scope._current.get().agent
    run = _runs.get(agent_id)
    if run is not None:
        run.used = time.monotonic()
    return run


@contextmanager
def _not_known() -> Iterator[None]:
    token = _unknown.set(_Unknown())
    try:
        yield
    finally:
        _unknown.reset(token)


async def answering(request: Request, body: dict[str, Any], respond: Callable[[Request, dict[str, Any]], Awaitable[Any]]) -> Any:
    """``respond(request, body)``, which is one request of a run when a registered one sent it. What is streamed goes on after
    this, so nobody knows here how it ends, and none of its calls is run."""
    from ..mcp.http import _direct
    from ..settings import get_settings

    agent = body.get("agent_id")
    run = _runs.get(agent) if isinstance(agent, str) else None
    if run is None or not _direct(request.scope, get_settings().port):
        # qwen_agent has always sent such an id, and in the body: a client with tools of its own can send another one, or the header.
        if run is not None or wire._hex(agent) and body.get("tools"):
            eventlog.hold(_not_known())  # a stream goes on after this
        return await respond(request, body)
    turn = run.turn = _Turn(alone=run.turn is None or not run.turn.open)
    streamed = False
    try:
        response = await respond(request, body)
        streamed = getattr(response, "body", None) is None
        turn.known = turn.alone and not streamed and response.status_code == 200
        return response
    finally:
        turn.open = streamed


def _open(run: Run) -> _Turn | None:
    """The request a device takes part in. Outside of one it makes the latest reply one that nobody knows."""
    if run.turn is not None and not run.turn.open:
        run.turn = None
    return run.turn


def host_of(run: Run, device: str, here: str) -> wire.HostTools:
    """What a turn of the run tells ``device``, which the person here knows as ``here``. From now on the reply is that device's."""
    if isinstance(run, _Unknown):  # both routes passed the device over before; nothing is sent after this
        exc = wire.NodeTools(run.lacks(()))
        exc.posted = False
        raise exc
    if (turn := _open(run)) is not None:
        turn.device, turn.calls = device, set()
    here = here if here != _here() else f"{here} (paired device)"
    run.names[device] = here
    earlier = dict.fromkeys(run.name(place) for place in run.ran.values() if place != device)
    run.sent[device] = ", ".join(earlier)[:200] or None
    return wire.HostTools(run.id, here, run.sent[device], run.tools)


def _found(run: Run | str) -> Run | None:
    return run if isinstance(run, Run) else _runs.get(run)


def replied(run: Run, device: str, calls: Sequence[str]) -> None:
    """The reply of ``device`` that is passed on asks for ``calls``, which are all it has of them, or some more. To be said before
    the client can see one. A TransportError when an id was there before in this run: it could stand for another call."""
    turn = _open(run)
    if len(set(calls)) != len(calls) or not run.taken.isdisjoint(calls) or not run.asked.keys().isdisjoint(calls):
        raise TransportError(f"{run.name(device)} used the id of an earlier tool call again, so nothing of its reply was run")
    run.asked.update(dict.fromkeys(calls, device))
    if turn is not None:
        if turn.device == device:
            turn.calls.update(calls)
        else:
            run.turn = None


def no_reply(run: Run, device: str) -> None:
    """Nothing that ``device`` sent for this request is passed on, so the next account it goes to answers it."""
    turn = _open(run)
    if turn is not None and turn.device == device:
        turn.device, turn.calls = None, set()


def skipped(run: Run | str, name: str, reason: str) -> None:
    """The device ``name`` was passed over; ``reason`` goes on after "<name> skipped: "."""
    line = f"{name} skipped: {_theirs(reason).rstrip('.')}"
    if (found := _found(run)) is not None and line not in found.skips:
        found.skips[line] = None
        log.info("tool run: %s", line)


def clear() -> None:
    _runs.clear()


# ---------------------------------------------------------------------------
# What the agent loop asks


def _need(ok: bool) -> None:
    if not ok:
        raise InvalidRequest("not a tool run as qwen_agent registers it")


def _text(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 1000


def _register(body: dict[str, Any]) -> dict[str, Any]:
    _need(body.keys() == {"run", "tools"} and wire._hex(body["run"]) and body["run"] not in _runs)
    rows = body["tools"]
    _need(isinstance(rows, list) and 0 < len(rows) <= 2048)
    for row in rows:
        _need(isinstance(row, dict) and row.keys() == set(wire.HostTool._fields) and all(map(_text, row.values()))
              and wire._hex(row["fp"], 64))
    tools = tuple(wire.HostTool(**row) for row in rows)
    _need(len({tool.name for tool in tools}) == len(tools))
    while len(_runs) >= MAX_RUNS:
        del _runs[min(_runs, key=lambda key: _runs[key].used)]
    _runs[body["run"]] = Run(body["run"], tools)
    return {"ok": True}


def _theirs(text: str) -> str:
    """A device's text for the model or the person, without what would pass for a word of this computer."""
    return _OURS.sub(lambda found: f"<{found[0].lstrip('[').strip()}>", text)


def _known(body: dict[str, Any]) -> Run:
    run = _runs.get(body["run"]) if isinstance(body.get("run"), str) else None
    if run is None:
        raise ProviderError("node_run", "This tool run is not known here any more.", 404)
    run.used = time.monotonic()
    return run


async def _calls(body: dict[str, Any]) -> dict[str, Any]:
    run, rows = _known(body), body.get("calls")
    _need(body.keys() == {"run", "calls"} and isinstance(rows, list) and 0 < len(rows) <= 1000)
    for row in rows:
        _need(isinstance(row, dict) and row.keys() == {"id", "same"} and _text(row["id"])
              and (row["same"] is None or _text(row["same"])))
    ids = [row["id"] for row in rows]
    turn, run.turn = run.turn, None  # a reply is asked about once
    if turn is None or not turn.known:
        raise ProviderError("node_run", "It is not known which computer this reply came from, so none of its calls was run.", 409)
    device = turn.device
    own = run.asked.keys().isdisjoint(ids) if device is None else turn.calls.issuperset(ids)
    if not own or len(set(ids)) != len(ids) or not run.taken.isdisjoint(ids):
        raise ProviderError("node_run", "These calls are not those of the reply, or repeat earlier ones, so none was run.", 409)
    run.taken.update(ids)  # before anything is sent: no second request can have one run
    refused = {}
    if notice := run.moved(device):
        log.info("tool run: the model is told that tools now run on %s", run.name(device))
        refused = dict.fromkeys(ids, "Error: not run yet, for the reason given with the first call of this reply.") | {ids[0]: notice}
        rows = []
    for row in rows:
        same = row["same"]
        before = run.ran.get(same, run.given.get(same, device))
        if before != device:
            what = (f"already ran on {run.name(before)}" if same in run.ran else
                    f"was already given to {run.name(before)}, which alone knows whether it ran")
            refused[row["id"]] = (f"Error: this exact call {what}, so it was not run on "
                                  f"{run.name(device)} too. Use its earlier result, or ask for something else.")
        else:
            run.ran[row["id"]] = device
    answer = {"host": None if device is None else run.name(device), "here": _here(),
              "told": notice is not None, "refused": refused, "given": [], "results": {}, "unknown": {}}
    if device is not None:
        await _run_there(run, device, [i for i in ids if i not in refused], answer)
        for call in refused:
            run.ran.pop(call, None)
    return {**answer, "moved": any(place is not None for place in run.ran.values())}


async def _run_there(run: Run, device: str, ids: list[str], answer: dict[str, Any]) -> None:
    slots, name = asyncio.Semaphore(_AT_ONCE), run.name(device)

    async def one(call: str) -> None:
        async with slots:
            if answer["unknown"]:
                answer["refused"][call] = f"Error: not run, because it is unknown what became of another call on {name}."
                return
            try:
                result = await _ask(run, device, call)
            except _NotRun as exc:
                log.info("tool run: %s did not run a call: %s", name, exc)
                if exc.given:
                    # Only its word. If it is not true, the same call must not run a second time on another computer.
                    run.given[call] = device
                    answer["given"].append(call)
                answer["refused"][call] = (f"Error: {name} {'says that it ' if exc.given else ''}did not run it: "
                                           f"{_theirs(str(exc)).rstrip('.')}.")
            except QwenError as exc:
                log.warning("tool run: it is unknown whether a call ran on %s: %s", name, exc.message)
                answer["unknown"][call] = _theirs(exc.message)
            except Exception as exc:
                log.warning("tool run: it is unknown whether a call ran on %s: %s", name, type(exc).__name__)
                answer["unknown"][call] = "the connection to the paired device failed"
            else:
                answer["results"][call] = {"text": _theirs(result.text), "error": result.error}

    await asyncio.gather(*map(one, ids))


class _NotRun(Exception):
    """The tool was not called: certainly, or with ``given`` as the device says that took the call."""

    def __init__(self, why: str, *, given: bool = False) -> None:
        super().__init__(why)
        self.given = given


async def _ask(run: Run, device: str, call: str) -> wire.ToolResult:
    """The result of one call. :class:`_NotRun`, or an error after which it may have run."""
    from ..nodes import client

    given = False
    for fresh in (False, True):
        await client.status(device, max_age=0 if fresh else None)
        status = client.known(device)
        if status is None or status.tools is None:
            if not fresh:
                continue
            raise _NotRun("its tools are not allowed for this computer any more", given=given)
        reader = wire.ToolReply(skew=client.skew(device))
        try:
            async with aclosing(client.stream(device, wire.tool_request(status.tools, run.id, call), reader)) as frames:
                async for frame in frames:
                    if isinstance(frame, wire.ToolResult):
                        return frame
                    if isinstance(frame, wire.Failed):
                        raise frame.error
            reader.end()
        except QwenError as exc:
            given = given or reader.accepted
            if reader.posted or exc.posted:
                raise
            # Only a refusal for want of the present revision is worth a second question: it took nothing.
            if fresh or not isinstance(exc, wire.NodeRevoked):
                raise _NotRun(exc.message, given=given) from None
    raise AssertionError


async def _over(run: Run) -> None:
    from ..nodes import client

    async def tell(device: str) -> None:
        try:
            await client.ask(device, wire.run_end_request(run.id), seconds=_FORGET)
        except Exception as exc:  # it forgets the run by itself
            log.debug("the end of a tool run was not told: %s", type(exc).__name__)

    await asyncio.gather(*map(tell, run.names))


async def _end(body: dict[str, Any]) -> dict[str, Any]:
    run = _known(body)
    _need(body.keys() == {"run"})
    del _runs[run.id]
    if run.names:
        task = asyncio.create_task(_over(run))
        _ending.add(task)
        task.add_done_callback(_ending.discard)
    return {"skipped": list(run.skips)}


def add_routes(app: FastAPI) -> None:
    """Only for a program on this computer: not over WireGuard, through a proxy or for a paired device."""
    async def body_of(request: Request) -> dict[str, Any]:
        from ..mcp.http import _direct
        from ..settings import get_settings
        from .dashboard import Forbidden
        from .pair_api import _body

        if not _direct(request.scope, get_settings().port):
            raise Forbidden("Tool runs are only for programs on this computer.")
        return await _body(request, _BODY)

    @app.post("/v1/node_tools/run")
    async def register(request: Request) -> dict[str, Any]:
        body = await body_of(request)
        if not (await asyncio.to_thread(store.config)).routes:
            raise ProviderError("not_main", "This computer sends no turns to other devices.", 409)
        return _register(body)

    @app.post("/v1/node_tools/calls")
    async def calls(request: Request) -> dict[str, Any]:
        from .pair_api import _while_connected

        return await _while_connected(request, _calls(await body_of(request)))

    @app.post("/v1/node_tools/end")
    async def end(request: Request) -> dict[str, Any]:
        return await _end(await body_of(request))
