"""Scoped turns through the real provider dispatcher and Code route, over a loopback gateway."""

from __future__ import annotations

import asyncio
import json

import pytest

from code_fakes import answer_events, sse_bytes, stream_of
from qwen_proxy.client import QwenClient
from qwen_proxy.code import checked
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.providers.scope import request_scope
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import get_settings
from test_code_empty import ROLE, Paused, body_of, chunk, drive, empty_raw, events_of, fast_beat, wait_for  # noqa: F401
from test_code_moving import CODE_A, CODE_B, ask, by_code, codes, out, runtime, says, talk, world  # noqa: F401
from test_code_wiring import USER, code, fake, last_row, post, web_backend  # noqa: F401
from test_stall_guard import StallQwen, clock, committed, stalled  # noqa: F401

TOOL = {"type": "function", "function": {"name": "get_time", "parameters": {
    "type": "object", "properties": {"tz": {"type": "string"}}, "required": ["tz"], "additionalProperties": False}}}
NAMED = {"type": "function", "function": {"name": "get_time"}}
OTHER = {"type": "function", "function": {"name": "other"}}
DONE = b"data: [DONE]\n\n"


def body(stream, **changes):
    return {"model": "qwen4-max", "stream": stream, "agent_id": "local-agent", "messages": USER, "tools": [TOOL], **changes}


def call(index=0, ident="one", name="get_time", args='{"tz":"UTC"}'):
    return {"index": index, "id": ident, "type": "function", "function": {"name": name, "arguments": args}}


def batch(*calls, finish="tool_calls"):
    return sse_bytes([ROLE, chunk({"tool_calls": list(calls)}), chunk(finish=finish)])


def rejected(reply, stream, codes=("invalid_tool_call", "invalid_tool_arguments")):
    if stream and reply.status_code == 200:
        events = events_of(reply.content)
        assert events[-1] == "[DONE]" and events.count("[DONE]") == 1
        error = events[-2]["error"]
    else:
        assert reply.status_code == 502, reply.text
        error = reply.json()["error"]
    assert error["type"] == "server_error" and error["code"] in codes and error["message"]
    assert not any(s in reply.text for s in ('"tool_calls"', '"function_call"', '"arguments"', "PRIVATE"))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("raw,options", [
    (batch(call(), call(1, "two", "PRIVATE")), {}),
    (batch(call(), call(1, "two", args='{"tz":1}')), {}),
    (batch(call(), call(1, "one", args='{"tz":"PST"}')), {}),
    (batch(call(args='{"tz":"PRIVATE","tz":"UTC"}')), {}),
    (batch(call(args='{"tz":')), {}),
    (batch(call(args='{"tz":"UTC","extra":1}')), {}),
    (batch(call(ident="")), {}),
    (batch(call(index=True)), {}),
    (batch(call(), call(0, "two", args="")), {}),
    (batch(call(), finish="length"), {}),
    (batch(), {}),
    (batch(call()), {"tools": []}),
    (batch(call()), {"tool_choice": "none"}),
    (batch(call()), {"tools": [TOOL, OTHER], "tool_choice": OTHER}),
    (batch(call(), call(1, "two", args='{"tz":"EST"}')), {"parallel_tool_calls": False}),
    (sse_bytes(answer_events()), {"tool_choice": "required"}),
    (sse_bytes(answer_events()), {"tool_choice": NAMED}),
    (sse_bytes([ROLE, chunk({"function_call": call()["function"]})]), {}),
    (batch(call()) + batch(call()), {}),
    (batch(call()).replace(b'"id":"one"', b'"id":"PRIVATE","id":"one"'), {}),
    (batch(call()).replace(b'"delta":{}', b'"message":{"tool_calls":[]},"delta":{}'), {}),
], ids=["unknown-last", "invalid-last", "duplicate-id", "duplicate-key", "incomplete", "extra", "missing-id", "index",
        "changed-id", "length", "missing-calls", "unsolicited", "none", "wrong-choice", "parallel-off", "required",
        "named", "legacy-call", "after-done", "duplicate-field", "ambiguous-message"])
async def test_bad_batch_never_reaches_a_caller_or_falls_back(code, fake, stream, raw, options):
    get_settings().code_mode = "prefer"
    fake.chat = [stream_of(raw)]
    web = web_backend()
    reply = await post(web, body(stream, **options))
    rejected(reply, stream)
    assert len(fake.chat_bodies) == 1 and not web.requests and not code.state.fallbacks
    assert last_row()["error"]


@pytest.mark.parametrize("stream", [False, True])
async def test_scoped_native_calls_are_assembled_before_delivery_and_can_be_answered(code, fake, stream):
    get_settings().code_mode = "explicit"
    payload = body(stream, model="code/qwen4-max", tool_choice=NAMED, parallel_tool_calls=False)
    reply = await post(web_backend(), payload)
    assert reply.status_code == 200 and reply.headers["X-Qwen-Backend"] == "code"
    if stream:
        frames = events_of(reply.content)
        assert frames[-1] == "[DONE]" and frames[-2]["choices"][0]["finish_reason"] == "tool_calls"
        [calls] = [part["delta"]["tool_calls"] for f in frames[:-1] for part in f["choices"] if "tool_calls" in part["delta"]]
        assert calls[0].pop("index") == 0
    else:
        [choice] = reply.json()["choices"]
        assert choice["finish_reason"] == "tool_calls"
        calls = choice["message"]["tool_calls"]
    assert calls == [{"id": "call_1", "type": "function", "function": {"name": "get_time", "arguments": '{"tz": "UTC"}'}}]
    assert last_row()["timing"]["tool_calls"] == 1
    history = [*USER, {"role": "assistant", "content": None, "tool_calls": calls},
               {"role": "tool", "tool_call_id": "call_1", "content": "12:00"}]
    again = {**payload, "messages": history, "tool_choice": "auto"}
    fake.chat = [stream_of(sse_bytes(answer_events("noon")))]
    assert "noon" in (await post(web_backend(), again)).text
    assert fake.chat_bodies[-1]["messages"] == history
    rejected(await post(web_backend(), again), stream)  # the fake reused call_1 from this history


async def test_first_call_waits_for_later_fragments_and_done(code, fake, fast_beat):
    get_settings().code_mode = "prefer"
    raw = batch(call(), call(1, "two", args='{"tz":"EST"}'))
    gateway = Paused(raw.removesuffix(DONE), DONE)
    fake.chat = [gateway]
    sent = []
    turn = asyncio.create_task(drive(create_app(backend_factory=web_backend), body(True), sent))
    try:
        await asyncio.wait_for(gateway.waiting.wait(), 10)
        await wait_for(lambda: b": keep-alive" in body_of(sent))
        assert b"tool_calls" not in body_of(sent)
    finally:
        gateway.go.set()
        await asyncio.wait_for(turn, 10)
    events = events_of(body_of(sent))
    assert events[-1] == "[DONE]"
    assert events[-3]["choices"][0]["delta"]["tool_calls"] == [call(), call(1, "two", args='{"tz":"EST"}')]


@pytest.mark.parametrize("stream", [False, True])
async def test_a_cut_or_oversize_reply_never_releases_a_call(code, fake, monkeypatch, stream):
    get_settings().code_mode = "explicit"
    payload = body(stream, model="code/qwen4-max")
    fake.chat = [stream_of(batch(call()).removesuffix(DONE))]
    rejected(await post(web_backend(), payload), stream, ("upstream_error",))
    monkeypatch.setattr(checked, "MAX_BYTES", 600)
    fake.chat = [stream_of(sse_bytes([ROLE, *[chunk({"tool_calls": [call(i, str(i))]}) for i in range(5)],
                                      chunk(finish="tool_calls")])), stream_of(b"data: " + b"a" * 601)]
    for _ in range(2):
        rejected(await post(web_backend(), payload), stream)


@pytest.mark.parametrize("stream", [False, True])
async def test_scoped_turn_never_uses_shared_prompt_markers_or_forwards_ids(code, fake, stream):
    get_settings().code_mode = "prefer"
    marker = {"cache_control": {"type": "ephemeral"}}
    messages = [{"role": "system", "content": "prefix", **marker},
                {"role": "user", "content": [{"type": "text", "text": "hello", **marker}]}]
    for who, project in [("agent-A", "work-A"), ("agent-B", "work-A"), ("agent-B", "work-B")]:
        payload = body(stream, messages=messages, agent_id=who, project_id=project, provider="qwen",
                       prompt_cache_key="stale", previous_response_id="stale", tools=[{**TOOL, **marker}], **marker)
        reply = await post(web_backend(), payload)
        assert reply.status_code == 200 and reply.headers["X-Qwen-Backend"] == "code"
        raw = json.dumps(fake.chat_bodies[-1])
        assert not any(word in raw for word in (who, project, "provider", "stale", "cache_control"))
        assert fake.chat_bodies[-1]["tools"] == [TOOL]
    assert code.backend.markers
    await post(web_backend(), {"messages": messages, "model": "qwen4-max", "stream": stream})
    assert fake.chat_bodies[-1]["messages"] == messages  # legacy caller's own marks still go up


@pytest.mark.parametrize("key", ["conversation_id", "parent_id"])
async def test_ids_cannot_be_dropped_on_the_way_to_code(fake, code, key):
    get_settings().code_mode = "prefer"
    for model in ("qwen4-max", "code/qwen4-max"):
        reply = await post(web_backend(), body(False, model=model, **{key: "web-1"}))
        assert reply.status_code in (400, 403, 409) and reply.json()["error"]
    explicit = await post(web_backend(), {"model": "code/qwen4-max", "messages": USER, key: "web-1"})
    assert explicit.status_code == 400 and key in explicit.json()["error"]["message"]
    assert fake.chat_bodies == []


async def test_code_rescues_a_committed_web_stream_with_one_role_and_one_checked_batch(clock, code, fake, committed):
    get_settings().code_mode = "fallback"
    qwen = StallQwen(clock, stalled(), stalled())
    reply = await post(QwenClient(qwen), body(True))
    events = events_of(reply.content)
    assert reply.status_code == 200 and events[-1] == "[DONE]" and events.count("[DONE]") == 1
    assert len({e["id"] for e in events[:-1]}) == 1 and events[0]["id"].startswith("chatcmpl-")
    deltas = [choice["delta"] for e in events[:-1] for choice in e["choices"]]
    assert [d["role"] for d in deltas if "role" in d] == ["assistant"]
    [calls] = [d["tool_calls"] for d in deltas if "tool_calls" in d]
    assert json.loads(calls[0]["function"]["arguments"]) == {"tz": "UTC"}
    assert len(fake.chat_bodies) == 1 and last_row()["backend"] == "code"


async def test_empty_retry_still_checks_tools(code, fake):
    get_settings().code_mode = "prefer"
    fake.chat = [stream_of(empty_raw()), stream_of(batch(call(), call(1, "two", "PRIVATE")))]
    reply = await post(web_backend(), body(True))
    rejected(reply, True)
    assert len(fake.chat_bodies) == 2 and not code.state.fallbacks


async def test_invalid_schema_and_orphan_result_stop_before_the_gateway(code, fake):
    get_settings().code_mode = "prefer"
    for invalid in (body(False, tools=[{"type": "function", "function": {"name": "x", "parameters": {"type": "no"}}}]),
                    body(True, messages=[*USER, {"role": "tool", "content": "stale", "tool_call_id": "old"}]),
                    body(True, parallel_tool_calls="false")):
        reply = await post(web_backend(), invalid)
        assert reply.status_code == 400 and reply.json()["error"]
    assert not fake.chat_bodies


async def test_direct_backend_completion_uses_the_same_validation(code, fake):
    with request_scope("one", "repo", None):
        value, _ = await code.backend.complete(body(False))
        assert value["choices"][0]["message"]["tool_calls"][0]["id"] == "call_1"
        fake.chat = [stream_of(batch(call(), call(1, "two", "PRIVATE")))]
        with pytest.raises(ProviderError, match="invalid"):
            await code.backend.complete(body(False))


async def test_scoped_message_event_is_checked_and_converted_to_deltas(code, fake):
    get_settings().code_mode = "prefer"
    message = {"role": "assistant", "tool_calls": [call()]}
    event = {"choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]}
    fake.chat = [stream_of(sse_bytes([event]))]
    reply = await post(web_backend(), body(True))
    role, tools, end, done = events_of(reply.content)
    assert role["choices"][0]["delta"] == {"role": "assistant"}
    assert tools["choices"][0]["delta"] == {"tool_calls": [call()]}
    assert end["choices"][0]["finish_reason"] == "tool_calls" and done == "[DONE]"
    message["tool_calls"].append(call(1, "two", "PRIVATE"))
    fake.chat = [stream_of(sse_bytes([event]))]
    rejected(await post(web_backend(), body(True)), True)


async def test_scoped_header_follows_a_move_only_for_the_same_agent_project_model_and_tools(world, codes):
    codes.one.chat, codes.two.chat = [out()], [says("a1"), says("a2")]
    headers = {"X-Agent-Id": "agent-A", "X-Project-Id": "work-A"}
    history = talk("q1", "a1", "q2")
    assert by_code(await ask(world, *talk("q1"), headers=headers, tools=[TOOL]), CODE_B) == "a1"
    runtime("one").route.state.clear()
    assert by_code(await ask(world, *history, headers=headers, tools=[TOOL]), CODE_B) == "a2"
    for changes, model, tool in [({"X-Agent-Id": "agent-B"}, "qwen4-max", TOOL),
                                 ({"X-Project-Id": "work-B"}, "qwen4-max", TOOL),
                                 ({}, "qwen3.8-flash", TOOL), ({}, "qwen4-max", NAMED)]:
        codes.one.chat = [says("new")]
        reply = await ask(world, *history, stream=True, headers={**headers, **changes}, model=model, tools=[tool])
        assert by_code(reply, CODE_A) == "new"
    for sent in codes.one.chat_bodies + codes.two.chat_bodies:
        assert "cache_control" not in json.dumps(sent)
    codes.one.chat = [stream_of(batch(call(), call(1, "two", "PRIVATE")))]
    rejected(await ask(world, *talk("different"), headers=headers, tools=[TOOL]), False)
    assert len(codes.two.chat_bodies) == 2 and not world.a.sent and not world.b.sent


async def test_invalid_first_code_fragment_after_a_web_role_reports_the_validation_error(clock, code, fake, committed):
    get_settings().code_mode = "fallback"
    qwen = StallQwen(clock, stalled(), stalled())
    fake.chat = [stream_of(sse_bytes([chunk({"tool_calls": [call(index=True)]})]), pieces=1)]
    reply = await post(QwenClient(qwen), body(True))
    assert len(fake.chat_bodies) == 1 and reply.status_code == 200
    assert events_of(reply.content)[0]["choices"][0]["delta"]["role"] == "assistant"
    rejected(reply, True)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("other", ['{"a":[1],"b":2}', '{"b":2.0, "a":[1.0]}'])
async def test_duplicate_operations_with_distinct_ids_invalidate_the_batch(code, fake, stream, other):
    get_settings().code_mode = "prefer"
    lookup = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}
    first = call(0, "a", "lookup", '{"a":[1],"b":2}')
    fake.chat = [stream_of(batch(first, call(1, "b", "lookup", other))),
                 stream_of(batch(first, call(1, "b", "lookup", '{"b":2,"a":[true]}')))]
    payload = body(stream, tools=[lookup])
    rejected(await post(web_backend(), payload), stream)
    assert not code.state.fallbacks and not last_row()["timing"]["tool_calls"]
    # Booleans and numbers are distinct, even when Python compares them equal.
    reply = await post(web_backend(), payload)
    assert reply.status_code == 200 and last_row()["timing"]["tool_calls"] == 2
