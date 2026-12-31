"""Local dashboard consent and peer-only MCP offers, in-process with no sockets or tools."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from qwen_proxy.local import devices, pair_store, pairing
from qwen_proxy.mcp import config, manager
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import eventlog
from qwen_proxy.server.dashboard import McpExists
from qwen_proxy.settings import get_settings
from test_local_devices import AUTH, PEER, TOKEN, app, connection, incoming, page  # noqa: F401
from test_neura_mcp_bridge import _Response
from test_neura_pair_api import authorized, remote  # noqa: F401

PATH = "/ui/api/mcp-transfer"
DEVICE = "d-" + "a" * 32
OFFER = "b" * 32
PAIR = dict(id=DEVICE, name="Studio", digest=pairing._digest(TOKEN), allow_inference=False,
            allow_management=False, allow_automatic=False)
ENTRY = dict(name="notes", transport="stdio", command="python", args=["notes.py"], cwd="/work", url=None,
             timeout=90, env_keys=["API_KEY"], header_keys=[])
ROW = dict(device=DEVICE, name="Studio", id=OFFER, entry=ENTRY)
PREVIEW = dict(server="notes", device=DEVICE, confirm=True)
FORM = dict(name="notes", transport="stdio", command="local-python", args=["local.py"], cwd=r"D:\My notes",
            url=None, timeout=13, env={"API_KEY": "toy"}, headers={}, disabled=False)


@pytest.fixture
def box(app, monkeypatch):
    pair_store.mutate(lambda data: data["inbound"].append(PAIR.copy()))
    transfers = Mock(pending=AsyncMock(return_value=[ROW]), take=AsyncMock(), send=AsyncMock(return_value=OFFER),
                     peer=AsyncMock(return_value={"id": OFFER}))
    monkeypatch.setattr(app.state.tool_bridge, "transfers", transfers)
    return transfers


@pytest.fixture(autouse=True)
def no_launch(monkeypatch):
    connect = Mock(side_effect=AssertionError("MCP launch"))
    monkeypatch.setattr(manager, "sdk_connect", connect)
    yield
    connect.assert_not_called()


async def review(http):
    response = await http.get(PATH)
    assert response.headers["cache-control"] == "no-store"
    row, = response.json()["pending"]
    assert re.fullmatch("[0-9a-f]{64}", row["stamp"])
    return dict(device=row["device"], id=row["id"], stamp=row["stamp"], confirm=True)


async def test_real_push_review_conflict_rename_and_replay(app, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="qwen_proxy.server")
    pair_store.mutate(lambda data: data["inbound"].append(PAIR.copy()))
    path = get_settings().mcp_config = config.config_path().parent / "specific.json"
    bridge = app.state.tool_bridge
    await bridge.start()
    try:
        async with remote(app.state.pairing._app) as peer, connection(app) as http:
            safe = await page(http)

            async def submit(**message):
                return await peer.post(PEER, headers=AUTH, json={"mcp_copy": message})

            item = (await submit(op="prepare")).json()["id"]
            assert (await submit(op="accept", config=FORM)).status_code == 403
            assert (await submit(op="push", id=item, entry=ENTRY)).json() == {"id": item}
            decision = await review(http)
            assert decision == await review(http) and decision["id"] == item and not path.exists()
            assert (await peer.post(PATH + "/accept", headers=AUTH, json=dict(decision, config=FORM))).status_code == 404
            assert not path.exists()
            path.parent.mkdir(exist_ok=True)
            path.write_text('{"mcpServers":{"notes":{"invalid":true}},"other":1}', encoding="utf-8")
            conflict = await http.post(PATH + "/accept", headers=safe, json=dict(decision, config=FORM))
            assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "mcp_exists"
            assert await review(http) == decision
            accept = dict(decision, config=dict(FORM, name="my-notes"))
            response = await http.post(PATH + "/accept", headers=safe, json=accept)
            assert response.json() == {"ok": True, "name": "my-notes"}
            assert "toy" not in response.text + caplog.text
            assert (await http.get(PATH)).json() == {"pending": []}
            assert (await http.post(PATH + "/accept", headers=safe, json=accept)).status_code == 409
            assert (await submit(op="push", id=item, entry=ENTRY)).status_code == 403
            assert (await http.put("/ui/api/mcp/my-notes", headers=safe, json={"timeout": 14})).status_code == 200
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["other"] == 1 and doc["mcpServers"]["notes"] == {"invalid": True}
        local, = config.load_servers(path, errors=[])
        assert local == config.ServerEntry("my-notes", "stdio", command="local-python", args=["local.py"],
                                           cwd=FORM["cwd"], timeout=14, env=FORM["env"])
        assert local.allowed_tools is None and not local.auto_approve and not local.extra
    finally:
        await bridge.close()


async def test_reverse_review_timeout_and_recovery(app, monkeypatch):
    pair = dict(id=DEVICE, name="Studio", token=TOKEN, sha256="c" * 64, endpoint="https://10.0.0.2:8000",
                allow_inference=False, allow_management=False, allow_automatic=False)
    pair_store.mutate(lambda data: data["outbound"].append(pair))
    calls = []

    @asynccontextmanager
    async def wire(device, payload, *, timeout):
        message = payload["mcp_copy"]
        calls.append(message["op"])
        if offline:
            raise TimeoutError("private-wire-error")
        yield _Response({"nonce": message["nonce"], "items": [{"id": OFFER, "entry": ENTRY}]})

    monkeypatch.setattr(devices, "_request", wire)
    bridge = app.state.tool_bridge
    await bridge.start()
    try:
        async with connection(app) as http:
            safe = await page(http)
            offline = True
            assert (await http.get(PATH)).json() == {"pending": []}
            offline = False
            decision = await review(http)
            offline = True
            assert (await http.get(PATH)).json() == {"pending": [], "unavailable": [DEVICE]}
            failed = await http.post(PATH + "/accept", headers=safe, json=dict(decision, config=FORM))
            assert failed.status_code == 409 and not config.config_path().exists()
            offline = False
            assert (await http.get(PATH)).json() == {"pending": [dict(ROW, stamp=decision["stamp"])]}
            assert calls == ["list"] * 5
    finally:
        await bridge.close()


async def test_preview_exact_send_no_policy_and_no_retry(app, box, caplog):
    path = config.config_path()
    original = config.ServerEntry("notes", "stdio", command="python", args=["notes.py"], cwd="/work", timeout=90,
                                  auto_approve=["*"] * 300, allowed_tools=[], env={"API_KEY": TOKEN}, disabled=True)
    config.save_server(path, original)
    async with connection(app) as http:
        safe = await page(http)
        preview = await http.post(PATH + "/preview", headers=safe, json=PREVIEW)
        stamp = preview.json()["stamp"]
        assert preview.json() == {"entry": ENTRY, "stamp": stamp} and re.fullmatch("[0-9a-f]{64}", stamp)
        box.send.assert_not_awaited()
        request = dict(PREVIEW, stamp=stamp)

        async def send(**changes):
            return await http.post(PATH + "/send", headers=safe, json={**request, **changes})

        assert (await send(stamp=(await review(http))["stamp"])).status_code == 409
        original.args = ["different.py"]
        config.save_server(path, original)
        assert (await send()).status_code == 409
        original.args = ["--token", TOKEN]
        config.save_server(path, original)
        for response in (await send(), await http.post(PATH + "/preview", headers=safe, json=PREVIEW)):
            assert response.status_code == 409 and response.json()["error"]["code"] == "mcp_copy_unsafe"
            assert TOKEN not in response.text
        box.send.assert_not_awaited()
        original.args = ENTRY["args"]
        config.save_server(path, original)
        assert (await send()).json() == {"ok": True, "id": OFFER}
        box.send.assert_awaited_once_with(DEVICE, ENTRY)
        box.send.side_effect = ProviderError(TOKEN, TOKEN, 502)
        failed = await send()
        assert failed.status_code == 502 and box.send.await_count == 2
        assert TOKEN not in preview.text + failed.text + caplog.text
        async def replaced(*args):
            pair_store.mutate(lambda data: data["inbound"][0].update(digest="d" * 64))
            return OFFER

        box.send.side_effect = replaced
        stale = await send()
        assert stale.status_code == 409 and OFFER not in stale.text
        assert (await send()).status_code == 409 and box.send.await_count == 3


async def test_dashboard_requires_direct_loopback_token_and_strict_json(app, box):
    async with connection(app) as http:
        safe = await page(http)
        for extra in (AUTH, {"Via": "proxy"}, {"X-Forwarded-For": "127.0.0.1"}, {"Origin": "http://localhost:8090"}):
            assert (await http.get(PATH, headers=extra)).status_code == 403
            assert (await http.post(PATH + "/preview", headers={**safe, **extra}, json=PREVIEW)).status_code == 403
        assert (await http.get(PATH + "?query=here")).status_code == 403
        decision = dict(device=DEVICE, id=OFFER, stamp="a" * 64, confirm=True)
        for action, data in (("preview", PREVIEW), ("send", dict(PREVIEW, stamp="a" * 64)),
                             ("dismiss", decision), ("accept", dict(decision, config=FORM))):
            path = PATH + "/" + action
            for missing in ({}, {"Sec-Fetch-Site": "same-origin"}, {"X-QP-Token": safe["X-QP-Token"]},
                            [*safe.items(), ("X-QP-Token", "other")]):
                assert (await http.post(path, headers=missing, json=data)).status_code == 403
            assert (await http.post(path, headers=safe, content=b"{}")).status_code == 415
            for raw in (b'{"x":NaN}', b'{"x":1,"x":1}', b'[]', b'{"x":"\\ud800"}'):
                bad = await http.post(path, headers={**safe, "Content-Type": "application/json"}, content=raw)
                assert bad.status_code == 400
            assert (await http.post(path, headers=safe, json={"x": "x" * 524288})).status_code == 413
            for invalid in [dict(data, confirm=1), dict(data, confirm=False), dict(data, extra=None),
                            dict(data, device="legacy"), *({k: v for k, v in data.items() if k != key} for key in data),
                            *({**data, key: []} for key in data)]:
                assert (await http.post(path, headers=safe, json=invalid)).status_code == 400
    box.pending.assert_not_awaited()
    box.take.assert_not_awaited()
    box.send.assert_not_awaited()


async def test_full_local_form_only_no_policy_or_credential_echo(app, box, caplog):
    caplog.set_level(logging.INFO, logger="qwen_proxy.server")
    async with connection(app) as http:
        decision = await review(http)
        safe = await page(http)
        for invalid in [dict(FORM, **update) for update in (
            {"autoApprove": ["*"]}, {"allowedTools": []}, {"auto_approve": ["*"]}, {"extra": {}},
            {"name": ".."}, {"name": "ask_qwen"}, {"command": "qwen-proxy-mcp"}, {"transport": "tcp"},
            {"args": [None]}, {"args": ["***"]}, {"cwd": [TOKEN]}, {"cwd": "\x00"}, {"timeout": True},
            {"headers": {"Authorization": TOKEN}}, {"env": {TOKEN: "***"}}, {"env": None}, {"disabled": 1},
            {"transport": "http", "url": "http://127.0.0.1:8090/mcp", "command": None, "args": [], "cwd": None},
            {"transport": "http", "url": "http://example.com/notes", "command": None, "args": []},
        )] + [{k: v for k, v in FORM.items() if k != field} for field in FORM]:
            failed = await http.post(PATH + "/accept", headers=safe, json=dict(decision, config=invalid))
            assert failed.status_code == 400 and TOKEN not in failed.text
        box.take.assert_not_awaited()
        assert not config.config_path().exists()
        edited = dict(FORM, transport="sse", command=None, args=[], cwd=None, url="https://example.org/notes",
                      env={}, headers={"Authorization": TOKEN}, disabled=True)
        for invalid in (edited, dict(FORM, env={}), dict(FORM, env={"API_KEY": "  "}), dict(FORM, env={"API_KEY": "..."}),
                        dict(FORM, env={"OTHER": TOKEN}), dict(FORM, env={**FORM["env"], "EXTRA": TOKEN})):
            failed = await http.post(PATH + "/accept", headers=safe, json=dict(decision, config=invalid))
            assert failed.status_code == 400
        remote_entry = dict(ENTRY, transport="sse", command=None, args=[], cwd=None, url="https://example.org/old",
                            env_keys=[], header_keys=["Authorization"])
        box.pending.return_value = [dict(ROW, entry=remote_entry)]
        decision = await review(http)
        for invalid in (dict(edited, env=FORM["env"]), dict(edited, headers={}), dict(edited, transport="http")):
            failed = await http.post(PATH + "/accept", headers=safe, json=dict(decision, config=invalid))
            assert failed.status_code == 400
        box.take.assert_not_awaited()
        accepted = await http.post(PATH + "/accept", headers=safe, json=dict(decision, config=edited))
        assert accepted.json() == {"ok": True, "name": FORM["name"]}
        assert TOKEN not in accepted.text + caplog.text and "toy" not in caplog.text
        box.take.assert_awaited_once_with(DEVICE, OFFER, remote_entry)
        local, = config.load_servers(config.config_path())
        assert local == config.ServerEntry("notes", "sse", url=edited["url"], timeout=13,
                                           headers=edited["headers"], disabled=True)


@pytest.mark.parametrize("during_take", [False, True])
@pytest.mark.parametrize("raw", [
    b'{"mcpServers":{"already":{"command":"first"},"already":{"command":"second"}}}',
    b'{"mcpServers":{"already":{"command":"first","command":"second"}}}',
    b'{"mcpServers":{"already":{"command":"first"}},"mcpServers":{}}',
])
async def test_ambiguous_destination_is_never_rewritten(app, box, raw, during_take):
    path = config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    async with connection(app) as http:
        safe = await page(http)
        decision = dict(await review(http), config=FORM)
        if during_take:
            box.take.side_effect = lambda *args: path.write_bytes(raw)
        else:
            path.write_bytes(raw)
        response = await http.post(PATH + "/accept", headers=safe, json=decision)
        assert response.status_code == 409 and response.json()["error"]["code"] == "mcp_copy_destination"
        assert path.read_bytes() == raw and "first" not in response.text
        if during_take:
            box.take.assert_awaited_once_with(DEVICE, OFFER, ENTRY)
        else:
            box.take.assert_not_awaited()


async def test_local_write_failure_never_exposes_secrets_or_retries(app, box, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="qwen_proxy.server")
    async with connection(app) as http:
        safe = await page(http)
        decision = dict(await review(http), config=FORM)
        failure = Mock(side_effect=OSError("toy"))
        monkeypatch.setattr(config, "_write_doc", failure)
        response = await http.post(PATH + "/accept", headers=safe, json=decision)
        assert response.status_code == 503 and "toy" not in response.text + caplog.text
        box.take.assert_awaited_once_with(DEVICE, OFFER, ENTRY)
        failure.assert_called_once()
        box.pending.side_effect = McpExists(TOKEN)
        failed = await http.get(PATH)
        assert failed.status_code == 409 and TOKEN not in failed.text + caplog.text


async def test_only_valid_current_offers_can_be_dismissed(app, box):
    async with connection(app) as http:
        safe = await page(http)
        box.pending.return_value = [dict(ROW, extra=TOKEN), dict(ROW, entry=dict(ENTRY, env={"PRIVATE": TOKEN})),
                                    dict(ROW, id=TOKEN), dict(ROW, name=TOKEN)]
        decision = await review(http)
        assert (await http.get(PATH)).json() == {"pending": [dict(ROW, stamp=decision["stamp"])]}
        other = dict(ROW, id="e" * 32)
        for rows in ([], [ROW, ROW], [other], [dict(ROW, entry=dict(ENTRY, cwd="/changed"))]):
            box.pending.return_value = rows
            failed = await http.post(PATH + "/dismiss", headers=safe, json=decision)
            assert failed.status_code == 409
        box.pending.return_value = [other]
        assert (await http.post(PATH + "/dismiss", headers=safe, json=dict(decision, id=other["id"]))).status_code == 409
        box.pending.return_value = [ROW]
        box.take.assert_not_awaited()
        assert (await http.post(PATH + "/dismiss", headers=safe, json=decision)).json() == {"ok": True}
        box.take.assert_awaited_once_with(DEVICE, OFFER, ENTRY)
        assert not config.config_path().exists()


async def test_stale_identity_or_shutdown_during_take_never_saves(app, box, monkeypatch):
    async with connection(app) as http:
        safe = await page(http)
        data = dict(await review(http), config=FORM)
        with monkeypatch.context() as change:
            change.setattr(get_settings(), "mcp_config", config.config_path().with_name("elsewhere.json"))
            assert (await http.post(PATH + "/accept", headers=safe, json=data)).status_code == 409
        box.take.assert_not_awaited()
        for change in (lambda: setattr(eventlog, "_stopping", True),
                       lambda: pair_store.mutate(lambda data: data["inbound"].clear())):
            async def late(*args):
                assert asyncio.current_task() in app.state.shared_turns
                change()

            box.take.side_effect = late
            assert (await http.post(PATH + "/accept", headers=safe, json=data)).status_code == 409
            assert not config.config_path().exists() and not app.state.shared_turns
            eventlog._stopping = False
        assert box.take.await_count == 2


async def test_two_accepts_and_ordinary_add_during_take_cannot_overwrite(app, box):
    second = dict(ROW, id="f" * 32)
    box.pending.return_value = [ROW, second]
    async with connection(app) as http:
        safe = await page(http)
        rows = (await http.get(PATH)).json()["pending"]
        waiting, release = asyncio.Event(), asyncio.Event()

        async def take(*args):
            waiting.set()
            await release.wait()

        box.take.side_effect = take

        async def accept(row):
            data = dict(device=DEVICE, id=row["id"], stamp=row["stamp"], confirm=True, config=FORM)
            return await http.post(PATH + "/accept", headers=safe, json=data)

        first = asyncio.create_task(accept(rows[0]))
        await asyncio.wait_for(waiting.wait(), 10)
        another = asyncio.create_task(accept(rows[1]))
        added = dict(name="notes", transport="stdio", command="existing")
        assert (await http.post("/ui/api/mcp", headers=safe, json=added)).status_code == 200
        release.set()
        for result in await asyncio.gather(first, another):
            assert result.status_code == 409 and result.json()["error"]["code"] == "mcp_exists"
        assert box.take.await_count == 1
        assert config.load_servers(config.config_path()) == [config.ServerEntry(**added)]


async def test_authentication_and_whole_body_at_peer_boundary(app, box, authorized, incoming):
    authorized.clear()
    body = {"mcp_copy": {"op": "prepare"}}
    async with remote(app.state.pairing._app) as peer, connection(app) as http:
        assert (await http.post(PEER, headers=AUTH, json=body)).status_code == 403
        assert (await peer.post(PEER, json=body)).status_code == 403
        assert (await peer.post(PEER, headers=AUTH, json={"mcp_copy": "x" * 524288})).status_code == 413
        box.peer.assert_not_awaited()
        response = await peer.post(PEER, headers=AUTH, json=body)
        assert response.json() == {"id": OFFER} and response.headers["cache-control"] == "no-store"
        box.peer.assert_awaited_once_with(TOKEN, body)
        mixed = dict(body, mcp={"op": "catalog"})
        box.peer.side_effect = RuntimeError(TOKEN)
        failed = await peer.post(PEER, headers=AUTH, json=mixed)
        assert failed.status_code == 502 and TOKEN not in failed.text
        box.peer.assert_awaited_with(TOKEN, mixed)
        box.peer.side_effect = None
        app.state.pairing.authorize.side_effect = [set(), set(), None]
        revoked = await peer.post(PEER, headers=AUTH, json=body)
        assert revoked.status_code == 403 and OFFER not in revoked.text
        assert box.peer.await_count == 3 and not app.state.shared_turns
