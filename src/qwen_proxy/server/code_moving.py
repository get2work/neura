"""A Qwen Code turn over the Qwen Code accounts of its group (``QWEN_PROXY_ROTATE``): the counterpart of ``moving``.

Public API: CODE_EVENTS, code_rules, CodeMoving, OneCode.

:meth:`CodeMoving.take` gives the turn to one account after the other until one serves it. The weekly limit, a rate limit and
the reserve move it, as the rules say; an account that is not signed in, not verified or signed in as someone else is passed
over. Once an account served it (streamed: its first event came) nothing moves. With no account left a ``code/`` id gets the
error of the one that is back first, and any other turn goes to the web route, which moves by itself (``moving``) and whose
limit is then told together with those met here (:meth:`CodeMoving.then`).

A group with one usable Qwen Code account has nothing to move here: it takes its turns as without a group. :class:`OneCode`
adds only what concerns the web accounts next to it.

An account of a paired device (``nodes.client_code``) is one of the list. The device decides whether it may be used, with its own
login check and reserve: what it refuses unsent passes the account over, and what it may have sent never goes anywhere else.

Qwen Code has no pacing. What bounds the requests: one attempt per account and client request, and a limit that was met is
remembered (``CodeState``), so later requests pass that account over without sending anything until it is due back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any

from .. import accounts, rotation, send_log, waits
from ..account_runtime import DEFAULT_CODE, DEFAULT_WEB, RUNTIMES, Chosen, CodeRuntime, WebAccount
from ..accounts import BROWSER, CODE
from ..code import router
from ..code.backend import CodeQuotaExhausted
from ..code.router import Instruction, Unserved, WebStream, current_mode, fresh_pct, in_time, note_route, wanted
from ..contracts import DEFAULT_MODEL, ChatBackend, ErrorEvent, StreamEvent
from ..errors import (
    AccountDisabled, AccountError, AccountsUnreadable, AuthError, ConversationTooLong, ProjectError, QwenBlocked, QwenError,
)
from ..models import parse_model_id
from ..nodes import client as nodes
from ..nodes.members import group_of, members, said
from ..projects import ProjectDetails, ProjectRef
from ..rotation import CAPTCHA, RESERVE, Ask, Member, Rules, Trouble, Turn
from . import moving
from .code_handoff import Summaries
from .eventlog import current, note

__all__ = ["CODE_EVENTS", "code_rules", "CodeMoving", "OneCode"]

log = logging.getLogger("qwen_proxy.server")

CODE_EVENTS = frozenset({"code_quota", "code_rate"})
LEAST_SECONDS = 5.0  # what a wait gets when the deadline is over: the turn is not to end for that alone
_UNUSABLE = {"signed_out": "is not logged in to Qwen Code", "wrong_login": "has another Qwen login than its own",
             "unverified": "is not verified: Qwen did not say whose login it is"}


def code_rules(chosen: Chosen) -> Rules | None:
    """The rules for a Qwen Code turn on ``chosen``; None when it stays there: rotation is off, or its group has no second
    Qwen Code account this caller may use, nor one of a paired device."""
    rules = rotation.current_rules()
    if not rules.on or chosen.group is None or chosen.only_default or chosen.known is None:
        return None
    usable = [m for m in members(chosen.known, chosen.group, CODE) if m.enabled]
    if len(usable) < 2 and not any(m.remote for m in usable):
        return None
    return Rules(True, rules.events & CODE_EVENTS, rules.order, rules.go_back, reserve=rules.reserve, captcha="never")


class _CodeTurn(Turn):
    """No conversation lives in a Qwen Code account, so the turn's own one too is passed over when it cannot be used."""

    def _stays(self, event: str) -> bool:
        return event not in rotation.NEVER_STAYS and event not in _UNUSABLE and super()._stays(event)

    def _leaves(self, exc: QwenError, event: str | None, sent: bool) -> bool:
        # A refused project is refused with every account.
        return not isinstance(exc, ProjectError) and super()._leaves(exc, event, sent)

    def passes(self, trouble: Trouble, *, always: bool = False) -> bool:
        """``trouble`` is the matter with the current account itself; whether the turn goes on without it. Like :meth:`next`,
        which asks the rules only about the turn's own account. ``always``: no rule has a say."""
        assert self.current is not None
        self._note(self.current, trouble, self.ask.model)
        self._may_go = always or self.current is not self._own or not self._stays(trouble.event)
        return self._may_go


class _NextToWeb:
    """What the web accounts of the group mean for a turn that Qwen Code could take, and its limits for their answer."""

    def __init__(self, chosen: Chosen, body: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> None:
        assert chosen.group is not None and chosen.known is not None
        self.group = chosen.group.name
        self.web: moving.Moving | None = None  # the web route's turn, when that one can move
        self.summaries: Summaries | None = None  # for a history that is too long for where it goes (``code_handoff``)
        self.troubles: dict[Member, Trouble] = {}  # why no account here took the turn that went to the web route
        self.left_out = False  # QWEN_CODE_MODE=fallback: nothing but that the web looked up kept the turn from Qwen Code
        self._web_over = False
        self._chosen = chosen
        self._body = body
        self._messages = messages
        self._instruction: Instruction | None = None

    def _members(self, kind: str, runtime: Callable[[Any], Any]) -> tuple[Member, ...]:
        assert self._chosen.group is not None and self._chosen.known is not None
        return members(self._chosen.known, self._chosen.group, kind, runtime)

    def _runtime(self, config: Any) -> Any:
        assert self._chosen.known is not None
        return DEFAULT_CODE if config is None else RUNTIMES._code_of(config, self._chosen.known)

    async def _taken_out(self, member: Member) -> Trouble | None:
        """The group can be edited while a turn waits: nothing goes to an account that is no longer in it, or is off."""
        for pause in (*accounts.BUSY_WAITS, None):
            try:
                known = accounts.load_groups()
                break
            except AccountsUnreadable as exc:
                if pause is None or not exc.busy:
                    return Trouble("disabled", exc)
            await asyncio.sleep(pause)
        group = group_of(known, self.group)
        if group is not None and any(m.id == member.id and m.enabled for m in members(known, group, member.kind)):
            return None
        return Trouble("disabled", AccountDisabled(f"account {member.label} is disabled or no longer in {said(self.group)}"))

    async def _attempt(self, member: Member, attempt: Callable[[Mapping[str, Any]], Awaitable[Any]], request: Any = None, *,
                       stalled: bool = False) -> Any:
        """``request``: where it shows that the client leaves, when nobody else looks."""
        return await (attempt(self._body) if self.summaries is None
                      else self.summaries.attempt(member, attempt, request, stalled=stalled))

    def _has_it(self, member: Member) -> None:
        """``member`` serves the turn: the conversation is there."""
        if self.summaries is None:
            moving.HOMES.put(self.group, CODE, self._messages, member.id)
        else:
            self.summaries.served(member)

    async def _instructed(self, messages: list[Any]) -> list[Any]:
        """``messages`` as Qwen Code is sent them with the project's instruction, when this side reads it."""
        return messages

    def _has_web(self) -> bool:
        """Whether the turn can go on in the web chat of an account, here or on a paired device."""
        return self._chosen.web is not None or moving.web_rules(self._chosen) is not None

    def _webs(self) -> tuple[Member | None, list[Member]]:
        """The web account the turn is on, and all it could be on."""
        everyone = [m for m in self._members(BROWSER, lambda c: DEFAULT_WEB if c is None else RUNTIMES.web(c)) if m.enabled]
        home = moving.HOMES.get(self.group, BROWSER, self._messages)
        return next((m for m in everyone if m.id == home), next(iter(everyone), None)), everyone

    def _web_is_down(self) -> bool:
        """QWEN_CODE_MODE=fallback: the turn's own web account has a captcha or a block, and no other can take the turn: each is
        known to have something in the way too, or the rules do not let the turn go there. A group without a web account:
        that of the Qwen Code account's own login."""
        own, everyone = self._webs()
        if own is None:
            return self._chosen.code is not None and self._chosen.code.route._web_down()
        event = _shut(own.runtime.captcha)
        if event is None:
            return False
        ask = Ask(parse_model_id(str(self._body.get("model") or DEFAULT_MODEL)).base)
        run = moving._tool_run() if any(m.remote for m in everyone) else None
        return not self._web_moves(event) or all(
            rotation.why_not(m, ask) is not None or m.remote and moving.lacks_tools(run, m) is not None for m in everyone)

    def _web_moves(self, event: str) -> bool:
        rules = None if self._body.get("parent_id") else moving.web_rules(self._chosen)
        return rules is not None and rules.leaves(event)

    async def _ask_devices(self) -> None:
        """Before :meth:`_web_is_down`, for which a paired device that was not asked is offline: how those are now whose web accounts
        could take the turn from one that is down. Nobody is asked when that makes no difference."""
        own, everyone = self._webs()
        devices = {m.runtime.device for m in everyone if m.remote}
        event = _shut(own.runtime.captcha) if devices and own is not None else None
        if event is not None and self._web_moves(event) and not wanted(self._body).explicit:
            with waits.waiting():
                await nodes.refresh(devices)

    def takes_over(self, exc: BaseException) -> bool:
        """Whether Qwen Code is asked after the web route ended with ``exc``: it was left out, and now every web account has a captcha,
        a block or something else in the way, one of a paired device among them. Of none can Qwen have the turn."""
        return (self.left_out and self.web is not None and self.web.over and self.web.before_code()
                and isinstance(exc, QwenError))

    def web_over(self) -> None:
        """From now on the web route counts as down."""
        self.left_out, self._web_over = False, True

    def again(self) -> AsyncIterator[StreamEvent]:
        """The web route once more, when Qwen Code did not take the turn over: a backup model there, or the error, told with both."""
        assert self.web is not None
        return self._events(self.web.again())

    async def then(self, web_turn: Callable[[], Awaitable[tuple[AsyncIterator[StreamEvent], Any]]],
                   ) -> tuple[AsyncIterator[StreamEvent], Any]:
        """The web route's turn. When that ends at a limit too, the client hears of the account of both lists that is back
        first."""
        try:
            events, answering = await web_turn()
        except QwenError as exc:
            raise self._told(exc)
        return self._events(events) if self.troubles else events, answering

    async def _events(self, events: AsyncIterator[StreamEvent]) -> AsyncIterator[StreamEvent]:
        began = False
        async with contextlib.aclosing(events):  # type: ignore[type-var]
            try:
                async for event in events:
                    if not began and isinstance(event, ErrorEvent):
                        raise event.error
                    began = True
                    yield event
            except QwenError as exc:
                if began:
                    raise
                raise self._told(exc)

    def _told(self, exc: QwenError) -> QwenError:
        event, web = rotation.event_of(exc), self._chosen.web
        met = dict(self.web.turn.troubles) if self.web is not None else {}
        if not self.troubles or web is None and not met or (event is None and not isinstance(exc, ConversationTooLong)):
            return exc
        now = time.time()
        back = exc.usable_at or rotation._back_at(exc, now)
        here = {replace(m, label=f"{m.label} (Qwen Code)"): t for m, t in self.troubles.items()}
        first = min((t.back_at for t in here.values() if t.back_at is not None), default=None)
        if first is not None and (back is None or first < back or isinstance(exc, QwenBlocked)):
            if not met:
                met = {Member(web.id or accounts.DEFAULT, web.label): Trouble(event or "too_long", exc, back)}
            return rotation.verdict(self.group, {**met, **here})
        told = rotation._copy(exc)
        told.usable_at = back
        each = ", ".join(f"{m.label} {rotation._says(t, now)}" for m, t in here.items())
        told.message += f"; nor can Qwen Code ({each})"
        told.args = (told.message,)
        return told


class CodeMoving(_NextToWeb):
    """The Qwen Code side of one client request. ``asked`` names the turn's project, ``read`` reads it through the group's
    web account (``backend``); ``default`` gives the default account's backend when it is in use. No other account
    is asked once the request's time (``waits``) is over; Qwen's own does not count."""

    def __init__(self, chosen: Chosen, rules: Rules, request: Any, body: Mapping[str, Any],
                 messages: Sequence[Mapping[str, Any]], backend: ChatBackend | None, *,
                 asked: Callable[[], ProjectRef | None], read: Callable[[], Awaitable[ProjectDetails | None]],
                 default: Callable[[], ChatBackend | None], enter: Callable[[Any], None]) -> None:
        super().__init__(chosen, body, messages)
        self._rules = rules
        self._request = request
        self._backend = backend
        self._asked_project = asked
        self._read = read
        self._default = default
        self._enter = enter
        self._everyone = self._members(CODE, self._runtime)
        self._tried: set[str] = set()   # by an attempt of this request: never asked again
        self._known: set[str] = set()   # those whose login was looked at, so an unknown weekly % is really unknown
        self._on: Member | None = None
        self._failed: Any = None        # the route of the last account that failed before output
        self._started = time.monotonic()

    async def take(self, web: WebStream | None = None, *, stalled: bool = False,
                   continues: tuple[dict[str, str], bool] | None = None) -> Any:
        """The response of the account that serves the turn; None: the web route goes on. See ``CodeRoute.attempt``."""
        route = wanted(self._body)
        if route.backend == "web" or not (stalled or route.explicit or current_mode() != "fallback" or await self._web_ended()):
            if self._chosen.code is not None:
                self._enter(self._chosen.code)
            self.left_out = route.backend != "web"
            note_route(route if route.backend == "web" else replace(
                route, backend="web", reason="the web route of the group is up (QWEN_CODE_MODE=fallback)"), stalled=stalled)
            return None
        await self._meet()
        home, ask = moving.HOMES.get(self.group, CODE, self._messages), Ask(str(route.model), automatic=not route.explicit)
        rules = self._rules
        if continues is not None and continues[1]:  # part of the reply is out: no other account for the order or the return
            rules = replace(rules, order="list", go_back=False)
        rules = rotation.returning(rules, self._everyone, ask, self._messages, self._look)
        queue = [m for m in rotation.ordered(self._everyone, rules, home) if m.id not in self._tried]
        turn = _CodeTurn(self.group, queue, ask, rules, home=home, look=self._look)
        if rules.order == "least_used":
            turn.by_use(await send_log.recent_sends([m.id for m in queue], CODE, ask.model))
        self._on, before = turn.own, len(self._tried)
        if turn.own is not None:
            self._enter(turn.own.runtime)
        while True:
            try:
                if len(self._tried) > before and waits.left() <= 0:
                    raise rotation.verdict(self.group, turn.troubles, turn.own)
                member = turn.next()
            except QwenError as exc:
                self._tell(turn)
                return self._out(turn, exc, explicit=route.explicit, stalled=stalled)
            with waits.waiting():  # until the web turn begins only this counts
                trouble = await self._trouble(member, turn.ask)
            if trouble is not None and turn.passes(trouble):
                continue
            self._tell(turn)
            self._tried.add(member.id)
            if member.remote and trouble is not None and not route.explicit:  # as CodeRoute.decide: no rule moves the turn for this
                note_route(replace(route, backend="web", reason=trouble.error.message), stalled=stalled)
                self.troubles = turn.troubles
                return None
            try:
                with waits.answering():  # the web turn ran before this one when it stalled
                    found = await self._attempt(member, partial(
                        member.runtime.route.attempt, transport=self._transport(member), instruction=self._read_once,
                        request=self._request, web=web, stalled=stalled, web_down=True, continues=continues,
                        posting=partial(self._moved, turn, member)), self._request, stalled=stalled)
            except QwenError as exc:  # a code/ id's, or what came after the first event of a reply that is not streamed
                if self._goes_on(turn, exc):  # or a paired device's: after a send of its own never, whoever asked
                    continue
                raise turn.final(exc)
            if not isinstance(found, Unserved):
                return self._served(turn, member, found)
            if isinstance(found.error, QwenError):
                self._failed = member.runtime.route
                if self._goes_on(turn, found.error):
                    continue
                member.runtime.route.leave_to_web(found, stalled=stalled)
            else:  # nothing was sent: its limit does not move turns, or another request met it just now
                trouble = self._look(member, turn.ask) if found.event is not None else None
                if trouble is not None and turn.passes(trouble):
                    continue
            self.troubles = turn.troubles
            return None

    async def _web_ended(self) -> bool:
        if self._web_over:
            return True
        await self._ask_devices()
        return self._web_is_down()

    async def _meet(self) -> None:
        """Once after the start: what the accounts of paired devices are called. Later a device is asked when it is next."""
        new = [m.runtime for m in self._everyone if m.remote and not m.runtime.met]
        if new:
            with waits.waiting():
                await asyncio.gather(*(runtime.confirm() for runtime in new))
            self._everyone = self._members(CODE, self._runtime)

    # -- one account ------------------------------------------------------------------------

    async def _trouble(self, member: Member, ask: Ask) -> Trouble | None:
        """What keeps ``member`` from taking the turn, once Qwen said whose login it is."""
        runtime = member.runtime
        if member.remote:
            await runtime.confirm()  # a few seconds at most
            if (error := runtime.trouble) is not None:
                runtime.skipped(error)
                return Trouble(rotation.node_event(error) or "disabled", error)
        elif isinstance(runtime, CodeRuntime):
            confirmed = True
            try:
                await asyncio.wait_for(runtime.confirm(), self._left())
            except asyncio.TimeoutError:
                confirmed = False
            except AccountError as exc:
                return Trouble("wrong_login", exc)
            if not (confirmed and runtime.confirmed) and runtime.route.auth.load() is not None:
                return Trouble("unverified", QwenError(f"Qwen did not say whose Qwen Code login account {member.label} has"))
        self._known.add(member.id)
        return await self._taken_out(member) or self._look(member, ask)

    def _left(self) -> float:
        return max(LEAST_SECONDS, waits.left())

    def _look(self, member: Member, ask: Ask) -> Trouble | None:
        """``rotation.why_not``, with the reserve as the weekly limit it is a part of. An account whose login was not looked
        at yet is not known by its weekly %: that is its browser account's. What a paired device said a while ago is not held
        against its account: it is asked again when it is next."""
        if member.remote and member.runtime.stale:
            return None
        found = rotation.why_not(member, ask)
        if found is None or found.event != RESERVE:
            return found
        route = member.runtime.route
        if member.remote and route.reserved:  # the reserve that is set there, known by that alone
            return _at_reserve(member, found)
        route._read_usage_if_stale(self._transport(member))  # or it would never be found to be back
        if fresh_pct(route.web.usage) is None and (current_mode() == "fallback" or member.id not in self._known):
            return None
        return _at_reserve(member, found)

    def _transport(self, member: Member) -> Any:
        """For reading the weekly % again: only of a browser account in use, as that never starts another Chrome."""
        web = member.runtime.route.web
        backend = None
        if web is self._chosen.web:
            backend = self._backend
        elif web is DEFAULT_WEB:
            backend = self._default()
        elif isinstance(web, WebAccount) and web.started:
            backend = web.client()
        return None if backend is None else backend.transport

    @staticmethod
    def _goes_on(turn: _CodeTurn, exc: QwenError) -> bool:
        assert turn.current is not None
        if turn.current.remote and not exc.posted and rotation.event_of(exc, CODE) is None:
            turn.current.runtime.skipped(exc)
            event = rotation.node_event(exc) or ("disabled" if isinstance(exc, AccountDisabled) else "failed")
            return turn.passes(Trouble(event, exc), always=True)
        return turn.passes(Trouble("signed_out", exc)) if isinstance(exc, AuthError) else turn.may_leave(exc)

    def _served(self, turn: _CodeTurn, member: Member, response: Any) -> Any:
        turn.landed()
        self.troubles = {}
        member.runtime.route.state.passed_over = None
        self._has_it(member)
        response.headers["X-Qwen-Account"] = member.id
        return response

    def _moved(self, turn: _CodeTurn, member: Member) -> None:
        """The turn is going out to ``member``: only now is it a move."""
        self._enter(member.runtime)
        left, self._on = self._on, member
        if left is None or left == member:
            return
        event = turn.why_left(left)
        if event is None:
            return
        move = {"from": left.id, "to": member.id, "event": event, "ms": int((time.monotonic() - self._started) * 1000),
                "route": CODE}
        summary = current()
        if summary is not None:
            summary.moves.append(move)
        moving.MOVES.record(move)
        log.info("the Qwen Code turn goes from account %s (%s) to %s (%s): %s", left.label, left.id, member.label, member.id,
                 event)

    def _tell(self, turn: _CodeTurn) -> None:
        """One WARNING per account and reason that a person has to do something about."""
        for member, trouble in turn.troubles.items():
            state = member.runtime.route.state
            if trouble.event in _UNUSABLE and state.passed_over != trouble.event:
                state.passed_over = trouble.event
                if member.remote:
                    log.warning("Qwen Code account %s (%s) %s; turns of %s pass it over. Sign in to it on that device",
                                member.label, member.id, _UNUSABLE[trouble.event], said(self.group))
                    continue
                log.warning("Qwen Code account %s (%s) %s; turns of %s pass it over. `qwen-proxy accounts login %s`",
                            member.label, member.id, _UNUSABLE[trouble.event], said(self.group), member.id)

    def _out(self, turn: _CodeTurn, exc: QwenError, *, explicit: bool, stalled: bool) -> None:
        """No account can take the turn: ``exc`` for a ``code/`` id, or in a group without a web account."""
        if turn.own is not None:
            self._enter(turn.own.runtime)
        if explicit or not self._has_web():
            raise exc
        self.troubles = turn.troubles
        if self._failed is not None:
            self._failed.state.fallbacks += 1
        why = ", ".join(t.error.message if t.event == RESERVE else f"{m.label} {rotation._says(t, time.time())}"
                        for m, t in self.troubles.items())
        why = f"no Qwen Code account of {said(self.group)} can take it" + (f" ({why})" if why else "")
        note(backend="web", backend_reason=f"web route stalled; {why}" if stalled else why)
        log.info("%s; the turn %s", why, "ends with the web route's stall" if stalled else
                 "goes back to the web route" if self._web_over else "goes to the web route")

    # -- the project --------------------------------------------------------------------------

    async def _read_once(self) -> Instruction:
        """The instruction of the turn's project, from the group's web account and the same whichever Qwen Code account gets
        it; what was read of it last while that account cannot be asked."""
        if self._instruction is None:
            project = self._asked_project()
            self._instruction = Instruction() if project is None else await self._read_project(project)
        return self._instruction

    async def _instructed(self, messages: list[Any]) -> list[Any]:
        found = await self._read_once()
        return router.inject_instruction(messages, found.text) if found.text.strip() else messages

    async def _read_project(self, project: ProjectRef) -> Instruction:
        web = self._chosen.web
        if web is None or self._backend is None:
            details, why = None, "the group has no web account to read it from"
        elif _shut(web.captcha) is not None:
            details, why = None, "the web route has a captcha or a block"
        elif not await moving.still_on(self.group, Member(web.id or accounts.DEFAULT, web.label)):
            details, why = None, "the group's web account was switched off"
        else:
            with waits.waiting():
                details, why = await in_time(self._read(), min(router.PROJECT_SECONDS, self._left()))
            if why is None:
                return Instruction() if details is None else _said(project, details)
        details = web.projects.last_details(project.name) if web is not None and project.name else None
        if details is not None:
            log.info("Qwen Code route: the project's instruction is the one that was read last (%s)", why)
            return _said(project, details)
        log.warning("Qwen Code route: this turn goes without its project's instruction (%s)", why)
        return Instruction(missing=why)


class OneCode(_NextToWeb):
    """For a group with one usable Qwen Code account, which ``app._code_turn`` serves as without a group. Only the group knows
    whether its web chat is down (``fallback``), and that a turn the web accounts cannot take either can go on here."""

    def __init__(self, chosen: Chosen, body: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> None:
        super().__init__(chosen, body, messages)
        self._down: bool | None = None

    @classmethod
    def of(cls, chosen: Chosen, body: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> OneCode | None:
        """None when this caller may not know of the group, or the turn runs as without one: rotation is off, or the group has no
        second web account to go to. Without any in its list the turn can end nowhere but here, so its limit is told with
        rotation off too."""
        if chosen.code is None or chosen.group is None or chosen.only_default or chosen.known is None:
            return None
        webs = sum(m.enabled for m in members(chosen.known, chosen.group, BROWSER))
        codes = sum(m.enabled for m in rotation.members(chosen.known, chosen.group, CODE))  # one of a device: with rotation off
        counts = webs > 1 and rotation.current_rules().on if chosen.group.browser else codes == 1
        return cls(chosen, body, messages) if counts else None

    async def ask(self, *, stalled: bool) -> None:
        """To be awaited before :meth:`web_down`: what that needs to know of paired devices."""
        if not (stalled or self._web_over) and current_mode() == "fallback":
            await self._ask_devices()

    def web_down(self, *, stalled: bool) -> bool | None:
        """For ``CodeRoute.serve``; None: it does not matter for this turn."""
        self._down = None if stalled or current_mode() != "fallback" else self._web_over or self._web_is_down()
        return self._down

    async def serve(self, code: Any, body: Mapping[str, Any], *, stalled: bool = False, **how: Any) -> Any:
        """``CodeRoute.serve`` of the account ``code``."""
        member = Member(code.id or accounts.DEFAULT, code.label, CODE, runtime=code)
        found = await self._attempt(member, partial(code.route.attempt, stalled=stalled, **how), how.get("request"), stalled=stalled)
        if not isinstance(found, Unserved):
            self._has_it(member)
            return found
        if found.error is not None:
            code.route.leave_to_web(found, stalled=stalled)
        return None

    def not_served(self) -> None:
        """The account did not take the turn. When it is back is told with the web accounts' limits, and at once by a group
        without a web account: the turn could go nowhere else."""
        route = wanted(self._body)
        self.left_out = self._down is False and route.backend != "web"
        if route.backend == "web" or self._down is False:
            return
        member = next(m for m in self._members(CODE, self._runtime) if m.enabled and not m.remote)
        trouble = rotation.why_not(member, Ask(str(route.model)))
        if trouble is not None and trouble.event == RESERVE:
            trouble = _at_reserve(member, trouble)
        if trouble is None or trouble.back_at is None:
            return
        if not self._has_web():
            raise rotation.verdict(self.group, {member: trouble})
        self.troubles = {member: trouble}

    def _told(self, exc: QwenError) -> QwenError:
        return exc if self.web is None else super()._told(exc)  # nothing in the group moves this turn: as without one


def _shut(captcha: Any) -> str | None:
    return "block" if captcha.blocked else CAPTCHA if captcha.pending else None


def _at_reserve(member: Member, found: Trouble) -> Trouble:
    """The reserve as the weekly limit it is a part of, with its time when the weekly % is known."""
    usage = member.runtime.route.web.usage
    back = None if fresh_pct(usage) is None else _epoch((usage.parts.get("agent") or {}).get("resets_at"))
    return Trouble(RESERVE, CodeQuotaExhausted(found.error.message, reset_at=back), back)


def _said(project: ProjectRef, details: ProjectDetails) -> Instruction:
    return Instruction(project.name or project.id or "", details.instruction, details.files)


def _epoch(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None
