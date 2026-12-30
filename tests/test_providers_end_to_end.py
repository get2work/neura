"""Qwen tool turns over ASGI. Only the transport and MCP manager are doubles."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from qwen_proxy.client import QwenClient
from qwen_proxy.mcp.agent import Agent, HttpStatusError
from qwen_proxy.mcp.manager import ToolInfo
from qwen_proxy.server import eventlog
from qwen_proxy.server.app import create_app
from test_h_agent import FakeManager
from test_integration_chat import FakeQwen, frames, fresh_state, qwen_sse  # noqa: F401 (autouse)
from test_integration_entrypoints import MODELS
from test_provider_api import BASE, CHAT, HERE, provider_state  # noqa: F401 (autouse)

READ = ToolInfo("books__read", "books", "read", "Read one page", {
    "type": "object", "properties": {"page": {"type": "integer", "minimum": 1}},
    "required": ["page"], "additionalProperties": False,
}, True)
USER = {"role": "user", "content": "Compare the pages"}
TURN = {"model": "qwen/qwen4-max", "agent_id": "reader", "project_id": "books", "tools": [READ.to_openai()],
        "messages": [USER]}


def batch(*pages):
    return json.dumps({"tool_calls": [{"name": READ.name, "arguments": {"page": p}} for p in pages]})


def ids(reply):
    return {k: reply[k] for k in ("conversation_id", "parent_id")}


def result(call, content):
    return {"role": "tool", "tool_call_id": call["id"], "content": content}


@pytest.fixture
async def proxy():
    qwen = FakeQwen(json_routes=MODELS)
    backend = QwenClient(qwen)
    app = create_app(lambda: backend)
    async with httpx.AsyncClient(base_url=BASE, transport=httpx.ASGITransport(app=app, client=HERE)) as http:
        try:
            yield http, qwen
        finally:
            await backend.close()
            eventlog.REQUESTS.clear()


def agent(http, manager, turns):
    async def post(url, payload):
        response = await http.post(url, json=payload)
        reply = response.json()
        turns.append((payload, reply))
        if response.is_error:
            error = reply["error"]
            raise HttpStatusError(response.status_code, error["message"], error["code"])
        return reply

    return Agent(manager, base_url=BASE, model=TURN["model"], http=post)


async def test_agent_continues_single_then_parallel_without_repeating_an_uncertain_call(proxy):
    http, qwen = proxy
    qwen.replies = [qwen_sse(batch(1)), qwen_sse(batch(2, 1, 3), rid="resp-2"), qwen_sse("compared", rid="resp-3")]
    done = asyncio.Event()
    turns = []

    class Pages(FakeManager):
        async def call(self, name, arguments):
            await super().call(name, arguments)
            page = arguments["page"]
            if page == 1:
                raise TimeoutError("uncertain")
            if page == 2:
                await done.wait()
            else:
                done.set()
            return f"page {page}"

    manager = Pages([READ])
    run = await asyncio.wait_for(agent(http, manager, turns).run(USER["content"], system="Be brief"), 60)
    assert run.answer == "compared" and run.steps == 3, run
    assert sorted((name, args["page"]) for name, args in manager.calls) == [(READ.name, p) for p in (1, 2, 3)]
    assert len({payload["agent_id"] for payload, _ in turns}) == 1 and turns[0][0]["agent_id"]
    assert len({reply["conversation_id"] for _, reply in turns}) == 1
    assert len({reply["parent_id"] for _, reply in turns}) == 3
    # Qwen reuses scoped history without pinning an account via explicit IDs.
    assert all("conversation_id" not in payload and "parent_id" not in payload for payload, _ in turns)
    assert len(qwen.called("create_chat")) == 1
    assert [s["payload"]["parent_id"] for s in qwen.called("stream")[1:]] == ["resp-1", "resp-2"]
    system, user, first, failed, second, two, again, three = turns[-1][0]["messages"]
    assert system == {"role": "system", "content": "Be brief"} and user == USER
    calls = first["tool_calls"] + second["tool_calls"]
    assert len({c["id"] for c in calls}) == 4
    assert [failed, two, again, three] == [result(c, text) for c, text in zip(
        calls, ["Error: uncertain", "page 2", "Error: uncertain", "page 3"], strict=True)]


@pytest.mark.parametrize("unsafe,code", [
    (batch(1, 1), "invalid_tool_calls"), (batch(1, 0), "invalid_tool_arguments"),
])
async def test_no_partial_batch_reaches_an_agent(proxy, unsafe, code):
    http, qwen = proxy
    manager, turns = FakeManager([READ]), []
    qwen.replies = [qwen_sse(unsafe)]
    run = await agent(http, manager, turns).run(USER["content"])
    assert run.stopped == "error" and not manager.calls
    [(_, reply)] = turns
    assert reply["error"]["code"] == code and "choices" not in reply
    assert len(qwen.prompts()) == 1


async def test_streamed_parallel_batch_cannot_repeat_and_only_its_owner_can_continue(proxy):
    http, qwen = proxy
    qwen.replies = [qwen_sse(batch(1, 2)), qwen_sse("checked", rid="resp-2")]
    headers = {"Idempotency-Key": "first"}
    start = {**TURN, "stream": True}
    response = await http.post(CHAT, json=start, headers=headers)
    assert response.status_code == 200
    assert (await http.post(CHAT, json=start, headers=headers)).status_code == 409
    events = frames(response.text)
    assert events[0]["choices"][0]["delta"]["role"] == "assistant" and events[-1] == "[DONE]"
    finish = events[-2]
    assert finish["choices"][0]["finish_reason"] == "tool_calls"
    calls = [call for frame in events[:-1] for choice in frame["choices"] for call in choice["delta"].get("tool_calls", [])]
    assert [c["index"] for c in calls] == [0, 1] and calls[0]["id"] != calls[1]["id"]
    assert [json.loads(c["function"]["arguments"]) for c in calls] == [{"page": 1}, {"page": 2}]
    assert (await http.get("/health")).json()["tool_calls"] == 2
    one, two = result(calls[0], "first result"), result(calls[1], "second result")
    more = {**TURN, **ids(finish), "messages": [two, one]}
    other = replace(READ, schema={"type": "object"})
    for change in ({"tools": [other.to_openai()]}, {"agent_id": "other"}, {"project_id": "other"},
                   {"model": "qwen3.5-plus"}):
        bad = await http.post(CHAT, json={**more, **change})
        assert bad.status_code == 400, (change, bad.text)
    assert len(qwen.prompts()) == 1
    final = (await http.post(CHAT, json=more)).json()
    assert final["choices"][0]["message"]["content"] == "checked"
    assert final["conversation_id"] == finish["conversation_id"] and final["parent_id"] != finish["parent_id"]
    assert "first result" in qwen.prompts()[1] and "second result" in qwen.prompts()[1]
    assert (await http.post(CHAT, json=more)).status_code == 400
    assert len(qwen.prompts()) == 2


async def test_legacy_and_scoped_qwen_interleave_without_exchanging_calls_or_results(proxy):
    http, qwen = proxy
    catalog = {m["id"] for m in (await http.get("/v1/models")).json()["data"]}
    assert "qwen4-max" in catalog
    legacy = {"model": "qwen4-max", "messages": [USER], "tools": TURN["tools"]}
    qwen.replies = [qwen_sse(batch(1), rid=f"call-{n}") for n in (1, 2)]
    plain, streamed = await asyncio.gather(http.post(CHAT, json=legacy), http.post(CHAT, json={**TURN, "stream": True}))
    first = plain.json()
    events = frames(streamed.text)
    assert events[-1] == "[DONE]"
    second = events[-2]
    answer = first["choices"][0]["message"]
    [a] = answer["tool_calls"]
    [b] = events[-3]["choices"][0]["delta"]["tool_calls"]
    assert a["id"] != b["id"] and first["conversation_id"] != second["conversation_id"]
    assert (await http.post(CHAT, json={**legacy, **ids(second)})).status_code == 400
    assert (await http.post(CHAT, json={**TURN, **ids(first)})).status_code == 400
    qwen.replies = [qwen_sse("read", rid=f"answer-{n}") for n in (1, 2)]
    plain_more = {**legacy, "messages": [USER, answer, result(a, "LEGACY-PAGE")]}
    scoped_more = {**TURN, **ids(second), "messages": [result(b, "SCOPED-PAGE")]}
    replies = await asyncio.gather(http.post(CHAT, json=plain_more), http.post(CHAT, json=scoped_more))
    for response, previous in zip(replies, (first, second), strict=True):
        reply = response.json()
        assert reply["choices"][0]["message"]["content"] == "read"
        assert reply["conversation_id"] == previous["conversation_id"] and reply["parent_id"] != previous["parent_id"]
    assert len(qwen.called("create_chat")) == 2 and len(qwen.prompts()) == 4
    sent = {s["payload"]["chat_id"]: s["payload"] for s in qwen.called("stream")[2:]}
    for turn, own, other in [(first, "LEGACY-PAGE", "SCOPED-PAGE"), (second, "SCOPED-PAGE", "LEGACY-PAGE")]:
        payload = sent[turn["conversation_id"]]
        assert payload["parent_id"] == turn["parent_id"]
        prompt = payload["messages"][0]["content"]
        assert own in prompt and other not in prompt
