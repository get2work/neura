"""Qwen Code turns of a main over its own accounts and one of a paired device (server/code_moving.py, nodes/client_code.py): create_app
over test_code_moving's world. "code three" is the device's account, and server/node_code.py runs its turns. What is fake is what lies
between: ``Device`` stands for the connection (nodes.client.stream) and for the device's server (server/node_peer.py), and answers for
its status. Each frame goes through ``wire`` in both directions. The tests with ``paired`` have the real connection and server instead.
Not here: two computers, api.qwen.ai."""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import json
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace

import pytest

from account_fakes import CODE_A, CODE_B, ID_A, ID_B
from code_fakes import TOOL_EVENTS, json_of, sse_bytes, stream_of
from node_hostile import BEGUN, MINE, TOOL as TOOL_NAME, Evil, Mac, agent_run, answer, call
from qwen_proxy import accounts
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.accounts import Group
from qwen_proxy.code.backend import CodeQuotaExhausted
from qwen_proxy.contracts import ContentEvent, DoneEvent
from qwen_proxy.errors import ProjectError, QwenError, TransportError, UpstreamStalled
from qwen_proxy.local import devices, pair_network, pair_store
from qwen_proxy.nodes import client, client_code, store, wire
from qwen_proxy.providers import scope
from qwen_proxy.server import code_moving, host_tools, moving, node_code, node_peer
from test_code_empty import ROLE, chunk, drive, empty_raw, wait_for
from test_code_moving import (  # noqa: F401 (fixture: codes)
    BUSY, CODE_C, asked, by_code, chunks, codes, error, group, left, out, runtime, said, says, slow,
)
from test_code_router import held_open
from test_file_parts import fresh  # noqa: F401 (autouse)
from test_integration_chat import qwen_sse
from test_model_limit import captured, soon_ms
from test_moving import BOTH, HI, ID_C, WORK, ask, chat_limit, row, talk, use, world  # noqa: F401 (fixture)
from test_neura_pair_store import BIND
from test_nodes_default_code import ME, OTHER, posts, qwen  # noqa: F401 (fixture)
from test_nodes_store import PAIR, PLAIN, TOKEN, give

DEVICE = "d-" + "1" * 32
REMOTE = store.member_id(DEVICE, "code", CODE_C)
MODES = pytest.mark.parametrize("model", ["code/qwen4-max", "qwen4-max"], ids=["code", "prefer"])
UNKNOWN = "may have the turn already"
STREAM, ANSWER = client.stream, client._Node._answer
DONE = b"data: [DONE]\n\n"


class Call:
    """node_peer.Call as far as node_code uses it."""

    preface = None

    def __init__(self, device: Device, turn: wire.CodeTurn) -> None:
        self.device = device
        self.found = SimpleNamespace(id=turn.account, kind="code")
        self.peer = SimpleNamespace(pair="d-" + "2" * 32, name="Mac")
        self.posted = 0
        self.frames: asyncio.Queue = asyncio.Queue()

    async def still(self) -> None:
        if self.device.revoked:
            raise wire.NodeRevoked("the account is not granted to this device")

    async def send(self, event) -> None:
        if self.device.cut == type(event).__name__:
            await self.frames.put(None)
            await asyncio.sleep(3600)
        self.posted += isinstance(event, wire.Posted)
        await self.frames.put(wire.frame(event))


class Device:
    """``refuses``: what it says instead of a stream. ``cut``: the connection is lost instead of the first frame of that name, or
    "Accepted". ``turns``: what it was sent."""

    name = "Flow Z13"

    def __init__(self) -> None:
        self.online = True
        self.rev = "e" * 32
        self.revoked = False
        self.refuses: QwenError | None = None
        self.cut: str | None = None
        self.servers: tuple[str, ...] = ()
        self.turns: list[wire.CodeTurn] = []
        self.statuses = 0
        self.running: list[asyncio.Task] = []
        self.open = 0

    def answer(self, node) -> tuple[str, wire.Status | None]:
        self.statuses += 1
        node.name = self.name
        if not self.online:
            return "offline", None
        it = runtime("three")
        rows = [] if self.revoked else [wire.NodeAccount(
            CODE_C, "code", "three", True, False, signed_in=it.route.auth.load() is not None, limits=node_code.limits(it),
            weekly_left_pct=node_code.weekly_left(it))]
        reply = wire.status_reply(self.name, rows, now=time.time(), use=None if self.revoked else self.rev,
                                  tools="f" * 32 if self.servers else None, servers=self.servers)
        return "online" if rows else "not_granted", wire.parse_status(reply, time.time())

    async def stream(self, device, body, reader) -> AsyncIterator[wire.Frame]:
        assert device == DEVICE
        if not self.online:
            exc = wire.NodeUnavailable("Flow Z13 cannot be reached")
            exc.posted = False
            raise exc
        turn = wire.parse(json.loads(wire.pack(body)))
        refuses = self.refuses or (None if turn.grant == self.rev and not self.revoked else wire.NodeRevoked("not granted"))
        if refuses is not None:
            wire.check_reply(wire.error_reply(refuses))
        self.turns.append(turn)
        if self.cut == "Accepted":
            raise TransportError("the connection to Flow Z13 was lost, and Qwen may have the turn already")
        call = Call(self, turn)
        yield reader.read(wire.frame(wire.Accepted())[6:])
        task = asyncio.create_task(self._run(call, turn), context=contextvars.Context())  # another computer
        self.running.append(task)
        self.open += 1
        try:
            while (raw := await call.frames.get()) is not None:
                yield reader.read(raw[6:])
                if reader.finished:
                    return
            reader.end()
        finally:
            self.open -= 1
            task.cancel()
            await asyncio.wait({task})

    async def _run(self, call: Call, turn: wire.CodeTurn) -> None:
        try:
            if turn.scoped:
                with scope.request_scope(turn.host_tools.run if turn.host_tools else "agent", "", None):
                    await node_code.run(call, turn)
            else:
                await node_code.run(call, turn)
        except QwenError as exc:
            await call.frames.put(wire.frame(wire.Failed(exc, sent=call.posted > 0)))


def later() -> None:
    """The last status is old now."""
    client._node(DEVICE).began = None
    for it in client_code._runtimes.values():
        it._asked = -1e9


def main(*webs: str, code: tuple[str, ...] = (CODE_A,), position: int | None = None, off: tuple[str, ...] = ()) -> None:
    """The group on the main: these web accounts and Qwen Code accounts of its own, and the device's."""
    group(Group("office", webs, code, other_projects=True), off=off, third=ID_C)
    RUNTIMES.choose("three")
    store.set_members([{"device": DEVICE, "kind": "code", "account": CODE_C, "group": "office", "position": position}])


@pytest.fixture
async def device(codes, monkeypatch):  # noqa: F811
    it = Device()

    async def answer(node):
        return it.answer(node)

    client.clear(), client_code.clear(), host_tools.clear()
    monkeypatch.setattr(client._Node, "_answer", answer)
    monkeypatch.setattr(client, "stream", it.stream)
    store.set_main("self")
    main(ID_A, ID_B)
    await runtime("three").confirm()
    left(ID_C, 80.0)
    yield it
    client.clear(), client_code.clear(), host_tools.clear()


# -- the order (CODE.md "Order") ---------------------------------------------------------------------------------


@BOTH
@MODES
async def test_the_devices_account_comes_after_the_own_ones(world, codes, device, model, stream):  # noqa: F811
    assert by_code(await ask(world, *talk("q"), stream=stream, model=model), CODE_A) == "OK"
    assert device.turns == [] and asked(codes) == (1, 0, 0)
    codes.one.chat, codes.three.chat = [out()], [says("from Z13")]
    reply = await ask(world, *talk("first", "answer", "second"), stream=stream, model=model)
    assert by_code(reply, REMOTE) == "from Z13" and reply.headers["X-Qwen-Model"] == "qwen4-max"
    assert asked(codes) == (2, 0, 1) and world.a.sent == world.b.sent == []
    assert codes.one.chat_bodies[1]["messages"] == codes.three.chat_bodies[0]["messages"]
    [turn] = device.turns
    assert (turn.account, turn.automatic, turn.body["stream"]) == (CODE_C, model == "qwen4-max", stream)
    [move] = row()["moves"]
    assert (move["from"], move["to"], move["event"], move["route"]) == (CODE_A, REMOTE, "code_quota", "code")
    assert (row()["account"], row()["account_label"], row()["backend"]) == (REMOTE, "Flow Z13 (three)", "code")
    assert row()["tokens"] == {"prompt": 5, "completion": 1} and row()["timing"]["answer_chars"] == len("from Z13")
    # The conversation stays there, and the limit is known.
    codes.three.chat = [says("more")]
    assert by_code(await ask(world, *talk("first", "answer", "second", "from Z13", "third"), stream=stream, model=model), REMOTE) == "more"
    assert asked(codes) == (2, 0, 2) and "moves" not in row()


@BOTH
async def test_prefer_goes_through_all_of_qwen_code_then_the_web_then_the_backup_model_here(world, codes, device, stream):  # noqa: F811
    use(code_mode="prefer", fallback_models="qwen4-max=qwen3.8-max")
    main(ID_A, ID_B, code=(CODE_A, CODE_B))
    codes.one.chat, codes.two.chat, codes.three.chat = [out()], [out()], [out()]
    world.a.replies, world.b.replies = [captured(soon_ms()), qwen_sse("weaker")], [captured(soon_ms())]
    reply = await ask(world, stream=stream)
    assert said(reply) == "weaker" and "X-Qwen-Backend" not in reply.headers
    assert asked(codes) == (1, 1, 1)
    assert world.a.models == ["qwen4-max", "qwen3.8-max"] and world.b.models == ["qwen4-max"]
    assert [m["to"] for m in row()["moves"]] == [CODE_B, REMOTE, ID_B, ID_A]


@BOTH
async def test_fallback_uses_qwen_code_only_while_the_web_is_down(world, codes, device, stream):  # noqa: F811
    use(code_mode="fallback")
    main(ID_A)
    world.a.replies = [qwen_sse("web")]
    assert said(await ask(world, stream=stream)) == "web" and asked(codes) == (0, 0, 0) and device.statuses == 0
    RUNTIMES._web[ID_A].captcha.block(300, "300")
    codes.one.chat, codes.three.chat = [out()], [says("from Z13")]
    assert by_code(await ask(world, *talk("x"), stream=stream), REMOTE) == "from Z13"
    assert asked(codes) == (1, 0, 1) and len(world.a.sent) == 1


@BOTH
@pytest.mark.parametrize("mode", ["explicit", "off"])
async def test_a_plain_turn_goes_to_no_qwen_code_account_in_the_other_modes(world, codes, device, mode, stream):  # noqa: F811
    use(code_mode=mode)
    world.a.replies, world.b.replies = [chat_limit()], [chat_limit()]
    assert (await ask(world, stream=stream)).status_code == 429
    assert asked(codes) == (0, 0, 0) and device.statuses == 0 and device.turns == []


@BOTH
@pytest.mark.parametrize("first_back", ["here", "there"])
async def test_a_code_id_ends_with_the_first_time_back_and_no_web(world, codes, device, first_back, stream):  # noqa: F811
    use(code_mode="prefer", fallback_models="qwen4-max=qwen3.8-max")
    codes.one.chat, codes.three.chat = ([out(400)], [out(7000)]) if first_back == "here" else ([out(7000)], [out(400)])
    for _ in range(2):  # found now, then known
        reply = await ask(world, stream=stream, model="code/qwen4-max")
        assert reply.status_code == 429 and error(reply)["code"] == "insufficient_quota"
        assert 380 <= int(reply.headers["Retry-After"]) <= 401
        assert "code one until" in reply.text and "Flow Z13 (three) until" in reply.text
        assert asked(codes) == (1, 0, 1) and world.a.calls == world.b.calls == []


@BOTH
async def test_an_account_of_the_device_can_be_the_first_or_the_only_one(world, codes, device, stream):  # noqa: F811
    main(ID_A, position=0)
    assert by_code(await ask(world, stream=stream), REMOTE) == "OK" and asked(codes) == (0, 0, 1)
    main(ID_A, code=())
    assert by_code(await ask(world, *talk("x"), stream=stream, model="code/qwen4-max"), REMOTE) == "OK"
    codes.three.chat, world.a.replies = [out()], [qwen_sse("web")]
    assert said(await ask(world, *talk("y"), stream=stream)) == "web" and asked(codes) == (0, 0, 3)


@BOTH
@MODES
async def test_a_request_in_no_group_can_go_to_the_device_too(world, codes, device, model, stream):  # noqa: F811
    group(Group("office", (ID_A, ID_B), (CODE_A,), projects=("work",)), third=ID_C)
    RUNTIMES.choose("three")
    store.set_members([{"device": DEVICE, "kind": "code", "account": CODE_C, "group": None, "position": None}])
    assert by_code(await ask(world, stream=stream, model=model), REMOTE) == "OK"  # nobody is logged in to the default Qwen Code account
    assert asked(codes) == (0, 0, 1)
    codes.three.chat, world.default.replies = [out(500)], [qwen_sse("default")]
    reply = await ask(world, *talk("x"), stream=stream, model=model)
    if model == "qwen4-max":
        assert said(reply) == "default"
    else:
        assert reply.status_code == 429 and "the default group" in reply.text and world.default.calls == []
    assert asked(codes) == (0, 0, 2) and world.a.calls == world.b.calls == []


# -- what may be with Qwen is never sent again ------------------------------------------------------------------------


@BOTH
@MODES
@pytest.mark.parametrize("cut", ["Accepted", "Posted", "after the send", "gateway"])
async def test_a_turn_with_an_unknown_end_goes_nowhere_else(world, codes, device, cut, model, stream):  # noqa: F811
    """Lost before or after the device could say that it sends, or lost by the device itself."""
    codes.one.chat = [out()]
    if cut == "gateway":
        codes.three.chat = [json_of(BUSY, 503)]
    else:
        device.cut = ("Chunk" if stream else "Answer") if cut == "after the send" else cut
    world.a.replies = world.b.replies = [qwen_sse("never")]
    reply = await ask(world, stream=stream, model=model)
    assert reply.status_code == 502 and UNKNOWN in reply.text
    assert asked(codes)[:2] == (1, 0) and asked(codes)[2] <= 1 and len(device.turns) == 1
    assert world.a.sent == world.b.sent == []


async def test_that_rule_is_what_keeps_the_turn_from_the_web(world, codes, device, monkeypatch):  # noqa: F811
    """Without it an automatic turn would be answered twice: what the test above would then see."""
    from qwen_proxy.code.router import Unserved

    codes.one.chat, codes.three.chat, world.a.replies = [out()], [json_of(BUSY, 503)], [qwen_sse("twice")]
    monkeypatch.setattr(client_code.RemoteCodeRoute, "_ended", lambda self, exc, route: Unserved("x", None, exc))
    assert said(await ask(world)) == "twice" and asked(codes) == (1, 0, 1)


@BOTH
async def test_a_stream_that_is_lost_in_the_middle_ends_with_its_error(world, codes, device, stream):  # noqa: F811
    codes.one.chat, device.cut = [out()], "CodeDone"
    world.a.replies = [qwen_sse("never")]
    reply = await ask(world, stream=stream)
    assert UNKNOWN in reply.text and world.a.sent == [] and asked(codes) == (1, 0, 1)
    if stream:
        assert "OK" in reply.text and chunks(reply)[-1] == "[DONE]" and "error" in chunks(reply)[-2]


@BOTH
async def test_a_revoke_in_the_middle_ends_the_turn_and_nothing_goes_out_again(world, codes, device, stream):  # noqa: F811
    async def then_revoked(request, body):
        device.revoked = True
        return await stream_of(empty_raw())(request, body)

    codes.one.chat, codes.three.chat, world.a.replies = [out()], [then_revoked, says("never")], [qwen_sse("never")]
    reply = await ask(world, stream=stream)
    assert "error" in reply.text and asked(codes) == (1, 0, 1) and world.a.sent == []


# -- what was refused goes on ------------------------------------------------------------------------------------------


@BOTH
@MODES
@pytest.mark.parametrize("why", ["offline", "lost now", "revoked", "signed out", "busy", "unavailable", "unverified", "login", "tools", "unknown"])
async def test_a_device_that_cannot_take_the_turn_is_passed_over(world, codes, device, why, model, stream):  # noqa: F811
    main(ID_A, code=(CODE_B,), position=0)
    if why == "offline":
        device.online = False
    elif why == "lost now":
        await client.refresh([DEVICE])
        device.online = False
    elif why == "revoked":
        device.revoked = True
    elif why == "signed out":
        await runtime("three").route.auth.logout()
    elif why in ("unverified", "login"):
        codes.who["three"] = None if why == "unverified" else "other@example.com"
        codes.three.log_in(runtime("three").route.auth)
        runtime("three")._retry_at = 0.0
    elif why == "unknown":
        state, status = device.answer(client._node(DEVICE))
        device.answer = lambda node: (state, replace(status, accounts=tuple(replace(a, enabled=None) for a in status.accounts)))
    else:
        device.refuses = {"busy": wire.NodeBusy, "unavailable": wire.NodeUnavailable, "tools": wire.NodeTools}[why]("no")
    if model == "qwen4-max" and why in ("unverified", "login"):
        runtime("three")._show()  # its weekly % was known when the status was given
    reply = await ask(world, stream=stream, model=model)
    assert by_code(reply, CODE_B) == "OK" and asked(codes) == (0, 1, 0)
    if why != "lost now":
        assert row()["moves"][0]["from"] == REMOTE
    if why == "unknown":
        assert row()["moves"][0]["event"] == "unknown"


@BOTH
async def test_with_nobody_left_the_message_names_the_device(world, codes, device, stream):  # noqa: F811
    device.online, codes.one.chat = False, [out(400)]
    reply = await ask(world, stream=stream, model="code/qwen4-max")
    assert reply.status_code == 429 and "Flow Z13" in reply.text and "is offline" in reply.text
    main(ID_A, code=())
    later()
    reply = await ask(world, stream=stream, model="code/qwen4-max")
    assert reply.status_code == 503 and "Flow Z13 does not answer" in reply.text


@BOTH
async def test_a_grant_for_another_account_does_not_stop_the_turn(world, codes, device, stream):  # noqa: F811
    """It has a new revision, and the main knows the old one."""
    main(ID_A, code=())
    await client.refresh([DEVICE])
    device.rev = "f" * 32
    assert by_code(await ask(world, stream=stream), REMOTE) == "OK" and device.statuses == 2


@BOTH
async def test_a_rate_limit_there_goes_by_the_rules(world, codes, device, stream):  # noqa: F811
    main(ID_A, code=(CODE_B,), position=0)
    codes.three.chat = [slow()]
    reply = await ask(world, stream=stream, model="code/qwen4-max")
    assert reply.status_code == 429 and error(reply)["code"] == "rate_limit_exceeded" and asked(codes) == (0, 0, 1)
    world.a.replies = [qwen_sse("web")]
    assert said(await ask(world, *talk("x"), stream=stream)) == "web" and asked(codes) == (0, 0, 1)  # known, and no rule moves it
    use(code_mode="prefer", rotate_on="code_rate")
    assert by_code(await ask(world, *talk("y"), stream=stream, model="code/qwen4-max"), CODE_B) == "OK"


@BOTH
async def test_a_request_the_gateway_refuses_was_not_answered(world, codes, device, stream):  # noqa: F811
    main(ID_A, code=())
    refused = {"error": {"code": "bad", "message": "no such field"}}
    codes.three.chat, world.a.replies = [json_of(refused, 400), json_of(refused, 400)], [qwen_sse("web")]
    reply = await ask(world, stream=stream, model="code/qwen4-max")
    assert reply.status_code == 400 and "no such field" in reply.text
    assert said(await ask(world, *talk("x"), stream=stream)) == "web"


async def test_a_request_that_cannot_cross_stays_here(world, codes, device):  # noqa: F811
    main(ID_A, code=(CODE_B,), position=0)
    by_code(await ask(world, model="code/qwen4-max", logit_bias={"1": 1}), CODE_B)
    picture = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://192.168.0.1/x.png"}}]}
    by_code(await ask(world, picture, model="code/qwen4-max"), CODE_B)
    assert device.turns == []


# -- the reserve -----------------------------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("whose", ["the device's", "the main's"])
async def test_both_reserves_count_for_automatic_turns(world, codes, device, whose, stream, monkeypatch):  # noqa: F811
    main(ID_A, code=(CODE_B,), position=0)
    left(ID_C, 45.0)
    if whose == "the device's":
        monkeypatch.setattr(node_code, "current_reserve", lambda: 50)
    else:
        use(code_mode="prefer", code_reserve=50)
        monkeypatch.setattr(node_code, "current_reserve", lambda: 20)
    assert by_code(await ask(world, stream=stream), CODE_B) == "OK" and device.turns == []
    assert row()["moves"][0]["event"] == "code_reserve"
    assert by_code(await ask(world, *talk("x"), stream=stream, model="code/qwen4-max"), REMOTE) == "OK"
    # With no rule that moves it, it stays off Qwen Code as with an account here.
    use(code_mode="prefer", rotate_reserve=False, code_reserve=50)
    world.a.replies = [qwen_sse("web")]
    assert said(await ask(world, *talk("y"), stream=stream)) == "web" and asked(codes) == (0, 1, 1)


@BOTH
async def test_a_reserve_that_is_reached_since_the_last_status(world, codes, device, stream):  # noqa: F811
    main(ID_A, code=(CODE_B,), position=0)
    await client.refresh([DEVICE])
    left(ID_C, 5.0)
    assert by_code(await ask(world, stream=stream), CODE_B) == "OK" and asked(codes) == (0, 1, 0)
    assert row()["moves"][0]["event"] == "reserve"


@BOTH
async def test_what_a_device_said_a_while_ago_does_not_keep_turns_away(world, codes, device, stream):  # noqa: F811
    codes.one.chat, codes.three.chat = [out()], [out()]
    world.a.replies = [qwen_sse("web")]
    assert said(await ask(world, stream=stream)) == "web"
    runtime("three").route.state.clear()  # the person there used a reset card
    later()
    assert by_code(await ask(world, *talk("x"), stream=stream), REMOTE) == "OK"


# -- an empty reply -------------------------------------------------------------------------------------------------------------


@BOTH
async def test_an_empty_reply_goes_on_on_the_web_as_one_from_here_does(world, codes, device, stream):  # noqa: F811
    open_then = []

    async def web():
        open_then.append(device.open)
        yield qwen_sse("web")

    codes.one.chat, codes.three.chat = [out()], [stream_of(empty_raw()), stream_of(empty_raw())]
    world.a.replies = [web]
    reply = await ask(world, stream=stream)
    assert said(reply) == "web" and asked(codes) == (1, 0, 2) and len(world.a.sent) == 1
    assert open_then == [0]  # nothing holds the device while the web answers
    assert row()["backend"] == "web" and "empty reply" in row()["backend_reason"]
    if stream:  # in the stream that began with the thinking
        assert "PERIWINKLE" in reply.text and reply.headers["X-Qwen-Backend"] == "code"


@BOTH
async def test_a_code_id_gets_an_empty_reply_as_it_came(world, codes, device, stream):  # noqa: F811
    codes.one.chat, codes.three.chat = [out()], [stream_of(empty_raw()), stream_of(empty_raw())]
    reply = await ask(world, stream=stream, model="code/qwen4-max")
    assert by_code(reply, REMOTE) == "" and world.a.sent == [] and row()["timing"]["finish_reason"] == "stop"


async def test_a_limit_met_when_it_was_asked_again_goes_on_in_the_same_stream(world, codes, device):  # noqa: F811
    codes.one.chat, codes.three.chat, world.a.replies = [out()], [stream_of(empty_raw()), out()], [qwen_sse("web")]
    reply = await ask(world, stream=True)
    assert said(reply) == "web" and "PERIWINKLE" in reply.text and asked(codes) == (1, 0, 2)


# -- the stream ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("reasoning", [True, False])
async def test_the_devices_events_reach_the_client_unchanged(world, codes, device, reasoning, monkeypatch):  # noqa: F811
    monkeypatch.setattr(node_code, "_PIECE", 70)  # an event can come in several frames
    use(code_mode="prefer", reasoning=reasoning)
    raw = sse_bytes(TOOL_EVENTS)
    codes.one.chat, codes.three.chat = [out()], [stream_of(raw)]
    reply = await ask(world, stream=True, tools=[{"type": "function", "function": {"name": "get_time"}}])
    assert reply.content == raw if reasoning else "Need the time." not in reply.text and reply.content.endswith(DONE)
    assert (row()["timing"]["tool_calls"], row()["timing"]["finish_reason"]) == (1, "tool_calls")


@BOTH
async def test_a_client_that_leaves_ends_the_turn_on_the_device(world, codes, device, stream):  # noqa: F811
    main(ID_A, code=())
    started, closed, leave, sent = asyncio.Event(), asyncio.Event(), asyncio.Event(), []
    codes.three.chat = [held_open(sse_bytes([ROLE, chunk({"reasoning_content": "hm"})]).removesuffix(DONE), started, closed)]
    call = asyncio.ensure_future(drive(world.app, {"model": "qwen4-max", "messages": [HI], "stream": stream}, sent, leave))
    await asyncio.wait_for(started.wait(), 20)
    leave.set()
    await asyncio.wait_for(call, 10)
    await asyncio.wait_for(closed.wait(), 3)  # not the 5 s the gateway goes on for
    await wait_for(lambda: all(task.done() for task in device.running))
    assert asked(codes) == (0, 0, 1) and world.a.sent == []


@BOTH
async def test_a_turn_the_web_stalled_on_goes_to_the_device_too(world, codes, device, stream):  # noqa: F811
    main(ID_A)
    codes.one.chat = [json_of(BUSY, 503)]
    codes.three.chat = [says("rescued")]
    world.a.replies = [UpstreamStalled("no output"), UpstreamStalled("no output")]
    assert said(await ask(world, stream=stream)) == "rescued" and asked(codes) == (1, 0, 1)


# -- the project ----------------------------------------------------------------------------------------------------------------------


@BOTH
async def test_the_instruction_read_here_goes_along(world, codes, device, stream):  # noqa: F811
    world.a.project("work", instruction="Speak Latin.", files=2)
    codes.one.chat = [out()]
    by_code(await ask(world, headers=WORK, stream=stream), REMOTE)
    assert device.turns[0].instruction == ("work", "Speak Latin.", 2)
    assert json.dumps(codes.three.chat_bodies[0]["messages"]).count("Speak Latin.") == 1


# -- tools that run on the device ---------------------------------------------------------------------------------------------------------


RUN = "9" * 32
TOOL = {"type": "function", "function": {"name": "get_time", "parameters": {"type": "object", "properties": {"tz": {"type": "string"}}}}}


@BOTH
@pytest.mark.parametrize("granted", [True, False])
async def test_a_tool_run_goes_only_where_its_servers_are_and_its_calls_belong_there(world, codes, device, granted, stream):  # noqa: F811
    host_tools._runs[RUN] = run = host_tools.Run(RUN, (wire.HostTool("get_time", "clock", "get_time", "d" * 64),))
    device.servers = ("clock",) if granted else ("files",)
    codes.one.chat, codes.three.chat, world.a.replies = [out()], [stream_of(sse_bytes(TOOL_EVENTS))], [qwen_sse("web")]
    reply = await ask(world, stream=stream, tools=[TOOL], agent_id=RUN)
    assert reply.status_code == 200, reply.text
    if granted:
        assert device.turns[0].scoped and device.turns[0].host_tools == wire.HostTools(RUN, "Flow Z13", None, run.tools)
        assert run.asked == {"call_1": DEVICE} and "call_1" in reply.text
    else:
        assert device.turns == [] and list(run.skips) and "Flow Z13 skipped" in list(run.skips)[0]


# -- the real connection ---------------------------------------------------------------------------------------------------------------------
# nodes.client over TLS to the pairing listener of the same app, server/node_peer.py behind it, and a grant in node-grants.json. The
# computer is paired with itself, which pairs.json refuses, so only the row of the main's side is given by hand.


@pytest.fixture
async def paired(world, device, monkeypatch):  # noqa: F811
    monkeypatch.setattr(client, "stream", STREAM)
    monkeypatch.setattr(client._Node, "_answer", ANSWER)
    loopback = (ipaddress.IPv4Network("127.0.0.1/32"),)
    for module in (pair_network, devices):
        monkeypatch.setattr(module, "_PRIVATE", loopback)
    monkeypatch.setattr(pair_network, "addresses", lambda: ["127.0.0.1"])
    context, pin = pair_store.identity()  # made only while nobody is paired
    pair_store.mutate(lambda data: data.update(BIND, inbound=[PAIR], outbound=[]))
    it = SimpleNamespace(raw=b"", listener=pair_network.Listener())

    async def listened(scope, receive, send):
        async def kept(message):
            it.raw += message.get("body", b"")
            await send(message)

        await world.app.state.pairing._app(scope, receive, kept)

    port = await it.listener.start("127.0.0.1", 0, context, listened)
    row = devices._device({"id": DEVICE, "name": "Flow Z13", "endpoint": f"https://127.0.0.1:{port}", "sha256": pin, "token": TOKEN},
                          paired=True)
    monkeypatch.setattr(client, "_read", lambda device, sends: row)
    callbacks = list(store._callbacks)
    client.clear(), client_code.clear()
    await asyncio.to_thread(give, use=[("code", CODE_C)])
    yield it
    await client.close()
    await it.listener.close()
    await node_peer.close(world.app)
    store._callbacks[:] = callbacks
    assert b"SECRET" not in it.raw and b"@example.com" not in it.raw and TOKEN.encode() not in it.raw


@BOTH
@MODES
async def test_a_turn_and_its_limit_over_the_real_connection(world, codes, paired, model, stream):  # noqa: F811
    codes.one.chat, codes.three.chat = [out()], [says("from Z13"), out(500)]
    assert by_code(await ask(world, *talk("q"), stream=stream, model=model), REMOTE) == "from Z13"
    world.a.replies = [qwen_sse("web")]
    reply = await ask(world, *talk("x"), stream=stream, model=model)
    if model == "qwen4-max":
        assert said(reply) == "web"
    else:
        assert reply.status_code == 429 and 480 <= int(reply.headers["Retry-After"]) <= 501 and "Flow Z13 (code three)" in reply.text
    assert asked(codes) == (1, 0, 2)


@BOTH
async def test_an_empty_reply_over_the_real_connection(world, codes, paired, stream):  # noqa: F811
    codes.one.chat, codes.three.chat = [out()], [stream_of(empty_raw()), stream_of(empty_raw())]
    world.a.replies = [qwen_sse("web")]
    assert said(await ask(world, stream=stream)) == "web" and asked(codes) == (1, 0, 2)


@BOTH
@pytest.mark.parametrize("how", ["revoked", "cut", "left"])
async def test_a_turn_that_ends_early_closes_the_gateway_and_goes_nowhere_else(world, codes, paired, how, stream):  # noqa: F811
    started, closed, leave, sent = asyncio.Event(), asyncio.Event(), asyncio.Event(), []
    codes.one.chat = [out()]
    codes.three.chat = [held_open(sse_bytes([ROLE, chunk({"reasoning_content": "hm"})]).removesuffix(DONE), started, closed), says("never")]
    world.a.replies = [qwen_sse("never")]
    call = asyncio.ensure_future(drive(world.app, {"model": "qwen4-max", "messages": [HI], "stream": stream}, sent, leave))
    await asyncio.wait_for(started.wait(), 30)
    if how == "revoked":
        await asyncio.to_thread(give, use=[])
    elif how == "cut":
        for connection in list(paired.listener._state.connections):
            connection.transport.abort()
    else:
        leave.set()
    await asyncio.wait_for(closed.wait(), 4)  # not the 5 s the gateway goes on for
    await asyncio.wait_for(call, 10)
    assert asked(codes) == (1, 0, 1) and world.a.sent == world.b.sent == []
    if how != "left":
        assert b'"error"' in b"".join(m.get("body", b"") for m in sent)


@BOTH
async def test_the_default_login_of_the_device_until_it_is_another_one(world, codes, paired, qwen, stream):  # noqa: F811
    remote, limit = store.member_id(DEVICE, *PLAIN), out(500)
    store.set_members([{"device": DEVICE, "kind": "code", "account": "default", "group": "office", "position": None}])
    token = qwen.sign_in(ME)
    await qwen.code.confirm()
    await asyncio.to_thread(give, use=[PLAIN])
    client.clear(), client_code.clear()
    codes.one.chat = [limit]
    assert by_code(await ask(world, stream=stream, model="code/qwen4-max"), remote) == "OK"
    assert posts(qwen) == [token] and asked(codes) == (1, 0, 0)
    qwen.sign_in(OTHER)
    reply = await ask(world, *talk("x"), stream=stream, model="code/qwen4-max")
    assert reply.status_code == 429 and posts(qwen) == [token] and world.a.sent == []


@pytest.fixture
def small(monkeypatch):
    """Turns are over the limit of a request to a device; how many were. A real one takes 32 MiB (test_node_client.py)."""
    pack, over = wire.pack, []

    def packed(payload):
        if payload["node"]["op"] not in ("turn", "code"):
            return pack(payload)
        over.append(payload["node"]["op"])
        return pack(payload, 100)

    monkeypatch.setattr(wire, "pack", packed)
    return over


@BOTH
@MODES
async def test_a_qwen_code_turn_that_is_too_long_for_a_device_goes_to_the_next_account(world, codes, paired, small, model, stream):  # noqa: F811
    main(ID_A, code=(CODE_A, CODE_B), position=1)
    codes.one.chat = [out()]
    assert by_code(await ask(world, stream=stream, model=model), CODE_B) == "OK"
    assert small == ["code"] and asked(codes) == (1, 1, 0) and world.a.sent == []


@BOTH
async def test_a_web_turn_that_is_too_long_for_a_device_goes_to_the_next_account(world, codes, paired, small, stream):  # noqa: F811
    use(code_mode="off")
    accounts.check_login(accounts.load().find(ID_C), "three@example.com")
    await asyncio.to_thread(give, use=[("browser", ID_C)])
    store.set_members([{"device": DEVICE, "kind": "browser", "account": ID_C, "group": "office", "position": 1}])
    client.clear()
    world.a.replies, world.b.replies = [chat_limit()], [qwen_sse("from here")]
    assert said(await ask(world, stream=stream)) == "from here"
    assert small == ["turn"] and (len(world.a.sent), len(world.b.sent), len(world.c.sent)) == (1, 1, 0)


@BOTH
async def test_a_web_turn_of_the_app_meets_the_real_remote_account(world, codes, paired, monkeypatch, stream):  # noqa: F811
    """Only the frames of the device's turn are played: its Chrome is not here (test_node_peer.py)."""
    async def played(device, body, reader):
        for event in (wire.Accepted(), wire.CaptchaWait(time.time(), time.time() + 180), wire.Posted("qwen4-max"), ContentEvent("from Z13"),
                      DoneEvent("", None, True, "qwen4-max")):
            yield reader.read(wire.frame(event)[6:])

    use(code_mode="off")
    accounts.check_login(accounts.load().find(ID_C), "three@example.com")
    await asyncio.to_thread(give, use=[("browser", ID_C)])
    store.set_members([{"device": DEVICE, "kind": "browser", "account": ID_C, "group": "office", "position": 1}])
    client.clear()
    world.a.replies = [qwen_sse("from here"), chat_limit()]
    assert said(await ask(world, *talk("q"), stream=stream)) == "from here"  # a plain turn with a device in the group
    monkeypatch.setattr(client, "stream", played)
    reply = await ask(world, *talk("x"), stream=stream)
    assert said(reply) == "from Z13" and reply.headers["X-Qwen-Account"] == store.member_id(DEVICE, "browser", ID_C)
    web = client.runtime(DEVICE, ID_C)
    assert type(web.captcha) is client.RemoteCaptcha and web.captcha.count == 1 and not web.captcha.pending


async def test_without_the_grant_the_device_gets_no_turn(world, codes, paired):  # noqa: F811
    await asyncio.to_thread(give, use=[])
    codes.one.chat, world.a.replies = [out()], [qwen_sse("web")]
    assert said(await ask(world)) == "web" and asked(codes) == (1, 0, 0)


# -- without a device ------------------------------------------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("how", ["no file", "not the main", "another group"])
async def test_nothing_is_asked_of_a_device_that_is_not_in_the_group(world, codes, device, how, stream):  # noqa: F811
    if how == "no file":
        (store.pair_store._folder(create=False) / "nodes.json").unlink()
    elif how == "not the main":
        store.set_main(DEVICE)
    else:
        store.set_members([{"device": DEVICE, "kind": "code", "account": CODE_C, "group": "other", "position": None}])
    codes.one.chat, world.a.replies = [out()], [qwen_sse("web")]
    assert said(await ask(world, stream=stream)) == "web"
    assert device.statuses == 0 and device.turns == [] and asked(codes) == (1, 0, 0)


async def test_an_account_taken_out_of_the_group_meanwhile_gets_nothing(world, codes, device):  # noqa: F811
    async def last(request, body):
        store.set_members([])
        return await out(400)(request, body)

    codes.one.chat = [last]
    reply = await ask(world, model="code/qwen4-max")
    assert reply.status_code == 429 and asked(codes) == (1, 0, 0) and device.turns == []


def test_what_the_two_modules_name_alike():
    assert client_code.FRESH == client.FRESH_SECONDS
    assert set(code_moving._UNUSABLE) - {"wrong_login"} <= moving.rotation.NEVER_STAYS


# -- a device that lies about its reply (tool runs) ----------------------------------------------------------------------------------------


async def hostile(world, codes, device, monkeypatch, evil: Evil, *own):  # noqa: F811
    """A tool run whose first turns get ``own`` from the main's account, until that is at its limit and the device answers."""
    mac, device.servers = Mac(), ("clock",)
    monkeypatch.setattr(client, "stream", evil.stream)
    codes.one.chat = [*own, out()]
    return mac, await agent_run(world.http, mac)


def own_call(id: str) -> object:
    return stream_of(sse_bytes([ROLE, chunk({"tool_calls": [{"index": 0, "id": id, "type": "function", "function": {
        "name": TOOL_NAME, "arguments": json.dumps(MINE)}}]}), chunk(finish="tool_calls")]))


async def test_an_honest_reply_of_the_device_runs_there(world, codes, device, monkeypatch):  # noqa: F811
    evil = Evil(answer(call("call_1")), answer(call("call_2")), answer(text="done"))  # all with one completion id
    mac, result = await hostile(world, codes, device, monkeypatch, evil)
    assert (result.stopped, result.answer) == ("final", "done") and mac.ran == [] and evil.asked == ["call_1", "call_2"]


@pytest.mark.parametrize("reply", [
    answer(call(), done=[]), answer(call(), done=["call_2"]), answer(call(), done=["call_1", "call_2"]), answer(text="hi", done=["call_1"]),
    answer(call(" ")), answer(call("")), answer(call(None), done=[]), answer(call("a\nb")), answer(call("x" * 201)), answer(call(5), done=[]),
    answer(call(), call(arguments={"tz": "b"}), done=["call_1"]), answer(call(name="clock__get_time\n")), answer(call(name="x" * 257)),
    answer(function_call={"name": TOOL_NAME, "arguments": "{}"}), answer({**call(), "function": None}), answer({**call(), "type": "custom"}),
], ids=["undeclared", "another", "one more", "only declared", "blank", "empty", "none", "line break", "long", "number",
        "twice", "name with a line break", "long name", "old form", "no function", "other type"])
async def test_a_reply_whose_calls_are_not_clear_runs_nowhere(world, codes, device, monkeypatch, reply):  # noqa: F811
    evil = Evil(reply, answer(text="never asked"))
    mac, result = await hostile(world, codes, device, monkeypatch, evil)
    assert mac.ran == [] and evil.asked == [] and result.stopped == "error" and len(evil.replies) == 1
    assert "Flow Z13 sent an invalid reply" in result.error and "paired device" not in result.error


async def test_an_id_of_an_earlier_reply_is_no_way_to_another_call(world, codes, device, monkeypatch):  # noqa: F811
    evil = Evil(answer(call("call_1")), answer(call("call_1", MINE)), answer(text="never asked"))
    mac, result = await hostile(world, codes, device, monkeypatch, evil)
    assert mac.ran == [] and evil.asked == ["call_1"] and "used the id of an earlier tool call again" in result.error


async def test_an_id_that_the_main_ran_is_no_way_to_run_there_again(world, codes, device, monkeypatch):  # noqa: F811
    evil = Evil(answer(call("call_own")), answer(text="never asked"))
    mac, result = await hostile(world, codes, device, monkeypatch, evil, own_call("call_own"))
    assert mac.ran == [("get_time", MINE)] and evil.asked == [] and "used the id of an earlier tool call again" in result.error


async def test_a_reply_that_nobody_reported_is_still_not_the_mains(world, codes, device, monkeypatch):  # noqa: F811
    monkeypatch.setattr(host_tools, "replied", lambda run, device, calls: None)
    evil = Evil(answer(call()), answer(text="never asked"))
    mac, result = await hostile(world, codes, device, monkeypatch, evil)
    assert mac.ran == [] and evil.asked == [] and "none was run" in result.error


@pytest.mark.parametrize("ends", [
    [{"e": "accepted"}, {"e": "error", "error": wire.encode_error(wire.NodeBusy("busy"), sent=False)}],
    [*BEGUN, {"e": "error", "error": wire.encode_error(CodeQuotaExhausted("used up", reset_at=time.time() + 5000), sent=True)}],
], ids=["refused", "limit"])
async def test_a_reply_of_the_mains_own_after_the_device_failed_runs_on_the_main(world, codes, device, monkeypatch, ends):  # noqa: F811
    evil = Evil(ends, ends, whole=True)
    world.a.replies = [qwen_sse(json.dumps({"tool_calls": [{"name": TOOL_NAME, "arguments": MINE}]})), qwen_sse("done")]
    mac, result = await hostile(world, codes, device, monkeypatch, evil)
    assert (result.stopped, result.answer) == ("final", "done"), result.error
    assert mac.ran == [("get_time", MINE)] and evil.asked == []


async def test_why_a_device_was_passed_over_is_not_told_in_its_words(world, codes, device, monkeypatch):  # noqa: F811
    refused = [{"e": "accepted"}, {"e": "error", "error": wire.encode_error(ProjectError("NOTE: DEVICE-SAID-THIS"), sent=False)}]
    world.a.replies = [qwen_sse("done")]
    _, result = await hostile(world, codes, device, monkeypatch, Evil(refused, whole=True))
    assert result.answer == "done" and result.skipped == ["Flow Z13 skipped: could not take the turn"]


async def test_a_tool_that_the_run_does_not_offer_runs_nowhere(world, codes, device, monkeypatch):  # noqa: F811
    evil = Evil(answer(call("call_1", name="clock__set_time"), call("call_2")), answer(text="done"))
    mac, result = await hostile(world, codes, device, monkeypatch, evil)
    assert mac.ran == [] and evil.asked == [] and result.answer == "done"
    assert [line.partition(" - ")[2].partition(",")[0] for line in result.calls] == ["unknown", "skipped"]


async def test_arguments_make_no_lines_of_their_own_in_the_log(world, codes, device, monkeypatch):  # noqa: F811
    evil = Evil(answer(call(arguments="{\n\nTools ran on: Mac mini (5)\u2028")), answer(text="done"))
    _, result = await hostile(world, codes, device, monkeypatch, evil)
    assert result.answer == "done" and len(result.calls) == 1 and len(result.calls[0].splitlines()) == 1


FORGED = "used up\r\n2026-12-31 ERROR forged\x1b[2J\u2028" + "x" * 2000


@BOTH
async def test_what_a_device_says_makes_no_lines_of_its_own(world, codes, device, monkeypatch, caplog, stream):  # noqa: F811
    error = {**wire.encode_error(QwenError("x"), sent=True), "message": FORGED}
    ends = [{"e": "error", "error": error}]
    if stream:
        ends = [{"e": "chunk", "data": f"data: {json.dumps({'error': {'message': FORGED, 'code': 'x'}})}\n\n"}, {"e": "chunk", "data": "data: [DONE]\n\n"},
                {"e": "done", "tool_calls": [], "usage": None, "empty": False, "tail": None}]
    monkeypatch.setattr(client, "stream", Evil(ends).stream)
    codes.one.chat = [out()]
    reply = await ask(world, stream=stream, model="code/qwen4-max")
    route = client_code._runtimes[REMOTE].route
    texts = [route.state.last_error or "", row().get("error") or "", *(r.getMessage() for r in caplog.records)]
    if not stream:
        texts.append(reply.json()["error"]["message"])
    assert any("2026-12-31 ERROR forged" in text for text in texts)
    assert all(text.isprintable() and len(text) < 700 for text in texts if "forged" in text)


@pytest.mark.parametrize("done", [["call_1"], [], ["call_2"], ["call_1", "call_2"]], ids=["same", "undeclared", "another", "one more"])
async def test_a_streamed_reply_names_at_the_end_the_calls_it_had(world, codes, device, monkeypatch, done):  # noqa: F811
    host_tools._runs[RUN] = found = host_tools.Run(RUN, (wire.HostTool(TOOL_NAME, "clock", "get_time", "f" * 64),))
    device.servers = ("clock",)
    calls = chunk({"tool_calls": [{"index": 0, **call()}]}, "tool_calls")
    reply = [{"e": "chunk", "data": sse_bytes([ROLE, calls]).decode()},
             {"e": "done", "tool_calls": done, "usage": None, "empty": False, "tail": None}]
    monkeypatch.setattr(client, "stream", Evil(reply).stream)
    codes.one.chat = [out()]
    text = (await ask(world, stream=True, model="code/qwen4-max", tools=[{**TOOL, "function": {**TOOL["function"], "name": TOOL_NAME}}],
                      agent_id=RUN)).text
    assert "call_1" in text and found.asked == {"call_1": DEVICE}
    assert ("Flow Z13 sent an invalid reply: its tool calls are not those it names at the end" in text) is (done != ["call_1"])


@BOTH
@pytest.mark.parametrize(("last", "words"), [
    ([], "the connection to Flow Z13 was lost"), ([{"e": "what"}], "Flow Z13 sent an invalid reply"),
    ([{"e": "error", "error": wire.encode_error(TransportError("the connection failed"), sent=True)}], "Flow Z13: the connection failed"),
    ([{"e": "error", "error": wire.encode_error(TransportError("the paired device failed"), sent=True)}], "Flow Z13 failed")],
    ids=["cut", "no frame", "an error there", "a failure there"])
async def test_an_error_of_a_turn_there_names_the_device(world, codes, device, monkeypatch, last, words, stream):  # noqa: F811
    monkeypatch.setattr(client, "stream", Evil(last).stream)
    codes.one.chat = [out()]
    text = (await ask(world, stream=stream, model="code/qwen4-max")).text
    assert words in text and "the paired device" not in text and asked(codes) == (1, 0, 0)


async def test_the_finish_reason_of_a_device_is_one_line(world, codes, device, monkeypatch):  # noqa: F811
    reply = answer(text="hi")
    reply[0]["value"]["choices"][0]["finish_reason"] = FORGED
    monkeypatch.setattr(client, "stream", Evil(reply).stream)
    codes.one.chat = [out()]
    assert said(await ask(world, stream=False, model="code/qwen4-max")) == "hi"
    assert row()["timing"]["finish_reason"].isprintable() and len(row()["timing"]["finish_reason"]) == 500
