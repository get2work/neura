"""Real dispatch and response loops. Only the local HTTP source and MCP tools are doubles."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from qwen_proxy import timing
from qwen_proxy.local import adapter
from qwen_proxy.local.config import Config
from qwen_proxy.mcp.agent import Agent
from qwen_proxy.mcp.server import QwenTools
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import app, eventlog
from test_h_agent import FakeManager, call, tool
from test_integration_chat import frames
from test_provider_api import BASE, CHAT, HERE, provider_state  # noqa: F401 (autouse)
from test_provider_tools import READ, TOOLS

TEXT = "/v1/completions"
MODEL = "local/tiny"
USER = {"role": "user", "content": "Hello"}
TURN = {"model": MODEL, "messages": [USER]}
COUNTS = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
FIRST = call("fs__read", {"path": "one"}, "a")
SECOND = call("ping", {}, "b")
KEY = "managed-SECRETkey"


def reply(text="yes", finish="stop", **fields):
    message = {"role": "assistant", "content": text, **fields}
    return {"choices": [{"message": message, "finish_reason": finish, "index": 0}]}


def chunk(text=None, finish=None, **fields):
    return {"choices": [{"index": 0, "delta": {"content": text, **fields}, "finish_reason": finish}]}


@pytest.fixture
async def proxy(monkeypatch):
    factory = Mock(side_effect=AssertionError("unexpected Qwen request"))
    monkeypatch.setattr(eventlog, "_stopping", False)  # ASGITransport skips lifespan startup.
    application = app.create_app(factory)
    local = application.state.providers.local
    local.config = Config(mode="external", model="private-upstream", preset="custom", alias="tiny",
                          context=4096, max_tokens=256, timeout=25)
    h = SimpleNamespace(sent=[], events=[], closed=0, local=local, samples=local._samples, app=application)

    async def complete(url, payload, **kwargs):
        h.sent.append((url, payload, kwargs))
        try:
            for obj in h.events:
                if isinstance(obj, Exception):
                    raise obj
                if callable(obj):
                    await obj()
                else:
                    yield obj
        finally:
            h.closed += 1

    monkeypatch.setattr(adapter, "complete", complete)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application, client=HERE), base_url=BASE) as http:
        h.post = http.post
        h.request = http.request
        yield h
    assert local.active == 0 and h.closed == len(h.sent)
    factory.assert_not_called()


def managed(h):
    h.local.config = replace(h.local.config, mode="managed")
    h.local._engine = "llama"
    h.local._worker = SimpleNamespace(url="private-url", model="private-model", api_key=KEY, running=True,
                                      verified=True, version="b99999")
    h.local._state = "ready"


async def test_json_sanitizes_both_directions_and_records_measured_usage(proxy):
    data = reply("yes", qwen_model="SECRET", annotations=["SECRET"])
    data.update(model="SECRET", id="SECRET", conversation_id="SECRET", parent_id="SECRET",
                usage={**COUNTS, "private": "SECRET"})
    proxy.events = [data]
    body = {**TURN, "messages": [{**USER, "metadata": "SECRET"}], "api_key": "SECRET", "provider": "local",
            "agent_id": "SECRET", "project_id": "SECRET", "extra_body": {"model": "SECRET"}}
    result = await proxy.post(CHAT, json=body, headers={"Authorization": "Bearer SECRET", "Idempotency-Key": "SECRET"})
    assert result.status_code == 200, result.text
    [(url, payload, kwargs)] = proxy.sent
    assert url == proxy.local.config.url and kwargs == {"timeout": 25, "stream": False}
    assert payload == {"model": "private-upstream", "messages": [USER], "temperature": 0.7,
                       "top_p": 0.95, "max_tokens": 256, "stream": False}
    answer = result.json()
    assert answer["object"] == "chat.completion" and answer["model"] == MODEL and answer["usage"] == COUNTS
    assert answer["id"].startswith("chatcmpl-") and answer["choices"] == reply()["choices"]
    [sample] = proxy.samples
    assert sample["ok"] and (sample["model"], sample["prompt"], sample["completion"]) == (MODEL, 10, 4)
    assert sample["first_ms"] is None and sample["duration_ms"] >= 0
    [row] = eventlog.REQUESTS.recent()
    assert row.provider == row.backend == "local" and row.model == row.model_used == MODEL
    assert row.usage == {"kind": "measured", "tokens": 14} and row.timing.answer_chars == 3
    assert "SECRET" not in result.text + str(row.as_dict()) + str(sample)


@pytest.mark.parametrize("stream", [True, False])
async def test_text_prompt_is_one_chat_and_returns_only_text_choices(proxy, stream):
    proxy.events = ([chunk("¡"), chunk("sí", "length"), {"choices": [], "usage": COUNTS}] if stream else
                    [{**reply("¡sí", "length"), "usage": COUNTS}])
    result = await proxy.post(TEXT, json={"model": MODEL, "prompt": ["Hello"], "stream": stream,
                                          "temperature": 0, "top_p": 0.4, "stop": ["END"], "max_completion_tokens": 5})
    assert result.status_code == 200, result.text
    [(_, payload, kwargs)] = proxy.sent
    assert kwargs["stream"] is stream and payload["messages"] == [USER]
    assert (payload["max_tokens"], payload["temperature"], payload["top_p"], payload["stop"]) == (5, 0, 0.4, ["END"])
    parts = frames(result.text) if stream else [result.json()]
    if stream:
        assert parts.pop() == "[DONE]" and parts[-1]["choices"] == []
    assert all(p["object"] == "text_completion" and p["model"] == MODEL for p in parts)
    assert len({p["id"] for p in parts}) == 1 and parts[-1]["usage"] == COUNTS
    choices = [c for p in parts for c in p["choices"]]
    assert "".join(c["text"] for c in choices) == "¡sí" and choices[-1]["finish_reason"] == "length"
    assert all(c["logprobs"] is None and not c.keys() & {"delta", "message"} for c in choices)


async def test_context_caps_generation_not_history_and_keeps_estimates_out_of_usage(proxy):
    proxy.events = [reply()]
    proxy.local.config = replace(proxy.local.config, context=512)
    rows = [{"role": "system", "content": "語" * 350}, USER]
    result = await proxy.post(CHAT, json={**TURN, "messages": rows})
    [(_, payload, _)] = proxy.sent
    assert payload["messages"] == rows and 0 < payload["max_tokens"] < 256
    assert payload["max_tokens"] == int(result.headers["X-Local-Max-Tokens"])
    assert payload["max_tokens"] + int(result.headers["X-Local-Estimated-Prompt-Tokens"]) == 512
    assert result.json()["usage"] is None and proxy.samples[0]["prompt"] is None
    assert eventlog.REQUESTS.recent()[0].usage["kind"] == "unavailable"
    large = {"type": "function", "function": {"name": "fs__read", "description": "x" * 2048}}
    for changes in ({"messages": rows + rows}, {"tools": [large]}):
        bad = await proxy.post(CHAT, json={**TURN, **changes})
        assert bad.status_code == 400 and "approximate" in bad.text
    assert len(proxy.sent) == 1


async def test_inline_vision_only_and_private_part_fields_removed(proxy):
    proxy.events = [reply()]

    async def image(url):
        parts = [{"type": "text", "text": "Describe", "token": "SECRET"},
                 {"type": "image_url", "image_url": {"url": url, "detail": "low", "headers": "SECRET"}}]
        return await proxy.post(CHAT, json={**TURN, "messages": [{"role": "user", "content": parts}]})

    url = "data:image/png;base64,iVBORw0KGgo="
    assert (await image(url)).status_code == 400
    proxy.local.config = replace(proxy.local.config, vision=True)
    for bad in ("https://SECRET.invalid/a", "file:///SECRET", "data:text/html;base64,dA==", "data:image/png;base64,!"):
        refused = await image(bad)
        assert refused.status_code == 400 and "SECRET" not in refused.text
    assert (await image(url)).status_code == 200
    [(_, payload, _)] = proxy.sent
    assert payload["messages"][0]["content"] == [{"type": "text", "text": "Describe"},
                                                {"type": "image_url", "image_url": {"url": url, "detail": "low"}}]


async def test_invalid_inputs_never_submit(proxy):
    for fields in ({"temperature": True}, {"temperature": 2.1}, {"top_p": 0}, {"stream": 1}, {"n": 2}, {"n": True},
                   {"max_tokens": -1}, {"max_tokens": 1, "max_completion_tokens": 2}, {"stop": [2]}, {"messages": []},
                   {"tools": [READ, READ]}, {"tools": [{"name": "SECRET invalid"}]}, {"tool_choice": "required"},
                   {"messages": [{"role": "assistant", "tool_calls": [FIRST]}]}, {"messages": [{"role": "wrong"}]},
                   {"messages": [{"role": "user", "content": [{"type": "file", "file": "SECRET"}]}]},
                   {"messages": [{"role": "tool", "tool_call_id": "a", "content": "SECRET"}]}):
        result = await proxy.post(CHAT, json={**TURN, **fields})
        assert result.status_code == 400 and result.json()["error"]["code"].startswith("local_"), fields
        assert "SECRET" not in result.text
    for fields in ({"prompt": [1]}, {"prompt": ["a", "b"]}, {"prompt": "a", "tools": TOOLS}):
        assert (await proxy.post(TEXT, json={"model": MODEL, **fields})).status_code == 400
    assert not proxy.sent


async def test_native_batch_round_trip_through_agent_and_fake_manager(proxy):
    manager = FakeManager([tool("fs__read", auto=True)])
    request = reply(None, "tool_calls", tool_calls=[FIRST])
    answers = [request, reply("done")]

    async def post(url, payload):
        proxy.events = [answers.pop(0)]
        result = await proxy.post(CHAT, json=payload)
        assert result.status_code == 200, result.text
        if answers:
            assert not manager.calls and result.json()["choices"] == request["choices"]
        return result.json()

    result = await Agent(manager, base_url=BASE, model=MODEL, http=post).run("Hello")
    assert result.answer == "done" and manager.calls == [("fs__read", {"path": "one"})]
    [(_, first, _), (_, second, _)] = proxy.sent
    assert "agent_id" not in first and first["tools"] == [tool("fs__read", auto=True).to_openai()]
    assert second["messages"] == [USER, request["choices"][0]["message"],
                                  {"role": "tool", "tool_call_id": "a", "content": "ran fs__read"}]
    assert eventlog.REQUESTS.tool_calls == 1
    proxy.events = [request]
    bad = await proxy.post(CHAT, json={**TURN, "tools": TOOLS, "messages": second["messages"]})
    assert bad.status_code == 502 and eventlog.REQUESTS.tool_calls == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_no_partial_or_ambiguous_batches(proxy, stream):
    for calls, fields, finish, text in [
        ([FIRST, call("unknown", {}, "c")], {}, "tool_calls", None),
        ([FIRST, dict(SECOND, id="a")], {}, "tool_calls", None),
        ([FIRST, dict(FIRST, id="c")], {}, "tool_calls", None),
        ([FIRST, call("fs__read", '{"path":"SECRET","path":"two"}', "c")], {}, "tool_calls", None),
        ([FIRST, call("fs__read", {"path": 3}, "c")], {}, "tool_calls", None),
        ([FIRST, call("ping", "{", "c")], {}, "tool_calls", None),
        ([FIRST], {"tool_choice": "none"}, "tool_calls", None),
        ([FIRST], {"tools": []}, "tool_calls", None),
        ([FIRST], {"tool_choice": {"type": "function", "function": {"name": "ping"}}}, "tool_calls", None),
        ([FIRST, SECOND], {"parallel_tool_calls": False}, "tool_calls", None),
        ([FIRST], {}, "tool_calls", "SECRET"), ([FIRST], {}, "length", None), ([FIRST], {}, "stop", None),
        ([], {}, "tool_calls", None), ([], {"tool_choice": "required"}, "stop", "SECRET"),
        ([], {}, "stop", '{"tool_calls": [{"name": "SECRET"'),
    ]:
        if stream:
            proxy.events = [chunk(text, finish, tool_calls=[dict(c, index=i) for i, c in enumerate(calls)])]
        else:
            proxy.events = [reply(text, finish, tool_calls=calls)]
        result = await proxy.post(CHAT, json={**TURN, "tools": TOOLS, "stream": stream, **fields})
        assert result.status_code == (200 if stream else 502), result.text
        assert "SECRET" not in result.text and "fs__read" not in result.text and "one" not in result.text
        if stream:
            parts = frames(result.text)
            assert parts[-1] == "[DONE]" and parts[-2]["error"]["code"] == "local_response"
        assert eventlog.REQUESTS.recent()[0].error_status == 502
    assert not eventlog.REQUESTS.tool_calls and not any(s["ok"] for s in proxy.samples)
    assert len(proxy.samples) == len(proxy.sent)


async def test_batched_stream_only_after_termination(proxy):
    initial = chunk(tool_calls=[dict(call("fs__read", '{"path":', "a"), index=0), dict(SECOND, index=1)])
    final = chunk(finish="tool_calls", tool_calls=[{"index": 0, "function": {"arguments": ' "one"}'}}])
    body = {**TURN, "tools": TOOLS, "stream": True}
    for tail in ([ProviderError("local_interrupted", "Ended early.")], [chunk("secret")], [{"usage": {}}]):
        proxy.events = [initial, final, *tail]
        result = await proxy.post(CHAT, json=body)
        assert "fs__read" not in result.text and "error" in frames(result.text)[-2]
    for malformed in ([dict(FIRST, index=1)], [dict(FIRST, index=False)], [FIRST],
                      [dict(FIRST, index=0), dict(SECOND, index=0)]):
        proxy.events = [chunk(tool_calls=malformed, finish="tool_calls")]
        result = await proxy.post(CHAT, json=body)
        assert "fs__read" not in result.text and "error" in frames(result.text)[-2]
    proxy.events = [initial, final, {"choices": [], "usage": COUNTS}]
    result = await proxy.post(CHAT, json=body)
    role, batch, finish, usage, done = frames(result.text)
    assert role["choices"][0]["delta"]["role"] == "assistant"
    assert batch["choices"][0]["delta"]["tool_calls"] == [dict(FIRST, index=0), dict(SECOND, index=1)]
    assert finish["choices"][0]["finish_reason"] == "tool_calls" and usage["usage"] == COUNTS and done == "[DONE]"
    assert eventlog.REQUESTS.tool_calls == 2


async def test_empty_mixed_malformed_or_extra_json_never_retries(proxy, caplog):
    for events in ([], [reply(), reply()], [reply("")], [reply("x", None)], [reply("x", "unknown")],
                   [reply("SECRET", role="user")], [reply(1)], [reply("ok", function_call={})],
                   [reply("ok", partial=True)], [{**reply(), "usage": {**COUNTS, "prompt_tokens": True}}],
                   [{"choices": reply()["choices"] * 2}], [{"error": "SECRET"}], [RuntimeError("SECRET")]):
        proxy.events = events
        before = len(proxy.sent)
        result = await proxy.post(CHAT, json=TURN)
        assert result.status_code == 502 and result.json()["error"]["code"] == "local_response"
        assert len(proxy.sent) == before + 1 and "SECRET" not in result.text + caplog.text
    assert len(proxy.samples) == len(proxy.sent) and not any(s["ok"] for s in proxy.samples)


async def test_fragmented_managed_key_never_escapes_and_only_managed_uses_it(proxy, caplog):
    managed(proxy)
    body = {**TURN, "stream": True, "api_key": "caller"}
    proxy.events = [chunk("Hello managed-S"), chunk("ECR"), chunk("ETkey", "stop")]
    result = await proxy.post(CHAT, json=body)
    [(_, payload, kwargs)] = proxy.sent
    assert kwargs["api_key"] == KEY and KEY not in str(payload) and "caller" not in str(payload)
    assert "Hello " in result.text and "managed-S" not in result.text + caplog.text
    assert frames(result.text)[-2]["error"]["code"] == "local_response"
    assert not proxy.samples[0]["ok"]
    proxy.events = [chunk("m"), chunk("any m", "stop")]
    result = await proxy.post(CHAT, json=body)
    assert "".join(c["delta"].get("content", "") for p in frames(result.text)[:-1] for c in p["choices"]) == "many m"


async def exchange(proxy, body, sent, leave, *, block_send=False):
    raw = json.dumps(body).encode()
    scope = {"type": "http", "method": "POST", "scheme": "http", "path": CHAT, "query_string": b"",
             "client": HERE, "server": ("127.0.0.1", 8090), "http_version": "1.1", "asgi": {"spec_version": "2.4"},
             "headers": [(b"host", b"127.0.0.1:8090"), (b"content-type", b"application/json")]}

    async def receive():
        nonlocal raw
        if raw:
            data, raw = raw, b""
            return {"type": "http.request", "body": data}
        await leave.wait()
        return {"type": "http.disconnect"}

    async def send(event):
        data = event.get("body", b"")
        sent.extend(data)
        if block_send and b"first" in data:
            leave.set()
            await asyncio.Future()

    await asyncio.wait_for(proxy.app(scope, receive, send), 15)


async def test_stream_is_live_and_first_token_is_not_role_or_end(proxy, monkeypatch):
    now = 0.0
    monkeypatch.setattr(timing, "clock", lambda: now)
    sent = bytearray()

    async def before_text():
        nonlocal now
        now = 0.25

    async def after_text():
        nonlocal now
        assert b"first" in sent
        now = 1.25

    proxy.events = [chunk(role="assistant"), before_text, chunk("first"), after_text,
                    chunk(" second", "stop"), {"choices": [], "usage": COUNTS}]
    await exchange(proxy, {**TURN, "stream": True}, sent, asyncio.Event())
    role, first, second, finish, usage, done = frames(sent.decode())
    assert first["choices"][0]["delta"] == {"content": "first"} and done == "[DONE]"
    assert second["choices"][0]["delta"] == {"content": " second"} and usage["usage"] == COUNTS
    [sample] = proxy.samples
    assert (sample["first_ms"], sample["duration_ms"], sample["ok"]) == (250, 1250, True)
    [row] = eventlog.REQUESTS.recent()
    assert row.timing.attempts == 1 and row.timing.answered == 0.25 and row.timing.ended == 1.25
    assert row.tokens == {"prompt": 10, "completion": 4} and row.timing.finish_reason == "stop"


@pytest.mark.parametrize("stream,block_send", [(False, False), (True, False), (True, True)])
async def test_disconnect_closes_upstream_before_slot_release(proxy, stream, block_send):
    leave = asyncio.Event()

    async def stall():
        leave.set()
        await asyncio.Future()

    proxy.events = [chunk("first"), stall] if stream else [stall]
    sent = bytearray()
    await exchange(proxy, {**TURN, "stream": stream}, sent, leave, block_send=block_send)
    assert b"[DONE]" not in sent and proxy.closed == 1 and not proxy.local.active
    [sample] = proxy.samples
    assert not sample["ok"] and sample["completion"] is None


async def test_interrupted_stream_keeps_idempotency_claim_and_never_sends_success(proxy):
    body = {**TURN, "stream": True}
    headers = {"Idempotency-Key": "one-request"}
    proxy.events = [chunk("started"), ProviderError("local_timeout", "Timed out.", 504, uncertain=True)]
    result = await proxy.post(CHAT, json=body, headers=headers)
    role, text, error, done = frames(result.text)
    assert text["choices"][0]["delta"]["content"] == "started"
    assert error["error"]["code"] == "local_timeout" and done == "[DONE]"
    assert eventlog.REQUESTS.recent()[0].error_status == 504
    repeated = await proxy.post(CHAT, json=body, headers=headers)
    assert repeated.status_code == 409 and len(proxy.sent) == 1
    [sample] = proxy.samples
    assert not sample["ok"] and sample["first_ms"] is not None


@pytest.mark.parametrize("stream", [False, True])
async def test_outer_cancellation_cleans_up_and_propagates(proxy, stream):
    started = asyncio.Event()

    async def stall():
        started.set()
        await asyncio.Future()

    proxy.events = [stall]
    task = asyncio.create_task(proxy.post(CHAT, json={**TURN, "stream": stream}))
    try:
        await asyncio.wait_for(started.wait(), 15)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    [sample] = proxy.samples
    assert not sample["ok"] and sample["first_ms"] is None and proxy.closed == 1


OBJECT = {"type": "json_object"}
SCHEMA = {"type": "object", "properties": {"x": {"type": "array", "items": {"type": "integer"}}},
          "required": ["x"], "additionalProperties": False}
FORMAT = {"type": "json_schema", "json_schema": {"name": "report", "schema": SCHEMA, "strict": True}}
HISTORY = [USER, {"role": "assistant", "content": None, "tool_calls": [FIRST]},
           {"role": "tool", "tool_call_id": "a", "content": "ok"}]


async def test_disabled_capabilities_include_tool_history(proxy):
    proxy.local.config = replace(proxy.local.config, tools=False)
    proxy.events = [reply()]
    for fields in ({"tools": TOOLS}, {"tools": TOOLS, "tool_choice": "none"}, {"messages": HISTORY},
                   {"response_format": OBJECT}, {"response_format": FORMAT}):
        result = await proxy.post(CHAT, json={**TURN, **fields})
        assert result.status_code == 400 and "disabled" in result.text.lower()
    assert not proxy.sent
    assert (await proxy.post(CHAT, json={**TURN, "response_format": {"type": "text"}})).status_code == 200


@pytest.mark.parametrize("fields", [{"tools": TOOLS}, {"messages": HISTORY}, {"response_format": FORMAT},
                                    {"response_format": OBJECT}, {"vision": True}])
async def test_managed_muse_capability_requires_its_own_build(proxy, fields):
    from qwen_proxy.local.compatibility import minimum

    managed(proxy)
    config = proxy.local.config = replace(proxy.local.config, preset="muse-glimmer-1.5-30b", model="",
                                         structured="response_format" in fields, vision="vision" in fields)
    base = minimum("llama", replace(config, vision=False, tools=False, structured=False))
    proxy.local._worker.version = base
    if config.vision:
        fields = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]}]}
    body = {**TURN, "model": config.model_id, **fields}
    proxy.events = [reply('{"x":[1]}')]
    bad = await proxy.post(CHAT, json=body)
    assert bad.status_code == 503 and bad.json()["error"]["code"] == "local_build", bad.text
    assert "update" in bad.text.lower() and not proxy.sent
    required = minimum("llama", config, tools=not config.vision and not config.structured, structured=config.structured)
    assert required != base and required in bad.text
    proxy.local._worker.version = required
    assert (await proxy.post(CHAT, json=body)).status_code == 200


@pytest.mark.parametrize("fmt", [OBJECT, FORMAT])
@pytest.mark.parametrize("stream", [True, False])
async def test_structured_output_validated_before_emission(proxy, fmt, stream):
    proxy.local.config = replace(proxy.local.config, structured=True)
    text = ' {"x": [1,2]}\n'
    body = {**TURN, "response_format": fmt, "stream": stream}
    proxy.events = [chunk(text[:6]), chunk(text[6:], "stop")] if stream else [reply(text)]
    result = await proxy.post(CHAT, json=body)
    assert result.status_code == 200, result.text
    [(_, payload, _)] = proxy.sent
    assert payload["response_format"] == fmt
    if stream:
        role, content, finish, done = frames(result.text)
        assert content["choices"][0]["delta"]["content"] == text and done == "[DONE]"
    else:
        assert result.json()["choices"][0]["message"]["content"] == text
    invalid = [("[]", "stop"), ('{"x":1,"x":2}', "stop"), ('{"x":NaN}', "stop"), ("{} {}", "stop"),
               ('{"x":[1]}', "length"), ('{"x":', "stop")]
    if fmt == FORMAT:
        invalid.extend([("{}", "stop"), ('{"x":[false]}', "stop"), ('{"x":[],"y":0}', "stop")])
    for value, reason in invalid:
        proxy.events = ([chunk(value[:1], reasoning_content="SECRET"), chunk(value[1:], reason)] if stream else
                        [reply(value, reason, reasoning_content="SECRET")])
        result = await proxy.post(CHAT, json=body)
        if stream:
            error, done = frames(result.text)
            assert done == "[DONE]"
        else:
            assert result.status_code == 502
            error = result.json()
        assert error["error"]["code"] == "local_response" and "SECRET" not in result.text
        assert not proxy.samples[-1]["ok"]


async def test_unsupported_formats_rejected_before_transport(proxy):
    proxy.local.config = replace(proxy.local.config, structured=True)
    deep = {"type": "integer"}
    for _ in range(20):
        deep = {"type": "array", "items": deep}
    formats = ["json_object", {"type": "xml"}, dict(OBJECT, schema=SCHEMA),
               dict(FORMAT, json_schema=dict(FORMAT["json_schema"], strict=False))]
    for bad in ({"$ref": "https://SECRET.invalid/"}, {"$ref": "#"}, {"type": "string", "pattern": ".*"},
                {"type": "object"}, {"type": "string", "description": "a" * 65536}, deep):
        schema = dict(SCHEMA, properties={"x": bad})
        formats.append(dict(FORMAT, json_schema=dict(FORMAT["json_schema"], schema=schema)))
    for fmt in formats:
        result = await proxy.post(CHAT, json={**TURN, "response_format": fmt})
        assert result.status_code == 400 and "SECRET" not in result.text
    for fields in ({"tools": TOOLS}, {"messages": HISTORY}):
        assert (await proxy.post(CHAT, json={**TURN, **fields, "response_format": FORMAT})).status_code == 400
    assert not proxy.sent


@pytest.mark.parametrize("upstream", ["private-turn", None])
async def test_agent_suppresses_repeated_tool_turn_with_new_call_ids(proxy, upstream):
    manager = FakeManager([tool("fs__read", auto=True)])
    ids = []

    async def post(url, payload):
        if len(ids) < 2:
            obj = reply(None, "tool_calls", tool_calls=[dict(FIRST, id=str(len(ids)))])
            if upstream:
                obj["id"] = upstream
        else:
            obj = reply("done")
        proxy.events = [obj]
        result = await proxy.post(CHAT, json=payload)
        assert "private-turn" not in result.text
        ids.append(result.json()["id"])
        return result.json()

    result = await Agent(manager, base_url=BASE, model=MODEL, http=post).run("Hello")
    assert result.answer == "done" and manager.calls == [("fs__read", {"path": "one"})]
    assert ids[0] == ids[1] and bool(ids[0]) == bool(upstream)


async def test_reasoning_returned_to_mcp_on_request(proxy):
    async def http(method, url, payload, timeout):
        result = await proxy.request(method, url, json=payload)
        assert result.status_code == 200, result.text
        return result.json()

    proxy.events = [reply("yes", reasoning_content="thought")]
    mcp = QwenTools(url=BASE, model=MODEL, http=http)
    assert "thought" in await mcp.ask_qwen("Hello", include_reasoning=True)
    assert await mcp.ask_qwen("Hello") == "yes"


async def test_live_stream_with_tool_choice_none(proxy):
    sent = bytearray()

    async def before_finish():
        assert b"thought" in sent and b"first" in sent

    proxy.events = [chunk(reasoning_content="thought"), chunk("first"), before_finish, chunk(" last", "stop")]
    await exchange(proxy, dict(TURN, stream=True, tools=TOOLS, tool_choice="none"), sent, asyncio.Event())
    role, thought, first, last, finish, done = frames(sent.decode())
    assert thought["choices"][0]["delta"] == {"reasoning_content": "thought"}
    assert first["choices"][0]["delta"] == {"content": "first"} and done == "[DONE]"


async def test_reasoning_echo_protection_and_no_early_release_for_tool_streams(proxy):
    managed(proxy)
    proxy.events = [chunk(reasoning_content=KEY[:6]), chunk("ok", "stop", reasoning_content=KEY[6:])]
    result = await proxy.post(CHAT, json={**TURN, "stream": True})
    assert KEY[:6] not in result.text and "error" in frames(result.text)[-2]
    proxy.events = [reply("yes", reasoning_content=KEY)]
    assert (await proxy.post(CHAT, json=TURN)).status_code == 502
    proxy.events = [chunk(reasoning_content="SECRET"), chunk(tool_calls=[dict(FIRST, index=0)], finish="length")]
    result = await proxy.post(CHAT, json={**TURN, "tools": TOOLS, "stream": True})
    error, done = frames(result.text)
    assert done == "[DONE]" and "error" in error and "SECRET" not in result.text


@pytest.mark.parametrize("engine,version", [("llama", "b10000"), ("mlx", "0.1.0"), ("vllm", "unknown")])
async def test_plain_text_still_needs_base_build_of_active_engine(proxy, engine, version):
    from qwen_proxy.local.compatibility import minimum

    managed(proxy)
    proxy.local._engine = engine
    proxy.local._worker.version = version
    proxy.events = [reply()]
    bad = await proxy.post(TEXT, json={"model": MODEL, "prompt": "hi"})
    assert bad.status_code == 503 and bad.json()["error"]["code"] == "local_build" and not proxy.sent
    proxy.local._worker.version = minimum(engine, proxy.local.config)
    assert (await proxy.post(TEXT, json={"model": MODEL, "prompt": "hi"})).status_code == 200


async def test_tool_stream_has_one_opaque_turn_identity_or_fails_closed(proxy):
    body = dict(TURN, tools=TOOLS, stream=True)
    first = dict(chunk(role="assistant"), id="private-upstream-id")
    last = dict(chunk(tool_calls=[dict(FIRST, index=0)], finish="tool_calls"), id=first["id"])
    proxy.events = [first, dict(last, id="changed")]
    error, done = frames((await proxy.post(CHAT, json=body)).text)
    assert "error" in error and done == "[DONE]"
    proxy.events = [first, last]
    role, batch, finish, done = frames((await proxy.post(CHAT, json=body)).text)
    assert role["id"] == batch["id"] == finish["id"] and first["id"] not in batch["id"]
    assert batch["choices"][0]["delta"]["tool_calls"] == [dict(FIRST, index=0)]
    proxy.events = [dict(reply(None, "tool_calls", tool_calls=[FIRST]), id=first["id"])]
    assert (await proxy.post(CHAT, json=dict(body, stream=False))).json()["id"] == batch["id"]


async def test_text_completions_validate_structured_json_too(proxy):
    proxy.local.config = replace(proxy.local.config, structured=True)
    body = {"model": MODEL, "prompt": "hi", "response_format": FORMAT, "stream": True}
    proxy.events = [chunk('{"x":'), chunk('[5]}', "stop")]
    content, finish, done = frames((await proxy.post(TEXT, json=body)).text)
    assert content["choices"][0]["text"] == '{"x":[5]}' and finish["choices"][0]["finish_reason"] == "stop"
    proxy.events = [chunk('{"x":1}', "stop")]
    error, done = frames((await proxy.post(TEXT, json=body)).text)
    assert "error" in error and done == "[DONE]"


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
async def test_explicit_budget_must_fit_output_limit_and_running_context(proxy, monkeypatch, field):
    monkeypatch.setattr(type(proxy.local), "effective_context", property(lambda _: 512), raising=False)
    proxy.events = [reply()]
    for rows, limit in (([USER], 257), ([USER, {"role": "user", "content": "語" * 350}], 150)):
        result = await proxy.post(CHAT, json={**TURN, "messages": rows, field: limit})
        assert result.status_code == 400 and result.json()["error"]["code"] == "local_context"
    assert not proxy.sent
    result = await proxy.post(CHAT, json={**TURN, "messages": rows, field: 140})
    assert result.status_code == 200 and result.headers["X-Local-Context-Tokens"] == "512"
    [(_, payload, _)] = proxy.sent
    assert payload["messages"] == rows and payload["max_tokens"] == 140


async def test_million_token_history_and_very_long_stream(proxy, monkeypatch):
    proxy.local.config = replace(proxy.local.config, context=2**21, timeout=604800,
                                 prompt_timeout=7200, first_token_timeout=5400, idle_timeout=600)
    now = 100.0
    monkeypatch.setattr(timing, "clock", lambda: now)

    async def wait():
        nonlocal now
        now += 4000

    rows = [{"role": "system", "content": "語" * 2**20}, USER]
    counts = {"prompt_tokens": 1048600, "completion_tokens": 15}
    proxy.events = [chunk(role="assistant"), wait, chunk(reasoning="thinking"), wait, chunk("ok", "stop"),
                    {"choices": [], "usage": counts}]
    result = await proxy.post(CHAT, json={**TURN, "messages": rows, "stream": True})
    role, thought, answer, finish, usage, done = frames(result.text)
    assert thought["choices"][0]["delta"] == {"reasoning_content": "thinking"}
    assert done == "[DONE]" and usage["usage"]["total_tokens"] == 1048615
    [(_, payload, kwargs)] = proxy.sent
    assert payload["messages"] == rows
    assert kwargs == {"timeout": 604800, "stream": True, "prompt_timeout": 7200,
                      "first_token_timeout": 5400, "idle_timeout": 600}
    [sample] = proxy.samples
    assert sample["prompt"] == 1048600 and sample["first_ms"] == 4000000 and sample["duration_ms"] == 8000000


async def test_no_unverified_per_request_reasoning_controls(proxy):
    proxy.events = [reply()]
    for fields in ({"reasoning_budget": 64}, {"reasoning_effort": "high"}, {"thinking_budget": 1},
                   {"reasoning": {"effort": "low"}}, {"extra_body": {"reasoning_budget": 0}},
                   {"chat_template_kwargs": {"enable_thinking": True}}, {"truncate_prompt_tokens": 80}):
        result = await proxy.post(CHAT, json={**TURN, **fields})
        assert result.status_code == 400 and result.json()["error"]["code"] == "local_request"
    assert not proxy.sent


async def test_upstream_context_loss_and_inconsistent_usage_never_succeed(proxy):
    proxy.events = [dict(reply(), truncated=False, usage=COUNTS)]
    assert (await proxy.post(CHAT, json=TURN)).status_code == 200
    for obj in (dict(reply("SECRET"), truncated=True), reply("SECRET", prompt_truncated=True),
                dict(reply("SECRET"), timings={"truncated": True}),
                dict(reply("SECRET"), usage={**COUNTS, "prompt_tokens_details": {"truncated_tokens": 5}}),
                dict(reply("SECRET"), usage={"prompt_tokens": 4096, "completion_tokens": 1}),
                dict(reply("SECRET"), usage={"prompt_tokens": 40, "completion_tokens": 257})):
        proxy.events = [obj]
        result = await proxy.post(CHAT, json=TURN)
        assert result.status_code == 502 and "SECRET" not in result.text and not proxy.samples[-1]["ok"]
    proxy.events = [chunk(tool_calls=[dict(FIRST, index=0)], finish="tool_calls"),
                    {"choices": [], "usage": {**COUNTS, "truncated": True}}]
    result = await proxy.post(CHAT, json=dict(TURN, stream=True, tools=TOOLS))
    error, done = frames(result.text)
    assert error["error"]["code"] == "local_context" and done == "[DONE]" and "fs__read" not in result.text
    assert not proxy.samples[-1]["ok"] and len(proxy.samples) == len(proxy.sent)


async def test_assistant_reasoning_history_survives_tool_round_trip(proxy):
    rows = [USER, dict(HISTORY[1], reasoning_content="choose the file"), HISTORY[2]]
    proxy.events = [reply("yes", reasoning="done")]
    result = await proxy.post(CHAT, json=dict(TURN, messages=rows, tools=TOOLS))
    assert result.json()["choices"][0]["message"]["reasoning_content"] == "done"
    assert proxy.sent[0][1]["messages"] == rows
    [row] = eventlog.REQUESTS.recent()
    assert row.timing.thought is None and row.timing.answered is None and row.timing.reasoning_chars == 4
    for value in (True, ["invalid"]):
        rows[1]["reasoning_content"] = value
        assert (await proxy.post(CHAT, json=dict(TURN, messages=rows))).status_code == 400
    assert len(proxy.sent) == 1


async def test_buffered_stream_has_a_separate_bound_on_retained_output(proxy, monkeypatch):
    monkeypatch.setattr(adapter, "_MAX_BUFFERED", 10)
    proxy.events = [chunk("SECRET"), chunk("split", "stop")]
    result = await proxy.post(CHAT, json=dict(TURN, tools=TOOLS, stream=True))
    error, done = frames(result.text)
    assert error["error"]["code"] == "local_response" and done == "[DONE]" and "SECRET" not in result.text
