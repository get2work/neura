"""Fixed native function-call checks on a managed model. No tools are connected or run."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from contextlib import aclosing

from fastapi import Request

from .. import timing
from ..providers import protocol
from ..providers.adapter import Turn
from ..providers.errors import ProviderError
from . import compatibility, messages, quality, transport, workload
from .config import Config

# Bump when changing prompts, tools, generation settings or grading.
VERSION = 1
_MAX_SECONDS = 300
_MAX_BYTES = 4096


def _object(**properties) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _tool(name: str, description: str, **properties) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
                                              "parameters": _object(**properties)}}


_LOCATION = _tool("locate_item", "Look up an item's shelf.", item={"type": "string"})
_STOCK = _tool("count_item", "Look up an item's stock count.", item={"type": "string"})
_QUOTE = _tool("quote_order", "Quote a price for an order.", item={"type": "string"},
               quantity={"type": "integer"}, express={"type": "boolean"})
_SEARCH = _tool("find_items", "Find items matching a filter.",
                filter=_object(tags={"type": "array", "items": {"type": "string"}}, limit={"type": "integer"}))
_TASKS = (
    ("Tool selection", "Use the appropriate tool once to find which shelf holds item Q7.",
     [_STOCK, _LOCATION], [("locate_item", {"item": "Q7"})]),
    ("Arguments", "Use the tool once to quote item K2, quantity 17, with express shipping disabled.",
     [_QUOTE], [("quote_order", {"item": "K2", "quantity": 17, "express": False})]),
    ("Nested JSON", "Use the tool once with a filter containing tags red then blue in that order, and limit 3.",
     [_SEARCH], [("find_items", {"filter": {"tags": ["red", "blue"], "limit": 3}})]),
    ("Multiple calls", "Check stock for items A3 and B8. Make two tool calls in the same reply, one per item.",
     [_STOCK], [("count_item", {"item": "A3"}), ("count_item", {"item": "B8"})]),
    ("Tool result", "Look up the shelf for item M5 using the tool once. Then reply with only the shelf code.",
     [_LOCATION], [("locate_item", {"item": "M5"})]),
)
CHECKS = tuple(task[0] for task in _TASKS)


def _target(worker, trial: Config) -> tuple:
    url, model, key, revision = quality._target(worker, trial)
    if (not re.fullmatch(r"[0-9a-f]{40}", revision) or not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/v1", url)
            or (getattr(worker, "effective", None) or {}).get("context", trial.context) != trial.context):
        raise ProviderError("local_benchmark", "Verify the managed model and context before testing tools.", 409)
    version = worker.version
    if not compatibility.meets(trial.engine, version, compatibility.minimum(trial.engine, trial, tools=True)):
        raise ProviderError("local_build", "Update the managed runtime before testing tool calls.", 503)
    return url, model, key, revision, version


def _message(reply: dict, prepared: messages.Prepared, key: str) -> dict | None:
    from .adapter import _Answer

    workload._check_context(reply)
    choices = reply.get("choices")
    if (reply.get("model") != prepared.payload["model"] or reply.get("object", "chat.completion") != "chat.completion"
            or not isinstance(choices, list) or len(choices) != 1 or reply.get("message") is not None):
        raise ValueError
    choice = choices[0]
    message = choice["message"]
    if (choice.get("finish_reason") not in ("stop", "tool_calls")
            or message.get("role") != "assistant" or len(json.dumps(message, ensure_ascii=False).encode()) > _MAX_BYTES):
        raise ValueError
    usage, timings = reply.get("usage"), reply.get("timings")
    for part in (reply, choice, message, usage, timings):
        if part is None:
            continue
        if (not isinstance(part, dict) or part.get("partial") or part.get("error") is not None or part.get("refusal")
                or part.get("function_call") is not None or part.get("tool_call_id") is not None
                or part.get("delta") is not None or part.get("text") is not None
                or part is not message and part.get("tool_calls") is not None):
            raise ValueError
    prompt, completion, _, _ = workload._telemetry(usage or {}, timings or {}, prepared.payload["max_tokens"])
    if usage is not None and (not prompt or not completion or prompt + completion > prepared.context):
        raise ValueError
    # Validate the envelope separately: only bad call grammar is a failed check.
    envelope = message.copy()
    calls = envelope.pop("tool_calls", None)
    answer = _Answer(prepared, prepared.payload["model"], False, key)
    answer.clock = timing.Timing()
    answer._piece({**reply, "choices": [{**choice, "message": envelope}]})
    if not calls and not answer.has_text:
        raise ValueError
    if calls is not None and not isinstance(calls, list):
        return None
    try:
        if calls:
            answer._tools(calls)
        return answer._message()
    except ProviderError as exc:
        if exc.code in ("local_response", "invalid_tool_arguments"):
            return None
        raise


def _matches(calls: list, expected: list) -> bool:
    # Ignore parallel order and object field order, but not JSON types (1, 1.0 and true differ).
    actual = []
    for call in calls:
        fn = call["function"]
        actual.append((fn["name"], protocol.decode_arguments(fn["arguments"])))
    return sorted(json.dumps(pair, sort_keys=True) for pair in actual) == sorted(
        json.dumps(pair, sort_keys=True) for pair in expected)


async def _run(worker, trial: Config, timeout: int, progress) -> dict:
    target = _target(worker, trial)
    url, model, key, _, _ = target

    async def ask(history, tools, parallel=False):
        body = {"messages": history, "tools": tools, "tool_choice": "auto", "parallel_tool_calls": parallel,
                "max_tokens": min(128, trial.max_tokens), "temperature": 0, "top_p": 1}
        turn = Turn(Request({"type": "http"}), body, "", "", None, False)
        prepared = messages.prepare(turn, trial, model)
        prepared.payload["chat_template_kwargs"] = {"enable_thinking": False}
        if target != _target(worker, trial):
            raise ValueError
        replies = transport.complete(url, prepared.payload, stream=False, timeout=timeout, api_key=key)
        async with aclosing(replies):
            reply = await anext(replies)
            if await anext(replies, None) is not None:
                raise ValueError
        if target != _target(worker, trial):
            raise ValueError
        return _message(reply, prepared, key)

    checks = {}
    for index, (name, prompt, tools, expected) in enumerate(_TASKS, 1):
        progress(f"Checking local tools {index}/{len(_TASKS)}: {name}")
        history = [{"role": "user", "content": prompt}]
        message = await ask(history, tools, len(expected) > 1)
        calls = (message or {}).get("tool_calls", [])
        passed = _matches(calls, expected)
        if passed and name == "Tool result":
            history.append({"role": "assistant", "content": None, "tool_calls": calls})
            history.append({"role": "tool", "tool_call_id": calls[0]["id"], "content": '{"shelf":"Z9-41"}'})
            final = await ask(history, tools)
            passed = ((final or {}).get("content") or "").strip(" \t\r\n") == "Z9-41"
        checks[name] = passed
    return {"mcp_checks": checks, "mcp_passed": sum(checks.values()), "mcp_total": len(checks), "mcp_version": VERSION}


async def evaluate(worker, trial: Config, *, progress: Callable[[str], None] = lambda message: None) -> dict:
    """Score completed checks only. Never save a partial score after interruption."""
    try:
        if trial.mode != "managed" or trial.tools is not True:
            raise ProviderError("local_benchmark", "Enable tool calls on a managed model before testing them.", 409)
        trial.resolve(trial.engine)
        timeout = min(trial.timeout, _MAX_SECONDS)
        return await asyncio.wait_for(_run(worker, trial, timeout, progress), timeout)
    except asyncio.TimeoutError:
        raise ProviderError("local_timeout", "The local tool checks timed out.", 504) from None
    except ProviderError:
        raise
    except Exception:
        raise ProviderError("local_benchmark", "Invalid or incomplete local tool check.") from None
