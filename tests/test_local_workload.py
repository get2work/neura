"""Benchmarks against disposable loopback fixtures, without installing or running an engine."""

import asyncio
import json
import re
import traceback
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from qwen_proxy.local import workload
from qwen_proxy.local.config import Config
from qwen_proxy.local.transport import LOCAL_HEADER
from qwen_proxy.local.workload import measure
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import get_settings

KEY = "secret-MANAGED_KEY"
CONFIG = Config(mode="managed", timeout=20, concurrency=2)
CHAT = "/v1/chat/completions"


def delta(**fields):
    return {"choices": [{"delta": fields}]}


def finish(reason="stop"):
    return {"choices": [{"delta": {}, "finish_reason": reason}]}


def usage(prompt=80, completion=11, **extra):
    return {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                                     "total_tokens": prompt + completion, **extra}}


def stream(*events):
    frames = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
    return web.Response(text=frames + "data: [DONE]\n\n", content_type="text/event-stream")


@pytest.fixture
async def local():
    fake = SimpleNamespace(api_key=KEY, model="local-fixture", requests=[])

    async def handle(request):
        body = await request.json()
        fake.requests.append((request.path, body, request.headers))
        return await fake.reply(request, body)

    app = web.Application()
    app.router.add_post("/{tail:.*}", handle)
    async with TestServer(app, host="127.0.0.1", port=0) as server:
        fake.url = f"http://127.0.0.1:{server.port}/v1"
        yield fake


async def test_stream_clock_counts_generation_not_role_prefill_or_usage_delay(local, monkeypatch):
    async def reply(request, body):
        timing = {"prompt_n": 60, "prompt_ms": 100, "cache_n": 20}
        return stream(delta(role="assistant", content=""), delta(reasoning_content="secret reasoning"),
                      delta(content="secret answer"), dict(finish(), timings=timing), usage())

    local.reply = reply
    progress = []
    monkeypatch.setattr(workload, "perf_counter", iter([100, 102, 102.5, 104]).__next__)
    result = await measure(local, CONFIG, "llama", progress=progress.append)
    assert result == {"prompt_tokens": 80, "completion_tokens": 11, "ttft_ms": 2000, "total_ms": 4000,
                      "generation_tps": 20, "prompt_tps": 600, "throughput_tps": 2.75, "cache_hit_rate": 0.25,
                      "verified_context": None, "retained": None}
    (path, body, headers), = local.requests
    assert path == CHAT and body["model"] == local.model and body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert headers["Authorization"] == "Bearer " + KEY
    assert progress and "secret" not in str(progress) and body["messages"][0]["content"] not in str(progress)


@pytest.mark.parametrize("info", [None, usage(completion=1)])
async def test_unknown_is_not_zero_or_an_estimate(local, info):
    async def reply(request, body):
        return stream(delta(content="secret answer"), finish(), *([info] if info else []))

    local.reply = reply
    result = await measure(local, CONFIG, "mlx")
    assert result["ttft_ms"] <= result["total_ms"]
    assert result["prompt_tps"] is result["cache_hit_rate"] is result["generation_tps"] is None
    if info is None:
        assert result["prompt_tokens"] is result["completion_tokens"] is result["throughput_tps"] is None
    else:
        assert result["completion_tokens"] == 1 and result["throughput_tps"] > 0


async def test_parallel_sums_tokens_over_wall_clock_and_weights_cache_by_prompt(local):
    together = asyncio.Event()

    async def reply(request, body):
        first = len(local.requests) == 1
        if first:
            await together.wait()
        else:
            together.set()
        info = usage(10 if first else 90, 4 if first else 6, prompt_tokens_details={"cached_tokens": 2 if first else 0})
        return stream(delta(content="word"), delta(content=" two"), finish(), info)

    local.reply = reply
    result = await measure(local, CONFIG, "vllm", parallel=2)
    assert len(local.requests) == 2 and local.requests[0][1] != local.requests[1][1]
    assert result["prompt_tokens"] == 100 and result["completion_tokens"] == 10
    assert result["throughput_tps"] * result["total_ms"] == pytest.approx(10000)
    assert result["cache_hit_rate"] == 0.02


def render(body):
    return "<user>" + body["messages"][0]["content"] + "</user><assistant>"


def token_count(text):
    return 65 + 9 * text.count("Record ")


def retrieval(fault=""):
    async def reply(request, body):
        if request.path == "/v1/responses/input_tokens":
            return web.json_response({"input_tokens": token_count(body["input"])})
        if request.path == "/apply-template":
            return web.json_response({"prompt": render(body)})
        if request.path == "/tokenize":
            rendered = body["content"] if "content" in body else render(body)
            count = token_count(rendered)
            result = {"tokens": [10] * count}
            if "content" not in body:
                result["count"] = count
            return web.json_response(result)
        keys = re.findall(r"code: (\w+)", render(body))
        answer = " ".join(keys)
        if fault == "middle":
            answer = answer.replace(keys[1], "wrong")
        if fault == "reasoning":
            answer = "no answer"
        if fault == "empty_answer":
            answer = ""
        stop = finish("length" if fault == "length" else "stop")
        if fault == "truncated":
            stop["truncated"] = True
        if fault == "timings":
            stop["timings"] = {"truncated": True}
        counts = usage(token_count(render(body)) + {"short": -1, "long": 1}.get(fault, 0))
        if fault == "completion":
            counts["usage"] = {"prompt_tokens": counts["usage"]["prompt_tokens"]}
        return stream(delta(reasoning=" ".join(keys)), delta(content=answer[:5]), delta(content=answer[5:]),
                      stop, *([] if fault == "missing" else [counts]))

    return reply


@pytest.mark.parametrize("engine", ["llama", "vllm", "mlx"])
@pytest.mark.parametrize("context", [512, 8192])
async def test_context_measures_real_prompt_with_template_and_private_markers(local, engine, context, caplog):
    local.reply = retrieval()
    progress = []
    result = await measure(local, CONFIG, engine, context=context, progress=progress.append)
    path, chat, _ = local.requests[-1]
    assert path == CHAT
    utilities = local.requests[:-1]
    assert len(utilities) >= 3
    if engine == "llama":
        assert [path for path, _, _ in utilities] == ["/apply-template", "/tokenize"] * (len(utilities) // 2)
        assert utilities[-2][1]["messages"] == chat["messages"]
        assert utilities[-1][1] == {"content": render(chat), "add_special": True, "parse_special": True}
    elif engine == "mlx":
        assert all(path == "/v1/responses/input_tokens" for path, _, _ in utilities)
        assert utilities[-1][1] == {"input": chat["messages"][0]["content"], "model": local.model,
                                   "enable_thinking": False}
        assert chat["chat_template_kwargs"]["enable_thinking"] is False
    else:
        assert all(path == "/tokenize" for path, _, _ in utilities)
        assert utilities[-1][1]["messages"] == chat["messages"]
        assert utilities[-1][1]["model"] == local.model and utilities[-1][1]["add_generation_prompt"] is True
    for _, body, headers in local.requests:
        assert headers["Authorization"] == "Bearer " + KEY and headers[LOCAL_HEADER] == "1"
        assert KEY not in str(body) and "Cookie" not in headers
    count = token_count(render(chat))
    assert 0.97 * context <= count + chat["max_tokens"] <= context and chat["max_tokens"] > 0
    assert result["verified_context"] == count == result["prompt_tokens"] and result["retained"] is True
    text = chat["messages"][0]["content"]
    keys = re.findall(r"code: (\w+)", text)
    assert len(set(keys)) == 3 and all(text.count(k) == 1 for k in keys)
    first, middle, last = (text.index(k) / len(text) for k in keys)
    assert first < 0.1 and 0.4 < middle < 0.6 and last > 0.85
    assert all(k not in json.dumps([result, progress]) + caplog.text for k in [*keys, KEY])


@pytest.mark.parametrize("fault", ["truncated", "timings"])
async def test_reported_truncation_aborts_context_check(local, fault):
    local.reply = retrieval(fault)
    with pytest.raises(ProviderError) as error:
        await measure(local, CONFIG, "llama", context=4096)
    assert error.value.code == "local_context" and local.requests[-1][0] == CHAT


@pytest.mark.parametrize("fault", ["middle", "reasoning", "empty_answer", "length", "short", "long", "missing", "completion"])
async def test_never_certify_truncation_absent_usage_or_missing_retrieval(local, fault):
    local.reply = retrieval(fault)
    result = await measure(local, CONFIG, "llama", context=4096)
    assert result["verified_context"] is None and result["retained"] is False
    if fault in ("middle", "reasoning"):
        assert result["miss_tokens"] == result["prompt_tokens"]
    else:
        assert result.get("miss_tokens") is None


async def test_mlx_distinct_responses_and_chat_template_counts_fail_closed(local):
    local.reply = retrieval("short")
    result = await measure(local, CONFIG, "mlx", context=1024)
    assert result["retained"] is False and result["verified_context"] is None


async def test_concurrent_context_checks_require_independent_answers(local):
    first = None

    async def replay(request, body):
        nonlocal first
        if request.path == CHAT:
            if first is None:
                first = body
            else:
                body = first
        return await retrieval()(request, body)

    local.reply = replay
    result = await measure(local, CONFIG, "vllm", context=1024, parallel=2)
    chats = [body for path, body, _ in local.requests if path == CHAT]
    assert len(chats) == 2 and chats[0] != chats[1]
    assert result["retained"] is False and result["verified_context"] is None


@pytest.mark.parametrize("fault", ["redirect", "tiny", "count", "echo", "oversize", "template", "unsupported", "truncated"])
async def test_unverifiable_tokenizer_never_sends_chat(local, fault, monkeypatch):
    async def reply(request, body):
        if fault == "redirect":
            return web.Response(status=307, headers={"Location": local.url + "/secret"})
        if fault == "unsupported":
            return web.Response(status=404, text="secret missing endpoint")
        if fault == "template":
            return web.json_response({"prompt": "secret truncated"})
        if fault == "echo":
            return web.json_response({"error_text": KEY, "tokens": [10]})
        if fault == "truncated":
            return web.json_response({"metadata": {"input_truncated": True}, "tokens": [10]})
        return web.json_response({"tokens": [10] * 30, "count": 50 if fault == "count" else 30})

    if fault == "oversize":
        monkeypatch.setattr(workload, "_MAX_REPLY", 64)
    local.reply = reply
    engine = {"template": "llama", "unsupported": "mlx"}.get(fault, "vllm")
    with pytest.raises(ProviderError) as error:
        await measure(local, CONFIG, engine, context=1024)
    assert error.value.code == "local_context" and KEY not in "".join(traceback.format_exception(error.value))
    paths = [path for path, _, _ in local.requests]
    expected = {"template": ["/apply-template"], "unsupported": ["/v1/responses/input_tokens"], "tiny": ["/tokenize"] * 2}
    assert paths == expected.get(fault, ["/tokenize"])


@pytest.mark.parametrize("fault", ["cut", "error", "duplicate", "negative", "bool", "bad_total", "cache", "empty", "large"])
async def test_bad_stream_does_not_return_or_log_raw_response(local, fault, caplog):
    async def reply(request, body):
        if fault == "error":
            return stream({"error": {"message": "secret failure"}})
        text = "secret output" * (6000 if fault == "large" else 1)
        head = delta(content="" if fault == "empty" else text)
        if fault == "cut":
            return stream(head)
        tail = usage()
        tail["usage"].update({"negative": {"prompt_tokens": -1}, "bool": {"completion_tokens": True},
                              "bad_total": {"total_tokens": 5}, "cache": {"prompt_tokens_details": {"cached_tokens": 90}}}
                             .get(fault, {}))
        return stream(head, finish(), tail, *([tail] if fault == "duplicate" else []))

    local.reply = reply
    with pytest.raises(ProviderError) as error:
        await measure(local, CONFIG, "llama")
    assert "secret" not in "".join(traceback.format_exception(error.value)) + caplog.text
    assert len(local.requests) == 1


@pytest.mark.parametrize("issue", ["key", "remote", "proxy", "parallel", "context"])
async def test_invalid_settings_do_not_submit(local, issue):
    if issue == "key":
        local.api_key = "secret\r\nX-Header: test"
    if issue == "remote":
        local.url = "https://secret.invalid/v1"
    if issue == "proxy":
        get_settings().port = int(local.url.rsplit(":", 1)[1].split("/")[0])
    with pytest.raises(ProviderError):
        await measure(local, CONFIG, "llama", context=9999999 if issue == "context" else 1024,
                      parallel=17 if issue == "parallel" else 1)
    assert not local.requests


@pytest.mark.parametrize("mode", ["cancel", "timeout", "sibling", "tokenizer", "first_token"])
async def test_stalled_streams_are_closed_on_exit(local, mode):
    started = asyncio.Event()
    closed = asyncio.Event()
    waiting = set()
    parallel = 1 if mode in ("tokenizer", "timeout", "first_token") else 2

    async def reply(request, body):
        if len(local.requests) == parallel:
            started.set()
            if mode == "sibling":
                return stream({"error": "secret failure"})
        connection = request.transport
        waiting.add(connection)
        response = web.StreamResponse(headers={"Content-Type": "application/json" if mode == "tokenizer" else "text/event-stream"})
        try:
            await response.prepare(request)
            while not connection.is_closing():
                await asyncio.sleep(0.005)
        finally:
            waiting.remove(connection)
            if not waiting:
                closed.set()
        return response

    local.reply = reply
    config = CONFIG.updated({"timeout": 1}) if mode == "timeout" else CONFIG
    if mode == "first_token":
        config = CONFIG.updated({"first_token_timeout": 1})
    task = asyncio.create_task(measure(local, config, "llama", context=1024 if mode == "tokenizer" else None,
                                       parallel=parallel))
    await asyncio.wait_for(started.wait(), 10)
    if mode in ("cancel", "tokenizer"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ProviderError) as error:
            await task
        assert error.value.http_status == (502 if mode == "sibling" else 504)
        if mode == "first_token":
            assert error.value.code == "local_first_token_timeout"
    await asyncio.wait_for(closed.wait(), 10)
    assert not waiting and len(local.requests) == parallel
