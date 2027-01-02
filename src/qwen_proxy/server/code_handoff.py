"""The summaries of a conversation that Qwen Code has or had (``handoff``, QWEN_PROXY_HANDOFF).

Public API: Kept, Summaries, too_long.

Qwen Code has no chats: each turn brings the whole history, and the gateway takes about twice of what a web chat is sent. So a
conversation that leaves it can be too long for the web chat (:meth:`Summaries.leaves`, for ``moving``). Then the summary is written
by the Qwen Code account it was on, when that one stopped at its reserve: one message, which takes the whole history and is the one
use of the reserve that the user allowed. Else, or when that fails, by the web chat of the same account. After those comes whoever
gets the conversation, as ever.

Another Qwen Code account takes what the first one took, so there the whole history always goes first. Only when the gateway says
that it is too long, as after a web chat that went on with a summary itself, and no web chat can take the turn as it is, the
conversation opens with one there as well (:meth:`Summaries.attempt`). As each turn brings everything again, that summary is kept and
stands for the same part in the next ones.

Nothing of this is taken from what the turn has without it: the extra writers have a time and sends of their own
(``handoff.Beside``), what Qwen Code writes is not among the request's messages, and a summary for Qwen Code has its own clock. A
summary that was begun belongs to the conversation (:class:`Kept`): it goes on when the client leaves, and another try of the same
turn, or one next to it, waits for it instead of asking again. One in the old chat that nobody waits for gives way to the next turn
there (``chat_cache._Record.taken``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from typing import Any

from .. import handoff, rollover, rotation
from ..account_runtime import CodeRuntime
from ..accounts import BROWSER, CODE
from ..attachments import inline_text_files
from ..code import router
from ..code.router import PREFIX, Unserved, _ClientGone, _while_connected
from ..contracts import DEFAULT_MODEL, ChatBackend, ChatRequest
from ..errors import ConversationTooLong, InvalidRequest, QwenError, classify
from ..fallback import MAX_SENDS, SendBudget
from ..handoff import Beside, Handoff, Known, Leaving, Target, Writer
from ..model_info import known_window, prompt_cap, prompt_chars
from ..models import parse_model_id
from ..rollover import SummaryFailed
from ..rotation import RESERVE, Ask, Member
from ..settings import get_settings
from ..tools import preprocess
from . import moving

__all__ = ["Kept", "Summaries", "too_long"]

log = logging.getLogger("qwen_proxy.server")

# For a caller that hears nothing before the answer: with the 240 s of waits.WHOLE it stays below the 300 s that Neura's own MCP
# tools (mcp.agent.DEFAULT_HTTP_TIMEOUT) wait, and alone below the 60 s after which many MCP clients give a call up.
WHOLE_SECONDS = 45.0
# Messages to the web chat of the Qwen Code account's own login, next to the fallback.MAX_SENDS of the request.
EXTRA_SENDS = 2
_BEGUN = "summary"  # in moving.HOMES: Kept of a request that Qwen Code has not answered
_writing: set[asyncio.Future[Any]] = set()

# What the gateway can say of a history over its window, as Qwen Code itself knows it (contextLengthError.ts of 2026-12-31).
_TOO_LONG = re.compile(
    r"\brange of input length should be\b|\bcontext[_\s-]?length[_\s-]?exceeded\b|\bmaximum context length\b|\btoo many tokens\b"
    r"|\b(?:prompt|input)\s+(?:token\s+)?(?:count\s+|length\s+)?(?:is\s+)?too long\b"
    r"|\b(?:input|prompt|messages?|context)\b[^\n]{0,120}\btokens?\b[^\n]{0,120}\bexceed", re.IGNORECASE)
_RANGE = re.compile(r"input length should be\s*\[\s*\d+\s*,\s*(\d+)\s*\]", re.IGNORECASE)


def too_long(exc: BaseException) -> bool:
    """Whether the gateway refused a turn for the length of its history."""
    return isinstance(exc, InvalidRequest) and _TOO_LONG.search(exc.message) is not None


@dataclass
class Kept:
    """What ``moving.HOMES`` remembers of a conversation next to the Qwen Code account that has it. ``known``: its latest summary,
    and ``chain`` the hash of the messages it is about, as the client can have changed them since.
    ``most``: Qwen Code has it with that one, as the whole was too long for ``model``, which is sent at most so much (:func:`_chars`).
    ``asked``: a message of the account's reserve went into one since its last reply. ``begun``: those being written, by writer."""

    known: Known | None = None
    chain: str | None = None
    most: int | None = None
    model: str | None = None
    asked: bool = False
    begun: dict[str, _Begun] = field(default_factory=dict)


@dataclass
class _Begun:
    """A summary being written, about the first ``count`` messages, whose hash is ``chain``. ``waiting``: how many requests want it."""

    task: asyncio.Future[Known]
    count: int
    chain: str
    waiting: int = 0
    gone: bool = False

    async def give_way(self) -> None:
        self.gone = True
        self.task.cancel()
        await asyncio.wait({self.task})


class Summaries:
    """Those of one client request. ``turn``: its Qwen Code side (``code_moving``). ``request``: the turn without anything of an
    account; ``web_side(web)`` gives the backend of a web account and the turn with its login, or raises an error when its Chrome does not
    run or nobody is signed in there. ``budget``: the sends of the whole request. ``begins`` is set once a message for
    one is on its way: the client may hear nothing for long from now on."""

    def __init__(self, turn: Any, request: Callable[..., ChatRequest],
                 web_side: Callable[[Any], Awaitable[tuple[ChatBackend, ChatRequest]]]) -> None:
        self.budget = SendBudget()
        self.begins = asyncio.Event()
        self._turn = turn
        self._request = request
        self._web_side = web_side
        self._stream = turn._body.get("stream") is True
        self._seconds = handoff.SUMMARY_SECONDS if self._stream else min(WHOLE_SECONDS, handoff.SUMMARY_SECONDS)  # for Qwen Code
        self._beside = Beside(min(self._seconds, handoff.SUMMARY_SECONDS / 2))
        self._used: set[str] = set()  # the writers that were asked, whoever the summary was for
        self._made: Handoff | None = None  # what the account at hand got instead of the whole history...
        self._most: int | None = None  # ...and Kept.most
        model = str(turn._body.get("model") or DEFAULT_MODEL)
        asked = parse_model_id(model[len(PREFIX):] if model[:len(PREFIX)].lower() == PREFIX else model)
        self._model = asked.base
        self._effort = turn._body.get("reasoning_effort") or asked.reasoning_effort

    @cached_property
    def _by_code(self) -> SendBudget:
        """What Qwen Code may send to write one for itself."""
        return SendBudget(MAX_SENDS // 2)

    @cached_property
    def _home(self) -> tuple[str | None, Kept | None]:
        return moving.HOMES.find(self._turn.group, CODE, self._turn._messages)

    @cached_property
    def kept(self) -> Kept:
        return moving.HOMES.at(self._turn.group, _BEGUN, self._turn._messages) or self._home[1] or Kept()

    @cached_property
    def _chain(self) -> list[str]:
        return [link for _, link in rotation._chains(self._turn._messages)]

    @property
    def known(self) -> Known | None:
        """The summary the conversation has, unless it is about other messages than these."""
        known = self.kept.known
        return known if known is not None and self._is_ours(known.tail, self.kept.chain) else None

    def _is_ours(self, count: int, chain: str | None) -> bool:
        return 0 < count <= len(self._chain) and self._chain[count - 1] == chain

    @cached_property
    def latest(self) -> bool:
        """Whether the conversation's latest reply is Qwen Code's. Never with QWEN_PROXY_HANDOFF=off: nobody is to act on it then."""
        return (handoff.enabled(moves=True) and self._home[0] is not None
                and moving.HOMES.latest(self._turn.group, self._turn._messages) == CODE)

    @property
    def _known_most(self) -> int | None:
        return self.kept.most if self.kept.model == router.wanted(self._turn._body).model else None

    # -- from Qwen Code to the web ------------------------------------------------------------

    def leaves(self, leaving: Leaving) -> None:
        """Give ``leaving`` what there is on this side: the summary the conversation has, and who can write one. Nothing is asked."""
        self._knows(leaving)
        leaving.beside = self._beside
        # The old chat was asked by this request or is writing for another one: never twice.
        leaving.writers = [self._shared(writer) if writer.name in self.kept.begun else writer for writer in leaving.writers
                           if writer.name in self.kept.begun or writer.name not in self._used]
        if self.latest:
            leaving.writers += self._writers()

    def _knows(self, leaving: Leaving) -> None:
        known = self.known
        if known is not None and (leaving.known is None or leaving.known.tail < known.tail):
            leaving.known = known

    async def arrives(self, ready: moving.Prepared) -> None:
        """For the group's only web account, to which no ``Moving`` takes the turn. It gets the whole history without a summary, and
        also when nobody said how much its model takes."""
        chat, web = ready.chat, self._turn._chosen.web
        if not (ready.use_cache and not chat.parent_id and handoff.enabled(moves=True) and (self._turn.troubles or self.latest)
                and known_window(chat.model, web.live, get_settings()) and not moving._has_chat(ready)):
            return
        ready.chat = chat = replace(chat, sends=self.budget)
        leaving = Leaving(chat, self.budget, web)
        self.leaves(leaving)
        more = prompt_chars(await moving._instruction(ready))
        chat.carry = handoff.or_whole(leaving.carry(handoff.web_target(web, chat, ready.backend, more=more)))

    def _writers(self, *, reserve: bool = True) -> list[Writer]:
        member = next((m for m in self._turn._members(CODE, self._turn._runtime)
                       if m.id == self._home[0] and m.enabled and not m.remote), None)
        if member is None:
            return []
        found, begun = [], self.kept.begun
        name = f"account {member.label} (Qwen Code) from its reserve"
        if reserve and (name in begun or not self.kept.asked and self._reserve_of(member) is not None):
            found.append(Writer(name, partial(self._from_the_reserve, member), account=f"{CODE}/{member.id}", extra=True))
        web = next((m for m in self._turn._webs()[1] if not m.remote and m.runtime is member.runtime.route.web), None)
        if web is not None:  # in the group, and on
            found += [Writer(f"{model} in the web chat of account {web.label}", partial(self._in_its_web_chat, member, web, model),
                             account=web.id, extra=True)
                      for model in dict.fromkeys([self._model, handoff.SUMMARY_MODEL]) if not handoff._kept_from(web.runtime, model)]
        return [self._shared(writer) for writer in found if writer.name in begun or writer.name not in self._used]

    def _shared(self, writer: Writer) -> Writer:
        """``writer``, whose summary is the conversation's: whoever needs the same one waits for it, and it goes on when nobody does."""
        async def write(leaving: Leaving, count: int, limit: int) -> Known:
            kept = self._keep()
            known, had = self.known, leaving.known
            if known is not None and (had is None or had.tail < known.tail):
                return known  # finished since this request looked
            begun = kept.begun.get(writer.name)
            if begun is None or begun.gone or not self._is_ours(begun.count, begun.chain):
                self._used.add(writer.name)
                task = asyncio.ensure_future(self._write(kept, writer, leaving, count, limit))
                _writing.add(task)
                task.add_done_callback(_writing.discard)
                task.add_done_callback(router._consume)
                begun = kept.begun[writer.name] = _Begun(task, count, self._chain[count - 1])
                if writer.chat is not None:
                    writer.chat.summary = begun
            else:
                self.begins.set()
            begun.waiting += 1
            try:
                return await asyncio.shield(begun.task)
            finally:
                begun.waiting -= 1

        return replace(writer, write=write)

    async def _write(self, kept: Kept, writer: Writer, leaving: Leaving, count: int, limit: int) -> Known:
        try:
            text = await asyncio.wait_for(writer.write(leaving, count, limit), handoff.SUMMARY_SECONDS)
            problem = rollover.summary_problem(text, leaving.tools, limit=limit)
            if problem is not None:
                raise SummaryFailed(problem)
            known = Known(text.strip(), count, rollover.task_turns(leaving.messages, count))
            kept.known, kept.chain = known, self._chain[count - 1]
            return known
        finally:
            task = asyncio.current_task()
            if (begun := kept.begun.get(writer.name)) is not None and begun.task is task:
                del kept.begun[writer.name]
            if writer.chat is not None and writer.chat.summary is not None and writer.chat.summary.task is task:
                writer.chat.summary = None

    def _keep(self) -> Kept:
        """:attr:`kept`, where the next try of this request finds it, and those next to it."""
        kept = moving.HOMES.at(self._turn.group, _BEGUN, self._turn._messages)
        if kept is None:
            kept = self.kept
            moving.HOMES.put(self._turn.group, _BEGUN, self._turn._messages, "", kept)
        self.kept = kept
        return kept

    def _reserve_of(self, member: Member) -> float | None:
        """What is left of its week (%), when only its reserve keeps turns from it; None too when that is 0 or not known."""
        model = router.wanted(self._turn._body).model
        found = None if model is None else rotation.why_not(member, Ask(model))
        left = router.fresh_pct(member.runtime.route.web.usage)
        return left if found is not None and found.event == RESERVE and left else None

    async def _from_the_reserve(self, member: Member, leaving: Leaving, count: int, limit: int) -> str:
        await self._still(member)
        if isinstance(member.runtime, CodeRuntime):
            await member.runtime.confirm()
        messages, known = leaving.messages, self.known
        if self._known_most is not None and known is not None:  # what it had of the conversation
            messages = rollover.rebuild(messages, known.text, known.tail, known.task)
        messages = await self._turn._instructed(messages)
        if self._reserve_of(member) is None:
            raise SummaryFailed("it cannot be asked any more")
        self._claim(member)
        return await member.runtime.route.summarize(
            [*messages, {"role": "user", "content": rollover.summary_prompt(rollover.summary_limit(limit))}],
            model=str(router.wanted(self._turn._body).model), effort=self._effort, tools=self._turn._body.get("tools"), history=True)

    def _claim(self, member: Member) -> None:
        """The one message of the reserve, right before it goes out: nothing may be awaited in between."""
        if self.kept.asked:
            raise SummaryFailed("its reserve was used for one already")
        self.kept.asked = True
        left = router.fresh_pct(member.runtime.route.web.usage)
        log.info("Handoff: account %s (Qwen Code) is asked for a summary: one message from its reserve (%s%% of the week left, %d%% "
                 "reserved)", member.label, "?" if left is None else f"{left:g}", router.current_reserve())

    @staticmethod
    def _at_its_reserve(member: Member) -> bool:
        """Whether a message there is one of the reserve, whoever asked for it. Also when the weekly % is not known."""
        left = router.fresh_pct(member.runtime.route.web.usage)
        return left is None or left <= router.current_reserve()

    async def _in_its_web_chat(self, member: Member, web: Member, model: str, leaving: Leaving, count: int, limit: int) -> str:
        if leaving.beside.sends is None:
            leaving.beside.sends = SendBudget(EXTRA_SENDS)
            leaving.beside.sends.stopped = self.budget.stopped  # a captcha or a block there counts for all of the request
        share = leaving.beside.sends
        if not share.left:
            raise SummaryFailed("its sends are used up")

        async def still() -> None:
            await self._still(member)
            await self._still(web)

        await still()
        web.runtime.check_usable()
        backend, request = await self._web_side(web.runtime)
        return await handoff.in_another_web_chat(
            backend, replace(request, model=model, may_send=self._sent_after(still)), leaving, count, limit, share=share)

    def _sent_after(self, may_send: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        async def sends() -> None:
            await may_send()
            self.begins.set()

        return sends

    async def _still(self, member: Member) -> None:
        """Raises once the person took ``member`` out of the group or switched it off."""
        trouble = await self._turn._taken_out(member)
        if trouble is not None:
            raise trouble.error

    # -- on Qwen Code -----------------------------------------------------------------------

    async def attempt(self, member: Member, attempt: Callable[[Mapping[str, Any]], Awaitable[Any]], request: Any = None, *,
                      stalled: bool = False) -> Any:
        """``attempt`` (``CodeRoute.attempt``) with the history as the client sent it, and once more with a summary when the gateway
        says that it is too long. Without one what it said stands. ``request`` (Starlette's): a client that leaves waits for none.
        ``stalled``: the web route stalled on this turn."""
        on = handoff.enabled(moves=True) and self._has_others(member)
        explicit = router.wanted(self._turn._body).explicit
        self._most = self._known_most
        self._made = self._as_before(member, stalled) if on else None
        found = await self._ask(attempt)
        error = found.error if isinstance(found, Unserved) else found
        if on and isinstance(error, QwenError) and too_long(error) and not self._web_takes_it(stalled):
            made = None

            async def write() -> None:
                nonlocal made
                made = await self._summarized(member, error)

            try:
                await _while_connected(request, write())
            except _ClientGone:
                raise
            except QwenError as exc:  # its own limit or login, met while it wrote
                found = exc if explicit else Unserved(classify(exc).code, rotation.event_of(exc, CODE), exc)
            if made is not None:
                self._made = made
                found = await self._ask(attempt)
        if isinstance(found, QwenError):
            raise found
        return found

    def _has_others(self, member: Member) -> bool:
        """Whether the group has another account at all. With one alone no conversation changes accounts."""
        return any(m.enabled and m.id != member.id for m in self._turn._members(CODE, self._turn._runtime)) or bool(self._turn._webs()[1])

    def served(self, member: Member) -> None:
        """``member`` has the conversation now."""
        known = self._made.known if self._made is not None else self.known
        kept = Kept(known, None if known is None else self._chain[known.tail - 1],
                    asked=self.kept.asked and self._at_its_reserve(member))  # a code/ id can stay at the reserve
        if self._made is not None:
            kept.most, kept.model = self._most, router.wanted(self._turn._body).model
        group, messages = self._turn.group, self._turn._messages
        moving.HOMES.put(group, CODE, messages, member.id, kept)
        if moving.HOMES.at(group, _BEGUN, messages) is not None:
            moving.HOMES.put(group, _BEGUN, messages, "", kept)

    async def _ask(self, attempt: Callable[[Mapping[str, Any]], Awaitable[Any]]) -> Any:
        body = self._turn._body
        try:
            return await attempt(body if self._made is None else {**body, "messages": self._made.messages})
        except QwenError as exc:
            return exc

    def _web_takes_it(self, stalled: bool) -> bool:
        """Whether a web chat can answer this turn without a summary: one that holds the conversation, or is sent the whole. An
        automatic turn goes there then, as it costs nothing and loses nothing."""
        if stalled or self._turn._web_over or router.wanted(self._turn._body).explicit:
            return False
        own, everyone = self._turn._webs()
        moves, settings = moving.web_rules(self._turn._chosen) is not None, get_settings()
        size = None
        for member in everyone:
            if member != own and not moves or rotation.why_not(member, Ask(self._model)) is not None:
                continue
            if member == own and self._has_it(member):
                return True
            if size is None:
                from ..client import new_chat_chars

                size = new_chat_chars(self._request())
            if size <= prompt_cap(self._model, member.runtime.live, settings):
                return True
        return False

    def _has_it(self, own: Member) -> bool:
        group, messages = self._turn.group, self._turn._messages
        if moving.HOMES.latest(group, messages) == BROWSER:
            return True
        found = None if own.remote else own.runtime.cache.holding(self._of(own))
        return found is not None and all(m.get("role") != "assistant" for m in messages[-found[1]:])

    def _of(self, own: Member) -> ChatRequest:
        """The turn with the login of ``own``, as its chats are kept by."""
        from ..apikey import default_login

        return replace(self._request(), account=own.runtime.id or default_login(get_settings())[0])

    def _as_before(self, member: Member, stalled: bool) -> Handoff | None:
        """The conversation with the summary it goes on with on Qwen Code; None when the whole is to be tried."""
        if self._known_most is None or not self.latest and self._web_takes_it(stalled):
            return None
        leaving, target = Leaving(self._request(), self.budget), self._target(member)
        leaving.known = self.known
        return leaving.ready(target) if target.size(leaving.messages) > target.cap else None

    async def _summarized(self, member: Member, refused: QwenError) -> Handoff | None:
        """Out of a budget of its own, whose sends are the request's too: what an automatic turn does on the web after this failed is
        asked no writer again, and has its share and its time."""
        from ..chat_cache import _Share

        explicit, began = router.wanted(self._turn._body).explicit, time.monotonic()
        budget = _Share(self.budget)
        budget.limit, budget.summary_until = self.budget.left, began + self._seconds
        own = self._turn._webs()[0]
        request, web, backend = self._request(), None, None
        if own is not None and not own.remote:  # its chat can have the conversation
            web, request = own.runtime, self._of(own)
            if not (web.captcha.pending or web.captcha.blocked):
                try:
                    backend, request = await self._web_side(web)
                except QwenError as exc:
                    log.info("account %s is not asked for a summary: %s", own.label, exc.message)
            request = replace(request, may_send=self._sent_after(partial(moving.in_group, self._turn.group, own, own)))
        leaving = Leaving(replace(request, model=self._model), budget, web, backend, any_project=True)
        self._knows(leaving)
        leaving.beside = self._beside
        leaving.writers = [self._shared(writer) for writer in leaving.writers]
        if explicit and self.latest:  # an automatic turn would miss these sends on the web
            leaving.writers += self._writers(reserve=False)  # its window is the same: what is too long here is too long there
        target = self._target(member, refused)
        self._most = target.cap
        try:
            return await handoff.hand_off(leaving, target, apart=True)
        except ConversationTooLong:
            return None
        finally:
            self._seconds = max(0.0, self._seconds - (time.monotonic() - began))
            self._beside.seconds = min(self._beside.seconds, self._seconds)

    def _target(self, member: Member, refused: QwenError | None = None) -> Target:
        """``refused``: what the gateway said of the history it was just sent, which a shorter one has to stay well below."""
        body, route = self._turn._body, member.runtime.route
        model, tools = str(router.wanted(body).model), _chars(body.get("tools") or [])
        cap = prompt_cap(model, route.web.live, get_settings())
        if self._known_most is not None:
            cap = min(cap, self._known_most)

        def size(messages: list[Any]) -> int:
            return _chars([handoff._without_files(m) for m in inline_text_files(messages)]) + tools

        if refused is not None:
            stated = _RANGE.search(refused.message)
            sent = self._made.messages if self._made is not None else self._turn._messages
            cap = min(cap, size(sent) * 3 // 4, 2 * int(stated[1]) if stated else cap)
        name = f"{model} on Qwen Code account {member.label}"
        writer = None if member.remote else self._shared(
            Writer(name, partial(self._by_itself, member, model, cap), account=f"{CODE}/{member.id}", sends=self._by_code))
        return Target(name, size, cap, cap, writer, member.runtime.device if member.remote else None)

    async def _by_itself(self, member: Member, model: str, room: int, leaving: Leaving, count: int, limit: int) -> str:
        # As text: a piece can begin with the result of a call that is in the one before it, which the gateway refuses.
        split = partial(handoff.split, leaving, count, limit, room, _chars, known=leaving.known, as_text=True)
        if self._at_its_reserve(member) and (pieces := len(split())) > 1:
            raise SummaryFailed(f"it takes {pieces} pieces, and its reserve is for one message")

        async def ask(messages: list[Any], title: str) -> str:
            await self._still(member)
            if not self._by_code.take():
                raise SummaryFailed("its sends are used up")
            if self._at_its_reserve(member):
                self._claim(member)
            self.begins.set()
            return await member.runtime.route.summarize(preprocess(messages), model=model, effort=self._effort)

        return await handoff.pieced(leaving, count, limit, room, _chars, ask, known=leaving.known, share=self._by_code, as_text=True)


def _chars(value: list[Any]) -> int:
    """About what ``value`` takes of the gateway's window, in the characters of ``model_info.reuse_limit``."""
    return prompt_chars(json.dumps(value, ensure_ascii=False)) if value else 0
