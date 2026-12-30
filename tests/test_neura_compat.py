"""Legacy client contracts to keep through the Neura transition. No listener or live login."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qwen_proxy import accounts, cli
from qwen_proxy.client import QwenClient
from qwen_proxy.local import adapter
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import config_dir, get_settings, load_settings, set_settings
from test_integration_chat import CALL_ID, LOOKUP, FakeQwen, frames, jwt, qwen_sse
from test_integration_chat import fresh_state  # noqa: F401 (autouse: chat and project caches, key store)

ROOT = "http://127.0.0.1:8090"
CHAT = "/v1/chat/completions"
USER = {"role": "user", "content": "Name a flower."}


@pytest.fixture(autouse=True)
def offline(isolated_home):
    # Stop the settings search here, even if a checkout's parent has a .env.
    Path(".env").touch()
    set_settings(load_settings())


def serve(qwen):
    backend = QwenClient(qwen)
    return TestClient(create_app(lambda: backend), base_url=ROOT, client=("127.0.0.1", 12345))


def test_default_listener_and_legacy_config_layers(isolated_home, monkeypatch, capsys):
    monkeypatch.delenv("QWEN_PROXY_CONFIG")
    folder = isolated_home / ".qwen-proxy"
    path = folder / "config.env"
    folder.mkdir(exist_ok=True)
    path.write_text("# Existing installation\n", encoding="utf-8")
    defaults = load_settings()
    assert (defaults.host, defaults.port, defaults.proxy_url) == ("127.0.0.1", 8090, ROOT)
    assert defaults.browser and defaults.ui and defaults.code_mode == "off"
    assert config_dir() == folder and defaults.config_path == path and defaults.mcp_config == folder / "mcp.json"
    legacy = jwt(tag="old")
    path.write_text(f"QWEN_TOKEN={legacy}\nQWEN_BROWSER=0\nQWEN_PORT=8101\n", encoding="utf-8")
    assert load_settings().effective_api_key == legacy
    assert cli.main(["config", "set", "QWEN_API_KEY", jwt(tag="new")]) == 0
    assert cli.main(["config", "list"]) == 0
    shown = capsys.readouterr().out
    assert "QWEN_API_KEY" in shown and "QWEN_TOKEN" in shown and legacy not in shown and jwt(tag="new") not in shown
    saved = load_settings()
    assert saved.effective_api_key == jwt(tag="new") and saved.token == legacy
    assert saved.port == 8101 and not saved.browser
    Path(".env").write_text("QWEN_PORT=8102\n", encoding="utf-8")
    assert load_settings().port == 8102
    monkeypatch.setenv("QWEN_PORT", "8103")
    assert load_settings().port == 8103
    assert load_settings({"QWEN_PORT": "8104"}).port == 8104


def test_rename_preserves_legacy_account_links_and_group_order(isolated_home):
    browser, code = "browser-000000000001", "code-000000000002"
    doc = {
        "version": 1,
        "browser": [{"id": browser, "label": "Work", "profile": "profiles/work", "port": 9223,
                     "enabled": True, "custom_path": False}],
        "code": [{"id": code, "label": "Coding", "browser": browser, "credentials": "logins/work.json",
                  "enabled": False, "custom_path": False}],
        "groups": [{"name": "team", "projects": ["alpha"], "browser": [browser, "default"],
                    "code": ["default", code], "other_projects": False}],
        "extension": {"keep": [1, 2]},
    }
    path = isolated_home / ".qwen-proxy" / "accounts.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert accounts.load().group_of("ALPHA").browser == (browser, "default")
    assert cli.main(["accounts", "rename", browser, "Office"]) == 0
    doc["browser"][0]["label"] = "Office"
    assert json.loads(path.read_text(encoding="utf-8")) == doc
    loaded = accounts.load()
    assert loaded.find("Office").id == browser and loaded.find(code).browser == browser


def test_openapi_keeps_legacy_methods_and_paths():
    paths = create_app(lambda: pytest.fail("schema requested a backend")).openapi()["paths"]
    expected = {
        "get": ["/health", "/v1/models", "/v1/models/{model_id}", "/v1/usage", "/v1/audio/voices", "/ui",
                "/ui/api/session", "/ui/api/status", "/ui/api/settings", "/ui/api/accounts", "/ui/api/providers",
                "/ui/api/local", "/ui/api/mcp", "/ui/api/chats", "/ui/api/projects", "/ui/api/control",
                "/ui/api/desktop", "/ui/api/logs/stream", "/ui/api/requests", "/ui/api/update"],
        "head": ["/health"],
        "post": [CHAT, "/v1/completions", "/v1/embeddings", "/v1/usage/reset", "/v1/images/generations",
                 "/v1/images/edits", "/v1/videos/generations", "/v1/audio/speech", "/ui/api/settings",
                 "/ui/api/control/restart", "/ui/api/desktop/install", "/ui/api/local/start", "/ui/api/update/check"],
        "put": ["/ui/api/accounts/groups/{name}", "/ui/api/mcp/{name}"],
        "patch": ["/ui/api/accounts/{account_id}"],
        "delete": ["/ui/api/accounts/{account_id}", "/ui/api/mcp/{name}"],
    }
    for method, routes in expected.items():
        assert set(routes) <= {path for path, operations in paths.items() if method in operations}, method


def test_status_and_dashboard_write_guard():
    with serve(FakeQwen()) as http:
        health = http.get("/health").json()
        assert health["status"] == "ok" and http.head("/health").status_code == 200
        assert {"login", "account", "usage", "code", "update", "mcp_url", "fallback", "chat_reuse"} <= health.keys()
        status = http.get("/ui/api/status").json()
        assert status["health"]["status"] == "ok" and status["server"]["base_url"] == ROOT + "/v1"
        assert status["server"]["transport"] == "browser" and "doctor" in status
        path = "/ui/api/providers"
        change = {"qwen_concurrency": 2}
        assert http.post(path, json=change).status_code == 403
        token = http.get("/ui/api/session").json()["token"]
        headers = {"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"}
        assert http.post(path, json=change, headers=headers).status_code == 200
        assert http.get(path).json()["settings"]["qwen_concurrency"] == 2
        assert http.app.state.backend is None


async def test_registered_mcp_input_schemas():
    pytest.importorskip("mcp")
    from test_h_server import FakeHttp, memory_session, tools_with

    async with memory_session(tools_with(FakeHttp())) as session:
        listed = await session.list_tools()
    schemas = {tool.name: tool.model_dump(by_alias=True)["inputSchema"] for tool in listed.tools}
    expected = {
        "list_qwen_models": ([], {}),
        "ask_qwen": (["prompt"], {"prompt": "string", "system": "string", "model": "string", "thinking": "boolean",
                                  "search": "boolean", "include_reasoning": "boolean"}),
        "qwen_agent": (["task"], {"task": "string", "system": "string", "model": "string", "servers": "array",
                                 "max_steps": "integer"}),
    }
    for name, (required, properties) in expected.items():
        schema = schemas[name]
        assert schema["type"] == "object" and schema.get("required", []) == required
        assert {key: prop["type"] for key, prop in schema["properties"].items()} == properties
    for flag in ("thinking", "search", "include_reasoning"):
        assert schemas["ask_qwen"]["properties"][flag]["default"] is False
    agent = schemas["qwen_agent"]["properties"]
    assert agent["servers"]["items"]["type"] == "string"
    steps = agent["max_steps"]
    assert (steps["minimum"], steps["default"], steps["maximum"]) == (1, 10, 50)


def test_qwen_key_formats_precedence_and_invalid_explicit_token(monkeypatch, tmp_path):
    configured, api, auth, body = [jwt(tag=tag) for tag in ("config", "api", "auth", "body")]
    path = tmp_path / "legacy.env"
    path.write_text(f"QWEN_API_KEY={configured}\nQWEN_BROWSER=0\n", encoding="utf-8")
    monkeypatch.setenv("QWEN_PROXY_CONFIG", str(path))
    set_settings(load_settings())
    pair = base64.b64encode(f"{api}|fake-refresh".encode()).decode()
    headers = {"Authorization": f"Bearer {auth}", "X-API-Key": pair}
    qwen = FakeQwen(*[qwen_sse("ok", rid=f"r{i}") for i in range(4)])
    with serve(qwen) as http:
        invalid = http.post(CHAT, headers=headers, json={"messages": [USER], "token": "not-a-key"})
        assert invalid.status_code == 401 and invalid.json()["error"]["code"] == "invalid_api_key"
        assert not qwen.called("create_chat") and not qwen.called("stream")
        for sent, extra in [({"Authorization": "Bearer sk-placeholder"}, {}), ({"X-API-Key": pair}, {}),
                            (headers, {}), (headers, {"token": f"{body}|fake-refresh"})]:
            reply = http.post(CHAT, headers=sent, json={"messages": [USER], **extra})
            assert reply.status_code == 200
        assert configured not in http.get("/ui/api/settings").text
    assert [call["token"] for call in qwen.called("stream")] == [configured, api, auth, body]


def test_json_to_sse_with_explicit_conversation():
    qwen = FakeQwen(qwen_sse("A ", "rose."), qwen_sse("A ", "tulip.", think="checking", rid="resp-2"))
    with serve(qwen) as http:
        reply = http.post(CHAT, headers={"Authorization": "Bearer sk-placeholder"}, json={"messages": [USER]})
        assert reply.status_code == 200 and reply.headers["X-Qwen-Model"] == "qwen4-max"
        body = reply.json()
        assert body["object"] == "chat.completion" and body["model"] == "qwen4-max"
        assert body["choices"][0]["message"] == {"role": "assistant", "content": "A rose.", "reasoning_content": None}
        assert body["usage"] == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
        assert (body["conversation_id"], body["parent_id"]) == ("chat-0001", "resp-1")
        stream = http.post(CHAT, json={"messages": [{"role": "user", "content": "Another?"}], "stream": True,
                                       "conversation_id": body["conversation_id"], "parent_id": body["parent_id"]})
    assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
    chunks = frames(stream.text)
    assert chunks[-1] == "[DONE]" and chunks.count("[DONE]") == 1
    assert all(chunk["object"] == "chat.completion.chunk" for chunk in chunks[:-1])
    deltas = [choice["delta"] for chunk in chunks[:-1] for choice in chunk["choices"]]
    assert deltas[0]["role"] == "assistant" and {"reasoning_content": "checking"} in deltas
    assert "".join(delta.get("content", "") for delta in deltas) == "A tulip."
    last = chunks[-2]
    assert last["choices"][0]["finish_reason"] == "stop"
    assert (last["conversation_id"], last["parent_id"]) == ("chat-0001", "resp-2")
    [created] = qwen.called("create_chat")
    assert created["token"] is None
    second = qwen.called("stream")[1]["payload"]
    assert (second["chat_id"], second["parent_id"]) == ("chat-0001", "resp-1")


def test_tool_result_continues_the_cached_chat_without_explicit_ids():
    envelope = json.dumps({"tool_calls": [{"name": "lookup", "arguments": {"q": "flower"}}]})
    qwen = FakeQwen(qwen_sse(envelope), qwen_sse("Rose.", rid="r2"))
    with serve(qwen) as http:
        first = http.post(CHAT, json={"messages": [USER], "tools": [LOOKUP]}).json()
        [choice] = first["choices"]
        assert choice["finish_reason"] == "tool_calls" and not choice["message"]["content"]
        [call] = choice["message"]["tool_calls"]
        assert CALL_ID.fullmatch(call["id"]) and call["type"] == "function"
        assert call["function"]["name"] == "lookup" and json.loads(call["function"]["arguments"]) == {"q": "flower"}
        history = [USER, choice["message"], {"role": "tool", "tool_call_id": call["id"], "content": "Rose"}]
        second = http.post(CHAT, json={"messages": history, "tools": [LOOKUP]}).json()
    assert second["choices"][0]["message"]["content"] == "Rose."
    assert second["conversation_id"] == first["conversation_id"] and second["parent_id"] == "r2"
    assert len(qwen.called("create_chat")) == 1
    assert call["id"] in qwen.prompts()[1] and "Rose" in qwen.prompts()[1] and USER["content"] not in qwen.prompts()[1]


def test_local_selection_and_failure_never_fall_back_to_qwen(monkeypatch):
    sent = []

    async def complete(url, payload, **options):
        sent.append((payload, options))
        if len(sent) > 1:
            raise ProviderError("local_unavailable", "Offline", 503)
        yield {"choices": [{"message": {"role": "assistant", "content": "Local"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(adapter, "complete", complete)
    get_settings().fallback_models = "qwen4-max"
    qwen = FakeQwen(qwen_sse("Web"))
    turn = {"model": "local/desk", "messages": [USER]}
    with serve(qwen) as http:
        assert http.get("/v1/models?provider=local").json()["data"] == []
        assert http.post(CHAT, json=turn).status_code == 404
        assert http.post(CHAT, json={"provider": "local", "messages": [USER]}).status_code == 503
        assert not sent and http.app.state.backend is None
    Config(mode="external", url="http://127.0.0.1:1234/v1", preset="custom", alias="desk", model="Native").save()
    with serve(qwen) as http:
        [card] = http.get("/v1/models?provider=local").json()["data"]
        assert (card["id"], card["owned_by"]) == ("local/desk", "local")
        for headers in ({"X-Provider": "qwen"}, {"X-Qwen-Account": "default"}, {"X-API-Key": jwt()}):
            assert http.post(CHAT, json=turn, headers=headers).status_code == 400
        assert not sent
        result = http.post(CHAT, json=turn, headers={"Authorization": "Bearer sk-placeholder"})
        assert result.json()["model"] == "local/desk" and result.json()["choices"][0]["message"]["content"] == "Local"
        [(payload, options)] = sent
        assert payload["model"] == "Native" and payload["messages"] == [USER]
        assert "api_key" not in options and "sk-placeholder" not in str(payload)
        assert http.post(CHAT, json=turn).status_code == 503
        assert http.app.state.backend is None and not qwen.calls
        web = http.post(CHAT, json={"messages": [USER]}).json()
        assert web["choices"][0]["message"]["content"] == "Web"
    assert len(sent) == 2 and len(qwen.called("stream")) == 1


def test_embeddings_are_zero_vector_compatibility_only():
    with serve(FakeQwen()) as http:
        result = http.post("/v1/embeddings", json={"input": ["rose", "tulip"], "dimensions": 3}).json()
        assert [entry["embedding"] for entry in result["data"]] == [[0.0] * 3, [0.0] * 3]
        assert result["usage"]["total_tokens"] == 0 and http.app.state.backend is None
