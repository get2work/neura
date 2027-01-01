"""A Qwen Code turn that a paired main sends here, on one Qwen Code account of this computer (``op: "code"``).

Public API: run, limits, weekly_left, refresh.

The main decided where the turn goes. This side runs it with ``CodeRoute.run`` on the account's own login, whatever QWEN_CODE_MODE
says here, and gives back nothing but the reply. Its own limits and its own reserve count, and right before each request to the
gateway it is asked again whether the account is still granted and has the login it was granted for.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from copy import copy
from typing import TYPE_CHECKING, Any

from ..account_runtime import RUNTIMES, CodeRuntime, SharedCode, WebAccount
from ..accounts import DEFAULT
from ..code.backend import (
    CodeAnswer, CodeBackend, CodeQuotaExhausted, CodeRateLimited, CodeStream, _DONE_EVENT, _events, _payload,
)
from ..code.router import PREFIX, Instruction, Route, _kind, current_reserve, fresh_pct
from ..contracts import ToolCall
from ..errors import AccountDisabled, AccountError, ConfigError, QwenError
from ..nodes import wire
from ..signin import SIGNINS
from . import shared
from .code_moving import _epoch

if TYPE_CHECKING:
    from .node_peer import Call

__all__ = ["run", "limits", "weekly_left", "refresh"]

_PIECE = 256 * 1024  # characters of one frame: escaped they stay below wire.MAX_FRAME
_looks: dict[str, asyncio.Future[None]] = {}
_MARKS = "exhausted_until", "cooldown_until"  # of CodeState
_before: tuple[SharedCode, str, dict[str, float | None]] | None = None  # the marks there were when this default login was first seen


async def run(call: Call, turn: wire.CodeTurn) -> None:
    """Send the reply of ``turn`` as frames, a ``CodeDone`` last. What ends it otherwise is raised."""
    assert call.found is not None
    runtime = await _account(call.found.id)
    await _confirm(runtime)
    await call.still()  # first: the limits of another login are nobody's business
    if isinstance(runtime, SharedCode) and runtime.login != call.found.identity:  # it came during that
        raise wire.NodeUnverified("Qwen did not confirm that the Qwen Code login is the one that was granted")
    _check_limits(runtime, turn.automatic)
    name, text, files = turn.instruction or ("", "", 0)
    text = "\n\n".join(part for part in (call.preface, text) if part)

    async def instruction() -> Instruction:
        return Instruction(name, text, files)

    async def before() -> None:
        await _confirm(runtime)
        await call.still()
        await call.send(wire.Posted(model))

    model = turn.body["model"].removeprefix(PREFIX)
    route = copy(runtime.route)
    auth = runtime.auth_for(call.found.identity) if isinstance(runtime, SharedCode) else _Confirmed(runtime)
    route.backend = backend = _Announcing(runtime, before, auth)
    response = await route.run(turn.body, Route("code", "a turn of a paired device", model, explicit=True), instruction=instruction)
    if turn.body["stream"]:
        await _relay(call, turn.host_tools, response.body_iterator, backend)
        return
    value = json.loads(response.body)
    _keep_calls(call, turn.host_tools, value)
    await call.send(wire.Answer(value))
    await call.send(wire.CodeDone(_ids(value), _usage(value.get("usage")), empty=not _answers(value)))


class _Confirmed:
    """``CodeAuth`` of an added account that gives out only tokens Qwen said are its own login's: another one can be saved between a
    check and the send, and a 401 has the file read again."""

    def __init__(self, runtime: CodeRuntime) -> None:
        self._runtime = runtime

    def __getattr__(self, name: str) -> Any:
        return getattr(self._runtime.route.auth, name)

    async def access_token(self, rejected: str | None = None) -> str:
        token = await self._runtime.route.auth.access_token(rejected)
        await _confirm(self._runtime)
        checked = self._runtime._checked
        if checked is None or checked[0] != token:
            raise wire.NodeUnverified("Qwen did not confirm that the Qwen Code login is the one that was granted")
        return token


class _Announcing(CodeBackend):
    """The account's gateway client for one turn. ``before`` runs ahead of every request, also of the one after an empty reply or
    without the cache markers. ``failed``: why the latest request got no reply."""

    def __init__(self, runtime: CodeRuntime | SharedCode, before: Callable[[], Awaitable[None]], auth: Any) -> None:
        self._runtime = runtime
        self._of = of = runtime.route.backend  # it keeps the connections and what the gateway thinks of the markers
        self._before = before
        self.auth, self.base, self.idle_timeout = auth, of.base, of.idle_timeout
        self.failed: QwenError | None = None

    @property
    def markers(self) -> bool:
        return self._of.markers

    @markers.setter
    def markers(self, value: bool) -> None:
        self._of.markers = value

    async def _http(self) -> Any:
        return await self._of._http()

    async def _post(self, body: dict[str, Any], **how: Any) -> Any:
        await self._before()
        try:
            return await super()._post(body, **how)
        except (CodeQuotaExhausted, CodeRateLimited) as exc:
            if isinstance(self._runtime, SharedCode) and _before is not None:  # that limit is this login's
                _before[2][_MARKS[isinstance(exc, CodeRateLimited)]] = None
            raise

    async def stream(self, body: dict[str, Any], **how: Any) -> CodeStream:
        try:
            return await super().stream(body, **how)
        except QwenError as exc:
            self.failed = exc
            raise


# ---------------------------------------------------------------------------
# Whether the account can take it


async def _account(account: str) -> CodeRuntime | SharedCode:
    if account == DEFAULT:  # RUNTIMES.choose and SIGNINS know the browser account under this id
        return RUNTIMES.shared_code
    try:
        runtime = (await shared.once_readable(lambda: RUNTIMES.choose(account))).code
    except AccountDisabled:
        raise
    except AccountError:
        raise wire.NodeUnavailable("the account cannot be used on this device now") from None
    if not isinstance(runtime, CodeRuntime):
        raise wire.NodeUnavailable("the account cannot be used on this device now")
    if SIGNINS.waits(account):
        raise wire.NodeUnavailable("somebody is signing in to the account on the device")
    return runtime


async def _confirm(runtime: CodeRuntime | SharedCode) -> None:
    """The login is the account's own, as Qwen says for the token that is sent. For the default one, which can be anybody's, Qwen
    has said whose it is then, and ``call.still`` compares that with the grant."""
    try:
        await runtime.confirm()
    except AccountError:  # another login than the one that was granted
        raise wire.NodeRevoked("the account is not granted to this device") from None
    if runtime.route.auth.load() is None:
        raise wire.NodeSignedOut("the account is not logged in to Qwen Code on the device")
    if not runtime.confirmed:
        raise wire.NodeUnverified("Qwen did not say whose Qwen Code login the account has")


def _check_limits(runtime: CodeRuntime | SharedCode, automatic: bool) -> None:
    exc: QwenError | None = None
    if (until := _mark(runtime, "exhausted_until")) is not None:
        exc = CodeQuotaExhausted("the weekly Qwen Code limit of the account is used up", reset_at=until)
    elif (until := _mark(runtime, "cooldown_until")) is not None:
        exc = CodeRateLimited("Qwen Code rate-limits the account", retry_after=until - runtime.route._wall())
    if exc is not None:
        exc.posted = False
        raise exc
    left = weekly_left(runtime)
    if automatic and left is not None and left <= current_reserve():
        raise wire.NodeReserve("the weekly Agent limit of the account is at the reserve that is set on the device")


def _mark(runtime: CodeRuntime | SharedCode, name: str) -> float | None:
    """Until when the limit holds, None without one. The default route keeps its marks when another login comes, so those that were
    there before it are not told: they can be of a login that nobody granted."""
    global _before
    state = runtime.route.state
    state.exhausted(), state.cooling()  # they drop what is over
    found = getattr(state, name)
    if isinstance(runtime, SharedCode):
        login = runtime.login
        if login is None:
            return None
        if _before is None or _before[0] is not runtime or _before[1] != login:
            _before = runtime, login, {mark: getattr(state, mark) for mark in _MARKS}
        if found == _before[2][name]:
            return None
    return found


# ---------------------------------------------------------------------------
# The reply


async def _relay(call: Call, host: wire.HostTools | None, chunks: AsyncIterator[Any], backend: _Announcing) -> None:
    """The events of a stream, unchanged. Those that would end the client's stream are kept back until there is content or a call:
    without one the main may go on elsewhere in that stream."""
    answer, held, live, complete = CodeAnswer(), [], False, False
    async with contextlib.aclosing(chunks):  # type: ignore[type-var]
        async for chunk in chunks:
            if isinstance(chunk, str):
                continue  # the route's keep-alive; the connection has beats of its own
            out: list[bytes] = []
            calls = False
            for event in _events(chunk):
                value = _payload(event)
                complete = complete or value is _DONE_EVENT
                if isinstance(value, dict):
                    answer.add(value)
                    calls = calls or _has_calls(value)
                if not live:
                    kind = _kind(value)
                    if kind == "error" and backend.failed is not None:
                        raise backend.failed  # asked again after an empty reply, and refused
                    if kind in ("answer", "error"):
                        live, out, held = True, out + held, []
                    elif kind == "end" or held:
                        held.append(event)
                        continue
                out.append(event)
            if calls:
                _keep_calls(call, host, answer.result())
            text = b"".join(out).decode("utf-8", "replace")
            for start in range(0, len(text), _PIECE):
                await call.send(wire.Chunk(text[start:start + _PIECE]))
    empty = complete and not live
    await call.send(wire.CodeDone(() if empty else _ids(answer.result()), _usage(answer.usage), empty,
                                  b"".join(held).decode("utf-8", "replace") if empty else None))


def _has_calls(event: Mapping[str, Any]) -> bool:
    return any(isinstance(choice, dict) and isinstance(choice.get("delta"), dict) and choice["delta"].get("tool_calls")
               for choice in event.get("choices") or [])


def _messages(value: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [choice["message"] for choice in value["choices"]]


def _answers(value: Mapping[str, Any]) -> bool:
    return any(message.get("content") or message.get("tool_calls") for message in _messages(value))


def _ids(value: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(c["id"] for message in _messages(value) for c in message.get("tool_calls") or ()))


def _keep_calls(call: Call, host: wire.HostTools | None, value: Mapping[str, Any]) -> None:
    """Before the main sees them. With ``host`` the turn is scoped, and all calls of a reply come at once and whole."""
    if host is None:
        return
    from . import node_tools

    calls = []
    for made in (c for message in _messages(value) for c in message.get("tool_calls") or ()):
        with contextlib.suppress(ValueError):
            arguments = json.loads(made["function"]["arguments"])
            if isinstance(arguments, dict):
                calls.append(ToolCall(made["function"]["name"], arguments, made["id"]))
    node_tools.emitted(call, host, calls)


def _usage(usage: Any) -> wire.CodeUsage | None:
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    prompt, completion, cached = (value if type(value) is int and value >= 0 else None for value in (
        usage.get("prompt_tokens"), usage.get("completion_tokens"), details.get("cached_tokens") if isinstance(details, dict) else None))
    return None if prompt is None or completion is None else wire.CodeUsage(prompt, completion, cached)


# ---------------------------------------------------------------------------
# For the status


def weekly_left(runtime: CodeRuntime | SharedCode) -> float | None:
    """The weekly Agent limit's % left, None when it was not read lately or the browser account has another login."""
    return fresh_pct(runtime.route.web.usage)


def limits(runtime: CodeRuntime | SharedCode) -> tuple[wire.Limit, ...]:
    """What keeps turns of a main from the account, as it is known now. Nothing is asked."""
    found = [wire.Limit(kind, until=until) for kind, name in zip(("code_quota", "code_rate"), _MARKS)
             if (until := _mark(runtime, name)) is not None]
    left = weekly_left(runtime)
    if left is not None and left <= current_reserve():
        found.append(wire.Limit("reserve", until=_epoch((runtime.route.web.usage.parts.get("agent") or {}).get("resets_at"))))
    return tuple(found)


def refresh(runtime: CodeRuntime | SharedCode, transport: Any = None) -> None:
    """Start to find out, in the background, what the next status needs: whose login it is, once after the start, and a weekly % that
    is old. A main sends no automatic turn while that is unknown, so nothing else would read it. No Chrome is started.
    ``transport``: the default account's, when its Chrome runs; only the default Qwen Code login needs it."""
    running = _looks.get(runtime.id)
    if running is not None and not running.done():
        return

    async def look() -> None:
        with contextlib.suppress(QwenError, ConfigError):
            if isinstance(runtime, SharedCode):
                await runtime.confirm()
                await runtime.read_weekly(transport)
                return
            if runtime._confirmed is None and runtime.route.auth.load() is not None:
                await runtime.confirm()
            web = runtime.route.web
            if isinstance(web, WebAccount) and web.started and not web.signing_in:
                runtime.route._read_usage_if_stale(web.client().transport)

    _looks[runtime.id] = asyncio.ensure_future(look())
