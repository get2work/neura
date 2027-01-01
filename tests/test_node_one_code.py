"""A web account of a paired device next to ONE Qwen Code account here (server/code_moving.OneCode), what the Requests row says of a turn
that a device answered, and how often a request reads nodes.json (nodes/members.py). Over test_code_moving's world, with
test_node_routing's ``Device`` in place of the connection. Not here: a real device."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from account_fakes import CODE_A, ID_A, ID_B
from node_hostile import MINE, TOOL, Evil, Mac, agent_run, web
from qwen_proxy import accounts, captcha
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.accounts import BROWSER, DEFAULT, Group
from qwen_proxy.errors import ProjectError
from qwen_proxy.nodes import client, client_code, store, wire
from qwen_proxy.server import eventlog, host_tools
from qwen_proxy.settings import config_dir
from test_code_moving import asked, codes, group, says  # noqa: F401 (fixture: codes)
from test_code_moving import said as said_by_code
from test_file_parts import fresh  # noqa: F401 (autouse)
from test_integration_chat import qwen_sse
from test_moving import BOTH, WORK, ask, row, said, talk, use, world  # noqa: F401 (fixture)
from test_node_code_order import own_call
from test_node_routing import DEVICE, STRONG, WEAK, Z13, Device, at_home, limit, pair

EVENTS = {"code_mode": "fallback", "rotate_on": "chat_limit,model_limit,block"}


@pytest.fixture
async def device(world, codes, monkeypatch):  # noqa: F811
    """One web account and one Qwen Code account here, and the default web account of a Flow Z13."""
    it = Device([])

    async def answer(node):
        return await it.status(node)

    def member(group: str | None = "office") -> None:
        rows = [{"device": DEVICE, "kind": BROWSER, "account": DEFAULT, "group": group, "position": None}]
        store.set_members([] if group is None else rows)

    use(**EVENTS)
    group(Group("office", (ID_A,), (CODE_A,), other_projects=True))
    client.clear(), client_code.clear(), host_tools.clear()
    monkeypatch.setattr(store.pair_store, "read", lambda: {"inbound": [], "outbound": [{"id": DEVICE, "name": "Flow Z13"}]})
    monkeypatch.setattr(client._Node, "_answer", answer)
    monkeypatch.setattr(client, "stream", lambda *args: it.stream(*args))
    member()
    store.set_main("self")
    codes.one.chat = [says("from code")]
    yield SimpleNamespace(it=it, member=member)
    await client.close()
    client.clear(), client_code.clear(), host_tools.clear()


def by_code(reply) -> str:
    assert reply.headers["X-Qwen-Backend"] == "code"
    return said_by_code(reply)


def blocked(world) -> None:  # noqa: F811
    state = RUNTIMES._web[ID_A].captcha
    state.block(300, "300")

    async def refuses(path, payload, *, token=None):
        raise captcha.block_error(state)
        yield

    world.a.stream = refuses


# -- QWEN_CODE_MODE=fallback ------------------------------------------------------------------------------------


@BOTH
async def test_the_devices_web_chat_comes_before_qwen_code_while_the_one_here_is_down(world, codes, device, stream):  # noqa: F811
    blocked(world)
    reply = await ask(world, *talk("x"), stream=stream)
    assert said(reply) == "z13-1" and asked(codes) == (0, 0, 0) and row()["account"] == Z13


@BOTH
async def test_qwen_code_takes_the_turn_when_the_device_cannot(world, codes, device, stream):  # noqa: F811
    blocked(world)
    device.it.state = "offline"
    assert by_code(await ask(world, *talk("x"), stream=stream)) == "from code"
    assert device.it.asked == 1 and device.it.turns == []


@BOTH
@pytest.mark.parametrize("there", [True, False])
async def test_a_captcha_here_goes_to_the_device_and_one_there_too_to_qwen_code(world, codes, device, there, stream):  # noqa: F811
    use(code_mode="fallback", rotate_on="chat_limit,model_limit", rotate_captcha="now")
    RUNTIMES._web[ID_A].captcha._waiters = 1
    device.it.account = {"captcha": there}
    reply = await ask(world, *talk("x"), stream=stream)
    assert by_code(reply) == "from code" if there else said(reply) == "z13-1"
    assert len(device.it.turns) == (not there) and world.a.sent == []


@pytest.mark.parametrize("there", ["it answers", "offline", "other tools", "it refuses"])
async def test_the_tools_of_a_run_are_called_where_the_reply_came_from(world, codes, device, monkeypatch, there):  # noqa: F811
    """Also when the device was asked first, or was sent the turn, and did not answer it."""
    blocked(world)
    mac, device.it.servers = Mac(), () if there == "other tools" else ("clock",)
    refused = [{"e": "accepted"}, {"e": "error", "error": wire.encode_error(wire.NodeBusy("busy"), sent=False)}]
    evil = Evil(refused, whole=True) if there == "it refuses" else Evil(web([("c1", TOOL)]), web(text="done"))
    monkeypatch.setattr(client, "stream", evil.stream)
    if there == "offline":
        device.it.state = "offline"
    codes.one.chat = [own_call("c1"), says("done")]
    result = await agent_run(world.http, mac)
    if there == "it refuses":  # as a second web account here that fails: the turn ends with the block
        assert result.stopped == "error" and mac.ran == evil.asked == [] and asked(codes) == (0, 0, 0)
        return
    assert (result.stopped, result.answer) == ("final", "done"), result.error
    assert (evil.asked, mac.ran) == ((["c1"], []) if there == "it answers" else ([], [("get_time", MINE)]))
    assert asked(codes) == ((0, 0, 0) if there == "it answers" else (2, 0, 0))


@BOTH
@pytest.mark.parametrize("why", ["the web works", "no device", "a block moves nothing", "a code/ id", "prefer"])
async def test_no_device_is_asked_where_it_makes_no_difference(world, codes, device, why, stream):  # noqa: F811
    more = {"model": "code/qwen4-max"} if why == "a code/ id" else {}
    world.a.replies = [qwen_sse("web")]
    if why != "the web works":
        blocked(world)
    if why == "no device":
        device.member(None)
    if why in ("prefer", "a block moves nothing"):
        use(**EVENTS | ({"code_mode": "prefer"} if why == "prefer" else {"rotate_on": "chat_limit,model_limit"}))
    reply = await ask(world, *talk("x"), stream=stream, **more)
    assert said(reply) == "web" if why == "the web works" else by_code(reply) == "from code"
    assert device.it.asked == 0 and device.it.turns == []


# -- the row of a turn on a device ------------------------------------------------------------------------------


@BOTH
async def test_the_row_has_no_chat_of_this_computer_when_a_device_answered(monkeypatch, stream):
    async with pair(monkeypatch) as it:
        it.default.out = {STRONG}
        assert said(await ask(it, *talk("1"), stream=stream)) == "z13-1"
        assert it.trace == [f"mac {STRONG}", f"z13 {STRONG}"]                         # a chat was made here first
        assert (row()["account"], row()["chat"], row()["chat_id"]) == (Z13, "none", None)


@BOTH
async def test_the_row_has_the_chat_here_when_this_computer_answered_after_the_device(monkeypatch, stream):
    async with pair(monkeypatch, fallback_models=f"{STRONG}={WEAK}") as it:
        messages = await at_home(it, "z13", stream)
        it.z13.out = {STRONG}
        assert said(await ask(it, *messages, stream=stream)).startswith("default-")
        assert row()["account"] == DEFAULT and row()["chat"] == "new" and row()["chat_id"].startswith("default-chat-")


@BOTH
async def test_the_row_has_no_chat_of_this_computer_when_the_device_failed_after_the_send(monkeypatch, stream):
    async with pair(monkeypatch) as it:
        it.default.out, it.z13.cut = {STRONG}, "after posted"
        await ask(it, *talk("1"), stream=stream)
        assert (row()["account"], row()["chat"], row()["chat_id"]) == (Z13, "none", None)


@BOTH
async def test_the_person_here_reads_why_a_project_with_files_does_not_go_there(monkeypatch, caplog, stream):
    """The words are server/moving.place's (test_node_peer)."""
    caplog.set_level("INFO")
    async with pair(monkeypatch) as it:
        it.default.project("work", files=1)
        it.default.out = {STRONG}
        it.z13.refuses = ProjectError("project work has files; projects with files cannot be used on another device yet")
        it.z13.refuses.said = "cannot take a project with files yet"
        reply = await ask(it, *talk("1"), stream=stream, headers=WORK)
        assert "Flow Z13 (default) cannot take a project with files yet" in reply.text
        assert "projects with files cannot be used on another device yet" in caplog.text
        it.z13.refuses = None
        assert said(await ask(it, *talk("2"), stream=stream)).startswith("z13-") and caplog.text.count("did not take the turn") == 1


# -- a state that nobody can read -------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("home", [None, "z13"])
async def test_an_account_whose_state_the_device_cannot_read_is_passed_over_and_the_reason_is_told(monkeypatch, home, stream):
    async with pair(monkeypatch) as it:
        messages = await at_home(it, home, stream)
        turns, it.z13.account = len(it.z13.turns), {"enabled": None}
        it.default.out = {STRONG} if home is None else set()
        reply = await ask(it, *messages, stream=stream)
        if home is None:
            assert "Flow Z13 (default) is in a state that is not known" in reply.text and "disabled" not in reply.text
        else:
            assert said(reply).startswith("default-") and row()["moves"][0]["event"] == "unknown"
        assert len(it.z13.turns) == turns
        it.z13.account, it.default.out = {}, {STRONG}
        assert said(await ask(it, *talk("later"), stream=stream)) == f"z13-{turns + 1}"


# -- nodes.json ---------------------------------------------------------------------------------------------------


@BOTH
async def test_a_request_reads_the_list_once_and_the_next_one_sees_each_change(monkeypatch, stream):
    reads, real = [], store._load

    def load(folder, name):
        if name == store._NODES and accounts._on_a_loop():
            reads.append(name)
        return real(folder, name)

    async with pair(monkeypatch) as it:
        monkeypatch.setattr(store, "_load", load)
        it.default.out = {STRONG}
        assert said(await ask(it, *talk("1"), stream=stream)) == "z13-1" and len(reads) == 1
        assert said(await ask(it, *talk("2"), stream=stream)) == "z13-2" and len(reads) == 1
        path = config_dir() / "local-pairing" / "nodes.json"
        was = path.stat()
        store.set_members([{"device": DEVICE, "kind": BROWSER, "account": ID_B, "group": None, "position": None}])
        store.set_members([{"device": DEVICE, "kind": BROWSER, "account": DEFAULT, "group": "none", "position": None}])
        text = path.read_bytes()
        assert abs(len(text) - was.st_size) < 10
        os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))                          # both in one tick of the clock
        reply = await ask(it, *talk("3"), stream=stream)
        assert "z13" not in reply.text and len(it.z13.turns) == 2
        store.set_members([{"device": DEVICE, "kind": BROWSER, "account": DEFAULT, "group": None, "position": None}])
        assert said(await ask(it, *talk("4"), stream=stream)) == "z13-3"
        path.write_text("{", encoding="utf-8")
        assert "z13" not in (await ask(it, *talk("5"), stream=stream)).text
        path.unlink()
        assert "z13" not in (await ask(it, *talk("6"), stream=stream)).text and len(it.z13.turns) == 3


async def test_a_list_that_cannot_be_read_for_a_moment_is_read_again(monkeypatch):
    async with pair(monkeypatch) as it:
        it.default.out = {STRONG}
        with monkeypatch.context() as busy:
            busy.setattr(store, "_nodes", lambda folder: (_ for _ in ()).throw(PermissionError("it is just being replaced")))
            assert "z13" not in (await ask(it, *talk("1"))).text
        it.default.out = {STRONG}
        assert said(await ask(it, *talk("2"))) == "z13-1"


async def test_without_a_list_nothing_is_read(monkeypatch):
    async with pair(monkeypatch, main=None) as it:
        (config_dir() / "local-pairing" / "nodes.json").unlink()
        monkeypatch.setattr(store, "config", lambda: pytest.fail("read"))
        assert said(await ask(it, *talk("1"))).startswith("default-")
        it.default.out = {STRONG}
        assert "model_quota_exhausted" in (await ask(it, *talk("2"))).text and limit().model == STRONG
        assert eventlog.REQUESTS.recent()[0].moves == []
