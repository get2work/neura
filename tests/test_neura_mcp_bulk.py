"""Versioned dashboard edits through ASGI, mcp.json and the manager. Only the SDK session is fake."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from qwen_proxy.mcp import config, manager
from qwen_proxy.mcp.agent import Agent
from test_dashboard_api import fresh_state  # noqa: F401
from test_dashboard_api_config import ENV_SECRET, SECRET, app, mcp_path, stored  # noqa: F401

SERVER = "/ui/api/mcp/files"
TOOLS = SERVER + "/tools"
NAMES = ["read", "write", "look.up", "other"]


@pytest.fixture
def upstream(monkeypatch):
    state = SimpleNamespace(opens=[], closes=[], on_list=None, tools=[
        dict(name=name, description="Use " + name, inputSchema={"type": "object"}) for name in NAMES])

    async def list_tools(**kwargs):
        if state.on_list:
            state.on_list()
        return {"tools": state.tools}

    @asynccontextmanager
    async def connect(entry, errlog):
        state.opens.append(entry.name)
        try:
            yield SimpleNamespace(list_tools=list_tools)
        finally:
            state.closes.append(entry.name)

    monkeypatch.setattr(manager, "sdk_connect", connect)
    yield state
    assert state.opens == state.closes


def configure(path, **changes):
    doc = stored(path)
    doc["mcpServers"]["files"].update(changes)
    path.write_text(json.dumps(doc), encoding="utf-8")


def receipt(app):
    response = app.post(TOOLS, headers=app.safe, json={"bulk": True})
    assert response.status_code == 200 and response.json()["ok"], response.text
    assert re.fullmatch(r"[0-9a-f]{64}", response.json()["revision"])
    return response.json()["revision"]


def save(app, revision, **changes):
    response = app.post(SERVER, headers=app.safe, json=dict(revision=revision, **changes))
    assert SECRET not in response.text and ENV_SECRET not in response.text
    return response


def test_bulk_is_opt_in_and_uses_the_same_page_guard(app, mcp_path, upstream):
    before = mcp_path.read_bytes()
    assert app.post(TOOLS, json={"bulk": True}).status_code == 403 and not upstream.opens
    plain = app.post(TOOLS, headers=app.safe).json()
    assert plain.keys() == {"ok", "tools", "error"}
    assert app.post(TOOLS, headers=app.safe, json={}).json() == plain
    bulk = app.post(TOOLS, headers=app.safe, json={"bulk": True}).json()
    revision = bulk.pop("revision")
    assert bulk == plain and [row["name"] for row in bulk["tools"]] == NAMES
    assert app.post(SERVER, json=dict(revision=revision, allowed={"read": False})).status_code == 403
    assert mcp_path.read_bytes() == before
    legacy = app.post(SERVER, headers=app.safe, json={"allowed": {"read": False}}).json()
    assert "revision" not in legacy and legacy["auto_approve"] == ["read"]
    assert save(app, revision, auto_approve={"write": True}).status_code == 409
    assert upstream.opens == ["files"] * 3


def test_category_maps_are_atomic_explicit_masked_and_chainable(app, mcp_path, upstream, monkeypatch):
    configure(mcp_path, allowedTools=["read", "files__look_up", "write", "other", "gone"],
              autoApprove=["read", "look.up", "files__look_up", "files__write", "other", "gone"])
    before = stored(mcp_path)
    writes = []
    write = config._write_doc

    def record(path, doc):
        writes.append(doc)
        write(path, doc)

    monkeypatch.setattr(config, "_write_doc", record)
    revision = receipt(app)
    row = save(app, revision, allowed={"look.up": False, "write": False, "read": True}).json()
    assert row["env"] == {"API_KEY": "***"} and row["revision"] != revision
    assert row["allowed_tools"] == row["auto_approve"] == ["read", "other", "gone"]
    before["mcpServers"]["files"].update(allowedTools=row["allowed_tools"], autoApprove=row["auto_approve"])
    assert writes == [before] and stored(mcp_path) == before
    assert save(app, revision, allowed={"write": True}).status_code == 409
    assert save(app, row["revision"], auto_approve={"read": False, "write": True}).status_code == 400
    assert len(writes) == 1 and stored(mcp_path) == before
    allowed = save(app, row["revision"], allowed={"write": True, "look.up": True}).json()
    assert allowed["auto_approve"] == row["auto_approve"]
    auto = save(app, allowed["revision"], auto_approve={"write": True, "look.up": True, "read": False}).json()
    assert auto["auto_approve"] == ["other", "gone", "write", "look.up"]
    assert auto["revision"] == receipt(app) and len(writes) == 3


def test_allow_does_not_reactivate_dormant_approvals(app, mcp_path, upstream):
    configure(mcp_path, allowedTools=["files__read"], autoApprove=["files__read", "files__look_up", "write", "other"])
    row = save(app, receipt(app), allowed={"read": True, "look.up": True, "write": True}).json()
    assert row["allowed_tools"] == ["files__read", "look.up", "write"]
    assert row["auto_approve"] == ["files__read", "other"]
    row = save(app, row["revision"], auto_approve={"read": False, "look.up": True}).json()
    assert row["auto_approve"] == ["other", "look.up"]


def test_categories_use_exact_names_not_prefixes(app, mcp_path, upstream):
    configure(mcp_path, allowedTools=None, autoApprove=[])
    upstream.tools = [dict(name=name) for name in ["db:read", "db:write", "db-admin", "files/read", "files/write"]]
    row = save(app, receipt(app), auto_approve={"db:read": True, "files/write": True}).json()
    assert row["auto_approve"] == ["db:read", "files/write"]
    row = save(app, row["revision"], allowed={"db:read": False, "db:write": False}).json()
    assert row["allowed_tools"] == ["db-admin", "files/read", "files/write"]
    assert row["auto_approve"] == ["files/write"]


def test_server_maps_never_grant_future_tools(app, mcp_path, upstream):
    configure(mcp_path, allowedTools=None)
    row = save(app, receipt(app), allowed=dict.fromkeys(NAMES, False)).json()
    assert row["allowed_tools"] == row["auto_approve"] == []
    row = save(app, row["revision"], allowed=dict.fromkeys(NAMES, True)).json()
    assert row["allowed_tools"] == NAMES and row["auto_approve"] == []
    row = save(app, row["revision"], auto_approve=dict.fromkeys(NAMES, True)).json()
    assert row["auto_approve"] == NAMES
    upstream.tools.append(dict(name="new"))
    last = app.post(TOOLS, headers=app.safe, json={"bulk": True}).json()["tools"][-1]
    assert not last["allowed"] and not last["auto"]


async def test_approval_cannot_offer_future_tools_by_alias(app, mcp_path, upstream):
    config.save_server(mcp_path, config.ServerEntry("desk", "stdio", command="fake"))
    names = ["desk__read", "desk__list"]
    upstream.tools = [dict(name=name) for name in names]
    url = "/ui/api/mcp/desk"
    listing = app.post(url + "/tools", headers=app.safe, json={"bulk": True}).json()
    before = mcp_path.read_bytes()
    response = app.post(url, headers=app.safe, json={"revision": listing["revision"],
                                                     "auto_approve": dict.fromkeys(names, True)})
    upstream.tools.append(dict(name="read"))
    client = manager.McpManager([entry for entry in config.load_servers(mcp_path) if entry.name == "desk"])
    try:
        await client.start()
        assert [t.tool for t in client.tools()] == [*names, "read"]
        agent = Agent(client, base_url="http://127.0.0.1:8090/v1", model="fake")
        assert [t.tool for t in agent.offered()] == []
    finally:
        await client.close()
    assert response.status_code == 400 and "alias" in response.json()["error"]["message"]
    assert mcp_path.read_bytes() == before
    listing = app.post(url + "/tools", headers=app.safe, json={"bulk": True}).json()
    assert not listing["ok"] and listing["error"] and "revision" not in listing


@pytest.mark.parametrize("allowed,changes", [([], {"other": True, "files__read": True}),
                                              (None, {"other": False})])
def test_explicit_and_implicit_allowlists_cannot_introduce_aliases(app, mcp_path, upstream, allowed, changes):
    configure(mcp_path, allowedTools=allowed, autoApprove=[])
    upstream.tools = [dict(name="files__read"), dict(name="other")]
    before = mcp_path.read_bytes()
    response = save(app, receipt(app), allowed=changes)
    assert response.status_code == 400 and "alias" in response.json()["error"]["message"]
    assert mcp_path.read_bytes() == before


@pytest.mark.parametrize("server,raw", [("my.desk", "my_desk__read_2"), ("x" * 70, "x" * 64),
                                         ("x" * 70, "x" * 62 + "_2"), ("x" * 61, "x" * 61 + "_10")])
def test_cannot_grant_sanitized_or_truncated_aliases(app, mcp_path, upstream, server, raw):
    config.save_server(mcp_path, config.ServerEntry(server, "stdio", command="fake"))
    upstream.tools = [dict(name=raw)]
    url = "/ui/api/mcp/" + server
    listing = app.post(url + "/tools", headers=app.safe, json={"bulk": True}).json()
    before = mcp_path.read_bytes()
    response = app.post(url, headers=app.safe, json={"revision": listing["revision"], "allowed": {raw: True}})
    assert response.status_code == 400 and "alias" in response.json()["error"]["message"]
    assert mcp_path.read_bytes() == before


def test_unambiguous_edits_and_revocations_still_work_with_alias_like_names(app, mcp_path, upstream):
    configure(mcp_path, allowedTools=["files__read"], autoApprove=["files__read"])
    safe = ["other__read", "files__look.up", "files__" + "x" * 58]
    upstream.tools = [dict(name=name) for name in ["files__read", *safe]]
    row = save(app, receipt(app), allowed=dict.fromkeys(safe, True)).json()
    assert row["allowed_tools"] == ["files__read", *safe]
    row = save(app, row["revision"], allowed={"files__read": False}).json()
    assert row["allowed_tools"] == safe and row["auto_approve"] == []


def test_rejects_inexact_changes_without_partial_writes(app, mcp_path, upstream):
    revision = receipt(app)
    before = mcp_path.read_bytes()
    for invalid in (None, 1, "A" * 64, "", revision[:-1]):
        assert save(app, invalid, allowed={"write": False}).status_code == 400
    for changes in ({}, {"disabled": True}, {"auto_approve": {}}, {"allowed": {"read": 1}},
                    {"allowed": {"read": False}, "auto_approve": {"write": True}},
                    {"allowed": {"read": True}, "extra": False}, {"allowed": {"write": True, "*": True}},
                    {"auto_approve": {"write": True, "unlisted": True}}, {"allowed": {"files__read": False}}):
        assert save(app, revision, **changes).status_code == 400
    repeated = '{"revision":"' + revision + '","allowed":{"write":true,"write":false}}'
    response = app.post(SERVER, headers={**app.safe, "Content-Type": "application/json"}, content=repeated)
    assert response.status_code == 400 and mcp_path.read_bytes() == before


@pytest.mark.parametrize("names", [["read", "read"], ["look.up", "look_up"], ["read", "files__read"],
                                    ["x" * 60, "x" * 61], ["*"], ["read", ""], ["read", None], [],
                                    ["read\u200b"], [" read"], ["read", "files:write", "files/write"]])
def test_unsafe_listings_never_issue_a_revision(app, upstream, names):
    upstream.tools = [dict(name=name) for name in names]
    response = app.post(TOOLS, headers=app.safe, json={"bulk": True})
    assert response.status_code == 200 and "revision" not in response.json()
    assert not response.json()["ok"] and response.json()["error"]


def test_ambiguous_config_is_not_rewritten(app, mcp_path, upstream):
    revision = receipt(app)
    configure(mcp_path, autoApprove=["*"])
    listing = app.post(TOOLS, headers=app.safe, json={"bulk": True}).json()
    assert not listing["ok"] and listing["error"] and "revision" not in listing
    duplicate = mcp_path.read_text(encoding="utf-8").replace('"autoApprove": ["*"]',
                                                           '"autoApprove": ["*"], "autoApprove": ["read"]')
    mcp_path.write_text(duplicate, encoding="utf-8")
    assert save(app, revision, auto_approve={"write": True}).status_code == 409
    assert mcp_path.read_text(encoding="utf-8") == duplicate and upstream.opens == ["files", "files"]


@pytest.mark.parametrize("change", ["added", "removed", "schema", "description", "duplicate", "empty", "failed"])
def test_write_requires_a_fresh_match_even_for_untouched_tools(app, mcp_path, upstream, change):
    revision = receipt(app)
    before = mcp_path.read_bytes()
    if change == "added":
        upstream.tools.append(dict(name="another"))
    elif change == "removed":
        upstream.tools.pop()
    elif change == "schema":
        upstream.tools[-1]["inputSchema"]["title"] = "different"
    elif change == "description":
        upstream.tools[-1]["description"] = "different"
    elif change == "duplicate":
        upstream.tools.append(dict(name="read"))
    elif change == "empty":
        upstream.tools.clear()
    else:
        def fail():
            raise RuntimeError(SECRET)
        upstream.on_list = fail
    assert save(app, revision, auto_approve={"write": True}).status_code == 409
    assert mcp_path.read_bytes() == before and upstream.opens == ["files", "files"]


def test_config_and_expanded_identity_checked_before_launch_and_after_probe(app, mcp_path, upstream, monkeypatch):
    configure(mcp_path, env={"KEY": "${TEST_KEY}"})
    monkeypatch.setenv("TEST_KEY", SECRET)
    revision = receipt(app)
    monkeypatch.setenv("TEST_KEY", ENV_SECRET)
    assert save(app, revision, auto_approve={"write": True}).status_code == 409
    monkeypatch.setenv("TEST_KEY", SECRET)
    assert app.post("/ui/api/mcp/web", headers=app.safe, json=dict(revision=revision, allowed={"read": False})).status_code == 409
    configure(mcp_path, command="replacement")
    assert save(app, revision, allowed={"read": False}).status_code == 409
    assert upstream.opens == ["files"]
    revision = receipt(app)
    upstream.on_list = lambda: configure(mcp_path, args=["--token", ENV_SECRET])
    assert save(app, revision, allowed={"read": False}).status_code == 409
    current = stored(mcp_path)["mcpServers"]["files"]
    assert current["args"][-1] == ENV_SECRET and current["allowedTools"] == ["read", "write"]
    mcp_path.unlink()
    assert save(app, revision, allowed={"read": False}).status_code == 409 and not mcp_path.exists()
