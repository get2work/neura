"""Scoped Qwen web: reject the raw batch, not just what survived the legacy parser."""

import asyncio
import json

import httpx
import pytest

from qwen_proxy.chat_cache import CACHE
from qwen_proxy.client import QwenClient
from qwen_proxy.providers.protocol import parse_answer
from qwen_proxy.server import app as server
from qwen_proxy.settings import Settings, set_settings
from test_c_client import content, sse
from test_direct_object_response import unpack
from test_integration_chat import LOOKUP, FakeQwen, frames, fresh_state, qwen_sse  # noqa: F401 (autouse)
from test_mlx_repair import answer


FIRST = '{"name":"lookup","arguments":{"q":"PRIVATE"}}'
SECOND = '{"name":"lookup","arguments":{"q":"two"}}'


def batch(*items):
    return '{"tool_calls":[' + ','.join(items) + ']}'


def delta(**fields):
    return {"choices": [{"delta": fields}]}


def native(args='{"q":"PRIVATE"}', name="lookup", **fields):
    return delta(function_call={"name": name, "arguments": args, **fields})


@pytest.fixture(params=[False, True], ids=["json", "stream"])
def stream(request):
    return request.param


@pytest.fixture
async def post(stream, monkeypatch):
    set_settings(Settings(ui=False, fallback_models="qwen3.8-max"))
    monkeypatch.setattr(server, "PREFLIGHT_SECONDS", 60)
    qwen = FakeQwen()
    backend = QwenClient(qwen)
    app = server.create_app(backend_factory=lambda: backend)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as http:
        async def send(raw, **scope):
            qwen.replies[:] = [raw, qwen_sse("unexpected fallback")]
            response = await http.post("/v1/chat/completions", json={
                "model": "qwen4-max", "tools": [LOOKUP], "stream": stream,
                "messages": [{"role": "user", "content": "Look up both."}], **scope,
            })
            assert len(qwen.replies) == 1, response.text
            return response, qwen.called("stream")[-1]["payload"]["messages"][0]

        yield send


async def rejected(post, raw):
    response, _ = await post(raw, agent_id="reader")
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] in ("invalid_tool_calls", "invalid_tool_arguments")
    assert "PRIVATE" not in response.text and '"tool_calls":' not in response.text
    assert not CACHE


@pytest.mark.parametrize("name", ["unknown", "lookup"])
async def test_unknown_or_identical_sibling_is_not_filtered(post, name):
    good = {"name": "lookup", "arguments": {"q": "a", "k": 1}}
    await rejected(post, qwen_sse(json.dumps({"tool_calls": [good, dict(good, name=name)]})))


@pytest.mark.parametrize("text", [
    batch(FIRST, FIRST), batch(FIRST, "null"), batch(FIRST, "", SECOND), batch(FIRST, '{}'),
    batch(FIRST, SECOND.replace('"two"', '4')), batch(FIRST, SECOND.replace("lookup", "unknown")),
    batch(FIRST, SECOND.replace('"two"', '"two","q":"three"')), batch(FIRST, SECOND)[:-1],
    batch(FIRST, SECOND)[:-6], batch(FIRST) + batch(SECOND), batch(FIRST) + '{"tool_calls":[',
    'Example:\n' + batch(FIRST), '```json\n' + batch(FIRST) + '\n```', '<tool_call>' + FIRST + '</tool_call>',
    batch(FIRST) + '<function=other></function>', batch(FIRST) + ' suffix', '{"tool_calls":[',
    '{"tool_calls":[' + FIRST + '],"tool_calls":[' + SECOND + ']}',
])
async def test_no_salvage_or_examples(post, text):
    await rejected(post, qwen_sse(text[:14], text[14:], think="Thinking"))


@pytest.mark.parametrize("raw", [
    sse(native(), native()), sse(native(id="a"), native(id="b")),
    sse(native(id="a"), native('{"q":"two"}', id="a")), sse(native(), native(name="unknown")),
    sse(native(), native('{"q":')), sse(native(), native('{"q":"x","q":"y"}')),
    sse(native(), native('{"q":2}')), sse(native(name="unknown")),
    sse(native(), content(batch(FIRST))), sse(native(), content(batch(SECOND))),
    sse(delta(function_call={"arguments": "{"}), content(batch(FIRST))),
    sse(content(batch(FIRST)), delta(tool_calls=[{}])), sse(native(), delta(role="function", name="lookup"), native()),
    sse(content(batch(FIRST)), {"choices": [{"finish_reason": "length"}]}),
    sse(answer(batch(FIRST), "typing")), sse(answer(batch(FIRST), "aborted"), answer()),
    sse(delta(phase="image_gen", status="typing", content="https://example.org/PRIVATE"), answer(batch(FIRST))),
    sse(answer(batch(FIRST)), answer(status="typing")), sse(native(), delta(function_call={})),
    sse(native(), {"choices": [{"finish_reason": "length"}]}),
    sse(content(batch(FIRST))).removesuffix("data: [DONE]\n\n"),
    'data: {broken\n\n' + sse(answer(batch(FIRST))),
    sse(native()).replace('"name": "lookup"', '"name": "other", "name": "lookup"'),
    sse(content(batch(FIRST)), {"error": {"message": "interrupted"}}),
])
async def test_native_and_transport_damage(post, raw):
    await rejected(post, raw)


@pytest.mark.parametrize("raw", [
    sse(content(batch(FIRST)[:-2]), delta(phase="unexpected", content="," + FIRST.replace("lookup", "unknown")),
        content("]}")),
    sse(delta(phase="unexpected", content="Example:"), content(batch(FIRST))),
    sse(content(batch(FIRST)), delta(phase="unexpected", content=batch(SECOND))),
    sse(native(), delta(phase="unexpected", content=batch(FIRST))),
    sse(delta(phase="unexpected", content=batch(FIRST)), native()),
    sse(content(batch(FIRST)), delta(phase="thinking_summary", content=batch(SECOND))),
    sse(native(), delta(phase="unexpected", status="aborted")),
    sse(delta(reasoning="ignored", function_call={"name": "lookup", "arguments": '{"q":"PRIVATE"}'})),
])
async def test_ignored_delta_cannot_hide_a_sibling(post, raw):
    await rejected(post, raw)


async def test_reasoning_and_empty_signals_are_not_extra_calls(post, stream):
    raw = sse(delta(phase="thinking_summary", content="", extra={"summary_thought": {"content": ["Plan"]}}),
              delta(phase="think", content="Thought"), delta(reasoning="Reason"), delta(phase="signal", content=""),
              content(batch(FIRST)), answer())
    response, _ = await post(raw, agent_id="reader")
    text, calls, finish = unpack(response, stream)
    assert not text and len(calls) == 1 and finish == "tool_calls"
    assert all(word in response.text for word in ("Plan", "Thought", "Reason"))

    legacy, _ = await post(sse(native(), delta(phase="unexpected", content=batch(SECOND))))
    _, calls, finish = unpack(legacy, stream)
    assert finish == "tool_calls" and len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"]) == {"q": "PRIVATE"}


async def test_after_preflight_only_an_error_frame_not_a_partial_batch(monkeypatch):
    set_settings(Settings(ui=False, fallback_models="qwen3.8-max"))
    monkeypatch.setattr(server, "PREFLIGHT_SECONDS", 0)
    started = asyncio.Event()

    class Late(FakeQwen):
        async def stream(self, *args, **kwargs):
            await asyncio.wait_for(started.wait(), 60)
            async for piece in super().stream(*args, **kwargs):
                yield piece

    qwen = Late(qwen_sse(batch(FIRST, FIRST), think="PRIVATE"))
    app = server.create_app(backend_factory=lambda: QwenClient(qwen))

    async def observe(scope, receive, send):
        async def write(message):
            if message["type"] == "http.response.start":
                started.set()
            await send(message)

        await app(scope, receive, write)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observe), base_url="http://127.0.0.1") as http:
        response = await http.post("/v1/chat/completions", json={
            "model": "qwen4-max", "agent_id": "reader", "tools": [LOOKUP], "stream": True,
            "messages": [{"role": "user", "content": "Look up both."}],
        })
    assert response.status_code == 200 and len(qwen.called("stream")) == 1
    out = frames(response.text)
    assert out[-1] == "[DONE]" and out[-2]["error"]["code"] == "invalid_tool_calls"
    assert "PRIVATE" not in response.text and '"tool_calls":' not in response.text and not CACHE


@pytest.mark.parametrize("raw", [
    qwen_sse(batch(FIRST, SECOND)), sse(answer(batch(FIRST, SECOND, ""))),
    sse(native('{"q":', index=0), native(index=0), native('{"q":"', index=1), native('two"}', index=1)),
])
async def test_complete_parallel_calls_bind_to_this_send(post, stream, raw):
    previous = set()
    for _ in range(2):
        response, sent = await post(raw, project_id="repo")
        assert "Tool interface of this conversation" in sent["content"]
        text, calls, finish = unpack(response, stream)
        assert not text and finish == "tool_calls"
        expected = await parse_answer(batch(FIRST, SECOND), [LOOKUP], turn_id=sent["fid"])
        assert [{k: v for k, v in c.items() if k != "index"} for c in calls] == expected["tool_calls"]
        ids = {c["id"] for c in calls}
        assert len(ids) == 2 and ids.isdisjoint(previous)
        previous = ids


async def test_scoped_prose_and_legacy_deduplication(post, stream):
    response, sent = await post(qwen_sse("An ordinary answer."), agent_id="reader")
    assert unpack(response, stream) == ("An ordinary answer.", [], "stop")
    for raw in (qwen_sse(batch(FIRST, FIRST)), sse(native(name="unknown"), native())):
        response, legacy = await post(raw)
        assert sent["content"] == legacy["content"]
        _, calls, finish = unpack(response, stream)
        assert finish == "tool_calls" and len(calls) == 1
        assert json.loads(calls[0]["function"]["arguments"]) == {"q": "PRIVATE"}
