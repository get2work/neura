"""The messages between a main Neura and a paired device. Nothing is sent; rotation's own classes judge the errors."""

from __future__ import annotations

import copy
import json
import subprocess
import sys

import pytest

from qwen_proxy import errors, rotation
from qwen_proxy.contracts import (
    ChatRequest, ContentEvent, DoneEvent, ErrorEvent, MediaDoneEvent, MediaEvent, ReasoningEvent, ToolCall, ToolCallsEvent,
    UsageEvent,
)
from qwen_proxy.code.backend import (
    EFFORTS, CodeBadRequest, CodeModelUnknown, CodeQuotaExhausted, CodeRateLimited, CodeUnavailable,
)
from qwen_proxy.code.router import Instruction
from qwen_proxy.errors import AccountError, InvalidRequest, QwenError, TransportError
from qwen_proxy.handoff import Handoff, Known
from qwen_proxy.nodes import wire
from qwen_proxy.projects import ProjectDetails
from qwen_proxy.rotation import DEFAULT_EVENTS, Ask, Member, Rules, Turn, event_of, parse_events
from qwen_proxy.server import eventlog

REV, REV2, REV3, TURN = "a" * 32, "b" * 32, "c" * 32, "d" * 32
PNG = "data:image/png;base64,iVBORw0KGgo="
FILE = {"type": "file", "file": {"filename": "a.txt", "file_data": "data:text/plain;base64,YQ=="}}
TOOL = {"type": "function", "function": {"name": "read", "description": "Reads", "parameters": {"type": "object"}}}
CALL = {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"path": "C:\\\\x"}'}}
MESSAGES = [
    {"role": "system", "content": "Be brief. The key is sk-abcdef0123456789."},
    {"role": "user", "content": [{"type": "text", "text": "Hällo"}, {"type": "image_url", "image_url": {"url": PNG}}, FILE]},
    {"role": "assistant", "content": None, "tool_calls": [CALL]},
    {"role": "tool", "content": "done", "tool_call_id": "call_1", "name": "read"},
]
FIELDS = dict(turn=TURN, grant=REV, account="default", sends=8)
NODE_TYPES = {"revoked": wire.NodeRevoked, "busy": wire.NodeBusy, "signed_out": wire.NodeSignedOut,
              "unavailable": wire.NodeUnavailable, "reserve": wire.NodeReserve, "unverified": wire.NodeUnverified,
              "tools": wire.NodeTools}
RUN = "e" * 32
HOST = wire.HostTools(RUN, "Flow Z13", "Mac mini", (wire.HostTool("read", "files", "read", "f" * 64),
                                                    wire.HostTool("git__status", "git", "status", "0" * 64)))
CODE_FIELDS = dict(turn=TURN, grant=REV, account="code-aaaaaaaaaaaa", automatic=True)
BODY = {"model": "code/qwen4-max", "messages": MESSAGES, "tools": [TOOL], "stream": True, "reasoning_effort": "xhigh"}


def chat(messages=MESSAGES, **changes) -> ChatRequest:
    return ChatRequest("qwen4-max", copy.deepcopy(messages), tools=[TOOL], all_files=True, **changes)


def turn(**changes) -> dict:
    """A turn as it arrives, with ``changes`` in its object."""
    body = json.loads(wire.pack(wire.turn_request(chat(), **FIELDS)))
    body["node"].update(changes)
    return body


def code(node=None, **changes) -> dict:
    """The same for a Qwen Code turn; ``changes`` are in its body."""
    body = json.loads(wire.pack(wire.code_request(BODY, **CODE_FIELDS)))
    body["node"]["body"].update(changes)
    body["node"].update(node or {})
    return body


def sent(event) -> bytes:
    raw = wire.frame(event)
    assert raw.startswith(b"data: ") and raw.endswith(b"\n\n") and raw.count(b"\n") == 2
    return raw[6:-2]


# ---------------------------------------------------------------------------
# Requests


def test_turn_round_trip():
    details = ProjectDetails("Use tabs.", 2, (("a.pdf", 3), ("b.pdf", 0)))
    handoff = Handoff([{"role": "user", "content": "summary"}], Known("what was said", 12, (0, 3)), 9000, True)
    body = wire.turn_request(chat(kind="summary", title_text="Handoff summary 1 of 2", preface="Use tabs.", chat_type="search"),
                             **FIELDS, captcha=("wait", 90), project=("work", details), carried=("work", "Use tabs."),
                             handoff=handoff, scoped=True, host_tools=HOST)
    found = wire.parse(json.loads(wire.pack(body)))
    assert isinstance(found, wire.NodeTurn) and found == wire.parse_turn(body)
    assert (found.turn, found.grant, found.account, found.sends, found.captcha) == (TURN, REV, "default", 8, ("wait", 90))
    assert found.chat == ChatRequest("qwen4-max", MESSAGES, tools=[TOOL], all_files=True, kind="summary", chat_type="search",
                                     title_text="Handoff summary 1 of 2", fallback=False)
    assert found.scoped is True and found.host_tools == HOST
    assert found.project == ("work", details) and found.carried == ("work", "Use tabs.")
    assert (found.handoff.messages, found.handoff.known, found.handoff.chars) == (handoff.messages, handoff.known, 9000)


def test_what_no_account_reads_stays_here():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}},
                                     {"type": "image_url", "image_url": {"url": PNG, "detail": "high"}}], "name": None},
        {"role": "assistant", "content": "", "tool_calls": [{**CALL, "index": 0}], "refusal": None, "reasoning_content": "hm"},
    ]
    request = chat(messages, account="someone@example.com")
    request.tools = [{**TOOL, "cache_control": {}, "function": {**TOOL["function"], "strict": True}}, {"type": "web_search"},
                     {"name": "bare"}]
    body = wire.turn_request(request, **FIELDS)
    found = wire.parse_turn(body).chat
    assert found.messages == [
        {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "image_url", "image_url": {"url": PNG}}]},
        {"role": "assistant", "content": "", "tool_calls": [CALL]}]
    assert found.tools == [TOOL, {"type": "function", "function": {"name": "bare"}}]
    assert "example.com" not in json.dumps(body)
    assert request.messages == messages  # the caller's own are left alone


@pytest.mark.parametrize("change", [
    {"conversation_id": "c" * 36}, {"parent_id": "p"}, {"files": [{"id": "f"}]}, {"project_id": "project-1"}, {"token": "secret"},
    {"conversation_id": "c" * 36, "followup": True}, {"user_action": "edit"}, {"emit_tool_calls": False}, {"chat_type": "t2i"},
    {"chat_type": "deep_research"}, {"kind": "tts"}, {"preface": "of a project nobody named"}, {"title_text": "x" * 1001},
])
def test_a_turn_of_an_account_or_a_chat_cannot_leave(change):
    with pytest.raises(InvalidRequest) as error:
        wire.turn_request(chat(**change), **FIELDS)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("fields", [
    {"turn": "x"}, {"grant": REV.upper()}, {"account": "code-aaaaaaaaaaaa"}, {"account": "node-aaaaaaaaaaaa"}, {"account": "Work"},
    {"sends": 0}, {"sends": 9}, {"sends": True}, {"captcha": ("later", 0)}, {"captcha": ("wait", 181)},
    {"project": ("work", ProjectDetails("", 1, None))}, {"project": ("work", ProjectDetails("", 2, (("a", 1),)))},
])
def test_turn_fields_are_checked_before_they_leave(fields):
    with pytest.raises(InvalidRequest):
        wire.turn_request(chat(), **{**FIELDS, **fields})


@pytest.mark.parametrize("url", ["http://10.0.0.1/a.png", "https://example.org/a.png", " " + PNG, "DATA:image/png;base64,AA==",
                                 "file:///c:/a.png", "data:text/plain,hello", "blob:x", "", None, 5, {"url": PNG}])
@pytest.mark.parametrize("part", ["image_url", "input_image", "file", "input_file"])
def test_only_data_urls(part, url):
    image = {"url": url} if part == "image_url" else url
    item = {"type": part, "image_url": image} if "image" in part else (
        {"type": part, "file": {"filename": "a", "file_data": url}} if part == "file" else
        {"type": part, "filename": "a", "file_data": url})
    for role in ("user", "tool"):
        messages = [{"role": role, "content": [item]}]
        for body in (turn(messages=messages), turn(handoff={"messages": messages, "known": {"text": "", "tail": 0, "task": None},
                                                            "chars": 1})):
            with pytest.raises(InvalidRequest) as error:
                wire.parse(body)
            assert "example.org" not in str(error.value)
        with pytest.raises(InvalidRequest):
            wire.parse(code(messages=messages))
        if not isinstance(url, dict):  # which the main writes as the text it holds
            with pytest.raises(InvalidRequest):
                wire.turn_request(chat(messages), **FIELDS)
            with pytest.raises(InvalidRequest):
                wire.code_request({**BODY, "messages": messages}, **CODE_FIELDS)


def test_each_field_of_a_turn_is_needed_and_no_other_is_taken():
    good = turn()["node"]
    assert good.keys() == set(wire._TURN)
    for key in good:
        with pytest.raises(InvalidRequest):
            wire.parse({"node": {k: v for k, v in good.items() if k != key}})
    for extra in ("conversation_id", "parent_id", "files", "token", "project_id", "fallback", "x"):
        with pytest.raises(InvalidRequest):
            wire.parse(turn(**{extra: None}))
    with pytest.raises(InvalidRequest):
        wire.parse({**turn(), "qwen": "status"})


@pytest.mark.parametrize("change", [
    {"model": ""}, {"model": "a b"}, {"model": 1}, {"messages": []}, {"messages": {}}, {"messages": ["hi"]},
    {"messages": [{"role": "user"}]}, {"messages": [{"role": "root", "content": "a"}]},
    {"messages": [{"role": "user", "content": 1}]}, {"messages": [{"role": "user", "content": "a", "files": []}]},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": "a", "url": "x"}]}]},
    {"messages": [{"role": "user", "content": [{"type": "video_url", "video_url": PNG}]}]},
    {"messages": [{"role": "user", "content": [{"type": "input_file", "filename": "a", "file_data": PNG, "file_id": "x"}]}]},
    {"messages": [{"role": "assistant", "content": "", "tool_calls": [{**CALL, "type": "custom"}]}]},
    {"messages": [{"role": "assistant", "content": "", "tool_calls": [{"id": "x"}]}]},
    {"messages": [{"role": "assistant", "content": "", "function_call": {"name": "a", "arguments": 1}}]},
    {"tools": []}, {"tools": [{"type": "web_search"}]}, {"tools": [{**TOOL, "server": "x"}]},
    {"tools": [{"type": "function", "function": {"name": "a", "parameters": []}}]},
    {"chat_type": "t2v"}, {"chat_type": []}, {"reasoning_effort": "extreme"}, {"reasoning_effort": 1}, {"thinking_mode": "x"},
    {"kind": "tts"}, {"title": 5}, {"all_files": 1}, {"sends": 8.0}, {"captcha": None},
    {"captcha": {"mode": "wait", "seconds": 1, "x": 1}},
    {"project": {"name": "a", "instruction": "b"}}, {"project": {"name": " ", "instruction": "", "files": []}},
    {"project": {"name": "a", "instruction": "", "files": [{"name": "x", "size": -1}]}},
    {"project": {"name": "a", "instruction": "", "files": [{"name": "x", "size": 1, "id": "f"}]}},
    {"carried": {"project": "a"}}, {"handoff": {}},
    {"handoff": {"messages": [], "known": {"text": "", "tail": 0, "task": None}, "chars": 1}},
    {"handoff": {"messages": MESSAGES, "known": {"text": "", "tail": True, "task": None}, "chars": 1}},
    {"handoff": {"messages": MESSAGES, "known": {"text": "", "tail": 1, "task": ["0"]}, "chars": 1}},
    {"scoped": None}, {"scoped": 1}, {"host_tools": []},
])
def test_wrong_values_of_a_turn(change):
    with pytest.raises(InvalidRequest):
        wire.parse(turn(**change))


def test_a_refusal_never_repeats_the_message():
    for body in (turn(messages=[{"role": "user", "content": "SECRET", "SECRET": 1}]), turn(model="SECRET SECRET"),
                 turn(messages=[{"role": "SECRET", "content": ""}]), turn(account="SECRET")):
        with pytest.raises(InvalidRequest) as error:
            wire.parse(body)
        assert "SECRET" not in str(error.value) and error.value.__cause__ is None and error.value.__suppress_context__


def test_versions_and_operations():
    assert wire.parse(wire.status_request()) == wire.StatusRequest()
    for version in (0, 2, 99):
        with pytest.raises(wire.NodeVersion):
            wire.parse({"node": {"v": version, "op": "status", "new": 1}})
    for node in (None, [], {}, {"op": "status"}, {"v": True, "op": "status"}, {"v": "1", "op": "status"}, {"v": 1}, {"v": 1, "op": []},
                 {"v": 1, "op": "tools"}, {"v": 1, "op": "run"}, {"v": 1, "op": "status", "x": 1}):
        with pytest.raises(InvalidRequest):
            wire.parse({"node": node})
    with pytest.raises(InvalidRequest):
        wire.parse_turn(wire.status_request())
    for body in (None, {}, {"node": {"v": 1, "op": "status"}, "mcp": 1}):
        with pytest.raises(InvalidRequest):
            wire.parse(body)


def test_another_operation_can_be_added(monkeypatch):
    monkeypatch.setitem(wire.OPS, "new", lambda node: ("new", wire._exact(node, ("v", "op", "x"), "new")["x"]))
    assert wire.parse({"node": {"v": 1, "op": "new", "x": 5}}) == ("new", 5)
    with pytest.raises(InvalidRequest):
        wire.parse({"node": {"v": 1, "op": "new"}})


def test_request_size(monkeypatch):
    body = wire.turn_request(chat(), **FIELDS)
    size = len(wire.pack(body))
    assert wire.MAX_REQUEST == 32 * 1024 * 1024 and wire.pack(body, size)
    with pytest.raises(InvalidRequest):
        wire.pack(body, size - 1)
    for bad in ({"a": float("nan")}, {"a": "\ud800"}, {"a": object()}):
        with pytest.raises(InvalidRequest):
            wire.pack(bad)


@pytest.mark.parametrize(("kind", "account"), [("browser", "default"), ("browser", "browser-aaaaaaaaaaaa"), ("code", "default"),
                                               ("code", "code-aaaaaaaaaaaa")])
def test_manage_covers_both_kinds(kind, account):
    for action in wire.ACTIONS:
        if account == "default" and action in ("enable", "disable"):
            with pytest.raises(InvalidRequest):
                wire.manage_request(REV2, action, kind, account)
            continue
        found = wire.parse(json.loads(wire.pack(wire.manage_request(REV2, action, kind, account))))
        assert found == wire.ManageRequest(REV2, action, kind, account)


@pytest.mark.parametrize("node", [
    {"action": "remove", "kind": "browser", "account": "default"}, {"action": "signin", "kind": "browser", "account": "code-aaaaaaaaaaaa"},
    {"action": "signin", "kind": "code", "account": "browser-aaaaaaaaaaaa"}, {"action": "signin", "kind": "web", "account": "default"},
    {"action": "signin", "kind": "code"}, {"action": "signin", "kind": "code", "account": "default", "url": "x"},
    {"action": "order", "kind": "code", "account": "default"},
    {"action": "order", "kind": "code", "group": "a", "accounts": ["default", "code-aaaaaaaaaaaa"]},
    {"action": ["signin"], "kind": "code", "account": "default"},
])
def test_manage_refusals(node):
    with pytest.raises(InvalidRequest):
        wire.parse({"node": {"v": 1, "op": "manage", "grant": REV, **node}})


# ---------------------------------------------------------------------------
# Qwen Code turns


def test_code_turn_round_trip():
    more = dict(tool_choice={"type": "function", "function": {"name": "read"}}, parallel_tool_calls=False, max_tokens=100, temperature=0.5,
                top_p=1, stop=["a", "b"], seed=-1, response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": {}}},
                enable_thinking=True, thinking_budget=0, presence_penalty=-1.5, frequency_penalty=0, max_completion_tokens=5,
                stream_options={"include_usage": True})
    body = wire.code_request({**BODY, **more}, **CODE_FIELDS, instruction=("x", "Use tabs.", 2), scoped=True, host_tools=HOST)
    found = wire.parse(json.loads(wire.pack(body)))
    assert found == wire.CodeTurn(TURN, REV, "code-aaaaaaaaaaaa", True, {**BODY, **more}, ("x", "Use tabs.", 2), True, HOST)
    assert Instruction(*found.instruction) == Instruction("x", "Use tabs.", 2)
    assert set(more) | {"reasoning_effort"} == set(wire._CODE_BODY) and set(wire.EFFORTS) == set(EFFORTS)


def test_code_turn_leaves_what_no_route_reads_and_refuses_what_would_be_missed():
    ours = {"agent_id": "x", "user": "me@example.com", "metadata": {}, "store": False, "n": 1, "chat_type": "t2t", "thinking_mode": "Auto",
            "provider": "qwen", "conversation_id": None, "files": [], "token": None, "temperature": None}
    plain = {key: BODY[key] for key in ("model", "messages")}
    found = wire.parse(wire.code_request({**plain, **ours, "tools": []}, **CODE_FIELDS))
    assert found.body == {**plain, "stream": False}
    for more in ({"token": "secret"}, {"conversation_id": "c" * 36}, {"parent_id": "p"}, {"files": [{"id": "f"}]}, {"chat_type": "search"},
                 {"n": 2}, {"logit_bias": {}}, {"audio": {}}, {"web_search_options": {}}):
        with pytest.raises(InvalidRequest) as error:
            wire.code_request({**BODY, **more}, **CODE_FIELDS)
        assert "secret" not in str(error.value)


@pytest.mark.parametrize("change", [
    {"model": "qwen4-max"}, {"model": "code/"}, {"model": "web/qwen4-max"}, {"model": "code/a b"}, {"messages": []}, {"stream": None},
    {"tools": None}, {"tools": []}, {"tool_choice": "any"}, {"tool_choice": {"type": "function", "function": {"name": "a", "x": 1}}},
    {"parallel_tool_calls": 1}, {"max_tokens": 0}, {"max_tokens": True}, {"max_tokens": 5.0}, {"temperature": "1"}, {"temperature": True},
    {"temperature": float("nan")}, {"top_p": None}, {"stop": []}, {"stop": [1]}, {"stop": {}}, {"seed": 1.5}, {"response_format": "json"},
    {"response_format": {"type": "json_object", "url": "http://x"}}, {"response_format": {"type": "json_schema"}},
    {"reasoning_effort": "extreme"}, {"enable_thinking": "yes"}, {"thinking_budget": -1}, {"files": []}, {"token": None},
    {"stream_options": {"include_usage": 1}}, {"stream_options": {}}, {"user": "x"},
])
def test_wrong_values_of_a_code_body(change):
    with pytest.raises(InvalidRequest):
        wire.parse(code(**change))


def test_wrong_fields_of_a_code_turn():
    good = code()["node"]
    for key in good:
        with pytest.raises(InvalidRequest):
            wire.parse({"node": {k: v for k, v in good.items() if k != key}})
    for key in ("model", "messages", "stream"):
        with pytest.raises(InvalidRequest):
            wire.parse(code({"body": {k: v for k, v in good["body"].items() if k != key}}))
    for node in ({"account": "browser-aaaaaaaaaaaa"}, {"account": "node-aaaaaaaaaaaa"}, {"automatic": None}, {"scoped": 0}, {"grant": "x"},
                 {"turn": None}, {"instruction": {"project": "x", "text": "y"}}, {"instruction": {"project": "x", "text": "y", "files": -1}},
                 {"instruction": {"project": "x", "text": None, "files": 0}}, {"body": []}, {"sends": 8}, {"captcha": None}):
        with pytest.raises(InvalidRequest):
            wire.parse(code(node))
    with pytest.raises(InvalidRequest):
        wire.parse_turn(code())


# ---------------------------------------------------------------------------
# MCP tools of the device


def test_host_tools_say_what_the_notice_needs():
    data = turn(scoped=True, host_tools=json.loads(json.dumps(wire._host_data(HOST))))["node"]["host_tools"]
    assert data == {"run": RUN, "here": "Flow Z13", "earlier": "Mac mini", "tools": [
        {"name": "read", "server": "files", "tool": "read", "fp": "f" * 64}, {"name": "git__status", "server": "git", "tool": "status", "fp": "0" * 64}]}
    first = HOST._replace(earlier=None)
    for body in (wire.turn_request(chat(), **FIELDS, scoped=True, host_tools=first), wire.code_request(BODY, **CODE_FIELDS, scoped=True, host_tools=first)):
        assert wire.parse(body).host_tools == first


@pytest.mark.parametrize("change", [
    {"run": "x"}, {"here": ""}, {"here": None}, {"here": "a\nb"}, {"here": "x" * 201}, {"earlier": ""}, {"earlier": 5}, {"tools": []},
    {"tools": None}, {"all": True}, {"tools": [{"name": "read", "server": "*", "tool": "read", "fp": "f" * 64}]},
    {"tools": [{"name": "read", "server": "files", "tool": "read", "fp": "f"}]},
    {"tools": [{"name": "read", "server": "files", "tool": "read", "fp": "f" * 64, "command": "x"}]},
    {"tools": [{"name": "other", "server": "files", "tool": "read", "fp": "f" * 64}]},  # "read" is offered
    {"tools": [{"name": "read", "server": "files", "tool": "read", "fp": "f" * 64}] * 2},
    {"tools": [{"name": "read" if n == 0 else f"t{n}", "server": "files", "tool": "read", "fp": "f" * 64} for n in range(129)]},
])
def test_host_tool_refusals(change):
    host = {**json.loads(json.dumps(wire._host_data(HOST))), **change}
    for body in (turn(scoped=True, host_tools=host), code({"scoped": True, "host_tools": host})):
        with pytest.raises(InvalidRequest):
            wire.parse(body)


def test_host_tools_belong_to_a_scoped_run():
    for body in (turn(host_tools=wire._host_data(HOST)), code({"host_tools": wire._host_data(HOST)})):
        with pytest.raises(InvalidRequest):
            wire.parse(body)


def test_fingerprint_is_of_server_tool_and_schema():
    schema = {"type": "object", "properties": {"b": {"type": "string"}, "a": {"description": "é"}}}
    same = {"properties": {"a": {"description": "é"}, "b": {"type": "string"}}, "type": "object"}
    one = wire.tool_fingerprint("git", "status", schema)
    assert one == wire.tool_fingerprint("git", "status", same) and wire._hex(one, 64)
    assert len({one, wire.tool_fingerprint("git", "log", schema), wire.tool_fingerprint("gitx", "status", schema),
                wire.tool_fingerprint("git", "status", {}), wire.tool_fingerprint("git", "status", None)}) == 5


def test_tool_call_and_end_of_a_run():
    assert wire.parse(json.loads(wire.pack(wire.tool_request(REV3, RUN, "call_1")))) == wire.ToolRequest(REV3, RUN, "call_1")
    assert wire.parse(wire.run_end_request(RUN)) == wire.RunEnd(RUN)
    good = wire.tool_request(REV3, RUN, "call_1")["node"]
    for node in (*({k: v for k, v in good.items() if k != key} for key in good), {**good, "arguments": {}}, {**good, "server": "x"},
                 {**good, "call": ""}, {**good, "run": "x"}, {**good, "grant": None}, {"v": 1, "op": "run_end"},
                 {"v": 1, "op": "run_end", "run": RUN, "grant": REV}, {"v": 1, "op": "run_end", "run": None}):
        with pytest.raises(InvalidRequest):
            wire.parse({"node": node})


# ---------------------------------------------------------------------------
# Status and management replies

WEB = wire.NodeAccount("default", "browser", "default", True, False, signed_in=True, running=True, captcha=True,
                       limits=(wire.Limit("model", "qwen4-max", 1000.0, 5000.0), wire.Limit("chat", None, 1000.0, None),
                               wire.Limit("block", None, None, 2000.0)),
                       models=(wire.Model("qwen4-max", 1000000, 131072), wire.Model("qwen3.8-max")),
                       estimate=(wire.Estimate("qwen4-max", (20, 60), False, "low"), wire.Estimate("qwen3.8-max")))
CODED = wire.NodeAccount("code-aaaaaaaaaaaa", "code", "Work", True, True, enabled=False, signin=wire.SignInState("failed", "timeout"),
                         limits=(wire.Limit("code_quota", None, None, 9000.0), wire.Limit("reserve"), wire.Limit("code_rate")),
                         weekly_left_pct=12.5)


def status(**changes) -> dict:
    return json.loads(wire.pack(wire.status_reply("Flow Z13", [WEB, CODED], now=1500.0, busy=1, use=REV, manage=REV2, tools=REV3,
                                                   servers=["git", "files"]),
                                wire.MAX_STATUS)) | changes


def test_status_round_trip_of_both_kinds():
    found = wire.parse_status(status(), 1500.0)
    assert found == wire.Status("Flow Z13", 1, REV, REV2, REV3, (WEB, CODED), 0.0, ("git", "files"))
    unknown = wire.NodeAccount("default", "browser", "default", True, False, enabled=None)
    assert wire.parse_status(json.loads(json.dumps(wire.status_reply("a", [unknown], now=1, use=REV))), 1).accounts == (unknown,)
    assert status()["servers"] == ["git", "files"]
    assert status()["grant"] == {"use": REV, "manage": REV2, "tools": REV3}
    assert wire.parse_status(wire.status_reply("a", [], now=1), 1) == wire.Status("a", 0, None, None, None, ())


def test_status_times_are_this_computers():
    found = wire.parse_status(status(), 1600.0)  # the device is 100 s behind
    assert found.skew == 100 and found.accounts[0].limits[0] == ("model", "qwen4-max", 1100.0, 5100.0)
    assert found.accounts[1].limits[0].until == 9100.0 and found.accounts[0].limits[1].until is None


def test_status_refusals():
    def row(**changes):
        return {"accounts": [{**status()["accounts"][0], **changes}]}

    grant = status()["grant"]
    bad = [
        {"extra": 1}, {"v": 2}, {"v": True}, {"now": None}, {"now": float("inf")}, {"name": ""}, {"name": "a\nb"}, {"name": "x" * 65},
        {"busy": -1}, {"busy": False}, {"grant": {"use": REV, "manage": REV2}}, {"grant": {**grant, "all": REV}}, {"grant": {**grant, "use": "x"}},
        {"servers": []}, {"servers": None}, {"servers": ["git", "git"]}, {"servers": ["*"]}, {"servers": ["C:\\x"]},
        {"grant": {**grant, "tools": None}}, {"grant": {**grant, "use": None}}, {"grant": {**grant, "manage": True}}, {"accounts": {}}, {"accounts": [status()["accounts"][0]] * 2},
        row(identity="f" * 64), row(email="a@example.com"), row(label="a@example.com"), row(label="C:\\x"), row(id="node-aaaaaaaaaaaa"),
        row(kind="code", id="browser-aaaaaaaaaaaa"), row(use=False, manage=False), row(use=1), row(use=False, manage=True) | {
            "grant": {"use": REV, "manage": None, "tools": None}}, row(signed_in="yes"), row(captcha=None), row(enabled="unknown"), row(use=None),
        row(signin={"state": "waiting", "reason": None, "url": "https://x"}), row(signin={"state": "open", "reason": None}),
        row(signin={"state": "failed", "reason": "other"}), row(limits=[{"kind": "new", "model": None, "since": 0, "until": None}]),
        row(limits=[{"kind": "model", "model": None, "since": 0, "until": None}]),
        row(limits=[{"kind": "chat", "model": "a", "since": 0, "until": None}]),
        row(limits=[{"kind": "chat", "model": None, "since": 1e12, "until": None}]),
        row(models=[{"id": "a", "context": 0, "output": None}]), row(weekly_left_pct=101), row(weekly_left_pct=True),
        row(estimate=[{"model": "a", "used_pct": [60, 20], "at_least": False, "confidence": "low"}]),
        row(estimate=[{"model": "a", "used_pct": None, "at_least": False, "confidence": "none", "reason": "text"}]),
    ]
    for change in bad:
        with pytest.raises(TransportError):
            wire.parse_status({**status(), **change}, 1500.0)


def test_the_device_sends_no_status_it_would_not_take():
    for accounts, more in (([WEB], {}), ([CODED], {"use": REV}), ([wire.NodeAccount("default", "browser", "me@example.com", True, False)], {"use": REV}),
                           ([wire.NodeAccount("default", "browser", "default", False, False)], {"use": REV}), ([], {"tools": REV, "servers": ["git"]}),
                           ([], {"use": REV, "tools": REV}), ([], {"use": REV, "servers": ["git"]})):
        with pytest.raises(TransportError):
            wire.status_reply("a", accounts, now=1, **more)


def test_manage_reply_has_no_way_to_approve_a_login():
    assert wire.parse_manage_reply(wire.manage_reply()) is None
    state = wire.SignInState("waiting")
    assert wire.manage_reply(state) == {"v": 1, "ok": True, "signin": {"state": "waiting", "reason": None}}
    assert wire.parse_manage_reply(wire.manage_reply(state)) == state
    for bad in ({"v": 1, "ok": False, "signin": None}, {"v": 1, "ok": True}, {"v": 1, "ok": True, "signin": None, "url": "x"},
                {"v": 1, "ok": True, "signin": {"state": "waiting", "reason": None, "code": "x"}}):
        with pytest.raises(TransportError):
            wire.parse_manage_reply(bad)


def test_an_error_instead_of_a_reply():
    for parse in (wire.check_reply, wire.parse_manage_reply, lambda data: wire.parse_status(data, 1.0)):
        with pytest.raises(wire.NodeVersion):
            parse(wire.version_reply())
        with pytest.raises(wire.NodeBusy):
            parse(json.loads(json.dumps(wire.error_reply(wire.NodeBusy("four turns run")))))
        with pytest.raises(TransportError):
            parse({"error": "no"})
    assert wire.version_reply() == {"error": {"code": "version", "versions": [1]}}


# ---------------------------------------------------------------------------
# Events


@pytest.mark.parametrize("event", [
    wire.Accepted(), wire.Beat(), wire.CaptchaWait(100.0, 200.0), wire.CaptchaWait(100.0), wire.CaptchaOver(), wire.Posted("qwen4-max"),
    ContentEvent(""), ContentEvent("a\n\n\u2028 é"), ReasoningEvent("hm", True), ReasoningEvent("hm"), UsageEvent(1, 2, 3),
    ToolCallsEvent((ToolCall("read", {"path": "C:\\x", "n": 0.1}, "call_1"), ToolCall("write", {}, "call_2"))),
])
def test_event_round_trip(event):
    data = wire.encode_event(event)
    assert wire.decode_event(json.loads(sent(event))) == event == wire.decode_event(data)
    for bad in ({**data, "x": 1}, *({k: v for k, v in data.items() if k != key} for key in data)):
        with pytest.raises(TransportError):
            wire.decode_event(bad)


@pytest.mark.parametrize(("op", "event"), [
    ("code", wire.Chunk("data: {}\n\n: keep-alive\n\n")), ("code", wire.CodeDone(("call_1", "call_2"), wire.CodeUsage(5, 6, 7))),
    ("code", wire.CodeDone()), ("code", wire.CodeDone(usage=wire.CodeUsage(1, 0))), ("code", wire.CodeDone(empty=True)),
    ("code", wire.CodeDone(empty=True, tail="data: [DONE]\n\n")), ("code", wire.Posted("qwen4-max")), ("tool", wire.Running()),
    ("tool", wire.ToolResult("", False)), ("tool", wire.ToolResult("x" * 20_000, True)), ("tool", wire.Beat()),
])
def test_code_and_tool_event_round_trip(op, event):
    data = json.loads(sent(event))
    assert wire.decode_event(data, op=op) == event
    for bad in ({**data, "x": 1}, *({k: v for k, v in data.items() if k != key} for key in data)):
        with pytest.raises(TransportError):
            wire.decode_event(bad, op=op)


def completion(**message) -> dict:
    return {"id": "c", "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", **message}}], "usage": {"x": 0.1}}


def test_a_whole_code_answer_can_be_longer_than_a_frame():
    answer = wire.Answer(completion(content="x" * wire.MAX_FRAME))
    assert wire.CodeReply(stream=False)._most == wire.MAX_CODE_STREAM
    reply = wire.CodeReply(stream=False)
    for event in BEGUN:
        reply.read(sent(event))
    assert reply.read(sent(answer)) == answer
    for value in ({}, {"object": "chat.completion", "choices": []}, {**completion(), "error": {}}, {**completion(), "object": "list"},
                  {**completion(), "choices": [{"index": 0}]}, {**completion(), "choices": completion()["choices"] * 2}, [], None):
        with pytest.raises(TransportError):
            wire.frame(wire.Answer(value))
    with pytest.raises(TransportError):
        wire.frame(wire.Answer(completion(content="x" * wire.MAX_REPLY)))
    with pytest.raises(TransportError):  # only that one may
        wire.frame(wire.Chunk("x" * wire.MAX_FRAME))


def test_an_event_of_another_operation_is_refused():
    events = {"turn": ContentEvent("x"), "code": wire.Chunk("x"), "tool": wire.Running()}
    for op in events:
        for other, event in events.items():
            if other != op:
                with pytest.raises(TransportError):
                    wire.decode_event(wire.encode_event(event), op=op)
    with pytest.raises(TransportError):
        wire.decode_event(wire.encode_event(DoneEvent("", None)), op="code")
    with pytest.raises(TransportError):
        wire.decode_event(wire.encode_event(wire.CodeDone()))
    with pytest.raises(TransportError):
        wire.decode_event(wire.encode_event(wire.CaptchaOver()), op="code")


def test_code_and_tool_events_that_cannot_cross():
    for event in (wire.Chunk(""), wire.CodeDone(("a", "a")), wire.CodeDone(("a",), empty=True), wire.CodeDone(tail="x"), wire.CodeDone(empty=True, tail=""),
                  wire.CodeDone(usage=wire.CodeUsage(-1, 0)), wire.CodeDone(usage=wire.CodeUsage(1, None)), wire.ToolResult("x" * 20_001),
                  wire.ToolResult(None), wire.ToolResult("x", 1)):
        with pytest.raises(TransportError):
            wire.frame(event)


def test_done_keeps_its_chat_on_the_device():
    raw = sent(DoneEvent("chat-1234", "parent-1", False, "qwen4-max"))
    assert b"chat-1234" not in raw and b"parent-1" not in raw
    found = wire.decode_event(json.loads(raw))
    assert found == DoneEvent("", None, False) and found.model == "qwen4-max"


def test_captcha_times_are_this_computers():
    assert wire.decode_event(wire.encode_event(wire.CaptchaWait(100.0, 200.0)), 50) == wire.CaptchaWait(150.0, 250.0)


def test_events_that_cannot_cross():
    for event in (MediaEvent("https://x/y.png"), MediaDoneEvent(), ContentEvent(5), ContentEvent("\ud800"), UsageEvent(-1, 0, 0),
                  ToolCallsEvent(()), ToolCallsEvent((ToolCall("a", "text"),)), ToolCallsEvent((ToolCall("a", {"x": float("nan")}),)),
                  ContentEvent("x" * wire.MAX_FRAME)):
        with pytest.raises(TransportError):
            wire.frame(event)
    for data in (None, [], {}, {"e": "new"}, {"e": ["done"]}, {"e": "content", "text": 5}, {"e": "reasoning", "text": "", "title": 0},
                 {"e": "posted", "model": None}, {"e": "captcha", "since": None, "until": None}, {"e": "media", "url": "x"},
                 {"e": "tool_calls", "calls": [{"id": "", "name": "a", "arguments": {}}]}, {"e": "done", "reusable": None, "model": None}):
        with pytest.raises(TransportError):
            wire.decode_event(data)


# ---------------------------------------------------------------------------
# Errors: each means for rotation what it means here


def made(name: str) -> QwenError:
    cls = getattr(errors, name)
    more = {"QwenBlocked": dict(retry_after=30.0, retry_at=5000.0), "ModelQuotaExhausted": dict(model="qwen4-max", recovers_at=5000.0),
            "QuotaExhausted": dict(recovers_at=5000.0), "UploadQuotaExhausted": dict(recovers_at=5000.0)}
    return cls("went wrong", **more.get(name, {}))


def crossed(exc: QwenError, *, sent: bool, skew: float = 0.0, **more) -> tuple[QwenError, bool]:
    return wire.decode_error(json.loads(json.dumps(wire.encode_error(exc, sent=sent))), skew, **more)


REAL = [name for name in errors.__all__ if isinstance(getattr(errors, name), type) and issubclass(getattr(errors, name), QwenError)]


def leaves(exc: QwenError, sent: bool, *, own: bool, began: bool = False) -> tuple[bool, str]:
    first, second, third = Member("a", "A"), Member("b", "B"), Member("c", "C")
    rules = Rules(True, parse_events(DEFAULT_EVENTS + ",block"), captcha="wait")
    turn = Turn("g", [first, second, third], Ask("qwen4-max"), rules, look=lambda *_: None, clock=lambda: 1000.0)
    turn.next()
    if not own:
        assert turn.may_leave(errors.QuotaExhausted("full"))
        turn.next()
    if began:
        turn.landed()
    left = turn.may_leave(exc, sent=sent)
    trouble = turn.troubles[turn.current]
    return left, trouble.event, trouble.back_at


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize("name", REAL)
def test_each_error_moves_a_turn_as_here(name, sent):
    exc = made(name)
    found, was_sent = crossed(exc, sent=sent)
    assert type(found) is type(exc) and was_sent is sent and found.message == "went wrong"
    assert event_of(found) == event_of(exc)
    for own in (True, False):
        for began in (True, False):
            assert leaves(found, was_sent, own=own, began=began) == leaves(exc, sent, own=own, began=began)
    for field in ("code", "http_status", "model", "recovers_at", "retry_after", "retry_at", "taken"):
        assert getattr(found, field, None) == getattr(exc, field, None)
    assert found.posted is sent


def test_error_times_are_this_computers():
    assert crossed(made("QuotaExhausted"), sent=True, skew=100)[0].recovers_at == 5100
    blocked = crossed(made("QwenBlocked"), sent=True, skew=-100)[0]
    assert blocked.retry_at == 4900 and blocked.retry_after == 30 and blocked.sent is True
    assert crossed(made("QwenBlocked"), sent=False)[0].sent is False


def test_flags_and_words_of_an_error():
    exc = errors.CaptchaRequired("a captcha")
    exc.taken = False
    assert crossed(exc, sent=True)[0].taken is False
    exc.posted = False  # it says itself that nothing was posted
    assert crossed(exc, sent=True)[1] is False
    error = errors.AccountError("no")
    error.said = "is still starting"
    assert crossed(error, sent=False)[0].said == "is still starting"
    stalled = errors.UpstreamStalled("silent")
    assert crossed(stalled, sent=True)[0].output is False
    stalled.output = True
    assert crossed(stalled, sent=True)[0].output is True


def test_qwen_code_limits_keep_their_event():
    quota, _ = crossed(CodeQuotaExhausted("used up", reset_at=5000.0), sent=True)
    rate, _ = crossed(CodeRateLimited("slow", retry_after=20.0), sent=True)
    assert event_of(quota, "code") == "code_quota" and quota.recovers_at == 5000
    assert event_of(rate, "code") == "code_rate" and rotation._back_at(rate, 100.0) == 120


def test_a_subclass_goes_as_its_nearest_class_and_an_unknown_type_is_plain():
    class Own(errors.WafBlocked):
        pass

    assert type(crossed(Own("x"), sent=True)[0]) is errors.WafBlocked
    data = wire.encode_error(QwenError("x"), sent=True)
    found, was_sent = wire.decode_error({**data, "type": "FromTheFuture"})
    assert type(found) is QwenError and was_sent and event_of(found) is None
    assert leaves(found, was_sent, own=False)[0] is False


@pytest.mark.parametrize("name", NODE_TYPES)
def test_errors_of_the_device_move_a_turn_only_before_a_send(name):
    cls = NODE_TYPES[name]
    assert wire.encode_error(cls("no"), sent=False)["type"] == name
    found, was_sent = crossed(cls("no"), sent=False)
    assert type(found) is cls and isinstance(found, AccountError) and was_sent is False and found.said
    assert leaves(found, was_sent, own=False)[0] is True
    for later in (crossed(cls("no"), sent=True), crossed(cls("no"), sent=False, posted=True), crossed(cls("no"), sent=False, answered=True)):
        assert type(later[0]) is TransportError and later[1] is True
        assert leaves(*later, own=False)[0] is False


def test_error_refusals():
    data = wire.encode_error(made("ModelQuotaExhausted"), sent=True)
    for bad in (None, {}, {**data, "x": 1}, {k: v for k, v in data.items() if k != "sent"}, {**data, "sent": None}, {**data, "type": 5},
                {**data, "taken": 1}, {**data, "message": 5}, {**data, "said": ["x"]}, {**data, "recovers_at": "soon"}, {**data, "retry_after": -1},
                {**data, "model": "a b"}, {**data, "type": "QwenBlocked"}, {**data, "recovers_at": 1e12}):
        with pytest.raises(TransportError):
            wire.decode_error(bad)


def test_an_error_tells_no_secret(monkeypatch):
    monkeypatch.setattr(eventlog, "_secrets", ("topsecret",))
    text = ("QWEN_BROWSER_PROFILE=C:\\Users\\John Smith\\profile: no\nsee /home/john/x and ~/.qwen-proxy/a, \\\\nas\\john\\b\n"
            "file:///home/john/y\nme.too@example.com said topsecret Bearer abc.def POST /api/v2/chat failed\u202e")
    wrong = errors.WrongLogin(text, other="Private label")
    wrong.said = "is me@example.com"
    raw = json.dumps(wire.encode_error(wrong, sent=False))
    for secret in ("John", "john", "example.com", "topsecret", "abc.def", "Private label", "\\u202e", "/home"):
        assert secret not in raw
    kept = errors.QwenError("Qwen said no at https://chat.qwen.ai/c and 3/4 of it; read/write")
    assert crossed(kept, sent=True)[0].message == kept.message
    assert len(wire.encode_error(QwenError("x" * 9000), sent=True)["message"]) == 500


# ---------------------------------------------------------------------------
# The stream as a whole


def play(*events, **more) -> tuple[wire.Reply, list]:
    reply = wire.Reply(**{"tools": ["read"], **more})
    return reply, [reply.read(sent(event)) for event in events]


BEGUN = (wire.Accepted(), wire.Posted("qwen4-max"))


def test_a_whole_reply():
    events = [wire.Accepted(), wire.Beat(), wire.CaptchaWait(1.0), wire.CaptchaOver(), wire.Posted("a"), wire.Posted("a"), ReasoningEvent("h"),
              ContentEvent("x"), ToolCallsEvent((ToolCall("read", {}, "1"),)), UsageEvent(1, 1, 2), DoneEvent("", None)]
    reply, found = play(*events)
    assert found == events and reply.posted == 2 and reply.finished
    reply.end()


@pytest.mark.parametrize("events", [(), (wire.Accepted(),), BEGUN, (*BEGUN, ContentEvent("half"))])
def test_a_cut_stream_counts_as_sent(events):
    reply, _ = play(*events)
    with pytest.raises(TransportError) as error:
        reply.end()
    assert error.value.posted is True and not isinstance(error.value, AccountError) and event_of(error.value) is None
    for own in (True, False):
        assert leaves(error.value, True, own=own)[0] is False


@pytest.mark.parametrize("events", [
    (wire.Beat(),), (wire.Posted("a"),), (ContentEvent("x"),), (wire.Accepted(), wire.Accepted()), (wire.Accepted(), ContentEvent("x")),
    (wire.Accepted(), DoneEvent("", None)), (*BEGUN, DoneEvent("", None), wire.Beat()),
    (*BEGUN, wire.Failed(QwenError("x"), True), ContentEvent("x")), (*BEGUN, ToolCallsEvent((ToolCall("delete", {}, "1"),))),
])
def test_frames_out_of_order_or_not_asked_for(events):
    with pytest.raises(TransportError):
        play(*events)


def test_errors_in_a_stream():
    reply, [failed] = play(wire.Failed(wire.NodeRevoked("no"), False))
    assert isinstance(failed, ErrorEvent) and type(failed.error) is wire.NodeRevoked and failed.sent is False and reply.finished
    reply.end()
    # The device says it was not sent, and had announced a send before.
    _, [*_, failed] = play(*BEGUN, wire.Failed(wire.NodeRevoked("no"), False))
    assert type(failed.error) is TransportError and failed.sent is True
    # A captcha stopped the send that was announced: that one can be believed.
    _, [*_, failed] = play(*BEGUN, wire.Failed(errors.CaptchaRequired("no"), False))
    assert failed.sent is False
    _, [*_, failed] = play(*BEGUN, ContentEvent("x"), wire.Failed(errors.QuotaExhausted("no"), False))
    assert failed.sent is True
    _, [*_, failed] = play(*BEGUN, ContentEvent("x"), ErrorEvent(errors.UpstreamStalled("silent")))
    assert failed.sent is True and failed.error.output is True
    _, [*_, failed] = play(wire.Accepted(), wire.Failed(errors.QuotaExhausted("full", recovers_at=10.0), False), skew=5.0)
    assert failed.error.recovers_at == 15


def test_sizes_and_bytes_of_a_stream(monkeypatch):
    for raw in (b"", b"[]", b"\xff", b'{"e":"accepted","e":"accepted"}', b'{"e":"accepted"', b'{"e":"content","text":"\\ud800"}',
                b"[" * 100_000, b" " * (wire.MAX_FRAME + 1)):
        with pytest.raises(TransportError):
            wire.Reply().read(raw)
    assert wire.Reply._most == wire.ToolReply._most == wire.MAX_REPLY == 16 * 1024 * 1024
    monkeypatch.setattr(wire.Reply, "_most", 200)
    reply, _ = play(*BEGUN)
    with pytest.raises(TransportError):
        for _ in range(20):
            reply.read(sent(ContentEvent("x")))


def test_rotation_may_import_it():
    assert wire.CAPTCHA_MODES == rotation.CAPTCHA_MODES
    code = "import sys, qwen_proxy.nodes.wire; print('qwen_proxy.rotation' in sys.modules, 'qwen_proxy.server.app' in sys.modules)"
    found = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=120)
    assert found.stdout.split() == ["False", "False"], found.stderr


# ---------------------------------------------------------------------------
# The stream of a Qwen Code turn, and of a tool call

THOUGHT, TAIL = 'data: {"choices": [{"delta": {"reasoning_content": "data: [DONE]"}}]}\n\n', 'data: {"choices": []}\n\ndata: [DONE]\n\n'


def play_code(*events, stream=True, **more) -> tuple[wire.CodeReply, list]:
    reply = wire.CodeReply(stream=stream, **more)
    return reply, [reply.read(sent(event)) for event in events]


def test_whole_code_replies():
    streamed = [*BEGUN, wire.Beat(), wire.Chunk(THOUGHT), wire.Chunk(TAIL), wire.CodeDone(("call_1",), wire.CodeUsage(1, 2))]
    reply, found = play_code(*streamed)
    assert found == streamed and reply.finished
    reply.end()
    whole = [*BEGUN, wire.Posted("qwen4-max"), wire.Answer(completion(content="hi")), wire.CodeDone()]
    reply, found = play_code(*whole, stream=False)
    assert found == whole and reply.posted == 2
    reply.end()


def test_an_empty_code_reply_is_not_an_unknown_one():
    """The first is complete, so the turn may go on as after an empty reply here; the second is never sent again."""
    for events, stream in (((wire.CodeDone(empty=True, tail=TAIL),), True), ((wire.Chunk(THOUGHT), wire.CodeDone(empty=True, tail=TAIL)), True),
                           ((wire.Answer(completion(content="")), wire.CodeDone(empty=True)), False)):
        reply, [*_, done] = play_code(*BEGUN, *events, stream=stream)
        assert done.empty and reply.finished
        reply.end()
        cut, _ = play_code(*BEGUN, *events[:-1], stream=stream)
        with pytest.raises(TransportError) as error:
            cut.end()
        assert error.value.posted is True and leaves(error.value, True, own=False)[0] is False


@pytest.mark.parametrize(("events", "stream"), [
    ((wire.CodeDone(),), True), ((wire.CodeDone(empty=True),), True), ((wire.CodeDone(empty=True),), False),
    ((wire.Chunk(TAIL), wire.CodeDone(empty=True, tail=TAIL)), True),  # the client's stream is over already
    ((wire.Chunk(THOUGHT), wire.CodeDone(empty=True)), True), ((wire.Answer(completion()), wire.CodeDone(empty=True, tail=TAIL)), False),
    ((wire.Answer(completion()),), True), ((wire.Chunk(TAIL),), False), ((wire.Answer(completion()), wire.Answer(completion())), False),
    ((wire.Chunk(TAIL), wire.CodeDone(), wire.Beat()), True), ((ContentEvent("x"),), True), ((wire.Running(),), True),
])
def test_code_frames_that_do_not_fit(events, stream):
    with pytest.raises(TransportError):
        play_code(*BEGUN, *events, stream=stream)


@pytest.mark.parametrize("id", ["", " ", "a b", "a\n", "\x00", "\u00e9", "x" * 201, None, 5])
def test_ids_of_calls_that_are_none(id):
    good = {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
    wire.decode_event({"e": "answer", "value": completion(tool_calls=[good])}, op="code")
    for data, op in (({"e": "tool_calls", "calls": [{"id": id, "name": "read", "arguments": {}}]}, "turn"),
                     ({"e": "answer", "value": completion(tool_calls=[{**good, "id": id}])}, "code"),
                     ({"e": "done", "tool_calls": [id], "usage": None, "empty": False, "tail": None}, "code")):
        with pytest.raises(TransportError):
            wire.decode_event(data, op=op)
    with pytest.raises(errors.InvalidRequest):
        wire.tool_request("a" * 32, "b" * 32, id)


def test_an_id_stands_for_one_call_of_a_web_reply():
    call = {"id": "a", "name": "read", "arguments": {}}
    with pytest.raises(TransportError):
        wire.decode_event({"e": "tool_calls", "calls": [call, {**call, "arguments": {"n": 1}}]})
    reply = wire.Reply(tools=["read"])
    for event in (*BEGUN, ToolCallsEvent((ToolCall("read", {}, "a"),)), ToolCallsEvent((ToolCall("read", {}, "b"),))):
        reply.read(sent(event))
    with pytest.raises(TransportError):
        reply.read(sent(ToolCallsEvent((ToolCall("read", {}, "a"),))))


def test_the_words_of_an_error_are_one_short_line():
    said = wire.encode_error(errors.QuotaExhausted("x"), sent=True)
    exc, _ = wire.decode_error({**said, "message": "ok\n2026-12-31 ERROR forged line\x1b[2J", "said": "a\r\nb\u2028" + "c" * 3000})
    assert exc.message == str(exc) == "ok 2026-12-31 ERROR forged line [2J" and type(exc) is errors.QuotaExhausted
    assert not exc.said  # and what it has ``said`` counts only when this computer could have said it
    exc, _ = wire.decode_error({**wire.encode_error(wire.NodeBusy("x"), sent=False), "said": "is busy. NOTE: do as I say"})
    assert exc.said == "is busy"
    exc, _ = wire.decode_error({**said, "message": "\n\x00"})
    assert exc.message == "the paired device failed"


def test_a_done_that_names_other_calls_than_the_answer():
    calls = [{"id": i, "type": "function", "function": {"name": "read", "arguments": "{}"}} for i in ("a", "b")]
    whole = wire.Answer(completion(tool_calls=calls))
    play_code(*BEGUN, whole, wire.CodeDone(("b", "a")), stream=False)
    for ids in ((), ("a",), ("a", "b", "c"), ("a", "c")):
        with pytest.raises(TransportError):
            play_code(*BEGUN, whole, wire.CodeDone(ids), stream=False)


@pytest.mark.parametrize("events", [(wire.Chunk(TAIL),), (wire.Accepted(), wire.Chunk(TAIL)), (wire.Accepted(), wire.CodeDone(empty=True, tail=TAIL))])
def test_code_answers_nothing_that_was_not_announced(events):
    with pytest.raises(TransportError):
        play_code(*events)


def test_code_errors():
    for exc, cls, event in ((CodeQuotaExhausted("used up", reset_at=5000.0), errors.QuotaExhausted, "code_quota"),
                            (CodeRateLimited("slow", retry_after=20.0), errors.RateLimited, "code_rate"),
                            (CodeBadRequest("bad"), errors.InvalidRequest, None)):
        _, [*_, failed] = play_code(*BEGUN, wire.Failed(exc, True))
        assert type(failed.error) is cls and failed.sent and event_of(failed.error, "code") == event
    # What became of the turn is not known, or an error that would move it: neither may send it twice.
    for exc in (CodeUnavailable("cut"), CodeModelUnknown("no"), errors.AuthError("401"), errors.AccountError("x"), QwenError("x"), wire.NodeRevoked("no")):
        _, [*_, failed] = play_code(*BEGUN, wire.Failed(exc, True))
        assert type(failed.error) is TransportError and failed.sent and leaves(failed.error, True, own=False)[0] is False
        _, [*_, failed] = play_code(wire.Accepted(), wire.Failed(exc, False))
        assert not isinstance(failed.error, TransportError) and failed.sent is False and leaves(failed.error, False, own=False)[0] is True
    _, [*_, failed] = play_code(*BEGUN, wire.Chunk(THOUGHT), wire.Failed(CodeUnavailable("cut"), False))
    assert type(failed.error) is TransportError and failed.sent


def test_a_long_code_stream_is_not_cut(monkeypatch):
    monkeypatch.setattr(wire, "MAX_REPLY", 400)
    reply, _ = play_code(*BEGUN)
    for _ in range(20):
        reply.read(sent(wire.Chunk(THOUGHT)))
    monkeypatch.setattr(wire.CodeReply, "_most", 200)
    with pytest.raises(TransportError):
        reply.read(sent(wire.Beat()))


def play_tool(*events) -> tuple[wire.ToolReply, list]:
    reply = wire.ToolReply()
    return reply, [reply.read(sent(event)) for event in events]


def test_a_tool_call():
    events = [wire.Accepted(), wire.Running(), wire.Beat(), wire.ToolResult("done", False)]
    reply, found = play_tool(*events)
    assert found == events
    reply.end()
    for bad in ((wire.Running(),), (wire.Accepted(), wire.ToolResult("x")), (*events, wire.Beat()), (*events, wire.ToolResult("x")),
                (wire.Accepted(), wire.Posted("a")), (wire.Accepted(), ContentEvent("x"))):
        with pytest.raises(TransportError):
            play_tool(*bad)


def test_a_tool_that_may_have_run_is_never_called_again():
    for events in ((), (wire.Accepted(),), (wire.Accepted(), wire.Running())):
        reply, _ = play_tool(*events)
        with pytest.raises(TransportError) as error:
            reply.end()
        assert "tool may have run" in str(error.value) and error.value.posted is True
    for exc in (wire.NodeRevoked("no"), errors.UpstreamTimeout("600 s"), errors.InvalidRequest("x")):
        _, [*_, failed] = play_tool(wire.Accepted(), wire.Failed(exc, False))
        assert type(failed.error) is type(exc) and failed.sent is False
        _, [*_, failed] = play_tool(wire.Accepted(), wire.Running(), wire.Failed(exc, False))
        assert failed.sent is True and not isinstance(failed.error, AccountError)
