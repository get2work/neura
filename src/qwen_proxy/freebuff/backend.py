"""One chat turn on Freebuff's page, as the chat cache asks for it (``contracts.ChatBackend.create_chat``).

Public API: FreebuffBackend.

The tools of the client go through a text protocol (``prompt``), as Freebuff's agent has its own, which work on a computer of
Freebuff's. A reply is judged by its whole text at the end: one that is not clearly calls or clearly an answer is an error, and no
tool runs.

A message that may have been sent is never sent again. Only when its answer was complete, read whole and of no use (the agent worked
with its own tools instead, or an order in it is not clear) does the conversation go once into a new chat: the old one stays that way
(seen on the page). Its own tools before a clear work order do not matter. There is no second try while a service is connected to the
account, or may be: the agent can have acted there.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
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
from .page import Finished, FreebuffError, FreebuffPage, trouble
from .prompt import ToolNames
from .session import FreebuffSession
from .stream import Delta

__all__ = ["FreebuffBackend"]

log = logging.getLogger(__name__)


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


class FreebuffBackend:
    def __init__(self, session: FreebuffSession) -> None:
        self.session = session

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
        prompt = self._prompt(request, tools, names) if request.followup else ""
        whole = replace(request, messages=request.history or request.messages, followup=False, conversation_id=None, parent_id=None)
        if not request.followup:
            self._prompt(whole, tools, names)  # one that is too long opens no window
        async with self.session.turn() as page:
            if (state := await self.session.look(page, back=True)).state != "ready":
                raise trouble(state)
            if tools or _has_calls(whole.messages):  # also without tools, results can hold words that were meant for an agent
                await self.session.check_connected(page)
            chat = request.conversation_id or ""
            if request.followup and not await page.open_chat(chat, last_message=request.parent_id or ""):
                log.info("Freebuff chat %s is gone or was continued in its window; the whole conversation goes into a new one", chat)
                if request.on_leave is not None:
                    request.on_leave(chat, "rejected")
                prompt = ""
            if not prompt:
                prompt = self._prompt(whole, tools, names)
                await self._new_chat(page, request.project_id)
            # Nothing is connected for certain: then the agent cannot have acted anywhere but on its own empty computer.
            again = bool(tools) and self.session.connected == ()
            try:
                async with contextlib.aclosing(self._exchange(page, prompt, tools, names, clock, again=again)) as events:
                    async for event in events:
                        yield event
                return
            except _Unusable:
                log.info("Freebuff's answer does not use the tools of the request as it should; the conversation goes once into a new chat")
            if request.followup and prompt and request.on_leave is not None:
                request.on_leave(chat, "rejected")
            try:
                prompt = self._prompt(whole, tools, names, again=True)
                await self._new_chat(page, request.project_id)
                clock.attempt()
                async with contextlib.aclosing(self._exchange(page, prompt, tools, names, clock, again=False)) as events:
                    async for event in events:
                        yield event
            except (TransportError, UpstreamTimeout):
                page.posted = True  # the first message was sent, and the session says so
                raise
            except QwenError as exc:
                raise exc if getattr(exc, "no_retry", False) else _second(exc) from None

    def _prompt(self, request: ChatRequest, tools: list[OpenAITool], names: ToolNames, *, again: bool = False) -> str:
        """The one text that Freebuff gets for ``request``."""
        text = prompts.write(request.messages, tools, names, followup=request.followup, again=again,
                             instructions=self.session.store.instructions.get(request.project_id or "", ""))
        most = get_settings().freebuff_max_chars
        if len(text) > most:
            raise ConversationTooLong(f"This conversation has {len(text):,} characters for Freebuff, and Neura sends at most {most:,} in one "
                                      "message. Start a new conversation or shorten this one. Nothing was sent.")
        return text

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
                        again: bool) -> AsyncIterator[StreamEvent]:
        """Send the message and read its answer. Without tools the text goes on as it comes, with them it is held to the end.
        ``again``: an answer of no use may be asked for once more (:class:`_Unusable`)."""
        finished: Finished | None = None
        thought: list[str] = []
        try:
            await page.send(prompt)
            clock.send()
            async with contextlib.aclosing(page.reply(get_settings().freebuff_timeout)) as reply:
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
            if finished is None:
                raise FreebuffError("freebuff_unclear", "Freebuff's answer has no end.", 502, uncertain=True)
        except BaseException:
            if page.posted:
                await asyncio.shield(self._stop(page))
                page.posted = True  # also when it was stopped: the session tells from it whether the message may have been sent
            raise
        if finished.run is not None and finished.run.model:
            self.session.model = finished.run.model
        if not finished.exact:
            log.warning("Freebuff has the message with other characters than Neura sent")
        try:
            calls = self._calls(finished, tools, names) if tools else []
        except FreebuffError:
            if again and finished.exact:
                raise _Unusable from None
            raise
        content = "" if calls else finished.text
        if tools and not calls and (finished.native is not None or self._refuses(finished, "".join(thought), names.tools(tools))):
            if again:
                raise _Unusable
            if finished.native is not None:
                # Its answer is about its own computer: passed on, it would read as one about this one.
                raise FreebuffError("freebuff_own_tools", "Freebuff's agent worked with its own tools, which cannot reach this computer, "
                                    "instead of those of the request. No tool was run here. Fewer tools in one request can help.", 502, sent=True)
        if not content.strip() and not calls:
            raise FreebuffError("freebuff_empty", "Freebuff's answer is empty.", 502, uncertain=True)
        if finished.usage is not None:
            yield UsageEvent(**finished.usage)
        if tools and content.strip():
            yield ContentEvent(content)
        if calls:
            clock.tool_calls = len(calls)
            yield ToolCallsEvent(tuple(calls))
        reusable = bool(finished.chat_id) and finished.exact and not finished.full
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
