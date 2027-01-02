"""One local inference request, with the same answer checks for JSON and SSE."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse

from .. import timing
from ..contracts import ContentEvent, ReasoningEvent
from ..providers import protocol
from ..providers.adapter import Turn
from ..providers.errors import ProviderError
from ..providers.schema import check_arguments
from ..server import eventlog
from ..server.errors import sse_error_frame
from ..tools import _valid_strings
from .compatibility import meets, minimum
from .config import Config
from .messages import Prepared, prepare
from .service import LocalService
from .stream import generated_tool
from .transport import complete

_MAX_BUFFERED = 16 * 1024 * 1024
_TRUNCATION = ("truncated", "prompt_truncated", "truncated_prompt", "input_truncated", "context_truncated",
               "truncated_tokens", "tokens_truncated", "prompt_tokens_truncated", "context_shifted")


def _invalid() -> ProviderError:
    return ProviderError("local_response", "Invalid or incomplete local completion.", uncertain=True)


def _check(part: Any) -> None:
    if (not isinstance(part, dict) or part.get("error") is not None or part.get("partial")
            or part.get("function_call") is not None or part.get("refusal")):
        raise _invalid()


def _check_context(value: dict) -> None:
    # Inspect envelopes, not user-controlled JSON inside generated text or function arguments.
    sections = [value]
    choices = value.get("choices")
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        sections.append(choices[0])
    for section in sections:
        if any(section.get(key) for key in _TRUNCATION):
            raise ProviderError("local_context", "The local server reported truncated input or context. "
                                "Increase the context or shorten the request.", uncertain=True)
        for key in ("usage", "prompt_tokens_details", "timings", "metadata", "stats", "message", "delta"):
            part = section.get(key)
            if isinstance(part, dict):
                sections.append(part)


def _usage(value: Any) -> dict:
    if not isinstance(value, dict):
        raise _invalid()
    prompt, completion = value.get("prompt_tokens"), value.get("completion_tokens")
    if any(type(n) is not int or not 0 <= n <= 2**31 - 1 for n in (prompt, completion)):
        raise _invalid()
    total = value.get("total_tokens", prompt + completion)
    if type(total) is not int or total != prompt + completion:
        raise _invalid()
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}


@dataclass
class _Call:
    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)

    def add(self, item: dict) -> None:
        if item.keys() - {"index", "type", "id", "function"} or item.get("type", "function") != "function":
            raise _invalid()
        if (key := item.get("id")) is not None:
            if self.id or not isinstance(key, str) or not key.strip() or not key.isprintable():
                raise _invalid()
            self.id = key
        fn = item.get("function", {})
        if not isinstance(fn, dict) or fn.keys() - {"name", "arguments"}:
            raise _invalid()
        if (name := fn.get("name")) is not None:
            if self.name or not protocol._name(name):
                raise _invalid()
            self.name = name
        if (arg := fn.get("arguments")) is not None:
            if not isinstance(arg, str):
                raise _invalid()
            self.arguments.append(arg)


def _validated(calls: list[_Call], request: Prepared, key: str) -> list[dict]:
    # IDs are part of the history returned to us next turn. Never silently reassign one.
    ids = {call["id"] for row in request.payload["messages"] for call in row.get("tool_calls", [])}
    seen = set()
    result = []
    for call in calls:
        if (not call.id or call.id in ids or call.name not in request.catalog
                or request.named and call.name != request.named):
            raise _invalid()
        ids.add(call.id)
        raw = "".join(call.arguments)
        args = protocol.decode_arguments(raw)
        check_arguments(request.catalog[call.name][1], args)
        identity = call.name, protocol._identity(args)
        if identity in seen or key and any(key in s for s in (call.id, call.name, raw, json.dumps(args))):
            raise _invalid()
        seen.add(identity)
        result.append({"id": call.id, "type": "function", "function": {"name": call.name, "arguments": raw}})
    return result


class _Answer:
    def __init__(self, prepared: Prepared, model: str, text: bool, key: str) -> None:
        self.request = prepared
        self.stream = prepared.payload["stream"]
        self.buffered = not self.stream or prepared.mode != "none" or prepared.structured
        self.text = text
        self.key = key
        kind = "chat.completion.chunk" if self.stream else "chat.completion"
        self.base = {"id": ("cmpl-" if text else "chatcmpl-") + uuid.uuid4().hex,
                     "object": "text_completion" if text else kind, "created": int(time.time()), "model": model}
        self.clock = timing.current()
        self.usage: dict = {}
        self.reported: dict | None = None  # the same as the server told it, with what it says of its cache
        self.calls: list[_Call] = []
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.retained = 0
        self.has_text = False
        self.pending: dict[str, str] = {}
        self.turn_id = ""
        self.finish: str | None = None

    def _tools(self, calls: list) -> None:
        if self.request.mode == "none":
            raise _invalid()
        indexes = set()
        for pos, item in enumerate(calls):
            _check(item)
            index = item.get("index") if self.stream else item.get("index", pos)
            if (type(index) is not int or not 0 <= index <= len(self.calls) or index in indexes
                    or not self.stream and index != pos or index and not self.request.parallel):
                raise _invalid()
            indexes.add(index)
            if index == len(self.calls):
                self.calls.append(_Call())
            self.calls[index].add(item)

    def _piece(self, obj: dict) -> dict:
        _check(obj)
        _check_context(obj)
        if self.request.mode != "none":
            turn = obj.get("id")
            if isinstance(turn, str) and turn.strip() and turn.isprintable():
                opaque = "chatcmpl-" + hashlib.sha256(turn.encode()).hexdigest()
                if self.turn_id and opaque != self.turn_id:
                    raise _invalid()
                self.turn_id = opaque
        choices = obj.get("choices", [])
        if any(obj.get(k) is not None for k in ("tool_calls", "message", "delta")):
            raise _invalid()
        if obj.get("usage") is not None:
            if self.usage:
                raise _invalid()
            usage = _usage(obj["usage"])
            self.reported = obj["usage"]
            if (usage["total_tokens"] > self.request.context
                    or usage["completion_tokens"] > self.request.payload["max_tokens"]):
                raise ProviderError("local_context", "The local server exceeded the context or output limit.",
                                    uncertain=True)
            self.usage = usage
        if choices == [] and self.stream and self.finish and obj.get("usage") is not None:
            return {}
        if self.finish or not isinstance(choices, list) or len(choices) != 1:
            raise _invalid()
        choice = choices[0]
        _check(choice)
        index = choice.get("index", 0)
        if (type(index) is not int or index != 0 or choice.get("text") is not None
                or choice.get("tool_calls") is not None):
            raise _invalid()
        self.finish = choice.get("finish_reason")
        if self.finish not in (None, "stop", "length", "tool_calls") or not self.stream and not self.finish:
            raise _invalid()
        if choice.get("message" if self.stream else "delta") is not None:
            raise _invalid()
        part = choice.get("delta", {} if self.finish else None) if self.stream else choice.get("message")
        _check(part)
        if part.get("role", "assistant") != "assistant" or part.get("tool_call_id") is not None:
            raise _invalid()
        content, reasoning, calls = part.get("content"), part.get("reasoning_content"), part.get("tool_calls")
        if part.get("reasoning") is not None:
            if reasoning is not None and reasoning != part["reasoning"]:
                raise _invalid()
            reasoning = part["reasoning"]
        if (any(v is not None and (not isinstance(v, str) or not _valid_strings(v)) for v in (content, reasoning))
                or calls is not None and not isinstance(calls, list)):
            raise _invalid()
        events = []
        if reasoning:
            events.append(ReasoningEvent(reasoning))
        if content:
            self.has_text = self.has_text or bool(content.strip())
            events.append(ContentEvent(content))
        if self.stream:
            self.clock.chunk(events, answering=generated_tool(calls))
            if self.buffered:
                self.retained += len((content or "").encode()) + len((reasoning or "").encode())
                if calls:
                    self.retained += len(json.dumps(calls, ensure_ascii=False).encode())
                if self.retained > _MAX_BUFFERED:
                    raise _invalid()
        else:
            self.clock.answer_chars += len(content or "")
            self.clock.reasoning_chars += len(reasoning or "")
        if calls:
            self._tools(calls)
        delta = {}
        fields = (("reasoning_content", reasoning, self.reasoning), ("content", content, self.content))
        for field, value, parts in fields:
            if not value or self.text and field == "reasoning_content":
                continue
            if self.buffered:
                parts.append(value)
            elif safe := self._safe_piece(field, value):
                delta[field] = safe
        return delta

    def _safe_piece(self, field: str, value: str) -> str:
        if not self.key:
            return value
        # Keep possible key prefixes across events, even when reasoning and text interleave.
        value = self.pending.get(field, "") + value
        if self.key in value:
            raise _invalid()
        cut = max(0, len(value) - len(self.key) + 1)
        while not self.key.startswith(value[cut:]):
            cut += 1
        self.pending[field] = value[cut:]
        return value[:cut]

    def _message(self) -> dict:
        text = "".join(self.content) if self.buffered else self.pending.get("content", "")
        reasoning = "".join(self.reasoning) if self.buffered else self.pending.get("reasoning_content", "")
        if not self.finish or self.key and (self.key in text or self.key in reasoning):
            raise _invalid()
        message = {"role": "assistant", "content": text}
        if reasoning:
            message["reasoning_content"] = reasoning
        if self.calls:
            if self.has_text or self.finish != "tool_calls":
                raise _invalid()
            batch = _validated(self.calls, self.request, self.key)
            self.clock.tool_calls = len(batch)
            # An empty id lets the MCP agent deduplicate by batch when no provider turn ID exists.
            self.base["id"] = self.turn_id
            return {**message, "content": None, "tool_calls": batch}
        if self.finish == "tool_calls" or self.request.mode == "required" or not self.has_text:
            raise _invalid()
        if self.request.structured:
            if self.finish != "stop":
                raise _invalid()
            obj = protocol.decode_arguments(text)
            if self.key and self.key in json.dumps(obj):
                raise _invalid()
            if self.request.validator is not None:
                check_arguments(self.request.validator, obj)
        # A textual pseudo-call is never a substitute for a native batch. No parser or repair fallback.
        if self.request.mode != "none" and (protocol._MARKUP.search(text.strip())
                                            or protocol._CALL_KEY.search(text) and protocol._ARGS_KEY.search(text)):
            raise _invalid()
        return message

    def _choice(self, part: dict, finish: str | None = None) -> dict:
        choice = {"index": 0, "finish_reason": finish}
        if self.text:
            choice.update(text=part.get("content", ""), logprobs=None)
        else:
            choice["delta" if self.stream else "message"] = part
        return {**self.base, "choices": [choice]}

    def _role(self) -> dict:
        return self._choice({"role": "assistant", "content": ""})

    async def output(self, url: str, config: Config, service: LocalService) -> AsyncIterator[dict]:
        ok = went = False
        clock = self.clock
        clock.attempt()
        clock.send()
        try:
            if not self.text and not self.buffered:
                yield self._role()
            kwargs = {"api_key": self.key} if self.key else {}
            if self.stream:
                kwargs.update(prompt_timeout=config.prompt_timeout, first_token_timeout=config.first_token_timeout,
                              idle_timeout=config.idle_timeout)
            source = complete(url, self.request.payload, timeout=config.timeout, stream=self.stream, **kwargs)
            went = True
            async with aclosing(source):
                async for obj in source:
                    piece = self._piece(obj)
                    if piece:
                        yield self._choice(piece)
            message = self._message()
            clock.finish_reason = self.finish
            if self.usage:
                eventlog.note(tokens={"prompt": self.usage["prompt_tokens"],
                                      "completion": self.usage["completion_tokens"]})
            if not self.stream:
                yield {**self._choice(message, self.finish), "usage": self.usage or None}
            else:
                if self.buffered and not self.text:
                    yield self._role()
                delta = {k: v for k, v in message.items() if k != "role" and v}
                if self.calls:
                    delta["tool_calls"] = [{"index": i, **call} for i, call in enumerate(message["tool_calls"])]
                if delta:
                    yield self._choice(delta)
                yield self._choice({}, self.finish)
                if self.usage and self.request.include_usage:
                    yield {**self.base, "choices": [], "usage": self.usage}
            ok = True
        except ProviderError as exc:
            if exc.code.startswith("local_"):
                went = went and exc.uncertain  # else there was no connection, or the server refused it
                raise
            raise _invalid() from None
        except Exception:
            raise _invalid() from None
        finally:
            clock.end()
            if went:
                eventlog.note_use(self.reported)
            # A single JSON reply tells us only the total latency, never when generation began.
            first = min((t for t in (clock.answered, clock.thought) if t is not None), default=None)
            first_ms = round((first - clock.sent) * 1000) if self.stream and first is not None else None
            service.record(model=self.base["model"], duration_ms=round((clock.ended - clock.sent) * 1000),
                           first_ms=first_ms, prompt=self.usage.get("prompt_tokens"),
                           completion=self.usage.get("completion_tokens"), ok=ok)


async def _connected(receive, work):
    # The request body is already read. Watch disconnect even while awaiting a silent server (ASGI 2.4 too).
    leaving = asyncio.create_task(receive())
    running = asyncio.create_task(work)
    try:
        await asyncio.wait((running, leaving), return_when=asyncio.FIRST_COMPLETED)
        if not running.done() and not leaving.exception() and leaving.result().get("type") == "http.disconnect":
            return None
        return await running
    finally:
        for task in (running, leaving):
            task.cancel()
        await asyncio.gather(running, leaving, return_exceptions=True)


class _Stream(StreamingResponse):
    async def __call__(self, scope, receive, send) -> None:
        # If the client leaves during send(), the generator is suspended at a yield, not awaiting upstream.
        async with aclosing(self.body_iterator):
            await _connected(receive, self.stream_response(send))


async def _sse(output: AsyncIterator[dict]) -> AsyncIterator[str]:
    try:
        async with aclosing(output):
            async for obj in output:
                yield f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"
    except ProviderError as exc:
        yield sse_error_frame(exc)
    yield "data: [DONE]\n\n"


async def _collect(output: AsyncIterator[dict]) -> dict:
    [obj] = [item async for item in output]
    return obj


async def respond(turn: Turn, service: LocalService) -> Response:
    eventlog.note(provider="local", backend="local")
    config, url, model = service.target()
    key = service.api_key if config.mode == "managed" else ""
    eventlog.note(model=config.model_id, model_used=config.model_id, stream=turn.body.get("stream") is True)
    try:
        prepared = prepare(turn, config, model, effective_context=getattr(service, "effective_context", None))
    except ProviderError as exc:
        if exc.code.startswith("local_"):
            raise
        raise ProviderError("local_" + exc.code, exc.message, exc.http_status) from None
    except (TypeError, ValueError, RecursionError):
        raise ProviderError("local_request", "Invalid local request.", 400) from None
    if config.mode == "managed":
        engine = service.engine
        try:
            required = minimum(engine, config, tools=prepared.uses_tools, structured=prepared.structured)
        except ValueError:
            raise ProviderError("local_build", "Unknown engine. Update the managed server in Local.", 503) from None
        if not meets(engine, service.version, required):
            raise ProviderError("local_build", f"This request requires {engine} {required} or later. "
                                "Update the managed server in Local and try again.", 503)
    headers = {"X-Local-Context-Tokens": str(prepared.context),
               "X-Local-Estimated-Prompt-Tokens": str(prepared.estimated),
               "X-Local-Max-Tokens": str(prepared.payload["max_tokens"])}
    answer = _Answer(prepared, config.model_id, turn.text, key)
    output = answer.output(url, config, service)
    if answer.stream:
        headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return _Stream(_sse(output), media_type="text/event-stream", headers=headers)
    result = await _connected(turn.request.receive, _collect(output))
    if result is None:
        raise ProviderError("local_disconnect", "The client disconnected.", 499, uncertain=True)
    return JSONResponse(result, headers=headers)
