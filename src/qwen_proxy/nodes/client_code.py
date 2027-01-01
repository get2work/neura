"""A Qwen Code account of a paired device, as ``server.code_moving`` sees an account of this computer.

Public API: runtime_of, RemoteCodeRuntime, RemoteCodeRoute, clear.

:meth:`RemoteCodeRoute.attempt` stands for ``CodeRoute.attempt``, but the device runs the turn (``server.node_code``) with its own
login, and says what is the matter with the account. The difference is what a failure means. One before the turn went out
(``posted`` False), or a limit, lets it go on elsewhere. After any other the device's Qwen may have the turn: that is a
TransportError, which is raised also for an automatic turn, so that neither another account nor the web chat gets it again. A
complete reply with nothing in it goes on as one of an account here does.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any

from .. import timing
from ..account_runtime import NoWeb
from ..accounts import CODE
from ..code.backend import (
    CodeQuotaExhausted, CodeRateLimited, CodeUnavailable, _event_error, _events, _payload, _replace_data, drop_reasoning,
)
from ..code.router import (
    PREFIX, SSE_HEADERS, UNKNOWN_RESET, CodeRoute, CodeState, Instruction, Route, Unserved, WebStream, _DONE, _empty_reason,
    _heartbeat, _json_response, _kind, _Sent, _streaming, _Watch, _while_connected, note_route, wanted,
)
from ..contracts import DEFAULT_MODEL
from ..errors import AccountError, InvalidRequest, QuotaExhausted, QwenError, RateLimited, TransportError, classify, iso_time
from ..models import parse_model_id
from ..providers import scope
from ..rotation import event_of
from . import client, store, wire

__all__ = ["runtime_of", "RemoteCodeRuntime", "RemoteCodeRoute", "clear"]

FRESH = 5.0  # seconds a status counts, as client.status has it
_BREAKS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_runtimes: dict[str, RemoteCodeRuntime] = {}


def runtime_of(row: store.RemoteMember) -> RemoteCodeRuntime:
    """The one there is for this account. Nothing is sent."""
    if row.id not in _runtimes:
        _runtimes[row.id] = RemoteCodeRuntime(row.device, row.account)
    return _runtimes[row.id]


def clear() -> None:
    _runtimes.clear()


class RemoteCodeRuntime:
    """What this computer knows of the account: the device's last status, and the limits its turns met. Until the first
    :meth:`confirm` the account counts as usable, so that nobody waits for a device whose turn it is not."""

    remote = True

    def __init__(self, device: str, account: str) -> None:
        self.id = store.member_id(device, CODE, account)
        self.device = device
        self.account = account
        self.name = "a paired device"
        self._asked: float | None = None
        self.route = RemoteCodeRoute(self)
        self._seen: wire.Status | None = None

    @property
    def row(self) -> wire.NodeAccount | None:
        return client.row_of(self.device, CODE, self.account)

    @property
    def label(self) -> str:
        return self.name if self.row is None else f"{self.name} ({self.row.label})"

    @property
    def met(self) -> bool:
        """Whether its name is known."""
        return self._asked is not None

    @property
    def stale(self) -> bool:
        return self._asked is None or time.monotonic() - self._asked > FRESH

    @property
    def confirmed(self) -> bool:
        return self.trouble is None

    @property
    def trouble(self) -> AccountError | None:
        """What keeps the account from this request, as far as it is known now, but for its limits."""
        found = client.trouble(self.device, CODE, self.account)
        if found is not None:
            return found[1]
        run, status = _run(), client.known(self.device)
        return None if run is None or status is None else run.trouble(status.servers)

    async def confirm(self) -> None:
        """Read the status when it is older than a few seconds. Whose login the account has is asked there, with each turn."""
        self.name = (await client.status(self.device))["name"]
        self._asked = time.monotonic()
        status = client.known(self.device)
        if status is not None and status is not self._seen:
            self._seen = status  # once: a limit that a turn met since then is newer
            if self.row is not None:
                self.route.learn(self.row)

    def skipped(self, exc: QwenError) -> None:
        """Say in the answer of a tool run why the device was not used."""
        from ..server import host_tools

        if (run := _run()) is not None:
            host_tools.skipped(run, self.name, exc.message if isinstance(exc, wire.NodeTools) else exc.said or "could not take the turn")


def _run() -> Any:
    """The tool run of the request (``qwen_agent``), whose tools run on the device that answers it."""
    from ..server import host_tools

    return host_tools.run_of()


class _Login:
    """For whoever asks the route whether somebody is logged in: the device knows, and says no more than that."""

    def __init__(self, runtime: RemoteCodeRuntime) -> None:
        self._runtime = runtime

    def load(self) -> Any:
        row = self._runtime.row
        return None if row is not None and row.signed_in is False else self


class RemoteCodeRoute:
    """``CodeRoute`` for an account of a device. ``reserved``: its weekly % is at the reserve that is set there."""

    def __init__(self, runtime: RemoteCodeRuntime) -> None:
        self.runtime = runtime
        self.account = runtime.id
        self.auth = _Login(runtime)
        self.web = NoWeb()
        self.state = CodeState()
        self.reserved = False
        self._wall = time.time

    leave_to_web = CodeRoute.leave_to_web

    def _read_usage_if_stale(self, transport: Any) -> None:
        """The device reads it, and each status brings it."""

    def learn(self, row: wire.NodeAccount) -> None:
        now, state, usage = self._wall(), self.state, self.web.usage
        found = {limit.kind: limit for limit in row.limits}
        for kind, name in (("code_quota", "exhausted_until"), ("code_rate", "cooldown_until")):
            limit = found.get(kind)
            setattr(state, name, None if limit is None else limit.until or getattr(state, name) or now + UNKNOWN_RESET)
        reserve = found.get("reserve")
        self.reserved = reserve is not None
        usage.parts.pop("agent", None)
        usage.parts_at.pop("agent", None)
        if row.weekly_left_pct is not None:
            usage.parts["agent"] = {"remaining_percent": row.weekly_left_pct, "resets_at": iso_time(reserve.until) if reserve else None}
            usage.parts_at["agent"] = usage._clock()

    async def attempt(self, body: Mapping[str, Any], *, instruction: Callable[[], Awaitable[Instruction]] | None = None,
                      request: Any = None, web: WebStream | None = None, stalled: bool = False,
                      continues: tuple[dict[str, str], bool] | None = None, posting: Callable[[], None] | None = None,
                      **_: Any) -> Any:
        """As ``CodeRoute.attempt``, for a turn that ``code_moving`` has decided on. An automatic turn's error is an
        :class:`Unserved` only when it may go on elsewhere after it."""
        from ..server.eventlog import note

        route = wanted(body)
        note_route(replace(route, reason=f"{route.reason}, on {self.runtime.label}"), stalled=stalled)
        try:
            found = Instruction() if instruction is None else await instruction()
        except QwenError as exc:
            if route.explicit:
                raise
            return Unserved("the project's instruction could not be read", None, exc)
        if found.missing is not None:
            note(backend_reason=f"{route.reason}; without the project's instruction: {found.missing}")
        self.state.requests += 1
        note(model_used=str(route.model))
        turn = _RemoteTurn(self, route, body, posting)
        try:
            # In a stream that began already, its response is who hears the client leave.
            await _while_connected(request if continues is None else None, turn.begin(found))
        except BaseException as exc:
            turn.clock.failed()
            await turn.close()
            if not isinstance(exc, QwenError):
                raise
            turn.no_reply()
            return self._ended(exc, route)
        headers = {"X-Qwen-Backend": "code", "X-Qwen-Model": str(route.model)}
        if turn.streams:
            return _streaming(turn.stream(web, continues), {**SSE_HEADERS, **headers})
        await turn.close()
        if turn.empty and not route.explicit:
            turn.clock.failed()
            turn.no_reply()
            note(tokens=None)
            return Unserved(_empty_reason(turn.clock), None, CodeUnavailable("Qwen Code sent an empty reply"))
        return _json_response(turn.value, headers)

    def _ended(self, exc: QwenError, route: Route) -> Unserved:
        """What an attempt without output leaves to ``code_moving``: an automatic turn may go on after a refusal alone."""
        exc = _as_here(exc, self.runtime.label)
        event = event_of(exc, CODE)
        if event is not None:
            self.state.note_failure(exc)
        if route.explicit or not exc.posted and event is None or not (event or isinstance(exc, InvalidRequest)):
            raise exc
        return Unserved(classify(exc).code, event, exc)


def _as_here(exc: QwenError, label: str) -> QwenError:
    """A limit as the class that Qwen Code's errors have here: the marks, the code that clients know, and words of this computer."""
    if isinstance(exc, QuotaExhausted):
        limit: QwenError = CodeQuotaExhausted(f"the weekly Qwen Code limit of account {label} is used up", reset_at=exc.recovers_at)
    elif isinstance(exc, RateLimited):
        limit = CodeRateLimited(f"Qwen Code rate-limits account {label}", retry_after=getattr(exc, "retry_after", None))
    else:
        return exc
    limit.posted, limit.taken = exc.posted, exc.taken
    return limit


class _RemoteTurn:
    """One turn on the device, from the request to the last frame."""

    def __init__(self, route: RemoteCodeRoute, decided: Route, body: Mapping[str, Any], posting: Callable[[], None] | None) -> None:
        self.clock = timing.current()
        self.streams = body.get("stream") is True
        self.value: dict[str, Any] = {}  # the reply, when it is not streamed
        self.empty = False
        self._route = route
        self._runtime = route.runtime
        self._decided = decided
        self._body = body
        self._posting = posting
        self._run = _run()
        self._frames: AsyncGenerator[Any, None] | None = None
        self._first: Any = None
        self._watch = _Watch(self.clock)
        self._part = b""  # of an event that is not whole yet
        self._named: set[str] = set()  # the calls of a streamed reply

    async def begin(self, found: Instruction) -> None:
        """Send the turn and read up to its first output, or all of a reply that is not streamed. Raises what stops it."""
        for again in (False, True):
            grant = self._grant()
            self._frames = client.stream(self._runtime.device, self._payload(found, grant), wire.CodeReply(
                stream=self.streams, skew=client.skew(self._runtime.device)))
            self.clock.attempt()
            self.clock.send("code")
            try:
                self._first = await self._next()
                break
            except wire.NodeRevoked as exc:
                # Another account was granted meanwhile, and that has a new revision.
                if again or exc.posted:
                    raise
                await client.status(self._runtime.device, max_age=0)
                if self._grant() == grant:
                    raise
        if self.streams:
            return
        event = self._first
        while not isinstance(event, wire.CodeDone):
            self.value = event.value
            event = await self._next()
        self.empty = event.empty
        if self._run is not None:
            self._plain()
        self._replied([call["id"] for call in self._calls()])  # as the client sees them, whatever ``done`` says
        self._note(self.value)
        self.clock.end()
        if not _reasoning():
            drop_reasoning(self.value)

    def _grant(self) -> str:
        status = client.known(self._runtime.device)
        if status is None or status.use is None:
            exc = wire.NodeRevoked("the account is not granted to this computer")
            exc.posted = False
            raise exc
        return status.use

    def _payload(self, found: Instruction, grant: str) -> dict[str, Any]:
        from ..server import host_tools

        model = str(self._body.get("model") or DEFAULT_MODEL)
        effort = self._body.get("reasoning_effort") or parse_model_id(
            model[len(PREFIX):] if self._decided.explicit else model).reasoning_effort
        host = None if self._run is None else host_tools.host_of(self._run, self._runtime.device, self._runtime.name)
        try:
            return wire.code_request(
                {**self._body, "model": f"{PREFIX}{self._decided.model}", "reasoning_effort": effort}, turn=uuid.uuid4().hex,
                grant=grant, account=self._runtime.account, automatic=not self._decided.explicit, scoped=scope.scoped(),
                host_tools=host, instruction=(found.project, found.text, found.files) if found.project or found.text else None)
        except InvalidRequest as exc:
            exc.posted = False  # it cannot go to a device, but another account may take it
            raise

    async def _next(self) -> Any:
        """The next frame with something of the reply in it; an error frame is raised."""
        assert self._frames is not None
        try:
            async for event in self._frames:
                if isinstance(event, wire.Posted):
                    self._sent()
                elif isinstance(event, wire.Failed):
                    raise event.error
                elif not isinstance(event, (wire.Accepted, wire.Beat)):
                    return event
            raise TransportError("the connection to the paired device was lost, and Qwen may have the turn already")
        except QwenError as exc:
            raise self._told(exc)

    def _told(self, exc: QwenError) -> QwenError:
        """``exc`` with the name of the device, which ``wire`` does not know."""
        name = wire.line(self._runtime.name)
        exc.message = exc.message.replace("the paired device", name)
        if isinstance(exc, TransportError) and name not in exc.message:
            exc.message = f"{name}: {exc.message}"
        exc.args = (exc.message,)
        return exc

    def _sent(self) -> None:
        if self._posting is not None:
            self._posting()
        if self.clock.first_byte is not None:  # an empty reply is asked again there
            self.clock.attempt()
            self.clock.send("code")
            self._watch = _Watch(self.clock)

    async def close(self) -> None:
        """Ends the connection, and with it the turn there."""
        if self._frames is not None:
            with contextlib.suppress(RuntimeError):  # it is being read by a task that was cancelled, which closes it
                await self._frames.aclose()

    def _note(self, value: dict[str, Any]) -> None:
        self._watch(value)
        if self.clock.finish_reason is not None:
            self.clock.finish_reason = wire.line(self.clock.finish_reason)

    def _calls(self) -> list[dict[str, Any]]:
        return self.value["choices"][0]["message"].get("tool_calls") or []

    def _plain(self) -> None:
        """For the log of a tool run and its history: nothing of the device's ends a line there or stands for an earlier reply."""
        for key in ("conversation_id", "parent_id"):
            self.value.pop(key, None)
        self.value["id"] = f"chatcmpl-{uuid.uuid4().hex}"
        for call in self._calls():
            call["function"]["arguments"] = _BREAKS.sub(" ", call["function"]["arguments"])  # in JSON that is space between values

    def _replied(self, ids: list[str]) -> None:
        """Its tools run where the reply came from, so that is noted before the client sees the call."""
        from ..server import host_tools

        if self._run is not None:
            host_tools.replied(self._run, self._runtime.device, ids)

    def no_reply(self) -> None:
        """Nothing of this turn is passed on."""
        from ..server import host_tools

        if self._run is not None:
            host_tools.no_reply(self._run, self._runtime.device)

    # -- a streamed reply -----------------------------------------------------------------------------

    async def stream(self, web: WebStream | None, continues: tuple[dict[str, str], bool] | None) -> AsyncIterator[Any]:
        """The device's events in the client's stream, as ``CodeRoute._stream`` gives those of an account here."""
        from ..server.errors import sse_error_frame
        from ..server.eventlog import note

        sent, event = _Sent(*continues) if continues is not None else _Sent(), self._first
        reading: asyncio.Future[Any] | None = None
        goes_on = web is not None and not self._decided.explicit
        why = None
        try:
            while not isinstance(event, wire.CodeDone):
                if out := self._events(event.data, sent, continues is not None):
                    yield out
                reading = asyncio.ensure_future(self._next())
                while not reading.done():
                    beat, keepalive = _heartbeat()
                    done, _ = await asyncio.wait({reading}, timeout=beat)
                    if not done:
                        yield keepalive
                try:
                    event = reading.result()
                except QwenError as exc:
                    exc = _as_here(exc, self._runtime.label)
                    self._route.state.note_failure(exc)
                    # Refused when it was asked again: the client has nothing but thinking, and Qwen Code has no turn.
                    if event_of(exc, CODE) is None or self._watch.answering() or not goes_on:
                        raise exc
                    why = f"the retry after an empty reply failed: {classify(exc).code}"
                    break
            else:
                if self._run is not None and self._named != set(event.tool_calls):
                    raise self._told(TransportError("the paired device sent an invalid reply: its tool calls are not those it names at the end"))
                if event.empty and goes_on:
                    why = self._reason(event.tail or "")
                elif event.empty and (out := self._events(event.tail or "", sent, continues is not None)):
                    yield out
            if why is None:
                self.clock.end()
                return
            assert web is not None
            await self.close()  # the device is done, and the web turn can take minutes
            self.clock.failed()
            self._route.state.fallbacks += 1
            note(tokens=None, backend="web", backend_reason=f"Qwen Code failed before output: {why}")
            async with contextlib.aclosing(web(sent.head, sent.role)) as frames:
                async for frame in frames:
                    yield frame
        except Exception as exc:  # part of the stream is out
            yield sse_error_frame(exc).encode()
            yield _DONE
        finally:
            if reading is not None and not reading.done():
                reading.cancel()
                await asyncio.wait({reading})
            await self.close()

    def _reason(self, tail: str) -> str:
        for event in _events(tail.encode()):
            if isinstance(value := _payload(event), dict):
                self._note(value)
        return _empty_reason(self.clock)

    def _events(self, text: str, sent: _Sent, later: bool) -> bytes:
        from ..server.eventlog import note

        self._part += text.encode()
        whole, out = _events(self._part, final=False), []
        self._part = self._part[sum(map(len, whole)):]
        for event in whole:
            value = _payload(event)
            if isinstance(value, dict):
                if _kind(value) == "error":
                    failed = _event_error(value)
                    failed.message = wire.line(failed.message)
                    self._route.state.note_failure(failed)
                    note(error="Qwen Code returned an error in the stream")
                else:
                    self._note(value)
                    new = [i for i in dict.fromkeys(_ids(value)) if i and i not in self._named]  # later pieces can repeat it
                    self._named.update(new)
                    self._replied(new)
                    if not _reasoning() and drop_reasoning(value):
                        event = _replace_data(event, value)
            out.append(sent.continued(event, value) if later else sent.see(event, value))
        return b"".join(out)


def _reasoning() -> bool:
    from ..settings import get_settings

    return get_settings().reasoning


def _ids(event: Mapping[str, Any]) -> list[str]:
    parts = [choice.get("delta") for choice in event.get("choices") or [] if isinstance(choice, dict)]
    return [call["id"] for part in parts if isinstance(part, dict) for call in part.get("tool_calls") or []
            if isinstance(call, dict) and isinstance(call.get("id"), str)]
