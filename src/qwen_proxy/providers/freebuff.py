"""The provider ``freebuff``: one turn of an API client on Freebuff's own Chat page (``freebuff``).

Only a request that names ``freebuff/chat`` gets here. It is no backup for another model, and nothing is a backup for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from ..apikey import looks_like_api_key
from ..chat_cache import ChatCache
from ..contracts import ChatRequest, DoneEvent, Message, StreamEvent, UsageEvent
from ..errors import InvalidRequest, ModelUnavailable
from ..freebuff.backend import FreebuffBackend, context_length
from ..freebuff.page import Finished, FreebuffPage
from ..freebuff.session import FreebuffSession
from ..projects import ProjectRef, project_from_request
from ..server import eventlog
from ..settings import get_settings
from . import scope
from .adapter import Turn
from .config import Choices
from .errors import ProviderError
from .idempotency import Idempotency

MODEL = "freebuff/chat"
_CHAT_CHARS = 1_500_000  # of one chat; how much it really holds is told by Freebuff, in tokens


def is_freebuff(model: Any) -> bool:
    return isinstance(model, str) and model.strip().startswith("freebuff/")


def check_caller(request: Request, body: dict[str, Any]) -> None:
    """The callers and the fields that a local model takes: nothing of a Qwen login."""
    from ..server.app import _trusted_caller

    if not _trusted_caller(request, reads=request.method == "GET"):
        raise ProviderError("forbidden", "Freebuff is only for this computer or a trusted WireGuard peer.", 403)
    if (any(key in body or key in request.query_params for key in ("token", "conversation_id", "parent_id"))
            or any(header in request.headers for header in ("x-qwen-account", "x-qwen-group"))
            or any(looks_like_api_key(value) for header in ("authorization", "x-api-key") for value in request.headers.getlist(header))):
        raise InvalidRequest("Freebuff does not use a Qwen login, account or conversation.")


def _only_text(messages: list[Message], body: dict[str, Any]) -> None:
    parts = [part for message in messages if isinstance(message.get("content"), list) for part in message["content"]]
    if body.get("files") or any(isinstance(part, dict) and part.get("type") not in ("text", "input_text", "output_text") for part in parts):
        raise InvalidRequest("Freebuff gets text only: no images and no files. Put files into the project in Freebuff's own window.")


def _project(request: Request, suffix: str | None, messages: list[Message]) -> ProjectRef | None:
    """The project that the request names. The default project of the settings is one of Qwen's."""
    settings = get_settings()
    found = project_from_request(header=request.headers.get("x-qwen-project"), suffix=suffix, messages=messages,
                                 settings=replace(settings, project=None, project_id=None))
    if found is not None and found.source == "prompt" and not found.creatable:
        return None  # a folder that nobody set up as a project
    return found


class _Ran:
    """What the answer says of the model, in the place of the Qwen model."""

    account = None

    def __init__(self) -> None:
        self.model: str | None = None

    def header(self, done: DoneEvent | None = None) -> dict[str, str]:
        return {}

    def fields(self) -> dict[str, str]:
        return {"freebuff_model": self.model} if self.model else {}


class _Counted(FreebuffBackend):
    """Each message counts for the token totals, a part of a conversation and a second try too, with what was reported for it."""

    async def _reply(self, page: FreebuffPage, *args: Any) -> AsyncIterator[Any]:
        done: Finished | None = None
        went = False
        try:
            async with contextlib.aclosing(super()._reply(page, *args)) as reply:
                async for item in reply:
                    if isinstance(item, Finished):
                        done, went = item, True
                    yield item
        except BaseException as exc:
            went = went or page.posted or getattr(exc, "uncertain", False)
            raise
        finally:
            if went:
                used = done.usage if done is not None else None
                eventlog.note_use(used and {**used, "input_tokens_details": {"cached_tokens": used.get("cached_tokens")}})


class FreebuffAdapter:
    id = "freebuff"
    active = 0

    def __init__(self) -> None:
        self.session = FreebuffSession()
        self.backend = _Counted(self.session)
        self.cache = ChatCache(limit=_CHAT_CHARS)
        self._keys = Idempotency()

    async def respond(self, turn: Turn, choices: Choices) -> Response:
        from ..server.app import _ChatChunks, _collect_while_connected, _flag, _messages, _only_one, _opt_str, _sse, _usage

        request, body = turn.request, turn.body
        check_caller(request, body)
        if turn.text:
            raise InvalidRequest("Use /v1/chat/completions for Freebuff.")
        model = (_opt_str(body, "model") or MODEL).strip()
        base, at, suffix = model.partition("@")
        if base != MODEL:
            raise ModelUnavailable(f"Unknown Freebuff model. There is only {MODEL}.")
        messages, stream = _messages(body), _flag(body, "stream")
        _only_one(body)
        _only_text(messages, body)
        tools = body.get("tools") or None
        if tools is not None and not isinstance(tools, list):
            raise InvalidRequest("tools must be a list")
        if body.get("tool_choice") == "none":
            tools = None
        project = _project(request, suffix if at else None, messages)
        name = project.name if project is not None else None
        eventlog.hold(scope.request_scope(turn.agent, turn.project, turn.key))
        if scope.scoped():
            from .protocol import validate_tools

            if tools:
                validate_tools(tools)
            scope.bind_turn(model, "t2t", tools, messages, project=name or "")
        eventlog.note(provider=self.id, backend=self.id, model=model, model_used=MODEL, stream=stream)
        if project is not None:
            eventlog.note(project=name, project_source=project.source)
        if turn.key:
            self._keys.claim(turn.key, body=body, agent=turn.agent, project=turn.project)
        ran = _Ran()
        events = self._events(ChatRequest(model=MODEL, messages=messages, tools=tools, account=self.id, project_id=name), ran)
        reasoning = get_settings().reasoning
        if stream:
            renderer = _ChatChunks(model, reasoning=reasoning)
            renderer.answering = ran  # type: ignore[assignment]
            return await _sse(events, renderer)
        reply = await _collect_while_connected(request, events)
        message: dict[str, Any] = {"role": "assistant", "content": reply.text or None,
                                   "reasoning_content": ("".join(reply.reasoning) or None) if reasoning else None}
        if reply.calls:
            message["tool_calls"] = [call.to_openai() for call in reply.calls]
        return JSONResponse({
            **_ChatChunks(model).base, "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if reply.calls else "stop"}],
            "usage": _usage(reply.usage), **ran.fields()})

    async def _events(self, request: ChatRequest, ran: _Ran) -> AsyncIterator[StreamEvent]:
        with eventlog.using():
            events = self.cache.chat(request, self.backend)
            try:
                async for event in events:
                    if isinstance(event, UsageEvent):
                        eventlog.note(tokens={"prompt": event.input_tokens, "completion": event.output_tokens})
                    elif isinstance(event, DoneEvent):
                        eventlog.note(chat_id=None)  # no chat of Qwen's, which the dashboard could open
                        ran.model = event.model
                        event = replace(event, conversation_id="", parent_id=None, model=None)
                    yield event
            finally:
                await events.aclose()

    def profile(self, choices: Choices) -> dict[str, Any]:
        return {"name": "Freebuff", "enabled": True, "auth": "unknown", "plan": None, "message": None, "models": [MODEL],
                "capabilities": ["chat", "tools", "stream"]}

    def cards(self) -> list[dict[str, Any]]:
        """The models for a catalog; none while Freebuff is off."""
        settings = get_settings()
        if not settings.freebuff:
            return []
        names = dict.fromkeys([*settings.projects_allowed, *settings.project_map.values(), *self.session.store.instructions,
                               *self.session.projects]) if settings.project_header and settings.list_project_models else ()
        context = context_length()
        return [{"id": model, "object": "model", "owned_by": self.id, "created": int(time.time()), "context_length": context,
                 "max_input_tokens": context, "capabilities": {"chat": True, "stream": True, "tools": True}}
                for model in (MODEL, *(f"{MODEL}@{name}" for name in names if name))]

    async def follow(self) -> None:
        """A setting changed. Off: the window goes, and with it what runs there."""
        if not get_settings().freebuff:
            await asyncio.shield(self.session.close())

    async def close(self) -> None:
        await self.session.close()
