"""Two in-memory devices. Never start a listener, a provider, or an MCP process."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from types import SimpleNamespace

import pytest

from qwen_proxy.local import devices, pair_store, pairing
from qwen_proxy.mcp import sharing, tool_bridge
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.server import eventlog
from test_local_devices import app  # noqa: F401

_TOKEN = bytes(range(32)).hex()
_Z13 = "d-" + "1" * 32  # Mac's local id for the Z13
_MAC = "d-" + "2" * 32  # Z13's local id for the Mac
_REV = "a" * 32
_TOOL = {"server": "notes", "tool": "lookup"}
_DESC = {"op": "describe", "revision": _REV, "server": "notes"}
_CALL = {**_DESC, "op": "call", "tool": "lookup", "arguments": {"title": "private-input"}}
_DEFS = {"tools": [{"tool": "lookup", "description": "Find", "schema": {"type": "object"}}]}
_ANSWER = {"text": "private-answer"}
_IS_MAC = ContextVar("outbound_side", default=False)


class _Response:
    def __init__(self, data):
        self.content = self
        self.raw = json.dumps(data).encode()

    async def iter_chunked(self, size):
        for start in range(0, len(self.raw), size):
            yield self.raw[start:start + size]


class _Link:
    def __init__(self):
        self.z13 = tool_bridge.ToolBridge()
        self.mac = tool_bridge.ToolBridge(local_ready=lambda name: name == "local/test")
        flags = dict.fromkeys(devices._FLAGS, False)
        self.inbound = {"id": _MAC, "name": "Mac", "digest": pairing._digest(_TOKEN), **flags}
        self.outbound = {"id": _Z13, "name": "Z13", "endpoint": "https://10.0.0.2:8000", "sha256": "c" * 64,
                         "token": _TOKEN, **flags}
        self.peers = [dict(inbound=[self.inbound], outbound=[]), dict(inbound=[], outbound=[self.outbound])]
        self.messages = []
        self.sent = asyncio.Event()
        self.calls = []
        self.errors = set()
        self.results = {"describe": _DEFS, "call": _ANSWER}
        self.mutate = lambda msg, response: response
        self.started = asyncio.Event()
        self.finished = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.ui = True

    def read(self):
        return deepcopy(self.peers[_IS_MAC.get()])

    def catalog(self, key):
        row = sharing.grants()[key]
        return {"revision": row["revision"], "tools": row["tools"]}

    async def execute(self, key, request):
        self.calls.append((key, request))
        self.started.set()
        try:
            await self.release.wait()
            result = self.results[request["op"]]
            if isinstance(result, Exception):
                raise result
            return result
        finally:
            self.finished.set()

    def grant(self, *, reverse=True, revision=_REV, enabled=True):
        row = self.outbound if reverse else self.inbound
        row["mcp"] = {"revision": revision, "tools": [{**_TOOL, "stamp": "0" * 64}] if enabled else []}
        (self.mac if reverse else self.z13).changed()

    @asynccontextmanager
    async def send(self, device, payload, *, timeout):
        assert device.paired and device.id == _Z13 and timeout > 0 and _IS_MAC.get()
        assert payload.keys() == {"mcp"}
        msg = payload["mcp"]
        self.messages.append(deepcopy(msg))
        self.sent.set()
        if msg["op"] in self.errors:
            raise OSError("wire-private")
        flag = _IS_MAC.set(False)
        try:
            result = await self.z13.peer(device.token, deepcopy(payload))
        finally:
            _IS_MAC.reset(flag)
        yield _Response(self.mutate(msg, result))

    async def direct(self, work):
        flag = _IS_MAC.set(True)
        try:
            return await work
        finally:
            _IS_MAC.reset(flag)

    async def online(self, revision=_REV):
        async def wait():
            while True:
                rows = await self.z13.sources()
                if rows and rows[0]["online"] and rows[0]["revision"] == revision:
                    return rows
                await asyncio.sleep(0.01)
        return await asyncio.wait_for(wait(), 10)


@pytest.fixture
async def link(monkeypatch):
    link = _Link()
    monkeypatch.setattr(pair_store, "read", link.read)
    monkeypatch.setattr(devices, "_manual", lambda: [])
    monkeypatch.setattr(devices, "_request", link.send)
    monkeypatch.setattr(sharing, "execute", link.execute)
    monkeypatch.setattr(sharing, "catalog", link.catalog)
    monkeypatch.setattr(tool_bridge, "get_settings", lambda: SimpleNamespace(ui=link.ui))
    monkeypatch.setattr(tool_bridge, "_CHECK", 0.05)
    try:
        await link.z13.start()
        await link.direct(link.mac.start())
        yield link
    finally:
        await link.mac.close()
        await link.z13.close()


def _activity(bridge, key, name, direction, status="ok"):
    item, = bridge.activity()
    assert type(item["at"]) is int and item.pop("at") > 0
    assert type(item["duration_ms"]) is int and item.pop("duration_ms") >= 0
    assert item == dict(_TOOL, device=key, name=name, direction=direction, status=status)
    assert "at" in bridge.activity()[0]


async def test_reverse_from_outbound_only_and_no_relay(link):
    assert not link.z13.local_ready("local/test") and link.mac.local_ready("local/test")
    assert await link.z13.sources() == [{"id": _MAC, "name": "Mac", "online": False, "tools": [], "revision": None}]
    assert link.messages == []
    link.grant()
    rows = await link.online()
    assert rows == [{"id": _MAC, "name": "Mac", "online": True, "revision": _REV, "tools": [_TOOL]}]
    assert link.messages[0]["catalog"] == {"revision": _REV, "tools": [_TOOL]}
    assert await link.z13.request(_MAC, _DESC) == _DEFS
    assert await link.z13.request(_MAC, _CALL) == _ANSWER
    assert link.calls == [(_Z13, _DESC), (_Z13, _CALL)]
    assert (await link.direct(link.mac.sources()))[0]["tools"] == []
    _activity(link.mac, _Z13, "Z13", "served")
    _activity(link.z13, _MAC, "Mac", "sent")
    reply = next(msg for msg in link.messages if msg["op"] == "reply")
    with pytest.raises(ProviderError):
        await link.z13.peer(_TOKEN, {"mcp": reply})


async def test_direct_uses_paired_only_and_consumes_ticket_once(link):
    link.grant(reverse=False)
    assert (await link.direct(link.mac.sources()))[0]["tools"] == [_TOOL]
    assert await link.direct(link.mac.request(_Z13, _DESC)) == _DEFS
    assert await link.direct(link.mac.request(_Z13, _CALL)) == _ANSWER
    replay = {"mcp": link.messages[-1]}
    with pytest.raises(ProviderError):
        await link.z13.peer(_TOKEN, replay)
    assert link.calls == [(_MAC, _DESC), (_MAC, _CALL)]
    _activity(link.mac, _Z13, "Z13", "sent")
    _activity(link.z13, _MAC, "Mac", "served")
    assert "poll" not in [msg["op"] for msg in link.messages]
    link.peers[1]["outbound"].clear()
    with pytest.raises(ProviderError):
        await link.direct(link.mac.request(_Z13, _CALL))
    assert not await link.direct(link.mac.sources())


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("end", ["ok", "error", "cancel", "shutdown"])
async def test_owner_counts_only_active_work(app, link, reverse, end):  # noqa: F811
    running = eventlog.REQUESTS.running
    owner = link.mac if reverse else link.z13
    link.mac.turn = link.z13.turn = app.state.tool_bridge.turn
    link.grant(reverse=reverse)
    if reverse:
        await link.online()
    assert not app.state.shared_turns and eventlog.REQUESTS.running == running
    link.release.clear()
    if end == "error":
        link.results["call"] = RuntimeError()
    work = asyncio.create_task(link.z13.request(_MAC, _CALL) if reverse else link.direct(link.mac.request(_Z13, _CALL)))
    try:
        await asyncio.wait_for(link.started.wait(), 5)
        assert eventlog.REQUESTS.running == running + 1 and len(app.state.shared_turns) == 1
        assert not app.state.providers.local._checking
        if end == "shutdown":
            await owner.close()
        elif end == "cancel":
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
        else:
            link.release.set()
            if end == "ok":
                assert await work == _ANSWER
            else:
                with pytest.raises(ProviderError):
                    await work
        if reverse:
            # The owner may still be checking the lease or waiting for its reply ack.
            for _ in range(200):
                if not app.state.shared_turns:
                    break
                await asyncio.sleep(0.01)
        assert link.finished.is_set() and not app.state.shared_turns and eventlog.REQUESTS.running == running
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_no_implicit_grants_or_stale_calls(link):
    for request in (_CALL, _DESC):
        with pytest.raises(ProviderError):
            await link.direct(link.mac.request(_Z13, request))
        with pytest.raises(ProviderError):
            await link.z13.request(_MAC, request)
    link.grant()
    await link.online()
    for request in (dict(_CALL, revision="b" * 32), dict(_CALL, tool="other"), dict(_DESC, server="other")):
        with pytest.raises(ProviderError):
            await link.z13.request(_MAC, request)
    link.grant(revision="b" * 32)
    await link.online("b" * 32)
    with pytest.raises(ProviderError):
        await link.z13.request(_MAC, _CALL)
    assert link.calls == []
    link.grant(enabled=False, revision="c" * 32)
    for _ in range(100):
        if not (await link.z13.sources())[0]["online"]:
            break
        await asyncio.sleep(0.01)
    assert not (await link.z13.sources())[0]["tools"]


async def test_bad_envelopes_and_unknown_job_ids(link):
    for body in (None, {}, {"mcp": {"op": "catalog"}, "qwen": "status"}, {"mcp": _CALL},
                 {"mcp": {"op": "poll", "catalog": {"revision": _REV, "tools": []}, "id": _REV}},
                 {"mcp": {"op": "catalog", "endpoint": "invalid"}},
                 {"mcp": {"op": "active", "id": _REV}},
                 {"mcp": {"op": "reply", "id": _REV, "result": None}}):
        with pytest.raises(ProviderError):
            await link.z13.peer(_TOKEN, body)
    for token in ("", "not-a-token", bytes(range(1, 33)).hex()):
        with pytest.raises(ProviderError):
            await link.z13.peer(token, {"mcp": {"op": "catalog"}})
    link.ui = False
    with pytest.raises(ProviderError):
        await link.z13.peer(_TOKEN, {"mcp": {"op": "catalog"}})
    link.ui = True
    await link.z13.close()
    with pytest.raises(ProviderError):
        await link.z13.peer(_TOKEN, {"mcp": {"op": "catalog"}})
    assert not link.calls


async def test_no_retry_after_lost_reverse_reply_and_startup_reconnect(link):
    await link.mac.close()
    link.grant()
    link.errors.add("poll")
    await link.direct(link.mac.start())
    await asyncio.wait_for(link.sent.wait(), 5)
    link.errors = {"reply"}
    await link.online()
    with pytest.raises(ProviderError):
        await asyncio.wait_for(link.z13.request(_MAC, _CALL), 10)
    assert link.calls == [(_Z13, _CALL)]
    assert sum(msg["op"] == "reply" for msg in link.messages) == 1
    assert len({msg["id"] for msg in link.messages if msg["op"] == "poll"}) >= 3
    _activity(link.z13, _MAC, "Mac", "sent", "error")


async def test_consumer_cancel_stops_reverse_execution_without_sending_result(link):
    link.grant()
    link.release.clear()
    await link.online()
    work = asyncio.create_task(link.z13.request(_MAC, _CALL))
    await asyncio.wait_for(link.started.wait(), 5)
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    await asyncio.wait_for(link.finished.wait(), 5)
    assert not any(msg["op"] == "reply" for msg in link.messages)
    assert link.calls == [(_Z13, _CALL)]


async def test_reverse_delete_and_shutdown_during_execution(link):
    link.grant()
    await link.online()
    link.release.clear()
    work = asyncio.create_task(link.z13.request(_MAC, _CALL))
    await asyncio.wait_for(link.started.wait(), 5)
    link.peers[0]["inbound"].clear()
    with pytest.raises(ProviderError):
        await asyncio.wait_for(work, 5)
    assert not await link.z13.sources()
    await link.mac.close()
    assert link.finished.is_set()
    assert not any(msg["op"] == "reply" for msg in link.messages)


async def test_direct_revoked_before_reply(link):
    link.grant(reverse=False)
    link.release.clear()
    work = asyncio.create_task(link.direct(link.mac.request(_Z13, _CALL)))
    await asyncio.wait_for(link.started.wait(), 5)
    link.grant(reverse=False, enabled=False, revision="b" * 32)
    link.release.set()
    with pytest.raises(ProviderError):
        await asyncio.wait_for(work, 5)
    assert link.calls == [(_MAC, _CALL)]
    _activity(link.z13, _MAC, "Mac", "served", "error")


async def test_malformed_and_private_payloads_never_cross(link):
    link.grant(reverse=False)
    for request in (dict(_CALL, device=_MAC), dict(_DESC, tool="lookup"), dict(_CALL, tool="bad/name"),
                    dict(_CALL, tool="qwen_agent"), dict(_CALL, arguments=[]), dict(_CALL, server="x" * 65),
                    dict(_CALL, arguments={1: True}), dict(_CALL, arguments={"p": float("nan")}),
                    dict(_CALL, arguments={"p": "ü" * 32768}), dict(_CALL, arguments={"p": _TOKEN}),
                    dict(_CALL, arguments={"api_key": "private-value"})):
        with pytest.raises(ProviderError):
            await link.direct(link.mac.request(_Z13, request))
    assert not link.messages and not link.calls
    link.mutate = lambda msg, response: {"revision": _REV, "tools": [dict(_TOOL, tool=_TOKEN)]}
    assert not (await link.direct(link.mac.sources()))[0]["online"]
    link.mutate = lambda msg, response: {"revision": _REV, "tools": [dict(_TOOL, args="wire-private")]}
    assert not (await link.direct(link.mac.sources()))[0]["online"]


async def test_failures_and_malformed_definitions_are_sanitized(link):
    link.grant(reverse=False)
    for request, bad in [(_CALL, RuntimeError("wire-private")), (_CALL, {"text": _TOKEN}),
                         (_CALL, {"text": "ü" * 32769}), (_CALL, {"text": "ok", "args": _CALL}),
                         (_DESC, {"tools": [dict(_DEFS["tools"][0], tool="other")]}),
                         (_DESC, {"tools": [dict(_DEFS["tools"][0], description="ü" * 131072)]})]:
        link.results[request["op"]] = bad
        with pytest.raises(ProviderError) as error:
            await link.direct(link.mac.request(_Z13, request))
        assert error.value.__context__ is None
        for value in ("wire-private", "private-input", _TOKEN):
            assert value not in repr(error.value) + repr(link.z13.activity()) + repr(link.mac.activity())


async def test_offers_expire_and_poll_deletion_rechecked(link, monkeypatch):
    monkeypatch.setattr(tool_bridge, "_POLL", 0.1)
    monkeypatch.setattr(tool_bridge, "_GRACE", 0.1)
    catalog = {"revision": _REV, "tools": [_TOOL]}
    poll = {"mcp": {"id": _REV, "op": "poll", "catalog": catalog}}
    assert await link.z13.peer(_TOKEN, poll) == {"id": _REV, "request": None}
    await asyncio.sleep(0.2)
    assert not (await link.z13.sources())[0]["online"]
    with pytest.raises(ProviderError):
        await link.z13.request(_MAC, _CALL)
    task = asyncio.create_task(link.z13.peer(_TOKEN, {"mcp": dict(poll["mcp"], id="b" * 32)}))
    await link.online()
    link.peers[0]["inbound"].clear()
    with pytest.raises(ProviderError):
        await task
    assert not link.calls


async def test_parallel_reverse_waiters_survive_renewed_lease(link, monkeypatch):
    monkeypatch.setattr(tool_bridge, "_LEASE", 0.4)
    link.grant()
    await link.online()
    link.release.clear()
    first = asyncio.create_task(link.z13.request(_MAC, _CALL))
    await asyncio.wait_for(link.started.wait(), 5)
    second = asyncio.create_task(link.z13.request(_MAC, _DESC))
    await asyncio.sleep(0.65)
    link.release.set()
    assert await asyncio.wait_for(asyncio.gather(first, second), 5) == [_ANSWER, _DEFS]
    assert link.calls == [(_Z13, _CALL), (_Z13, _DESC)]
    assert len({m["id"] for m in link.messages if m["op"] == "reply"}) == 2


async def test_revocation_between_active_check_and_reply_discards_result(link):
    link.grant()
    await link.online()

    def change_before_reply(message, result):
        if message["op"] == "active" and link.finished.is_set():
            link.outbound["mcp"]["tools"].clear()
        return result

    link.mutate = change_before_reply
    link.release.clear()
    task = asyncio.create_task(link.z13.request(_MAC, _CALL))
    await asyncio.wait_for(link.started.wait(), 5)
    link.release.set()
    await asyncio.wait_for(link.finished.wait(), 5)
    for _ in range(200):
        if not link.outbound["mcp"]["tools"]:
            break
        await asyncio.sleep(0.01)
    assert not link.outbound["mcp"]["tools"]
    await link.mac.close()
    await link.z13.close()
    with pytest.raises(ProviderError):
        await task
    assert not any(m["op"] == "reply" for m in link.messages)


async def test_manual_substitution_and_direct_pin_change_fail_closed(link, monkeypatch):
    link.grant(reverse=False)
    manual = devices._Device(_Z13, "Manual", "https://10.0.0.3:8000", b"x" * 32, "MANUAL", _TOKEN)
    with monkeypatch.context() as patch:
        patch.setattr(devices, "_select", lambda key: manual)
        with pytest.raises(ProviderError):
            await link.direct(link.mac.request(_Z13, _CALL))
        assert not link.messages

    def replace_after_call(message, result):
        if message["op"] == "execute":
            link.outbound["sha256"] = "b" * 64
        return result

    link.mutate = replace_after_call
    with pytest.raises(ProviderError):
        await link.direct(link.mac.request(_Z13, _CALL))
    assert link.calls == [(_MAC, _CALL)]
    _activity(link.mac, _Z13, "Z13", "sent", "error")


async def test_reverse_timeout_cancelled_no_retry(link, monkeypatch):
    monkeypatch.setattr(tool_bridge, "_WORK", 0.35)
    link.grant()
    link.release.clear()
    await link.online()
    with pytest.raises(ProviderError):
        await asyncio.wait_for(link.z13.request(_MAC, _CALL), 5)
    assert link.finished.is_set()
    assert link.calls == [(_Z13, _CALL)]
    assert [m["result"] for m in link.messages if m["op"] == "reply"] == [None]
    _activity(link.mac, _Z13, "Z13", "served", "error")
