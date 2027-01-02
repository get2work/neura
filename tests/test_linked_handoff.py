"""A conversation that needs a summary (handoff.py, server/code_handoff.py) and an account that linking put among those here
(nodes/places.py): the web chat and Qwen Code. The worlds are those of test_node_routing.py and test_node_code_order.py, where the other
computer's connection is fake; only its place here comes from ``Draft.join``, as a link makes it."""

from __future__ import annotations

import asyncio
import json

import pytest

from account_fakes import CODE_A, ID_A, ID_B
from code_fakes import json_of
from qwen_proxy.accounts import BROWSER, CODE, DEFAULT
from qwen_proxy.nodes import client, places, store, wire
from test_code_handoff import code_asks, gates, gateway, written  # noqa: F401 (fixture: gates)
from test_code_moving import CODE_C, by_code, codes, left, out, said, says  # noqa: F401 (fixture: codes)
from test_file_parts import fresh  # noqa: F401 (autouse)
from test_handoff import NEWEST, past, small, world  # noqa: F401 (fixture: world)
from test_moving import BOTH, ID_C, ask, row, web
from test_node_code_order import REMOTE, device, later, main  # noqa: F401 (fixture: device)
from test_node_code_order import DEVICE as CODE_DEVICE
from test_node_routing import DEVICE, STRONG, THEIRS, WEAK, Z13, pair, prompts, writes_summaries
from test_rotate_default import windows

NEXT = {"role": "user", "content": "next"}


async def join(device: str, kind: str, account: str) -> None:
    """As a link does it once the person said that the numbers are the same."""
    store.set_members([])
    await asyncio.to_thread(places.change, lambda draft: draft.join(device, kind, account, asked=True))


async def switch(account: str, on: bool) -> None:
    await asyncio.to_thread(places.change, lambda draft: draft.switch(account, on))


def answer(text: str) -> dict:
    return {"role": "assistant", "content": text}


@BOTH
async def test_a_summary_written_here_goes_to_a_linked_web_account(monkeypatch, stream):
    async with pair(monkeypatch, main=None) as it:
        await join(DEVICE, BROWSER, DEFAULT)
        assert store.config().routes
        windows(it.state)
        it.z13.context = 1
        history = [*past(9), NEWEST]
        history += [answer(said(await ask(it, *history, stream=stream))), NEXT]
        it.default.out = {STRONG}
        assert said(await ask(it, *history, stream=stream)) == "z13-1" and row()["account"] == Z13
        [turn] = it.z13.turns
        assert "SUMMARY by default" in turn.handoff.known.text and it.trace[-2:] == [f"mac {WEAK}", f"z13 {STRONG}"]


@BOTH
@pytest.mark.parametrize("end", ["offline", "switched off", "removed"])
async def test_a_summary_written_there_stays_there(monkeypatch, end, stream):
    """The linked account writes one for itself. When the conversation comes back, an account here writes a new one."""
    async with pair(monkeypatch, "two", main=None) as it:
        await join(DEVICE, BROWSER, DEFAULT)
        for account in (ID_A, ID_B):
            windows(web(account), **{STRONG: 1})
        it.z13.context = 1
        writes_summaries(it)
        it.a.out, it.b.chat_out = {STRONG}, True
        history = [*past(9), NEWEST]
        text = said(await ask(it, *history, stream=stream))
        assert text.startswith("z13-") and it.z13.turns[-1].handoff.known.text == THEIRS.strip()
        web(ID_B).usage.chat_limited, it.b.chat_out, turns = None, False, len(it.trace)
        if end == "offline":
            it.z13.state = "offline"
        elif end == "switched off":
            await switch(Z13, False)
        else:
            await asyncio.to_thread(places.change, lambda draft: draft.remove(Z13))
        assert said(await ask(it, *history, answer(text), NEXT, stream=stream)).startswith("b-")
        assert "SUMMARY by b" in json.dumps(it.b.turns[-1]) and THEIRS[:17] not in prompts(it.a, it.b)
        assert not [line for line in it.trace[turns:] if line.startswith("z13")]


@BOTH
async def test_the_next_account_here_does_not_get_what_the_linked_one_wrote(monkeypatch, stream):
    """In one request: the person moved the linked account up, it writes a summary for itself, and then it is busy."""
    async with pair(monkeypatch, "two", main=None) as it:
        await join(DEVICE, BROWSER, DEFAULT)
        await asyncio.to_thread(places.change, lambda draft: draft.order("office", BROWSER, [ID_A, Z13, ID_B]))
        for account in (ID_A, ID_B):
            windows(web(account), **{STRONG: 1})
        it.z13.context, it.z13.refuses, it.a.out = 1, wire.NodeBusy("too many turns"), {STRONG}
        writes_summaries(it)
        assert said(await ask(it, *past(9), NEWEST, stream=stream)).startswith("b-")
        assert it.z13.turns[-1].handoff.known.text == THEIRS.strip()
        assert "SUMMARY by b" in json.dumps(it.b.turns[-1]) and THEIRS[:17] not in prompts(it.a, it.b)


async def joined(it) -> None:
    main(ID_A, ID_B, code=(CODE_A,))
    await join(CODE_DEVICE, CODE, CODE_C)
    client.clear()
    assert [(r.id, r.group) for r in store.config().members] == [(REMOTE, "office")]


async def web_story(world, gates, stream: bool) -> list[dict]:  # noqa: F811
    """A conversation in a web chat here, which is too long for the window that Qwen Code has on the other computer."""
    left(ID_A, 15.0), left(ID_C, 15.0), later()
    history = [*past(7), NEWEST]
    return [*history, answer(said(await ask(world, *history, stream=stream))), NEXT]


@BOTH
async def test_a_summary_written_here_goes_to_linked_qwen_code(world, gates, device, stream):  # noqa: F811
    await joined(world)
    history = await web_story(world, gates, stream)
    left(ID_C, 80.0), later()
    gates.one.chat = [out()]
    gateway(gates.three, "three", 60_000)
    reply = await ask(world, *history, stream=stream, model="code/qwen4-max")
    assert said(reply).startswith("three-") and len(world.a.asks) == 1 and code_asks(gates.three) == []
    assert "SUMMARY by a" in written(gates.three.chat_bodies[-1]["messages"])


@BOTH
async def test_linked_qwen_code_is_asked_for_no_summary(world, gates, device, stream):  # noqa: F811
    """Neither from its reserve, which is the other person's, nor by its web chat: whoever gets the conversation writes it."""
    await joined(world)
    gates.one.chat = [out()]
    history = [*past(7), NEWEST]
    history += [answer(by_code(await ask(world, *history, stream=stream), REMOTE)), NEXT]
    small(ID_A, STRONG)
    left(ID_C, 15.0), later()
    assert said(await ask(world, *history, stream=stream)).startswith("a-")
    assert code_asks(gates.three) == [] and world.c.sent == [] and "SUMMARY by a" in written(world.a.turns[-1]["messages"])


@BOTH
async def test_linked_qwen_code_that_was_switched_off_gets_nothing_more(world, gates, device, stream):  # noqa: F811
    await joined(world)
    gates.one.chat = [out()]
    history = [*past(3), NEWEST]
    history += [answer(by_code(await ask(world, *history, stream=stream), REMOTE)), NEXT]
    await switch(REMOTE, False)
    turns = len(device.turns)
    assert said(await ask(world, *history, stream=stream)).startswith("a-") and len(device.turns) == turns


def test_what_a_paired_device_can_be_asked():
    """Linking added three. Nothing of the firewall is among them."""
    assert set(wire.OPS) == {"status", "turn", "code", "tool", "run_end", "manage", "ask", "back", "leave"}
