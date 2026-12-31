"""Explicit, synthetic measurements on an already running managed engine."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from time import perf_counter

import aiohttp

from ..providers.errors import ProviderError
from . import transport
from .config import Config

_MAX_CONTEXT = 1048576  # Tokenizer responses contain the entire array of token IDs.
_MAX_BYTES = 8 * 1024 * 1024
_MAX_REPLY = 12 * 1024 * 1024
STREAMING = "Measuring local streaming inference"


@dataclass
class _Prompt:
    text: str = field(repr=False)
    count: int | None = None
    answer: list[str] | None = field(default=None, repr=False)

    def chat(self, model: str) -> dict:
        body = {"model": model, "messages": [{"role": "user", "content": self.text}]}
        if self.answer:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        return body


def _check_context(value: dict) -> None:
    # The benchmark talks directly to the transport, bypassing the chat adapter's checks.
    flags = ("truncated", "prompt_truncated", "truncated_prompt", "input_truncated", "context_truncated",
             "truncated_tokens", "tokens_truncated", "prompt_tokens_truncated", "context_shifted")
    pending = [value]
    while pending:
        part = pending.pop()
        if any(part.get(k) for k in flags):
            raise ProviderError("local_context", "The local runtime reported a truncated context.")
        pending.extend(v for v in part.values() if isinstance(v, dict))
        if isinstance(part.get("choices"), list):
            pending.extend(v for v in part["choices"] if isinstance(v, dict))


async def _utility(http, origin: str, path: str, body: dict, key: str) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode()
    if len(data) > _MAX_BYTES:
        raise ValueError
    async with http.post(origin + path, data=data, allow_redirects=False) as response:
        if (response.status != 200 or response.content_type != "application/json"
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
            raise ValueError
        value = await transport._json(response, _MAX_REPLY, key)
        _check_context(value)
        return value


async def _count(http, origin: str, worker, engine: str, prompt: _Prompt) -> int:
    if engine == "mlx":
        # MLX-VLM 0.8.6 renders the Responses input through its processor. The chat
        # usage must still agree: the two routes need not use identical templates.
        body = {"model": worker.model, "input": prompt.text, "enable_thinking": False}
        result = await _utility(http, origin, "/v1/responses/input_tokens", body, worker.api_key)
        count = result.get("input_tokens")
        if type(count) is not int or not 1 <= count <= _MAX_CONTEXT * 2:
            raise ValueError
        return count
    body = prompt.chat(worker.model)
    if engine == "llama":
        applied = await _utility(http, origin, "/apply-template", body, worker.api_key)
        rendered = applied.get("prompt")
        if not isinstance(rendered, str) or prompt.text not in rendered or len(rendered.encode()) > _MAX_BYTES:
            raise ValueError
        body = {"content": rendered, "add_special": True, "parse_special": True}
    else:
        body.update(add_generation_prompt=True, add_special_tokens=False)
    result = await _utility(http, origin, "/tokenize", body, worker.api_key)
    tokens = result.get("tokens")
    if (not isinstance(tokens, list) or not 1 <= len(tokens) <= _MAX_CONTEXT * 2
            or any(type(token) is not int or not 0 <= token < 2**31 for token in tokens)):
        raise ValueError
    count = result.get("count", len(tokens))
    if type(count) is not int or count != len(tokens):
        raise ValueError
    return count


async def _calibrate(http, origin: str, worker, engine: str, budget: int) -> _Prompt:
    keys = [secrets.token_hex(5) for _ in range(3)]
    # Measure template overhead separately; the row estimate only chooses the next probe.
    rows = 0
    for _ in range(8):
        middle = rows // 2
        first = "".join(f"Record {i:07}: slate.\n" for i in range(middle))
        second = "".join(f"Record {i:07}: amber.\n" for i in range(middle, rows))
        text = (f"First code: {keys[0]}\n{first}Middle code: {keys[1]}\n{second}Last code: {keys[2]}\n"
                "Reply with only the first, middle and last codes, in order, separated by spaces.")
        prompt = _Prompt(text, answer=keys)
        count = await _count(http, origin, worker, engine, prompt)
        if not rows:
            overhead = count
            if overhead > budget // 2:
                break
            rows = min(128, budget // 24)
        elif count <= overhead:
            break
        elif budget - max(12, budget // 50) <= count <= budget:
            prompt.count = count
            return prompt
        else:
            target = budget - budget // 100
            rows = round(rows * (target - overhead) / (count - overhead))
            if not 2 <= rows <= 300_000:
                break
    raise ValueError


async def _prepare(worker, config: Config, engine: str, budget: int, parallel: int) -> list[_Prompt]:
    headers = {transport.LOCAL_HEADER: "1", "Accept-Encoding": "identity", "Accept": "application/json",
               "Content-Type": "application/json", "Authorization": "Bearer " + worker.api_key}
    url, _ = transport._endpoint(worker.url, True, headers)
    origin = url.removesuffix("/v1/chat/completions")
    prompts = []
    size = 0
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=config.timeout), headers=headers,
                                         trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()) as http:
            for _ in range(parallel):
                prompt = await _calibrate(http, origin, worker, engine, budget)
                size += len(prompt.text)
                if size > _MAX_BYTES:
                    raise ValueError
                prompts.append(prompt)
    except asyncio.TimeoutError:
        raise
    except Exception:
        raise ProviderError("local_context", "Could not verify the prompt size with the local tokenizer.") from None
    return prompts


@dataclass
class _Sample:
    start: float
    first: float
    end: float
    prompt: int | None
    completion: int | None
    cached: int | None
    prompt_tps: float | None
    generation_tps: float | None
    retained: bool | None
    miss_tokens: int | None


def _positive(value) -> bool:
    return type(value) in (int, float) and 0 < value < 1e12


def _telemetry(usage: dict, timings: dict, limit: int) -> tuple:
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if prompt is not None and (type(prompt) is not int or not 1 <= prompt <= _MAX_CONTEXT):
        raise ValueError
    if completion is not None and (type(completion) is not int or not 1 <= completion <= limit):
        raise ValueError
    total = usage.get("total_tokens")
    if total is not None and (type(total) is not int or not prompt or not completion or total != prompt + completion):
        raise ValueError
    details = usage.get("prompt_tokens_details")
    if details is not None and not isinstance(details, dict):
        raise ValueError
    cached = (details or {}).get("cached_tokens")
    if prompt is not None and timings.get("cache_n") is not None:
        if cached is not None and cached != timings["cache_n"]:
            raise ValueError
        cached = timings["cache_n"]
    if cached is not None and (type(cached) is not int or prompt is None or not 0 <= cached <= prompt):
        raise ValueError
    n, ms = timings.get("prompt_n"), timings.get("prompt_ms")
    if n is not None and (type(n) is not int or not 0 <= n <= _MAX_CONTEXT
                          or cached is not None and n + cached != prompt):
        raise ValueError
    rate = timings.get("prompt_per_second", usage.get("prompt_tokens_per_second", usage.get("prompt_tps")))
    if not _positive(rate):
        rate = 1000 * n / ms if n and _positive(ms) else None
    return prompt, completion, cached, rate if _positive(rate) else None


async def _infer(worker, config: Config, prompt: _Prompt, limit: int) -> _Sample:
    body = dict(prompt.chat(worker.model), max_tokens=limit, temperature=0, stream_options={"include_usage": True})
    chunks = transport.complete(worker.url, body, timeout=config.timeout, api_key=worker.api_key, stream=True,
                                prompt_timeout=config.prompt_timeout, first_token_timeout=config.first_token_timeout,
                                idle_timeout=config.idle_timeout)
    start = perf_counter()
    first = finish = usage = reason = None
    timings = {}
    parts = []
    size = frames = 0
    async with aclosing(chunks):
        async for event in chunks:
            _check_context(event)
            if event.get("model", worker.model) != worker.model or event.get("partial") or usage is not None:
                raise ValueError
            if event.get("timings") is not None:
                if not isinstance(event["timings"], dict):
                    raise ValueError
                timings = event["timings"]
            if event.get("usage") is not None:
                if not isinstance(event["usage"], dict):
                    raise ValueError
                usage = event["usage"]
            if not event.get("choices"):
                continue
            choice = event["choices"][0]
            delta = choice.get("delta", {})
            if (choice.get("index", 0) != 0 or delta.get("role", "assistant") != "assistant"
                    or delta.get("tool_calls") or delta.get("function_call") or delta.get("refusal")
                    or choice.get("error") or delta.get("error") or choice.get("partial") or delta.get("partial")):
                raise ValueError
            before = size
            for name in ("content", "reasoning", "reasoning_content"):
                value = delta.get(name)
                if value is None or value == "":
                    continue
                if not isinstance(value, str):
                    raise ValueError
                if first is None:
                    first = perf_counter()
                size += len(value)
                if size > 65536:
                    raise ValueError
                if name == "content" and prompt.answer:
                    parts.append(value)
            if size > before:
                frames += 1
            reason = choice.get("finish_reason")
            if reason is not None:
                if reason not in ("length", "stop"):
                    raise ValueError
                finish = perf_counter()
    end = perf_counter()
    if first is None or finish is None:
        raise ValueError
    usage = usage or {}
    count, completion, cached, rate = _telemetry(usage, timings, limit)
    # The first token has already arrived; exclude both prefill and the final usage trailer.
    speed = None
    if frames > 1 and completion and completion > 1 and finish > first:
        speed = (completion - 1) / (finish - first)
    retained = miss_tokens = None
    if prompt.answer:
        answer = "".join(parts).split()
        calibrated = count == prompt.count and completion is not None and reason == "stop"
        retained = calibrated and answer == prompt.answer
        if calibrated and answer and not retained:
            miss_tokens = count
    return _Sample(start, first, end, count, completion, cached, rate, speed, retained, miss_tokens)


def _summary(samples: list[_Sample]) -> dict:
    def total(values):
        numbers = list(values)
        return sum(numbers) if None not in numbers else None

    def mean(values):
        value = total(values)
        return value / len(samples) if value is not None else None

    elapsed = max(s.end for s in samples) - min(s.start for s in samples)
    prompt = total(s.prompt for s in samples)
    completion = total(s.completion for s in samples)
    cached = total(s.cached for s in samples)
    retained = None if samples[0].retained is None else all(s.retained for s in samples)
    # Only a complete wrong answer at a confirmed size can drive a smaller fit probe.
    miss = {"miss_tokens": samples[0].miss_tokens} if len(samples) == 1 and samples[0].miss_tokens else {}
    return {**miss, "prompt_tokens": prompt, "completion_tokens": completion,
            "ttft_ms": mean((s.first - s.start) * 1000 for s in samples), "total_ms": elapsed * 1000,
            "generation_tps": mean(s.generation_tps for s in samples), "prompt_tps": mean(s.prompt_tps for s in samples),
            "throughput_tps": completion / elapsed if completion and elapsed > 0 else None,
            "cache_hit_rate": cached / prompt if cached is not None and prompt else None,
            "verified_context": min(s.prompt for s in samples) if retained else None, "retained": retained}


async def _run(worker, config, engine, context, parallel, progress):
    if context is None:
        limit = min(config.max_tokens, 128)
        prompts = [_Prompt(f"Exercise {secrets.token_hex(5)}: List twenty common trees and their leaf shapes.")
                   for _ in range(parallel)]
    else:
        progress("Calibrating synthetic prompts with the local tokenizer")
        limit = min(config.max_tokens, 128, context // 8)
        prompts = await _prepare(worker, config, engine, context - limit, parallel)
    progress(STREAMING)
    tasks = [asyncio.create_task(_infer(worker, config, prompt, limit)) for prompt in prompts]
    try:
        return _summary(await asyncio.gather(*tasks))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def measure(worker, config: Config, engine: str, *, context: int | None = None, parallel: int = 1,
                  progress: Callable[[str], None] = lambda message: None) -> dict:
    """Sum tokens over the batch, average per-stream rates and TTFT, time the batch wall to wall.

    Context verification reports the smallest actual prompt tested, never the reserved output space.
    """
    try:
        if type(context) is int and context > _MAX_CONTEXT:
            raise ProviderError("local_context", "Context checks support up to 1,048,576 tokens.", 400)
        if (engine not in ("llama", "vllm", "mlx") or type(parallel) is not int or not 1 <= parallel <= 16
                or context is not None and (type(context) is not int or not 512 <= context <= config.context)
                or not worker.url.endswith("/v1") or not isinstance(worker.model, str) or not 0 < len(worker.model) <= 4096
                or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,512}={0,2}", worker.api_key) or worker.api_key in worker.model):
            raise ProviderError("local_benchmark", "Invalid local benchmark parameters.", 400)
        return await asyncio.wait_for(_run(worker, config, engine, context, parallel, progress), config.timeout)
    except asyncio.TimeoutError:
        raise ProviderError("local_timeout", "The local benchmark timed out.", 504) from None
    except ProviderError:
        raise
    except Exception:
        raise ProviderError("local_benchmark", "Invalid or incomplete local benchmark response.") from None
