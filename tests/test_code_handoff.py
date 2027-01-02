"""The summaries of a conversation that Qwen Code has or had (server/code_handoff.py): written by its own account from the reserve, by
the web chat of that account, or by Qwen Code when it is the one that cannot take the whole. Over create_app and the real routes,
with test_handoff's fake web accounts and one fake gateway per Qwen Code account, which has a window here and summarizes what it was
sent. Not here: what api.qwen.ai really says of a history over its window, whether its cache still has it, and how good a summary is."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from account_fakes import CODE_A, CODE_B, ID_A, ID_B
from code_fakes import FakeQwenCode, json_of
from qwen_proxy import accounts, fallback, handoff, rollover, waits
from qwen_proxy.accounts import DEFAULT, Group
from qwen_proxy.code import router
from qwen_proxy.code.backend import CodeBadRequest
from qwen_proxy.contracts import ContentEvent, DoneEvent
from qwen_proxy.errors import AccountDisabled, CaptchaRequired, InvalidRequest, ModelQuotaExhausted, QuotaExhausted, QwenError, RateLimited
from qwen_proxy.mcp import agent
from qwen_proxy.model_info import prompt_chars
from qwen_proxy.nodes import client, store, wire
from qwen_proxy.rotation import Homes
from qwen_proxy.server import app as app_module
from qwen_proxy.server import code_handoff, moving
from qwen_proxy.server.code_handoff import too_long
from qwen_proxy.usage import USAGE
from test_accounts_server import weekly
from test_code_empty import body_of, drive, wait_for
from test_code_moving import CODE_C, asked, by_code, codes, left, out, runtime, said, says  # noqa: F401 (fixture: codes)
from test_code_moving import group as code_group
from test_file_parts import fresh, text_part  # noqa: F401 (fresh: autouse)
from test_handoff import (  # noqa: F401 (fixture: world)
    ASK, CAP, FACT, NEWEST, REFUSAL, SYSTEM, TASK, WORDS, past, small, text_of, world,
)
from test_integration_chat import LOOKUP
from test_moving import BOTH, ID_C, WORK, ask, error, row, sends, use, web
from test_node_code_order import DEVICE, device, later, main, paired  # noqa: F401 (fixtures: device, paired)
from test_nodes_store import give
from test_rotation_together import switch_off, web_sends

FIRST = {"role": "user", "content": "the first of the questions"}


def written(messages: list) -> str:
    return json.dumps(messages, ensure_ascii=False)


def unmarked(messages: list) -> list:
    """Without the marks for the prompt cache, and a text as a string again."""
    for_all = [{**m, "content": [{k: v for k, v in part.items() if k != "cache_control"} for part in m["content"]]}
               if isinstance(m["content"], list) else m for m in messages]
    return [{**m, "content": m["content"][0]["text"]} if isinstance(m["content"], list) and len(m["content"]) == 1 else m for m in for_all]


def gateway(fake, name: str, window: int | None = None) -> None:
    """It answers NAME-<n> or as ``fake.chat`` says, and a summary turn with every FACT it was sent. ``window``: the most characters.
    ``summary``: a text or a handler to use instead."""
    handle, fake.summary = FakeQwenCode._chat.__get__(fake), None

    async def chat(request, record):
        body = json.loads(record["body"])
        size, asks = len(written(body["messages"])), ASK in written(body["messages"][-1:])
        if window is not None and size > window:
            fake.chat.insert(0, json_of({"error": {"code": "invalid_parameter_error", "message":
                                                   f"Range of input length should be [1, {window // 2}]"}}, 400))
        elif asks and callable(fake.summary):
            fake.chat.insert(0, fake.summary)
        elif asks:
            facts = " ".join(dict.fromkeys(FACT.findall(written(body["messages"]))))
            fake.chat.insert(0, says(fake.summary or f"SUMMARY by code {name}: {facts}. " + "It was agreed. " * 40))
        elif not fake.chat:
            fake.chat.insert(0, says(f"{name}-{len(fake.chat_bodies) + 1}"))
        return await handle(request, record)

    fake._chat = chat


def code_asks(fake) -> list[dict]:
    return [body for body in fake.chat_bodies if ASK in written(body["messages"][-1:])]


@pytest.fixture
def gates(codes):  # noqa: F811
    for name in ("one", "two", "three"):
        gateway(getattr(codes, name), name)
    return codes


async def on_code(world, account: str = CODE_A, *, count: int = 7, size: int = 18_000, **more) -> list[dict]:  # noqa: F811
    """A conversation too long for a small web chat, on this Qwen Code account, and the next question."""
    history = [*past(count, size), FIRST]
    reply = by_code(await ask(world, *history, **more), account)
    return [*history, {"role": "assistant", "content": reply}, NEWEST]


def at_the_reserve(first: float = 15.0) -> None:
    left(ID_A, first), left(ID_B, 15.0)


def check_opened(prompt: str, writer: str, count: int = 7) -> None:
    """Everything that must survive, once; the summary has what fell out."""
    assert all(prompt.count(m["content"]) == 1 for m in (SYSTEM, TASK, NEWEST)) and prompt.count(rollover.SUMMARY_LABEL) == 1
    summary = prompt.split(rollover.SUMMARY_LABEL)[1]
    assert f"SUMMARY by {writer}" in summary and "FACT-zero some words" not in prompt
    assert {f"FACT-{word}" for word in WORDS[:count]} <= set(FACT.findall(prompt))


# -- from its reserve -------------------------------------------------------------------------------------------------


@BOTH
async def test_the_old_account_writes_one_from_its_reserve(world, gates, stream, caplog):  # noqa: F811
    caplog.set_level("INFO")
    history = await on_code(world, stream=stream)
    small(ID_A, "qwen4-max")
    at_the_reserve()
    reply = await ask(world, *history, stream=stream)
    assert said(reply) == "a-1" and "SUMMARY" not in reply.text and world.a.asks == world.b.sent == []
    check_opened(text_of(world.a.sent[0]), "code one")
    assert prompt_chars(text_of(world.a.sent[0])) <= CAP
    [body] = code_asks(gates.one)
    assert unmarked(body["messages"])[:-1] == history
    assert body["model"] == "qwen4-max" and asked(gates) == (2, 0, 0)
    assert sends("account, route, kind, outcome") == [
        (CODE_A, "code", "turn", "ok"), (CODE_A, "code", "summary", "ok"), (ID_A, "web", "turn", "ok")]
    assert (row()["rollover"], row()["account"], row()["backend"]) == ("summary", ID_A, "web")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Handoff")]
    assert "one message from its reserve (15% of the week left, 20% reserved)" in lines[0] and "FACT" not in " ".join(lines)
    # The conversation goes on in that chat, and Qwen Code is asked nothing more.
    history += [{"role": "assistant", "content": "a-1"}, {"role": "user", "content": "and then"}]
    assert said(await ask(world, *history, stream=stream)) == "a-2"
    assert world.a.sent[1]["chat_id"] == world.a.sent[0]["chat_id"] and "TASK" not in text_of(world.a.sent[1]) and asked(gates) == (2, 0, 0)


@BOTH
@pytest.mark.parametrize("summary", ["good", "bad"])
async def test_the_reserve_is_used_once_for_each_way_out(world, gates, summary, stream):  # noqa: F811
    """The turn after the summary fails, and the client tries again."""
    history = await on_code(world, stream=stream)
    small(ID_A, "qwen4-max")
    at_the_reserve()
    gates.one.summary = REFUSAL if summary == "bad" else None
    world.a.chat_out = world.b.chat_out = True
    for _ in range(2):
        assert error(await ask(world, *history, stream=stream))["code"] in ("quota_exhausted", "insufficient_quota")
    web(ID_A).usage.chat_limited = None
    world.a.chat_out = False
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    assert len(code_asks(gates.one)) == 1
    check_opened(text_of(world.a.turns[-1]), "code one" if summary == "good" else "a qwen4-max")
    # Back on Qwen Code, which gets everything, and out again: that is another way out, but the summary is still good for the old part.
    left(ID_A, 80.0)
    answer = text_of(world.a.turns[-1])
    history += [{"role": "assistant", "content": f"a-{len(world.a.sent)}"}, {"role": "user", "content": "back"}]
    reply = by_code(await ask(world, *history, stream=stream), CODE_A)
    assert rollover.SUMMARY_LABEL not in written(gates.one.chat_bodies[-1]["messages"]) and answer
    left(ID_A, 15.0)
    gates.one.summary, before = None, len(world.a.turns)
    history += [{"role": "assistant", "content": reply}, {"role": "user", "content": "FACT-late " + "more of the talk. " * 3200}]
    assert said(await ask(world, *history, stream=stream)).startswith("a-") and len(world.a.turns) == before + 1
    assert prompt_chars(text_of(world.a.turns[-1])) <= CAP and text_of(world.a.turns[-1]).count(rollover.SUMMARY_LABEL) == 1


@BOTH
@pytest.mark.parametrize("why", ["used up", "quota", "rate", "signed out", "off", "out of the group", "unknown", "refused", "no reserve"])
async def test_an_account_that_cannot_be_asked_is_not(world, gates, why, stream):  # noqa: F811
    history = await on_code(world, stream=stream)
    small(ID_A, "qwen4-max")
    at_the_reserve()
    state = runtime("one").route.state
    if why == "used up":
        left(ID_A, 0.0)
    elif why == "quota":
        state.exhausted_until = time.time() + 600
    elif why == "rate":
        state.cooldown_until = time.time() + 600
    elif why == "signed out":
        runtime("one").route.auth.path.unlink()
    elif why == "off":
        switch_off(CODE_A)
    elif why == "out of the group":
        code_group(Group("office", (ID_A, ID_B), (CODE_B, CODE_C), other_projects=True))
    elif why == "unknown":
        web(ID_A).usage.parts.pop("agent")
    elif why == "refused":
        gates.who["one"] = "somebody@else.com"
        runtime("one")._who = runtime("one")._checked = None
    else:
        use(code_mode="prefer", code_reserve=0)
        state.exhausted_until = runtime("two").route.state.exhausted_until = time.time() + 600
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    assert code_asks(gates.one) == code_asks(gates.two) == [] and asked(gates)[0] == 1
    check_opened(text_of(world.a.turns[0]), "a qwen4-max")                            # as without this way


@BOTH
async def test_it_may_take_half_of_the_time_and_then_the_next_one_writes(world, gates, stream, monkeypatch):  # noqa: F811
    history = await on_code(world, stream=stream)
    small(ID_A, "qwen4-max")
    at_the_reserve()
    monkeypatch.setattr(handoff, "SUMMARY_SECONDS", 4.0)

    async def never(request, body):
        await asyncio.sleep(60)

    gates.one.summary = never
    began = time.monotonic()
    assert said(await ask(world, *history, stream=stream)).startswith("a-") and 2 <= time.monotonic() - began < 30
    check_opened(text_of(world.a.turns[0]), "a qwen4-max")
    assert len(code_asks(gates.one)) == 1


@BOTH
async def test_it_is_sent_what_its_last_turn_was(world, gates, stream):  # noqa: F811
    """The project's instruction, the tools and a text file: what the prompt cache has."""
    use(code_mode="prefer", projects_allowed=("work",))
    world.a.project("work", instruction="Speak Latin.")
    history = past(7)
    history[3] = {"role": "user", "content": [{"type": "text", "text": history[3]["content"]}, text_part("plan.txt", b"the plan")]}
    gates.one.chat = [says("noted")]
    how = {"headers": WORK, "stream": stream, "tools": [LOOKUP]}
    assert by_code(await ask(world, *history, FIRST, **how), CODE_A) == "noted"
    small(ID_A, "qwen4-max")
    at_the_reserve()
    world.a.texts = ["good"]
    assert said(await ask(world, *history, FIRST, {"role": "assistant", "content": "noted"}, NEWEST, **how)) == "good"
    before, body = gates.one.chat_bodies
    had = unmarked(before["messages"])
    assert "Speak Latin." in written(had) and "the plan" in written(had) and unmarked(body["messages"])[:len(had)] == had
    assert body["tools"] == before["tools"] and body["tool_choice"] == "none" and body["thinking_budget"] == before["thinking_budget"]
    assert "max_tokens" not in body


# -- the web chat of the same account ---------------------------------------------------------------------------------------


async def used_up_on_two(world, gates, stream, **more) -> list[dict]:  # noqa: F811
    """The conversation is on "code two", whose web chat is "two"; no Qwen Code account has anything left, and "one" is next."""
    gates.one.chat = [out()]
    history = await on_code(world, CODE_B, stream=stream, **more)
    gates.two.chat = [out()]
    small(ID_A, "qwen4-max")
    web(ID_B).live.clear()
    return history


@BOTH
@pytest.mark.parametrize("how", ["whole", "pieces", "another model"])
async def test_the_web_chat_of_the_same_account_writes_it(world, gates, how, stream):  # noqa: F811
    history = await used_up_on_two(world, gates, stream)
    if how == "pieces":
        small(ID_B, "qwen4-max")
    elif how == "another model":
        world.b.out = {"qwen4-max"}
    assert said(await ask(world, *history, stream=stream)) == "a-1" and world.a.asks == world.b.turns == []
    models = [p["model"] for p in world.b.sent]
    assert models == (["qwen4-max"] * len(models) if how != "another model" else ["qwen4-max", "qwen3.8-max"])
    assert len(models) == 1 if how == "whole" else len(models) == 2
    check_opened(text_of(world.a.sent[0]), "b qwen3.8-max" if how == "another model" else "b qwen4-max")
    assert code_asks(gates.one) == code_asks(gates.two) == [] and asked(gates) == (1, 2, 0)
    assert {k for a, k in sends("account, kind") if a == ID_B} == {"summary"} and row()["account"] == ID_A


@BOTH
async def test_a_model_known_to_be_limited_there_is_not_asked(world, gates, stream):  # noqa: F811
    history = await used_up_on_two(world, gates, stream)
    world.b.out = {"qwen4-max"}
    await ask(world, FIRST, headers={"X-Qwen-Account": ID_B}, stream=stream, model="qwen4-max")
    before = len(world.b.sent)
    assert said(await ask(world, *history, stream=stream)) == "a-1"
    assert [p["model"] for p in world.b.sent[before:]] == ["qwen3.8-max"]


@BOTH
@pytest.mark.parametrize("why", ["limit", "captcha", "block", "signed out", "no Chrome", "off", "met a limit", "refuses", "signing in"])
async def test_when_that_web_chat_cannot_the_next_account_writes_it(world, gates, why, stream, monkeypatch):  # noqa: F811
    history = await used_up_on_two(world, gates, stream)
    there = web(ID_B)
    if why == "limit":
        there.usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    elif why == "captcha":
        there.captcha.begin()
    elif why == "block":
        there.captcha.block(300, "300")
    elif why == "signed out":
        world.b._logged_in = False
    elif why == "no Chrome":
        world.b.up = False
    elif why == "off":
        switch_off(ID_B)
    elif why == "met a limit":
        world.b.chat_out = True
    elif why == "refuses":
        world.b.summary = REFUSAL
    else:
        monkeypatch.setattr(type(there), "signing_in", property(lambda self: self is there))
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    check_opened(text_of(world.a.turns[0]), "a qwen4-max")
    assert len(world.b.sent) == {"met a limit": 1, "refuses": 2}.get(why, 0) and world.b.turns == [] and world.b.starts == 0


@BOTH
async def test_switched_off_after_it_was_chosen_it_is_sent_nothing(world, gates, stream, monkeypatch):  # noqa: F811
    history = await used_up_on_two(world, gates, stream)
    real = moving.signed_in

    async def then_off(member, *args):
        await real(member, *args)
        if member.id == ID_B:
            switch_off(ID_B)

    monkeypatch.setattr(moving, "signed_in", then_off)
    assert said(await ask(world, *history, stream=stream)).startswith("a-") and world.b.sent == [] and world.a.asks


@BOTH
async def test_the_reserve_comes_first_then_the_same_account_then_the_next_one(world, gates, stream):  # noqa: F811
    history = await used_up_on_two(world, gates, stream, count=5, size=14_500)        # the next account can write it in one piece
    history[-1] = {"role": "user", "content": NEWEST["content"] + " and more." * 3500}
    gates.two.chat.clear()
    at_the_reserve()
    gates.two.summary = world.b.summary = REFUSAL
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    assert [(a, m) for a, m, k in sends("account, model, kind") if k == "summary"][:3] == [
        (CODE_B, "qwen4-max"), (ID_B, "qwen4-max"), (ID_B, "qwen3.8-max")]
    assert len(world.a.asks) == 1
    check_opened(text_of(world.a.turns[0]), "a qwen4-max", 5)


# -- with Qwen Code as the one that cannot take it -----------------------------------------------------------------------


async def on_the_web(world, gates, stream=False, count: int = 7) -> list[dict]:  # noqa: F811
    """A conversation in the chat of web account "one", as Qwen Code was at its reserve, which is over now."""
    at_the_reserve()
    web(ID_A).live.clear()
    history = [*past(count), FIRST]
    reply = said(await ask(world, *history, stream=stream))
    left(ID_A, 80.0)
    return [*history, {"role": "assistant", "content": reply}, NEWEST]


@BOTH
@pytest.mark.parametrize(("model", "writer"), [
    ("code/qwen4-max", "old chat"), ("code/qwen4-max", "its other model"), ("qwen4-max", "its other model"), ("code/qwen4-max", "itself"),
    ("qwen4-max", "itself")])
async def test_a_history_over_its_window_opens_with_a_summary(world, gates, writer, model, stream):  # noqa: F811
    """An automatic turn only when the web chat that has it all cannot answer."""
    history = await on_the_web(world, gates, stream)
    gateway(gates.one, "one", 60_000)
    if writer == "its other model":
        world.a.out = {"qwen4-max"}
        web(ID_A).usage.note_model_limit(ModelQuotaExhausted("limit", model="qwen4-max", recovers_at=time.time() + 600))
    elif writer == "itself":
        web(ID_A).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    before = len(world.a.sent)
    reply = await ask(world, *history, stream=stream, model=model)
    text = said(reply)
    assert text.startswith("one-") and (stream or reply.headers["X-Qwen-Backend"] == "code") and row()["account"] == CODE_A
    assert "SUMMARY" not in reply.text and world.b.sent == [] and "moves" not in row() and row()["rollover"] == "summary"
    opened = gates.one.chat_bodies[-1]["messages"]
    named = {"old chat": "a qwen4-max", "its other model": "a qwen3.8-max", "itself": "code one"}[writer]
    assert f"SUMMARY by {named}" in written(opened) and len(written(opened)) <= 60_000 and "FACT-zero some words" not in written(opened)
    assert unmarked(opened)[:2] == [SYSTEM, TASK] and unmarked(opened)[-1] == NEWEST
    assert {f"FACT-{word}" for word in WORDS[:7]} <= set(FACT.findall(written(opened)))
    assert len(world.a.sent) - before == {"old chat": 1, "its other model": 1, "itself": 0}[writer] and bool(code_asks(gates.one)) is (writer == "itself")
    # The whole is not tried again, and the part before the new messages stays as it was, for the prompt cache.
    sent = len(gates.one.chat_bodies)
    history += [{"role": "assistant", "content": text}, {"role": "user", "content": "and then"}]
    by_code(await ask(world, *history, stream=stream, model=model), CODE_A)
    assert len(gates.one.chat_bodies) == sent + 1
    assert unmarked(gates.one.chat_bodies[-1]["messages"]) == [*unmarked(opened), *history[-2:]]
    # Another model can have another window: it is tried with the whole.
    gateway(gates.one, "one")
    by_code(await ask(world, *history, stream=stream, model=model.replace("qwen4", "qwen3.8")), CODE_A)
    assert unmarked(gates.one.chat_bodies[-1]["messages"]) == history


@BOTH
@pytest.mark.parametrize("why", ["off", "no summary"])
async def test_without_one_the_gateways_word_stands(world, gates, why, stream):  # noqa: F811
    history = await on_the_web(world, gates, stream, 4)
    gateway(gates.one, "one", 60_000)
    gates.one.summary = world.a.summary = REFUSAL
    if why == "off":
        use(code_mode="prefer", handoff="off")
    reply = await ask(world, *history, stream=stream, model="code/qwen4-max")
    assert "Range of input length" in reply.text and reply.status_code == 400
    assert error(reply)["code"] == "invalid_request"
    assert bool(code_asks(gates.one)) is (why == "no summary") and len(world.a.asks) == (0 if why == "off" else 2)
    assert said(await ask(world, *history, stream=stream)).startswith("a-")          # an automatic turn: its web chat has it
    assert world.a.turns[-1]["chat_id"] == world.a.turns[0]["chat_id"]


@BOTH
async def test_a_limit_met_while_it_writes_moves_the_turn(world, gates, stream):  # noqa: F811
    history = await on_the_web(world, gates, stream)
    web(ID_A).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    left(ID_B, 80.0)
    gateway(gates.one, "one", 60_000)
    gates.one.summary = out()
    assert said(await ask(world, *history, stream=stream)).startswith("two-")
    assert runtime("one").route.state.exhausted() and [m["event"] for m in row()["moves"]] == ["code_quota"]


@BOTH
async def test_a_history_another_account_took_goes_whole_and_nobody_is_asked(world, gates, stream):  # noqa: F811
    history = await on_code(world, stream=stream)
    gates.one.chat = [out()]
    assert by_code(await ask(world, *history, stream=stream), CODE_B)
    assert gates.two.chat_bodies[0]["messages"] == gates.one.chat_bodies[-1]["messages"] and world.a.sent == world.b.sent == []


@BOTH
@pytest.mark.parametrize("model", ["qwen4-max", "code/qwen4-max"])
async def test_another_account_that_cannot_take_it_gets_one_too(world, gates, model, stream):  # noqa: F811
    """The first account has the same window: it is not asked. Its web chat is only for a code/ id: an automatic turn can still go on
    on the web, and would miss those messages there."""
    history = await on_code(world, stream=stream)
    gates.one.chat = [out()]
    small(ID_A, "qwen4-max"), web(ID_B).live.clear()
    small(ID_B, "qwen4-max")
    if model != "qwen4-max":
        web(ID_A).live.clear()
    gateway(gates.two, "two", 60_000)
    assert said(await ask(world, *history, stream=stream, model=model)).startswith("two-")
    by = "code two" if model == "qwen4-max" else "a qwen4-max"
    assert f"SUMMARY by {by}" in written(gates.two.chat_bodies[-1]["messages"]) and code_asks(gates.one) == world.b.sent == []
    assert len(world.a.sent) == len(world.a.asks) == (model != "qwen4-max")


@BOTH
async def test_what_qwen_code_writes_is_not_among_the_messages_of_the_request(world, gates, stream, monkeypatch):  # noqa: F811
    history = await on_the_web(world, gates, stream)
    web(ID_A).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    gateway(gates.one, "one", 60_000)
    made, real = [], fallback.SendBudget.__init__

    def counted(self, *args) -> None:
        made.append(self)
        real(self, *args)

    monkeypatch.setattr(fallback.SendBudget, "__init__", counted)
    assert said(await ask(world, *history, stream=stream)).startswith("one-")
    own = [b for b in made if type(b) is fallback.SendBudget]
    assert [(b.used, b.limit) for b in own] == [(0, 8), (len(code_asks(gates.one)), 4)] and own[1].used >= 2


@BOTH
async def test_a_summary_of_this_computer_goes_to_qwen_code_of_a_device(world, gates, device, stream):  # noqa: F811
    main(ID_A, ID_B, code=(CODE_A,))
    left(ID_C, 15.0)
    history = await on_the_web(world, gates, stream)
    left(ID_C, 80.0), later()
    gates.one.chat = [out()]
    gateway(gates.three, "three", 60_000)
    reply = await ask(world, *history, stream=stream, model="code/qwen4-max")
    assert said(reply).startswith("three-") and len(world.a.asks) == 1 and code_asks(gates.three) == []
    assert "SUMMARY by a" in written(gates.three.chat_bodies[-1]["messages"]) and len(device.turns) == 2


@pytest.mark.parametrize("model", ["qwen4-max", "code/qwen4-max"])
@BOTH
async def test_a_summary_whose_client_left_is_there_for_the_next_try(world, gates, model, stream):  # noqa: F811
    """Three tries, one summary."""
    history = await on_the_web(world, gates, stream)
    web(ID_A).usage.note_model_limit(ModelQuotaExhausted("limit", model="qwen4-max", recovers_at=time.time() + 600))
    gateway(gates.one, "one", 60_000)
    asks, go = asyncio.Event(), asyncio.Event()

    async def slow(qwen):
        asks.set()
        await go.wait()

    world.a.summary = slow
    for n in range(2):
        leave, before = asyncio.Event(), len(gates.one.chat_bodies)
        call = asyncio.ensure_future(drive(world.app, {"model": model, "messages": history, "stream": stream}, [], leave))
        await asyncio.wait_for(asks.wait(), 20)
        await wait_for(lambda: len(gates.one.chat_bodies) > before)
        await asyncio.sleep(0.1)
        leave.set()
        await asyncio.wait_for(call, 4)                                               # before the stream would begin
    assert len(world.a.asks) == 1 and len(gates.one.chat_bodies) == 2 and len(world.a.turns) == 1
    last = asyncio.ensure_future(ask(world, *history, stream=stream, model=model))
    await asyncio.sleep(0.2)
    go.set()
    assert said(await last).startswith("one-") and len(world.a.asks) == 1 and code_asks(gates.one) == world.b.sent == []
    assert "SUMMARY by a qwen3.8-max" in written(gates.one.chat_bodies[-1]["messages"])


@pytest.mark.parametrize("model", ["qwen4-max", "code/qwen4-max"])
@pytest.mark.parametrize("ends", ["good", "nobody"])
async def test_a_streamed_client_hears_that_its_request_is_alive(world, gates, monkeypatch, model, ends):  # noqa: F811
    monkeypatch.setattr(app_module, "HEARTBEAT_SECONDS", 0.1)
    monkeypatch.setattr(app_module, "SUMMARY_PREFLIGHT_SECONDS", 0.1)
    history = await on_the_web(world, gates)
    web(ID_A).usage.note_model_limit(ModelQuotaExhausted("limit", model="qwen4-max", recovers_at=time.time() + 600))
    gateway(gates.one, "one", 60_000)
    go, sent = asyncio.Event(), []

    async def slow(qwen):
        await go.wait()
        return REFUSAL if ends == "nobody" else None

    world.a.summary = slow
    gates.one.summary = REFUSAL if ends == "nobody" else None
    call = asyncio.ensure_future(drive(world.app, {"model": model, "messages": history, "stream": True}, sent))
    await wait_for(lambda: body_of(sent).count(b": keep-alive") >= 3)
    assert sent[0]["status"] == 200 and b"data:" not in body_of(sent) and not call.done()
    go.set()
    await asyncio.wait_for(call, 20)
    text = body_of(sent).decode()
    assert text.count("[DONE]") == 1 and "SUMMARY" not in text
    if ends == "good":
        assert "one-" in text and '"error"' not in text
    elif model == "qwen4-max":  # the web route goes on in the same stream, with a summary of its own
        assert "b-3" in text and '"error"' not in text and len(world.b.asks) == 2
    else:
        assert "Range of input length" in text and text.count('"error"') == 1


async def test_a_caller_without_a_stream_waits_less_and_has_it_at_the_next_try(world, gates, monkeypatch):  # noqa: F811
    assert waits.WHOLE + code_handoff.WHOLE_SECONDS < agent.DEFAULT_HTTP_TIMEOUT and code_handoff.WHOLE_SECONDS < 60
    monkeypatch.setattr(code_handoff, "WHOLE_SECONDS", 1.0)
    history = await on_the_web(world, gates)
    gateway(gates.one, "one", 60_000)
    go = asyncio.Event()

    async def slow(qwen):
        await go.wait()

    world.a.summary = slow
    began = time.monotonic()
    reply = await ask(world, *history, model="code/qwen4-max")
    assert reply.status_code == 400 and 1 <= time.monotonic() - began < 10 and code_asks(gates.one) == []
    go.set()
    await wait_for(lambda: not code_handoff._writing)
    assert by_code(await ask(world, *history, model="code/qwen4-max"), CODE_A).startswith("one-") and len(world.a.asks) == 1


# -- nothing that worked without this is lost: what the review of 2027-01-01 found, with the results of ebf9e0f ----------------------


@BOTH
@pytest.mark.parametrize("count", [5, 7, 9])
async def test_the_next_account_keeps_the_messages_it_needs(world, gates, count, stream):  # noqa: F811
    """ebf9e0f: 200 after 0, 2 and 2 messages for the next account's own summary. Three others were asked first and refuse."""
    history = await used_up_on_two(world, gates, stream, count=count)
    gates.two.chat.clear()
    at_the_reserve()
    gates.two.summary = world.b.summary = REFUSAL
    assert said(await ask(world, *history, stream=stream)) == ("a-1" if count == 5 else "a-3")
    assert len(world.a.asks) == (0 if count == 5 else 2) and len(code_asks(gates.two)) == (count != 5)
    assert web_sends(world) <= fallback.MAX_SENDS + code_handoff.EXTRA_SENDS and len(world.b.asks) == (0 if count == 5 else 2)


@BOTH
async def test_the_next_account_and_the_turn_keep_all_their_messages(world, gates, stream):  # noqa: F811
    """ebf9e0f: 200. Four messages for the next account's summary of two pieces, as Qwen is slow, and three for the turn."""
    history = await used_up_on_two(world, gates, stream)
    gates.two.chat.clear()
    at_the_reserve()
    gates.two.summary = world.b.summary = REFUSAL
    web(ID_A)._client.retry_delay, real = 0, world.a.stream
    slow = {"summary": 2, "turn": 2}

    async def busy(path, payload, *, token=None):
        kind = "summary" if ASK in payload["messages"][0]["content"] else "turn"
        if slow[kind]:
            slow[kind] -= 1
            raise RateLimited("slow down", status=429)
        async for chunk in real(path, payload, token=token):
            yield chunk

    world.a.stream = busy
    assert said(await ask(world, *history, stream=stream)) == "a-3" and slow == {"summary": 0, "turn": 0}
    assert (len(code_asks(gates.two)), len(world.b.asks), len(world.a.asks)) == (1, 2, 2)


@BOTH
async def test_what_the_next_account_needs_keeps_nobody_from_writing(world, gates, stream):  # noqa: F811
    """Its own summary takes four messages: all that a request has for that. The other web chat has two of its own."""
    history = await used_up_on_two(world, gates, stream, count=13, size=24_000)
    world.b.summary = REFUSAL
    assert said(await ask(world, *history, stream=stream)) == "a-5"
    assert (len(world.b.asks), len(world.a.asks)) == (code_handoff.EXTRA_SENDS, 4)


@BOTH
async def test_a_web_chat_that_needs_more_than_two_pieces_is_sent_nothing(world, gates, stream):  # noqa: F811
    history = await used_up_on_two(world, gates, stream, count=12, size=22_000)
    small(ID_B, "qwen4-max", "qwen3.8-max")
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    assert world.b.sent == [] and len(world.a.asks) in (3, 4)


@BOTH
async def test_a_captcha_in_that_web_chat_ends_it_at_once(world, gates, stream):  # noqa: F811
    history = await used_up_on_two(world, gates, stream)
    world.b.summary = CaptchaRequired("captcha")
    assert said(await ask(world, *history, stream=stream)) == "a-3"
    assert len(world.b.asks) == 1 and len(world.a.asks) == 2


@BOTH
async def test_the_next_account_keeps_its_time(world, gates, stream, monkeypatch):  # noqa: F811
    """ebf9e0f: 200. Everybody else would hang, and it needs more than half of the time that summaries have. One that hangs is enough."""
    history = await used_up_on_two(world, gates, stream, count=5, size=14_500)
    gates.two.chat.clear()
    at_the_reserve()
    history[-1] = {"role": "user", "content": NEWEST["content"] + " and more." * 3500}
    monkeypatch.setattr(handoff, "SUMMARY_SECONDS", 3.0)

    async def never(*_):
        await asyncio.sleep(60)

    async def late(qwen):
        await asyncio.sleep(2.0)

    gates.two.summary = world.b.summary = never
    world.a.summary = late
    assert said(await ask(world, *history, stream=stream)) == "a-2" and len(world.a.asks) == 1
    assert len(code_asks(gates.two)) == 1 and world.b.asks == []


@BOTH
@pytest.mark.parametrize("project", [False, True])
async def test_requests_next_to_each_other_use_the_reserve_once(world, gates, project, stream):  # noqa: F811
    use(code_mode="prefer", projects_allowed=("work",))
    for qwen in (world.a, world.b):
        qwen.project("work", instruction="Speak Latin.")
    how = {"headers": WORK} if project else {}
    history = await on_code(world, stream=stream, **how)
    small(ID_A, "qwen4-max")
    at_the_reserve()

    async def slowly(request, body):
        await asyncio.sleep(0.3)
        return await says("SUMMARY by code one: FACT-zero. " + "It was agreed. " * 40)(request, body)

    gates.one.summary = slowly
    replies = await asyncio.gather(*(ask(world, *history, stream=stream, **how) for _ in range(3)))
    assert all(said(reply).startswith("a-") for reply in replies) and len(code_asks(gates.one)) == 1 and world.a.asks == []
    assert all("SUMMARY by code one" in text_of(turn) for turn in world.a.turns) and len(world.a.turns) == 3


@BOTH
@pytest.mark.parametrize("week", [15.0, None])
async def test_a_code_id_writes_no_summary_in_pieces_from_the_reserve(world, gates, week, stream):  # noqa: F811
    """ebf9e0f: the 400, and nothing of the reserve."""
    history = await on_the_web(world, gates, stream)
    left(ID_A, 15.0) if week else web(ID_A).usage.parts.pop("agent")
    web(ID_A).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    gateway(gates.one, "one", 60_000)
    reply = await ask(world, *history, stream=stream, model="code/qwen4-max")
    assert error(reply)["code"] == "invalid_request" and "Range of input length" in reply.text and code_asks(gates.one) == []


@BOTH
async def test_a_code_id_at_the_reserve_may_write_one_message(world, gates, stream):  # noqa: F811
    history = await on_the_web(world, gates, stream, count=2)
    history[-1] = {"role": "user", "content": "and more. " * 3000}
    left(ID_A, 15.0)
    web(ID_A).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    gateway(gates.one, "one", 60_000)
    gates.one.summary = REFUSAL
    for _ in range(2):
        assert error(await ask(world, *history, stream=stream, model="code/qwen4-max"))["code"] == "invalid_request"
    assert len(code_asks(gates.one)) == 1


@BOTH
@pytest.mark.parametrize("how", [{"handoff": "off"}, {"reuse_chats": False}])
async def test_off_is_as_before(world, gates, how, stream, monkeypatch):  # noqa: F811
    """ebf9e0f: 200, the whole history in the web chat, and its project is not read for that."""
    use(code_mode="prefer", **how)
    at_the_reserve()
    first = said(await ask(world, TASK, stream=stream))
    left(ID_A, 80.0)
    history = [TASK, {"role": "assistant", "content": first}, *past(7)[3:], FIRST]
    reply = by_code(await ask(world, *history, stream=stream), CODE_A)
    small(ID_A, "qwen4-max")
    left(ID_A, 15.0)
    read, real = [], moving._instruction

    async def instruction(ready):
        read.append(ready)
        return await real(ready)

    monkeypatch.setattr(moving, "_instruction", instruction)
    assert said(await ask(world, *history, {"role": "assistant", "content": reply}, NEWEST, stream=stream)) == "a-2" and read == []
    assert "FACT-zero some words" in text_of(world.a.sent[1]) and len(world.a.sent) == 2 and asked(gates) == (1, 0, 0)


@BOTH
@pytest.mark.parametrize("why", ["no summary", "another model"])
async def test_back_on_the_web_the_whole_goes_when_there_is_no_summary(world, gates, why, stream):  # noqa: F811
    """ebf9e0f: 200. Also a model that Qwen Code does not have, whose turn no limit sent to the web."""
    at_the_reserve()
    first = said(await ask(world, TASK, stream=stream))
    left(ID_A, 80.0)
    history = [TASK, {"role": "assistant", "content": first}, *past(7)[3:], FIRST]
    reply = by_code(await ask(world, *history, stream=stream), CODE_A)
    small(ID_A, "qwen4-max", "qwen3.7-max")
    gates.one.summary = world.a.summary = REFUSAL
    model = "qwen4-max"
    if why == "no summary":
        left(ID_A, 15.0)
    else:
        model = "qwen3.7-max"
    history += [{"role": "assistant", "content": reply}, NEWEST]
    assert said(await ask(world, *history, stream=stream, model=model)).startswith("a-")
    assert "FACT-zero some words" in text_of(world.a.turns[-1]) and world.b.sent == []


@BOTH
async def test_the_web_chat_that_has_it_all_goes_on(world, gates, stream):  # noqa: F811
    """ebf9e0f: one message to that chat, and none to Qwen Code but the one it refused."""
    history = await on_the_web(world, gates, stream)
    gateway(gates.one, "one", 60_000)
    before = len(world.a.sent)
    assert said(await ask(world, *history, stream=stream)) == "a-2"
    assert len(world.a.sent) == before + 1 and world.a.asks == [] and asked(gates) == (1, 0, 0)
    assert world.a.sent[-1]["chat_id"] == world.a.sent[0]["chat_id"]


@BOTH
async def test_a_web_account_that_takes_the_whole_gets_it(world, gates, stream):  # noqa: F811
    """ebf9e0f: the other web account, without a summary. The first one is out."""
    history = await on_the_web(world, gates, stream)
    web(ID_A).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    web(ID_B).live.clear()
    gateway(gates.one, "one", 60_000)
    assert said(await ask(world, *history, stream=stream)) == "b-1"
    assert "FACT-zero some words" in text_of(world.b.sent[0]) and world.a.asks == [] and asked(gates) == (1, 0, 0)


@BOTH
async def test_after_a_summary_for_qwen_code_failed_the_web_has_all_it_had(world, gates, stream):  # noqa: F811
    """ebf9e0f: the second web account goes on with a summary of its own, in two pieces. The old chat is asked only once."""
    history = await on_the_web(world, gates, stream)
    web(ID_A).usage.note_model_limit(ModelQuotaExhausted("limit", model="qwen4-max", recovers_at=time.time() + 600))
    gateway(gates.one, "one", 60_000)
    gates.one.summary = world.a.summary = REFUSAL
    assert said(await ask(world, *history, stream=stream)) == "b-3"
    assert len(world.a.asks) == 1 and len(world.b.asks) == 2 and world.a.asks[0]["model"] == "qwen3.8-max"


@BOTH
@pytest.mark.parametrize("model", ["qwen3.8-flash", "qwen4-max"])
async def test_the_only_web_account_gets_the_whole_when_nobody_knows_what_it_takes(world, gates, model, stream):  # noqa: F811
    """ebf9e0f: 490,446 characters for both models, and nothing of the reserve."""
    code_group(Group("office", (ID_A,), (CODE_A, CODE_B), other_projects=True))
    web(ID_A).live.clear()
    history = await on_code(world, stream=stream, size=70_000, model=model)
    at_the_reserve()
    assert said(await ask(world, *history, stream=stream, model=model)).startswith("a-")
    assert len(text_of(world.a.turns[0])) > 490_000 and code_asks(gates.one) == world.a.asks == []


@BOTH
async def test_a_linked_web_account_outside_the_group_is_not_asked(world, gates, stream):  # noqa: F811
    code_group(Group("office", (ID_A, ID_C), (CODE_A, CODE_B), other_projects=True))
    history = await used_up_on_two(world, gates, stream)
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    assert world.b.calls == [] and "SUMMARY by a qwen4-max" in text_of(world.a.turns[0])


@BOTH
async def test_a_summary_of_other_messages_is_not_used(world, gates, stream):  # noqa: F811
    """The client changed a reply that the kept one is about."""
    gates.one.chat = [says("FACT-first " + "a long answer. " * 2500)]
    history = await on_code(world, stream=stream)
    small(ID_A, "qwen4-max")
    at_the_reserve()
    world.a.chat_out = world.b.chat_out = True
    await ask(world, *history, stream=stream)
    assert len(code_asks(gates.one)) == 1
    web(ID_A).usage.chat_limited = None
    world.a.chat_out = False
    changed = [*history[:-2], {**history[-2], "content": history[-2]["content"].replace("FACT-first", "FACT-changed")}, NEWEST]
    assert said(await ask(world, *changed, stream=stream)).startswith("a-")
    prompt = text_of(world.a.turns[-1])
    assert "FACT-changed" in prompt and "FACT-first" not in prompt and len(code_asks(gates.one)) == 1


# What the second review found.


@pytest.mark.parametrize(("case", "wait"), [("a code id at the reserve", 5.0), ("a code id at the reserve", 0.0), ("nobody can write", 5.0),
                                            ("refusals", 5.0)])
async def test_what_ends_soon_has_its_own_status(world, gates, case, wait, monkeypatch):  # noqa: F811
    """ebf9e0f: a 400, and a 429 with the time, streamed or not. Without a message for a summary no wait is too short."""
    monkeypatch.setattr(app_module, "SUMMARY_PREFLIGHT_SECONDS", wait)
    history = await on_the_web(world, gates)
    gateway(gates.one, "one", 60_000), gateway(gates.two, "two", 60_000)
    for account in (ID_A, ID_B):
        web(account).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    explicit = case == "a code id at the reserve"
    if explicit:
        left(ID_A, 15.0)
    gates.one.summary = REFUSAL if case == "refusals" else json_of({"error": {"code": "server_error", "message": "busy"}}, 503)
    for stream in (False, True):
        reply = await ask(world, *history, stream=stream, model="code/qwen4-max" if explicit else "qwen4-max")
        assert reply.status_code == (400 if explicit else 429), reply.text
        assert explicit or 590 <= int(reply.headers["Retry-After"]) <= 600


async def test_a_wait_before_the_first_message_is_no_reason_for_a_stream(world, gates, monkeypatch):  # noqa: F811
    """ebf9e0f: 400. The old chat cannot be asked after all, which takes a moment to find out."""
    monkeypatch.setattr(app_module, "SUMMARY_PREFLIGHT_SECONDS", 0.0)
    history = await on_the_web(world, gates)
    left(ID_A, 15.0)
    gateway(gates.one, "one", 60_000)
    asks = []

    async def switched_off(*_):
        asks.append(1)
        await asyncio.sleep(0.3)
        raise AccountDisabled("switched off")

    monkeypatch.setattr(moving, "in_group", switched_off)
    reply = await ask(world, *history, stream=True, model="code/qwen4-max")
    assert reply.status_code == 400 and "Range of input length" in reply.text and asks and world.a.asks == code_asks(gates.one) == []


@BOTH
async def test_one_account_alone_writes_nothing(world, gates, stream):  # noqa: F811
    """ebf9e0f: one message, and the 400."""
    code_group(Group("office", (), (CODE_A,), other_projects=True))
    gateway(gates.one, "one", 60_000)
    reply = await ask(world, *past(7), FIRST, {"role": "assistant", "content": "x"}, NEWEST, stream=stream, model="code/qwen4-max")
    assert reply.status_code == 400 and "Range of input length" in reply.text and asked(gates) == (1, 0, 0)


@BOTH
async def test_a_summary_nobody_waits_for_gives_way_to_the_next_turn(world, gates, stream, monkeypatch):  # noqa: F811
    """ebf9e0f: the old chat goes on with the new message alone."""
    monkeypatch.setattr(code_handoff, "WHOLE_SECONDS", 1.0)
    history = await on_the_web(world, gates)
    gateway(gates.one, "one", 60_000)

    async def slow(qwen):
        await asyncio.sleep(60)

    world.a.summary = slow
    assert (await ask(world, *history, model="code/qwen4-max")).status_code == 400 and len(world.a.asks) == 1
    assert code_handoff._writing                                                       # for a client that tries the same again
    left(ID_A, 15.0)
    began = time.monotonic()
    assert said(await ask(world, *history[:-1], {"role": "user", "content": "something else"}, stream=stream)).startswith("a-")
    assert time.monotonic() - began < 10 and not code_handoff._writing
    first, last = world.a.turns
    assert last["chat_id"] == first["chat_id"] and "FACT" not in text_of(last) and "something else" in text_of(last)


async def test_a_summary_somebody_waits_for_is_not_stopped(world, gates):  # noqa: F811
    history = await on_the_web(world, gates)
    gateway(gates.one, "one", 60_000)
    asks, go = asyncio.Event(), asyncio.Event()

    async def slow(qwen):
        asks.set()
        await go.wait()

    world.a.summary = slow
    waits_for_it = asyncio.ensure_future(ask(world, *history, model="code/qwen4-max"))
    await asyncio.wait_for(asks.wait(), 20)
    left(ID_A, 15.0)
    assert said(await ask(world, *history)).startswith("a-") and world.a.turns[-1]["chat_id"] != world.a.turns[0]["chat_id"]
    go.set()
    left(ID_A, 80.0)
    assert by_code(await waits_for_it, CODE_A).startswith("one-") and len(world.a.asks) == 1


@BOTH
async def test_a_summary_that_was_just_finished_is_used(world, gates, stream, monkeypatch):  # noqa: F811
    """Two requests at once; the second one gets to the writers when the first one's summary is there."""
    gates.one.chat = [out()]
    history = await on_code(world, CODE_B, stream=stream)
    small(ID_A, "qwen4-max"), web(ID_B).live.clear()
    at_the_reserve()
    real, calls, done = handoff.hand_off, [], asyncio.Event()

    async def gated(leaving, target, **how):
        calls.append(leaving.beside.seconds)
        first = len(calls) == 1
        if not first:
            await done.wait()
        try:
            return await real(leaving, target, **how)
        finally:
            if first:
                done.set()

    monkeypatch.setattr(handoff, "hand_off", gated)
    replies = await asyncio.gather(*(ask(world, *history, stream=stream) for _ in range(2)))
    assert [said(reply)[:2] for reply in replies] == ["a-", "a-"]
    assert calls == [90.0 if stream else 45.0] * 2                                     # for all that are asked beside the next account
    assert (len(code_asks(gates.two)), world.b.sent, world.a.asks) == (1, [], [])
    assert all("SUMMARY by code two" in text_of(turn) for turn in world.a.turns)


async def test_all_writers_for_a_code_id_share_the_shorter_wait(world, gates, monkeypatch):  # noqa: F811
    """The web chat of its first account hangs, and so would the target."""
    monkeypatch.setattr(code_handoff, "WHOLE_SECONDS", 4.0)
    history = await on_code(world)
    gates.one.chat = [out()]
    gateway(gates.two, "two", 60_000)

    async def never(*_):
        await asyncio.sleep(60)

    world.a.summary = gates.two.summary = never
    began = time.monotonic()
    reply = await ask(world, *history, model="code/qwen4-max")
    assert reply.status_code == 400 and 3.5 <= time.monotonic() - began < 6 and len(world.a.asks) == 1


# -- where the conversation was --------------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("how", ["summary", "nobody", "off"])
async def test_the_only_web_account_of_two_qwen_code_accounts(world, gates, how, stream):  # noqa: F811
    code_group(Group("office", (ID_A,), (CODE_A, CODE_B), other_projects=True))
    history = await on_code(world, stream=stream)
    small(ID_A, "qwen4-max")
    at_the_reserve()
    if how == "nobody":
        gates.one.summary = world.a.summary = REFUSAL
    elif how == "off":
        use(code_mode="prefer", handoff="off")
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    prompt = text_of(world.a.turns[0])
    if how == "summary":
        check_opened(prompt, "code one")
        return
    assert rollover.SUMMARY_LABEL not in prompt and "FACT-zero some words" in prompt and len(code_asks(gates.one)) == (how == "nobody")


@BOTH
async def test_the_only_qwen_code_account_beside_two_web_accounts(world, gates, stream):  # noqa: F811
    code_group(Group("office", (ID_A, ID_B), (CODE_A,), other_projects=True))
    history = await on_code_alone(world, stream)
    small(ID_A, "qwen4-max")
    at_the_reserve()
    assert said(await ask(world, *history, stream=stream)) == "a-1"
    check_opened(text_of(world.a.sent[0]), "code one")
    gateway(gates.one, "one", 60_000)                                                 # and back, where it is too long now
    left(ID_A, 80.0)
    history += [{"role": "assistant", "content": "a-1"}, {"role": "user", "content": "back"}]
    assert said(await ask(world, *history, stream=stream, model="code/qwen4-max")).startswith("one-")
    assert "SUMMARY by code one" in written(gates.one.chat_bodies[-1]["messages"])


async def on_code_alone(world, stream) -> list[dict]:  # noqa: F811
    history = [*past(7), FIRST]
    reply = await ask(world, *history, stream=stream)
    assert reply.headers["X-Qwen-Backend"] == "code"
    return [*history, {"role": "assistant", "content": said(reply)}, NEWEST]


@BOTH
async def test_a_conversation_that_was_on_the_web_before_is_measured_again(world, gates, stream):  # noqa: F811
    """Web, Qwen Code, web: the old chat does not have what was said on Qwen Code."""
    at_the_reserve()
    first = said(await ask(world, TASK, stream=stream))
    left(ID_A, 80.0)
    history = [TASK, {"role": "assistant", "content": first}, *past(7)[3:], FIRST]
    reply = by_code(await ask(world, *history, stream=stream), CODE_A)
    small(ID_A, "qwen4-max")
    left(ID_A, 15.0)
    history += [{"role": "assistant", "content": reply}, NEWEST]
    assert said(await ask(world, *history, stream=stream)) == "a-2"
    prompt = text_of(world.a.sent[-1])
    assert prompt_chars(prompt) <= CAP and "SUMMARY by code one" in prompt and len(code_asks(gates.one)) == 1


@BOTH
async def test_the_default_login_and_its_web_chat_are_a_pair(world, gates, stream, monkeypatch):  # noqa: F811
    fake = FakeQwenCode()
    await fake.start()
    default = fake.route()
    fake.log_in(default.auth)
    gateway(fake, "default")
    monkeypatch.setattr(router, "CODE", default)
    weekly(USAGE, 80.0)
    try:
        code_group(Group("office", (ID_A, DEFAULT), (DEFAULT, CODE_B), other_projects=True))
        history = await on_code(world, DEFAULT, stream=stream)
        small(ID_A, "qwen4-max")
        weekly(USAGE, 0.0), left(ID_B, 15.0)
        assert said(await ask(world, *history, stream=stream)) == "a-1"
        check_opened(text_of(world.a.sent[0]), "default qwen4-max")
        weekly(USAGE, 80.0)
        history = await on_code(world, DEFAULT, stream=stream, size=18_001)
        weekly(USAGE, 9.0)
        assert said(await ask(world, *history, stream=stream)) == "a-2" and len(world.default.sent) == 1
        check_opened(text_of(world.a.sent[1]), "code default")
    finally:
        await default.close()
        await fake.close()


@BOTH
async def test_a_summary_from_the_reserve_goes_to_the_web_chat_of_a_device(world, gates, paired, stream, monkeypatch):  # noqa: F811
    """Only the frames of the device's turn are played, as in test_node_code_order.py."""
    turns = []

    async def played(device, body, reader):  # noqa: F811
        turns.append(body)
        for event in (wire.Accepted(), wire.Posted("qwen4-max"), ContentEvent("from Z13"), DoneEvent("", None, True, "qwen4-max")):
            yield reader.read(wire.frame(event)[6:])

    accounts.check_login(accounts.load().find(ID_C), "three@example.com")
    await asyncio.to_thread(give, use=[("browser", ID_C)])
    store.set_members([{"device": DEVICE, "kind": "browser", "account": ID_C, "group": "office", "position": 1}])
    client.clear()
    history = await on_code_alone(world, stream)
    at_the_reserve()
    use(code_mode="prefer", context_length="qwen4-max=1")                             # the smallest window for every web chat
    web(ID_A).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 600))
    monkeypatch.setattr(client, "stream", played)
    assert said(await ask(world, *history, stream=stream)) == "from Z13" and world.a.sent == world.b.sent == []
    assert said(await ask(world, *history, stream=stream)) == "from Z13"                  # the client tries again: it is still there
    for turn in (wire.parse_turn(json.loads(json.dumps(body))) for body in turns):
        assert turn.chat.kind is None and "SUMMARY by code one" in turn.handoff.known.text
    assert len(turns) == 2 and len(code_asks(gates.one)) == 1


def test_what_a_conversation_carried_is_dropped_when_its_time_is_over():
    now = [0.0]
    homes = Homes(clock=lambda: now[0])
    homes.put("office", "code", [FIRST], "one", "SUMMARY"), homes.put("office", "code", [NEWEST], "one", "newer")
    now[0] = 7000.0
    assert homes.find("office", "code", [NEWEST, {"role": "assistant", "content": "x"}]) == ("one", "newer")
    now[0] = 7200.0
    assert homes.at("office", "code", [TASK]) is None and "SUMMARY" not in repr(homes._homes) and len(homes) == 1
    now[0] = 20_000.0
    homes.put("office", "code", [TASK], "one")
    assert len(homes) == 1 and "newer" not in repr(homes._homes)


def test_the_latest_reply_says_where_a_conversation_is():
    homes, history = Homes(), [FIRST]
    assert homes.latest("office", history) is None
    for kind, n in (("browser", 1), ("code", 2), ("browser", 3)):
        homes.put("office", kind, history, f"{kind}-1", n)
        history = [*history, {"role": "assistant", "content": str(n)}, {"role": "user", "content": "next"}]
        assert homes.latest("office", history) == kind and homes.latest("home", history) is None
    assert homes.find("office", "code", history) == ("code-1", 2) and homes.find("office", "browser", history) == ("browser-1", 3)


@pytest.mark.parametrize(("error", "says_so"), [
    (CodeBadRequest("Qwen Code answered HTTP 400 invalid_parameter_error: Range of input length should be [1, 991808]"), True),
    (CodeBadRequest("This model's maximum context length is 1000000 tokens"), True),
    (CodeBadRequest("context_length_exceeded"), True), (CodeBadRequest("The input token count (1200000) exceeds the limit"), True),
    (CodeBadRequest("Your messages have 1200000 tokens, which exceeds the limit"), True),
    (CodeBadRequest("Range of max_tokens should be [1, 131072]"), False), (CodeBadRequest("bad temperature"), False),
    (InvalidRequest("not possible on a paired device: too long"), False), (QwenError("maximum context length"), False)])
def test_what_is_taken_for_a_history_that_is_too_long(error, says_so):
    assert too_long(error) is says_so
