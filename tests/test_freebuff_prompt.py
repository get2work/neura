"""What Freebuff gets to read: it says where it comes from, and names of tools come back as the client wrote them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from freebuff_fakes import pieces, whole
from qwen_proxy.freebuff import prompt
from qwen_proxy.freebuff.prompt import BATCH, RESULT, ToolNames, confirmed, parts, read, units, write
from qwen_proxy.freebuff.stream import RunStream


def tool(name: str, **properties) -> dict:
    return {"type": "function", "function": {"name": name, "description": f"Does {name}.", "parameters": {
        "type": "object", "properties": properties or {"path": {"type": "string"}}, "required": list(properties)[:1] or ["path"]}}}


NAMES = ["read_file", "a" * 64, "a" * 63 + "b", "a" * 70, "mcp.read", "mcp/read", "mcp_read", "neura_read_file", "\u8bfb"]


def test_names_stay_apart_and_come_back():
    names = ToolNames(NAMES)
    theirs = [names.add(name) for name in NAMES]
    assert len(set(theirs)) == len(NAMES) and all(len(name) <= 64 and name.isascii() for name in theirs)
    assert theirs[0] == NAMES[0] and [names.back(name) for name in theirs] == NAMES
    assert [ToolNames(NAMES).add(name) for name in NAMES] == theirs


def test_a_marked_name_that_another_tool_has_already_is_no_clash():
    marked = ToolNames(["a.b"]).add("a.b")
    names = ToolNames([marked, "a.b"])
    assert names.add(marked) == marked != names.add("a.b") and names.back(names.add("a.b")) == "a.b"


def texts(**more):
    tools = [tool("read_file"), tool("edit", path={"type": "string"}, edits={"type": "array", "items": {
        "type": "object", "properties": {"old": {"type": "string"}}, "required": ["old"]}})]
    names = ToolNames(["read_file", "edit"])
    history = [{"role": "system", "content": "Be short."}, {"role": "user", "content": "Look"},
               {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                   "name": "read_file", "arguments": '{"path": "a.txt"}'}}]},
               {"role": "tool", "tool_call_id": "c1", "content": "  two\n\n\n  blank"}]
    return (write(history, tools, names, **more),
            write([{**history[3], "name": "read_file"}], tools, names, followup=True, **more))


def test_every_message_with_tools_says_what_it_is_and_how_to_answer():
    whole, more = texts()
    assert "Neura" in whole and whole.index("Be short.") < whole.index("Look")
    for text in (whole, more):
        assert f"[{RESULT}: read_file (id=c1)]\n  two\n\n\n  blank" in text  # exactly as the client sent it
        assert json.dumps(BATCH) in text and text.startswith("This message comes through Neura") and text.endswith("the report in Markdown.")
    assert json.dumps({BATCH: [{"name": "read_file", "arguments": {"path": "a.txt"}}]}) in whole
    assert "Be short." not in more


def test_instructions_of_a_project_go_into_a_new_chat_only():
    whole, more = texts(instructions="Answer in Dutch.")
    assert whole.count("Answer in Dutch.") == 1 and "Answer in Dutch." not in more


def test_calls_are_read_back():
    tools, names = [tool("read_file")], ToolNames(["read_file"])
    reply = json.dumps({BATCH: [{"name": "read_file", "arguments": {"path": p}} for p in ("a", "b")]})
    for text in (reply, f"\n{reply}\n", f"```json\n{reply}\n```", f"```\n{reply}\n```\n"):
        assert [(names.back(c.name), c.arguments) for c in read(text, tools, names)] == [("read_file", {"path": "a"}), ("read_file", {"path": "b"})]
    assert read("No file is needed.", tools, names) is None
    for text in (f"I look first.\n\n{reply}", f"{reply}\nDone.", f"{reply}\n{reply}", f"Do not run it:\n```json\n{reply}\n```", f"> {reply}", reply[:-3],
                 reply.replace(BATCH, "tool_calls"), reply.replace("}]}", '}], "note": 1}'), reply.replace("read_file", "other"),
                 reply.replace('{"path": "a"}', '"a"'), json.dumps({BATCH: []}), reply.replace('{"path": "a"}', '{"path": "x", "path": "a"}'),
                 reply.replace('{"path": "a"}', '{"path": {"b": 1, "b": 2}}'), reply.replace('"name": "read_file"', '"name": "x", "name": "read_file"', 1),
                 reply.replace("{", '{"%s": [], ' % BATCH, 1)):
        assert read(text, tools, names) == [], text


def test_a_real_work_order_for_one_of_twenty_tools_is_read():
    frames = json.loads((Path(__file__).parent / "fixtures" / "freebuff" / "work_order.json").read_text(encoding="utf-8"))
    run = RunStream()
    for frame in frames:
        run.feed(frame)
    offered = ["read_file", "list_directory", "glob", "run_shell"]
    calls = read(run.text, [tool(name) for name in offered], ToolNames(offered))
    assert [call.name for call in calls] == offered and calls[0].arguments == {"path": "tests/test_calc.py"}


def test_json_that_is_no_order_stays_text():
    assert read('An example:\n\n{"steps": [{"name": "bake", "minutes": 5}]}', [tool("read_file")], ToolNames(["read_file"])) is None


@pytest.mark.parametrize("text", ["a line of text\n" * 3_000, "no end of a line " * 2_500, "x" * 40_000, "\n\n  indented\n\n\n" * 2_500, "é\u4e2d\U0001f600\n" * 9_000])
@pytest.mark.parametrize("offered", [[], [tool("read_file")]])
def test_parts_carry_every_character_once(text, offered):
    messages = [{"role": "user", "content": "start " + text}, {"role": "assistant", "content": "kept"}, {"role": "user", "content": "the\nnewest\none"}]
    sent = parts(messages, offered, ToolNames([t["function"]["name"] for t in offered]), 10_000, instructions="In Dutch.")
    found = pieces(sent)
    assert len(sent) > 3 and max(map(len, sent)) <= 10_000
    assert "".join(found) == whole([{"role": "system", "content": "In Dutch.\n"}, *messages])
    assert "[User]\nthe\nnewest\none" in found[-1] and "In Dutch." in found[0]
    assert all(part.endswith(f"Reply with exactly: OK {n}") for n, part in enumerate(sent[:-1], 1)) and "Reply with exactly" not in sent[-1]
    assert [("read_file(" in part) for part in sent] == [False] * (len(sent) - 1) + [bool(offered)]
    if text.startswith("a line"):
        assert all(piece.endswith("\n") for piece in found[:-1])


@pytest.mark.parametrize("length", [200, 50_000, 95_000, 120_000, 175_000])
def test_long_lines_leave_no_part_half_empty(length):
    text = "\n".join([("word " * (length // 5))[:length - 1]] * (1_010_000 // length))
    messages = [{"role": "user", "content": text}, {"role": "assistant", "content": "kept"}, {"role": "user", "content": "the question"}]
    sent = parts(messages, [], ToolNames([]), 180_000)
    found = pieces(sent)
    assert len(sent) <= 7 and "".join(found) == whole(messages) and all(piece.endswith((" ", "\n")) for piece in found[:-1])


@pytest.mark.parametrize("text", ["\U0001f600" * 40_000, "\U0001f600 " * 25_000, "ab\U0001f600\n" * 12_000, "x" * 30_000 + "\U0001f600" * 20_000, "\U0001f600" * 20_000 + "x" * 30_000])
def test_parts_are_as_long_as_the_page_counts_them(text):
    offered = [{"type": "function", "function": {"name": "look", "description": "\U0001f50e" * 200}}]
    messages = [{"role": "user", "content": text}, {"role": "user", "content": "the question"}]
    sent = parts(messages, offered, ToolNames(["look"]), 10_000)
    assert max(map(units, sent)) <= 10_000 and "".join(pieces(sent)) == whole(messages)
    assert min(map(units, sent[:-2])) > 8_000  # the one before the last has what is left


def test_no_cut_goes_through_a_pair():
    assert units("a\U0001f600") == 3 and units("\ud83d") == 1
    for shift in range(2):  # halves that came as characters of their own
        found = pieces(parts([{"role": "user", "content": "x" * shift + "\ud83d\ude00" * 15_000}], [], ToolNames([]), 10_000))
        assert len(found) > 2 and not any("\udc00" <= piece[0] <= "\udfff" for piece in found[1:])


@pytest.mark.parametrize("letter", ["e\u0301", "\U0001f44d\U0001f3fd", "\U0001f469\u200d\U0001f680"])
def test_no_cut_divides_what_is_one_character(letter):
    messages = [{"role": "user", "content": "x" * shift + letter * 15_000} for shift in range(3)]
    for message in messages:
        found = pieces(parts([message], [], ToolNames([]), 10_000))
        assert "".join(found) == whole([message]) and len(found) > 2
        assert all(piece[0] == letter[0] and piece[-1] != "\u200d" for piece in found[1:])


def test_what_fits_stays_one_message_and_a_list_without_room_gives_none():
    messages = [{"role": "user", "content": "a\n" * 400}, {"role": "user", "content": "b"}]
    names = ToolNames(["read_file"])
    assert parts(messages, [tool("read_file")], names, 10_000) == [write(messages, [tool("read_file")], names)]
    many = [tool(f"tool_{n}") for n in range(300)]
    assert parts(messages, many, ToolNames([t["function"]["name"] for t in many]), 10_000) == []


def test_only_the_confirmation_itself_counts():
    assert all(confirmed(text, 2) for text in ("OK 2", " ok 2.\n", "**OK 2**", "`OK 2`"))
    assert not any(confirmed(text, 2) for text in ("OK 1", "OK 21", "OK", "", "OK 2, and the answer is 5", "It is OK 2"))


def test_without_tools_nothing_is_added():
    def plain(text, **more):
        return write([{"role": "user", "content": text}], [], ToolNames([]), **more)

    assert plain("Hi\n\n  you") == plain("Hi\n\n  you", followup=True, instructions="Be short.") == "Hi\n\n  you"
    assert plain("/clear") == "[User]\n/clear" and plain("@file") == "[User]\n@file"
    assert "Be short." in plain("Hi", instructions="Be short.")


def test_a_compact_list_leaves_no_part_of_a_schema_out_silently():
    odd = {"type": "object", "properties": {"x": {"type": "string", "pattern": "^a"}, "y": {"enum": ["p", 1]}}, "required": ["x"]}
    line = prompt._signatures([{"type": "function", "function": {"name": "f", "parameters": odd}}])
    assert '"pattern": "^a"' in line and 'y?: "p" | 1' in line
    other = prompt._signatures([{"type": "function", "function": {"name": "g", "parameters": {"$ref": "#/$defs/A", "$defs": {"A": {}}}}}])
    assert "$defs" in other
