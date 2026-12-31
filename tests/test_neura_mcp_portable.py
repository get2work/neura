"""Portable MCP descriptions: synthetic local files only, with no discovery or execution."""

from __future__ import annotations

import json
from urllib.parse import urlencode, urlunsplit
from unittest.mock import Mock

import pytest

from qwen_proxy.mcp import config, manager, portable
from qwen_proxy.server import eventlog
from qwen_proxy.settings import get_settings

STDIO = dict(name="docs", transport="stdio", command="npx", args=["-y", "@modelcontextprotocol/server-filesystem"],
             cwd=None, url=None, timeout=120.0, env_keys=[], header_keys=[])
HTTP = dict(STDIO, transport="http", command=None, args=[], url="https://example.test/v2/mcp")


@pytest.fixture(autouse=True)
def synthetic_config():
    config.config_path().parent.mkdir(parents=True, exist_ok=True)


def write(raw):
    config.config_path().write_text(json.dumps({"mcpServers": {"docs": raw, "Docs": {"command": "other"}}}),
                                    encoding="utf-8-sig")


def rejected(call, value):
    with pytest.raises(ValueError) as error:
        call(value)
    assert error.value.__context__ is None and error.value.__cause__ is None
    assert "canary" not in repr(error.value)


def test_export_is_exact_fresh_and_passive(monkeypatch, caplog):
    forbidden = Mock(side_effect=AssertionError)
    monkeypatch.setattr(config, "expand_vars", forbidden)
    monkeypatch.setattr(manager, "sdk_connect", forbidden)
    monkeypatch.setenv("DOCS_TOKEN", "canary-expanded")
    args = [*STDIO["args"], "/opt/fixtures/My Documents", "--mode=read"]
    write(dict(command="npx", args=args, cwd="/opt/fixtures", env={"API_KEY": "${DOCS_TOKEN}", "DEBUG": "1"},
               allowedTools=["canary-tool"], autoApprove=["*"], disabled=True, alwaysAllow=["*"],
               provider={"token": "canary-x"}, env_keys=["forged"]))
    original = config.config_path().read_bytes()
    assert portable.export("docs") == dict(STDIO, args=args, cwd="/opt/fixtures", env_keys=["API_KEY", "DEBUG"])
    assert portable.export("Docs") == dict(STDIO, name="Docs", command="other", args=[])
    assert config.config_path().read_bytes() == original
    write(dict(command=r"C:\Program Files\Python\python.exe", args=["-m", "notes", "--stdio"], timeout=2.5))
    assert portable.export("docs") == dict(STDIO, command=r"C:\Program Files\Python\python.exe",
                                            args=["-m", "notes", "--stdio"], timeout=2.5)
    forbidden.assert_not_called()
    assert "canary" not in caplog.text


@pytest.mark.parametrize("transport,kind,url", [
    ("sse", "sse", "http://localhost:45678/sse"),
    ("streamable-http", "http", "https://example.test/v2/mcp"),
    ("http", "http", "http://[::1]:45678/mcp"),
])
def test_http_projection_and_detached_copy(transport, kind, url):
    write(dict(type=transport, url=url, headers={"Authorization": "Bearer canary", "X-Api-Key": "${SECRET}"},
               timeout=30))
    wire = portable.export("docs")
    assert wire == dict(HTTP, transport=kind, url=url, header_keys=["Authorization", "X-Api-Key"], timeout=30)
    result = portable.validate(wire)
    assert result == wire and result is not wire
    for field in ("args", "header_keys", "env_keys"):
        assert result[field] is not wire[field]


def test_key_hints_only_for_the_matching_transport():
    write(dict(command="reader", env={"HF_TOKEN": "", "NPM_TOKEN": "${CANARY}"}))
    assert portable.export("docs") == dict(STDIO, command="reader", args=[], env_keys=["HF_TOKEN", "NPM_TOKEN"])
    write(dict(url=HTTP["url"], env={"UNUSED": "canary"}, headers={"Authorization": ""}))
    assert portable.export("docs") == dict(HTTP, header_keys=["Authorization"])
    for transport in ("http", "sse"):
        rejected(portable.validate, dict(HTTP, transport=transport, env_keys=["UNUSED"]))


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize("key,value", [("API_KEY", "canary"), ("UNUSED", "abc")])
def test_http_env_is_private_even_when_keys_are_omitted(transport, key, value):
    raw = dict(type=transport, url=HTTP["url"], env={key: value})
    write(raw)
    assert portable.export("docs") == dict(HTTP, transport=transport)
    write(dict(raw, url=f"https://example.test/{value}/mcp"))
    rejected(portable.export, "docs")


def test_duplicate_or_changed_file_never_echoed(caplog):
    path = config.config_path()
    rejected(portable.export, "canary")
    for text in ('{"mcpServers": {}, "mcpServers": {"docs": {"command":"canary"}}}',
                 '{"mcpServers":{"docs":{},"docs":{"command":"canary"}}}',
                 '{"mcpServers":{"docs":{"command":"canary","command":"npx"}}}',
                 '{"mcpServers":{"docs":{"command":"npx","env":{"A":"canary","A":"ok"}}}}',
                 '{"mcpServers":{"docs":{"type":"canary"}}}', 'canary'):
        path.write_text(text, encoding="utf-8")
        rejected(portable.export, "docs")
    assert "canary" not in caplog.text


def test_mixed_or_malformed_local_settings():
    for raw in (dict(command="npx", headers={"X-Key": "canary"}), dict(command="npx", url=HTTP["url"]),
                dict(url=HTTP["url"], cwd="canary"), dict(type="sse", transport="http", url=HTTP["url"]),
                dict(command="runner", env={"KEY": 1}), dict(command="runner", timeout=86401)):
        write(raw)
        rejected(portable.export, "docs")


def test_private_values_reused_outside_header_or_env(monkeypatch):
    write(dict(command="runner", args=["--option=canary"], env={"MY_KEY": "canary"}))
    rejected(portable.export, "docs")
    write(dict(url="https://example.test/canary", headers={"Authorization": "Basic canary"}))
    rejected(portable.export, "docs")
    monkeypatch.setattr(eventlog, "_secrets", ("canary",))
    for patch in (dict(args=["canary"]), dict(command="bin/canary"), dict(cwd="/canary"), dict(name="canary"),
                  dict(env_keys=["canary"])):
        rejected(portable.validate, dict(STDIO, **patch))


def test_wire_exact_types_and_transport_contract():
    for value in (None, [], "canary", {**STDIO, 1: "canary"}):
        rejected(portable.validate, value)
    for key in STDIO:
        rejected(portable.validate, {k: v for k, v in STDIO.items() if k != key})
    for key in ("allowedTools", "autoApprove", "disabled", "alwaysAllow", "extra", "env", "headers", "provider"):
        rejected(portable.validate, dict(STDIO, **{key: "canary"}))
    for value in (True, 0, -1, None, "2", 86400.01, float("nan"), float("inf")):
        rejected(portable.validate, dict(STDIO, timeout=value))
    for field in ("args", "env_keys", "header_keys"):
        for value in ((), {}, "string", None, [1], [None], [""], ["\ud800"]):
            rejected(portable.validate, dict(HTTP if field == "header_keys" else STDIO, **{field: value}))
    for patch in (dict(name="."), dict(name="a" * 65), dict(name="ask_qwen"), dict(command=None),
                  dict(command=1), dict(cwd=False), dict(url=""), dict(header_keys=["Accept"]),
                  dict(env_keys=["A=B"]), dict(env_keys=["FOO", "foo"]), dict(transport="STDIO")):
        rejected(portable.validate, dict(STDIO, **patch))
    for patch in (dict(url=None), dict(transport="streamable-http"), dict(command=""), dict(args=["foo"]),
                  dict(cwd=""), dict(header_keys=["X-A", "x-a"]), dict(header_keys=["X: canary"])):
        rejected(portable.validate, dict(HTTP, **patch))


@pytest.mark.parametrize("command,args", [
    ("npx", ["-y", "@modelcontextprotocol/server-filesystem@2025.8.21", "/opt/fixtures/Documents"]),
    ("uvx", ["mcp-server-time", "--local-timezone=Asia/Tokyo"]),
    (r"C:\Tools\Python312\python.exe", ["-B", r"D:\MCP Servers\files.py"]),
    ("node", ["./bin/serve.js", "--url=http://127.0.0.1:45678/mcp"]),
])
def test_ordinary_commands(command, args):
    write(dict(command=command, args=args, timeout=86400))
    assert portable.export("docs") == dict(STDIO, command=command, args=args, timeout=86400)


def test_limit_counts_compact_utf8_not_characters():
    wire = dict(STDIO, args=["/入"])
    length = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode())
    wire["args"][0] += "/" * (32768 - length)
    assert portable.validate(wire) == wire
    wire["args"][0] += "a"
    rejected(portable.validate, wire)


def test_credentials_masks_substitution_and_spoofing_on_both_peers():
    query = urlencode({"token": "canary"})
    for args in (["--token", "canary"], ["--apiKey=canary"], ["--header", "canary"], ["-H", "canary"],
                 ["-ucanary"], ["--env", "canary"], ["--verbose --password canary"], ["--mode=--key"],
                 ["--mode=***nary"], ["--mode=sk-canary"], ["ghp_canary"], ["Bearer", "canary"],
                 ["--path=/opt/fixtures/abc123456789defg"], ["a" * 64], ["FOO=canary"], ["***"],
                 ["${CANARY:-canary}"], ["$CANARY"], ["%CANARY%"], ["$(canary)"], ["`canary`"],
                 ["--foo\ncanary"], ["\x00canary"], ["/tmp/\u202ecanary"], ["－token"], [" --key"],
                 ["--url=https://canary@localhost"], [f"https://example.test/?{query}"]):
        write(dict(command="npx", args=args))
        rejected(portable.export, "docs")
        rejected(portable.validate, dict(STDIO, args=args))
    for key in ("command", "cwd"):
        for value in ("${BIN}", "/usr/ghp_canary", "***", "/canary\u200b", ""):
            rejected(portable.validate, dict(STDIO, **{key: value}))


def test_urls_and_recursion():
    port = get_settings().port
    user, password = "demo", "canary"
    with_password = urlunsplit(("https", f"{user}:{password}@localhost", "", "", ""))
    for url in ("ftp://example.test", "https:///mcp", "https://example.test:65536", "https://example.test:bad",
                "https://canary@localhost", with_password, "https://example.test/?q=canary",
                "https://example.test/#canary", "https://example.test/%74oken/canary", "https://example.test/key/canary",
                "https://example.test/abc123456789defg", "https://example.test/${CANARY}", "https://example.test/ghp_canary",
                f"http://localhost:{port}/mcp", f"http://127.0.0.1:{port}/a/../mcp", f"http://[::1]:{port}/mcp/",
                f"http://127.1:{port}/mcp", f"http://[::ffff:127.0.0.1]:{port}/mcp"):
        rejected(portable.validate, dict(HTTP, url=url))
        rejected(portable.validate, dict(STDIO, args=["--url=" + url]))
    for command, args in (("neura", []), ("qwen-proxy-mcp", []), ("npx", ["-y", "qwen-proxy-mcp@latest"]),
                          ("uv", ["run", "python", "-m", "qwen_proxy.mcp.server"]), ("python", ["-m", "neura"]),
                          ("python", ["-m", "neura.__main__"]), ("python", ["-m", "qwen_proxy.cli"]),
                          ("sh", ["-c", "echo"]), ("cmd.exe", ["/C", "echo"])):
        rejected(portable.validate, dict(STDIO, command=command, args=args))
