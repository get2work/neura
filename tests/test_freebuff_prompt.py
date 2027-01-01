"""What Freebuff gets to read: it says where it comes from, and names of tools come back as the client wrote them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qwen_proxy.freebuff import prompt
from qwen_proxy.freebuff.prompt import BATCH, RESULT, ToolNames, read, write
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
