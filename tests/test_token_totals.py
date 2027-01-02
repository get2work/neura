"""``GET /ui/api/usage/tokens`` (send_log.SendLog.tokens) through create_app, on the real sends.db of a temporary home with a
clock moved by hand: the three windows, missing numbers apart from zeros, one request with several sends, who may read it, and
that rows which are dropped still count, once. Then Freebuff (a fake page) and local models (a real loopback server; the other
device is this app again), one count per request. Not shown by the fakes: which numbers the real Qwen, Freebuff and engines report."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
from contextlib import asynccontextmanager, closing, contextmanager

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer, unused_port

from account_fakes import ID_A, local, longest_stall
from freebuff_fakes import MODEL as FREEBUFF, World, calls, tool
from qwen_proxy import send_log
from qwen_proxy.client import QwenClient
from qwen_proxy.errors import RateLimited
from qwen_proxy.freebuff.page import Finished, FreebuffError, PageState
from qwen_proxy.freebuff.stream import Delta, NativeTool, RunStream
from qwen_proxy.local import adapter, devices
from qwen_proxy.local.config import Config
from qwen_proxy.send_log import CALLER, SENDS
from qwen_proxy.server import eventlog
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, get_settings, set_settings
from test_integration_chat import FakeQwen, qwen_sse, serve
from test_local_devices import DEVICE, TURN, app, connection, ready, roster, wire  # noqa: F401  (fixtures)
from test_rollover_wiring import CAP, RollQwen, cross_the_cap
from test_send_log import CHAT, HI, Clock, limited, quick, rows, send, usage  # noqa: F401  (autouse fixture)

DAY = 86400.0
PATH = "/ui/api/usage/tokens"
OFF = {"enabled": False, "reason": "off", "since": None, "windows": None, "providers": None}
UNREADABLE = {**OFF, "reason": "unreadable"}


@pytest.fixture(autouse=True)
def wall(monkeypatch) -> Clock:
    """Half past an hour, so that a second more or less is in the same one."""
    moved = Clock()
    moved.now = 500_000 * 3600.0 + 1800
    monkeypatch.setattr(SENDS, "clock", moved)
    monkeypatch.setattr(SENDS, "_next_prune", {})
    return moved


async def read(qwen=None, **caller) -> dict:
    async with local(create_app(backend_factory=lambda: QwenClient(qwen or FakeQwen())), **caller) as http:
        answer = await http.get(PATH)
    assert answer.status_code == 200, answer.text
    return answer.json()


def window(requests=0, sent=0, received=0, cached=None, unknown=(0, 0, 0)) -> dict:
    return {"requests": requests, "sent": sent, "received": received, "cached": cached,
            **dict(zip(("sent_unknown", "received_unknown", "cached_unknown"), unknown))}


def only_qwen(since: str, windows: dict) -> dict:
    return {"enabled": True, "reason": None, "since": since, "windows": windows,
            "providers": [{"id": "qwen", "since": since, "windows": windows}]}


def full(prompt: int, completion: int, cached: int) -> dict:
    return usage(prompt, completion, prompt_tokens_details={"cached_tokens": cached})


@contextmanager
def request(name: str):
    """The sends in here belong to one request of a client."""
    token = eventlog._CURRENT.set(eventlog.RequestSummary(name, "", CHAT))
    try:
        yield
    finally:
        eventlog._CURRENT.reset(token)


def pruned(wall: Clock) -> None:
    """Drop what is due, as the first write after an hour does; that write is a refused send, which is not counted."""
    SENDS._next_prune.clear()
    send(SENDS, RateLimited("x", status=429))
    assert SENDS.flush(60)


# -- what is counted ---------------------------------------------------------------------------------


async def test_the_windows_begin_exactly_24_hours_and_30_days_ago(wall):
    now = wall.now
    for age, tokens in ((30 * DAY + 1, 10_000), (30 * DAY, 1000), (DAY + 1, 100), (DAY, 10), (0, 1)):
        wall.now = now - age
        send(SENDS, usage=full(tokens, 2 * tokens, tokens // 10))
    wall.now = now
    assert await read() == only_qwen(send_log._iso(now - 30 * DAY - 1), {
        "24h": window(2, 11, 22, 1), "30d": window(4, 1111, 2222, 111), "all": window(5, 11_111, 22_222, 1111)})


async def test_a_number_that_was_not_reported_is_no_zero():
    send(SENDS, usage=full(0, 0, 0))
    assert (await read())["windows"]["all"] == window(1, 0, 0, 0)
    send(SENDS)
    send(SENDS, usage={"input_tokens": 7})
    assert (await read())["windows"]["all"] == window(3, 7, 0, 0, (1, 2, 2))


async def test_cached_is_null_when_no_request_of_the_window_reported_it(wall):
    send(SENDS, usage=full(50, 5, 40))
    wall.now += 2 * DAY
    send(SENDS, usage=usage(9, 1))
    found = (await read())["windows"]
    assert found["24h"] == window(1, 9, 1, None, (0, 0, 1)) and found["30d"] == window(2, 59, 6, 40, (0, 0, 1))


NOTHING = {"enabled": True, "reason": None, "since": None, "windows": {name: window() for name in ("24h", "30d", "all")}, "providers": []}


async def test_nothing_recorded_yet():
    assert await read() == NOTHING
    assert not SENDS.path.exists()


async def test_every_account_route_and_caller_counts_and_only_numbers_are_told():
    for account, route in (("default", "web"), (ID_A, "web"), (CALLER, "web"), ("default", "code")):
        send(SENDS, account=account, route=route, usage=full(10, 1, 5))
    found = await read()
    assert found["windows"]["24h"] == window(4, 40, 4, 20)
    assert not any(isinstance(value, str) for tally in found["windows"].values() for value in tally.values())


async def test_a_refused_send_counts_only_with_tokens(wall):
    send(SENDS, RateLimited("x", status=429))
    send(SENDS, limited(wall))
    assert await read() == NOTHING
    send(SENDS, limited(wall), usage=usage(30, 12))  # the limit's sentence came as an answer
    assert (await read())["windows"]["all"] == window(1, 30, 12, None, (0, 0, 1))


async def test_the_sends_of_one_request_are_one_request_with_all_their_tokens():
    """A real turn that is refused and asked again, then one whose chat is full: summary and new chat."""
    qwen = FakeQwen(qwen_sse("I'm sorry, but I can't help with that."), qwen_sse("Sure.", rid="r2"))
    async with local(create_app(backend_factory=lambda: QwenClient(qwen))) as http:
        assert "Sure." in (await http.post(CHAT, json={"messages": HI})).text
        found = (await http.get(PATH)).json()["windows"]["24h"]
    made = await asyncio.to_thread(rows)
    assert [row["kind"] for row in made] == ["turn", "retry"] and made[0]["prompt"] == made[1]["prompt"] == 3
    assert (found["requests"], found["sent"], found["received"]) == (1, 6, sum(row["completion"] for row in made))


async def test_a_rollovers_summary_is_part_of_its_request():
    set_settings(Settings(chat_title="", update_check=False, reuse_max_chars=CAP))
    with serve(RollQwen()) as http:
        await asyncio.to_thread(cross_the_cap, http)
    made = await asyncio.to_thread(rows)
    found = (await read())["windows"]["24h"]
    assert [row["kind"] for row in made] == ["turn", "summary", "turn"] and found["requests"] == 2
    assert found["sent"] == sum(row["prompt"] for row in made)


async def test_one_send_without_numbers_makes_its_request_incomplete_once():
    with request("r1"):
        send(SENDS, asyncio.TimeoutError())
        send(SENDS, asyncio.TimeoutError())
        send(SENDS, usage=full(10, 1, 5))
    assert (await read())["windows"]["24h"] == window(1, 10, 1, 5, (1, 1, 1))


async def speak(text: str) -> dict:
    """Read something aloud over the real route: ``text`` is the reply that is read. The tally of all time after it."""
    audio = f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'tts': 'AQAC'}}]})}\n\n"
    async with local(create_app(backend_factory=lambda: QwenClient(FakeQwen(text, audio)))) as http:
        assert (await http.post("/v1/audio/speech", json={"input": "Say it"})).status_code == 200
        return (await http.get(PATH)).json()["windows"]["all"]


async def test_the_audio_of_a_reply_has_no_tokens_that_could_be_missing(wall):
    found = await speak(qwen_sse("Say it"))
    [turn, voice] = await asyncio.to_thread(rows)
    assert (turn["kind"], voice["kind"], voice["prompt"]) == ("speech", "voice", None)
    told = window(1, turn["prompt"], turn["completion"], turn["cached"], (0, 0, int(turn["cached"] is None)))
    assert turn["prompt"] and found == told
    wall.now += (send_log.KEEP_DAYS + 1) * DAY
    pruned(wall)
    assert (await read())["windows"]["all"] == told and all(row["accepted"] == 0 for row in rows())


async def test_a_reply_read_aloud_that_came_without_numbers_is_still_unknown(wall):
    silent = "".join(f"{part}\n\n" for part in qwen_sse("Say it").split("\n\n") if part and "usage" not in part)
    unknown = window(1, unknown=(1, 1, 1))
    assert await speak(silent) == unknown
    wall.now += (send_log.KEEP_DAYS + 1) * DAY
    pruned(wall)
    assert (await read())["windows"]["all"] == unknown


# -- who, and when it cannot be told --------------------------------------------------------------------


async def test_other_computers_are_refused_whether_or_not_accounts_were_added():
    send(SENDS, usage=full(10, 1, 5))
    async with local(create_app(backend_factory=lambda: QwenClient(FakeQwen())), client=("192.168.1.9", 5)) as there:
        answer = await there.get(PATH)
    assert answer.status_code == 403 and answer.json()["error"]["code"] == "forbidden"


async def test_off_is_not_enabled_whatever_was_recorded_before():
    send(SENDS, usage=full(10, 1, 5))
    assert (await read())["enabled"] is True
    get_settings().send_log = False
    assert await read() == OFF


@pytest.mark.parametrize("damage", ["no database", "a page overwritten", "another version"])
async def test_a_file_that_cannot_be_read_is_not_enabled_and_left_as_it_is(damage):
    for _ in range(200):
        send(SENDS, usage=full(10, 1, 5))
    assert SENDS.flush(60)
    if damage == "another version":
        with closing(sqlite3.connect(SENDS.path)) as db:
            db.execute("PRAGMA user_version = 99")
    else:
        raw = bytearray(SENDS.path.read_bytes())
        start = 0 if damage == "no database" else 4096
        raw[start:] = b"\xa5" * (len(raw) - start)
        SENDS.path.write_bytes(raw)
    before = SENDS.path.read_bytes()
    assert await read() == UNREADABLE and SENDS.path.read_bytes() == before
    get_settings().send_log = False
    assert await read() == OFF  # which is what the person can change


async def test_a_file_that_stays_locked_is_unreadable(monkeypatch):
    send(SENDS, usage=full(10, 1, 5))
    assert SENDS.flush(60)
    monkeypatch.setattr(send_log, "_BUSY_SECONDS", 0.1)
    with closing(sqlite3.connect(SENDS.path, isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")
        assert await read() == UNREADABLE
    assert (await read())["windows"]["all"]["sent"] == 10


async def test_a_locked_file_holds_up_nothing_else():
    send(SENDS, usage=full(10, 1, 5))
    assert await asyncio.to_thread(SENDS.flush, 60)
    with closing(sqlite3.connect(SENDS.path, isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")

        async def release() -> None:
            await asyncio.sleep(1)
            other.execute("COMMIT")

        worst, (found, _) = await longest_stall(asyncio.gather(read(), release()))
    assert found["windows"]["all"]["sent"] == 10 and worst < 0.5


# -- rows that are dropped -------------------------------------------------------------------------------


async def test_rows_past_their_days_still_count_once(wall):
    began = wall.now
    send(SENDS, usage=full(1000, 100, 10))
    send(SENDS, usage=usage(500, 50))
    wall.now += 2 * 3600
    send(SENDS)
    wall.now = began + (send_log.KEEP_DAYS + 1) * DAY
    send(SENDS, usage=full(7, 3, 2))
    for _ in range(3):
        pruned(wall)
        assert await read() == only_qwen(send_log._iso(began), {
            "24h": window(1, 7, 3, 2), "30d": window(1, 7, 3, 2), "all": window(4, 1507, 153, 12, (1, 1, 2))})
    assert [row["prompt"] for row in rows() if row["accepted"]] == [7]
    wall.now += (send_log.KEEP_DAYS + 1) * DAY
    pruned(wall)
    assert (await read())["windows"] == {"24h": window(), "30d": window(), "all": window(4, 1507, 153, 12, (1, 1, 2))}


async def test_dropped_rows_none_of_which_told_a_number_leave_it_unknown(wall):
    send(SENDS, usage=usage(5, 1))
    wall.now += (send_log.KEEP_DAYS + 1) * DAY
    pruned(wall)
    assert (await read())["windows"]["all"] == window(1, 5, 1, None, (0, 0, 1))


async def test_what_the_size_limit_drops_still_counts_in_the_short_windows(wall, monkeypatch):
    began = wall.now
    for n in range(80):
        wall.now = began + 600 * n  # 13 hours
        send(SENDS, usage=full(10, 1, 5))
    assert SENDS.flush(60)
    monkeypatch.setattr(send_log, "MAX_BYTES", 0)
    whole = {name: window(80, 800, 80, 400) for name in ("24h", "30d", "all")}
    for _ in range(3):
        pruned(wall)
        assert (await read())["windows"] == whole
    assert len(rows()) < 45
    wall.now = began + DAY + 7200  # the first 2 hours are out of the 24, whether or not their rows are there
    found = (await read())["windows"]
    assert found["24h"]["requests"] == 80 - 15 and found["30d"] == found["all"] == whole["all"]  # to a whole hour


async def test_the_sends_of_one_request_are_dropped_together(wall):
    began = wall.now
    with request("r1"):
        send(SENDS, asyncio.TimeoutError())
        wall.now += 60
        send(SENDS, usage=full(10, 1, 5))
    whole = window(1, 10, 1, 5, (1, 1, 1))
    wall.now = began + send_log.KEEP_DAYS * DAY + 30  # between the two
    pruned(wall)
    assert (await read())["windows"]["all"] == whole
    wall.now += 60
    pruned(wall)
    assert (await read())["windows"]["all"] == whole and [row["request"] for row in rows() if row["accepted"] != 0] == []


async def test_a_send_that_ends_after_the_rows_around_it_were_dropped_counts_once(wall):
    one = SENDS.send(account="default", route="web", model="qwen4-max", asked="qwen4-max")
    one.begin()
    wall.now += (send_log.KEEP_DAYS + 1) * DAY  # the clock was wrong when it began
    pruned(wall)
    one.end(usage=full(10, 1, 5))
    pruned(wall)
    assert (await read())["windows"]["all"] == window(1, 10, 1, 5)
    pruned(wall)
    assert (await read())["windows"]["all"] == window(1, 10, 1, 5) and all(row["accepted"] == 0 for row in rows())


async def test_the_sum_and_the_deletion_are_one_transaction(wall):
    send(SENDS, usage=full(10, 1, 5))
    assert SENDS.flush(60)
    with closing(sqlite3.connect(SENDS.path)) as db:
        db.execute("CREATE TRIGGER fails BEFORE DELETE ON sends BEGIN SELECT RAISE(ABORT, 'no'); END")
        db.commit()
    wall.now += (send_log.KEEP_DAYS + 1) * DAY
    pruned(wall)  # adds up the sends and fails to delete them
    assert (await read())["windows"]["all"] == window(1, 10, 1, 5) and [row["prompt"] for row in rows()] == [10]
    with closing(sqlite3.connect(SENDS.path)) as db:
        db.execute("DROP TRIGGER fails")
        db.commit()
    pruned(wall)
    assert (await read())["windows"]["all"] == window(1, 10, 1, 5) and [row["prompt"] for row in rows()] == [None]


async def test_a_file_of_an_earlier_version_is_read_and_then_kept_up(wall):
    send(SENDS, usage=full(10, 1, 5))
    assert SENDS.flush(60)

    def tables() -> list[str]:
        with closing(sqlite3.connect(SENDS.path)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1  # that version can go on with the file
            return [name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]

    assert tables() == ["limits", "sends", "uploads"] and (await read())["windows"]["all"] == window(1, 10, 1, 5)
    wall.now += (send_log.KEEP_DAYS + 1) * DAY
    pruned(wall)
    assert tables() == ["dropped", "limits", "sends", "uploads"] and (await read())["windows"]["all"] == window(1, 10, 1, 5)


# -- Freebuff and local models ---------------------------------------------------------------------------


BOTH = pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
COUNTS = {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23, "prompt_tokens_details": {"cached_tokens": 8}}
HERE = {"model": "local/tiny", "messages": HI}


async def totals() -> dict[str, dict]:
    """What is told of each provider in all time, in its order."""
    return {row["id"]: row["windows"]["all"] for row in (await read())["providers"]}


@pytest.fixture
async def engine():
    """A server as llama.cpp is one. ``usage``: what it reports; ``status``: how it refuses."""

    class Engine:
        usage: dict | None = COUNTS
        status = 200

        def __init__(self) -> None:
            self.asked = 0
            self.app = create_app(backend_factory=lambda: QwenClient(FakeQwen()))

        async def answer(self, request: web.Request) -> web.StreamResponse:
            self.asked += 1
            body, told = await request.json(), {} if self.usage is None else {"usage": self.usage}
            if self.status != 200:
                return web.json_response({}, status=self.status)
            if not body["stream"]:
                return web.json_response({"choices": [{"message": {"role": "assistant", "content": "yes"}, "finish_reason": "stop"}], **told})
            parts = [{"choices": [{"delta": {"content": "yes"}, "finish_reason": "stop"}]}, *([{"choices": [], **told}] if told else [])]
            return web.Response(text="".join(f"data: {json.dumps(part)}\n\n" for part in parts) + "data: [DONE]\n\n",
                                content_type="text/event-stream")

        def at(self, url: str) -> None:
            self.app.state.providers.local.config = Config(mode="external", url=url, model="m", preset="custom", alias="tiny",
                                                           context=4096, max_tokens=256, timeout=25)

        async def ask(self, path: str = CHAT, **body):
            async with local(self.app) as http:
                return await http.post(path, json={**HERE, **body})

    found, server = Engine(), web.Application()
    server.router.add_post("/v1/chat/completions", found.answer)
    async with TestServer(server) as running:
        found.at(str(running.make_url("/v1")))
        yield found


@BOTH
async def test_each_provider_alone_and_all_together_in_order(wall, monkeypatch, engine, stream):
    began = wall.now
    assert (await engine.ask(stream=stream)).status_code == 200
    found = await read()
    day = window(1, 20, 3, 8)
    assert found["providers"] == [{"id": "local", "since": send_log._iso(began), "windows": {"24h": day, "30d": day, "all": day}}]
    assert {name: found[name] for name in NOTHING if name != "providers"} == {name: NOTHING[name] for name in NOTHING if name != "providers"}
    wall.now += 2 * DAY
    world = World(monkeypatch)
    world.page.replies = ["a", "b"]
    for _ in range(2):
        assert (await world.ask(stream=stream)).status_code == 200
    freebuff = window(2, 22, 10, None, (0, 0, 2))
    assert await totals() == {"freebuff": freebuff, "local": day}
    send(SENDS, usage=full(10, 1, 5))
    found = await read()
    assert [row["id"] for row in found["providers"]] == ["qwen", "freebuff", "local"]
    assert found["providers"][0] == {"id": "qwen", "since": found["since"], "windows": found["windows"]}
    assert found["windows"]["all"] == window(1, 10, 1, 5)
    assert [row["since"] for row in found["providers"]] == [send_log._iso(t) for t in (wall.now, wall.now, began)]
    assert found["providers"][2]["windows"] == {"24h": window(), "30d": day, "all": day}


@BOTH
async def test_numbers_that_freebuff_or_an_engine_does_not_report_are_unknown(monkeypatch, engine, stream):
    engine.usage = None
    assert (await engine.ask(stream=stream)).status_code == 200
    engine.usage = {name: COUNTS[name] for name in COUNTS if name != "prompt_tokens_details"}
    assert (await engine.ask(stream=stream)).status_code == 200
    world = World(monkeypatch)
    world.page.replies, real = ["a", "b"], world.page.reply
    told = [None, {"input_tokens": 11}]

    async def reply(timeout):
        async for item in real(timeout):
            yield dataclasses.replace(item, usage=told.pop(0)) if isinstance(item, Finished) else item

    world.page.reply = reply
    for _ in range(2):
        assert (await world.ask(stream=stream)).status_code == 200
    assert await totals() == {"freebuff": window(2, 11, 0, None, (1, 2, 2)), "local": window(2, 20, 3, None, (1, 1, 2))}


async def test_what_freebuff_tells_of_its_cache_counts_and_the_client_gets_the_usage_it_always_got(monkeypatch):
    world = World(monkeypatch)
    world.page.replies, real = ["a", "b", "c"], world.page.reply
    told = [{"inputTokens": 10892, "cachedInputTokens": 3200, "outputTokens": 28, "reasoningOutputTokens": 0, "totalTokens": 10920},
            {"inputTokens": 5, "cachedInputTokens": 0, "outputTokens": 1, "totalTokens": 6}, {"inputTokens": 7, "outputTokens": "x"}]

    async def reply(timeout):
        run = RunStream()
        run._metrics({"usage": told.pop(0)})
        async for item in real(timeout):
            yield dataclasses.replace(item, usage=run.usage) if isinstance(item, Finished) else item

    world.page.reply = reply
    given = [(await world.ask(str(n))).json()["usage"] for n in range(2)]
    assert given == [{"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c} for p, c in ((10892, 28), (5, 1))]
    assert await totals() == {"freebuff": window(2, 10897, 29, 3200)}
    assert (await world.ask("2")).json()["usage"] == {"prompt_tokens": 7, "completion_tokens": 0, "total_tokens": 7}
    assert await totals() == {"freebuff": window(3, 10904, 29, 3200, (0, 1, 1))}


@BOTH
async def test_what_was_not_sent_or_was_refused_does_not_count(monkeypatch, engine, stream):
    world = World(monkeypatch)
    for body in ({"files": [{"id": "f"}]}, {"model": "freebuff/other"}):
        assert (await world.ask(stream=stream, **body)).status_code >= 400
    world.page.shown = PageState("limit")
    assert (await world.ask(stream=stream)).status_code == 429 and world.page.sent == []
    for body in ({"n": 2}, {"model": "local/other"}):
        assert (await engine.ask(stream=stream, **body)).status_code >= 400
    assert engine.asked == 0
    engine.status = 400
    assert "HTTP 400" in (await engine.ask(stream=stream)).text and engine.asked == 1
    engine.at(f"http://127.0.0.1:{unused_port()}/v1")
    assert "Could not connect" in (await engine.ask(stream=stream)).text
    async with local(engine.app) as http:
        assert (await http.get("/v1/models?provider=local")).status_code == 200
    assert await read() == NOTHING and not SENDS.path.exists()


async def test_what_was_sent_and_then_failed_counts_without_numbers(monkeypatch, engine):
    world = World(monkeypatch)
    world.page.replies = [[Delta("par"), FreebuffError("freebuff_lost", "It broke off.", 502, uncertain=True)], [asyncio.Event()]]
    assert (await world.ask()).status_code == 502
    leaves = asyncio.create_task(world.ask())
    while len(world.page.sent) < 2:
        await asyncio.sleep(0.01)
    leaves.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaves
    while world.page.log[-1] != "stop" or world.session._turns.locked():  # the answer is stopped after the client is gone
        await asyncio.sleep(0.01)
    engine.status = 500
    assert (await engine.ask()).status_code == 502
    assert await totals() == {"freebuff": window(2, unknown=(2, 2, 2)), "local": window(1, unknown=(1, 1, 1))}


async def test_a_client_that_leaves_between_the_parts_is_one_request(monkeypatch):
    world = World(monkeypatch, freebuff_max_chars=10_000)
    world.page.parts[2] = [asyncio.Event()]
    leaves = asyncio.create_task(world.ask("word " * 4_000))
    while len(world.page.sent) < 2:
        await asyncio.sleep(0.01)
    leaves.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaves
    while world.page.log[-1] != "stop" or world.session._turns.locked():
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert await totals() == {"freebuff": window(1, 11, 5, None, (1, 1, 1))}


async def test_all_messages_of_one_freebuff_request_are_one_request_with_all_their_tokens(monkeypatch):
    world = World(monkeypatch, freebuff_max_chars=10_000)
    world.page.replies = ["fine"]
    assert (await world.ask("word " * 4_000)).status_code == 200
    parts = len(world.page.sent)
    assert parts > 1 and await totals() == {"freebuff": window(1, 11 * parts, 5 * parts, None, (0, 0, 1))}
    world.page.replies = [[NativeTool("list_directory"), Delta("Empty.")], calls(("read_file", {"path": "a"}))]
    assert (await world.ask(tools=[tool()])).status_code == 200 and len(world.page.sent) == parts + 2
    assert await totals() == {"freebuff": window(2, 11 * (parts + 2), 5 * (parts + 2), None, (0, 0, 2))}


async def test_the_other_ways_in_count_too(monkeypatch, tmp_path, engine):
    from test_h_server import tools_with
    from test_integration_entrypoints import asgi_http

    async with local(engine.app) as http:
        assert (await http.post("/v1/completions", json={"model": "local/tiny", "prompt": "Hi"})).status_code == 200
    world = World(monkeypatch)
    world.page.replies = ["Paris."]
    for application, model in ((world.app, FREEBUFF), (engine.app, "local/tiny")):
        text, failed = await tools_with(asgi_http(application), mcp_config=tmp_path / "mcp.json").dispatch(
            "ask_qwen", {"prompt": "Capital?", "model": model})
        assert not failed, text
    assert await totals() == {"freebuff": window(1, 11, 5, None, (0, 0, 1)), "local": window(2, 40, 6, 16)}


@BOTH
async def test_a_model_of_another_device_counts_once_where_it_was_asked(app, ready, wire, monkeypatch, stream):  # noqa: F811
    """The other device is this process too, so what it counted itself would be here as well."""
    roster(dict(DEVICE, allow_inference=True))

    async def answer(url, payload, *, stream, **kwargs):
        part = {"role": "assistant", "content": "ok"}
        yield {"choices": [{"delta" if stream else "message": part, "finish_reason": "stop"}], "usage": COUNTS}

    monkeypatch.setattr(adapter, "complete", answer)
    headers = {"X-Local-Device": "studio"}
    async with connection(app) as http:
        for body in (TURN, {**TURN, "stream_options": {"include_usage": False}}) if stream else (TURN,):
            answered = await http.post(CHAT, headers=headers, json={**body, "stream": stream})
            assert answered.status_code == 200 and "error" not in answered.text, answered.text
        # Of its cache a device tells nothing, nor of any number in a stream that was asked for without them.
        told = {"local": window(2, 20, 3, None, (1, 1, 2)) if stream else window(1, 20, 3, None, (0, 0, 1))}
        assert await totals() == told
        real = wire.scopes
        wire.scopes = "management"
        assert (await http.post(CHAT, headers=headers, json={**TURN, "stream": stream})).status_code == 403
        wire.scopes, wire.offline = real, True
        assert (await http.post(CHAT, headers=headers, json={**TURN, "stream": stream})).status_code >= 400
    assert await totals() == told


@BOTH
async def test_a_device_that_refuses_the_request_itself_does_not_count_and_one_that_breaks_off_does(app, ready, wire, monkeypatch, stream):  # noqa: F811
    roster(dict(DEVICE, allow_inference=True))
    real = devices._request

    @asynccontextmanager
    async def answers(device, payload, **kwargs):
        if "inference" in payload:
            raise devices._failed(status)
        async with real(device, payload, **kwargs) as response:
            yield response

    monkeypatch.setattr(devices, "_request", answers)
    async with connection(app) as http:
        for status, told in ((409, {}), (503, {}), (504, {"local": window(1, unknown=(1, 1, 1))})):
            answer = await http.post(CHAT, headers={"X-Local-Device": "studio"}, json={**TURN, "stream": stream})
            assert answer.status_code == status and await totals() == told


async def test_a_request_that_another_device_asked_for_is_not_counted_here(app, ready, monkeypatch):  # noqa: F811
    from test_local_devices import AUTH, INFER, PEER, TOKEN

    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_TOKEN", TOKEN)
    monkeypatch.setenv("QWEN_PROXY_LOCAL_PEER_ALLOW", "inference")
    async with connection(app) as http:
        assert (await http.post(PEER, headers=AUTH, json=INFER)).status_code == 200
    assert len(ready[1]) == 1 and await read() == NOTHING


async def test_the_windows_of_the_others_begin_exactly_too_and_no_sum_changes_when_rows_become_one(wall):
    now, SENDS._next_prune = wall.now, {SENDS.path: float("inf")}
    for age, tokens in ((400 * DAY, 100_000), (400 * DAY - 60, 10_000), (30 * DAY + 1, 1000), (30 * DAY, 100), (DAY + 1, 10), (DAY, 1)):
        wall.now = now - age
        SENDS.used("local", [full(tokens, 2 * tokens, tokens)])
        SENDS.used("freebuff", [{"input_tokens": tokens}])
    wall.now = now
    windows = {"24h": window(1, 1, 2, 1), "30d": window(3, 111, 222, 111), "all": window(6, 111_111, 222_222, 111_111)}
    assert len(rows("others")) == 12
    for _ in range(3):
        [freebuff, here] = (await read())["providers"]
        assert here == {"id": "local", "since": send_log._iso(now - 400 * DAY), "windows": windows}
        assert freebuff["windows"]["all"] == window(6, 111_111, 0, None, (0, 6, 6)) and freebuff["since"] == here["since"]
        pruned(wall)
        assert sorted(row["requests"] for row in rows("others")) == [1] * 8 + [2, 2]
    wall.now += 200 * DAY
    for _ in range(2):
        SENDS.used("local", [full(1, 2, 1)])
    assert SENDS.flush(60)
    wall.now += 200 * DAY
    pruned(wall)
    assert (await totals())["local"] == window(8, 111_113, 222_226, 111_113) and [row["requests"] for row in rows("others")][-1] == 2


async def test_dropped_sends_and_the_others_do_not_touch_each_other(wall):
    send(SENDS, usage=full(10, 1, 5))
    SENDS.used("local", [full(20, 3, 8)])
    wall.now += (send_log.KEEP_DAYS + 1) * DAY
    pruned(wall)
    assert await totals() == {"qwen": window(1, 10, 1, 5), "local": window(1, 20, 3, 8)}


async def test_off_records_nothing_of_the_others(monkeypatch, engine):
    world = World(monkeypatch, send_log=False)
    world.page.replies = ["a"]
    assert (await world.ask()).status_code == (await engine.ask()).status_code == 200
    assert await read() == OFF and not SENDS.path.exists()
    get_settings().send_log = True
    assert await read() == NOTHING


async def test_a_record_that_fails_harms_no_request(monkeypatch, engine, caplog):
    monkeypatch.setattr(send_log, "_OTHERS", "no SQL")
    for stream in (False, True):
        answer = await engine.ask(stream=stream)
        assert answer.status_code == 200 and "yes" in answer.text
        assert await asyncio.to_thread(SENDS.flush, 60)
    assert await read() == NOTHING and caplog.text.count("could not write") == 1


async def test_a_file_of_an_earlier_version_gets_the_others_and_that_version_can_go_on_with_it(engine, wall):
    send(SENDS, usage=full(10, 1, 5))
    assert SENDS.flush(60)

    def tables() -> dict[str, str]:
        assert SENDS.flush(60)
        with closing(sqlite3.connect(SENDS.path)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1 and db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            return dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"))

    before = tables()
    assert before.keys() == {"limits", "sends", "uploads"} and await totals() == {"qwen": window(1, 10, 1, 5)}
    assert (await engine.ask()).status_code == 200
    after = tables()
    assert after.keys() - before.keys() == {"others"} and before.items() <= after.items()
    with closing(sqlite3.connect(SENDS.path)) as db:  # what the earlier version does: it knows the other tables only
        db.execute("INSERT INTO sends (id, t, account, route, kind, accepted, outcome, prompt, completion, cached) "
                   "VALUES ('x', ?, 'default', 'web', 'turn', 1, 'ok', 7, 2, 0)", (wall.now,))
        db.commit()
    assert await totals() == {"qwen": window(2, 17, 3, 5), "local": window(1, 20, 3, 8)}


async def test_nothing_but_numbers_is_kept_and_what_is_computed_from_sends_does_not_see_them(monkeypatch, engine):
    world = World(monkeypatch)
    world.page.replies = ["SECRET"]
    await world.ask("SECRET")
    await engine.ask(messages=[{"role": "user", "content": "SECRET"}])
    kept = rows("others")
    assert [row["provider"] for row in kept] == ["freebuff", "local"] and {*kept[0]} == {"provider", "t", *window()}
    assert b"SECRET" not in SENDS.path.read_bytes()
    assert rows() == rows("limits") == [] and SENDS.estimates()["rows"] == [] and SENDS.estimates()["since"] is None
    assert SENDS.report(30)["accounts"] == [] and SENDS.recent(["default"], "web", "qwen4-max") == {"default": 0}
