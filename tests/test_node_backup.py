"""The backup model on the accounts of other devices (rotation.Turn ``after``, server/moving.py, QWEN_PROXY_ROTATE_BACKUP_DEVICES), and the
whole order of a turn over Qwen Code and web chat, here and there, by the API and by ask_qwen. The worlds and fakes are those of
test_node_routing (web) and test_node_code_order (Qwen Code). Not here: two computers, Qwen."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest

import node_hostile
from account_fakes import BASE, CODE_A, ID_A, browser_account, configure
from qwen_proxy import captcha, rotation
from qwen_proxy.accounts import BROWSER, CODE, DEFAULT, Group
from qwen_proxy.errors import CaptchaRequired, ModelQuotaExhausted, QwenBlocked, QwenError, UpstreamRejected, WafBlocked
from qwen_proxy.mcp.agent import HttpStatusError
from qwen_proxy.mcp.server import QwenTools
from qwen_proxy.nodes import client, store, wire
from qwen_proxy.rotation import Ask, Member, Rules, Trouble, Turn
from qwen_proxy.usage import USAGE
from test_b_browser import quiet_captcha  # noqa: F401 (autouse fixture)
from test_b_captcha import FakePage
from test_code_moving import CODE_C, codes, out, says  # noqa: F401 (fixture: codes)
from test_handoff import NEWEST, limited, past
from test_integration_chat import frames, qwen_sse
from test_moving import BOTH, ask, error, row, said, talk, use, world  # noqa: F401 (fixture: world)
from test_moving_start import until
from test_node_code_order import DEVICE, main
from test_node_code_order import device  # noqa: F401 (fixture)
from test_node_routing import (  # noqa: F401 (fresh: autouse)
    INJECTED, STRONG, SWITCH, THEIRS, TWICE, WEAK, Z13, Device, at_home, fresh, limit, pair, prompts, writes_summaries,
)
from test_rotate_default import windows

OTHER = "qwen3.7-plus"
ORDER = [f"mac code {STRONG}", f"z13 code {STRONG}", f"mac {STRONG}", f"z13 {STRONG}", f"mac {WEAK}", f"z13 {WEAK}"]
WEB_ORDER = [f"mac {STRONG}", f"z13 {STRONG}", f"mac {WEAK}", f"z13 {WEAK}"]
CODE_THERE, WEB_THERE = store.member_id(DEVICE, CODE, CODE_C), store.member_id(DEVICE, BROWSER, DEFAULT)


# -- the whole order --------------------------------------------------------------------------------------------------


@pytest.fixture
async def order(world, codes, device, monkeypatch):  # noqa: F811
    """A Qwen Code and a web account here, and one of each on a Flow Z13. ``answers(n)``: the n-th of ORDER is the first that can."""
    trace: list[str] = []
    far = Device(trace)
    by_code, real = device.stream, world.a.stream

    async def answer(node):
        state, code = device.answer(node)
        _, chat = await far.status(node)
        return state, replace(chat, use=code.use, accounts=(*code.accounts, *chat.accounts))

    async def stream(where, body, reader):
        source = by_code if body["node"]["op"] == "code" else far.stream
        async for frame in source(where, body, reader):
            yield frame

    async def here(path, payload, *, token=None):
        trace.append(f"mac {payload['model']}")
        async for chunk in real(path, payload, token=token):
            yield chunk

    def traced(name: str, handler):
        async def run(request, body):
            trace.append(f"{name} code {body['model']}")
            return await handler(request, body)
        return run

    def answers(n: int) -> None:
        codes.one.chat = [traced("mac", says("answer 1") if n == 1 else out())]
        codes.three.chat = [traced("z13", says("answer 2") if n == 2 else out())]
        world.a.replies = [qwen_sse("answer 3")] if n == 3 else [limited(STRONG), qwen_sse("answer 5") if n == 5 else limited(WEAK)]
        far.out = {STRONG} if n > 4 else set()

    monkeypatch.setattr(client._Node, "_answer", answer)
    monkeypatch.setattr(client, "stream", stream)
    monkeypatch.setattr(world.a, "stream", here)
    main(ID_A)
    store.set_members([{"device": DEVICE, "kind": kind, "account": account, "group": "office", "position": None}
                       for kind, account in ((CODE, CODE_C), (BROWSER, DEFAULT))])
    use(code_mode="prefer", **SWITCH)
    world.answers, world.trace, world.far = answers, trace, far
    return world


@BOTH
@pytest.mark.parametrize("n", range(1, 7))
async def test_every_method_on_all_computers_before_the_next_and_then_the_weaker_model(order, codes, device, n, stream):  # noqa: F811
    order.answers(n)
    reply = await ask(order, *talk("q"), stream=stream)
    text = reply.text if n < 3 else said(reply)
    assert (f"answer {n}" if n not in (4, 6) else "z13-") in text and order.trace == ORDER[:n]
    account = (CODE_A, CODE_THERE, ID_A, WEB_THERE, ID_A, WEB_THERE)[n - 1]
    assert row()["account"] == account and row()["model_used"] == (STRONG if n < 5 else WEAK)
    # How often each was asked, at both ends.
    assert (len(codes.one.chat_bodies), len(codes.three.chat_bodies), len(order.a.sent), len(order.far.turns)) == (
        1, min(1, n - 1), (n >= 3) + (n >= 5), (n >= 4) + (n >= 6))
    assert len(device.turns) == len(codes.three.chat_bodies) and order.b.sent == order.default.calls == []
    if n == 6:
        assert [(m["to"], m.get("backup", False)) for m in row()["moves"]] == [
            (CODE_THERE, False), (WEB_THERE, False), (ID_A, True), (WEB_THERE, True)]
        assert [(t.chat.model, t.sends) for t in order.far.turns] == [(STRONG, 7), (WEAK, 5)]                  # one budget for all


def tools(world) -> QwenTools:  # noqa: F811
    async def http(method: str, url: str, payload: dict | None, timeout: float) -> dict:
        reply = await world.http.request(method, url.removeprefix(BASE), json=payload)
        if reply.status_code >= 300:
            raise HttpStatusError(reply.status_code, reply.json()["error"]["message"])
        return reply.json()

    return QwenTools(url=BASE, http=http)


@pytest.mark.parametrize("flags", [{}, {"thinking": True}], ids=["plain", "thinking"])
@pytest.mark.parametrize("n", range(1, 7))
async def test_ask_qwen_goes_the_same_way(order, n, flags):
    order.answers(n)
    text = await tools(order).ask_qwen("q", **flags)
    assert (f"answer {n}" if n not in (4, 6) else "z13-") in text and order.trace == ORDER[:n]
    assert all(t.chat.reasoning_effort == "high" for t in order.far.turns) or not flags


@pytest.mark.parametrize("n", range(3, 7))
async def test_ask_qwen_with_search_starts_at_the_web_chat(order, codes, n):  # noqa: F811
    """Qwen Code has no web search."""
    order.answers(n)
    text = await tools(order).ask_qwen("q", search=True)
    assert (f"answer {n}" if n not in (4, 6) else "z13-") in text and order.trace == ORDER[2:n]
    assert codes.one.chat_bodies == [] and {t.chat.chat_type for t in order.far.turns} <= {"search"}


# -- the last step ------------------------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("home", [None, "mac", "z13"])
async def test_the_weaker_model_goes_on_to_the_device_when_it_is_out_here_too(monkeypatch, home, stream):
    async with pair(monkeypatch, **SWITCH) as it:
        messages = await at_home(it, home, stream)
        it.default.out, it.z13.out = {STRONG, WEAK}, {STRONG}
        reply = await ask(it, *messages, stream=stream)
        first = [f"z13 {STRONG}", f"mac {STRONG}"] if home == "z13" else [f"mac {STRONG}", f"z13 {STRONG}"]
        assert said(reply).startswith("z13-") and it.trace == [*first, f"mac {WEAK}", f"z13 {WEAK}"]
        final = frames(reply.text)[-2] if stream else reply.json()
        assert (final["qwen_model"], final["qwen_account"], reply.headers["X-Qwen-Account" if not stream else "X-Qwen-Backend"]
                if not stream else Z13) == (WEAK, Z13, Z13)
        last = row()["moves"][-1]
        assert (last["from"], last["to"], last["event"], last["backup"]) == (DEFAULT, Z13, "model_limit", True)
        assert it.z13.turns[-1].chat.messages[-1] == messages[-1] and len(it.z13.turns[-1].chat.messages) == len(messages)
        # All of that is known now, by account and model: one send, and what works again is used again.
        it.trace.clear()
        it.z13.met = {STRONG}
        assert said(await ask(it, *talk("other"), stream=stream)).startswith("z13-") and it.trace == [f"z13 {WEAK}"]
        it.z13.met, it.z13.out = {WEAK}, {WEAK}
        client.clear()
        it.trace.clear()
        assert said(await ask(it, *talk("third"), stream=stream)).startswith("z13-") and it.trace == [f"z13 {STRONG}"]


@BOTH
@pytest.mark.parametrize("devices", [True, False], ids=["on", "off"])
async def test_a_limit_of_the_whole_account_here(monkeypatch, devices, stream):
    async with pair(monkeypatch, rotate_backup_devices=devices, **SWITCH) as it:
        it.default.chat_out, it.z13.out = True, {STRONG}
        reply = await ask(it, *talk("1"), stream=stream)
        if devices:
            assert said(reply).startswith("z13-") and it.trace == [f"mac {STRONG}", f"z13 {STRONG}", f"z13 {WEAK}"]
        else:
            assert error(reply)["code"] in ("quota_exhausted", "model_quota_exhausted") and it.trace == [f"mac {STRONG}", f"z13 {STRONG}"]


@BOTH
@pytest.mark.parametrize("why", ["off", "no rule", "not at a limit", "no rotation"])
async def test_the_device_gets_no_weaker_model(monkeypatch, why, stream):
    more = {"off": {"rotate_backup_devices": False, **SWITCH}, "no rule": {}, "not at a limit": {"fallback_on": "refusal", **SWITCH},
            "no rotation": {"rotate": False, **SWITCH}}[why]
    async with pair(monkeypatch, **more) as it:
        it.default.out, it.z13.out = {STRONG, WEAK}, {STRONG}
        reply = error(await ask(it, *talk("1"), stream=stream))
        assert reply["code"] == "model_quota_exhausted" and f"z13 {WEAK}" not in it.trace


@BOTH
async def test_with_nobody_left_the_limit_is_that_of_the_model_asked_for(monkeypatch, stream):
    async with pair(monkeypatch, **SWITCH) as it:
        it.default.out = it.z13.out = {STRONG, WEAK}
        reply = error(await ask(it, *talk("1"), stream=stream))
        assert it.trace == WEB_ORDER and (reply["code"], reply["model"]) == ("model_quota_exhausted", STRONG)
        assert "default until" in reply["message"] and "Flow Z13 (default) until" in reply["message"]
        it.trace.clear()
        it.z13.met = {STRONG, WEAK}
        assert error(await ask(it, *talk("2"), stream=stream))["code"] == "model_quota_exhausted" and it.trace == []


@BOTH
@pytest.mark.parametrize("where", ["here", "there"])
async def test_another_failure_of_the_weaker_model_is_the_answer(monkeypatch, where, stream):
    """Not a limit: nobody else is asked. Here the client tells it as the limit of the model asked for, as it does alone."""
    async with pair(monkeypatch, "two", group="office", position=1, **SWITCH) as it:
        it.a.out, it.b.out, it.z13.out = {STRONG} if where == "here" else {STRONG, WEAK}, {STRONG}, {STRONG}
        if where == "here":
            real = it.a.stream

            async def fails(path, payload, *, token=None):
                async for chunk in real(path, payload, token=token):
                    if payload["model"] == WEAK:
                        raise UpstreamRejected("went wrong", status=400)
                    yield chunk

            it.a.stream = fails
        else:
            frames_of = it.z13._frames

            def fails(turn):
                if turn.chat.model == WEAK:
                    return iter((wire.Accepted(), wire.Posted(WEAK), wire.Failed(QwenError("went wrong", status=500), True)))
                return frames_of(turn)

            it.z13._frames = fails
        told = error(await ask(it, *talk("1"), stream=stream))
        assert told["code"] == "model_quota_exhausted" if where == "here" else "went wrong" in told["message"]
        assert {line for line in it.trace if line.endswith(WEAK)} == ({f"a {WEAK}"}) and f"b {WEAK}" not in it.trace
        assert sum(t.chat.model == WEAK for t in it.z13.turns) == (where == "there")


@BOTH
@pytest.mark.parametrize("cut", ["before posted", "after posted"])
async def test_a_weaker_turn_that_may_be_with_qwen_goes_nowhere_else(monkeypatch, cut, stream):
    async with pair(monkeypatch, "two", group="office", position=1, **SWITCH) as it:
        it.a.out, it.b.out, it.z13.out = {STRONG, WEAK}, {STRONG}, {STRONG}
        it.z13.met = {STRONG}
        it.z13.cut = cut
        assert error(await ask(it, *talk("1"), stream=stream))["code"] == "upstream_error"
        assert [t.chat.model for t in it.z13.turns] == [WEAK] and f"b {WEAK}" not in it.trace


# -- who is asked, and in which order --------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("position", [1, None])
async def test_the_other_accounts_here_take_part_in_the_order_of_the_list(monkeypatch, position, stream):
    async with pair(monkeypatch, "two", group="office", position=position, **SWITCH) as it:
        it.a.out, it.z13.out, it.b.out = {STRONG, WEAK}, {STRONG, WEAK}, {STRONG}
        assert said(await ask(it, *talk("1"), stream=stream)).startswith("b-")
        strong = [f"a {STRONG}", f"z13 {STRONG}", f"b {STRONG}"] if position == 1 else [f"a {STRONG}", f"b {STRONG}", f"z13 {STRONG}"]
        assert it.trace == [*strong, f"a {WEAK}", *([f"z13 {WEAK}"] if position == 1 else []), f"b {WEAK}"]
        assert row()["moves"][-1]["to"] != ID_A and row()["moves"][-1]["backup"] and row()["model_used"] == WEAK


@BOTH
@pytest.mark.parametrize("group", ["Elsewhere", None], ids=["in no list", "in another list"])
async def test_without_an_account_of_a_device_in_the_list_they_do_not(monkeypatch, group, stream):
    async with pair(monkeypatch, "two", group=group, **SWITCH) as it:
        it.a.out, it.b.out = {STRONG, WEAK}, {STRONG}
        assert error(await ask(it, *talk("1"), stream=stream))["code"] == "model_quota_exhausted"
        assert it.trace == [f"a {STRONG}", f"b {STRONG}", f"a {WEAK}"]


@BOTH
async def test_a_qwen_code_account_of_a_device_alone_changes_nothing(monkeypatch, stream):
    async with pair(monkeypatch, "two", group="office", **SWITCH) as it:
        store.set_members([{"device": DEVICE, "kind": CODE, "account": CODE_C, "group": "office", "position": None}])
        it.a.out, it.b.out = {STRONG, WEAK}, {STRONG}
        assert error(await ask(it, *talk("1"), stream=stream))["code"] == "model_quota_exhausted"
        assert it.trace == [f"a {STRONG}", f"b {STRONG}", f"a {WEAK}"]


@BOTH
async def test_several_backup_models_first_all_here_and_then_all_there(monkeypatch, stream):
    async with pair(monkeypatch, fallback_models=f"{STRONG}={WEAK},{OTHER}") as it:
        it.z13.account = {"models": tuple(wire.Model(m, 1_000_000, 1000) for m in (STRONG, WEAK, OTHER))}
        it.default.out, it.z13.out = {STRONG, WEAK, OTHER}, {STRONG, WEAK}
        reply = await ask(it, *talk("1"), stream=stream)
        assert said(reply).startswith("z13-") and row()["model_used"] == OTHER
        assert it.trace == [f"mac {STRONG}", f"z13 {STRONG}", f"mac {WEAK}", f"mac {OTHER}", f"z13 {WEAK}", f"z13 {OTHER}"]


@BOTH
async def test_a_list_with_nothing_but_a_device(monkeypatch, stream):
    async with pair(monkeypatch, "the second is off", group="office", **SWITCH) as it:
        configure(browser_account(ID_A, "one", 9301, enabled=False), groups=(Group("office", (ID_A,), other_projects=True),))
        it.z13.out = {STRONG}
        reply = await ask(it, *talk("1"), stream=stream)
        assert said(reply).startswith("z13-") and it.trace == [f"z13 {STRONG}", f"z13 {WEAK}"] and row()["model_used"] == WEAK


@BOTH
async def test_a_device_that_refused_is_not_asked_for_the_weaker_model(monkeypatch, stream):
    async with pair(monkeypatch, **SWITCH) as it:
        it.default.out, it.z13.refuses = {STRONG, WEAK}, wire.NodeBusy("too many turns")
        reply = error(await ask(it, *talk("1"), stream=stream))
        assert "Flow Z13 (default) is busy" in reply["message"] and len(it.z13.turns) == 1


@BOTH
async def test_a_captcha_here_and_the_limit_there(monkeypatch, stream):
    async with pair(monkeypatch, rotate_captcha="now", **SWITCH) as it:
        async def captcha(path, payload, *, token=None):
            it.trace.append(f"mac {payload['model']}")
            exc = CaptchaRequired("a captcha waits")
            exc.taken = False
            raise exc
            yield

        it.default.stream, it.z13.out = captcha, {STRONG}
        assert said(await ask(it, *talk("1"), stream=stream)).startswith("z13-")
        assert it.trace == [f"mac {STRONG}", f"z13 {STRONG}", f"z13 {WEAK}"]


@BOTH
@pytest.mark.parametrize("rule", ["now", "wait", "never"])
async def test_a_captcha_that_waits_here_while_the_device_is_known_to_be_out(monkeypatch, rule, stream):
    async with pair(monkeypatch, rotate_captcha=rule, rotate_captcha_wait=30, **SWITCH) as it:
        it.state.captcha._waiters, it.z13.met = 1, {STRONG}                            # it is as old as the rule allows
        reply = said(await ask(it, *talk("1"), stream=stream))
        assert reply.startswith("default-" if rule == "never" else "z13-")
        assert it.trace == [f"mac {STRONG}" if rule == "never" else f"z13 {WEAK}"]


@BOTH
async def test_a_fresh_turn_during_a_captcha_redraw_stays_away(monkeypatch, stream):
    async with pair(monkeypatch, rotate_captcha="wait", rotate_captcha_wait=30, **SWITCH) as it:
        state, page, reads = it.state.captcha, FakePage(["puzzle"]), []

        async def see(expression, **kwargs):
            assert expression == captcha._VISIBLE_JS
            if asyncio.current_task() is not state._keeper:
                reads.append(1)
                if len(reads) == 1:
                    return None                                                       # one look during a redraw
            return "puzzle"

        page.evaluate = see
        state.begin()
        state.hand_to_human()
        state.keep(page, "puzzle")
        state.end("left")
        monkeypatch.setattr(state, "_clock", lambda: time.time() + 31)
        try:
            reply = await ask(it, *talk("fresh"), stream=stream)
            assert said(reply).startswith("z13-") and it.trace == [f"z13 {STRONG}"]
            assert reads and state.pending and state.kept
        finally:
            state.forget()


@BOTH
async def test_a_captcha_solved_a_moment_ago_does_not_keep_the_weaker_model_from_here(monkeypatch, stream):
    """The turn that waited sees first that it is gone; the keeper looks up to 0.25 s later, here once the turn is over."""
    async with pair(monkeypatch, rotate_captcha="wait", rotate_captcha_wait=30, **SWITCH) as it:
        page, state, gone, real = FakePage(["puzzle"]), it.state.captcha, 0.0, it.default.stream
        monkeypatch.setattr(state, "_clock", lambda: time.time() + gone)
        late = asyncio.Event()

        async def see(expression, **kwargs):
            assert expression == captcha._VISIBLE_JS
            if page.script == [None] and asyncio.current_task() is state._keeper:
                await late.wait()
            return page.script[0]

        async def meets(path, payload, *, token=None):
            if payload["model"] == STRONG:
                await captcha.wait_for_human(page)
            async for chunk in real(path, payload, token=token):
                yield chunk

        page.evaluate = see
        it.default.stream, it.default.out, it.z13.out = meets, {STRONG}, {STRONG}
        turn = asyncio.ensure_future(ask(it, *talk("1"), stream=stream))
        await until(lambda: state.kept)
        page.script, gone = [None], 31.0
        assert said(await turn).startswith("default-") and it.trace == [f"mac {STRONG}", f"z13 {STRONG}", f"mac {WEAK}"]
        assert state.pending                                                          # for everybody else until the keeper looked
        late.set()
        await until(lambda: not state.pending)
        assert state.last_outcome == "solved"


@BOTH
@pytest.mark.parametrize("devices", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("rule", ["now", "wait", "never"])
async def test_a_captcha_that_waits_there_while_this_computer_is_known_to_be_out(monkeypatch, rule, devices, stream):
    async with pair(monkeypatch, rotate_captcha=rule, rotate_backup_devices=devices, **SWITCH) as it:
        messages = await at_home(it, "z13", stream)
        turns = len(it.z13.turns)
        USAGE.note_model_limit(limit())
        it.z13.account = {"captcha": True}
        if rule == "wait":  # nobody solves it there while that device waits
            it.z13.posts, it.z13.ends = False, wire.Failed(CaptchaRequired("not solved"), False)
        assert said(await ask(it, *messages, stream=stream)).startswith("z13-" if rule == "never" else "default-")
        assert it.trace == [f"z13 {STRONG}" if rule == "never" else f"mac {WEAK}"]
        assert [t.captcha[0] for t in it.z13.turns[turns:]] == ([] if rule == "now" else [rule])


@BOTH
@pytest.mark.parametrize("listed", [True, False], ids=["a device in the list", "none"])
async def test_what_a_captcha_met_in_a_turn_is_told(monkeypatch, listed, stream):
    """On the second account here, which nobody but a backup model could take the turn from: only a list with a device has that way."""
    async with pair(monkeypatch, "two", group="office" if listed else None, rotate_captcha="now", **SWITCH) as it:
        it.a.out, it.z13.met, rules = {STRONG}, {STRONG}, []
        real = it.b.stream

        async def asks(path, payload, *, token=None):
            rules.append(captcha.LEAVES.get()(True))
            async for chunk in real(path, payload, token=token):
                yield chunk

        it.b.stream = asks
        assert said(await ask(it, *talk("1"), stream=stream)).startswith("b-") and rules == ["now" if listed else None]


@pytest.mark.parametrize("exc", [QwenBlocked(INJECTED, retry_after=60.0), CaptchaRequired(INJECTED), WafBlocked(INJECTED)],
                         ids=["block", "captcha", "firewall"])
async def test_a_block_or_captcha_there_is_not_told_in_its_words(monkeypatch, exc):
    async with pair(monkeypatch, "the second is off", group="office") as it:
        configure(browser_account(ID_A, "one", 9301, enabled=False), groups=(Group("office", (ID_A,), other_projects=True),))
        data = wire.encode_error(exc, sent=False) | {"message": INJECTED, "said": INJECTED}
        it.z13.stream = node_hostile.Evil([{"e": "error", "error": data}], whole=True).stream
        reply = await ask(it, *talk("1"))
        told = error(reply)["message"]
        assert reply.status_code >= 500 and "Chrome of account Flow Z13 (default)" in told and "DEVICE-SAID" not in reply.text


@BOTH
async def test_the_line_that_names_the_backup(monkeypatch, stream):
    async with pair(monkeypatch, fallback_note=True, **SWITCH) as it:
        it.default.out, it.z13.out = {STRONG, WEAK}, {STRONG}
        reply = await ask(it, *talk("1"), stream=stream)
        assert said(reply).startswith("z13-") and reply.text.count(f"[{WEAK} answered instead of {STRONG}: rate_limit]") == 1


@BOTH
async def test_the_summary_of_a_device_goes_along_only_there(monkeypatch, stream):
    async with pair(monkeypatch, **SWITCH) as it:
        windows(it.state)
        it.z13.context = 1
        it.default.out, it.z13.out = {STRONG, WEAK}, {STRONG}
        writes_summaries(it)
        assert said(await ask(it, *past(9), NEWEST, stream=stream)).startswith("z13-")
        assert [t.chat.model for t in it.z13.turns] == [STRONG, WEAK]
        assert "z13 summary" in it.trace and "z13 summary" not in it.trace[it.trace.index(f"z13 {STRONG}"):]        # one for both
        assert all(t.handoff.known.text == THEIRS.strip() for t in it.z13.turns) and THEIRS[:17] not in prompts(it.default)


@pytest.mark.parametrize("sees", [True, False], ids=["registered", "not registered"])
async def test_a_tool_run_on_the_weaker_model_of_a_device(monkeypatch, sees):
    async with pair(monkeypatch, **SWITCH) as it:
        evil = node_hostile.Evil(node_hostile.web([("c1", node_hostile.TOOL)]), node_hostile.web(text="done"))
        it.default.out, it.z13.met, it.z13.servers, it.z13.stream = {STRONG, WEAK}, {STRONG}, ("clock",), evil.stream
        mac = node_hostile.Mac()
        result = await node_hostile.agent_run(it.http, mac, sees=sees)
        if sees:
            assert (result.stopped, result.answer) == ("final", "done"), result.error
            assert evil.asked == ["c1"] and mac.ran == []
            assert result.skipped and all("is at its Qwen4-max limit until " in line for line in result.skipped)
        else:
            assert result.stopped == "error" and len(evil.replies) == 2 and evil.asked == mac.ran == []


# -- rotation alone ---------------------------------------------------------------------------------------------------------


def test_what_the_further_attempts_are():
    a, b, far = Member("a", "a"), Member("b", "b"), Member("far", "far", remote=True)
    out_of: dict[tuple[Member, str], ModelQuotaExhausted] = {}

    def look(member: Member, ask: Ask) -> Trouble | None:
        found = out_of.get((member, ask.model))
        return None if found is None else Trouble("model_limit", found, found.recovers_at)

    def meets(member: Member, model: str, at: float) -> ModelQuotaExhausted:
        out_of[member, model] = ModelQuotaExhausted(f"{model} is out on {member.label}", model=model, recovers_at=at)
        return out_of[member, model]

    turn = Turn("g", [a, far, b], Ask(STRONG, backup=True), Rules(True), look=look, backup_on=a, backups=(WEAK,), after=(far, b))
    for member in (a, far, b):
        assert turn.next() is member and turn.may_leave(meets(member, STRONG, TWICE + 900))
    assert turn.next() is a and turn.backup and not turn.further and turn.ask.model == STRONG
    meets(a, WEAK, TWICE + 600)
    told_here = ModelQuotaExhausted("both are out", model=STRONG, recovers_at=TWICE + 600)  # the client names the one asked for
    assert turn.may_leave(told_here) and turn.more()
    assert turn.next() is far and turn.further and turn.ask == replace(turn.asked, model=WEAK) and not turn.holds(limit(WEAK))
    assert turn.may_leave(meets(far, WEAK, TWICE)) and turn.next() is b and turn.ask is turn.asked and not turn.more()
    meets(b, WEAK, TWICE + 600)
    assert turn.may_leave(told_here)
    with pytest.raises(ModelQuotaExhausted, match=f"{STRONG} is out on far") as told:
        turn.next()
    assert told.value.usable_at == TWICE and told.value.model == STRONG and rotation.event_of(told.value) == "model_limit"


async def test_a_limit_of_the_weaker_model_says_nothing_about_the_other(monkeypatch):
    async with pair(monkeypatch, **SWITCH) as it:
        USAGE.note_model_limit(limit())
        it.z13.met = {WEAK}
        assert said(await ask(it, *talk("1"))).startswith("z13-") and it.trace == [f"z13 {STRONG}"]
