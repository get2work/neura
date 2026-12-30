"""Completed answers only. No model, network or tool execution."""

import json
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from qwen_proxy import mlx_support
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.providers.protocol import (
    decode_arguments, parse_answer, tool_instructions, validate_call, validate_messages, validate_tools,
)
from qwen_proxy.settings import Settings, set_settings
from qwen_proxy.tools import split_tool_calls


def tool(name, **fields):
    return {"type": "function", "function": {"name": name, **fields}}


SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
          "additionalProperties": False}
READ = tool("fs__read", parameters=SCHEMA, strict=True, description="Read a file")
TOOLS = [READ, tool("ping")]
NAMED = tool("fs__read")
A = '{"name":"fs__read","arguments":{"path":"a"}}'
B = '{"name":"ping","arguments":{}}'


def batch(*items):
    return '{"tool_calls":[' + ",".join(items) + ']}'


async def parse(text, *, turn="one", tools=TOOLS, choice=None, parallel=True):
    return await parse_answer(text, tools, turn_id=turn, choice=choice, parallel=parallel)


@pytest.mark.parametrize("options", [{"tools": []}, {"choice": "none"}])
async def test_no_tool_authority_preserves_examples(options):
    for text in ('Here is a sample person: {"name":"Sam","parameters":{}}', '{"name":"Sam","parameters":{}}',
                 "Tool calls: useful", "Example:\n" + batch(A), "<tool_call>" + A + "</tool_call>"):
        assert await parse(text, **options) == {"role": "assistant", "content": text}


async def test_order_stable_ids_and_openai_shape():
    text = batch(A, B)
    message = await parse(text)
    assert message == await parse(" \n" + text, choice="required")
    assert message["role"] == "assistant" and message["content"] is None
    calls = message["tool_calls"]
    assert [call["function"]["name"] for call in calls] == ["fs__read", "ping"]
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [{"path": "a"}, {}]
    assert all(call["type"] == "function" and "index" not in call for call in calls)
    assert (await parse(batch(A), choice=NAMED, parallel=False))["tool_calls"] == [calls[0]]
    more = (await parse(text, turn="two"))["tool_calls"]
    ids = {call["id"] for call in calls + more}
    assert len(ids) == 4 and all(re.fullmatch(r"call_[0-9a-f]{24}", key) for key in ids)


async def test_text_and_instructions():
    text = " Plain answer with `tool_calls` and 日本語.\n"
    for choice in (None, "auto", "none"):
        assert await parse(text, choice=choice) == {"role": "assistant", "content": text}
    for data in ('{"parameters":[1]}', '{"arguments":"text"}', '{"name":"not a call"}', '{"tool_version":1}'):
        assert (await parse(data))["content"] == data
    assert tool_instructions([], None, True) == ""
    assert "fs__read" not in tool_instructions(TOOLS, "none", True)
    prompt = tool_instructions(TOOLS, NAMED, False)
    assert "one call" in prompt and "required" in prompt and "ping" not in prompt
    assert '"tool_calls"' in prompt and '"arguments"' in prompt and "no code fences" in prompt
    assert json.loads(prompt.split("Available functions: ")[1]) == [READ["function"]]
    assert "in parallel" in tool_instructions(TOOLS, "auto", True)
    assert "SECRET" not in tool_instructions([tool("lookup", metadata="SECRET")])


@pytest.mark.parametrize("choice,parallel,tools", [
    ("required", True, []), ("other", True, TOOLS), ("auto", 1, TOOLS), (None, None, TOOLS),
    ({}, True, TOOLS), (tool("other"), True, TOOLS), (tool([]), True, TOOLS), (NAMED, True, []),
])
async def test_invalid_request_rejected_before_send_and_on_parse(choice, parallel, tools):
    with pytest.raises(ProviderError) as exc:
        tool_instructions(tools, choice, parallel)
    assert exc.value.http_status == 400
    with pytest.raises(ProviderError):
        await parse(batch(A), tools=tools, choice=choice, parallel=parallel)


@pytest.mark.parametrize("text,options", [
    (batch(A), {"choice": "none"}), (batch(A), {"tools": []}), (batch(A, B), {"parallel": False}),
    (batch(B), {"choice": NAMED}), (batch(A, B), {"choice": NAMED}), ("done", {"choice": "required"}),
    ("done", {"choice": NAMED}), ("", {}), ("\n\t", {}), (None, {}), ("\ud800", {}),
])
async def test_no_disallowed_answers(text, options):
    with pytest.raises(ProviderError) as exc:
        await parse(text, **options)
    assert exc.value.http_status == 502


@pytest.mark.parametrize("item", [
    "null", "true", "[]", "{}", B.replace("ping", "other"), A.replace("fs__read", "read"),
    '{"name":"ping"}', '{"name":"ping","arguments":"{}"}', '{"name":"ping","arguments":[]}',
    '{"name":"ping","arguments":{,}}', '{"name":"ping","arguments":{"x":true}}',
    '{"name":"ping","arguments":{},"id":"spoof"}', '{"function":' + B + '}',
    '{"name":"ping","name":"ping","arguments":{}}', '{"name":"ping","arguments":{},"arguments":{}}',
    A.replace('"a"', '"b","path":"c"'), A.replace('"a"', '"b","p\\u0061th":"c"'),
    A.replace('"a"', '"\\ud800"'), A.replace('"a"', "5"), A.replace('"a"', '"b","extra":true'),
    A, A.replace('"a"', '"\\u0061"'),
])
async def test_invalid_item_rejects_whole_batch_in_both_orders(item):
    for text in (batch(item, A), batch(A, item)):
        with pytest.raises(ProviderError):
            await parse(text)


@pytest.mark.parametrize("text", [
    batch(), '{ "tool_calls"', A, "[" + A + "]", batch(A)[:-1], batch(A, B)[:-5], batch(A, B)[:-2], batch(A) + batch(B),
    batch(A, "", B), batch("", A), batch(A, "", ""), batch(A) + "\nDone.", "Example:\n" + batch(A),
    "```json\n" + batch(A) + "\n```", "> " + batch(A), "`" + batch(A) + "`", "<tool_call>" + A + "</tool_call>",
    '{"example":' + batch(A) + '}', '{"tool_calls":[' + A + '],"tool_calls":[' + B + ']}',
    '{"tool_calls":[' + A + '],"content":"unrelated"}', '{"tool_calls": [', '{"tool_calls": null}',
    batch(A, B.replace(",", " ")), batch(A, B.replace('"arguments":{}', '"arguments":')), batch(A + B),
])
async def test_no_salvage_of_partial_mixed_or_displayed_calls(text):
    with pytest.raises(ProviderError):
        await parse(text)


async def test_quoted_reply_is_not_a_call_and_data_cannot_make_another_call():
    quoted = json.dumps(batch(A))
    assert "tool_calls" not in await parse(quoted)
    path = 'x,, {, [, ,] ,} \\"' + batch(B) + "日本"
    raw = '{"tool_calls":[{"name":"fs__read","arguments":{"path":' + json.dumps(path) + ',},},],}'
    [call] = (await parse(raw))["tool_calls"]
    assert json.loads(call["function"]["arguments"]) == {"path": path}


async def test_duplicate_arguments_compare_json_values_not_order_or_python_equality():
    tools = [tool("f", parameters={})]
    a = '{"name":"f","arguments":{"i":1,"n":[{"x":2}]}}'
    b = '{"arguments":{"n":[{"x":2.0}],"i":1.0},"name":"f"}'
    with pytest.raises(ProviderError, match="Duplicate"):
        await parse(batch(a, b), tools=tools)
    assert len((await parse(batch(a, b.replace("1.0", "true")), tools=tools))["tool_calls"]) == 2


@pytest.mark.parametrize("raw", ['{"x":NaN}', '{"x":-Infinity}', '{"x":1e500}', '{"x":1e-500}',
                                  '{"x":0.1234567890123456789}', '{"x":1,"x":1}', '{"x":1,}', '[]',
                                  {"k": [float("nan")]}, {2: 1}, None])
def test_no_invalid_or_lossy_assembled_arguments(raw):
    with pytest.raises(ProviderError):
        decode_arguments(raw)


@pytest.mark.parametrize("tools", [
    None, "tool", [None], [[]], [READ, READ], [tool("")], [tool("bad name")], [tool("x" * 65)],
    [tool("read", description=[])], [tool("read", strict=1)], [{"type": "other", "function": {"name": "x"}}],
    [{"type": "function", "function": None}], [tool("read", parameters={"type": "array"})],
    [tool("read", parameters=None)], [tool("read", parameters={"required": "x"})],
    [tool("read", parameters={"properties": {"key": {"type": "SECRET-invalid"}}})],
    [tool("read", parameters={"pattern": "["})], [tool("read", parameters={"$schema": "https://invalid.test"})],
    [tool("read", parameters={"$ref": "#/$defs/missing"})], [tool("read", parameters={"$ref": "#/examples/0", "examples": [{}]})],
])
def test_bad_declarations_are_request_errors_without_echo(tools, caplog):
    with pytest.raises(ProviderError) as exc:
        validate_tools(tools)
    assert exc.value.http_status == 400 and "SECRET" not in str(exc.value) + caplog.text


@pytest.mark.parametrize("ref", ["https://invalid.test/SECRET", "file:///SECRET", "relative.json"])
def test_no_remote_lookup_even_in_an_unused_branch(monkeypatch, ref):
    import urllib.request

    fetch = Mock(side_effect=AssertionError("unexpected fetch"))
    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    schema = {"properties": {"optional": {"$ref": ref}}}
    with pytest.raises(ProviderError, match="local") as exc:
        validate_call(tool("read", parameters=schema), {})
    fetch.assert_not_called()
    assert "SECRET" not in str(exc.value)


def test_schema_refs_nested_constraints_and_no_argument_leak(caplog):
    schema = {"$defs": {"n": {"type": "integer", "minimum": 1}}, "type": "object",
              "properties": {"items": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/n"}},
                             "$ref": {"enum": ["ok"]}, "k": {"oneOf": [{"const": "x"}, {"pattern": "^y"}],
                                                               "type": "string"}},
              "required": ["items"], "additionalProperties": False}
    offered = tool("db__read", parameters=schema)
    validate_call(offered, {"items": [1, 10], "k": "y1", "$ref": "ok"})
    for bad in ("{}", {}, {"items": []}, {"items": [True]}, {"items": [1, 0]}, {"items": ["1"]},
                {"items": [1], "k": "SECRET"}, {"items": [1], "$ref": 1}, {"items": [1], "extra": 1}):
        with pytest.raises(ProviderError) as exc:
            validate_call(offered, bad)
        assert exc.value.http_status == 502 and "SECRET" not in str(exc.value) + caplog.text


def test_strict_requires_closed_objects_and_required_keys_recursively():
    def nested(child):
        return {**SCHEMA, "properties": {"path": child}}

    validate_call(tool("read", strict=True, parameters=nested(SCHEMA)), {"path": {"path": "a"}})
    for schema in ({**SCHEMA, "required": []}, {**SCHEMA, "additionalProperties": True},
                   nested({"type": "array", "items": {"type": "object"}})):
        validate_tools([tool("read", strict=False, parameters=schema)])
        with pytest.raises(ProviderError, match="strict"):
            validate_tools([tool("read", strict=True, parameters=schema)])


def nested_schema(child):
    return {"type": "object", "properties": {"nested": child}, "required": ["nested"], "additionalProperties": False}


EXTRA = {"undeclared": True}


@pytest.mark.parametrize("child,value", [
    ({}, EXTRA), (True, EXTRA), ({"description": "untyped"}, EXTRA),
    ({"type": "array"}, [EXTRA]), ({"type": ["array", "null"], "items": {}}, [EXTRA]),
    ({"type": "array", "prefixItems": [{"type": "integer"}]}, [1, EXTRA]),
    ({"anyOf": [{"type": "null"}, {}]}, EXTRA), ({"oneOf": [SCHEMA, True]}, EXTRA),
    ({"allOf": [{"title": "free"}]}, EXTRA), ({"$ref": "#/$defs/free"}, EXTRA),
])
def test_strict_rejects_unconstrained_nested_values(child, value):
    schema = nested_schema(child)
    if isinstance(child, dict) and "$ref" in child:
        schema["$defs"] = {"free": {}}
    args = {"nested": value}
    validate_call(tool("test", parameters=schema), args)
    offered = tool("test", strict=True, parameters=schema)
    with pytest.raises(ProviderError, match="strict") as exc:
        validate_call(offered, args)
    assert exc.value.http_status == 400
    with pytest.raises(ProviderError, match="strict"):
        validate_tools([offered])


def test_strict_rejects_unconstrained_tuple_tail_in_draft7():
    child = {"type": "array", "items": [{"type": "string"}]}
    schema = {"$schema": "http://json-schema.org/draft-07/schema#", **nested_schema(child)}
    validate_call(tool("test", parameters=schema), {"nested": ["a", EXTRA]})
    offered = tool("test", strict=True, parameters=schema)
    with pytest.raises(ProviderError, match="strict"):
        validate_tools([offered])
    child["additionalItems"] = False
    validate_call(offered, {"nested": ["a"]})


def test_strict_checks_referenced_array_items_in_each_branch():
    item = {"anyOf": [{"$ref": "#/$defs/file"}, {"const": None}, {"enum": ["skip"]}]}
    schema = nested_schema({"type": "array", "items": item})
    schema["$defs"] = {"file": SCHEMA}
    offered = tool("test", strict=True, parameters=schema)
    validate_call(offered, {"nested": [None, {"path": "a"}, "skip"]})
    with pytest.raises(ProviderError) as exc:
        validate_call(offered, {"nested": [{"path": "a", **EXTRA}]})
    assert exc.value.http_status == 502


async def test_no_deps_update_can_still_chat_but_cannot_run_unvalidated_calls(monkeypatch):
    monkeypatch.setitem(sys.modules, "jsonschema", None)
    assert (await parse("ok", tools=[]))["content"] == "ok"
    with pytest.raises(ProviderError, match="jsonschema") as exc:
        await parse(batch(A), tools=TOOLS)
    assert exc.value.http_status == 503
    assert split_tool_calls(batch(A), TOOLS)[0][0].arguments == {"path": "a"}


def result(key, content="ok"):
    return {"role": "tool", "tool_call_id": key, "content": content}


async def test_parallel_and_multistep_history_large_results_are_opaque():
    one = await parse(batch(A, B))
    two = await parse(batch(B), turn="two")
    x, y, z = [call["id"] for msg in (one, two) for call in msg["tool_calls"]]
    large = batch(A) * 20000
    messages = [{"role": "user", "content": "read"}, one, result(y), result(x, large), two, result(z)]
    validate_messages(messages)
    assert messages[3]["content"] == large
    for bad in ([result(x)], [one], [one, result(x)], [one, result(x), result(x)],
                [one, result(y), two, result(x), result(z)], [one, result(x), messages[0], result(y)],
                [two, dict(result(z), name="other")], [two, result(z, None)], [*messages, result(z)],
                [*messages, two, result(z)], [one, result([]), result(x)]):
        with pytest.raises(ProviderError) as exc:
            validate_messages(bad)
        assert exc.value.http_status == 400


@pytest.mark.parametrize("call", [None, {}, {"id": "x"}, {"id": "", "function": {}},
                                  {"id": "x", "function": {"name": "read"}},
                                  {"id": "x", "function": {"name": "read", "arguments": '{"a":0,"a":1}'}},
                                  {"id": "x", "function": {"name": "read", "arguments": "{"}}])
def test_bad_history_item(call):
    with pytest.raises(ProviderError):
        validate_messages([{"role": "assistant", "tool_calls": [call]}, result("x")])


async def test_optional_local_repair_masks_data_and_cannot_change_a_call(monkeypatch):
    mask = '{"tool_calls":[{"name":"A","arguments":{"B":"C"}}]}'
    local = SimpleNamespace(suggest=AsyncMock(return_value=mask), record=Mock())
    monkeypatch.setattr(mlx_support, "MLX", local)
    lookup = tool("lookup", parameters=SCHEMA, strict=True, description="SECRET descriptor")
    bad = '{"tool_calls":[{"name":"lookup" "arguments":{"path":"SECRET path"}}]}'
    with pytest.raises(ProviderError):
        await parse(bad, tools=[lookup])
    local.suggest.assert_not_awaited()
    set_settings(Settings(mlx_mode="external"))
    [call] = (await parse(bad, tools=[lookup]))["tool_calls"]
    assert call["function"]["name"] == "lookup" and json.loads(call["function"]["arguments"]) == {"path": "SECRET path"}
    [prompt] = local.suggest.await_args.args
    assert "SECRET" not in prompt and "lookup" not in prompt and "path" not in prompt
    local.suggest.return_value = mask.replace('"C"', '"untrusted"')
    for text in (bad, bad[:-1], "Example:\n" + bad):
        with pytest.raises(ProviderError) as exc:
            await parse(text, tools=[lookup])
        assert "SECRET" not in str(exc.value) and "untrusted" not in str(exc.value)
    assert local.suggest.await_count == 2
    local.suggest.return_value = mask
    with pytest.raises(ProviderError):
        await parse(bad, tools=[lookup, READ], choice=NAMED)


async def test_legacy_qwen_keeps_its_parser_contract():
    text = batch(A, B.replace("ping", "unknown"), A)
    calls, content = split_tool_calls(text, TOOLS)
    assert not content and [c.name for c in calls] == ["fs__read"]
    with pytest.raises(ProviderError):
        await parse(text)
