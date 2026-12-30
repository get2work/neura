"""Qwen dispatch: scoped chat history, explicit IDs, stream tasks, rotation and tool batches. No live account."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from fakes import FakeBackend, collect
from qwen_proxy.accounts import BROWSER, CODE
from qwen_proxy.chat_cache import ChatCache
from qwen_proxy.chat_log import CHATS, chats_path
from qwen_proxy.contracts import ContentEvent, DoneEvent, ToolCall, ToolCallsEvent
from qwen_proxy.errors import InvalidRequest
from qwen_proxy.providers import scope
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.providers.scope import request_scope
from qwen_proxy.rotation import Homes
from qwen_proxy.settings import Settings, set_settings
from test_e_chat_cache import Qwen, a, req, u
from test_file_parts import fresh  # noqa: F401 (autouse)
from test_handoff import check_opened, text_of, with_an_open_call, world  # noqa: F401 (fixture)
from test_integration_chat import LOOKUP, frames
from test_moving import ID_A, WORK, ask, error, said, web
from test_rollover_wiring import SUMMARY


RULE = {"role": "developer", "content": "keep  spacing"}
OTHER = {**LOOKUP, "function": {**LOOKUP["function"], "parameters": {"type": "object"}}}


@pytest.mark.parametrize("change", ["agent", "project", "native", "account", "model", "schema", "system", "style", "preface"])
async def test_scoped_prefix_and_explicit_id_need_the_same_identity(change):
    cache, qwen = ChatCache(), Qwen()
    start = req([RULE, u("go")], tools=[LOOKUP], project_id="native", account="one")
    more = replace(start, messages=[*start.messages, a("same"), u("next")])
    with request_scope("alpha", "repo", "send-1"):
        qwen.answer("same")
        first = (await collect(cache.chat(start, qwen.backend)))[-1]
    changes = {"model": {"model": "other"}, "account": {"account": "two"}, "native": {"project_id": "other"},
               "schema": {"tools": [OTHER]}, "style": {"prompt_style": "user"}, "preface": {"preface": "new"},
               "system": {"messages": [{**RULE, "content": "keep spacing"}, *more.messages[1:]]}}
    with request_scope("beta" if change == "agent" else "alpha", "other" if change == "project" else "repo", None):
        other = replace(more, **changes.get(change, {}))
        assert cache.holding(other) is None
        with pytest.raises(InvalidRequest):
            await collect(cache.chat(replace(other, conversation_id=first.conversation_id), qwen.backend))
        assert len(qwen.requests) == 1
        qwen.answer("same")
        await collect(cache.chat(replace(other, messages=other.messages[:2]), qwen.backend))
        assert len(cache) == 2
        qwen.answer()
        await collect(cache.chat(other, qwen.backend))
        assert qwen.requests[-1].conversation_id == "chat-0002"
    with request_scope("alpha", "repo", "send-2"):
        qwen.answer()
        await collect(cache.chat(more, qwen.backend))
        assert qwen.requests[-1].messages == [u("next")] and qwen.requests[-1].conversation_id == first.conversation_id


@pytest.mark.parametrize("reuse", [False, True])
async def test_explicit_chat_tracks_the_latest_parent_even_without_reuse(reuse):
    set_settings(Settings(reuse_chats=reuse))
    cache, qwen = ChatCache(), Qwen()
    with request_scope("a", "", None):
        qwen.answer()
        first = (await collect(cache.chat(req([u("hello")]), qwen.backend)))[-1]
        more = req([u("next")], conversation_id=first.conversation_id)
        qwen.answer()
        await collect(cache.chat(more, qwen.backend))
        assert qwen.requests[-1].parent_id == first.parent_id
        for invalid in (replace(more, parent_id=first.parent_id), replace(more, conversation_id="foreign-chat"),
                        req([u("next")], parent_id="resp-2"), replace(more, parent_id="gemini-parent")):
            with pytest.raises(InvalidRequest):
                await collect(cache.chat(invalid, qwen.backend))
        assert len(qwen.requests) == 2
        with request_scope("", " ", "retry"):
            assert not scope.scoped()
            with pytest.raises(InvalidRequest):
                await collect(cache.chat(more, qwen.backend))
        assert scope.scoped()
        cache.forget({first.conversation_id})
        with pytest.raises(InvalidRequest):
            await collect(cache.chat(more, qwen.backend))
    assert not scope.scoped()
    for field in ("conversation_id", "parent_id"):
        with pytest.raises(InvalidRequest):
            await collect(cache.chat(req([u("hi")], **{field: "gemini-12345"}), qwen.backend))
    legacy = req([u("old")], conversation_id="existing-chat", parent_id="old-parent")
    qwen.answer()
    await collect(cache.chat(legacy, qwen.backend))
    assert qwen.requests[-1] == legacy


@pytest.mark.parametrize("kind", [BROWSER, CODE])
def test_rotation_carries_the_original_instruction_only_for_the_same_agent_and_turn(kind):
    homes = Homes()
    start, more = [RULE, u("ask")], [RULE, u("ask"), a("same"), u("more")]
    with request_scope("one", "repo", "initial"):
        scope.bind_turn("first", "t2t", [LOOKUP], start, project="native")
        homes.put("g", kind, start, "B", "instruction")
    assert homes.get("g", kind, more) is None
    for agent, project, model, tools, native in [("two", "repo", "first", [LOOKUP], "native"),
                                                  ("one", "else", "first", [LOOKUP], "native"),
                                                  ("one", "repo", "second", [LOOKUP], "native"),
                                                  ("one", "repo", "first", [OTHER], "native"),
                                                  ("one", "repo", "first", [LOOKUP], "other")]:
        with request_scope(agent, project, None):
            scope.bind_turn(model, "t2t", tools, more, project=native)
            assert homes.find("g", kind, more) == (None, None)
    with request_scope("one", "repo", "next"):
        scope.bind_turn("first", "t2t", [LOOKUP], more, project="native")
        assert homes.find("g", kind, more) == ("B", "instruction")
        assert homes.get("g", kind, more[1:]) is None


@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("bad", [ToolCall("lookup", {"q": 4}), ToolCall("other", {}), ToolCall("lookup", {})])
async def test_invalid_batch_cannot_stream_even_its_good_call_or_enter_the_cache(reuse, bad):
    set_settings(Settings(reuse_chats=reuse))
    cache = ChatCache()
    batch = ToolCallsEvent((ToolCall("lookup", {"q": "good"}), bad))
    backend = FakeBackend(replies=[[batch, DoneEvent("chat-one", "p")]] * 2)
    turn = req([u("go")], tools=[LOOKUP])
    with request_scope("one", "", None), pytest.raises(ProviderError):
        async for event in cache.chat(turn, backend):
            pytest.fail(f"bad batch escaped: {event.type}")
    assert not cache
    assert (await collect(cache.chat(turn, backend)))[0] == batch  # unchanged legacy parser contract


@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("damage", ["duplicate", "equivalent", "remainder", "split", "truncated"])
async def test_scoped_batch_must_be_complete_and_distinct(reuse, damage):
    set_settings(Settings(reuse_chats=reuse))
    cache = ChatCache()
    first = ToolCall("lookup", {"q": "x", "data": [1]}, id="a")
    second = ToolCall("lookup", {"data": [1.0], "q": "x"}, id="b")
    single = ToolCallsEvent((first,))
    done = DoneEvent("chat-one", "p")
    events = {
        "duplicate": [ToolCallsEvent((first, replace(first, id="b"))), done],
        "equivalent": [ToolCallsEvent((first, second)), done],
        "remainder": [ContentEvent('{"tool_calls":[{"name":"lookup","arguments":'), single, done],
        "split": [single, ToolCallsEvent((second,)), done],
        "truncated": [single],
    }[damage]
    turn = req([u("go")], tools=[LOOKUP])
    backend = FakeBackend(replies=[events, events])
    # Negative control: the very same event stream does deliver a call without scoped validation.
    assert any(isinstance(e, ToolCallsEvent) for e in await collect(cache.chat(turn, backend)))
    cache.clear()
    with request_scope("agent", "", None), pytest.raises(ProviderError) as caught:
        async for event in cache.chat(turn, backend):
            assert not isinstance(event, (ToolCallsEvent, ContentEvent))
    assert caught.value.code == "invalid_tool_calls" and not cache


@pytest.mark.parametrize("stream", [False, True])
async def test_web_numeric_equivalents_are_duplicates_but_booleans_are_distinct(world, stream):
    def batch(value):
        return json.dumps({"tool_calls": [{"name": "lookup", "arguments": {"q": "x", "n": n}} for n in [1, value]]})

    world.a.texts = [batch(1.0), batch(True)]
    response = await ask(world, agent_id="reader", tools=[LOOKUP], stream=stream)
    assert error(response)["code"] == "invalid_tool_calls"
    assert '"tool_calls":' not in response.text and not web(ID_A).cache
    good = await ask(world, agent_id="reader", tools=[LOOKUP])
    calls = good.json()["choices"][0]["message"]["tool_calls"]
    assert [type(json.loads(c["function"]["arguments"])["n"]) for c in calls] == [int, bool]


async def test_rollover_keeps_tool_results_and_scopes_the_remembered_summary():
    set_settings(Settings(reuse_max_chars=100_000, rollover="summary"))
    cache, qwen = ChatCache(), Qwen()
    call = ToolCall("lookup", {"q": "term"}, id="call_x")
    start = req([RULE, u("x" * 60_000)], tools=[LOOKUP])
    result = {"role": "tool", "tool_call_id": call.id, "content": "r" * 45_000}
    more = replace(start, messages=[*start.messages, a(None, [call.to_openai()]), result])
    with request_scope("one", "repo", None):
        qwen.answer("", calls=[call])
        await collect(cache.chat(start, qwen.backend))
        qwen.answer(SUMMARY)
        qwen.answer("ok")
        await collect(cache.chat(more, qwen.backend))
        first, summary, opened = qwen.requests
        assert first.tools == opened.tools == [LOOKUP] and summary.tools is None
        assert summary.conversation_id == "chat-0001" and opened.messages[-2:] == more.messages[-2:]
        assert cache.handoff_of(more).text == SUMMARY  # opening, before its reply
        qwen.answer()
        await collect(cache.chat(replace(more, messages=[*more.messages, a("ok"), u("next")]), qwen.backend))
        assert qwen.requests[-1].conversation_id == "chat-0002"
        assert cache.handoff_of(replace(more, tools=[OTHER]), any_project=True) is None
    with request_scope("two", "repo", None):
        assert cache.handoff_of(more, any_project=True) is None


async def test_cancelled_explicit_turn_releases_the_chat():
    cache, qwen = ChatCache(), Qwen()
    with request_scope("a", "", None):
        qwen.answer()
        first = (await collect(cache.chat(req([u("hi")]), qwen.backend)))[-1]
        next_turn = req([u("new")], conversation_id=first.conversation_id)
        qwen.answer("partial")
        events = cache.chat(next_turn, qwen.backend)
        assert await anext(events) == ContentEvent("partial")
        try:
            with pytest.raises(InvalidRequest):
                await collect(cache.chat(next_turn, qwen.backend))
        finally:
            await events.aclose()
        qwen.answer("finished")
        assert (await collect(cache.chat(next_turn, qwen.backend)))[0] == ContentEvent("finished")


async def test_concurrent_streams_with_identical_history_each_keep_their_own_chat(world):
    world.a.texts = ["same"] * 4

    async def stream(agent, messages):
        response = await ask(world, *messages, stream=True, headers={"X-Agent-Id": agent, "X-Project-Id": "repo"})
        assert said(response) == "same"
        assert not scope.scoped()
        return frames(response.text)[-2]["conversation_id"]

    one, two = await asyncio.gather(*(stream(name, [u("hello")]) for name in ("a", "b")))
    assert one != two
    more = [u("hello"), a("same"), u("again")]
    assert await asyncio.gather(*(stream(name, more) for name in ("b", "a"))) == [two, one]
    assert all(p["parent_id"] for p in world.a.sent[2:])


async def test_legacy_no_agent_cannot_reopen_scoped_chats_after_cache_reset(world):
    first = await ask(world, agent_id="private-agent", project_id="repo")
    assert said(first) == "a-1"
    cid = first.json()["conversation_id"]
    for more in ({"agent_id": "other", "project_id": "repo"}, {"agent_id": "private-agent", "project_id": "x"}):
        assert (await ask(world, conversation_id=cid, **more)).status_code == 400
    second = await ask(world, conversation_id=cid, agent_id="private-agent", project_id="repo")
    assert said(second) == "a-2" and world.a.sent[-1]["parent_id"] == "a-r1"
    web(ID_A).cache.clear()
    assert said(await ask(world, u("legacy"))) == "a-3"
    await CHATS.save_apart()
    history = chats_path().read_text(encoding="utf-8")
    assert "private-agent" not in history
    rows = {r["id"]: r for r in json.loads(history)["chats"]}
    assert rows[cid]["scoped"] and "scoped" not in rows["a-chat-2"]
    assert (await ask(world, conversation_id=cid)).status_code == 400
    assert (await ask(world, conversation_id="gemini-invalid")).status_code == 400
    assert len(world.a.sent) == 3


async def test_scoped_moving_turn_takes_the_open_call_and_results_to_a_new_project_id(world):
    headers = {**WORK, "X-Agent-Id": "alpha", "X-Project-Id": "repo"}
    for qwen in (world.a, world.b):
        qwen.project("work", instruction="Speak Latin.")
    history = await with_an_open_call(world, world.a, stream=True, headers=headers)
    world.a.out = {"qwen4-max"}
    assert said(await ask(world, *history, tools=[LOOKUP], headers=headers, stream=True)) == "b-1"
    assert [p["chat_id"] for p in world.a.asks] == ["a-chat-1"]
    check_opened(text_of(world.b.turns[0]), writer="a qwen3.8-max", call_id=history[-1]["tool_call_id"])
    world.a.out.clear()
    web(ID_A).usage.clear()
    history.extend([a("b-1"), u("next")])
    assert said(await ask(world, *history, tools=[LOOKUP], headers=headers)) == "b-2"
    assert world.b.sent[-1]["parent_id"] == "b-r1"
    other = await ask(world, *history, tools=[LOOKUP], headers={**headers, "X-Agent-Id": "beta"})
    assert said(other).startswith("a-") and not world.a.sent[-1]["parent_id"]
    assert "SUMMARY by" not in text_of(world.a.sent[-1])
