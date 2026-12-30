"""The real local client against a disposable loopback OpenAI server."""

import asyncio
import json
import traceback

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from qwen_proxy.local import stream, transport
from qwen_proxy.local.transport import LOCAL_HEADER, complete, models
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import get_settings

PAYLOAD = {
    "model": "org/Model:Q4_K_M", "temperature": 0, "max_tokens": 300,
    "messages": [{"role": "user", "content": "SECRET prompt"}],
    "tools": [{"type": "function", "function": {"name": "clock", "parameters": {"type": "object"}}}],
    "tool_choice": "auto",
}
USAGE = {"prompt_tokens": 14, "completion_tokens": 2, "total_tokens": 16}
ANSWER = {"choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
          "usage": USAGE}
HEAD = b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'
STOP = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
DONE = b"data: [DONE]\n\n"
KEY = "generated-SECRET_key"


@pytest.fixture
async def server():
    requests, replies = [], []

    async def handle(request):
        requests.append((request.method, request.raw_path, request.headers, await request.read()))
        if not replies:
            return web.Response(status=500)
        reply = replies.pop(0)
        return await reply(request) if callable(reply) else reply

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    async with TestServer(app, host="127.0.0.1", port=0) as local:
        yield f"http://127.0.0.1:{local.port}", requests, replies


async def chat(url, payload=PAYLOAD, *, timeout=8, stream=False, api_key="", **limits):
    return [event async for event in complete(url, payload, timeout=timeout, stream=stream, api_key=api_key, **limits)]


def safe(error):
    assert error.code.startswith("local_") and error.details is None
    assert "SECRET" not in "".join(traceback.format_exception(error))


@pytest.mark.parametrize("base", ["", "/v1/", "/v1/chat/completions"])
async def test_paths_payload_and_no_ambient_auth(server, base, monkeypatch, caplog):
    origin, requests, replies = server
    url = origin.replace("127.0.0.1", "LocalHost") + base
    monkeypatch.setenv("http_proxy", origin.replace("//", "//user:SECRET@"))
    monkeypatch.setenv("no_proxy", "unrelated.invalid")
    get_settings().api_key = "SECRET"

    async def no_dns(*args, **kwargs):
        pytest.fail("localhost must be pinned, not resolved")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", no_dns)
    ids = [PAYLOAD["model"], "mlx-community/Large-4bit", "model:latest"]
    listing = web.json_response({"data": [{"id": name} for name in ids + ids]})
    listing.set_cookie("token", "SECRET")
    replies.extend([listing, web.json_response(ANSWER)])
    assert await models(url) == ids
    assert await chat(url) == [ANSWER]
    assert "stream" not in PAYLOAD
    assert [(m, p) for m, p, _, _ in requests] == [("GET", "/v1/models"), ("POST", "/v1/chat/completions")]
    assert requests[0][3] == b""
    assert json.loads(requests[1][3]) == {**PAYLOAD, "stream": False}
    assert LOCAL_HEADER == "X-Qwen-Proxy-Local"
    for _, _, headers, _ in requests:
        assert headers[LOCAL_HEADER] == "1" and headers["Host"] == "localhost:" + origin.rsplit(":", 1)[1]
        assert headers["Accept-Encoding"] == "identity"
        assert all(name not in headers for name in ("Authorization", "Cookie", "X-API-Key", "Proxy-Authorization"))
    assert "SECRET" not in caplog.text


async def test_managed_key_is_per_request_and_never_echoed(server, caplog):
    origin, requests, replies = server
    replies.extend([web.json_response({"data": []}), web.json_response(ANSWER), web.json_response(ANSWER),
                    web.json_response({"data": [{"id": KEY}]}), web.json_response({**ANSWER, "id": KEY})])
    assert await models(origin, api_key=KEY) == []
    assert await chat(origin, api_key=KEY) == [ANSWER]
    assert await chat(origin) == [ANSWER]
    for send in (models, chat):
        with pytest.raises(ProviderError) as error:
            await send(origin, api_key=KEY)
        safe(error.value)
    for index, (_, _, headers, body) in enumerate(requests):
        assert headers.get("Authorization") == (None if index == 2 else "Bearer " + KEY)
        assert KEY.encode() not in body
    echo = HEAD.replace(b"hi", KEY.encode().replace(b"S", b"\\u0053"))
    replies.append(sse(echo + STOP + DONE))
    with pytest.raises(ProviderError) as error:
        await anext(complete(origin, PAYLOAD, api_key=KEY, stream=True, timeout=8))
    safe(error.value)
    assert requests[-1][2]["Authorization"] == "Bearer " + KEY
    assert KEY not in caplog.text


async def test_bad_urls_and_proxy_port_never_connect(server):
    origin, requests, _ = server
    port = int(origin.rsplit(":", 1)[1])
    for proxy_port, url in [(port, origin), (port, f"http://localhost:{port}/v1/"), (443, "https://[::1]"),
                            (80, "http://localhost"), (8090, origin + "/v1?token=SECRET"),
                            (8090, origin.replace("//", "//user:SECRET@")), (8090, "https://SECRET.invalid"),
                            (8090, origin + "/v1/../other"), (8090, origin + "\n")]:
        get_settings().port = proxy_port
        for send in (models, chat):
            with pytest.raises(ProviderError) as error:
                await send(url)
            safe(error.value)
            assert error.value.http_status == 400 and not error.value.uncertain
    assert not requests


@pytest.mark.parametrize("entry", [None, {}, {"id": ""}, {"id": 5}, {"id": "SECRET\r\n"}, {"id": "x" * 513}])
async def test_models_refuses_bad_ids(server, entry):
    url, requests, replies = server
    replies.append(web.json_response({"data": [{"id": "valid"}, entry]}))
    with pytest.raises(ProviderError) as error:
        await models(url)
    safe(error.value)
    assert not error.value.uncertain and len(requests) == 1


async def test_fragmented_multiline_sse_tools_usage_and_sentinel(server):
    url, requests, replies = server
    payload = {**PAYLOAD, "stream_options": {"include_usage": True}}
    first = {"choices": [{"index": 0, "delta": {"content": "café"}, "finish_reason": None}]}
    last = {"choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {"tool_calls": [
        {"index": 0, "id": "one", "type": "function", "function": {"name": "clock", "arguments": "{}"}}]}}]}
    usage = {"choices": [], "usage": USAGE}
    frames = (b"\xef\xbb\xbf:beat\r\n\r\nevent: message\r\nid: 1\r\ndata:{\r\ndata: "
              + json.dumps(first, ensure_ascii=False).encode()[1:] + b"\r\n\r\ndata: "
              + json.dumps(last).encode() + b"\r\rdata: " + json.dumps(usage).encode() + b"\n\n" + DONE)
    release = asyncio.Event()

    async def fragmented(request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream; charset=utf-8"})
        await response.prepare(request)
        for byte in frames:
            await response.write(bytes([byte]))
            await asyncio.sleep(0)
        await release.wait()  # [DONE] ends the stream even if the socket stays open.
        return response

    replies.append(fragmented)
    try:
        assert await chat(url, payload, stream=True) == [first, last, usage]
    finally:
        release.set()
    assert len(requests) == 1 and json.loads(requests[0][3]) == {**payload, "stream": True}


def sse(data):
    return web.Response(body=data, content_type="text/event-stream")


async def test_clean_eof_requires_explicit_finish(server):
    url, _, replies = server
    replies.append(sse(HEAD + STOP))
    chunks = await chat(url, stream=True)
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


@pytest.mark.parametrize("data", [b"", DONE, HEAD, HEAD + DONE, HEAD + STOP + b"data: [DONE]\n",
                                  HEAD + STOP + b"data: {",
                                  HEAD + STOP + HEAD + DONE, HEAD + b"data: SECRET\n\n" + DONE,
                                  b'data: {"error":{"message":"SECRET"}}\n\n' + DONE,
                                  b"event: error\n" + HEAD + DONE, b"data: \xff\n\n" + DONE])
async def test_bad_or_cut_event_never_succeeds_or_replays(server, data):
    url, requests, replies = server
    replies.append(sse(data))
    with pytest.raises(ProviderError) as error:
        await chat(url, stream=True)
    safe(error.value)
    assert error.value.uncertain and error.value.http_status == 502 and len(requests) == 1


@pytest.mark.parametrize("data", [b"SECRET", b'[]', b'{"error":"SECRET"}', b'{"choices":[]}',
                                  b'{"choices":[{"message":{"content":"hello"}}]}',
                                  b'{"choices":[{"message":{},"message":{},"finish_reason":"stop"}]}',
                                  b'{"choices":[{"message":{"content":"\\ud800"},"finish_reason":"stop"}]}'])
async def test_bad_json(server, data):
    url, requests, replies = server
    replies.append(web.Response(body=data, content_type="application/json"))
    with pytest.raises(ProviderError) as error:
        await chat(url)
    safe(error.value)
    assert error.value.uncertain and len(requests) == 1


@pytest.mark.parametrize("status,expected", [(307, 502), (302, 502), (429, 429), (400, 400), (503, 503)])
async def test_status_never_follows_location_or_echoes_body(server, status, expected):
    url, requests, replies = server
    for send in (chat, models):
        replies.append(web.Response(status=status, text="SECRET", headers={"Location": url + "/elsewhere"}))
        with pytest.raises(ProviderError) as error:
            await send(url, api_key=KEY)
        safe(error.value)
        assert error.value.http_status == expected
    assert len(requests) == 2


async def test_body_limits_and_wrong_media_type(server, monkeypatch):
    url, requests, replies = server
    monkeypatch.setattr(transport, "_MAX_LIST", 5)
    monkeypatch.setattr(transport, "_MAX_REQUEST", 1024)
    monkeypatch.setattr(transport, "_MAX_BODY", 1024)
    monkeypatch.setattr(stream, "_MAX_EVENT", len(STOP))
    monkeypatch.setattr(stream, "_MAX_STREAM", len(HEAD) * 3)
    replies.extend([web.json_response({"data": []}), web.json_response({**ANSWER, "extra": "x" * 1024}),
                    web.Response(text=json.dumps(ANSWER)), web.json_response(ANSWER),
                    sse(b":" + b"x" * len(STOP) + b"\n\n" + STOP + DONE), sse(HEAD * 3 + STOP + DONE)])

    async def streamed(url):
        return await chat(url, stream=True)

    for request in (models, chat, chat, streamed, streamed, streamed):
        with pytest.raises(ProviderError) as error:
            await request(url)
        assert error.value.code == "local_response"
    with pytest.raises(ProviderError) as error:
        await chat(url, {**PAYLOAD, "extra": "x" * 1024})
    assert error.value.http_status == 413 and not error.value.uncertain and len(requests) == 6


@pytest.mark.parametrize("send", [models, chat])
async def test_disconnect_before_headers_is_not_replayed(server, send):
    url, requests, replies = server

    async def disconnect(request):
        request.transport.close()
        return web.Response()

    replies.append(disconnect)
    with pytest.raises(ProviderError) as error:
        await send(url)
    safe(error.value)
    assert len(requests) == 1 and error.value.uncertain == (send is chat)


@pytest.mark.parametrize("send", [models, chat])
async def test_timeout_after_submission(server, send):
    url, requests, replies = server
    release = asyncio.Event()

    async def stall(request):
        await release.wait()
        return web.Response()

    replies.append(stall)
    try:
        with pytest.raises(ProviderError) as error:
            await send(url, timeout=0.25)
    finally:
        release.set()
    safe(error.value)
    assert error.value.http_status == 504 and error.value.uncertain == (send is chat)
    assert len(requests) == 1


@pytest.mark.parametrize("action", ["cancel", "close", "disconnect", "timeout"])
async def test_mid_stream_cleanup_and_no_replay(server, action):
    url, requests, replies = server
    cut = asyncio.Event()
    closed = asyncio.Event()

    async def send(request):
        connection = request.transport
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(HEAD)
        if action == "disconnect":
            await cut.wait()
            connection.close()
        try:
            while not connection.is_closing():
                await asyncio.sleep(0.005)
        finally:  # TestServer can cancel the handler on peer disconnect.
            if connection.is_closing():
                closed.set()
        return response

    replies.append(send)
    chunks = complete(url, PAYLOAD, timeout=0.4 if action == "timeout" else 8, stream=True)
    assert (await anext(chunks))["choices"][0]["delta"] == {"content": "hi"}
    if action == "close":
        await chunks.aclose()
    elif action == "cancel":
        pending = asyncio.create_task(anext(chunks))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        cut.set()
        with pytest.raises(ProviderError) as error:
            await anext(chunks)
        assert error.value.uncertain
        assert error.value.http_status == (504 if action == "timeout" else 502)
    await asyncio.wait_for(closed.wait(), timeout=8)
    assert len(requests) == 1


@pytest.mark.parametrize("phase", ["prompt", "first_token", "idle", "total"])
async def test_absolute_stream_limits_ignore_comments_roles_and_empty_deltas(server, phase):
    url, requests, replies = server
    release = asyncio.Event()
    beat = b':keep-alive\n\ndata: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n'
    thought = b'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'

    async def stall(request):
        if phase == "prompt":
            await release.wait()
            return sse(STOP + DONE)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if phase == "idle":
            await response.write(thought)
        while not release.is_set():
            await response.write(HEAD if phase == "total" else beat)
            await asyncio.sleep(0.01)
        return response

    replies.append(stall)
    limits = {"timeout": 2, "prompt_timeout": 2, "first_token_timeout": 2, "idle_timeout": 2}
    limits["timeout" if phase == "total" else phase + "_timeout"] = 0.25
    try:
        with pytest.raises(ProviderError) as error:
            await chat(url, stream=True, **limits)
    finally:
        release.set()
    assert error.value.code == ("local_timeout" if phase == "total" else f"local_{phase}_timeout")
    assert error.value.http_status == 504 and error.value.uncertain and len(requests) == 1
    safe(error.value)


async def test_nonstream_has_no_observable_token_phases(server):
    url, _, replies = server

    async def slow_json(request):
        await asyncio.sleep(0.05)
        return web.json_response(ANSWER)

    replies.append(slow_json)
    assert await chat(url, prompt_timeout=0.01, first_token_timeout=0.01, idle_timeout=0.01) == [ANSWER]


async def test_transport_preserves_truncation_evidence_for_chat_and_context_probes(server):
    url, requests, replies = server
    tail = {"choices": [], "usage": USAGE, "metadata": {"prompt_truncated": True}}
    replies.extend([web.json_response({**ANSWER, "truncated": True}),
                    sse(HEAD + STOP + b"data: " + json.dumps(tail).encode() + b"\n\n" + DONE)])
    assert (await chat(url))[0]["truncated"] is True
    assert (await chat(url, stream=True))[-1] == tail
    assert len(requests) == 2


@pytest.mark.parametrize("phase", ["headers", "first", "json"])
async def test_cancel_silent_request_closes_socket_during_each_initial_phase(server, phase):
    url, requests, replies = server
    entered, closed = asyncio.Event(), asyncio.Event()

    async def pending(request):
        connection = request.transport
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        if phase == "first":
            await response.prepare(request)
            await response.write(b": heartbeat\n\n")
        entered.set()
        try:
            while not connection.is_closing():
                await asyncio.sleep(0.005)
        finally:
            if connection.is_closing():
                closed.set()
        return response

    replies.append(pending)
    task = asyncio.create_task(chat(url, stream=phase != "json", timeout=14400))
    try:
        await asyncio.wait_for(entered.wait(), timeout=8)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.wait_for(closed.wait(), timeout=8)
    assert len(requests) == 1
