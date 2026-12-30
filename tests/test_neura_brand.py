"""Launcher-specific display text, not a change to the HTTP or MCP identities."""

import sys

import pytest
from fastapi.testclient import TestClient

from qwen_proxy import __version__, accounts
from qwen_proxy.mcp.server import TOOL_SPECS, build_server
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, set_settings
from qwen_proxy.terminal import banner
from test_h_server import FakeHttp, ROOT, memory_session, tools_with


@pytest.fixture(params=[("neura", "Neura"), ("qwen-proxy", "qwen-proxy")])
def launcher(request, monkeypatch):
    command, title = request.param
    monkeypatch.setattr(sys, "argv", [command, "serve"])
    return command, title


def test_banner_docs_and_health(launcher):
    command, title = launcher
    settings = Settings(browser=False, update_check=False)
    set_settings(settings)
    text = banner(settings)
    assert text.startswith(f"  {title} {__version__}  |  HTTP (no browser) transport\n")
    assert ROOT + "/v1/chat/completions" in text
    app = create_app(lambda: pytest.fail("unexpected backend request"))
    with TestClient(app, base_url=ROOT) as http:
        info = http.get("/openapi.json").json()["info"]
        assert info["title"] == title
        if command == "neura":
            assert info["description"] == "Centralized Intelligence Network"
        assert http.get("/health").json()["service"] == "qwen-proxy"
        error = http.post("/v1/usage/reset", json={}).json()["error"]
        assert error["code"] == "reset_disabled"
        assert f"`{command} config set QWEN_PROXY_ALLOW_API_RESET 1`" in error["message"]


def test_dashboard_help_and_refusals(launcher, tmp_path):
    command, title = launcher
    set_settings(Settings(browser=False, update_check=False))
    app = create_app(lambda: pytest.fail("unexpected backend request"))
    with TestClient(app, base_url=ROOT, client=("127.0.0.1", 12345)) as http:
        headers = {"X-QP-Token": http.get("/ui/api/session").json()["token"], "Sec-Fetch-Site": "same-origin"}
        settings = http.get("/ui/api/settings").json()
        groups = {g["name"]: g for g in settings["groups"]}
        assert title in groups["Login"]["description"]
        browser = next(r for r in groups["Browser"]["settings"] if r["key"] == "QWEN_PROXY_BROWSER_PATH")
        locked = http.post("/ui/api/settings", headers=headers, json={"key": "QWEN_HOST"}).json()["error"]
        assert locked["code"] == "setting_locked"
        for hint in (settings["locked_note"], browser["help"], locked["message"]):
            assert f"`{command} config set`" in hint

        path = "/ui/api/accounts/browser-000000000001"
        assert f"{command} accounts list" in http.delete(path, headers=headers).json()["error"]["message"]
        own = accounts.BrowserAccount("browser-000000000001", "Work", str(tmp_path / "mine"), 9223, custom_path=True)
        accounts.save(accounts.Accounts(browser=(own,)))
        error = http.request("DELETE", path, headers=headers, json={"delete_profile": True}).json()["error"]
        assert error["code"] == "account_conflict" and title in error["message"]

        app.state.ui.live.cancel()  # shut down before asking; no worker can start
        reply = http.post("/ui/api/live-check/start", headers=headers, json={"check": "look", "confirm": True})
        assert reply.status_code == 409 and f"{title} is stopping" in reply.json()["error"]["message"]


async def test_mcp_help_preserves_server_id_and_tool_contracts(launcher):
    pytest.importorskip("mcp")
    command, title = launcher
    tools = tools_with(FakeHttp(**{"/v1/models": ConnectionRefusedError()}))
    assert build_server(tools).create_initialization_options().server_name == "qwen-proxy"
    async with memory_session(tools) as session:
        listed = await session.list_tools()
        assert [t.name for t in listed.tools] == ["ask_qwen", "list_qwen_models", "qwen_agent"]
        for tool, spec in zip(listed.tools, TOOL_SPECS):
            assert title in tool.description
            assert tool.model_dump(by_alias=True)["inputSchema"] == spec["inputSchema"]
        error = await session.call_tool("list_qwen_models", {})
        assert error.model_dump(by_alias=True)["isError"]
        assert error.content[0].text == f"{title} is not running at {ROOT}; start it with `{command}`."
