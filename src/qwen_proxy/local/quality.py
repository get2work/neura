"""Four fixed correctness checks on the active model, not a general ability score."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import aclosing

from ..providers.errors import ProviderError
from ..tools import _DIRECT_DECODER
from . import transport, workload
from .config import Config

# Bump the version when changing prompts, generation settings or grading.
VERSION = 1
_TASKS = (
    ("Instruction following", "Reverse the order of the labels R2 K7 M4. Reply only with the labels "
     "joined by a single hyphen between labels.", "M4-K7-R2"),
    ("JSON structure", "Return only a JSON object with exactly these keys: id (integer 7), ok (boolean true), "
     "tags (array of strings B then A).", {"id": 7, "ok": True, "tags": ["B", "A"]}),
    ("Arithmetic", "17 + 6 * (8 - 3) = ? Reply only with the integer.", "47"),
    ("Lookup and logic", "A -> K, B -> L, C -> M. K = 42, M = 17, L = 63. Follow B to its number. "
     "Reply only with that number.", "63"),
)
CHECKS = tuple(name for name, _, _ in _TASKS)
_MAX_SECONDS = 300
_MAX_BYTES = 512


def _matches(text: str, expected: str | dict) -> bool:
    if isinstance(expected, str):
        return text == expected
    try:
        value = _DIRECT_DECODER.decode(text)
    except (ValueError, RecursionError):
        return False
    # JSON object ordering is immaterial, but Python also equates true with 1 and 7.0 with 7.
    return value == expected and type(value["id"]) is int and value["ok"] is True


def _target(worker, trial: Config) -> tuple:
    if (worker.verified is not True or worker.running is not True or worker.accelerator != trial.accelerator
            or not worker.revision or trial.revision and worker.revision != trial.revision
            or not worker.url.endswith("/v1") or not isinstance(worker.model, str) or not 0 < len(worker.model) <= 4096
            or not worker.model.isprintable() or worker.model.strip() != worker.model
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,512}={0,2}", worker.api_key) or worker.api_key in worker.model):
        raise ProviderError("local_benchmark", "Start and verify the managed model before testing it.", 409)
    return worker.url, worker.model, worker.api_key, worker.revision


def _answer(reply: dict, model: str, context: int, limit: int) -> str:
    workload._check_context(reply)
    choices = reply.get("choices")
    if (reply.get("model") != model or reply.get("object", "chat.completion") != "chat.completion"
            or not isinstance(choices, list) or len(choices) != 1 or reply.get("message") is not None):
        raise ValueError
    choice = choices[0]
    index = choice.get("index", 0)
    message = choice["message"]
    if (type(index) is not int or index != 0 or choice.get("finish_reason") != "stop"
            or message.get("role") != "assistant"):
        raise ValueError
    usage, timings = reply.get("usage"), reply.get("timings")
    for part in (reply, choice, message, usage, timings):
        if part is None:
            continue
        if (not isinstance(part, dict) or part.get("partial") or part.get("error") is not None or part.get("refusal")
                or part.get("tool_calls") not in (None, []) or part.get("function_call") is not None
                or part.get("tool_call_id") is not None or part.get("delta") is not None or part.get("text") is not None):
            raise ValueError
    prompt, completion, _, _ = workload._telemetry(usage or {}, timings or {}, limit)
    if usage is not None and (not prompt or not completion or prompt + completion > context):
        raise ValueError
    text = message["content"]
    reasoning = message.get("reasoning_content")
    if message.get("reasoning") is not None:
        if reasoning is not None and reasoning != message["reasoning"]:
            raise ValueError
        reasoning = message["reasoning"]
    if (not isinstance(text, str) or not text.strip() or reasoning is not None and not isinstance(reasoning, str)
            or len(text.encode()) + len((reasoning or "").encode()) > _MAX_BYTES):
        raise ValueError
    return text.strip(" \t\r\n")


async def _run(worker, trial: Config, timeout: int, progress) -> dict:
    target = _target(worker, trial)
    url, model, key, _ = target
    limit = min(64, trial.max_tokens)
    checks = {}
    for index, (name, prompt, expected) in enumerate(_TASKS, 1):
        progress(f"Checking local answers {index}/{len(_TASKS)}: {name}")
        if target != _target(worker, trial):
            raise ValueError
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "temperature": 0, "max_tokens": limit, "chat_template_kwargs": {"enable_thinking": False}}
        replies = transport.complete(url, body, stream=False, timeout=timeout, api_key=key)
        answer = None
        async with aclosing(replies):
            async for reply in replies:
                if answer is not None:
                    raise ValueError
                answer = _answer(reply, model, trial.context, limit)
        if answer is None or target != _target(worker, trial):
            raise ValueError
        checks[name] = _matches(answer, expected)
    return {"quality_passed": sum(checks.values()), "quality_total": len(_TASKS),
            "quality_checks": checks, "quality_version": VERSION}


async def evaluate(worker, trial: Config, *, progress: Callable[[str], None] = lambda message: None) -> dict:
    """Grade completed answers only. An interrupted or invalid trial has no score."""
    try:
        if trial.mode != "managed":
            raise ProviderError("local_benchmark", "Answer checks require a managed server.", 409)
        trial.resolve(trial.engine)
        timeout = min(trial.timeout, _MAX_SECONDS)
        return await asyncio.wait_for(_run(worker, trial, timeout, progress), timeout)
    except asyncio.TimeoutError:
        raise ProviderError("local_timeout", "The local answer checks timed out.", 504) from None
    except ProviderError:
        raise
    except Exception:
        raise ProviderError("local_benchmark", "Invalid or incomplete local answer check.") from None
