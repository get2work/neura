"""Local MCP discovery and dashboard permissions over a paginated SDK session."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from qwen_proxy.mcp import config, manager, sharing
from qwen_proxy.settings import get_settings
from test_dashboard_api import fresh_state  # noqa: F401
from test_dashboard_api_config import app, mcp_path  # noqa: F401
from test_neura_mcp_bulk import TOOLS, configure, save


@pytest.fixture
def catalog(monkeypatch):
    tools = [dict(name=f"read_{i}", description="Read " + "x" * 900, inputSchema={"type": "object"})
             for i in range(310)]
    state = SimpleNamespace(tools=tools, calls=[], cursors=[], legacy=False, last=None)

    def page(cursor):
        state.cursors.append(cursor)
        start = int(cursor or 0)
        if state.last and start == 305:
            return state.last()
        end = start + 5
        next_cursor = str(end) if end < len(tools) else None
        if state.legacy:
            return dict(tools=tools[start:end], nextCursor=next_cursor)
        return SimpleNamespace(tools=tools[start:end], next_cursor=next_cursor)

    async def legacy(*, cursor=None):
        return page(cursor)

    async def modern(*, params=None, cursor=None):
        return page(params.cursor if params else cursor)

    async def call_tool(name, arguments):
        state.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": "done"}]}

    @asynccontextmanager
    async def connect(entry, errlog):
        yield SimpleNamespace(list_tools=legacy if state.legacy else modern, call_tool=call_tool)

    monkeypatch.setattr(manager, "sdk_connect", connect)
    return state


@pytest.mark.parametrize("legacy", [False, True])
async def test_last_tool_is_listed_editable_and_callable(app, mcp_path, catalog, legacy):
    catalog.legacy = legacy
    configure(mcp_path, allowedTools=None, autoApprove=[])
    expected = [tool["name"] for tool in catalog.tools]
    listing = app.post(TOOLS, headers=app.safe, json={"bulk": True}).json()
    assert listing["ok"], listing["error"]
    assert [row["name"] for row in listing["tools"]] == expected
    assert catalog.cursors == [None, *(str(n) for n in range(5, 310, 5))]
    change = save(app, listing["revision"], auto_approve={"read_309": True})
    assert change.status_code == 200 and change.json()["auto_approve"] == ["read_309"]

    client = manager.McpManager(config.load_servers(mcp_path)[:1])
    try:
        await client.start()
        assert [tool.tool for tool in client.tools()] == expected
        assert client.tools()[-1].auto_approve
        assert await client.call("files__read_309", {"n": 3}) == "done"
        assert catalog.calls == [("read_309", {"n": 3})]
    finally:
        await client.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_paired_preview_checks_the_second_page(monkeypatch, mcp_path, catalog, legacy):
    monkeypatch.setattr(get_settings(), "mcp_config", mcp_path)
    configure(mcp_path, allowedTools=None, autoApprove=["read_5"])
    catalog.legacy = legacy
    del catalog.tools[6:]
    preview = await sharing.preview("files")
    assert [row["tool"] for row in preview["tools"]] == ["read_5"]
    assert catalog.cursors == [None, "5"]


@pytest.mark.parametrize("paired", [False, True])
async def test_internal_type_error_does_not_retry_the_page(paired):
    cursors = []

    async def list_tools(*, params=None, cursor=None):
        cursors.append(params.cursor if params else cursor)
        if len(cursors) == 1:
            return dict(tools=[], nextCursor="more")
        raise TypeError("unexpected keyword argument 'params'")

    session = SimpleNamespace(list_tools=list_tools)
    if paired:
        session = sharing._CheckedSession(session, "files", lambda: None)
    with pytest.raises(TypeError):
        await manager._list_all_tools(session)
    assert cursors == [None, "more"]


@pytest.mark.parametrize("last", [
    {"tools": [], "nextCursor": "10"},  # a non-adjacent cycle
    {"tools": [], "nextCursor": ""}, {"tools": [], "next_cursor": 0},
    {"tools": [], "nextCursor": "310", "next_cursor": None},
    SimpleNamespace(tools=[], nextCursor="310", next_cursor=None),
    {"tools": [{"name": "late", "input_schema": {}, "inputSchema": {}}]},
    {}, {"tools": None}, {"tools": {}}, {"tools": [{"name": "read_1"}]},
    {"tools": [{"name": ""}]}, {"tools": [{"name": "late", "inputSchema": None}]},
    {"tools": [{"name": "late", "description": 1}]},
])
async def test_invalid_last_page_exposes_no_tools_or_revision(app, mcp_path, catalog, last):
    catalog.last = lambda: last
    client = manager.McpManager(config.load_servers(mcp_path)[:1])
    try:
        await client.start()
        assert client.report()["files"].startswith("error:")
        assert not client.tools(include_blocked=True)
        assert len(catalog.cursors) == 62
    finally:
        await client.close()
    listing = app.post(TOOLS, headers=app.safe, json={"bulk": True}).json()
    assert not listing["ok"] and not listing["tools"] and "revision" not in listing


def test_late_page_failure_during_recheck_cannot_write(app, mcp_path, catalog):
    revision = app.post(TOOLS, headers=app.safe, json={"bulk": True}).json()["revision"]
    before = mcp_path.read_bytes()

    def fail():
        raise RuntimeError

    catalog.last = fail
    assert save(app, revision, allowed={"read_1": True}).status_code == 409
    assert mcp_path.read_bytes() == before


async def test_extra_page_budget_preserves_full_legacy_size(monkeypatch, catalog):
    monkeypatch.setattr(manager, "_EXTRA_CATALOG_BYTES", 10_000)
    entry = config.ServerEntry("files", "stdio", command="fake")
    del catalog.tools[255:]
    tools, report = await config.probe_tools(entry)
    assert len(tools) == 255 and report == "ready (255 tools)"
    catalog.tools.append(dict(name="last", description="入" * 4000))
    tools, report = await config.probe_tools(entry)
    assert not tools and report.startswith("error:")


async def test_changing_cursors_on_empty_pages_are_bounded(monkeypatch):
    monkeypatch.setattr(manager, "_EXTRA_CATALOG_BYTES", 10_000)
    count = 0

    async def list_tools(**kwargs):
        nonlocal count
        count += 1
        return dict(tools=[], nextCursor=str(count) + "入" * 2000 if count <= 52 else None)

    @asynccontextmanager
    async def connect(entry, errlog):
        yield SimpleNamespace(list_tools=list_tools)

    monkeypatch.setattr(manager, "sdk_connect", connect)
    entry = config.ServerEntry("files", "stdio", command="fake")
    tools, report = await config.probe_tools(entry)
    assert not tools and report.startswith("error:") and count == 52


async def test_immediately_ready_pages_yield_to_connect_timeout(monkeypatch):
    cursors = []

    async def list_tools(**kwargs):
        cursors.append(str(len(cursors)))
        return dict(tools=[dict(name="tool" + cursors[-1])], nextCursor=cursors[-1])

    @asynccontextmanager
    async def connect(entry, errlog):
        yield SimpleNamespace(list_tools=list_tools)

    monkeypatch.setattr(manager, "sdk_connect", connect)
    entry = config.ServerEntry("files", "stdio", command="fake")
    tools, report = await config.probe_tools(entry, timeout=0.001)
    assert not tools and report.startswith("error: no answer")
    assert cursors
