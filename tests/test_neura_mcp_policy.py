"""Real private pair store, grant policy, manager and schema validator; only the SDK transport is fake."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qwen_proxy.accounts import DEFAULT
from qwen_proxy.local import devices, pair_store, pairing
from qwen_proxy.mcp import config, manager, sharing
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import paired_qwen

IN = "d-" + "1" * 32
OUT = "d-" + "2" * 32
FLAGS = dict(allow_inference=False, allow_management=False, allow_automatic=False)
QWEN = dict(account=DEFAULT, identity="e" * 64, grant="f" * 32)
SCHEMA = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"], "additionalProperties": False}
KEY = {"server": "docs", "tool": "look.up"}
RAW = {"name": "look.up", "description": "Find a page", "inputSchema": SCHEMA}
SERVER = {"command": "fake-program", "args": ["--key", "private-option"], "env": {"AUTH": "${AUTH_TEST}"},
          "allowedTools": ["look.up", "other", "manual"], "autoApprove": ["look.up", "other", "blocked"]}


def configure(server=SERVER):
    config.config_path().write_text(json.dumps({"mcpServers": {"docs": server, "second": SERVER}}), encoding="utf-8")


@pytest.fixture
def host(monkeypatch):
    inbound = dict(FLAGS, id=IN, name="Laptop", digest="d" * 64, qwen=QWEN)
    outbound = dict(FLAGS, id=OUT, name="Desktop", endpoint="https://192.168.1.1:1234", sha256="c" * 64,
                    token=bytes(range(32)).hex())
    pair_store.mutate(lambda data: data.update(inbound=[inbound], outbound=[outbound]))
    monkeypatch.setenv("AUTH_TEST", "private-auth")
    monkeypatch.setattr(pairing, "_addresses", lambda: [])
    configure()
    state = SimpleNamespace(opens=[], closes=[], calls=[], tools=[dict(RAW, name=key) for key in
                            ["look.up", "manual", "blocked", "other"]], text="found", on_list=None, on_call=None)

    async def list_tools():
        if state.on_list:
            state.on_list()
        return {"tools": state.tools}

    async def call_tool(name, args):
        state.calls.append((name, args))
        if state.on_call:
            await state.on_call()
        return {"content": [{"type": "text", "text": state.text}]}

    @asynccontextmanager
    async def connect(entry, errlog):
        state.opens.append(entry.name)
        try:
            yield SimpleNamespace(list_tools=list_tools, call_tool=call_tool)
        finally:
            state.closes.append(entry.name)

    monkeypatch.setattr(manager, "sdk_connect", connect)
    yield state
    assert state.opens == state.closes


async def receipt():
    data = await sharing.preview("docs")
    assert data["server"] == "docs" and [item["tool"] for item in data["tools"]] == ["look.up", "other"]
    first = data["tools"][0]
    assert first.keys() == {"tool", "description", "stamp"} and first["description"] == RAW["description"]
    assert re.fullmatch("[0-9a-f]{64}", first["stamp"])
    return dict(KEY, stamp=first["stamp"])


async def grant(device=OUT):
    await sharing.save(device, None, [await receipt()])
    revision = sharing.grants()[device]["revision"]
    assert re.fullmatch("[0-9a-f]{32}", revision)
    return dict(KEY, revision=revision, op="call", arguments={"q": "test"})


@pytest.mark.parametrize("device", [IN, OUT])
async def test_explicit_both_directions_and_removal(host, device):
    old = devices._roster()
    assert sharing.grants() == {
        IN: dict(id=IN, name="Laptop", direction="inbound", revision=None, tools=[]),
        OUT: dict(id=OUT, name="Desktop", direction="outbound", revision=None, tools=[]),
    }
    assert sharing.catalog(device) == {"revision": None, "tools": []} and not host.opens
    request = await grant(device)
    revision = request["revision"]
    assert devices._roster() == old
    assert pair_store.read()["inbound"][0]["qwen"] == QWEN
    coordinator = pairing.Pairing(None)
    flags = dict.fromkeys(FLAGS, True)
    status = await coordinator.permissions(IN, flags, FLAGS)
    assert "mcp" not in json.dumps(status) and revision not in json.dumps(status)
    await paired_qwen._share(None, dict(device=IN, account=None, expected=QWEN["grant"], stamp=None))
    launches = len(host.opens)
    assert sharing.catalog(device) == {"revision": revision, "tools": [KEY]}
    assert len(host.opens) == launches and "stamp" not in json.dumps(sharing.grants())
    assert await sharing.execute(device, dict(op="describe", revision=revision, server="docs")) == {
        "tools": [{"tool": "look.up", "description": RAW["description"], "schema": SCHEMA}]}
    assert await sharing.execute(device, request) == {"text": "found"}
    assert host.calls == [("look.up", {"q": "test"})] and set(host.opens) == {"docs"}
    with pytest.raises(ProviderError):
        await sharing.execute(IN if device == OUT else OUT, request)
    await (coordinator.forget(OUT) if device == OUT else coordinator.revoke(IN))
    assert device not in sharing.grants()
    with pytest.raises(ProviderError):
        await sharing.execute(device, request)
    assert len(host.calls) == 1


async def test_exact_preview_retention_and_cas(host):
    item = await receipt()
    for bad in ([KEY], [dict(item, stamp=None)], [dict(item, server="second")], [dict(item, tool="other")],
                [dict(item, tool="*")], [dict(item, args=[])], [item, item], {"tools": [item]}):
        with pytest.raises(ProviderError):
            await sharing.save(OUT, None, bad)
    configure(dict(SERVER, command="replacement"))
    with pytest.raises(ProviderError):
        await sharing.save(OUT, None, [item])
    assert host.opens == ["docs"]  # Stale consent cannot even start a replacement.
    configure()
    host.tools[0] = dict(RAW, description="Different")
    with pytest.raises(ProviderError):
        await sharing.save(OUT, None, [item])
    host.tools[0] = RAW
    await sharing.save(OUT, None, [item])
    stored = pair_store.read()["outbound"][0]["mcp"]
    assert stored["tools"][0]["stamp"] != item["stamp"]
    await sharing.save(OUT, stored["revision"], [KEY])
    assert pair_store.read()["outbound"][0]["mcp"]["tools"] == stored["tools"]
    newer = sharing.grants()[OUT]["revision"]
    assert newer != stored["revision"]
    with pytest.raises(ProviderError):
        await sharing.save(OUT, stored["revision"], [])
    config.config_path().unlink()
    await sharing.save(OUT, newer, [])
    final = sharing.catalog(OUT)
    assert not final["tools"] and final["revision"] not in (None, newer)
    with pytest.raises(ProviderError):
        await sharing.save(OUT, None, [item])
    with pytest.raises(ProviderError):
        await sharing.save(OUT, final["revision"], [KEY])


async def test_concurrent_revision_during_enumeration(host):
    item = await receipt()

    def change():
        pair_store.mutate(lambda data: data["outbound"][0].update(mcp=dict(revision="1" * 32, tools=[])))
    host.on_list = change
    with pytest.raises(ProviderError) as error:
        await sharing.save(OUT, None, [item])
    assert error.value.http_status == 409 and not sharing.catalog(OUT)["tools"]


async def test_config_drift_blocks_even_discovery(host, monkeypatch):
    request = await grant()
    count = len(host.opens)
    for patch in (dict(disabled=True), dict(command="different"), dict(args=[]), dict(env={}),
                  dict(allowedTools=["other"]), dict(autoApprove=[]), dict(autoApprove=["other"])):
        configure(dict(SERVER, **patch))
        assert not sharing.catalog(OUT)["tools"]
        with pytest.raises(ProviderError):
            await sharing.execute(OUT, request)
    configure()
    monkeypatch.setenv("AUTH_TEST", "replacement")
    assert not sharing.catalog(OUT)["tools"]
    with pytest.raises(ProviderError):
        await sharing.execute(OUT, request)
    assert len(host.opens) == count


async def test_grant_status_checks_each_saved_stamp_against_one_snapshot(host, monkeypatch):
    await grant(IN)
    configure(dict(SERVER, autoApprove=["look.up", "other"]))
    await grant(OUT)
    saved = sharing.grants()
    launches = len(host.opens)
    monkeypatch.setattr(pair_store, "read", Mock(wraps=pair_store.read))
    monkeypatch.setattr(sharing, "_config", Mock(wraps=sharing._config))
    status = sharing.grants(status=True)
    pair_store.read.assert_called_once_with()
    sharing._config.assert_called_once_with()
    assert status[IN]["tools"] == [dict(KEY, inactive=True)]
    assert status[OUT]["tools"] == [KEY]
    config.config_path().unlink()
    assert all(row["tools"] == [dict(KEY, inactive=True)] for row in sharing.grants(status=True).values())
    assert sharing.grants() == saved and len(host.opens) == launches


async def test_no_ungranted_launch_or_raw_arguments(host):
    request = await grant()
    count = len(host.opens)
    for patch in (dict(server="second"), dict(server="paired:some"), dict(server="*"), dict(tool="manual"),
                  dict(tool="docs__look_up"), dict(tool="other"), dict(op="probe"), dict(op="describe"),
                  dict(url="https://invalid"), dict(revision=None), dict(arguments=[]), dict(arguments={1: "test"}),
                  dict(arguments={"q": (1,)}), dict(arguments={"q": float("inf")}), dict(arguments={"q": "入" * 22000})):
        with pytest.raises(ProviderError):
            await sharing.execute(OUT, dict(request, **patch))
    assert len(host.opens) == count
    for args in ({}, {"q": 1}, {"q": "test", "extra": True}):
        with pytest.raises(ProviderError):
            await sharing.execute(OUT, dict(request, arguments=args))
    assert not host.calls
    host.text = "x" * 65536
    arguments = {"q": "x" * (65536 - len('{"q":""}'))}
    assert await sharing.execute(OUT, dict(request, arguments=arguments)) == {"text": host.text}


async def test_reject_self_ambiguous_or_invalid_definitions(host):
    for server in (dict(SERVER, command="neura"), dict(SERVER, command="qwen-proxy-mcp"),
                   dict(SERVER, disabled=True), dict(SERVER, autoApprove=[])):
        configure(server)
        with pytest.raises(ProviderError):
            await sharing.preview("docs")
    config.config_path().write_text('{"mcpServers":{"docs":{},"docs":' + json.dumps(SERVER) + '}}')
    with pytest.raises(ProviderError):
        await sharing.preview("docs")
    assert not host.opens
    configure()
    for tools in ([RAW, RAW], [RAW, dict(RAW, name="look_up")], [dict(RAW, input_schema={})],
                  [dict(RAW, inputSchema={})], [dict(RAW, inputSchema={"type": "object", "required": "q"})],
                  [dict(RAW, inputSchema=dict(SCHEMA, example=float("nan")))],
                  [dict(RAW, description="入" * 88000)], [dict(RAW, description="/Users/x/file")],
                  [dict(RAW, inputSchema=dict(SCHEMA, examples=[{"q": "private-auth"}]))],
                  *([dict(RAW, name=name), RAW] for name in ["qwen_agent", "ask_qwen", "list_qwen_models"])):
        host.tools = tools
        with pytest.raises(ProviderError):
            await sharing.preview("docs")
    assert not host.calls


async def test_mixed_catalog_only_stamps_and_grants_compatible_approved_tools(host):
    query = {"type": "string", "minLength": 1}
    schema = dict(SCHEMA, properties={"q": {"$ref": "#/$defs/Query"}}, **{"$defs": {"Query": query}})
    host.tools[0] = dict(RAW, inputSchema=schema, description="Search https://example.org/docs")
    host.tools[1] = dict(RAW, name="manual", description="private-auth")
    host.tools[2] = dict(RAW, name="blocked", description="/Users/example/file")
    old = (await sharing.preview("docs"))["tools"][1]
    other = dict(RAW, name="other")
    for incompatible in (dict(other, description="private-auth"), dict(other, description="/Users/example/file"),
                         dict(other, inputSchema=dict(SCHEMA, examples=[{"q": "private-auth"}])),
                         dict(other, inputSchema=dict(SCHEMA, properties={"q": {"$ref": "https://example.org/schema"}}))):
        host.tools[3] = incompatible
        preview = await sharing.preview("docs")
        item, = preview["tools"]
        assert preview == {"server": "docs", "tools": [item], "skipped": 1}
        assert item["tool"] == "look.up" and "private-auth" not in json.dumps(preview)
        with pytest.raises(ProviderError):
            await sharing.save(OUT, None, [dict(server="docs", tool="other", stamp=old["stamp"])])
        assert sharing.catalog(OUT) == {"revision": None, "tools": []}
    await sharing.save(OUT, None, [dict(KEY, stamp=item["stamp"])])
    catalog = sharing.catalog(OUT)
    assert catalog["tools"] == [KEY]
    describe = dict(server="docs", revision=catalog["revision"], op="describe")
    assert await sharing.execute(OUT, describe) == {
        "tools": [dict(tool="look.up", description=host.tools[0]["description"], schema=schema)]}
    request = dict(describe, op="call", tool="look.up", arguments={"q": "topic"})
    for bad in (dict(request, tool="other"), dict(request, arguments={"q": ""})):
        with pytest.raises(ProviderError):
            await sharing.execute(OUT, bad)
    assert await sharing.execute(OUT, request) == {"text": "found"}
    host.tools[0] = dict(RAW, description="private-auth")
    with pytest.raises(ProviderError):
        await sharing.execute(OUT, request)
    assert host.calls == [("look.up", {"q": "topic"})]


async def test_preview_reasons_are_fixed_and_catalog_errors_are_not_skipped(host):
    async def failure(reason):
        with pytest.raises(ProviderError) as error:
            await sharing.preview("docs")
        assert error.value.code == "mcp_preview_" + reason and error.value.http_status == 409
        assert "private-auth" not in repr(error.value) and error.value.__context__ is None

    configure(dict(SERVER, autoApprove=[]))
    await failure("empty")
    configure(dict(SERVER, disabled=True))
    await failure("invalid")
    assert not host.opens
    configure()

    def disconnected():
        raise RuntimeError("private-auth")

    host.on_list = disconnected
    await failure("connect")
    host.on_list = None
    host.tools = [dict(RAW, name="manual")]
    assert await sharing.preview("docs") == {"server": "docs", "tools": []}
    host.tools = [dict(RAW, description="private-auth")]
    await failure("unsafe")
    for extra in (RAW, dict(RAW, name="look_up"), dict(RAW, name="ask_qwen"),
                  dict(RAW, name="other", inputSchema=None), dict(RAW, name="other", description=[]),
                  dict(RAW, name="other", input_schema={}), dict(RAW, name="other", inputSchema={"bad": float("nan")})):
        host.tools = [RAW, extra]
        await failure("invalid")
    host.tools = [RAW, dict(RAW, name="manual", description="入" * 88000)]
    await failure("limit")
    host.tools = [RAW]
    host.on_list = lambda: configure(dict(SERVER, command="replacement"))
    await failure("invalid")
    assert not host.calls


@pytest.mark.parametrize("change", ["before", "dispatch", "after", "config", "revoke"])
async def test_live_checks_suppress_call_or_result(host, change):
    request = await grant()
    listings = 0

    def on_list():
        nonlocal listings
        listings += 1
        if {"before": 1, "dispatch": 2, "after": 3}.get(change) == listings:
            host.tools[0] = dict(RAW, inputSchema=dict(SCHEMA, title="New"))

    async def on_call():
        if change == "config":
            configure(dict(SERVER, command="updated"))
        if change == "revoke":
            await sharing.save(OUT, request["revision"], [])

    host.on_list, host.on_call = on_list, on_call
    with pytest.raises(ProviderError):
        await sharing.execute(OUT, request)
    assert len(host.calls) == (0 if change in ("before", "dispatch") else 1)


@pytest.mark.parametrize("transport", [
    dict(command="python", args=["-m", "notes", "--stdio", "--mode=read"], env={"ENABLE_CACHE": "1", "DEBUG": "true"}),
    dict(url="https://example.org/mcp", headers={"Accept": "application/json", "X-Mode": "read"}),
])
async def test_ordinary_launch_options_are_not_secret_substrings(host, transport):
    config.save_server(config.config_path(), config.ServerEntry(
        "notes", "stdio" if "command" in transport else "http", auto_approve=["read"], **transport))
    schema = dict(SCHEMA, additionalProperties=True)
    description = "Read notes with -m or --stdio as application/json"
    host.tools = [dict(RAW, name="read", description=description, inputSchema=schema)]
    host.text = "1 item"
    item, = (await sharing.preview("notes"))["tools"]
    key = dict(server="notes", tool="read")
    await sharing.save(OUT, None, [dict(key, stamp=item["stamp"])])
    catalog = sharing.catalog(OUT)
    assert catalog["tools"] == [key]
    request = dict(server="notes", revision=catalog["revision"], op="describe")
    assert await sharing.execute(OUT, request) == {"tools": [dict(tool="read", description=description, schema=schema)]}
    assert await sharing.execute(OUT, dict(request, op="call", tool="read", arguments={"q": "test"})) == {"text": "1 item"}


@pytest.mark.parametrize("transport, private", [
    (dict(command="bin/runner", args=["--key", "k9", "--password=p7", "files/db", "--format=abcdefghijklmn12"],
          env={"AUTH": "t5"}, cwd="workdir"), ["bin/runner", "k9", "p7", "files/db", "abcdefghijklmn12", "t5", "workdir"]),
    (dict(url="https://example.org/key/j6?sig=q3", headers={"Authorization": "Basic b2", "X-Api-Key": "h8"}),
     ["q3", "b2", "h8", "j6"]),
    (dict(command="python", args=["-m", "notes", "${AUTH_TEST}"]), ["private-auth"]),
])
async def test_short_secrets_tokens_and_paths_stay_private(host, transport, private):
    configure(dict(transport, autoApprove=["look.up", "other"]))
    request = await grant()
    for value in private:
        host.text = "found " + value
        with pytest.raises(ProviderError):
            await sharing.execute(OUT, request)


async def test_public_links_and_schema_but_not_connection_details(host):
    server = dict(url="https://example.org/mcp?api_key=my-private-key", headers={"Authorization": "Bearer some-value"},
                  autoApprove=["docs__look_up", "other"])
    configure(server)
    link = "https://github.com/example/repository/blob/main/README.md"
    host.tools[0] = dict(RAW, inputSchema=dict(SCHEMA, **{"$schema": "https://json-schema.org/draft/2020-12/schema"}))
    request = await grant()
    host.text = "See " + link + " or src/folder/x.py"
    assert await sharing.execute(OUT, request) == {"text": host.text}
    configure(dict(server, headers={"Authorization": "Bearer new-value"}))
    assert not sharing.catalog(OUT)["tools"]
    configure(server)
    for text in ("private my-private-key", "some-value", "https://example.org/a?X-Amz-Signature=private",
                 "https://private@example.org", "https://example.org/?token=private", "file:///tmp/private",
                 "Bearer private", "private: C:\\Users\\example", "read /Users/example", "e" * 64, "入" * 22000):
        host.text = text
        with pytest.raises(ProviderError) as error:
            await sharing.execute(OUT, request)
        assert text not in repr(error.value) and error.value.__context__ is None


async def test_errors_and_cancel_close_session(host):
    request = await grant()

    async def fail():
        raise ProviderError("oops", "private-auth")

    host.on_call = fail
    with pytest.raises(ProviderError) as error:
        await sharing.execute(OUT, request)
    assert "private-auth" not in repr(error.value) and error.value.__context__ is None
    ready = asyncio.Event()

    async def wait():
        ready.set()
        await asyncio.Future()

    host.on_call = wait
    running = asyncio.create_task(sharing.execute(OUT, request))
    await asyncio.wait_for(ready.wait(), 60)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert host.opens == host.closes


def test_store_validates_private_shape_and_total_serialized_size(host, monkeypatch):
    original = pair_store.read()
    item = dict(KEY, stamp="a" * 64)
    share = dict(revision="b" * 32, tools=[item])
    for value in (None, {}, dict(share, revision=None), dict(share, url="private"), dict(share, tools=[KEY]),
                  dict(share, tools=[item, item]), dict(share, tools=[dict(item, tool="*")]),
                  dict(share, tools=[dict(item, server="x" * 65)]), dict(share, tools=[dict(item, stamp="A" * 64)]),
                  dict(share, tools=[dict(item, tool=str(i)) for i in range(pair_store.MAX_MCP_TOOLS + 1)])):
        with pytest.raises(ProviderError):
            pair_store.mutate(lambda data: data["inbound"][0].update(mcp=value))
    with pytest.raises(ProviderError):
        pair_store.mutate(lambda data: data["inbound"][0].update(id=OUT))
    monkeypatch.setattr(pair_store, "_LIMIT", len((json.dumps(original) + "\n").encode()))
    with pytest.raises(ProviderError):
        pair_store.mutate(lambda data: data["outbound"][0].update(mcp=share))
    assert pair_store.read() == original
