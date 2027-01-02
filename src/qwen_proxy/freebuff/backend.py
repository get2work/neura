"""One chat turn on Freebuff's page, as the chat cache asks for it (``contracts.ChatBackend.create_chat``).

Public API: FreebuffBackend, context_length.

The tools of the client go through a text protocol (``prompt``), as Freebuff's agent has its own, which work on a computer of
Freebuff's. A reply is judged by its whole text at the end: one that is not clearly calls or clearly an answer is an error, and no
tool runs.

A message that may have been sent is never sent again. Only when its answer was complete, read whole and of no use (the agent worked
with its own tools instead, or an order in it is not clear) does the conversation go once into a new chat: the old one stays that way
(seen on the page). Its own tools before a clear work order do not matter. There is no second try while a service is connected to the
account, or may be: the agent can have acted there.

A conversation that is too long for one message goes into its new chat in parts. Each is only to be kept and is confirmed with a word; the
last one has the question. Freebuff shortens a chat by itself once it holds too much, and says so only in numbers: so after each part
Neura goes by what the chat holds, and ends the request before that happens. When it ends halfway nothing goes on by itself, and there is
no second try, as all parts would be sent again.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

from .. import timing
from ..contracts import (ChatRequest, ContentEvent, DoneEvent, Message, OpenAITool, ReasoningEvent, StreamEvent, ToolCall,
                         ToolCallsEvent, UsageEvent)
from ..errors import ConversationTooLong, InvalidRequest, ProjectNotFound, QwenError, TransportError, UpstreamTimeout
from ..providers.errors import ProviderError
from ..providers.schema import check_arguments, compile_schema
from ..settings import get_settings
from ..tools import _function, looks_like_tool_refusal, tool_names
from . import prompt as prompts
from .page import Finished, FreebuffError, FreebuffPage, NotSent, ended, trouble
from .prompt import ToolNames
from .session import FreebuffSession
from .stream import Delta, NativeTool

__all__ = ["FreebuffBackend", "context_length"]

log = logging.getLogger(__name__)

# Measured on the real page on 2027-01-01: all that was asked was still known at 261,000 tokens, and at 300,000 Freebuff shortens the chat.
CONTEXT = 256_000
SHORTENS_AT = 300_000  # until the chat itself says it
OWN = 11_000           # what Freebuff puts before a conversation
RESERVE = 20_000       # for the answer, the thinking before it and what an estimate misses
MOST_PARTS = 8
PARTS_WAIT = 240.0     # for all confirmations together, or as long as one answer may take


def context_length() -> int:
    """The tokens of a conversation that can be sent, for the catalog."""
    return min(CONTEXT, MOST_PARTS * get_settings().freebuff_max_chars // 4)


def _tokens(text: str) -> float:
    """About how many tokens ``text`` has: plain English 4.0 characters for one (measured), code fewer, other scripts about two."""
    plain = len(text.encode("ascii", "ignore"))
    return plain / 4 + (len(text) - plain) / 2


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _offered(tools: list[OpenAITool] | None) -> list[OpenAITool]:
    """The function tools that have a name; others are left out, as on the way to Qwen."""
    found = [tool for tool in tools or () if isinstance(tool, dict) and tool.get("type", "function") == "function" and tool_names([tool])]
    if len(tool_names(found)) != len(found):
        raise InvalidRequest("two tools have the same name")
    return found


class _Unusable(Exception):
    """A complete answer that is of no use: the agent worked with its own tools or refused those of the request, or an order in it is not
    clear."""


def _has_calls(messages: list[Message]) -> bool:
    return any(message.get("role") in ("tool", "function") or message.get("tool_calls") or message.get("function_call") for message in messages)


def _bad_calls(why: str) -> FreebuffError:
    return FreebuffError("freebuff_invalid_calls", f"Freebuff's reply asked for tools in a way that is not clear: {why}. No tool was run.", 502, sent=True)


def _second(exc: QwenError) -> FreebuffError:
    """The second try failed before its message went out, but the first message was sent."""
    error = FreebuffError(exc.code, "Freebuff got this request, but its answer was of no use. A second try in a new chat was not sent: "
                          + exc.message.replace(" Nothing was sent.", ""), exc.http_status, sent=True)
    error.usable_at = getattr(exc, "usable_at", None)
    return error


def _too_long(why: str) -> ConversationTooLong:
    return ConversationTooLong(f"This conversation is too long for Freebuff: {why} Start a new conversation or shorten this one. Nothing was sent.")


def _halfway(exc: QwenError, reached: int, parts: int) -> QwenError:
    """``exc`` ended a conversation that goes in parts. A program's own retry would send all of them again."""
    uncertain = getattr(exc, "uncertain", False)
    if not reached and not uncertain and not getattr(exc, "no_retry", False):
        return exc
    said = exc.message.replace(" Nothing was sent.", "").replace(", so nothing was sent", "")
    sent = getattr(exc, "sent", False)
    gone = reached + sent
    said += ((f" All {parts} parts" if gone == parts else f" {gone} of the {parts} parts") + " of this conversation were sent"
             + (", and perhaps one more." if uncertain and not sent else ".") + " Another try sends all of them again.")
    if isinstance(exc, ConversationTooLong):
        error: Any = ConversationTooLong(said)
        error.no_retry = True
    else:
        error = FreebuffError(exc.code, said, exc.http_status, uncertain=uncertain, sent=True)
        error.usable_at = getattr(exc, "usable_at", None)
    return error


class FreebuffBackend:
    def __init__(self, session: FreebuffSession) -> None:
        self.session = session
        self._held: dict[str, tuple[int, int]] = {}  # chat -> the tokens it holds, and at how many it is shortened
        # Length and hash of conversations that turned out to be too long after some parts -> the length of their tools.
        self._unfit: dict[tuple[int, str], int] = {}

    async def create_chat(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        clock = timing.current()
        clock.attempt()
        try:
            async with contextlib.aclosing(self._turn(request, clock)) as events:
                async for event in events:
                    yield event
        except QwenError as exc:
            self.session.note_error(exc)
            log.warning("a request to Freebuff failed: %s", exc.code)
            raise
        finally:
            clock.end()

    async def _turn(self, request: ChatRequest, clock: timing.Timing) -> AsyncIterator[StreamEvent]:
        tools = _offered(request.tools)
        names = ToolNames(tool_names(tools))
        whole = replace(request, messages=request.history or request.messages, followup=False, conversation_id=None, parent_id=None)
        chat, prompt, full = request.conversation_id or "", None, False
        if request.followup:
            prompt = self._prompt(request, tools, names)
            held, most = self._held.get(chat, (0, SHORTENS_AT))
            full = held + 1.2 * _tokens(self._text(request, tools, names)) + RESERVE > most
        # A conversation that is too long opens no window.
        parts = self._parts(whole, tools, names) if prompt is None or full else []
        # A new chat can have room for it: the old one also holds what goes around each message, and Freebuff's own work.
        if full and len(parts) > 1 and OWN + (size := sum(map(_tokens, parts))) + RESERVE > most:
            raise _too_long(f"it has about {size:,.0f} tokens, and a chat holds about {context_length():,} of it whole.")
        async with self.session.turn() as page:
            if (state := await self.session.look(page, back=True)).state != "ready":
                raise trouble(state)
            if tools or _has_calls(whole.messages):  # also without tools, results can hold words that were meant for an agent
                await self.session.check_connected(page)
            if request.followup:
                left = ("has no room for a new message of this length" if prompt is None else
                        "is nearly as long as Freebuff lets one get" if full else
                        "is gone or was continued in its window" if not await page.open_chat(chat, last_message=request.parent_id or "") else "")
                if left:
                    parts = parts or self._parts(whole, tools, names)
                    log.info("Freebuff chat %s %s; the whole conversation goes into a new one", chat, left)
                    if request.on_leave is not None:
                        request.on_leave(chat, "rejected")
                    prompt = None
            if prompt is None:
                await self._new_chat(page, request.project_id)
                if len(parts) > 1:
                    try:
                        async with contextlib.aclosing(self._in_parts(page, parts, tools, names, clock)) as events:
                            async for event in events:
                                yield event
                    except ConversationTooLong:
                        text = self._history(whole, names)
                        self._unfit[len(text), _hash(text)] = len(prompts.write([], tools, names))
                        while len(self._unfit) > 64:
                            del self._unfit[next(iter(self._unfit))]
                        raise
                    return
                [prompt] = parts
                kept = False
            else:
                kept = request.followup

            def again() -> bool:
                # Nothing is connected for certain: then the agent cannot have acted anywhere but on its own empty computer. And not when
                # the whole conversation would have to go in parts, each of which is a message.
                return bool(tools) and self.session.connected == () and self._prompt(whole, tools, names, again=True) is not None

            try:
                async with contextlib.aclosing(self._exchange(page, prompt, tools, names, clock, again=again)) as events:
                    async for event in events:
                        yield event
                return
            except _Unusable:
                log.info("Freebuff's answer does not use the tools of the request as it should; the conversation goes once into a new chat")
            if kept and request.on_leave is not None:
                request.on_leave(chat, "rejected")
            try:
                prompt = self._prompt(whole, tools, names, again=True) or ""
                await self._new_chat(page, request.project_id)
                clock.attempt()
                async with contextlib.aclosing(self._exchange(page, prompt, tools, names, clock)) as events:
                    async for event in events:
                        yield event
            except (TransportError, UpstreamTimeout):
                page.posted = True  # the first message was sent, and the session says so
                raise
            except QwenError as exc:
                raise exc if getattr(exc, "no_retry", False) else _second(exc) from None

    def _prompt(self, request: ChatRequest, tools: list[OpenAITool], names: ToolNames, *, again: bool = False) -> str | None:
        """The one text that Freebuff gets for ``request``; None: it is too long for one message."""
        text = self._text(request, tools, names, again=again)
        return text if prompts.units(text) <= get_settings().freebuff_max_chars else None

    def _text(self, request: ChatRequest, tools: list[OpenAITool], names: ToolNames, *, again: bool = False) -> str:
        return prompts.write(request.messages, tools, names, followup=request.followup, again=again, instructions=self._told(request))

    def _history(self, whole: ChatRequest, names: ToolNames) -> str:
        return prompts.history(whole.messages, names, instructions=self._told(whole))

    def _told(self, request: ChatRequest) -> str:
        return self.session.store.instructions.get(request.project_id or "", "")

    def _parts(self, whole: ChatRequest, tools: list[OpenAITool], names: ToolNames) -> list[str]:
        """The messages for a whole conversation in a new chat. Raises when it certainly does not fit; whether it does is only known from
        what the chat holds after the first part."""
        most = get_settings().freebuff_max_chars
        parts = prompts.parts(whole.messages, tools, names, most, instructions=self._told(whole))
        if not parts:
            raise _too_long(f"its tools alone fill a message of {most:,} characters.")
        if len(parts) > MOST_PARTS or len(parts) > 1 and OWN + 0.8 * sum(map(_tokens, parts)) + RESERVE > SHORTENS_AT:
            raise _too_long(f"it has {sum(map(len, parts)):,} characters, and a chat holds about {context_length():,} tokens of it, in at most "
                            f"{MOST_PARTS} messages of {most:,} characters.")
        if len(parts) > 1 and self._unfit:
            text, size = self._history(whole, names), len(prompts.write([], tools, names))
            # It has only grown since, and with fewer tools it can fit.
            if any(length <= len(text) and least <= size and _hash(text[:length]) == known for (length, known), least in self._unfit.items()):
                raise _too_long("that showed when it was sent before.")
        return parts

    async def _in_parts(self, page: FreebuffPage, parts: list[str], tools: list[OpenAITool], names: ToolNames,
                        clock: timing.Timing) -> AsyncIterator[StreamEvent]:
        """A whole conversation into the new chat that is open. Only the answer to the last part is given on, and only its calls count."""
        log.info("a conversation of %d characters goes to Freebuff in %d parts", sum(map(len, parts)), len(parts))
        reached = 0
        try:
            until = time.monotonic() + max(get_settings().freebuff_timeout, PARTS_WAIT)
            held = sent = 0.0
            for number, part in enumerate(parts[:-1], 1):
                done = await self._keep(page, part, number, len(parts), until, clock)
                reached = number
                if done.compactions or done.context <= held:
                    log.warning("Freebuff shortened a chat at part %d of %d", number, len(parts))
                    raise _too_long("Freebuff began to shorten it.")
                held, sent = done.context, sent + _tokens(part)
                # The text itself shows how many characters make a token in it.
                rest = sum(map(_tokens, parts[number:])) * max(0.5, (held - OWN) / sent)
                if held + rest + RESERVE > (done.compacts_at or SHORTENS_AT):
                    log.info("a conversation does not fit: %d tokens after part %d of %d, about %d to go", held, number, len(parts), rest)
                    raise _too_long(f"it has about {held - OWN + rest:,.0f} tokens, and a chat holds about {context_length():,} of it whole.")
                if not await page.open_chat(done.chat_id, last_message=done.message_id):
                    if (state := await self.session.look(page)).state != "ready":
                        raise trouble(state)
                    raise NotSent("Freebuff's window is not in the chat of this conversation any more, or somebody went on in it. Nothing was "
                                  "sent.", code="freebuff_busy")
            async with contextlib.aclosing(self._exchange(page, parts[-1], tools, names, clock, parts=len(parts))) as events:
                async for event in events:
                    yield event
        except QwenError as exc:
            if isinstance(exc, (TransportError, UpstreamTimeout)):  # its text can hold what DevTools said of the page
                log.warning("Freebuff's window: %s", type(exc).__name__)
                exc = FreebuffError("freebuff_window", "Freebuff's window was closed or does not answer.", 503, uncertain=page.posted)
            raise _halfway(exc, reached, len(parts)) from None

    async def _keep(self, page: FreebuffPage, part: str, number: int, parts: int, until: float, clock: timing.Timing) -> Finished:
        """Send a part that is only to be kept."""
        left = min(get_settings().freebuff_timeout, until - time.monotonic())
        if left <= 0:
            raise FreebuffError("freebuff_timeout", "Freebuff took too long to confirm the parts of this conversation.", 504)
        done: Finished | None = None
        async with contextlib.aclosing(self._reply(page, part, left, clock)) as reply:
            async for item in reply:
                if isinstance(item, Finished):
                    done = item
        assert done is not None
        if not done.exact or done.native is not None or not prompts.confirmed(done.text, number):
            raise FreebuffError("freebuff_part", f"Freebuff did not confirm part {number} of {parts} of this conversation as it was asked to, so "
                                "the rest was not sent.", 502, sent=True)
        if not done.context:
            raise FreebuffError("freebuff_part", "Freebuff does not say how much its chat holds, so Neura cannot tell whether all of this "
                                "conversation fits.", 502, sent=True)
        return done

    async def _reply(self, page: FreebuffPage, prompt: str, timeout: float, clock: timing.Timing) -> AsyncIterator[Delta | NativeTool | Finished]:
        """Send a message and give what comes back, with its end as the last. What nobody waits for any more is stopped."""
        finished = False
        try:
            await page.send(prompt)
            clock.send()
            async with contextlib.aclosing(page.reply(timeout)) as reply:
                async for item in reply:
                    finished = finished or isinstance(item, Finished)
                    yield item
            if not finished:
                raise FreebuffError("freebuff_unclear", "Freebuff's answer has no end.", 502, uncertain=True)
        except BaseException:
            if page.posted:
                await ended(self._stop(page))
                page.posted = True  # also when it was stopped: the session tells from it whether the message may have been sent
            raise

    async def _new_chat(self, page: FreebuffPage, project: str | None) -> None:
        await page.select_mode("chat")
        if project is None:
            await page.new_chat()
            return
        found = await page.open_project(project, create=project.casefold() in {name.casefold() for name in get_settings().projects_allowed})
        if found is None:
            raise ProjectNotFound(f"Freebuff has no project {project!r}, and it is not in QWEN_PROJECTS_ALLOWED, so Neura does not make it")
        self.session.projects[project] = found.files

    async def _exchange(self, page: FreebuffPage, prompt: str, tools: list[OpenAITool], names: ToolNames, clock: timing.Timing, *,
                        again: Callable[[], bool] = lambda: False, parts: int = 1) -> AsyncIterator[StreamEvent]:
        """Send the message and read its answer. Without tools the text goes on as it comes, with them it is held to the end.
        ``again``: whether an answer of no use may be asked for once more (:class:`_Unusable`). ``parts``: how many messages carried the
        conversation, this one as the last."""
        finished: Finished | None = None
        thought: list[str] = []
        async with contextlib.aclosing(self._reply(page, prompt, get_settings().freebuff_timeout, clock)) as reply:
            async for item in reply:
                if isinstance(item, Finished):
                    finished = item
                elif isinstance(item, Delta):
                    event = ReasoningEvent(item.text) if item.thinking else ContentEvent(item.text)
                    clock.chunk([event])
                    if item.thinking:
                        thought.append(item.text)
                    if item.thinking or not tools:
                        yield event
        assert finished is not None
        if finished.run is not None and finished.run.model:
            self.session.model = finished.run.model
        if not finished.exact:
            log.warning("Freebuff has the message with other characters than Neura sent")
        if finished.compactions:
            log.warning("Freebuff shortened a chat before this answer (%d tokens now); it is not continued", finished.context)
            if parts > 1:
                error: Any = _too_long("Freebuff shortened it before the answer.")
                error.sent = error.no_retry = True
                raise error
        try:
            calls = self._calls(finished, tools, names) if tools else []
        except FreebuffError:
            if finished.exact and again():
                raise _Unusable from None
            raise
        content = "" if calls else finished.text
        if tools and not calls and (finished.native is not None or self._refuses(finished, "".join(thought), names.tools(tools))):
            if again():
                raise _Unusable
            if finished.native is not None:
                # Its answer is about its own computer: passed on, it would read as one about this one.
                raise FreebuffError("freebuff_own_tools", "Freebuff's agent worked with its own tools, which cannot reach this computer, "
                                    "instead of those of the request. No tool was run here. Fewer tools in one request can help.", 502, sent=True)
        if not content.strip() and not calls:
            raise FreebuffError("freebuff_empty", "Freebuff's answer is empty.", 502, uncertain=True, sent=True)
        if finished.usage is not None:
            yield UsageEvent(*(finished.usage.get(name, 0) for name in ("input_tokens", "output_tokens", "total_tokens")))
        if tools and content.strip():
            yield ContentEvent(content)
        if calls:
            clock.tool_calls = len(calls)
            yield ToolCallsEvent(tuple(calls))
        # Without a figure for what it holds nobody knows when it is full.
        reusable = bool(finished.chat_id) and finished.exact and not finished.compactions and finished.context > 0
        if reusable:
            self._held[finished.chat_id] = finished.context, finished.compacts_at or SHORTENS_AT
            while len(self._held) > 256:
                del self._held[next(iter(self._held))]
        yield DoneEvent(finished.chat_id, finished.message_id, reusable, model=finished.run.model if finished.run is not None else None)

    async def _stop(self, page: FreebuffPage) -> None:
        """The client left, or the answer cannot be used: it does not go on for nobody."""
        try:
            if not await page.stop():
                log.warning("An answer that nobody waits for may still run in Freebuff's window")
        except QwenError as exc:
            log.info("Freebuff's answer could not be stopped: %s", type(exc).__name__)

    @staticmethod
    def _refuses(finished: Finished, thought: str, tools: list[OpenAITool]) -> bool:
        offered = tool_names(tools)
        return looks_like_tool_refusal(finished.text, thought, offered)

    def _calls(self, finished: Finished, tools: list[OpenAITool], names: ToolNames) -> list[ToolCall]:
        """The calls that the whole reply is, each checked, under the client's names."""
        calls = prompts.read(finished.text, tools, names)
        if calls is None:
            return []
        if not calls:
            raise _bad_calls("a call is damaged, is not offered, or is not the whole reply and may be an example")
        if not finished.exact:
            raise _bad_calls("Freebuff got the message with other characters than Neura sent")
        for call in calls:
            [tool] = [tool for tool in tools if _function(tool)["name"] == names.back(call.name)]
            self._check(_function(tool).get("parameters"), call)
        return [ToolCall(names.back(call.name), call.arguments, call.id) for call in calls]

    @staticmethod
    def _check(schema: Any, call: ToolCall) -> None:
        try:
            validator = compile_schema(schema if isinstance(schema, dict) else {"type": "object"}, False)
        except ProviderError:
            return  # a schema that Neura cannot check with; the client checks its own tools
        try:
            check_arguments(validator, call.arguments)
        except ProviderError:
            raise _bad_calls("the arguments do not match the tool's schema") from None
