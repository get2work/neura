"""Paired tool consent and calls through both ASGI surfaces, with no sockets or servers."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from qwen_proxy.local import pair_store
from qwen_proxy.local.config import Config
from qwen_proxy.mcp import config, manager, peer_tools, sharing, tool_bridge
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import app as server, eventlog
from qwen_proxy.settings import Settings, get_settings, set_settings
from test_h_agent import call, reply
from test_local_devices import AUTH, GET, PEER, TOKEN, app, connection, incoming, page, ready  # noqa: F401
from test_mcp_http import ACCEPT
from test_neura_pair_api import authorized, remote  # noqa: F401

PATH = "/ui/api/paired-mcp"
ID = "d-" + "a" * 32
REV = "b" * 32
TOOL = {"server": "math", "tool": "sum"}
ROW = {"id": ID, "name": "Studio", "revision": REV, "tools": [TOOL]}
SOURCE = dict(ROW, online=True)
EVENT = dict(TOOL, at=123, name="Studio", device=ID, direction="outbound", status="ok", duration_ms=42)
PREVIEW = {"server": "math", "confirm": True}
OFFER = dict(TOOL, stamp="c" * 64)
SHARE = {"device": ID, "expected": None, "tools": [OFFER], "confirm": True}
RUN = {"device": ID, "revision": REV, "servers": ["math"], "task": "Compute a sum.",
       "model": Config().model_id, "confirm": True}
RESULT = {"answer": "4", "calls": ["math.sum"]}


@pytest.fixture
def bridge(app, monkeypatch):
    fake = Mock(sources=AsyncMock(return_value=[SOURCE]), peer=AsyncMock(return_value={"ok": True}),
                activity=Mock(return_value=[dict(EVENT, args=TOKEN)]), start=AsyncMock(), close=AsyncMock())
    app.state.tool_bridge = fake
    monkeypatch.setattr(sharing, "grants", Mock(return_value={}))
    monkeypatch.setattr(sharing, "preview", AsyncMock(return_value={
        "server": "math", "tools": [{"tool": "sum", "description": "Add", "stamp": OFFER["stamp"], "secret": TOKEN}]}))
    monkeypatch.setattr(sharing, "save", AsyncMock())
    monkeypatch.setattr(peer_tools, "run", AsyncMock(return_value=dict(RESULT, args=TOKEN)))
    return fake


async def test_public_metadata_only_and_no_start_on_get(app, bridge, ready):
    owner = threading.get_ident()

    def grants(*, status):
        assert status and threading.get_ident() != owner
        return {ID: dict(ROW, tools=[OFFER], direction="inbound", private=TOKEN)}

    sharing.grants.side_effect = grants
    bridge.sources.return_value = [dict(SOURCE, token=TOKEN, tools=[dict(TOOL, schema=TOKEN, inactive=True)])]
    async with connection(app) as http:
        response = await http.get(PATH, headers={"Origin": "http://127.0.0.1:8090"})
        assert response.json() == {"peers": [dict(ROW, direction="inbound")], "sources": [SOURCE],
                                   "activity": [EVENT], "model": RUN["model"]}
        assert response.headers["cache-control"] == "no-store" and "access-control-allow-origin" not in response.headers
        assert not ready[1]
    sharing.preview.assert_not_awaited()
    sharing.save.assert_not_awaited()
    peer_tools.run.assert_not_awaited()
    bridge.start.assert_not_awaited()
    bridge.peer.assert_not_awaited()


async def test_loopback_and_dashboard_guards(app, bridge):
    async with connection(app) as http:
        safe = await page(http)
        for extra in (AUTH, {"Via": "proxy"}, {"X-Forwarded-Host": "localhost"}, {"Origin": "http://localhost:8090"}):
            assert (await http.get(PATH, headers=extra)).status_code == 403
            assert (await http.post(PATH + "/preview", headers={**safe, **extra}, json=PREVIEW)).status_code == 403
        for headers in ({}, {"Sec-Fetch-Site": "same-origin"}, {"X-QP-Token": safe["X-QP-Token"]},
                        [*safe.items(), ("X-QP-Token", "extra")]):
            assert (await http.post(PATH + "/preview", headers=headers, json=PREVIEW)).status_code == 403
        assert (await http.get(PATH + "?device=here")).status_code == 403
    get_settings().wireguard = "10.1.2.1/24"
    tunnel = "http://10.1.2.1:8090"
    transport = httpx.ASGITransport(app=app, client=("10.1.2.2", 5432))
    async with httpx.AsyncClient(transport=transport, base_url=tunnel, headers={**safe, "Origin": tunnel}) as http:
        assert (await http.get("/ui/api/providers")).status_code == 200
        assert (await http.get(PATH)).status_code == 403
        for action, data in (("preview", PREVIEW), ("share", SHARE), ("run", RUN)):
            assert (await http.post(PATH + "/" + action, json=data)).status_code == 403
    sharing.grants.assert_not_called()
    sharing.preview.assert_not_awaited()
    sharing.save.assert_not_awaited()
    bridge.sources.assert_not_awaited()


async def test_confirm_preview_replace_and_empty_revoke(app, bridge):
    async with connection(app) as http:
        safe = await page(http)
        response = await http.post(PATH + "/preview", json=PREVIEW, headers=safe)
        assert response.json() == {"server": "math", "tools": [{"tool": "sum", "description": "Add", "stamp": OFFER["stamp"]}]}
        sharing.preview.assert_awaited_once_with("math")
        for expected, tools in ((None, [OFFER]), (REV, [TOOL]), (REV, [])):
            response = await http.post(PATH + "/share", json=dict(SHARE, expected=expected, tools=tools), headers=safe)
            assert response.json() == {"ok": True} and response.headers["cache-control"] == "no-store"
            sharing.save.assert_awaited_with(ID, expected, tools)
        assert bridge.changed.call_count == 3
        sharing.save.side_effect = ProviderError("private", TOKEN, 409)
        failed = await http.post(PATH + "/share", json=SHARE, headers=safe)
        assert failed.status_code == 409 and TOKEN not in failed.text and bridge.changed.call_count == 3


async def test_dashboard_previews_generated_schema_and_filters_incompatible_tools(app, monkeypatch):
    from pydantic import create_model

    query = create_model("Query", text=(str, ...))
    search = create_model("Search", query=(query, ...))
    schema = search.model_json_schema() if hasattr(search, "model_json_schema") else search.schema()
    assert "$defs" in schema or "definitions" in schema
    config.save_server(config.config_path(), config.ServerEntry(
        "notes", "stdio", command="notes-app", auto_approve=["project_search", "read", "list"], env={"API_KEY": "sample-value"}))
    tools = [dict(name="project_search", description="Search a project", inputSchema=schema),
             dict(name="read", description="Contains sample-value", inputSchema=schema),
             dict(name="list", description="List notes", inputSchema=dict(schema, examples=["/Users/example"]))]
    session = Mock(list_tools=AsyncMock(return_value={"tools": tools}), call_tool=AsyncMock())

    @asynccontextmanager
    async def connect(entry, errlog):
        yield session

    monkeypatch.setattr(manager, "sdk_connect", connect)
    async with connection(app) as http:
        headers = await page(http)
        body = dict(PREVIEW, server="notes")
        response = await http.post(PATH + "/preview", headers=headers, json=body)
        assert response.status_code == 200 and "sample-value" not in response.text
        item, = response.json()["tools"]
        assert response.json() == {"server": "notes", "tools": [item], "skipped": 2}
        assert item == {"tool": "project_search", "description": "Search a project", "stamp": item["stamp"]}
        tools.pop(0)
        response = await http.post(PATH + "/preview", headers=headers, json=body)
        assert response.status_code == 409 and response.json()["error"]["code"] == "mcp_preview_unsafe"
        assert "sample-value" not in response.text and "/Users" not in response.text
    session.call_tool.assert_not_awaited()


async def test_preview_reports_only_fixed_local_reasons_and_a_count(app, bridge, caplog):
    async with connection(app) as http:
        safe = await page(http)

        async def preview():
            return await http.post(PATH + "/preview", headers=safe, json=PREVIEW)

        for count in (1, 0, -1, True, TOKEN):
            sharing.preview.return_value.update(skipped=count, extra=TOKEN)
            reply = await preview()
            assert reply.status_code == 200 and TOKEN not in reply.text
            if type(count) is int and count > 0:
                assert reply.json()["skipped"] == count
            else:
                assert "skipped" not in reply.json()
        sharing.preview.return_value.update(server=TOKEN)
        reply = await preview()
        assert reply.status_code == 409 and TOKEN not in reply.text
        for reason in ("connect", "empty", "unsafe", "limit", "invalid"):
            code = "mcp_preview_" + reason
            sharing.preview.side_effect = ProviderError(code, TOKEN, 409)
            reply = await preview()
            assert reply.status_code == 409 and reply.json()["error"]["code"] == code
            assert TOKEN not in reply.text and reply.headers["cache-control"] == "no-store"
        for code, status in (("mcp_preview_" + TOKEN, 409), ("mcp_preview_connect", 403),
                             ("mcp_preview_empty", 200), ("mcp_preview_limit", 409.0)):
            sharing.preview.side_effect = ProviderError(code, TOKEN, status)
            reply = await preview()
            assert reply.json()["error"]["code"] == "paired_mcp" and TOKEN not in reply.text
            assert reply.status_code == (status if type(status) is int and status >= 400 else 503)
        sharing.save.side_effect = ProviderError("mcp_preview_empty", TOKEN, 409)
        reply = await http.post(PATH + "/share", json=SHARE, headers=safe)
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "paired_mcp"
        assert TOKEN not in reply.text + caplog.text


async def test_dashboard_marks_saved_grant_inactive_after_unrelated_approval(app, monkeypatch):
    peer = dict(id=ID, name="Studio", digest="d" * 64, allow_inference=False, allow_management=False, allow_automatic=False)
    pair_store.mutate(lambda data: data["inbound"].append(peer))
    monkeypatch.setattr(app.state.tool_bridge, "sources", AsyncMock(return_value=[SOURCE]))
    config.save_server(config.config_path(), config.ServerEntry("math", "stdio", command="fake", auto_approve=["sum"]))
    tools = [dict(name=name, inputSchema={"type": "object"}) for name in ("sum", "read")]
    session = Mock(list_tools=AsyncMock(return_value={"tools": tools}), call_tool=AsyncMock())

    @asynccontextmanager
    async def connect(entry, errlog):
        yield session

    monkeypatch.setattr(manager, "sdk_connect", connect)
    async with connection(app) as http:
        headers = await page(http)
        preview = await http.post(PATH + "/preview", headers=headers, json=PREVIEW)
        item, = preview.json()["tools"]
        offer = dict(TOOL, stamp=item["stamp"])
        assert (await http.post(PATH + "/share", headers=headers, json=dict(SHARE, tools=[offer]))).status_code == 200
        saved = sharing.grants()[ID]
        assert saved["tools"] == [TOOL] and (await http.get(PATH)).json()["peers"] == [saved]

        listing, _, revision = await config.permission_tools("math", 2)
        config.set_permissions("math", listing, revision, "auto_approve", {"read": True})
        monkeypatch.setattr(manager, "sdk_connect", Mock(side_effect=AssertionError("started a tool")))
        assert sharing.catalog(ID)["tools"] == []
        status = (await http.get(PATH)).json()
        assert status["peers"] == [dict(saved, tools=[dict(TOOL, inactive=True)])]
        assert status["sources"] == [SOURCE] and sharing.grants()[ID] == saved
        revoke = dict(SHARE, expected=saved["revision"], tools=[])
        assert (await http.post(PATH + "/share", headers=headers, json=revoke)).json() == {"ok": True}
        assert (await http.get(PATH)).json()["peers"][0]["tools"] == []
        manager.sdk_connect.assert_not_called()
        session.call_tool.assert_not_awaited()


async def test_unstamped_selection_can_only_retain_an_existing_grant(app, monkeypatch):
    row = {"id": ID, "mcp": {"revision": REV, "tools": [OFFER]}}
    data = {"inbound": [row], "outbound": []}
    monkeypatch.setattr(pair_store, "read", lambda: data)
    monkeypatch.setattr(pair_store, "mutate", lambda edit: edit(data))
    monkeypatch.setattr(sharing, "_inspect", AsyncMock(side_effect=AssertionError("started a tool")))
    async with connection(app) as http:
        safe = await page(http)
        retain = dict(SHARE, expected=REV, tools=[TOOL])
        new = dict(retain, tools=[dict(TOOL, tool="other")])
        assert (await http.post(PATH + "/share", json=new, headers=safe)).status_code == 403
        assert (await http.post(PATH + "/share", json=retain, headers=safe)).json() == {"ok": True}
        assert row["mcp"]["tools"] == [OFFER] and row["mcp"]["revision"] != REV
        assert (await http.post(PATH + "/share", json=retain, headers=safe)).status_code == 409
        revoke = dict(retain, expected=row["mcp"]["revision"], tools=[])
        assert (await http.post(PATH + "/share", json=revoke, headers=safe)).json() == {"ok": True}
        assert row["mcp"]["tools"] == []
        sharing._inspect.assert_not_awaited()


async def test_strict_bounded_body_and_fields(app, bridge, ready):
    async with connection(app) as http:
        safe = await page(http)
        for action, data, changes in (
            ("preview", PREVIEW, [{"server": "x:y"}, {"server": False}]),
            ("share", SHARE, [{"expected": 1}, {"device": "legacy"}, {"tools": {}}, {"tools": [TOOL]},
                              {"tools": [OFFER, OFFER]}, {"tools": [dict(OFFER, extra=True)]},
                              {"tools": [dict(OFFER, stamp=None)]}, {"tools": [dict(OFFER, tool=[])]}]),
            ("run", RUN, [{"task": "  "}, {"task": "é" * 8193}, {"revision": None}, {"model": None},
                          {"device": ID + ":x"}, *({"servers": s} for s in ([], "math", [1], ["x:y"], ["math"] * 2))]),
        ):
            path = PATH + "/" + action
            assert (await http.post(path, headers=safe, content="{}")).status_code == 415
            for raw in (b'{"confirm":true,"confirm":true}', b'[]', b'{"x":NaN}', b'{"x":"\\ud800"}'):
                response = await http.post(path, headers={**safe, "content-type": "application/json"}, content=raw)
                assert response.status_code == 400
            assert (await http.post(path, headers=safe, json={"x": "x" * 524288})).status_code == 413
            for invalid in [dict(data, extra=None), dict(data, confirm=1), dict(data, confirm=False),
                            *({k: v for k, v in data.items() if k != field} for field in data),
                            *({**data, **edit} for edit in changes)]:
                assert (await http.post(path, headers=safe, json=invalid)).status_code == 400
    sharing.preview.assert_not_awaited()
    sharing.save.assert_not_awaited()
    bridge.sources.assert_not_awaited()
    peer_tools.run.assert_not_awaited()


async def test_only_exact_current_local_model_with_tools_and_capacity(app, ready, monkeypatch):
    local, calls = ready
    bridge = app.state.tool_bridge
    monkeypatch.setattr(bridge, "sources", AsyncMock(return_value=[SOURCE]))
    monkeypatch.setattr(peer_tools, "run", AsyncMock())
    async with connection(app) as http:
        safe = await page(http)
        assert bridge.local_ready(RUN["model"]) and not bridge.local_ready("local/other")
        for obj, attr, value in ((local, "config", replace(local.config, mode="external", model="other")),
                                 (local, "config", replace(local.config, tools=False)), (local, "active", 1),
                                 (local, "queued", 1), (local._worker, "verified", False), (local._worker, "running", False)):
            with monkeypatch.context() as patch:
                patch.setattr(obj, attr, value)
                assert not bridge.local_ready(RUN["model"])
                assert (await http.get(PATH)).json()["model"] is None
                assert (await http.post(PATH + "/run", json=RUN, headers=safe)).status_code == 409
        for model in ("local/other", "auto", "qwen"):
            assert (await http.post(PATH + "/run", json=dict(RUN, model=model), headers=safe)).status_code == 409
        assert not calls
        peer_tools.run.assert_not_awaited()


async def test_fresh_grants_and_model_rechecked_after_probe(app, bridge, ready):
    async with connection(app) as http:
        safe = await page(http)
        for rows in ([], [SOURCE, SOURCE], [dict(SOURCE, online=False)], [dict(SOURCE, revision="a" * 32)],
                     [dict(SOURCE, tools=[])], [dict(SOURCE, tools=[dict(TOOL, server="other")])]):
            bridge.sources.return_value = rows
            assert (await http.post(PATH + "/run", json=RUN, headers=safe)).status_code == 409

        async def changing():
            ready[0]._worker.verified = False
            return [SOURCE]

        bridge.sources.side_effect = changing
        assert (await http.post(PATH + "/run", json=RUN, headers=safe)).status_code == 409
        peer_tools.run.assert_not_awaited()


async def test_run_uses_listener_not_host_and_does_not_retry(app, bridge, ready, caplog):
    caplog.set_level(logging.INFO, logger="qwen_proxy.server")
    transport = httpx.ASGITransport(app=app)
    get_settings().port = 8143
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.2:8143",
                                headers={"Host": "localhost:8143"}) as http:
        safe = await page(http)
        task = "é" * 8192
        response = await http.post(PATH + "/run", headers=safe, json=dict(RUN, task=task))
        assert response.json() == RESULT and response.headers["cache-control"] == "no-store"
        peer_tools.run.assert_awaited_once_with(bridge, api="http://127.0.0.2:8143/v1", model=RUN["model"], task=task,
                                                servers=[f"paired:{ID}:{REV}:math"], max_steps=10)
        peer_tools.run.side_effect = RuntimeError(TOKEN)
        failed = await http.post(PATH + "/run", headers=safe, json=RUN)
        assert failed.status_code == 503 and TOKEN not in failed.text + caplog.text
        assert peer_tools.run.await_count == 2 and not app.state.shared_turns


async def test_dashboard_agent_reaches_own_registry_over_asgi(app, ready, monkeypatch):
    local, calls = ready
    bridge = app.state.tool_bridge
    monkeypatch.setattr(bridge, "sources", AsyncMock(return_value=[SOURCE]))
    definition = {"tool": "sum", "description": "Add", "schema": {"type": "object", "properties": {}}}
    monkeypatch.setattr(bridge, "request", AsyncMock(return_value={"tools": [definition]}))

    async def loopback(method, url, payload, timeout):
        async with connection(app) as http:
            if method == "GET":
                return (await http.get(url)).json()
            return (await http.post(url, json=payload, headers={"X-Local-Device": "here"})).json()

    monkeypatch.setattr(peer_tools, "local_http", loopback)
    async with connection(app) as http:
        response = await http.post(PATH + "/run", json=RUN, headers=await page(http))
        assert response.json() == {"answer": "ok", "calls": []}
        bridge.request.assert_awaited_once_with(ID, {"op": "describe", "revision": REV, "server": "math"})
        assert len(calls) == 1 and calls[0]["tools"] and not local.active


@pytest.mark.parametrize("mcp", [True, False])
async def test_agent_holds_one_turn_and_model_through_discovery_and_calls(app, ready, monkeypatch, mcp):
    if mcp:
        pytest.importorskip("mcp")
    local, _ = ready
    local._worker.stop = AsyncMock()
    running = eventlog.REQUESTS.running
    seen = []

    def observe(phase):
        seen.append((phase, eventlog.REQUESTS.running, len(app.state.shared_turns), local._checking))

    async def sources():
        observe("sources")
        return [SOURCE]

    async def request(device, message):
        observe(message["op"])
        if message["op"] == "describe":
            return {"tools": [{"tool": "sum", "description": "Add", "schema": {"type": "object"}}]}
        with pytest.raises(ProviderError, match="Wait for local requests"):
            await local.change("stop")
        return {"text": "4"}

    async def loopback(method, url, payload, timeout):
        observe(method)
        if method == "GET":
            return (await http.get(url)).json()
        if payload["messages"][-1]["role"] == "tool":
            return reply("finished")
        return reply(calls=[call(payload["tools"][0]["function"]["name"])])

    monkeypatch.setattr(app.state.pairing, "start", AsyncMock())
    monkeypatch.setattr(app.state.tool_bridge, "sources", sources)
    monkeypatch.setattr(app.state.tool_bridge, "request", request)
    monkeypatch.setattr(peer_tools, "local_http", loopback)
    async with app.router.lifespan_context(app), connection(app) as http:
        if mcp:
            args = {"model": RUN["model"], "task": RUN["task"], "servers": [f"paired:{ID}:{REV}:math"]}
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "qwen_agent", "arguments": args}}
            response = await http.post("/mcp", headers=ACCEPT, json=body)
        else:
            response = await http.post(PATH + "/run", headers=await page(http), json=RUN)
        assert response.status_code == 200 and "finished" in response.text, response.text
        phases = ([] if mcp else ["sources"]) + ["GET", "sources", "describe", "POST", "call", "POST"]
        assert seen == [(phase, running + 1, 1, 1) for phase in phases]
        assert not app.state.shared_turns and eventlog.REQUESTS.running == running and not local._checking
        local._worker.stop.assert_not_awaited()


async def test_only_authenticated_dedicated_peer_receives_whole_body(app, bridge, authorized, incoming, caplog):
    api = app.state.pairing
    body = {"mcp": {"op": "catalog"}}
    authorized.clear()  # No inference or management grants required for the bridge's separate grant check.
    async with remote(api._app) as peer, connection(app) as http:
        assert (await http.post(PEER, headers=AUTH, json=body)).status_code == 403
        assert (await peer.post(PEER, json=body)).status_code == 403
        assert (await peer.post(PEER, headers=AUTH, json={"mcp": "x" * 524288})).status_code == 413
        assert (await peer.post(PEER, headers={**AUTH, "Content-Type": "application/json"},
                                content=b'{"mcp":{},"mcp":{}}')).status_code == 400
        bridge.peer.assert_not_awaited()
        response = await peer.post(PEER, headers=AUTH, json=body)
        assert response.json() == {"ok": True} and response.headers["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in response.headers
        bridge.peer.assert_awaited_once_with(TOKEN, body)
        bridge.peer.side_effect = RuntimeError(TOKEN)
        mixed = {**GET, **body}
        failed = await peer.post(PEER, headers=AUTH, json=mixed)
        bridge.peer.assert_awaited_with(TOKEN, mixed)
        assert failed.status_code == 502 and TOKEN not in failed.text + caplog.text
        bridge.peer.side_effect = ProviderError("mcp_preview_connect", TOKEN, 409)
        failed = await peer.post(PEER, headers=AUTH, json=body)
        assert failed.status_code == 409 and failed.json()["error"]["code"] == "local_peer"
        assert TOKEN not in failed.text + caplog.text
        api.authorize.side_effect = [set(), None]
        revoked = await peer.post(PEER, headers=AUTH, json=body)
        assert revoked.status_code == 403 and bridge.peer.await_count == 3


async def test_peer_disconnect_cancels_call(app, bridge, authorized):
    waiting, cancelled = asyncio.Event(), asyncio.Event()

    async def stall(*args):
        try:
            waiting.set()
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    bridge.peer.side_effect = stall
    scope = {"type": "http", "scheme": "https", "method": "POST", "path": PEER, "raw_path": PEER.encode(),
             "query_string": b"", "headers": [(b"host", b"10.1.0.2:8443"), (b"content-type", b"application/json"),
                                             (b"x-qp-local-peer", TOKEN.encode())]}
    incoming = [{"type": "http.request", "body": json.dumps({"mcp": {"op": "catalog"}}).encode()}]

    async def receive():
        if incoming:
            return incoming.pop()
        await waiting.wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(app.state.pairing._app(scope, receive, AsyncMock()), 10)
    assert cancelled.is_set()


async def test_shutdown_cancels_owned_run_and_releases_model(app, bridge, ready, monkeypatch):
    local, _ = ready
    stop = local._worker.stop = AsyncMock()
    waiting, cancelled = asyncio.Event(), asyncio.Event()
    running = eventlog.REQUESTS.running

    async def stall(*args, **kwargs):
        try:
            waiting.set()
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    peer_tools.run.side_effect = stall
    monkeypatch.setattr(app.state.pairing, "start", AsyncMock())
    async with connection(app) as http:
        async with app.router.lifespan_context(app):
            task = asyncio.create_task(http.post(PATH + "/run", json=RUN, headers=await page(http)))
            await asyncio.wait_for(waiting.wait(), 10)
            assert len(app.state.shared_turns) == 1 and eventlog.REQUESTS.running == running + 1
            with pytest.raises(ProviderError, match="Wait for local requests"):
                await local.change("stop")
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set() and eventlog.REQUESTS.running == running and not local._checking
        bridge.close.assert_awaited_once()
        stop.assert_awaited_once()


@pytest.mark.parametrize("enabled,slow", [(True, False), (True, True), (False, False)])
async def test_one_bridge_per_app_ui_only_bounded_lifecycle(monkeypatch, enabled, slow, caplog):
    set_settings(Settings(ui=enabled))
    cancelled = []

    async def stall():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    def create(*, local_ready, turn):
        return Mock(start=AsyncMock(side_effect=stall if slow else None), local_ready=local_ready,
                    close=AsyncMock(side_effect=stall if slow else RuntimeError(TOKEN)))

    @asynccontextmanager
    async def endpoint(self, settings):
        assert self.tool_bridge is (bridge if enabled and not slow else None)
        yield

    monkeypatch.setattr(tool_bridge, "ToolBridge", create)
    monkeypatch.setattr(server.McpEndpoint, "run", endpoint)
    if slow:
        monkeypatch.setattr(server, "SHUTDOWN_SECONDS", 0.2)
    factory = Mock(side_effect=AssertionError("Qwen"))
    application = server.create_app(factory)
    bridge = application.state.tool_bridge
    assert server.create_app(factory).state.tool_bridge is not bridge
    async with application.router.lifespan_context(application):
        assert bridge.start.await_count == int(enabled)
        assert not bridge.local_ready(RUN["model"])
    assert bridge.close.await_count == int(enabled)
    assert len(cancelled) == (2 if slow else 0) and TOKEN not in caplog.text
