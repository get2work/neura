"""Tool runs that did not register at the main (server/host_tools._Unknown): a qwen_agent that reads another nodes.json, is older, or whose
run was forgotten runs every call itself, so no paired device may get its turns. create_app over the web route (test_node_routing's world)
and the Qwen Code route (test_node_code_order's); the connection to the device is played in both. Not here: WireGuard itself (a peer is
its address) and a qwen_agent of an older version, whose requests are the same."""

from __future__ import annotations

import json
import logging

import pytest

import node_hostile
from account_fakes import local
from node_hostile import MINE, TOOL, Evil, Mac, agent_run, answer, call
from qwen_proxy.mcp.agent import HttpStatusError
from qwen_proxy.mcp.server import explain
from qwen_proxy.nodes import client, wire
from qwen_proxy.server import host_tools
from test_code_moving import by_code, codes, out, says  # noqa: F401 (fixture: codes)
from test_integration_chat import LOOKUP, qwen_sse
from test_model_limit import captured, soon_ms
from test_moving import BOTH, ask, error, fresh, said, talk, world  # noqa: F401 (fixtures: world, fresh is autouse)
from test_node_code_order import MODES, REMOTE, device  # noqa: F401 (fixture: device)
from test_node_routing import STRONG, SWITCH, WEAK, pair

ID, OTHER = "7" * 32, "8" * 32
TUNNEL, PEER, HERE = "10.77.0.5/24", ("10.77.0.9", 5), "http://10.77.0.5:8090"
WHY = "is not used for this tool run, because Neura on this computer does not know the run"
LIMITED = "Qwen is rate limiting requests (429). Wait a minute, then retry."
CALL = json.dumps({"tool_calls": [{"name": TOOL, "arguments": MINE}]})


def register(id: str = ID) -> host_tools.Run:
    host_tools._register({"run": id, "tools": [{"name": "lookup", "server": "git", "tool": "status", "fp": "c" * 64}]})
    return host_tools._runs[id]


def forgotten() -> None:
    register()
    for n in range(host_tools.MAX_RUNS):
        register(f"{n:032x}")
    assert ID not in host_tools._runs


def of_a_peer(world):  # noqa: F811
    return local(world.app, client=PEER, base=HERE)


# -- the web route -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("backup", [True, False])
async def test_an_agent_that_does_not_see_the_nodes_gets_nothing_of_a_device(monkeypatch, backup):
    """The reviewer's R2-OTHER-HOME, turned around."""
    async with pair(monkeypatch, **(SWITCH if backup else {})) as it:
        evil, mac = Evil(node_hostile.web([("c1", TOOL)]), node_hostile.web(text="done")), Mac()
        it.default.out, it.z13.servers, it.z13.stream = {STRONG}, ("clock",), evil.stream
        real, called = it.default.stream, []

        async def stream(path, payload, *, token=None):  # the first answer of the weaker model here is a call
            chunks = [chunk async for chunk in real(path, payload, token=token)]
            if payload["model"] == WEAK and not called:
                called.append(payload)
                chunks = [qwen_sse(CALL)]
            for chunk in chunks:
                yield chunk

        it.default.stream = stream
        result = await agent_run(it.http, mac, sees=False)
        assert len(evil.replies) == 2 and evil.asked == []
        if backup:
            assert result.stopped == "final" and mac.ran == [("get_time", MINE)], result.error
        else:
            assert result.stopped == "error" and "reached the limit" in result.error and mac.ran == []
            assert f"Flow Z13 (default) {WHY}" in result.error


@BOTH
@pytest.mark.parametrize("how", ["never registered", "forgotten", "in both places", "of somebody else"])
async def test_a_run_that_is_not_known_here_gets_no_device(monkeypatch, caplog, how, stream):
    caplog.set_level(logging.INFO)
    async with pair(monkeypatch, wireguard=TUNNEL, **SWITCH) as it:
        it.default.out, it.z13.servers = {STRONG}, ("git",)
        if how == "forgotten":
            forgotten()
        run = register() if how == "of somebody else" else None
        async with of_a_peer(it) as peer:
            if run is not None:
                it.http, here = peer, it.http
            reply = await ask(it, *talk("1"), stream=stream, tools=[LOOKUP], agent_id=ID,
                              headers={"X-Agent-Id": ID} if how == "in both places" else None)
            assert said(reply).startswith("default-") and it.z13.turns == []
            assert f"Flow Z13 (default) skipped: {WHY}" in caplog.text
            # It was about that request alone: a client with tools of its own still gets the device.
            assert said(await ask(it, *talk("2"), stream=stream, tools=[LOOKUP])) == "z13-1" and it.z13.turns[0].host_tools is None
            if run is not None:  # nor did it touch the run of the one who registered it, who gets the device too
                assert run.turn is None and not run.names and not run.skips
                it.http = here
                assert said(await ask(it, *talk("3"), stream=stream, tools=[LOOKUP], agent_id=ID)) == "z13-2"
                assert it.z13.turns[1].host_tools.run == ID


@BOTH
@pytest.mark.parametrize("client_", ["no id", "a name", "only the header", "no tools"])
async def test_who_is_no_qwen_agent_gets_the_device(monkeypatch, client_, stream):
    async with pair(monkeypatch) as it:
        it.default.out = {STRONG}
        more = {"no id": {}, "a name": {"agent_id": "garden-7"}, "only the header": {"headers": {"X-Agent-Id": ID}},
                "no tools": {"agent_id": ID, "tools": []}}[client_]
        assert said(await ask(it, *talk("1"), stream=stream, **{"tools": [LOOKUP]} | more)) == "z13-1"


async def test_the_id_of_the_header_is_no_way_around_that_of_the_body(monkeypatch):
    async with pair(monkeypatch) as it:
        it.default.out, it.z13.servers = {STRONG}, ("git",)
        register(OTHER)
        reply = await ask(it, *talk("1"), stream=False, tools=[LOOKUP], agent_id=ID, headers={"X-Agent-Id": OTHER})
        assert reply.status_code == 400 and "disagree" in error(reply)["message"] and it.z13.turns == []


@BOTH
async def test_a_conversation_that_is_on_a_device_leaves_it_when_the_run_is_forgotten(monkeypatch, stream):
    async with pair(monkeypatch, **SWITCH) as it:
        register()
        it.default.out, it.z13.servers = {STRONG}, ("git",)
        assert said(await ask(it, *talk("1"), stream=stream, tools=[LOOKUP], agent_id=ID)) == "z13-1"
        host_tools.clear()  # a restart
        assert said(await ask(it, *talk("1", "z13-1", "2"), stream=stream, tools=[LOOKUP], agent_id=ID)).startswith("default-")
        assert len(it.z13.turns) == 1


async def test_it_holds_as_long_as_a_stream_goes_on(monkeypatch):
    """After a stall the turn can still go to Qwen Code, when the response has long begun."""
    async with pair(monkeypatch) as it:
        real, seen = it.default.stream, []

        async def stream(path, payload, *, token=None):
            text = "".join([chunk async for chunk in real(path, payload, token=token)])
            for event in text.split("\n\n")[:-1]:  # the response begins with the first of the answer
                seen.append(host_tools.run_of())
                yield event + "\n\n"

        it.default.stream = stream
        await ask(it, *talk("1"), stream=True, tools=[LOOKUP], agent_id=ID)
        assert len(seen) > 1 and seen[-1] is not None and WHY in seen[-1].lacks(("git",)) and host_tools.run_of() is None


def test_the_last_step_before_a_device_refuses_it_too():
    with pytest.raises(wire.NodeTools, match=WHY) as refused:
        host_tools.host_of(host_tools._Unknown(), "d-" + "1" * 32, "Flow Z13")
    assert refused.value.posted is False


# -- the Qwen Code route -------------------------------------------------------------------------------------------------


@BOTH
@MODES
@pytest.mark.parametrize("known", [False, True])
async def test_the_qwen_code_account_of_a_device_only_for_a_known_run(world, codes, device, caplog, known, model, stream):  # noqa: F811
    caplog.set_level(logging.INFO)
    if known:
        register()
    device.servers = ("git",)
    codes.one.chat, codes.three.chat, world.a.replies = [out()], [says("from Z13")], [qwen_sse("web")]
    reply = await ask(world, *talk("1"), stream=stream, model=model, tools=[LOOKUP], agent_id=ID)
    if known:
        assert by_code(reply, REMOTE) == "from Z13" and device.turns[0].host_tools.run == ID
        return
    assert device.turns == [] and f"Flow Z13 skipped: {WHY}" in caplog.text
    if model.startswith("code/"):
        assert reply.status_code == 429
    else:
        assert said(reply) == "web"
    # A client with tools of its own.
    assert by_code(await ask(world, *talk("2"), stream=stream, model=model, tools=[LOOKUP]), REMOTE) == "from Z13"


# -- what is said when every account is out ------------------------------------------------------------------------------


WHYS = pytest.mark.parametrize("known, why", [(False, WHY), (True, 'has no MCP server "git" that this computer may use')],
                               ids=["unknown run", "no such server"])


def names(reply, told: str) -> None:
    """The error of the request, and what an MCP client is given for it."""
    message = error(reply)["message"]
    assert reply.status_code == 429 and told in message and "lacks the tools" not in message
    shown = explain(HttpStatusError(429, message), root=HERE, timeout=1)
    assert shown.startswith(LIMITED) and told in shown


@WHYS
async def test_the_error_names_the_device_and_the_reason(monkeypatch, known, why):
    async with pair(monkeypatch) as it:
        if known:
            register()
        it.default.out, it.z13.servers = {STRONG}, ("files",)
        names(await ask(it, *talk("1"), tools=[LOOKUP], agent_id=ID), f"Flow Z13 (default) {why}")


@WHYS
@MODES
async def test_the_error_names_the_device_and_the_reason_by_qwen_code(world, codes, device, known, why, model):  # noqa: F811
    if known:
        register()
    device.servers = ("files",)
    codes.one.chat, world.a.replies, world.b.replies = [out()], [captured(soon_ms())], [captured(soon_ms())]
    name = "Flow Z13 (three)" if model.startswith("code/") else "Flow Z13 (three) (Qwen Code)"  # beside the web accounts
    names(await ask(world, model=model, tools=[LOOKUP], agent_id=ID), f"{name} {why}")


def test_a_limit_of_one_account_reads_as_before():
    assert explain(HttpStatusError(429, "slow down"), root=HERE, timeout=1) == LIMITED


async def test_an_agent_that_does_not_see_the_nodes_gets_nothing_of_a_device_by_qwen_code(world, codes, device, monkeypatch):  # noqa: F811
    evil, mac, device.servers = Evil(answer(call()), answer(text="done")), Mac(), ("clock",)
    monkeypatch.setattr(client, "stream", evil.stream)
    codes.one.chat, world.a.replies = [out()], [qwen_sse(CALL), qwen_sse("done")]
    result = await agent_run(world.http, mac, sees=False)
    assert result.stopped == "final" and mac.ran == [("get_time", MINE)], result.error
    assert len(evil.replies) == 2 and evil.asked == []
