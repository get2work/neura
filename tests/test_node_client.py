"""The main's side of a paired device's account, against a fake device behind the real pairing listener: TLS, the pairing files and
the wire are real, the device's Neura and Qwen are not there."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import ipaddress
import json
import math
import time
import traceback
from types import SimpleNamespace

import pytest

from qwen_proxy import captcha, rotation, timing, waits
from qwen_proxy.breaker import BREAKER
from qwen_proxy.contracts import (
    ChatRequest, ContentEvent, DoneEvent, ErrorEvent, ReasoningEvent, ToolCall, ToolCallsEvent, UsageEvent,
)
from qwen_proxy.errors import (
    AccountDisabled, AuthError, CaptchaRequired, ConversationTooLong, InvalidRequest, ModelQuotaExhausted, ModelUnavailable, ProjectNotFound,
    QuotaExhausted, QwenBlocked, QwenError, TransportError, UploadQuotaExhausted, UpstreamStalled, UpstreamTimeout,
)
from qwen_proxy.fallback import SendBudget
from qwen_proxy.handoff import Handoff, Known
from qwen_proxy.local import devices, pair_network, pair_store
from qwen_proxy.nodes import client, store, wire
from qwen_proxy.projects import ProjectDetails
from qwen_proxy.providers import scope
from qwen_proxy.rotation import Ask, Member, Rules, Turn, why_not
from qwen_proxy.settings import config_dir
from test_neura_pair_store import outbound

HOST = "127.0.0.1"
ROW = outbound()
DEVICE, TOKEN = ROW["id"], ROW["token"]
USE, MANAGE, OTHER = "a" * 32, "b" * 32, "c" * 32
MODEL = "qwen4-max"
HELLO = [{"role": "user", "content": "Hello"}]
ACCEPTED, POSTED, DONE = wire.Accepted(), wire.Posted(MODEL), DoneEvent("", None, True, MODEL)
READ = {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}


class Device:
    """What answers at the address of the pairing. ``turn(out, node)`` writes the frames of a stream; ``answer(node)`` gives the
    JSON of anything else but a status."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        self.statuses = 0
        self.accounts = [wire.NodeAccount("default", "browser", "default", True, True, signed_in=True,
                                          models=(wire.Model(MODEL, 1000000, 131072), wire.Model("qwen3.8-max", None, None)))]
        self.use, self.manage, self.ahead = USE, MANAGE, 0.0
        self.raw = None      # (status, type, body) instead of anything
        self.old = False     # a Neura that knows nothing of nodes
        self.slow = 0.0
        self.tears = 0       # bytes of a request after which the connection is cut
        self.turn = plain(ACCEPTED, POSTED, ContentEvent("Hi"), DONE)
        self.answer = lambda node: wire.manage_reply()
        self.ended = asyncio.Event()
        self.closed = asyncio.Event()
        self.listener = pair_network.Listener()

    def status(self) -> dict:
        given = self.accounts if self.use or self.manage else []
        return wire.status_reply("Its own name", given, now=time.time() + self.ahead, use=self.use, manage=self.manage)

    async def app(self, scope, receive, send) -> None:
        data = b""
        while True:
            message = await receive()
            data += message.get("body", b"")
            if self.tears and len(data) > self.tears:
                self.torn = len(data), message.get("more_body")
                self.cut()
                return
            if not message.get("more_body"):
                break
        headers = dict(scope["headers"])
        assert scope["path"] == "/ui/local-peer" and headers[b"x-qp-local-peer"] == TOKEN.encode()
        assert not {b"cookie", b"authorization"} & headers.keys() and headers[b"accept-encoding"] == b"identity"
        body = json.loads(data)

        async def reply(status, kind, raw) -> None:
            await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", kind.encode())]})
            await send({"type": "http.response.body", "body": raw})

        if self.old:
            legacy = body == {"method": "GET", "path": "/local", "body": {}} and self.old != "revoked"
            return await reply(200 if legacy else 403, "application/json", b"{}")
        node = body["node"]
        wire.parse(body)
        if node["op"] == "status":
            self.statuses += 1
            answer = self.raw or (200, "application/json", json.dumps(self.status()).encode())
            await asyncio.sleep(self.slow)
            return await reply(*answer)
        self.asked.append(node)
        if self.raw is not None:
            return await reply(*self.raw)
        if node["op"] in ("manage", "run_end"):
            found = self.answer(node)
            return await reply(200, "application/json", json.dumps(found).encode())
        started = False

        async def out(event) -> None:
            nonlocal started
            if not started:
                await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
                started = True
            await send({"type": "http.response.body", "body": event if isinstance(event, bytes) else wire.frame(event), "more_body": True})

        try:
            refusal = await self.turn(out, node)
            if refusal is not None:
                return await reply(200, "application/json", json.dumps(refusal).encode())
            await send({"type": "http.response.body", "body": b""})
            self.ended.set()
        finally:
            self.closed.set()

    def cut(self) -> None:
        for connection in list(self.listener._state.connections):
            connection.transport.abort()


def plain(*events):
    async def turn(out, node) -> None:
        for event in events:
            await out(event)
    return turn


def refusing(*errors):
    """Each time another refusal instead of a stream, then an answer."""
    left = list(errors)

    async def turn(out, node):
        if left:
            return wire.error_reply(left.pop(0))
        return await plain(ACCEPTED, POSTED, ContentEvent("Hi"), DONE)(out, node)
    return turn


async def forever(out=None, node=None) -> None:
    await asyncio.Event().wait()


@pytest.fixture
async def device(monkeypatch):
    loopback = (ipaddress.IPv4Network(HOST + "/32"),)
    for module in (pair_network, pair_store, devices):
        monkeypatch.setattr(module, "_PRIVATE", loopback)
    monkeypatch.setattr(pair_network, "addresses", lambda: [HOST])
    config_dir().mkdir(parents=True, exist_ok=True)
    context, pin = pair_store.identity()
    found = Device()
    found.port = await found.listener.start(HOST, 0, context, found.app)
    found.pin = pin
    pair(found)
    store.set_main("self")
    client.clear()
    yield found
    await client.close()
    await found.listener.close()


def pair(found, **changes) -> None:
    row = {**ROW, "name": "Flow Z13", "endpoint": f"https://{HOST}:{found.port}", "sha256": found.pin, **changes}
    pair_store.mutate(lambda data: data.update(outbound=[row]))


def forget() -> None:
    pair_store.mutate(lambda data: data.update(outbound=[]))


def request(**more) -> ChatRequest:
    return ChatRequest(MODEL, HELLO, **{"sends": SendBudget(), **more})


async def run(chat: ChatRequest, **more) -> list:
    """The events of one turn; what is raised comes last."""
    events = []
    async with contextlib.aclosing(client.runtime(DEVICE, "default").client(**more).create_chat(chat)) as stream:
        try:
            async for event in stream:
                events.append(event)
        except QwenError as exc:
            events.append(exc)
    return events


async def until(condition, seconds: float = 60) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# The state of the device


async def test_status_is_in_this_computers_time_and_shared(device):
    device.ahead, now = 5000.0, time.time()
    device.accounts = [dataclasses.replace(device.accounts[0], limits=(wire.Limit("model", MODEL, now + 4900, now + 8600),))]
    found, again = await asyncio.gather(client.status(DEVICE), client.status(DEVICE))
    assert found["state"] == again["state"] == "online"
    assert found == {**again, "status": {**again["status"], "now": found["status"]["now"]}} and device.statuses == 1
    assert (found["id"], found["name"], found["state"]) == (DEVICE, "Flow Z13", "online") and abs(found["seen"] - time.time()) < 60
    [row] = found["status"]["accounts"]
    [limit] = row["limits"]
    assert abs(limit["since"] - (now - 100)) < 30 and abs(limit["until"] - (now + 3600)) < 30
    assert client.known(DEVICE).use == USE and abs(client.skew(DEVICE) + 5000) < 30
    assert client.row_of(DEVICE, "browser", "default").use and client.row_of(DEVICE, "code", "default") is None
    await client.refresh([DEVICE, DEVICE])
    assert device.statuses == 1
    await client.status(DEVICE, max_age=0)
    assert device.statuses == 2 and TOKEN not in json.dumps(found)
    # An answer to a question from before a change says nothing about what is after it.
    device.slow, asking = 0.2, asyncio.ensure_future(client.status(DEVICE, max_age=0))
    await until(lambda: device.statuses == 3)
    device.slow, device.use, device.manage = 0.0, None, None
    client._node(DEVICE).forget()
    assert (await client.status(DEVICE))["state"] == "not_granted" and device.statuses == 4
    await asking
    device.use, device.manage = USE, MANAGE
    await client.status(DEVICE, max_age=0)
    assert client.trouble(DEVICE, "browser", "default") is None and client.trouble(DEVICE, "browser", "browser-aaaaaaaaaaaa")[0] == "revoked"


@pytest.mark.parametrize("change, state, event", [
    ({"use": None, "manage": None}, "not_granted", "revoked"),
    ({"raw": (200, "application/json", json.dumps(wire.version_reply()).encode())}, "unsupported", "version"),
    ({"old": True}, "unsupported", "version"),
    ({"old": "revoked"}, "unpaired", "revoked"),
    ({"raw": (200, "application/json", b'{"v": 1}')}, "error", "offline"),
    ({"raw": (200, "application/json", b"{")}, "error", "offline"),
    ({"raw": (200, "text/html", b"<html>")}, "error", "offline"),
    ({"raw": (502, "application/json", b"{}")}, "error", "offline"),
    ({"raw": (307, "application/json", b"{}")}, "error", "offline"),
    ({"raw": (200, "application/json", json.dumps(wire.status_reply(TOKEN, [wire.NodeAccount("default", "browser", "default", True, False)],
                                                                    now=time.time(), use=USE)).encode())}, "error", "offline"),
    ({"raw": (200, "application/json", b" " * (wire.MAX_STATUS + 1))}, "error", "offline"),
    ({"raw": (200, "application/json", json.dumps(wire.error_reply(wire.NodeUnavailable("Neura stops"))).encode())}, "offline", "offline"),
])
async def test_states_that_give_nothing(device, change, state, event):
    vars(device).update(change)
    found = await client.status(DEVICE)
    assert found["state"] == state
    kind, exc = client.trouble(DEVICE, "browser", "default")
    assert kind == event and exc.said and not exc.posted and "Flow Z13" in exc.message
    [raised] = await run(request())
    assert raised.posted is False and device.asked == [] and client.runtime(DEVICE, "default").trouble[0] == event


async def test_offline_is_told_soon_and_not_asked_by_every_turn(device, monkeypatch):
    await client.status(DEVICE)
    monkeypatch.setattr(client, "STATUS_SECONDS", 0.3)
    device.slow = 60
    began = time.monotonic()
    found = await client.status(DEVICE, max_age=0)
    assert found["state"] == "offline" and time.monotonic() - began < 30
    assert found["status"]["accounts"]  # the last one known
    asked = device.statuses
    [raised] = await run(request())
    assert isinstance(raised, wire.NodeUnavailable) and device.statuses == asked
    client._node(DEVICE).began -= client.SILENT_SECONDS + 1
    device.slow = 0
    assert (await client.status(DEVICE))["state"] == "online"


async def test_what_is_known_is_told_at_once(device):
    found = await asyncio.wait_for(client.status(DEVICE, max_age=math.inf), 20)
    assert (found["state"], found["seen"], found["status"]) == ("checking", None, None) and device.statuses == 0
    assert client.trouble(DEVICE, "browser", "default")[0] == "offline"  # and no turn goes there
    await client.status(DEVICE)
    device.slow = 60
    client._node(DEVICE).forget()
    found = await asyncio.wait_for(client.status(DEVICE, max_age=math.inf), 20)
    assert found["state"] == "online" and found["status"]["accounts"] and device.statuses == 1


async def test_a_forgotten_device_is_asked_nothing(device):
    await client.status(DEVICE)
    forget()
    found = await client.status(DEVICE, max_age=0)
    assert (found["state"], found["status"], device.statuses) == ("unpaired", None, 1)
    assert client.trouble(DEVICE, "browser", "default")[0] == "revoked"


async def test_disabled_and_signed_out(device):
    for change, event, cls in (({"enabled": False}, "disabled", AccountDisabled), ({"enabled": None}, "unknown", wire.NodeUnknown), ({"signed_in": False}, "signed_out", wire.NodeSignedOut)):
        good = device.accounts
        device.accounts = [dataclasses.replace(good[0], **change)]
        await client.status(DEVICE, max_age=0)
        found, exc = client.trouble(DEVICE, "browser", "default")
        assert (found, type(exc)) == (event, cls)
        [raised] = await run(request())
        assert type(raised) is cls and device.asked == []
        device.accounts = good


# ---------------------------------------------------------------------------
# Limits


def limited(device, *limits) -> None:
    device.accounts = [dataclasses.replace(device.accounts[0], limits=limits)]


async def test_limits_of_the_device_count_for_the_rotation(device):
    now = time.time()
    web = client.runtime(DEVICE, "default")
    member = Member(web.id, web.label, runtime=web, remote=True)
    for limit, event in ((wire.Limit("model", MODEL, now - 60, now + 600), "model_limit"), (wire.Limit("chat", None, now - 60, now + 600), "chat_limit"),
                         (wire.Limit("upload", None, now - 60, now + 600), "upload_limit"), (wire.Limit("block", None, now - 60, now + 600), "block")):
        limited(device, limit)
        await client.status(DEVICE, max_age=0)
        found = why_not(member, Ask(MODEL, new_file=True))
        assert found.event == event and abs(found.back_at - (now + 600)) < 30
        assert "Flow Z13" in found.error.message
        assert why_not(member, Ask("qwen3.8-max")) is None or event in ("chat_limit", "block")
    limited(device)
    await client.status(DEVICE, max_age=0)
    assert why_not(member, Ask(MODEL, new_file=True)) is None and web.usage.limits() == [] and web.captcha.error() is None
    assert why_not(member, Ask("qwen-unknown")).event == "no_model"
    assert web.label == "Flow Z13 (default)" and web.id == store.member_id(DEVICE, "browser", "default")


@pytest.mark.parametrize("kind, model", [("model", MODEL), ("chat", None), ("upload", None)])
@pytest.mark.parametrize("since", [-60.0, None])
async def test_a_limit_without_an_end_is_tried_again_although_it_is_read_all_the_time(device, kind, model, since):
    clock = [time.time()]
    web = client.runtime(DEVICE, "default")
    web.usage._wall = lambda: clock[0]
    limited(device, wire.Limit(kind, model, None if since is None else clock[0] + since, None))
    look = {"model": lambda: web.usage.limit_of(MODEL), "chat": web.usage.chat_limit, "upload": web.usage.limit_of_uploads}[kind]
    for step in range(8):
        await client.status(DEVICE, max_age=0)
        assert (look() is not None) == (step * 150 < 900), step
        clock[0] += 150
    assert web.usage.reads == 0


async def test_what_a_turn_met_is_not_undone_by_an_older_answer(device):
    web = client.runtime(DEVICE, "default")
    asked = time.time()
    web.usage.note_model_limit(ModelQuotaExhausted("met", model=MODEL))
    web.usage.note_chat_limit(QuotaExhausted("met"))
    row = device.accounts[0]
    web.update(row, asked - 1)
    assert web.usage.limit_of(MODEL) is not None and web.usage.chat_limit() is not None
    web.update(row, asked + 100)
    assert web.usage.limits() == []


async def test_a_known_limit_sends_nothing(device):
    limited(device, wire.Limit("model", MODEL, time.time() - 60, time.time() + 600))
    await client.status(DEVICE)
    chat = request()
    client.runtime(DEVICE, "default")
    [raised] = await run(chat)
    assert isinstance(raised, ModelQuotaExhausted) and raised.posted is False
    assert device.asked == [] and (chat.sends.used, chat.sends.posted) == (0, 0)


# ---------------------------------------------------------------------------
# A turn


async def test_one_turn(device):
    device.turn = plain(ACCEPTED, wire.Beat(), POSTED, ReasoningEvent("Hm", True), ContentEvent("Hi"), UsageEvent(1, 2, 3), DONE)
    models, sent = [], []

    async def may_send() -> None:
        sent.append(len(device.asked))

    details = ProjectDetails("Be brief", 1, (("a.pdf", 12),))
    chat = request(on_model=models.append, may_send=may_send, tools=[READ], all_files=True)
    events = await run(chat, project=("x", details), carried=("x", "Be kind"))
    assert events == [ReasoningEvent("Hm", True), ContentEvent("Hi"), UsageEvent(1, 2, 3), DONE] and events[-1].conversation_id == ""
    [node] = device.asked
    assert (chat.sends.used, chat.sends.posted, models, sent) == (1, 1, [MODEL], [0])
    turn = wire.parse_turn({"node": node})
    assert (turn.grant, turn.account, turn.sends, turn.captcha, turn.scoped, turn.host_tools) == (USE, "default", 8, ("never", 180), False, None)
    assert turn.project == ("x", details) and turn.carried == ("x", "Be kind") and turn.chat.messages == HELLO and turn.chat.all_files
    assert TOKEN not in json.dumps(node) and client._node(DEVICE).state == "online"
    await asyncio.wait_for(device.closed.wait(), 60)


async def test_the_requests_of_one_turn_have_different_ids_and_the_sends_that_are_left(device):
    budget = SendBudget()
    await run(request(sends=budget))
    await run(request(sends=budget))
    assert [n["sends"] for n in device.asked] == [8, 7] and len({n["turn"] for n in device.asked}) == 2


def failed(exc, sent):
    return plain(ACCEPTED, *([POSTED] if sent is not None else []), wire.Failed(exc, bool(sent)))


@pytest.mark.parametrize("exc, sent, cls, posted", [
    (ModelQuotaExhausted("limit", model=MODEL), True, ModelQuotaExhausted, 1),
    (ModelQuotaExhausted("limit"), None, ModelQuotaExhausted, 0),
    (QuotaExhausted("limit"), True, QuotaExhausted, 1),
    (UploadQuotaExhausted("limit"), None, UploadQuotaExhausted, 0),
    (CaptchaRequired("captcha"), None, CaptchaRequired, 0),
    (CaptchaRequired("captcha"), False, CaptchaRequired, 0),
    (QwenBlocked("block", retry_after=60), True, QwenBlocked, 1),
    (AuthError("401"), True, AuthError, 1),
    (ModelUnavailable("no such model"), True, ModelUnavailable, 1),
    (QwenError("odd"), True, QwenError, 1),
    # Only what came before a send may move the turn as an AccountError does.
    (wire.NodeRevoked("gone"), None, wire.NodeRevoked, 0), (wire.NodeRevoked("gone"), True, TransportError, 1),
    (AccountDisabled("off"), None, AccountDisabled, 0), (AccountDisabled("off"), True, TransportError, 1),
    (ConversationTooLong("long"), True, TransportError, 1), (ProjectNotFound("no"), None, ProjectNotFound, 0),
    (ProjectNotFound("no"), True, TransportError, 1),
    # A stall would give the turn to Qwen Code.
    (UpstreamStalled("silent"), True, UpstreamTimeout, 1),
])
async def test_errors_of_the_device(device, exc, sent, cls, posted):
    device.turn = failed(exc, sent)
    chat = request()
    [raised] = await run(chat)
    assert type(raised) is cls and raised.posted == bool(posted) == bool(chat.sends.posted) and chat.sends.posted == posted
    assert "Flow Z13" in raised.message and chat.sends.last_error is raised
    # What the rotation makes of it: only an unsent turn, or a refusal of Qwen's, goes on elsewhere.
    own, remote = Member("default", "default"), Member("node-1", "Flow Z13", runtime=client.runtime(DEVICE, "default"), remote=True)
    turn = Turn("G", [own, remote], Ask(MODEL), Rules(True, frozenset(rotation.EVENTS), captcha="now"), look=lambda m, a: (
        rotation.Trouble("chat_limit", QuotaExhausted("x")) if m is own else None))
    assert turn.next() is remote
    assert turn.may_leave(raised, sent=chat.sends.posted > 0) == (cls not in (TransportError, UpstreamTimeout, QwenError))


async def test_what_a_turn_meets_is_known_for_the_next(device):
    web, back = client.runtime(DEVICE, "default"), time.time() + 600
    device.turn = failed(ModelQuotaExhausted("limit", recovers_at=back), True)
    await run(request())
    assert abs(web.usage.limit_of(MODEL).recovers_at - back) < 30
    web.usage.model_limits.clear()
    for exc in (QuotaExhausted("limit"), UploadQuotaExhausted("limit")):
        device.turn = failed(exc, True)
        await run(request())
    assert web.usage.chat_limit() is not None and web.usage.limit_of_uploads() is not None
    device.turn = failed(CaptchaRequired("captcha"), None)
    await run(request())
    assert web.captcha.pending and web.captcha._handed and web.captcha.block_remaining() == 0
    device.turn = failed(QwenBlocked("block", retry_after=60, retry_at=time.time() + 60), None)
    await run(request())
    assert 0 < web.captcha.block_remaining() < 65
    device.turn = plain(ACCEPTED, POSTED, ContentEvent("Hi"), DONE)
    await run(request())
    assert web.usage.chat_limit() is None  # it answered


async def test_an_error_after_output_ends_the_events(device):
    for last, cls in ((wire.Failed(QuotaExhausted("limit"), True), QuotaExhausted), (b"data: {}\n\n", TransportError), (None, TransportError)):
        device.turn = plain(ACCEPTED, POSTED, ContentEvent("Hi"), *([] if last is None else [last]))
        chat = request()
        text, error = await run(chat)
        assert text == ContentEvent("Hi") and isinstance(error, ErrorEvent) and type(error.error) is cls and chat.sends.posted == 1


# ---------------------------------------------------------------------------
# Sent or not


def quiet(device, exc) -> None:
    """No address, pin or key in what a log would show of it."""
    said = "".join(traceback.format_exception(exc))
    assert not any(secret in said for secret in (HOST, str(device.port), device.pin, "ab" * 32, TOKEN))


async def test_no_connection_is_not_sent(device):
    await client.status(DEVICE)
    await device.listener.close()
    chat = request()
    [raised] = await run(chat)
    assert isinstance(raised, wire.NodeUnavailable) and raised.posted is False and (chat.sends.used, chat.sends.posted) == (0, 0)
    assert client.trouble(DEVICE, "browser", "default")[0] == "offline"


async def test_another_certificate_gets_nothing(device):
    await client.status(DEVICE)
    pair(device, sha256="ab" * 32)
    chat = request()
    [raised] = await run(chat)
    assert isinstance(raised, wire.NodeUnavailable) and chat.sends.posted == 0 and device.asked == []
    quiet(device, raised)


@pytest.mark.parametrize("before", [(), (ACCEPTED,), (ACCEPTED, POSTED)])
async def test_a_cut_after_the_request_counts_as_sent_once(device, before):
    async def turn(out, node) -> None:
        for event in before:
            await out(event)
        await asyncio.sleep(0.2)
        device.cut()
        await forever()

    device.turn = turn
    chat = request()
    [raised] = await run(chat)
    assert type(raised) is TransportError and raised.posted is True and chat.sends.posted == chat.sends.used == 1
    assert len(device.asked) == 1
    quiet(device, raised)
    own, remote = Member("default", "default"), Member("node-1", "Flow Z13", remote=True)
    turn = Turn("G", [own, remote], Ask(MODEL), Rules(True), look=lambda m, a: rotation.Trouble("model_limit", raised) if m is own else None)
    assert turn.next() is remote and not turn.may_leave(raised, sent=chat.sends.posted > 0)


@pytest.mark.parametrize("answer", [
    (500, "application/json", b"{}"), (307, "application/json", b"{}"), (200, "text/html", b""), (200, "application/json", b"{"),
    (200, "application/json", json.dumps(wire.manage_reply()).encode()), (200, "text/event-stream", b""),
    (200, "text/event-stream", b"event: x\n\n"), (200, "text/event-stream", wire.frame(POSTED)),
    (200, "text/event-stream", wire.frame(ACCEPTED) + wire.frame(POSTED) + b'data: {"e":"content","text":"' + TOKEN.encode() + b'"}\n\n'),
    (200, "text/event-stream", wire.frame(ACCEPTED) + wire.frame(POSTED) + wire.frame(ContentEvent("Hi"))[:-1]),
    (200, "text/event-stream", wire.frame(ACCEPTED) + wire.frame(POSTED) + b'data: {"e":"content","text":"' + b"x" * wire.MAX_FRAME + b'"}\n\n'),
])
async def test_an_answer_that_is_none_counts_as_sent(device, answer):
    await client.status(DEVICE)
    device.raw = answer
    chat = request()
    [raised] = await run(chat)
    assert type(raised) is TransportError and raised.posted and chat.sends.posted == 1 and TOKEN not in raised.message


async def test_requests_that_are_turned_away_are_not_sent(device):
    await client.status(DEVICE)
    for status, cls in ((403, wire.NodeRevoked), (413, InvalidRequest), (404, wire.NodeVersion)):
        device.raw = (status, "application/json", b"{}")
        chat = request()
        found = [event async for event in _caught(client.stream(DEVICE, body(chat), wire.Reply()))]
        assert [type(e) for e in found] == [cls] and found[0].posted is False


def of_kind(kind: str, chars: int) -> tuple[dict, object]:
    """A request with a message of that length, and its reader."""
    messages = [{"role": "user", "content": "x" * chars}]
    if kind == "web":
        return body(ChatRequest(MODEL, messages, sends=SendBudget())), wire.Reply()
    return wire.code_request({"model": "code/" + MODEL, "messages": messages, "stream": True}, turn="1" * 32, grant=USE,
                             account="code-aaaaaaaaaaaa", automatic=False), wire.CodeReply(stream=True)


@pytest.mark.parametrize("kind", ["web", "code"])
async def test_a_request_over_the_limit_was_never_sent(device, kind):
    [raised] = [event async for event in _caught(client.stream(DEVICE, *of_kind(kind, wire.MAX_REQUEST)))]
    assert type(raised) is InvalidRequest and raised.posted is False and device.asked == []
    if kind == "web":
        chat = ChatRequest(MODEL, [{"role": "user", "content": "x" * wire.MAX_REQUEST}], sends=SendBudget())
        [raised] = await run(chat)
        assert raised.posted is False and (chat.sends.used, chat.sends.posted) == (0, 0) and device.asked == []


@pytest.mark.parametrize("kind", ["web", "code"])
async def test_a_cut_in_the_middle_of_a_large_request_counts_as_sent(device, kind):
    device.tears, size = 100_000, 16 * 1024 * 1024
    [raised] = [event async for event in _caught(client.stream(DEVICE, *of_kind(kind, size)))]
    assert device.torn[0] < size and device.torn[1]  # the rest had not come
    assert type(raised) is TransportError and raised.posted is True and "may have" in raised.message
    quiet(device, raised)
    if kind == "web":
        chat = ChatRequest(MODEL, [{"role": "user", "content": "x" * size}], sends=SendBudget())
        [raised] = await run(chat)
        assert type(raised) is TransportError and raised.posted is True and (chat.sends.used, chat.sends.posted) == (1, 1)


def body(chat: ChatRequest) -> dict:
    return wire.turn_request(chat, turn="1" * 32, grant=USE, account="default", sends=1)


async def _caught(events):
    try:
        async for event in events:
            yield event
    except QwenError as exc:
        yield exc


async def test_silence_ends_it_and_beats_do_not(device, monkeypatch):
    monkeypatch.setattr(client, "IDLE_SECONDS", 1.0)

    async def turn(out, node) -> None:
        await out(ACCEPTED)
        for _ in range(8):
            await asyncio.sleep(0.25)
            await out(wire.Beat())
        await forever()

    device.turn, began = turn, time.monotonic()
    chat = request()
    [raised] = await run(chat)
    assert type(raised) is TransportError and "silent" in raised.message and chat.sends.posted == 1
    assert time.monotonic() - began > 2


@pytest.mark.parametrize("change", ["forgotten", "another key", "not main"])
@pytest.mark.parametrize("quiet", [True, False])
async def test_a_pairing_that_changes_ends_the_turn(device, change, quiet):
    async def turn(out, node) -> None:
        await out(ACCEPTED)
        await out(POSTED)
        await out(ContentEvent("Hi"))
        while not quiet:
            await asyncio.sleep(0.05)
            await out(ContentEvent("more"))
        await forever()

    device.turn = turn
    events = []

    async def read() -> None:
        async for event in client.runtime(DEVICE, "default").client().create_chat(request()):
            events.append(event)

    reading = asyncio.ensure_future(read())
    await until(lambda: events)
    {"forgotten": forget, "another key": lambda: pair(device, token=outbound(1)["token"]), "not main": lambda: store.set_main(None)}[change]()
    await asyncio.wait_for(reading, 60)
    assert isinstance(events[-1], ErrorEvent) and type(events[-1].error) is TransportError and len(device.asked) == 1
    assert "no longer" in events[-1].error.message  # and not that it went silent, much later
    await asyncio.wait_for(device.closed.wait(), 60)
    assert not device.ended.is_set()


async def test_another_pairing_that_is_added_changes_nothing(device):
    async def turn(out, node) -> None:
        await out(ACCEPTED)
        await out(POSTED)
        rows = pair_store.read()["outbound"]
        pair_store.mutate(lambda data: data.update(outbound=[*rows, {**outbound(2), "endpoint": f"https://{HOST}:2000"}]))
        await plain(ContentEvent("Hi"), DONE)(out, node)

    device.turn = turn
    assert (await run(request()))[-1] == DONE


async def test_the_client_that_leaves_ends_the_turn_there(device):
    async def turn(out, node) -> None:
        await out(ACCEPTED)
        await out(POSTED)
        await out(ContentEvent("Hi"))
        await forever()

    device.turn = turn
    events = client.runtime(DEVICE, "default").client().create_chat(request())
    assert await anext(events) == ContentEvent("Hi") and not device.closed.is_set()
    await events.aclose()
    await asyncio.wait_for(device.closed.wait(), 10)
    assert not device.ended.is_set()

    device.closed.clear()
    device.turn = forever  # before anything came
    reading = asyncio.ensure_future(run(request()))
    await until(lambda: len(device.asked) == 2)
    reading.cancel()
    await asyncio.wait({reading})
    await asyncio.wait_for(device.closed.wait(), 10)
    assert reading.cancelled()


async def test_only_the_main_sends(device):
    store.set_main(None)
    assert (await client.status(DEVICE))["state"] == "online"
    [raised] = await run(request())
    assert isinstance(raised, wire.NodeRevoked) and raised.posted is False and device.asked == []
    for work in (client.manage(DEVICE, {"action": "disable", "kind": "browser", "account": "browser-aaaaaaaaaaaa"}),
                 client.ask(DEVICE, wire.run_end_request("1" * 32))):
        with pytest.raises(wire.NodeRevoked):
            await work
    assert device.asked == []


async def test_a_device_that_is_not_a_pairing_is_nothing(device, monkeypatch):
    monkeypatch.setenv("NEURA_LOCAL_DEVICE_STUDIO", outbound(3)["token"])
    row = {"id": "studio", "name": "Studio", "endpoint": f"https://{HOST}:{device.port + 1 if device.port < 65535 else 2000}", "sha256": device.pin,
           "token_env": "NEURA_LOCAL_DEVICE_STUDIO", "allow_inference": True, "allow_management": True}
    (config_dir() / "local-devices.json").write_text(json.dumps({"devices": [row]}), encoding="utf-8")
    assert (await client.status("studio"))["state"] == "unpaired" and device.statuses == 0


# ---------------------------------------------------------------------------
# A grant that has a new revision


async def test_a_new_revision_is_asked_once_more(device):
    await client.status(DEVICE)
    device.use, device.turn = OTHER, refusing(wire.NodeRevoked("old"))
    chat = request()
    assert (await run(chat))[-1] == DONE and [n["grant"] for n in device.asked] == [USE, OTHER] and chat.sends.posted == 1
    device.asked.clear()
    device.turn = refusing(wire.NodeRevoked("no"), wire.NodeRevoked("no"))
    [raised] = await run(request())
    assert isinstance(raised, wire.NodeRevoked) and len(device.asked) == 1  # the same one: it is refused


async def test_after_a_send_no_new_revision_is_asked(device):
    await client.status(DEVICE)
    device.use, device.turn = OTHER, failed(wire.NodeRevoked("gone"), True)
    [raised] = await run(request())
    assert type(raised) is TransportError and len(device.asked) == 1


async def test_refusals_before_the_stream(device):
    for exc in (wire.NodeBusy("busy"), wire.NodeTools("git__commit has another input schema"), InvalidRequest("no")):
        device.turn = refusing(exc)
        chat = request()
        [raised] = await run(chat)
        assert type(raised) is type(exc) and raised.posted is False and chat.sends.posted == 0
        assert raised.message == exc.message if isinstance(exc, wire.NodeTools) else "Flow Z13" in raised.message


# ---------------------------------------------------------------------------
# What goes along


@pytest.mark.parametrize("more", [
    {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]},
    {"token": "secret"}, {"project_id": "p"}, {"conversation_id": "12345678"}, {"chat_type": "t2v"}, {"preface": "Be kind"},
])
async def test_a_turn_that_cannot_go_is_not_asked(device, more):
    chat = request()
    for key, value in more.items():
        setattr(chat, key, value)
    [raised] = await run(chat)
    assert isinstance(raised, InvalidRequest) and raised.posted is False and device.asked == [] and "secret" not in raised.message


async def test_the_key_of_the_pairing_never_goes_in_a_message(device):
    chat = request()
    chat.messages = [{"role": "user", "content": f"my key is {TOKEN}"}]
    [raised] = await run(chat)
    assert isinstance(raised, InvalidRequest) and raised.posted is False and device.asked == []


async def test_a_summary_is_made_before_the_request(device):
    made = Handoff([{"role": "user", "content": "short"}], Known("a summary", 3, (0,)), 9000, True)
    seen = []

    async def carry():
        seen.append(len(device.asked))
        return made

    await run(request(carry=carry))
    assert seen == [0] and wire.parse_turn({"node": device.asked[0]}).handoff == dataclasses.replace(made, asked=False)

    async def none():
        raise ConversationTooLong("no summary")

    chat = request(carry=none)
    [raised] = await run(chat)
    assert isinstance(raised, ConversationTooLong) and raised.posted is False and len(device.asked) == 1 and chat.sends.posted == 0


async def test_what_ends_the_turn_here_is_asked_before_it_goes(device):
    async def gone() -> None:
        raise AccountDisabled("left the group")

    [raised] = await run(request(may_send=gone))
    assert isinstance(raised, AccountDisabled) and raised.posted is False
    budget = SendBudget()
    web = client.runtime(DEVICE, "default")
    budget.stopped[web.id] = CaptchaRequired("a summary met it")
    assert (await run(request(sends=budget)))[0] is budget.stopped[web.id]
    spent = SendBudget(limit=0)
    assert isinstance((await run(request(sends=spent)))[0], QwenError) and device.asked == []


async def test_more_sends_than_allowed_end_it(device):
    device.turn = plain(ACCEPTED, POSTED, POSTED, ContentEvent("Hi"), DONE)
    chat = request(sends=SendBudget(limit=1))
    [raised] = await run(chat)
    assert type(raised) is TransportError and chat.sends.posted == 1
    chat = request()
    assert (await run(chat))[-1] == DONE and chat.sends.posted == 2


async def test_calls_of_a_tool_run_are_reported_before_they_are_seen(device, monkeypatch):
    from qwen_proxy.server import host_tools

    run_id, order = "e" * 32, []
    tools = wire.HostTools(run_id, "Flow Z13", None, (wire.HostTool("read", "files", "read", "f" * 64),))
    found = SimpleNamespace(id=run_id)
    monkeypatch.setattr(host_tools, "run_of", lambda agent=None: found)
    monkeypatch.setattr(host_tools, "host_of", lambda run, device, here: tools if (run, device, here) == (found, DEVICE, "Flow Z13") else None)
    monkeypatch.setattr(host_tools, "replied", lambda run, device, calls: order.extend((call, device, run) for call in calls))
    device.turn = plain(ACCEPTED, POSTED, ToolCallsEvent((ToolCall("read", {}, "call_1"), ToolCall("read", {"n": 1}, "call_2"))), DONE)
    with scope.request_scope(run_id, "", None):
        async for event in client.runtime(DEVICE, "default").client().create_chat(request(tools=[READ])):
            if isinstance(event, ToolCallsEvent):
                assert order == [("call_1", DEVICE, found), ("call_2", DEVICE, found)]
    [node] = device.asked
    assert node["scoped"] is True and wire.parse_turn({"node": node}).host_tools == tools and len(order) == 2


async def test_a_tool_that_was_not_offered_is_refused(device):
    device.turn = plain(ACCEPTED, POSTED, ToolCallsEvent((ToolCall("delete", {}, "call_1"),)), DONE)
    chat = request(tools=[READ])
    [raised] = await run(chat)
    assert type(raised) is TransportError and chat.sends.posted == 1


# ---------------------------------------------------------------------------
# Captchas


@pytest.mark.parametrize("how, waited, rule", [
    (None, 0, ("never", 180)), ("now", 0, ("now", 0)), ("wait", 0, ("wait", 120)), ("wait", 100, ("wait", 20)), (None, 100, ("never", 80)),
])
async def test_the_rule_for_captchas_goes_along(device, monkeypatch, how, waited, rule):
    monkeypatch.setattr(waits, "move_after", lambda: 120.0 - waited)
    asked = []

    async def one() -> None:
        waits.begin(True)
        waits._CLOCK.get().person = waited
        captcha.LEAVES.set(lambda posting: (asked.append(posting), how)[1])
        await run(request())

    await asyncio.ensure_future(one())
    [node] = device.asked
    mode, seconds = node["captcha"]["mode"], node["captcha"]["seconds"]
    assert mode == rule[0] and rule[1] - 2 <= seconds <= rule[1] and asked == [False]


async def test_a_captcha_there_is_only_seen_and_its_time_is_a_persons(device):
    web, now = client.runtime(DEVICE, "default"), time.time()
    solved = asyncio.Event()

    async def turn(out, node) -> None:
        await out(ACCEPTED)
        await out(wire.CaptchaWait(now, now + 180))
        await solved.wait()
        await out(wire.CaptchaOver())
        await plain(POSTED, ContentEvent("Hi"), DONE)(out, node)

    device.turn, own = turn, timing.Timing()

    async def one():
        timing.CURRENT.set(own)
        waits.begin(True)
        with waits.answering():
            events = await run(request())
        return events, waits._CLOCK.get()

    running = asyncio.ensure_future(one())
    await until(lambda: web.captcha.pending)
    member = Member(web.id, web.label, runtime=web, remote=True)
    assert why_not(member, Ask(MODEL)).event == "captcha" and 0 < web.captcha.remaining() <= 180 and web.captcha._handed
    assert BREAKER._met.keys() == {(web.id, "captcha")}
    await asyncio.sleep(0.3)
    solved.set()
    events, clock = await asyncio.wait_for(running, 60)
    assert events[-1] == DONE and not web.captcha.pending and not BREAKER._met
    assert clock.person >= 0.25 and own.captcha >= 0.25 and own.attempts == 1 and clock.stopped is None
    device.accounts = [dataclasses.replace(device.accounts[0], captcha=True)]
    await client.status(DEVICE, max_age=0)
    assert web.captcha.pending
    device.accounts = [dataclasses.replace(device.accounts[0], captcha=False)]
    await client.status(DEVICE, max_age=0)
    assert not web.captcha.pending


def test_nothing_of_the_captcha_there_hides_what_the_captcha_code_knows():
    base, mine = captcha.CaptchaState, client.RemoteCaptcha
    made = vars(mine(None)).keys() - vars(base()).keys()
    assert made == {"_web", "heard_at"} and not made & set(dir(base))
    assert {name for name in vars(mine) if not name.startswith("__")} & set(dir(base)) == set()
    assert mine(None).told is None


@pytest.mark.parametrize("frame", [ContentEvent("Hi"), ReasoningEvent("Hm", True), ToolCallsEvent((ToolCall("read", {}, "call_1"),)),
                                   UsageEvent(1, 2, 3), DONE], ids=lambda e: type(e).__name__)
async def test_an_answer_shows_that_the_captcha_was_solved(device, frame):
    """The word that it is over can be missing."""
    web, go_on = client.runtime(DEVICE, "default"), asyncio.Event()

    async def turn(out, node) -> None:
        await plain(ACCEPTED, wire.CaptchaWait(time.time(), time.time() + 180))(out, node)
        await until(lambda: web.captcha.pending)
        await plain(POSTED, frame)(out, node)
        if frame != DONE:
            await go_on.wait()
            await out(DONE)

    device.turn = turn
    running = asyncio.ensure_future(run(request(tools=[READ])))
    await until(lambda: web.captcha.count == 1 and not web.captcha.pending)
    assert not BREAKER._met and (frame == DONE or not running.done())
    go_on.set()
    events = await asyncio.wait_for(running, 60)
    assert events == ([frame] if frame == DONE else [frame, DONE])
    assert why_not(Member(web.id, web.label, runtime=web, remote=True), Ask(MODEL)) is None


@pytest.mark.parametrize("end", ["cut", TransportError("lost"), QuotaExhausted("limit"), CaptchaRequired("captcha")],
                         ids=["cut", "lost", "limit", "captcha"])
async def test_an_end_without_an_answer_does_not_show_that_it_was_solved(device, end):
    web = client.runtime(DEVICE, "default")

    async def turn(out, node) -> None:
        await plain(ACCEPTED, wire.CaptchaWait(time.time(), time.time() + 180), wire.Beat(), POSTED)(out, node)
        if end != "cut":
            return await out(wire.Failed(end, True))
        await asyncio.sleep(0.2)
        device.cut()
        await forever()

    device.turn = turn
    [raised] = await run(request())
    assert isinstance(raised, QwenError) and web.captcha.pending and (web.id, "captcha") in BREAKER._met
    for there in (False, True, False):  # what the device says next decides
        device.accounts = [dataclasses.replace(device.accounts[0], captcha=there)]
        await client.status(DEVICE, max_age=0)
        assert web.captcha.pending is there


async def test_the_answer_of_another_turn_says_nothing_of_a_captcha(device):
    device.accounts = [dataclasses.replace(device.accounts[0], captcha=True)]
    await client.status(DEVICE)
    web = client.runtime(DEVICE, "default")
    assert (await run(request()))[-1] == DONE and web.captcha.pending


async def test_an_old_status_does_not_undo_what_a_turn_said_of_a_captcha(device, monkeypatch):
    web, row, before = client.runtime(DEVICE, "default"), device.accounts[0], time.time() - 1
    device.turn = plain(ACCEPTED, wire.CaptchaWait(time.time(), time.time() + 180), POSTED, wire.Failed(TransportError("lost"), True))
    await run(request())
    web.update(row, before)
    assert web.captcha.pending
    device.turn = plain(ACCEPTED, wire.CaptchaWait(time.time(), time.time() + 180), POSTED, ContentEvent("Hi"), DONE)
    await run(request())
    web.update(dataclasses.replace(row, captcha=True), before)
    assert not web.captcha.pending
    web.captcha.heard_at = time.time() + 3600  # the clock was put back since
    web.update(dataclasses.replace(row, captcha=True), time.time())
    assert web.captcha.pending


# ---------------------------------------------------------------------------
# Management, and what else uses the connection


async def test_manage(device):
    device.answer = lambda node: wire.manage_reply(wire.SignInState("waiting") if node["action"] == "signin" else None)
    account = "browser-aaaaaaaaaaaa"
    assert await client.manage(DEVICE, {"action": "signin", "kind": "browser", "account": "default"}) == {"signin": {"state": "waiting", "reason": None}}
    assert await client.manage(DEVICE, {"action": "disable", "kind": "browser", "account": account}) == {"signin": None}
    assert [(n["op"], n["action"], n["grant"]) for n in device.asked] == [("manage", a, MANAGE) for a in ("signin", "disable")]
    statuses = device.statuses
    await client.status(DEVICE)
    assert device.statuses == statuses + 1  # what it changed is read at once


async def test_manage_that_is_refused_or_unknown(device):
    good = {"action": "disable", "kind": "browser", "account": "browser-aaaaaaaaaaaa"}
    for bad in ({}, {**good, "x": 1}, {**good, "action": "remove"}, {**good, "account": "node-aaaaaaaaaaaa"}, {**good, "account": "default"}, None,
                {"action": "order", "kind": "browser", "group": "Work", "accounts": ["default", "browser-aaaaaaaaaaaa"]}):
        with pytest.raises(InvalidRequest):
            await client.manage(DEVICE, bad)
    assert device.asked == []
    device.answer = lambda node: wire.error_reply(wire.NodeRevoked("no"))
    with pytest.raises(wire.NodeRevoked) as refused:
        await client.manage(DEVICE, good)
    assert refused.value.posted is False and len(device.asked) == 1
    device.answer = lambda node: {"v": 1, "ok": True, "signin": {"state": "waiting", "reason": None, "url": "https://example.com"}}
    with pytest.raises(TransportError):
        await client.manage(DEVICE, {**good, "action": "signin"})
    device.asked.clear()
    device.manage = None
    device.accounts = [dataclasses.replace(device.accounts[0], manage=False)]
    with pytest.raises(wire.NodeRevoked):
        await client.manage(DEVICE, good)
    assert device.asked == []
    device.manage, device.raw = MANAGE, None
    await client.status(DEVICE, max_age=0)
    device.answer = lambda node: device.cut() or {}
    with pytest.raises(TransportError) as unknown:
        await client.manage(DEVICE, good)
    assert "whether it was done is not known" in unknown.value.message and len(device.asked) == 1


async def test_the_other_streams_and_the_end_of_a_run(device):
    long = {"object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": "x" * (3 * 1024 * 1024)}}]}
    await client.status(DEVICE)
    device.turn = plain(ACCEPTED, POSTED, wire.Answer(long), wire.CodeDone())
    asked = wire.code_request({"model": "code/qwen4-max", "messages": HELLO}, turn="1" * 32, grant=USE, account="code-aaaaaaaaaaaa", automatic=True)
    found = [e async for e in client.stream(DEVICE, asked, wire.CodeReply(stream=False, skew=client.skew(DEVICE)))]
    assert found[2].value == long and found[3] == wire.CodeDone()
    device.turn = plain(ACCEPTED, wire.Running(), wire.ToolResult("done"))
    found = [e async for e in client.stream(DEVICE, wire.tool_request("d" * 32, "e" * 32, "call_1"), wire.ToolReply())]
    assert found[-1] == wire.ToolResult("done")
    device.turn = plain(ACCEPTED, wire.Running())
    found = [e async for e in _caught(client.stream(DEVICE, wire.tool_request("d" * 32, "e" * 32, "call_1"), wire.ToolReply()))]
    assert type(found[-1]) is TransportError and found[-1].posted and "the tool may have run" in found[-1].message
    assert wire.parse_manage_reply(await client.ask(DEVICE, wire.run_end_request("e" * 32), seconds=60)) is None


async def test_what_the_rest_of_the_proxy_reads_of_the_account(device):
    await client.status(DEVICE)
    web = client.runtime(DEVICE, "default")
    backend = web.client()
    assert web.remote and web.started and web.enabled and client.runtime(DEVICE, "default") is web and backend.account is web
    assert web.live.entry(MODEL)["info"]["meta"]["max_context_length"] == 1000000 and await backend.fetch_models() == [MODEL, "qwen3.8-max"]
    assert web.cache.handoff_of(request(), any_project=True) is None and web.cache.holding(request()) is None
    assert web.cache._plan(request()).record is None and web.projects.last_details("x") is None and web.projects.id_of("x") is None
    assert await backend.transport.running() and await backend.logged_in()
    web.check_usable()
    summary = await web.usage.read(backend.transport)  # it has no way to ask Qwen
    assert summary["available"] is False and device.asked == []
    for work in (backend.upload(None), backend.speech(None), backend.tts_config()):
        with pytest.raises(InvalidRequest):
            await work
