"""Explicit paired grants through the local agent. No actual peers, workers or sockets."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import httpx
import pytest

from qwen_proxy.local import adapter
from qwen_proxy.mcp import peer_tools
from qwen_proxy.mcp.http import McpEndpoint
from qwen_proxy.mcp.server import ToolError
from qwen_proxy.server import eventlog
from qwen_proxy.settings import Settings
from test_h_agent import call, reply
from test_h_server import ROOT, FakeHttp, memory_session, tools_with
from test_local_devices import app, connection, ready  # noqa: F401
from test_mcp_http import ACCEPT

DEVICE = "d-" + "b" * 32
REV = "a" * 32
KEY = f"paired:{DEVICE}:{REV}:docs"
LOCAL = "local/mini-1.5"
MODELS = "/v1/models?provider=local"
CHAT = "/v1/chat/completions"
ACTIVE = {"id": LOCAL, "owned_by": "local", "capabilities": {"tools": True}}
SCHEMA = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
TOOL = {"tool": "read.page", "description": "Read a page", "schema": SCHEMA}
ARGS = {"q": "private input"}
TASK = {"task": "go", "model": LOCAL, "servers": [KEY]}


class Bridge:
    def __init__(self):
        self.rows = [{"id": DEVICE, "online": True, "name": "Mac", "revision": REV,
                      "tools": [{"server": "docs", "tool": "read.page"}, {"server": "other", "tool": "not_selected"}]}]
        self.definitions = [TOOL]
        self.lookups = 0
        self.requests = []
        self.result = {"text": "private output"}

    def turn(self, *, agent):
        return nullcontext()

    def local_ready(self, model):
        return model == LOCAL

    async def sources(self):
        self.lookups += 1
        return self.rows

    async def request(self, device, message):
        self.requests.append((device, message))
        if message["op"] == "describe":
            return {"tools": self.definitions}
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def model(chat, card=ACTIVE):
    return FakeHttp(**{MODELS: {"data": [card]}, CHAT: chat})


def invoke(bridge, http, **options):
    return peer_tools.run(bridge, api=ROOT + "/v1", http=http, **{**TASK, **options})


def offered(payload):
    [tool] = payload["tools"]
    return tool["function"]["name"]


async def test_sdk_remote_only_without_mcp_json_and_with_dedup(tmp_path):
    pytest.importorskip("mcp")
    bridge = Bridge()

    def chat(payload):
        if payload["messages"][-1]["role"] == "tool":
            return reply("finished")
        name = offered(payload)
        return reply(calls=[call(name, ARGS), call(name, ARGS, "duplicate")])

    http = model(chat)
    tools = tools_with(http, tool_bridge=bridge, mcp_config=tmp_path / "absent.json", timeout=42)
    async with memory_session(tools) as session:
        response = await session.call_tool("qwen_agent", dict(TASK, system="brief"))
        assert not response.model_dump(by_alias=True)["isError"], response
        text = response.content[0].text
        for bad in ({"extra": 1}, {"max_steps": True}, {"system": []}, {"servers": KEY}, {"servers": [1]}):
            rejected = await session.call_tool("qwen_agent", {**TASK, **bad})
            assert rejected.model_dump(by_alias=True)["isError"]
    assert [(m, u, t) for m, u, _, t in http.requests] == [("GET", ROOT + MODELS, 20)] + [("POST", ROOT + CHAT, 42)] * 2
    first, second = [p for m, _, p, _ in http.requests if m == "POST"]
    assert first["model"] == second["model"] == LOCAL
    assert first["messages"][0] == {"role": "system", "content": "brief"}
    assert second["messages"][-1]["content"] == "private output"
    assert text == f"finished\n\n## Tool calls (1)\n{offered(first)}: ok"
    assert bridge.requests == [(DEVICE, {"op": "describe", "revision": REV, "server": "docs"}),
                               (DEVICE, {"op": "call", "revision": REV, "server": "docs", "tool": "read.page",
                                         "arguments": ARGS})]


@pytest.mark.parametrize("bad", [{"model": None}, {"model": "qwen4-max"}, {"model": "local/mini@team"},
                                  {"model": "local/../x"}, {"servers": [KEY, "docs"]}, {"servers": [KEY, KEY]},
                                  {"servers": [KEY.replace(DEVICE, DEVICE.upper())]}, {"servers": [KEY + "\n"]},
                                  {"servers": [KEY.replace(REV, "0")]}, {"servers": [KEY + ":other"]}])
async def test_invalid_selection_or_default_local_is_never_used(bad):
    bridge, http = Bridge(), FakeHttp()
    tools = tools_with(http, model=LOCAL, tool_bridge=bridge)
    assert (await tools.dispatch("qwen_agent", {**TASK, **bad}))[1]
    assert not bridge.lookups and not http.requests


async def test_never_selects_peers_implicitly_or_for_an_ordinary_filter(tmp_path):
    bridge = Bridge()
    tools = tools_with(FakeHttp(), tool_bridge=bridge, mcp_config=tmp_path / "missing.json")
    for selection in (None, [], ["docs"]):
        with pytest.raises(ToolError, match="no MCP servers"):
            await tools.qwen_agent("test", servers=selection)
    assert not bridge.lookups


@pytest.mark.parametrize("bad", [{"capabilities": {"tools": False}}, {"owned_by": "cloud"}, {"id": "local/b"}])
async def test_inactive_or_incapable_stops_before_discovery(bad):
    bridge, http = Bridge(), model(reply("wrong"), {**ACTIVE, **bad})
    with pytest.raises(ToolError):
        await invoke(bridge, http)
    assert not bridge.lookups and [m for m, *_ in http.requests] == ["GET"]


@pytest.mark.parametrize("bad", [{"online": 1}, {"id": "other"}, {"revision": "0" * 32}, {"tools": []},
                                  {"tools": [{"server": "docs", "tool": "neura__qwen_agent"}]},
                                  {"tools": [{"server": "docs", "tool": "ask_qwen"}]},
                                  {"tools": [{"server": "docs", "tool": "bad/name"}]},
                                  {"tools": [{"server": "docs", "tool": "sk-private"}]}])
async def test_exact_grant_before_description(bad):
    bridge, http = Bridge(), model(reply("wrong"))
    bridge.rows[0].update(bad)
    with pytest.raises(ToolError):
        await invoke(bridge, http)
    assert not bridge.requests and [m for m, *_ in http.requests] == ["GET"]


@pytest.mark.parametrize("definitions", [[], [TOOL, TOOL], [dict(TOOL, tool="extra")], [dict(TOOL, schema=[])],
                                         [dict(TOOL, schema={"type": "object", "$ref": "https://bad.invalid"})],
                                         [dict(TOOL, description="x" * 300000)]])
async def test_invalid_definitions_never_reach_model(definitions):
    bridge, http = Bridge(), model(reply("wrong"))
    bridge.definitions = definitions
    with pytest.raises(ToolError):
        await invoke(bridge, http)
    assert [m for m, *_ in http.requests] == ["GET"]


async def test_description_within_definition_budget_reaches_model_intact():
    bridge, http = Bridge(), model(reply("done"))
    description = "x" * 4097
    bridge.definitions = [dict(TOOL, description=description)]
    assert (await invoke(bridge, http))["answer"] == "done"
    assert http.requests[-1][2]["tools"][0]["function"]["description"] == description


async def test_scoped_names_stable_after_reordering_and_sanitization():
    bridge, http = Bridge(), model(reply("done"))
    other = "d-" + "e" * 32
    bridge.rows[0]["tools"].append({"server": "docs", "tool": "read_page"})
    bridge.rows.append(dict(bridge.rows[0], id=other))
    bridge.definitions = [TOOL, dict(TOOL, tool="read_page")]
    servers = [KEY, KEY.replace(DEVICE, other)]
    for order in (servers, servers[::-1]):
        await invoke(bridge, http, servers=order)
    first, second = [[t["function"]["name"] for t in p["tools"]] for m, _, p, _ in http.requests if m == "POST"]
    assert len(set(first)) == 4 and first == second[2:] + second[:2]
    assert all(re.fullmatch("[A-Za-z0-9_-]{1,64}", name) for name in first)


@pytest.mark.parametrize("invalid", [call("unknown private", {}, "x"), None])
async def test_invalid_sibling_blocks_whole_batch_and_names_are_not_echoed(invalid):
    def chat(payload):
        if len(payload["messages"]) > 1:
            return reply("done")
        name = offered(payload)
        return reply(calls=[call(name, ARGS), invalid or call(name, {"q": 1}, "bad")])

    bridge = Bridge()
    assert await invoke(bridge, model(chat)) == {"answer": "done", "calls": []}
    assert [item["op"] for _, item in bridge.requests] == ["describe"]


@pytest.mark.parametrize("failure", ["peer", "model", "malformed"])
async def test_uncertain_delivery_no_retry_or_private_log(failure):
    bridge = Bridge()
    if failure == "peer":
        bridge.result = TimeoutError("private error")
    elif failure == "malformed":
        bridge.result = {"text": "private text", "error": True}

    def chat(payload):
        if len(payload["messages"]) > 1:
            raise TimeoutError("private message")
        return reply(calls=[call(offered(payload), ARGS)])

    http = model(chat)
    with pytest.raises(ToolError, match="Check delivery") as exc:
        await invoke(bridge, http)
    assert "private" not in str(exc.value) and "read_page" in str(exc.value)
    assert [item["op"] for _, item in bridge.requests] == ["describe", "call"]
    assert len(http.requests) == (3 if failure == "model" else 2)


@pytest.mark.parametrize("api", ["http://10.0.0.1/v1", "http://localhost@other/v1", ROOT + "/v1?x=1"])
async def test_only_loopback_proxy_before_preflight(api):
    bridge, http = Bridge(), FakeHttp()
    with pytest.raises(ToolError, match="loopback"):
        await peer_tools.run(bridge, api=api, http=http, **TASK)
    assert not bridge.lookups and not http.requests


async def test_no_tool_execution_after_local_model_is_lost():
    bridge = Bridge()

    def chat(payload):
        bridge.local_ready = lambda model: False
        return reply(calls=[call(offered(payload), ARGS)])

    http = model(chat)
    with pytest.raises(ToolError, match="Check delivery"):
        await invoke(bridge, http)
    assert [item["op"] for _, item in bridge.requests] == ["describe"]
    assert len(http.requests) == 2


async def test_nested_dispatch_refused_and_guard_reset():
    bridge = Bridge()
    tools = tools_with(model(reply("done")), tool_bridge=bridge)
    request = bridge.request

    async def nested(device, message):
        assert (await tools.dispatch("qwen_agent", TASK))[1]
        with pytest.raises(ToolError, match="nested"):
            await tools.qwen_agent("not a new run")
        return await request(device, message)

    bridge.request = nested
    for _ in range(2):
        assert not (await tools.dispatch("qwen_agent", TASK))[1]
    assert bridge.lookups == 2


async def test_mcp_releases_turn_on_cancel_and_error(app, ready):  # noqa: F811
    local, _ = ready
    arguments = dict(TASK, model=local.config.model_id)
    running = eventlog.REQUESTS.running
    started = asyncio.Event()

    async def stall(*args):
        started.set()
        await asyncio.Event().wait()

    tools = tools_with(stall, tool_bridge=app.state.tool_bridge)
    work = asyncio.create_task(tools.dispatch("qwen_agent", arguments))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert app.state.shared_turns == {work} and local._checking == 1 and eventlog.REQUESTS.running == running + 1
    finally:
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
    assert not app.state.shared_turns and not local._checking and eventlog.REQUESTS.running == running
    tools = tools_with(FakeHttp(**{MODELS: TimeoutError()}), tool_bridge=app.state.tool_bridge)
    text, failed = await tools.dispatch("qwen_agent", arguments)
    assert failed and "verified managed" in text
    assert not app.state.shared_turns and not local._checking and eventlog.REQUESTS.running == running


async def test_wire_direct_only_and_managed_here(app, ready, monkeypatch):  # noqa: F811
    pytest.importorskip("mcp")
    local, calls = ready
    bridge = Bridge()
    bridge.local_ready = app.state.tool_bridge.local_ready
    endpoint = McpEndpoint()
    endpoint.tool_bridge = bridge
    settings = Settings(port=8090, wireguard="10.77.0.5/24")
    arguments = dict(TASK, model=local.config.model_id)
    seen = []

    async def complete(url, payload, **kwargs):
        calls.append(payload)
        body = reply("done") if len(calls) > 1 else reply(calls=[call(offered(payload), ARGS)])
        body["choices"][0]["finish_reason"] = "stop" if len(calls) > 1 else "tool_calls"
        yield body

    @asynccontextmanager
    async def send(session, method, url, *, json, allow_redirects, headers=None):
        assert not session.trust_env and not allow_redirects
        seen.append((method, url, headers))
        async with connection(app) as http:
            response = await http.request(method, url, json=json, headers=headers)
        assert response.status_code == 200, response.text
        yield SimpleNamespace(status=response.status_code, text=AsyncMock(return_value=response.text),
                              json=AsyncMock(return_value=response.json()))

    monkeypatch.setattr(adapter, "complete", complete)
    monkeypatch.setattr(aiohttp.ClientSession, "request", send)
    monkeypatch.setattr(aiohttp.ClientSession, "post", lambda session, url, **kw: send(session, "POST", url, **kw))

    async def wire(*, wg=False, headers=None, listing=False):
        root, host = ("http://10.77.0.5:8090", "10.77.0.7") if wg else (ROOT, "127.0.0.1")
        transport = httpx.ASGITransport(app=endpoint.middleware(app), client=(host, 12345))
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list" if listing else "tools/call",
                "params": {} if listing else {"name": "qwen_agent", "arguments": arguments}}
        async with httpx.AsyncClient(transport=transport, base_url=root, trust_env=False) as http:
            return await http.post("/mcp", json=body, headers={**ACCEPT, **(headers or {})})

    async with endpoint.run(settings):
        assert "paired:" in (await wire(listing=True)).text
        ordinary = await wire(listing=True, wg=True)
        assert "qwen_agent" in ordinary.text and "paired:" not in ordinary.text
        denied = [wire(wg=True), *(wire(headers={key: "test"}) for key in (
            "Via", "X-Forwarded", "X-Real-IP", "Forwarded", "X-Forwarded-For", "X-QP-Local-Peer"))]
        result, *blocked = await asyncio.gather(wire(), *denied)
        assert result.status_code == 200 and "done" in result.text and "private" not in result.text, result.text
        assert all(r.status_code == 403 or "direct local request" in r.text for r in blocked)
        local._worker.verified = False
        assert "verified managed" in (await wire()).text
        local.config = local.config.updated({"mode": "external", "model": "served-id"})
        assert "verified managed" in (await wire()).text
    assert seen == [("GET", ROOT + MODELS, None)] + [("POST", ROOT + CHAT, {"X-Local-Device": "here"})] * 2
    assert bridge.lookups == 1 and len(bridge.requests) == len(calls) == 2
    assert calls[-1]["messages"][-1]["content"] == "private output"
