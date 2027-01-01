"""A Qwen Code turn that a paired main sends to this computer (server/node_code.py): the real route, login and gateway client over
code_fakes.FakeQwenCode. ``Call`` stands for server/node_peer.Call: the pairing, the grant and the connection are not here."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from account_fakes import CODE_A, ID_A
from code_fakes import TOOL_EVENTS, answer_events, json_of, sse_bytes, stream_of
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.code import router
from qwen_proxy.errors import AccountDisabled, QuotaExhausted, QwenError
from qwen_proxy.local import pair_store
from qwen_proxy.nodes import store, wire
from qwen_proxy.server import node_code, node_tools
from qwen_proxy.signin import SIGNINS
from test_code_empty import EMPTY_KINDS, ROLE, chunk, empty_raw, live_part, wait_for
from test_code_moving import BUSY, codes, group, left, out, runtime, says, slow, spoil  # noqa: F401 (fixture: codes)
from test_code_router import held_open
from test_file_parts import fresh  # noqa: F401 (autouse)
from test_moving import HI, use, world  # noqa: F401 (fixture)
from test_neura_pair_store import BIND
from test_nodes_default_code import ME, OTHER, Chrome, posts, qwen, week  # noqa: F401 (fixtures)
from test_nodes_store import PAIR, PLAIN, TOKEN, give

BOTH = pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
TURN, GRANT = "a" * 32, "b" * 32
DONE = b"data: [DONE]\n\n"


class Call:
    """One call of node_peer: what it sends, and ``refuses``, which ``still`` raises once so many turns went out."""

    def __init__(self, account: str = CODE_A, *, preface: str | None = None) -> None:
        self.found = SimpleNamespace(id=account, kind="code")
        self.peer = SimpleNamespace(pair="d-" + "1" * 32, name="Mac")
        self.preface = preface
        self.sent: list = []
        self.refuses: tuple[int, QwenError] | None = None

    @property
    def posted(self) -> int:
        return sum(isinstance(e, wire.Posted) for e in self.sent)

    async def still(self) -> None:
        if self.refuses is not None and self.posted >= self.refuses[0]:
            raise self.refuses[1]

    async def send(self, event) -> None:
        wire.frame(event)
        self.sent.append(event)

    @property
    def text(self) -> bytes:
        return "".join(e.data for e in self.sent if isinstance(e, wire.Chunk)).encode()


def turn(*, stream: bool = True, automatic: bool = True, instruction=None, host=None, **body) -> wire.CodeTurn:
    asked = wire.code_request({"model": "code/qwen4-max", "messages": [HI], "stream": stream, **body}, turn=TURN, grant=GRANT,
                              account=CODE_A, automatic=automatic, instruction=instruction, scoped=host is not None, host_tools=host)
    return wire.parse(json.loads(wire.pack(asked)))


async def refused(kind, call: Call, asked: wire.CodeTurn) -> QwenError:
    with pytest.raises(kind) as error:
        await node_code.run(call, asked)
    return error.value


@pytest.fixture(autouse=True)
def off(codes):  # noqa: F811
    use(code_mode="off")  # what this computer does with its own turns has no say


# -- the reply -----------------------------------------------------------------------------------------------


async def test_a_streamed_reply_goes_out_unchanged_on_the_accounts_own_login(codes):  # noqa: F811
    raw = sse_bytes(TOOL_EVENTS)
    codes.one.chat = [stream_of(raw)]
    call = Call()
    await node_code.run(call, turn(tools=[{"type": "function", "function": {"name": "get_time"}}]))
    assert call.text == raw
    assert call.sent[0] == wire.Posted("qwen4-max")
    assert call.sent[-1] == wire.CodeDone(("call_1",), wire.CodeUsage(12, 7))
    assert len(codes.one.chat_bodies) == 1 and codes.two.chat_bodies == []
    everything = b"".join(map(wire.frame, call.sent)).decode()
    assert "SECRET" not in everything and "@example.com" not in everything


async def test_a_reply_that_is_not_streamed(codes):  # noqa: F811
    codes.one.chat = [says("Hello")]
    call = Call()
    await node_code.run(call, turn(stream=False))
    posted, answer, done = call.sent
    assert posted == wire.Posted("qwen4-max") and answer.value["choices"][0]["message"]["content"] == "Hello"
    assert done == wire.CodeDone((), wire.CodeUsage(5, 1))


@BOTH
async def test_the_instruction_of_the_main_and_the_notice_about_tools_go_first(codes, stream):  # noqa: F811
    call = Call(preface="Tools now run on Z13.")
    await node_code.run(call, turn(stream=stream, instruction=("work", "Speak Latin.", 2)))
    [sent] = codes.one.chat_bodies
    assert sent["model"] == "qwen4-max" and sent["messages"][0]["role"] == "system"
    assert "Tools now run on Z13.\n\nSpeak Latin." in json.dumps(sent["messages"][0], ensure_ascii=False).replace("\\n", "\n")


async def test_a_long_event_goes_out_in_pieces(codes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(node_code, "_PIECE", 50)
    raw = sse_bytes(answer_events('"' * 300 + "é"))
    codes.one.chat = [stream_of(raw)]
    call = Call()
    await node_code.run(call, turn())
    assert call.text == raw and all(len(e.data) <= 50 for e in call.sent if isinstance(e, wire.Chunk))


# -- an empty reply --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(EMPTY_KINDS))
async def test_the_end_of_an_empty_stream_is_kept_apart(codes, kind):  # noqa: F811
    codes.one.chat = [stream_of(empty_raw(kind)), stream_of(empty_raw(kind))]
    call = Call()
    await node_code.run(call, turn())
    done = call.sent[-1]
    asked = 1 if kind.startswith("length") else 2
    assert len(codes.one.chat_bodies) == call.posted == asked
    assert done.empty and done.tool_calls == () and done.tail.endswith("data: [DONE]\n\n") and "finish_reason" in done.tail
    assert b"[DONE]" not in call.text and b'"stop"' not in call.text and b'"length"' not in call.text
    assert call.text.startswith(sse_bytes(live_part(kind)).removesuffix(DONE))


@pytest.mark.parametrize("kind", list(EMPTY_KINDS))
async def test_an_empty_reply_that_is_not_streamed(codes, kind):  # noqa: F811
    codes.one.chat = [stream_of(empty_raw(kind)), stream_of(empty_raw(kind))]
    call = Call()
    await node_code.run(call, turn(stream=False))
    assert call.sent[-1].empty and isinstance(call.sent[-2], wire.Answer)


async def test_a_good_second_reply_is_not_empty(codes):  # noqa: F811
    codes.one.chat = [stream_of(empty_raw()), says("Fine")]
    call = Call()
    await node_code.run(call, turn())
    assert call.posted == 2 and not call.sent[-1].empty and b"Fine" in call.text and call.text.endswith(DONE)


async def test_a_limit_met_when_it_is_asked_again_is_raised_not_written_into_the_stream(codes):  # noqa: F811
    codes.one.chat = [stream_of(empty_raw()), out(500)]
    call = Call()
    error = await refused(QuotaExhausted, call, turn())
    assert error.recovers_at > time.time() and b"error" not in call.text and b"PERIWINKLE" in call.text


@pytest.mark.parametrize("how", ["error event", "cut"])
async def test_a_reply_that_breaks_off_is_not_an_empty_one(codes, how):  # noqa: F811
    thinking = sse_bytes([ROLE, chunk({"reasoning_content": "hm"})]).removesuffix(DONE)
    broken = stream_of(thinking + sse_bytes([BUSY])) if how == "error event" else stream_of(thinking + b"data:{", cut=len(thinking) + 6)
    codes.one.chat = [broken]
    call = Call()
    await node_code.run(call, turn())
    assert not call.sent[-1].empty and call.sent[-1].tail is None and b'"error"' in call.text and call.posted == 1


# -- before each request to the gateway -----------------------------------------------------------------------


REVOKED = wire.NodeRevoked("the account is not granted to this device")


@BOTH
async def test_a_grant_that_is_gone_sends_nothing(codes, stream):  # noqa: F811
    call = Call()
    call.refuses = 0, REVOKED
    await refused(wire.NodeRevoked, call, turn(stream=stream))
    assert codes.one.chat_bodies == [] and call.sent == []


@BOTH
async def test_the_grant_is_asked_for_again_before_the_second_request(codes, stream):  # noqa: F811
    codes.one.chat = [stream_of(empty_raw()), says("never")]
    call = Call()
    call.refuses = 1, REVOKED
    await refused(wire.NodeRevoked, call, turn(stream=stream))
    assert len(codes.one.chat_bodies) == call.posted == 1


async def test_the_request_without_cache_markers_is_announced_too(codes):  # noqa: F811
    refusal = {"error": {"code": "bad", "message": "cache_control is not allowed"}}
    codes.one.chat = [json_of(refusal, 400), says("x")]
    call = Call()
    await node_code.run(call, turn(messages=[{"role": "system", "content": "Be brief."}, HI]))
    assert call.posted == len(codes.one.chat_bodies) == 2
    assert runtime("one").route.backend.markers is False  # remembered for the account, not for this turn alone


async def test_another_login_that_comes_while_the_turn_waits_gets_nothing(codes):  # noqa: F811
    """The person signs in as somebody else between the empty reply and the second request."""
    async def then_other(request, body):
        codes.who["one"] = "other@example.com"
        codes.one.log_in(runtime("one").route.auth)
        return await stream_of(empty_raw())(request, body)

    codes.one.chat = [then_other, says("never")]
    call = Call()
    await refused(wire.NodeRevoked, call, turn())
    assert len(codes.one.chat_bodies) == call.posted == 1


@BOTH
@pytest.mark.parametrize("same", [True, False])
async def test_the_token_after_a_401_is_the_accounts_own_too(codes, same, stream):  # noqa: F811
    await node_code.run(Call(), turn(stream=stream))
    codes.one.access.clear()
    if same:
        await node_code.run(Call(), turn(stream=stream))
        assert len(codes.one.chat_bodies) == 2 and codes.one.refreshes == 1
        return
    codes.who["one"] = "other@example.com"
    await refused(wire.NodeRevoked, Call(), turn(stream=stream))
    assert len(codes.one.chat_bodies) == 1 and codes.one.refreshes == 1


# -- whether the account may be used ---------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize(("why", "kind"), [("signed out", wire.NodeSignedOut), ("unverified", wire.NodeUnverified),
                                           ("someone else", wire.NodeRevoked)])
async def test_a_login_that_is_not_the_granted_one_is_not_used(codes, why, kind, stream):  # noqa: F811
    await spoil(codes, "one", why)
    call = Call()
    error = await refused(kind, call, turn(stream=stream, automatic=False))
    assert codes.one.chat_bodies == [] and call.sent == [] and "@" not in error.message


async def test_an_account_that_somebody_signs_in_to_or_that_is_gone_is_not_available(codes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(SIGNINS, "waits", lambda account: account == CODE_A)
    await refused(wire.NodeUnavailable, Call(), turn())
    monkeypatch.undo()
    await refused(wire.NodeUnavailable, Call("code-dddddddddddd"), turn())
    group(off=(CODE_A,))
    error = await refused(AccountDisabled, Call(), turn())
    assert "disabled" in error.message and codes.one.chat_bodies == []


async def test_its_own_reserve_counts_for_automatic_turns_alone(codes):  # noqa: F811
    left(ID_A, 15.0)
    call = Call()
    await refused(wire.NodeReserve, call, turn())
    assert codes.one.chat_bodies == [] and call.sent == []
    await node_code.run(Call(), turn(automatic=False))
    use(code_mode="off", code_reserve=10)
    await node_code.run(Call(), turn())
    RUNTIMES._web[ID_A].usage.parts.clear()  # not known: the main's decision stands
    await node_code.run(Call(), turn())
    assert len(codes.one.chat_bodies) == 3


@pytest.mark.parametrize("automatic", [True, False])
async def test_a_limit_that_is_known_costs_no_request(codes, automatic):  # noqa: F811
    codes.one.chat = [out(500), says("never")]
    first = await refused(QuotaExhausted, Call(), turn(automatic=automatic))
    call = Call()
    error = await refused(QuotaExhausted, call, turn(automatic=automatic))
    assert first.posted and not error.posted and error.recovers_at == pytest.approx(first.recovers_at, abs=1)
    assert len(codes.one.chat_bodies) == 1 and call.sent == []
    runtime("one").route.state.clear()
    codes.one.chat = [slow(60)]
    await refused(QwenError, Call(), turn(automatic=automatic))
    assert not (await refused(QwenError, Call(), turn(automatic=automatic))).posted and len(codes.one.chat_bodies) == 2


# -- the default login --------------------------------------------------------------------------------------------
# account_runtime.SharedCode and the grant are real here.


class Held(Call):
    """A call that holds a grant of the store, as node_peer's."""

    def __init__(self, rev: str) -> None:
        super().__init__("default")
        self.found = store.check(TOKEN, "use", *PLAIN, rev)

    async def still(self) -> None:
        await asyncio.to_thread(store.still, self.found)


@pytest.fixture
async def held(codes, qwen):  # noqa: F811
    """The default login is ME's, and it is granted."""
    callbacks = list(store._callbacks)
    pair_store.mutate(lambda data: data.update(BIND, inbound=[PAIR], outbound=[]))
    qwen.sign_in(ME)
    await qwen.code.confirm()
    grant = await asyncio.to_thread(give, use=[PLAIN])
    assert node_code.limits(qwen.code) == ()  # a status has seen the login
    yield Held(grant.use.rev)
    store._callbacks[:] = callbacks


@BOTH
async def test_the_default_login_answers_when_it_is_granted(codes, qwen, held, stream):  # noqa: F811
    await node_code.run(held, turn(stream=stream))
    assert posts(qwen) == [router.CODE.auth.load().access_token] and held.posted == 1
    assert isinstance(held.sent[-1], wire.CodeDone) and codes.one.chat_bodies == []
    everything = b"".join(map(wire.frame, held.sent)).decode()
    assert "SECRET" not in everything and "@example.com" not in everything


@BOTH
@pytest.mark.parametrize("limited", [False, True])
async def test_another_default_login_is_not_used_and_its_limit_is_not_told(qwen, held, limited, stream):  # noqa: F811
    qwen.sign_in(OTHER)
    if limited:
        router.CODE.state.exhausted_until = time.time() + 500
    error = await refused(wire.NodeRevoked, held, turn(stream=stream))
    assert posts(qwen) == [] and held.sent == [] and "@" not in error.message


@BOTH
@pytest.mark.parametrize(("why", "kind"), [("silent", wire.NodeUnverified), ("signed out", wire.NodeSignedOut)])
async def test_a_default_login_that_nobody_vouches_for_is_not_used(qwen, held, why, kind, stream):  # noqa: F811
    if why == "silent":
        qwen.sign_in(None)
    else:
        await router.CODE.auth.logout()
    await refused(kind, held, turn(stream=stream))
    assert posts(qwen) == [] and held.sent == []


@pytest.mark.parametrize("then", [ME, OTHER, None])
async def test_the_default_login_after_a_401_is_the_granted_one_too(qwen, held, then):  # noqa: F811
    token = router.CODE.auth.load().access_token
    qwen.access.discard(token)
    qwen.email = then  # whose the renewed one is
    if then == ME:
        await node_code.run(held, turn())
        assert len(posts(qwen)) == 2
        return
    await refused(wire.NodeUnverified, held, turn())
    assert posts(qwen) == [token]


async def test_the_limits_of_a_default_login_are_told_once_it_is_known(qwen, held):  # noqa: F811
    router.CODE.state.exhausted_until = until = time.time() + 500
    assert node_code.limits(qwen.code) == (wire.Limit("code_quota", until=until),)
    qwen.sign_in(OTHER)
    assert node_code.limits(qwen.code) == () and node_code.weekly_left(qwen.code) is None


async def test_a_limit_that_another_default_login_met_is_not_the_granted_ones(codes, qwen, held):  # noqa: F811
    """The route keeps it when the granted login comes back. Asked again, Qwen may say the very same of this one."""
    qwen.sign_in(OTHER)
    until = float(int(time.time()) + 500)
    router.CODE.state.exhausted_until, router.CODE.state.cooldown_until = until, until + 1  # by a turn of this computer
    await qwen.code.confirm()
    assert node_code.limits(qwen.code) == ()
    qwen.sign_in(ME)
    await qwen.code.confirm()
    assert node_code.limits(qwen.code) == ()
    qwen.chat = [json_of({"error": {"code": "insufficient_quota", "message": "used up", "quota": {"reset_at": until}}}, 402), says("never")]
    assert (await refused(QuotaExhausted, held, turn())).posted
    assert node_code.limits(qwen.code) == (wire.Limit("code_quota", until=until),)
    assert not (await refused(QuotaExhausted, held, turn())).posted and len(posts(qwen)) == 1
    await router.CODE.auth.refresh()  # the same login with a new token
    assert node_code.limits(qwen.code) == ()
    await qwen.code.confirm()
    assert node_code.limits(qwen.code) == (wire.Limit("code_quota", until=until),)


async def test_a_default_login_that_comes_while_the_grant_is_read_tells_nothing(qwen, held):  # noqa: F811
    real = held.still

    async def still() -> None:
        await real()
        qwen.sign_in(OTHER)
        await qwen.code.confirm()
        usage = qwen.code.route.web.usage
        usage.parts, usage.parts_at = {"agent": {"remaining_percent": 5}}, {"agent": usage._clock()}

    held.still = still
    await refused(wire.NodeUnverified, held, turn())  # and not that it is at the reserve
    assert posts(qwen) == [] and held.sent == []


@pytest.mark.parametrize("chrome", [ME, OTHER, None])
async def test_the_weekly_percent_of_the_default_login_comes_from_the_same_login_alone(qwen, held, week, chrome):  # noqa: F811
    node_code.refresh(qwen.code, Chrome(chrome) if chrome else None)
    await node_code._looks["default"]
    assert node_code.weekly_left(qwen.code) == (40 if chrome == ME else None)  # never the 77 of the default account
    use(code_mode="off", code_reserve=50)
    if chrome == ME:
        await refused(wire.NodeReserve, held, turn())
        assert posts(qwen) == []
    await node_code.run(held, turn(automatic=False))
    assert len(posts(qwen)) == 1


# -- ends in the middle -----------------------------------------------------------------------------------------


@BOTH
async def test_a_turn_that_is_cancelled_closes_the_gateway_stream(codes, stream):  # noqa: F811
    started, closed = asyncio.Event(), asyncio.Event()
    codes.one.chat = [held_open(sse_bytes([ROLE, chunk({"reasoning_content": "hm"})]).removesuffix(DONE), started, closed)]
    running = asyncio.ensure_future(node_code.run(Call(), turn(stream=stream)))
    await asyncio.wait_for(started.wait(), 10)
    await asyncio.sleep(0.05)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.wait_for(closed.wait(), 3)  # not the 5 s the gateway goes on for
    assert len(codes.one.chat_bodies) == 1


# -- tools of the device ------------------------------------------------------------------------------------------


@BOTH
async def test_calls_are_kept_before_the_main_sees_them(codes, stream, monkeypatch):  # noqa: F811
    from qwen_proxy.providers.scope import request_scope

    tool = {"type": "function", "function": {"name": "get_time", "parameters": {"type": "object", "properties": {"tz": {"type": "string"}}}}}
    host = wire.HostTools("c" * 32, "Flow Z13", None, (wire.HostTool("get_time", "clock", "get_time", "d" * 64),))
    call, kept = Call(), []

    def emitted(of, asked, calls):
        assert of is call and asked == host
        assert "call_1" not in json.dumps([getattr(e, "data", None) or getattr(e, "value", None) for e in call.sent])
        kept.extend(calls)

    monkeypatch.setattr(node_tools, "emitted", emitted)
    codes.one.chat = [stream_of(sse_bytes(TOOL_EVENTS))]
    with request_scope("c" * 32, "", None):  # node_peer enters it for a scoped turn
        await node_code.run(call, turn(stream=stream, tools=[tool], host=host))
    assert [(c.id, c.name, c.arguments) for c in kept] == [("call_1", "get_time", {"tz": "UTC"})]
    assert call.sent[-1].tool_calls == ("call_1",)


# -- the status ------------------------------------------------------------------------------------------------------


async def test_what_a_status_says_of_the_account(codes):  # noqa: F811
    it = runtime("one")
    assert node_code.weekly_left(it) is None and node_code.limits(it) == ()  # nobody asked yet whose login it is
    node_code.refresh(it)
    await wait_for(lambda: node_code.weekly_left(it) == 80.0)
    ends = float(int(time.time()) + 500)
    left(ID_A, 15.0)
    RUNTIMES._web[ID_A].usage.parts["agent"]["resets_at"] = datetime.fromtimestamp(ends, timezone.utc).isoformat()
    it.route.state.exhausted_until, it.route.state.cooldown_until = ends + 1, ends + 2
    assert node_code.limits(it) == (wire.Limit("code_quota", until=ends + 1), wire.Limit("code_rate", until=ends + 2),
                                    wire.Limit("reserve", until=ends))
    assert codes.one.chat_bodies == []


async def test_a_weekly_percent_that_is_old_is_read_again_for_the_status(codes, world):  # noqa: F811
    it = runtime("one")
    await it.confirm()
    usage, read = RUNTIMES._web[ID_A].usage, []
    usage.read_at = usage.parts_at["agent"] = time.monotonic() - 1000

    async def reading(transport, token, *, refresh):
        read.append(transport)

    usage.read = reading
    node_code.refresh(it)
    await wait_for(lambda: read == [world.a])
