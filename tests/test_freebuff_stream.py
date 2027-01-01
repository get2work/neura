"""The parser of Freebuff's run stream against what its page really received on 2027-01-01 (tests/fixtures/freebuff)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from qwen_proxy.freebuff.stream import Delta, Incomplete, NativeTool, Run, RunStream, SseText, Unclear

FIXTURES = Path(__file__).parent / "fixtures" / "freebuff"
ANSWERS = {
    "raw": '## Test\nA line with `inline code`, **bold** and a backslash C:\\temp.\n```json\n'
           '{"path": "C:\\\\temp\\\\a.txt", "quote": "he said \\"hi\\""}\n```',
    "call": '{"tool_calls": [{"name": "get_weather", "arguments": {"city": "Oslo"}}]}',
    "result": "In Oslo it is -7\N{DEGREE SIGN}C right now, with light snow.",
    "two_calls": '{"tool_calls": [{"name": "neura_read_file", "arguments": {"path": "notes/a.txt"}}, '
                 '{"name": "neura_read_file", "arguments": {"path": "notes/b.txt"}}]}',
}


def frames(name: str) -> list[dict]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def fed(run: RunStream, items: list[dict]) -> tuple[str, str, list[str]]:
    found = [item for frame in items for item in run.feed(frame)]
    return ("".join(d.text for d in found if isinstance(d, Delta) and not d.thinking),
            "".join(d.text for d in found if isinstance(d, Delta) and d.thinking),
            [d.name for d in found if isinstance(d, NativeTool)])


@pytest.mark.parametrize("name", ANSWERS)
def test_the_recorded_answers_come_out_raw_and_once(name):
    run = RunStream()
    text, _, native = fed(run, frames(name))
    assert text == run.text == ANSWERS[name] and native == []
    assert run.over and run.status == "completed" and run.finished and run.error is None
    assert run.usage["input_tokens"] > 10_000 and run.compacts_at == 300_000 and 0 < run.context < 20_000


def test_a_run_with_tools_of_their_own_goes_on_to_its_answer():
    run = RunStream()
    text, thought, native = fed(run, frames("own_tools"))
    assert native == ["read_file"]  # said once, although it used three
    assert text == run.text and text.startswith("I can't read those files yet") and text.endswith("what they say.")
    assert thought.startswith("The tool read_file is not available") and thought.count("The tool read_file") == 1
    assert run.status == "completed"


@pytest.mark.parametrize("said,expected", [([], 0), (None, 0), ([{"preTokens": 314_941, "durationMs": 1, "trigger": "auto"}], 1), ({"n": 1}, 1)])
def test_a_shortened_chat_is_noticed(said, expected):
    run = RunStream()
    fed(run, [{"v": 1, "status": "running", "questions": [], "events": [{"id": "1", "kind": "user", "payload": {"prompt": "p"}}, {
        "id": "2", "kind": "metrics", "payload": {"context": {"usedTokens": 228_403, "compactionThresholdTokens": 300_000}, "compactions": said}}]}])
    assert (run.compactions, run.context, run.compacts_at) == (expected, 228_403, 300_000)


def test_a_stopped_run_is_over_without_an_end():
    run = RunStream()
    text, _, _ = fed(run, frames("stopped"))
    assert run.over and run.status == "cancelled" and run.finished is None and text == run.text and text.startswith("one\ntwo\nthree")


def test_a_stream_that_is_asked_for_again_gives_nothing_twice():
    items = frames("two_calls")
    for upto in range(len(items)):
        run = RunStream()
        first, _, _ = fed(run, items[:upto])
        again, _, _ = fed(run, items)
        assert first + again == ANSWERS["two_calls"] == run.text, upto


def test_bytes_cut_anywhere_give_the_same_frames():
    items = frames("result")
    data = "".join(f"data: {json.dumps(item, ensure_ascii=False)}\n\n" for item in items).encode()
    for size in (1, 7, 1000):
        reader = SseText()
        assert [f for i in range(0, len(data), size) for f in reader.feed(data[i:i + size])] == items
    assert SseText().feed(b': hello\n\ndata: ""\n\ndata: {"a": 1}\r\n\r\n') == [{"a": 1}]


def changed(name: str, change) -> list[dict]:
    items = copy.deepcopy(frames(name))
    change(items)
    return items


def other_chunk(items):
    next(e for f in items for e in f["events"] if e["kind"] == "chunk")["payload"] = {"type": "new_kind", "text": "x"}


def other_end(items):  # without an error the answer would only be shorter
    [e for f in items for e in f["events"] if e["kind"] == "chunk"][-1]["payload"] = {"type": "new_kind", "text": "x"}


def no_finish(items):
    for frame in items:
        frame["events"] = [e for e in frame["events"] if (e["payload"] or {}) != {} and not (
            isinstance(e["payload"], dict) and e["payload"].get("type") == "finish")]


def replaced(items):
    at = next(i for i, f in enumerate(items) if f.get("preview", {}).get("parts"))
    items[at + 1]["events"][0]["payload"] = "something else"


@pytest.mark.parametrize("change", [
    other_chunk, other_end, no_finish, replaced, lambda items: items[1].update(v=2), lambda items: items[1].update(events={}),
    lambda items: items[1].update(preview={"base": "9", "parts": "x"}), lambda items: items[2]["preview"].pop("base"),
    lambda items: items[2]["preview"]["parts"].append({"kind": "new", "text": "x"}),
])
def test_another_form_is_an_error_and_no_half_answer(change):
    with pytest.raises(Unclear) as caught:
        fed(RunStream(), changed("two_calls", change))
    assert "neura_read_file" not in str(caught.value)


@pytest.mark.parametrize("data", [b"data: {broken\n\n", b"data: [1]\n\n", b"data: \xff\xfe\n\n"])
def test_bytes_that_are_no_events_are_an_error(data):
    with pytest.raises(Unclear):
        SseText().feed(data)


def given(items) -> str:
    return "".join(d.text for d in items if isinstance(d, Delta) and not d.thinking)


@pytest.mark.parametrize("name", ANSWERS)
def test_a_run_that_lost_any_frame_gives_the_whole_answer_or_none(name):
    items = frames(name)
    stored = [event for frame in items for event in frame["events"]]
    for lost in range(len(items)):
        run, text, holed = Run(), "", False
        run.opened(0)
        for frame in items[:lost] + items[lost + 1:]:
            try:
                text += given(run.feed(frame))
                holed = False
            except Incomplete:
                holed = True
        if holed or not run.now.whole:
            assert ANSWERS[name].startswith(text)
            text += given(run.stored(stored))
        assert run.now.whole and (text == run.now.text == ANSWERS[name] or _unnoticed(items[lost])), lost


def _unnoticed(frame: dict) -> bool:
    """A piece that no later live text points back to: DevTools does not lose one of a stream that goes on."""
    return any(event["kind"] == "chunk" for event in frame["events"])


def live(text: str, base: int = 1) -> dict:
    return {"v": 1, "status": "running", "events": [], "questions": [], "preview": {"base": str(base), "parts": [{"kind": "text", "text": text}]}}


def event_frame(*events: tuple, status: str = "running") -> dict:
    return {"v": 1, "status": status, "questions": [], "events": [{"id": str(n), "kind": kind, "payload": payload} for n, kind, payload in events]}


def test_of_the_live_text_only_the_last_is_kept():
    run, text = Run(), "abcdefghi " * 2000
    run.opened(0)
    run.feed(event_frame((1, "user", {"prompt": "p"})))
    given_on = "".join(given(run.feed(live(text[:end]))) for end in range(100, len(text) + 1, 100))
    assert given_on == text and len(repr(run._streams)) < 3 * len(text)
    run.feed(event_frame((2, "chunk", text), (3, "event", {"type": "finish"})))
    assert run.now.text == text and run.now.whole


def test_a_gap_that_only_an_earlier_live_text_showed_stays_one():
    run = Run()
    run.opened(0)
    run.feed(event_frame((1, "user", {"prompt": "p"})))
    for frame in (live("b", base=2), event_frame((3, "chunk", "b")), event_frame((4, "event", {"type": "finish"}))):  # event 2 never came
        with pytest.raises(Incomplete):
            run.feed(frame)
    stored = event_frame((1, "user", {"prompt": "p"}), (2, "chunk", "a"), (3, "chunk", "b"), (4, "event", {"type": "finish"}))["events"]
    assert given(run.stored(stored)) == run.now.text == "ab"


def test_the_first_part_of_the_stored_run_is_not_joined_to_a_later_piece():
    items = frames("call")
    at = [i for i, f in enumerate(items) if any(e["kind"] == "chunk" for e in f["events"])][1]
    stored, run = [event for frame in items for event in frame["events"]], Run()
    run.opened(0)
    for frame in items[at:]:
        with pytest.raises(Incomplete):
            run.feed({**frame, "preview": None})
    with pytest.raises(Incomplete):
        run.stored(stored[:2])
    assert given(run.stored(stored)) == run.now.text == ANSWERS["call"]


def test_a_gap_between_two_streams_is_seen_by_the_number_that_the_page_asks_for():
    items = frames("two_calls")
    at = next(i for i, f in enumerate(items) if any(e["kind"] == "chunk" for e in f["events"]))
    run = Run()
    run.opened(0)
    text = "".join(given(run.feed(frame)) for frame in items[:at])
    run.opened(int(items[at]["events"][-1]["id"]))  # the page has the piece, and here it never came
    for frame in items[at + 1:]:
        frame = {**frame, "preview": None}  # which would point back to it
        with pytest.raises(Incomplete):
            run.feed(frame)
    text += given(run.stored([event for frame in items for event in frame["events"]]))
    assert text == run.now.text == ANSWERS["two_calls"] and run.now.whole and "a part missing no" in run.told()
    assert "neura_read_file" not in run.told() and "chunk=" in run.told()
