"""``GET /ui/api/usage/tokens`` (send_log.SendLog.tokens) through create_app, on the real sends.db of a temporary home with a
clock moved by hand: the three windows, missing numbers apart from zeros, one request with several sends, who may read it, and
that rows which are dropped still count, once. Not shown by the fakes: which numbers the real Qwen reports."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing, contextmanager

import pytest

from account_fakes import ID_A, local, longest_stall
from qwen_proxy import send_log
from qwen_proxy.client import QwenClient
from qwen_proxy.errors import RateLimited
from qwen_proxy.send_log import CALLER, SENDS
from qwen_proxy.server import eventlog
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, get_settings, set_settings
from test_integration_chat import FakeQwen, qwen_sse, serve
from test_rollover_wiring import CAP, RollQwen, cross_the_cap
from test_send_log import CHAT, HI, Clock, limited, quick, rows, send, usage  # noqa: F401  (autouse fixture)

DAY = 86400.0
PATH = "/ui/api/usage/tokens"
OFF = {"enabled": False, "reason": "off", "since": None, "windows": None}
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
    assert await read() == {"enabled": True, "reason": None, "since": send_log._iso(now - 30 * DAY - 1), "windows": {
        "24h": window(2, 11, 22, 1), "30d": window(4, 1111, 2222, 111), "all": window(5, 11_111, 22_222, 1111)}}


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


NOTHING = {"enabled": True, "reason": None, "since": None, "windows": {name: window() for name in ("24h", "30d", "all")}}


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
        assert await read() == {"enabled": True, "reason": None, "since": send_log._iso(began), "windows": {
            "24h": window(1, 7, 3, 2), "30d": window(1, 7, 3, 2), "all": window(4, 1507, 153, 12, (1, 1, 2))}}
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
