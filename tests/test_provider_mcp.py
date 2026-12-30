"""Qwen and local model selection, replay safety and ordered parallel batches in the MCP agent."""

from __future__ import annotations

import asyncio

import pytest

from qwen_proxy.mcp.agent import DENIED, Agent, HttpStatusError
from qwen_proxy.mcp.config import ServerEntry, save_server
from qwen_proxy.mcp.manager import ToolInfo
from test_h_agent import FakeLLM, FakeManager, call, reply, tool
from test_h_server import ROOT, FakeHttp, agent_llm, answer, fake_manager_factory, tools_with

CHAT = "/v1/chat/completions"
MODELS = ("qwen4-max", "qwen3-coder-plus", "series/model", "code/qwen4-max")
READ = "fs__read"
LOCAL = "local/tiny_1.5-thinking-search"
LOCAL_MODELS = "/v1/models?provider=local"
ACTIVE = {"data": [{"id": LOCAL, "owned_by": "local"}]}


def agent(manager, llm, model="qwen4-max", **kw):
    return Agent(manager, base_url=ROOT, model=model, http=llm, **kw)


@pytest.mark.parametrize("model", [*MODELS, "qwen/qwen4-max", "qwen/series/model-thinking@a/b", "qwen4-max-fast@p"])
async def test_tools_preserve_qwen_model_and_project(tmp_path, model):
    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    http = FakeHttp(models=MODELS, **{CHAT: lambda p: agent_llm(p) if p.get("tools") else answer("one")})
    tools = tools_with(http, mcp_config=path, manager_factory=fake_manager_factory({"a": ["read", "write"]}))
    text, error = await tools.dispatch("list_qwen_models", {})
    assert not error and all(m in text for m in MODELS)
    assert await tools.dispatch("ask_qwen", {"prompt": "test", "model": model}) == ("one", False)
    text, error = await tools.dispatch("qwen_agent", {"task": "test", "model": model})
    assert not error and text.startswith("final answer"), text
    assert "Tools Qwen could run: a__read" in text
    assert "hidden from Qwen): a__write" in text
    assert [(m, u) for m, u, _, _ in http.requests] == [("GET", ROOT + "/v1/models")] + [("POST", ROOT + CHAT)] * 3
    one, first, second = [p for m, _, p, _ in http.requests if m == "POST"]
    assert all(p["model"] == model and not p["stream"] for p in (one, first, second))
    assert first["agent_id"] and first["agent_id"] == second["agent_id"]
    assert first["messages"] == [{"role": "user", "content": "test"}]
    assert [t["function"]["name"] for t in first["tools"]] == ["a__read"]
    assert second["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": "read says hi"}


@pytest.mark.parametrize("model", ["gemini/auto", "gemini/fast", "gemini/thinking", "gemini/pro", "gemini/unknown",
                                   " GeMiNi/pro@p ", "qwen/gemini/auto", "code/gemini/pro", "gemini", "",
                                   "local", "local/", "local/a/b", "local/x@p", "local/A", " local/x ",
                                   "LOCAL/x", "local/a b", "local%2Fx", "qwen/local/x", "code/local/x"])
async def test_invalid_models_stop_before_catalog_agent_or_tool_startup(tmp_path, model):
    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    http = FakeHttp(**{"/v1/models": HttpStatusError(503, "unavailable"), CHAT: answer("wrong route")})

    def unexpected(*args, **kwargs):
        pytest.fail("started MCP manager")

    tools = tools_with(http, mcp_config=path, manager_factory=unexpected)
    for name, args in [("ask_qwen", {"prompt": "test"}), ("ask_qwen", {"prompt": "test", "search": True}),
                       ("qwen_agent", {"task": "test"})]:
        text, error = await tools.dispatch(name, {**args, "model": model})
        assert error and "model" in text
    assert not http.requests

    manager = FakeManager([tool(READ, auto=True)])
    llm = FakeLLM(reply(calls=[call(READ)]))
    result = await agent(manager, llm, model).run("test")
    assert result.stopped == "error" and result.steps == 0 and not llm.payloads and not manager.calls


async def test_retired_ids_in_stale_catalog_or_default_are_not_offered_or_used():
    http = FakeHttp(models=[*MODELS, "gemini/pro", "qwen/gemini/auto"])
    tools = tools_with(http, model="gemini/pro")
    text, error = await tools.dispatch("list_qwen_models", {})
    assert not error and "gemini" not in text and all(m in text for m in MODELS)
    assert (await tools.dispatch("ask_qwen", {"prompt": "test"}))[1]
    assert [m for m, *_ in http.requests] == ["GET"]


async def test_mixed_catalog_preserves_local_suffixes_and_qwen_default():
    mixed = {"data": [{"id": "qwen4-max"}, {"id": "qwen4-max-thinking"}, *ACTIVE["data"],
                      {"id": "local/qwen4-max", "owned_by": "local"}, {"id": "local/shadow"},
                      {"id": "local/nested/id", "owned_by": "local"}, {"id": "bare", "owned_by": "local"}]}
    http = FakeHttp(**{"/v1/models": mixed, LOCAL_MODELS: ACTIVE, CHAT: answer("ok")})
    tools = tools_with(http)
    text, error = await tools.dispatch("list_qwen_models", {})
    assert not error and "Qwen only" in text
    assert [line for line in text.splitlines() if line.startswith("- ")] == [
        "- qwen4-max (default)", "- " + LOCAL, "- local/qwen4-max"]
    assert await tools.dispatch("ask_qwen", {"prompt": "web", "search": True}) == ("ok", False)
    assert http.requests[-1][2]["model"] == "qwen4-max-search"
    local = tools_with(http, model=LOCAL)
    assert f"- {LOCAL} (default)" in await local.list_qwen_models()
    assert await local.dispatch("ask_qwen", {"prompt": "private"}) == ("ok", False)
    assert http.requests[-1][2]["model"] == LOCAL
    assert "not logged in" not in await tools_with(http, model="local/missing").list_qwen_models()


async def test_local_ask_uses_only_active_id_and_never_adds_qwen_flags():
    http = FakeHttp(**{LOCAL_MODELS: ACTIVE, CHAT: answer("one")})
    tools = tools_with(http)
    args = {"prompt": "test", "system": "terse", "model": LOCAL}
    for flag in ("thinking", "search"):
        text, error = await tools.dispatch("ask_qwen", {**args, flag: True})
        assert error and flag in text
    assert not http.requests
    assert await tools.dispatch("ask_qwen", args) == ("one", False)
    assert http.requests == [("GET", ROOT + LOCAL_MODELS, None, 20), ("POST", ROOT + CHAT, {
        "model": LOCAL, "messages": [{"role": "system", "content": "terse"}, {"role": "user", "content": "test"}],
        "stream": False}, 300)]


@pytest.mark.parametrize("catalog", [{"data": []}, {"data": [{"id": LOCAL, "owned_by": "qwen-proxy"}]},
                                     {"data": [{"id": LOCAL}]}, {"data": [{"id": "local/tiny_1.5", "owned_by": "local"}]},
                                     HttpStatusError(503, "offline"), TimeoutError()])
async def test_unavailable_local_model_never_uses_cached_list_or_starts_tools(tmp_path, catalog):
    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    http = FakeHttp(**{"/v1/models": ACTIVE, LOCAL_MODELS: catalog, CHAT: answer("wrong route")})
    tools = tools_with(http, mcp_config=path, manager_factory=lambda *a, **kw: pytest.fail("started MCP"))
    assert LOCAL in await tools.list_qwen_models()
    for name, arg in [("ask_qwen", "prompt"), ("qwen_agent", "task")]:
        text, error = await tools.dispatch(name, {arg: "test", "model": LOCAL})
        assert error and "local" in text.lower() and "captcha" not in text.lower()
    assert [(m, url) for m, url, *_ in http.requests] == [("GET", ROOT + "/v1/models")] + [
        ("GET", ROOT + LOCAL_MODELS)] * 2


@pytest.mark.parametrize("failure", [HttpStatusError(503, "offline"), HttpStatusError(401, "refused"),
                                     TimeoutError(), answer(""), answer("partial") | {"partial": True}])
async def test_local_completion_error_never_reposts_or_suggests_web_login(tmp_path, failure):
    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    http = FakeHttp(**{LOCAL_MODELS: ACTIVE, CHAT: failure})
    tools = tools_with(http, mcp_config=path, manager_factory=fake_manager_factory({"a": ["read"]}))
    for name, arg in [("ask_qwen", "prompt"), ("qwen_agent", "task")]:
        text, error = await tools.dispatch(name, {arg: "test", "model": LOCAL})
        assert error and LOCAL in text and "captcha" not in text.lower() and "Chrome" not in text
        if isinstance(failure, TimeoutError):
            assert "Check delivery" in text
    assert [url for _, url, *_ in http.requests] == [ROOT + LOCAL_MODELS, ROOT + CHAT] * 2


async def test_no_resend_on_qwen_error(tmp_path):
    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    http = FakeHttp(models=MODELS, **{CHAT: HttpStatusError(504, "send uncertain")})
    tools = tools_with(http, mcp_config=path, manager_factory=fake_manager_factory({"a": ["read"]}))
    for name, arg in [("ask_qwen", "prompt"), ("qwen_agent", "task")]:
        text, error = await tools.dispatch(name, {arg: "test", "model": "qwen4-max"})
        assert error and "did not answer in time" in text
    assert [p["model"] for m, _, p, _ in http.requests if m == "POST"] == ["qwen4-max"] * 2


@pytest.mark.parametrize("model", ["qwen4-max", "qwen/qwen4-max@project", LOCAL])
async def test_concurrent_runs_have_separate_id_and_call_history(model):
    manager = FakeManager([tool(READ, auto=True)])
    ids = {}

    async def post(url, payload):
        task = payload["messages"][0]["content"]
        ids.setdefault(task, []).append(payload["agent_id"])
        await asyncio.sleep(0)
        if len(payload["messages"]) == 1:
            return reply(calls=[call(READ)]) | {"conversation_id": "chat-" + task, "parent_id": "p"}
        assert "conversation_id" not in payload and "parent_id" not in payload
        return reply("done")

    runner = agent(manager, post, model)
    results = await asyncio.gather(runner.run("a"), runner.run("b"))
    assert [r.answer for r in results] == ["done", "done"], results
    assert all(len(values) == 2 and values[0] == values[1] for values in ids.values())
    assert ids["a"] != ids["b"] and manager.calls == [(READ, {}), (READ, {})]


async def test_schema_before_approval_and_execution():
    schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
              "additionalProperties": False}
    manager = FakeManager([ToolInfo(READ, "fs", "read", "read", schema, False)])
    asked = []
    args = [{}, {"path": 5}, {"path": "a", "extra": 1}, {"path": "b"}]
    llm = FakeLLM(reply(calls=[call(READ, a, str(i)) for i, a in enumerate(args)]), reply("ok"))
    result = await agent(manager, llm, approver=lambda t, a: asked.append(a) or "run").run("test")
    assert result.answer == "ok" and asked == []
    assert manager.calls == [] and not result.used_servers
    assert all(m["content"].startswith("Error:") for m in llm.payloads[1]["messages"][-4:])


@pytest.mark.parametrize("model", ["qwen4-max", "qwen/qwen4-max@project", LOCAL])
@pytest.mark.parametrize("invalid", [call(READ, "{", "bad"), call(READ, {"page": "x"}, "bad"),
                                     call(READ, '{"page":1,"page":2}', "bad"),
                                     call("unknown", {}, "bad"), call("fs__hidden", {}, "bad")])
async def test_bad_sibling_rejects_whole_batch(model, invalid):
    schema = {"type": "object", "properties": {"page": {"type": "integer"}}}
    manager = FakeManager([ToolInfo(READ, "fs", "read", "read", schema, True), tool("fs__hidden")])
    llm = FakeLLM(reply(calls=[call(READ), invalid]), reply("ok"))
    events = []
    result = await agent(manager, llm, model, on_event=lambda k, d: events.append(k)).run("test")
    assert not manager.calls and not result.used_servers and "call" not in events
    assert result.answer == "ok"
    first, second = llm.payloads[1]["messages"][-2:]
    assert [first["tool_call_id"], second["tool_call_id"]] == ["call_1", "bad"]
    assert "batch" in first["content"] and "not run" in first["content"]


async def test_replayed_invalid_call_still_rejects_new_siblings():
    bad = call(READ, "{", "bad")
    manager = FakeManager([tool(READ)])
    llm = FakeLLM(reply(calls=[bad]), reply(calls=[call(READ), bad]), reply("ok"))
    asked = []
    result = await agent(manager, llm, approver=lambda t, a: asked.append(a) or "always").run("test")
    assert result.answer == "ok" and not asked and not manager.calls


async def test_valid_call_can_be_resubmitted_after_bad_batch_with_fresh_ids():
    manager = FakeManager([tool(READ, auto=True)])
    llm = FakeLLM(reply(calls=[call(READ), call("unknown", cid="bad")]),
                  reply(calls=[call(READ, cid="fresh")]), reply("ok"))
    result = await agent(manager, llm).run("test")
    assert result.answer == "ok" and manager.calls == [(READ, {})]
    assert "skipped" in result.calls[0] and "auto" in result.calls[2]


async def test_parallel_results_keep_order_links_and_limit_even_after_partial_failure():
    release = asyncio.Event()
    finished = []

    class Parallel(FakeManager):
        async def call(self, name, arguments):
            if arguments["part"] == 1:
                await release.wait()
                finished.append(1)
                return "x" * 100_000
            finished.append(2)
            release.set()
            raise TimeoutError("uncertain")

    calls = [call(READ, {"part": 1}, "one"), call(READ, {"part": 2}, None)]
    llm = FakeLLM(reply(calls=calls), reply("done"))
    result = await asyncio.wait_for(agent(Parallel([tool(READ, auto=True)]), llm).run("test"), 2)
    assert finished == [2, 1] and result.answer == "done"
    assistant, one, two = llm.payloads[1]["messages"][-3:]
    ids = [c["id"] for c in assistant["tool_calls"]]
    assert ids == [one["tool_call_id"], two["tool_call_id"]] and ids[0] == "one" and ids[1] not in ("", "one", None)
    assert "truncated" in one["content"] and len(one["content"]) < 20100
    assert two["content"] == "Error: uncertain"


@pytest.mark.parametrize("model", ["qwen4-max", LOCAL])
async def test_replay_by_id_by_batch_and_by_turn_not_executed_twice(model):
    manager = FakeManager([tool(READ, auto=True)])
    a = call(READ, {"k": 1, "v": 2}, "a")
    b = call(READ, '{ "v":2, "k":1.0 }', "b")
    c = call(READ, {"k": 1, "v": 2}, "c")
    llm = FakeLLM(reply(calls=[a, a, b]) | {"id": "turn"}, reply(calls=[c]) | {"id": "turn"},
                  reply(calls=[b]) | {"id": "next"}, reply("ok"))
    result = await agent(manager, llm, model).run("test")
    assert result.answer == "ok" and manager.calls == [(READ, {"k": 1, "v": 2})]
    history = llm.payloads[-1]["messages"]
    links = [c["id"] for m in history for c in m.get("tool_calls", [])]
    assert links == [m["tool_call_id"] for m in history if m["role"] == "tool"]
    assert links[:3] == ["a", "b", "c"] and len(links) == len(set(links))
    assert all(m["content"] == "ran fs__read" for m in history if m["role"] == "tool")


@pytest.mark.parametrize("same_batch", [True, False])
async def test_collision_rejected_before_dispatch(same_batch):
    manager = FakeManager([tool(READ, auto=True)])
    a, b = call(READ, {"p": 1}), call(READ, {"p": 2})
    llm = FakeLLM(*([reply(calls=[a, b])] if same_batch else [reply(calls=[a]), reply(calls=[b])]), reply("bad"))
    result = await agent(manager, llm).run("test")
    assert result.stopped == "error" and "id" in result.error
    assert manager.calls == ([] if same_batch else [(READ, {"p": 1})])
    assert len(llm.payloads) == (1 if same_batch else 2)


@pytest.mark.parametrize("model", ["qwen4-max", LOCAL])
async def test_denied_and_failed_never_retried_even_with_fresh_ids(model):
    manager = FakeManager([tool(READ)], {READ: TimeoutError("uncertain")})
    decisions = iter(["deny", "always"])
    llm = FakeLLM(reply(calls=[call(READ, {"p": 1}, "a"), call(READ, {"p": 2}, "b")]) | {"id": "one"},
                  reply(calls=[call(READ, {"p": 2}, "c"), call(READ, {"p": 1}, "d")]) | {"id": "two"}, reply("ok"))
    result = await agent(manager, llm, model, approver=lambda t, a: next(decisions)).run("test")
    assert result.answer == "ok" and manager.calls == [(READ, {"p": 2})]
    assert [m["content"] for m in llm.payloads[-1]["messages"][-2:]] == ["Error: uncertain", DENIED]


@pytest.mark.parametrize("failure", ["length", "unfinished", "error", "partial", "missing", "malformed"])
async def test_partial_reply_or_error_never_executes_or_resends(failure):
    manager = FakeManager([tool(READ, auto=True)])
    body = reply(calls=[call(READ)])
    if failure in ("length", "unfinished"):
        body["choices"][0]["finish_reason"] = "length" if failure == "length" else None
    elif failure == "missing":
        del body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    elif failure == "malformed":
        body["choices"][0]["message"]["tool_calls"].append(None)
    else:
        body[failure] = True
    llm = FakeLLM(body, reply("wrong"))
    result = await agent(manager, llm).run("test")
    assert result.stopped == "error" and manager.calls == [] and len(llm.payloads) == 1


@pytest.mark.parametrize("model,reasoning", [("qwen4-max", "private"), (LOCAL, ""), (LOCAL, None)])
async def test_tool_history_omits_cloud_or_empty_reasoning(model, reasoning):
    body = reply(calls=[call(READ)])
    body["choices"][0]["message"]["reasoning_content"] = reasoning
    llm = FakeLLM(body, reply("ok"))
    result = await agent(FakeManager([tool(READ, auto=True)]), llm, model).run("test")
    assert result.answer == "ok" and "reasoning_content" not in llm.payloads[1]["messages"][-2]


async def test_local_agent_through_openai_routes(tmp_path, monkeypatch):
    from qwen_proxy.local import adapter
    from qwen_proxy.server import eventlog
    from qwen_proxy.server.app import create_app
    from test_integration_entrypoints import asgi_http

    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    monkeypatch.setattr(eventlog, "_stopping", False)  # ASGITransport skips lifespan startup.
    app = create_app(backend_factory=lambda: pytest.fail("touched Qwen"))
    local = app.state.providers.local
    local.config = local.config.updated({"mode": "external", "model": "served-id"})
    sent = []

    async def complete(url, payload, **kwargs):
        sent.append(payload)
        body = agent_llm(payload)
        if len(sent) == 1:
            body["choices"][0]["message"]["reasoning_content"] = "read first"
        body["choices"][0]["finish_reason"] = "tool_calls" if len(sent) == 1 else "stop"
        yield body

    monkeypatch.setattr(adapter, "complete", complete)
    tools = tools_with(asgi_http(app), mcp_config=path, manager_factory=fake_manager_factory({"a": ["read"]}))
    text, error = await tools.dispatch("qwen_agent", {"task": "go", "model": local.config.model_id})
    assert not error and text.startswith("final answer"), text
    first, second = sent
    assert first["model"] == second["model"] == "served-id"
    assert second["messages"][-2]["reasoning_content"] == "read first" and "read first" not in text
    assert [t["function"]["name"] for t in first["tools"]] == ["a__read"]
    assert second["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": "read says hi"}


async def test_qwen_parallel_calls_through_openai_routes(tmp_path):
    from test_integration_chat import FakeQwen, qwen_sse
    from test_integration_entrypoints import MODELS as routes, mcp_tools

    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    batch = ('{"tool_calls":[{"name":"a__read","arguments":{"key":"1"}},'
             '{"name":"a__read","arguments":{"key":"2"}}]}')
    qwen = FakeQwen(qwen_sse(batch), qwen_sse("done", rid="resp-2"), json_routes=routes)
    tools = mcp_tools(qwen, mcp_config=path, manager_factory=fake_manager_factory({"a": ["read"]}))
    assert "qwen4-max" in await tools.list_qwen_models()
    text, error = await tools.dispatch("qwen_agent", {"task": "test", "model": "qwen/qwen4-max"})
    assert not error and text.startswith("done"), text
    assert [c["model"] for c in qwen.called("create_chat")] == ["qwen4-max"]
    assert qwen.prompts()[1].count("read says hi") == 2


async def test_cancel_drains_parallel_calls_and_stops_the_loop():
    started, closed = set(), set()
    ready = asyncio.Event()

    class Waiting(FakeManager):
        async def call(self, name, arguments):
            started.add(arguments["part"])
            if len(started) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.add(arguments["part"])

    llm = FakeLLM(reply(calls=[call(READ, {"part": i}, str(i)) for i in (1, 2)]))
    task = asyncio.create_task(agent(Waiting([tool(READ, auto=True)]), llm).run("test"))
    try:
        await asyncio.wait_for(ready.wait(), 5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed == started == {1, 2} and len(llm.payloads) == 1


@pytest.mark.parametrize("model", ["qwen4-max", LOCAL])
async def test_failure_after_execution_does_not_repost_or_repeat_the_call(model):
    manager = FakeManager([tool(READ, auto=True)])
    llm = FakeLLM(reply(calls=[call(READ)]), TimeoutError("uncertain"), reply("wrong"))
    result = await agent(manager, llm, model).run("test")
    assert result.stopped == "error"
    if model == LOCAL:
        assert LOCAL in result.error and "Check delivery" in result.error
    else:
        assert result.error == "uncertain"
    assert manager.calls == [(READ, {})] and len(llm.payloads) == 2


@pytest.mark.parametrize("turns,executions", [((None, None), 1), (("one", "one"), 1), (("one", "two"), 2)])
async def test_only_distinct_turn_and_call_ids_can_re_read_a_success(turns, executions):
    manager = FakeManager([tool(READ, auto=True)])
    first, second = [reply(calls=[call(READ, cid=str(i))]) | {"id": turn} for i, turn in enumerate(turns)]
    llm = FakeLLM(first, second, reply("ok"))
    result = await agent(manager, llm).run("test")
    assert result.answer == "ok" and manager.calls == [(READ, {})] * executions


async def test_callbacks_cannot_change_the_validated_call():
    manager = FakeManager([tool(READ)])
    llm = FakeLLM(reply(calls=[call(READ, {"file": {"path": "a"}})]), reply("ok"))

    def approve(info, args):
        args["file"]["path"] = "b"
        return "run"

    def observe(kind, data):
        if kind == "call":
            data["arguments"]["file"]["path"] = "c"

    result = await agent(manager, llm, approver=approve, on_event=observe).run("test")
    assert result.answer == "ok" and manager.calls == [(READ, {"file": {"path": "a"}})]
