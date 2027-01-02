"""What a main Neura and a paired device say to each other about granted Qwen accounts. Pure: nothing is sent or stored here.

Public API: VERSION, OPS, parse, pack, HostTool, HostTools, tool_fingerprint, StatusRequest, NodeTurn, turn_request, parse_turn,
CodeTurn, code_request, ToolRequest, tool_request, RunEnd, run_end_request, ManageRequest, manage_request, AskRequest, ask_request,
ask_reply, parse_ask_reply, Asked, BackRequest, back_request, LeaveRequest, leave_request, ok_reply, parse_ok_reply, Status, NodeAccount,
Limit, Model, Estimate, SignInState, status_request, status_reply, parse_status, manage_reply, parse_manage_reply, error_reply,
version_reply, check_reply, Accepted, Beat, CaptchaWait, CaptchaOver, Posted, Chunk, Answer, CodeUsage, CodeDone, Running,
ToolResult, Failed, encode_event, decode_event, frame, encode_error, decode_error, Reply, CodeReply, ToolReply, NodeRevoked,
NodeBusy, NodeSignedOut, NodeUnavailable, NodeUnknown, NodeReserve, NodeUnverified, NodeTools, NodeVersion.

Both sides are strict: exact keys, exact types. What a builder makes goes through the parser of the other side first, so what
may not cross is refused before it leaves. A request that is refused is an InvalidRequest that names the field, never its
value. A reply that is refused is a TransportError: the turn may be with Qwen.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import asdict, dataclass
from functools import wraps
from typing import Any, ClassVar, NamedTuple, ParamSpec, TypeVar, get_args

from .. import errors
from ..accounts import _LABEL, BROWSER, CODE, DEFAULT, is_account_id
from ..attachments import FILE_PARTS, IMAGE_PARTS
from ..contracts import (
    ChatRequest, ContentEvent, DoneEvent, ErrorEvent, ReasoningEvent, StreamEvent, ToolCall, ToolCallsEvent, UsageEvent,
)
from ..errors import (
    AccountDisabled, AccountError, AccountNotSignedIn, InvalidRequest, ModelQuotaExhausted, QuotaExhausted, QwenBlocked,
    QwenError, RateLimited, TransportError, UploadQuotaExhausted, UpstreamStalled,
)
from ..fallback import MAX_SENDS
from ..handoff import Handoff, Known
from ..projects import MAX_NAME_LENGTH, ProjectDetails
from ..signin import Reason, State
from ..tools import _DIRECT_DECODER, _function, _valid_strings, tool_names

P = ParamSpec("P")
T = TypeVar("T")

VERSION = 1
MAX_REQUEST = 32 * 1024 * 1024
MAX_STATUS = 256 * 1024
MAX_FRAME = 2 * 1024 * 1024
MAX_REPLY = 16 * 1024 * 1024  # also of one answer that is not streamed
MAX_CODE_STREAM = 512 * 1024 * 1024  # each token comes in an envelope of its own (local.stream)
MAX_RESULT = 20_000  # characters: mcp.agent.MAX_RESULT_CHARS
MAX_TOOLS = 128
CHAT_TYPES = ("t2t", "search")
TURN_KINDS = (None, "summary")
CAPTCHA_MODES = ("never", "wait", "now")  # rotation's, which may import this module
CAPTCHA_SECONDS = 180
ACTIONS = ("enable", "disable", "signin", "cancel_signin")
LIMITS = ("chat", "model", "upload", "block", "code_quota", "code_rate", "reserve")  # as GET /ui/api/accounts names them
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")  # code.backend's
_ROLES = ("system", "developer", "user", "assistant", "tool", "function")
_TEXTS = ("text", "input_text", "output_text")
_DATA_URL = re.compile(r"data:[^,\s]{0,200};base64,")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
_MCP = re.compile(r"[A-Za-z0-9_.-]{1,64}")  # local.pair_store.mcp_name
_CALL_ID = re.compile(r"[!-~]{1,200}")
_DONE_LINE = re.compile(r"^data: ?\[DONE\]", re.M)
_LATEST = 1e11  # epoch seconds: beyond it a time is in other units


# ---------------------------------------------------------------------------
# Errors


class NodeRevoked(AccountDisabled):
    """The device's user did not grant this, or does not any more."""

    said = "is not granted"


class NodeBusy(AccountError):
    """The device answers as many turns for others as it may."""

    http_status = 503
    error_type = "server_error"
    said = "is busy"


class NodeSignedOut(AccountNotSignedIn):
    said = "is not signed in"


class NodeUnavailable(AccountError):
    """The device cannot use the account now: it is being removed, or Neura stops there."""

    http_status = 503
    error_type = "server_error"
    said = "is not available"


class NodeUnknown(NodeUnavailable):
    """The device could not read the state of the account. Only the main says this, of a status: nothing was asked for a turn."""

    said = "is in a state that is not known"


class NodeReserve(AccountError):
    """The weekly Agent limit is at the reserve its own user set."""

    said = "is at its reserve"


class NodeUnverified(AccountError):
    """The device could not make sure whose login the account has."""

    said = "is not verified"


class NodeTools(AccountError):
    """The device cannot run a tool that is offered in this run as it is offered; the message says which and why."""

    said = "lacks the tools of this run"


class NodeVersion(AccountError):
    """The other side speaks another version of this protocol."""

    said = "runs another version of Neura"


# Raised by the device itself, before anything went to Qwen.
_NODE_ERRORS: dict[str, type[QwenError]] = {
    "revoked": NodeRevoked, "busy": NodeBusy, "signed_out": NodeSignedOut, "unavailable": NodeUnavailable,
    "reserve": NodeReserve, "unverified": NodeUnverified, "tools": NodeTools,
}
# The classes rotation and the server tell apart. A subclass goes as the nearest of them.
_ERRORS: dict[str, type[QwenError]] = {
    name: cls for name in errors.__all__
    if isinstance(cls := getattr(errors, name), type) and issubclass(cls, QwenError)
}
_NAMES = {cls: name for name, cls in (_ERRORS | _NODE_ERRORS).items()}


class _Bad(ValueError):
    pass


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise _Bad(what)


def _refusing(error: type[QwenError], said: str) -> Callable[[Callable[P, T]], Callable[P, T]]:
    def wrap(operation: Callable[P, T]) -> Callable[P, T]:
        @wraps(operation)
        def run(*args: P.args, **kwargs: P.kwargs) -> T:
            try:
                return operation(*args, **kwargs)
            except _Bad as exc:
                what = str(exc)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                what = "bad value"
            # The text of another exception can hold a part of the message.
            raise error(f"{said}: {what}") from None
        return run
    return wrap


_request = _refusing(InvalidRequest, "not possible on a paired device")
_reply = _refusing(TransportError, "the paired device sent an invalid reply")


# ---------------------------------------------------------------------------
# Values


def _hex(value: Any, size: int = 32) -> bool:
    return isinstance(value, str) and len(value) == size and re.fullmatch("[0-9a-f]+", value) is not None


def _exact(value: Any, keys: Iterable[str], what: str) -> dict[str, Any]:
    _need(isinstance(value, dict) and value.keys() == set(keys), f"fields of {what}")
    return value


def _text(value: Any, most: int, what: str, *, least: int = 0) -> str:
    _need(isinstance(value, str) and least <= len(value) <= most, what)
    return value


def _flag(value: Any, what: str, *, unknown: bool = False) -> bool | None:
    _need(type(value) is bool or unknown and value is None, what)
    return value


def _count(value: Any, most: int, what: str, *, least: int = 0) -> int:
    _need(type(value) is int and least <= value <= most, what)
    return value


def _number(value: Any, most: float, what: str) -> float:
    _need(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= most, what)
    return float(value)


def _time(value: Any, skew: float, what: str, *, unknown: bool = True) -> float | None:
    """A time of the device as this computer's clock would say it."""
    if value is None and unknown:
        return None
    return _number(value, _LATEST, what) + skew


def _list(value: Any, most: int, what: str, *, least: int = 0) -> list[Any]:
    _need(isinstance(value, list) and least <= len(value) <= most, what)
    return value


def _call_id(value: Any) -> str:
    _need(isinstance(value, str) and _CALL_ID.fullmatch(value) is not None, "the id of a tool call")
    return value


def _called(value: Any) -> str:
    """The name of a tool that a reply calls."""
    name = _text(value, 256, "the name of a called tool", least=1)
    _need(name.isprintable() and bool(name.strip()), "the name of a called tool")
    return name


def _model_id(value: Any) -> str:
    _need(isinstance(value, str) and _MODEL.fullmatch(value) is not None, "model")
    return value


def is_account(kind: Any, account: Any) -> bool:
    """Whether this can be an account of the device itself: never one it knows from another device (``store.member_id``)."""
    return kind in (BROWSER, CODE) and (account == DEFAULT or is_account_id(account) and account.startswith(kind + "-"))


def _decode(raw: bytes) -> dict[str, Any]:
    value = _DIRECT_DECODER.decode(bytes(raw).decode("utf-8"))
    _need(isinstance(value, dict) and _valid_strings(value), "text")
    return value


@_request
def pack(payload: Mapping[str, Any], limit: int = MAX_REQUEST) -> bytes:
    """``payload`` as it is sent; InvalidRequest when it is longer than ``limit`` or no JSON."""
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    _need(len(raw) <= limit, "too long")
    return raw


# ---------------------------------------------------------------------------
# A conversation


def _parts(content: Any) -> None:
    if content is None or isinstance(content, str):
        return
    for part in _list(content, 10_000, "message content"):
        if isinstance(part, str):
            continue
        _need(isinstance(part, dict), "message content")
        kind = part.get("type")
        if kind in _TEXTS:
            _exact(part, ("type", "text"), "a text part")
            _need(isinstance(part["text"], str), "a text part")
            continue
        _need(kind in (*IMAGE_PARTS, *FILE_PARTS), "a part that is no text, image or file")
        if kind in IMAGE_PARTS:
            url = _exact(part, ("type", "image_url"), "an image part")["image_url"]
            if kind == "image_url":  # OpenAI's own form, which Qwen Code gets as it is
                url = _exact(url, ("url",), "an image part")["url"]
        elif kind == "file":
            _exact(part, ("type", "file"), "a file part")
            url = _file(part["file"], ("filename", "file_data"))
        else:
            url = _file(part, ("type", "filename", "file_data"))
        # An http(s) URL would be opened by the device, from its own network and login.
        _need(isinstance(url, str) and _DATA_URL.match(url) is not None, "a file that is no base64 data: URL")


def _file(value: Any, keys: tuple[str, ...]) -> Any:
    _text(_exact(value, keys, "a file part")["filename"], 4096, "a file name", least=1)
    return value["file_data"]


def _messages(value: Any) -> list[dict[str, Any]]:
    for message in _list(value, 100_000, "messages", least=1):
        _need(isinstance(message, dict) and {"role", "content"} <= message.keys()
              <= {"role", "content", "name", "tool_call_id", "tool_calls", "function_call"}, "fields of a message")
        _need(message["role"] in _ROLES, "the role of a message")
        _parts(message["content"])
        for key in ("name", "tool_call_id"):
            if key in message:
                _text(message[key], 1000, f"{key} of a message")
        for call in _list(message.get("tool_calls", []), 10_000, "tool calls"):
            _exact(call, ("id", "type", "function"), "a tool call")
            _text(call["id"], 1000, "the id of a tool call")
            _need(call["type"] == "function", "the type of a tool call")
            _call(call["function"])
        if "function_call" in message:
            _call(message["function_call"])
    return value


def _call(value: Any) -> None:
    _exact(value, ("name", "arguments"), "a tool call")
    _text(value["name"], 1000, "the name of a tool call")
    _need(isinstance(value["arguments"], (str, dict)), "the arguments of a tool call")


def _tools(value: Any) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    for tool in _list(value, 2048, "tools", least=1):
        _need(_exact(tool, ("type", "function"), "a tool")["type"] == "function", "the type of a tool")
        function = tool["function"]
        _need(isinstance(function, dict) and {"name"} <= function.keys() <= {"name", "description", "parameters"},
              "fields of a tool")
        _text(function["name"], 1000, "the name of a tool", least=1)
        _need(isinstance(function.get("description", ""), str), "the description of a tool")
        _need(isinstance(function.get("parameters", {}), dict), "the parameters of a tool")
    return value


def _plain_part(part: Any) -> Any:
    """``part`` without what no account reads (``cache_control``, ``detail``)."""
    if not isinstance(part, dict):
        return part
    kind = part.get("type")
    if kind in _TEXTS:
        return {"type": kind, "text": str(part.get("text") or "")}
    if kind in IMAGE_PARTS:
        url = part.get("image_url")
        url = url.get("url") if isinstance(url, dict) else url
        return {"type": kind, "image_url": {"url": url} if kind == "image_url" else url}
    if kind in FILE_PARTS:
        spec = part.get("file") if kind == "file" else part
        _need(isinstance(spec, dict), "a file part")
        plain = {key: spec.get(key) for key in ("filename", "file_data")}
        return {"type": kind, "file": plain} if kind == "file" else {"type": kind, **plain}
    return part


def _plain_call(call: Any) -> dict[str, Any]:
    _need(isinstance(call, dict), "a tool call")
    arguments = call.get("arguments")
    return {"name": str(call.get("name") or ""), "arguments": "{}" if arguments is None else arguments}


def _plain_message(message: Mapping[str, Any]) -> dict[str, Any]:
    content = message.get("content")
    plain = {"role": message.get("role"), "content": [_plain_part(p) for p in content] if isinstance(content, list) else content}
    plain |= {key: message[key] for key in ("name", "tool_call_id") if message.get(key) is not None}
    if message.get("tool_calls"):
        plain["tool_calls"] = [{"id": str(call.get("id") or ""), "type": call.get("type", "function"),
                                "function": _plain_call(_function(call))} for call in message["tool_calls"]]
    if message.get("function_call") is not None:
        plain["function_call"] = _plain_call(message["function_call"])
    return plain


def _plain_tool(tool: Mapping[str, Any]) -> dict[str, Any]:
    function = _function(tool)
    return {"type": tool.get("type", "function"),
            "function": {key: function[key] for key in ("name", "description", "parameters") if function.get(key) is not None}}


# ---------------------------------------------------------------------------
# MCP tools of the device


class HostTool(NamedTuple):
    """A tool as a run offers it. ``name``: what the model calls. ``fp``: :func:`tool_fingerprint`."""

    name: str
    server: str
    tool: str
    fp: str


class HostTools(NamedTuple):
    """The MCP tools of a run (``qwen_agent``), which run where the reply that calls them came from. ``here``: how the main names
    the device to the model and the user; ``earlier``: where the tool results the conversation already has came from, None when it
    has none. With both the device can tell the model that its tools run on another computer now."""

    run: str
    here: str
    earlier: str | None
    tools: tuple[HostTool, ...]


def tool_fingerprint(server: str, tool: str, schema: Any) -> str:
    """What must be equal on both computers. A description may differ."""
    raw = json.dumps({"server": server, "tool": tool, "schema": schema}, ensure_ascii=False, allow_nan=False, sort_keys=True,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _host_data(host: HostTools | None) -> dict[str, Any] | None:
    return None if host is None else {**host._asdict(), "tools": [HostTool(*tool)._asdict() for tool in host.tools]}


def _device_name(value: Any, what: str) -> str:
    _need(_text(value, 200, what, least=1).isprintable(), what)
    return value


def _server_name(value: Any) -> str:
    _need(isinstance(value, str) and _MCP.fullmatch(value) is not None, "an MCP server or tool")
    return value


def _host(value: Any, *, scoped: bool, offered: list[dict[str, Any]] | None) -> HostTools | None:
    if value is None:
        return None
    _exact(value, HostTools._fields, "host_tools")
    _need(_hex(value["run"]), "run")
    _need(scoped, "host_tools of a request that is not scoped")
    tools = []
    for tool in _list(value["tools"], MAX_TOOLS, "host_tools", least=1):
        _exact(tool, HostTool._fields, "a host tool")
        _need(_hex(tool["fp"], 64), "the fingerprint of a host tool")
        tools.append(HostTool(_text(tool["name"], 1000, "a host tool", least=1), _server_name(tool["server"]),
                              _server_name(tool["tool"]), tool["fp"]))
    names = {tool.name for tool in tools}
    _need(len(names) == len(tools), "host_tools")
    # A tool the device was not told of would be called there and run nowhere.
    _need(set(tool_names(offered or [])) <= names, "a tool that is not in host_tools")
    earlier = value["earlier"]
    return HostTools(value["run"], _device_name(value["here"], "here"),
                     None if earlier is None else _device_name(earlier, "earlier"), tuple(tools))


# ---------------------------------------------------------------------------
# Requests, main to device


@dataclass(frozen=True)
class StatusRequest:
    pass


@dataclass(frozen=True)
class NodeTurn:
    """One turn for one web chat account of the device. ``chat``: without anything of an account. ``scoped``: whether the
    client's request had a scope (``providers.scope``), which changes how its tool calls are read. ``sends``: how many it has left. ``project``: its name and what it holds where the turn comes from. ``carried``: the project and the
    instruction the conversation began with (``moving.Carried``). ``captcha``: QWEN_PROXY_ROTATE_CAPTCHA of the main and how
    many seconds a person may take."""

    turn: str
    grant: str
    account: str
    chat: ChatRequest
    sends: int
    captcha: tuple[str, int]
    project: tuple[str, ProjectDetails] | None = None
    carried: tuple[str, str] | None = None
    handoff: Handoff | None = None
    scoped: bool = False
    host_tools: HostTools | None = None


@dataclass(frozen=True)
class CodeTurn:
    """One turn for one Qwen Code account of the device. ``body``: for ``CodeRoute.run``, its model a ``code/`` id.
    ``automatic``: not asked for by such an id, so the device's own reserve counts. ``instruction``: project, text and number of
    files (``router.Instruction``)."""

    turn: str
    grant: str
    account: str
    automatic: bool
    body: dict[str, Any]
    instruction: tuple[str, str, int] | None = None
    scoped: bool = False
    host_tools: HostTools | None = None


@dataclass(frozen=True)
class ToolRequest:
    """Run a call that a turn of ``run`` on this device made. Only its id crosses: the device knows the rest itself."""

    grant: str
    run: str
    call: str


@dataclass(frozen=True)
class RunEnd:
    run: str


@dataclass(frozen=True)
class ManageRequest:
    """``action``: one of :data:`ACTIONS`."""

    grant: str
    action: str
    kind: str
    account: str


def _node(op: str, **fields: Any) -> dict[str, Any]:
    return {"node": {"v": VERSION, "op": op, **fields}}


def status_request() -> dict[str, Any]:
    return _node("status")


@_request
def turn_request(chat: ChatRequest, *, turn: str, grant: str, account: str, sends: int, captcha: tuple[str, int] = ("never", 0),
                 project: tuple[str, ProjectDetails] | None = None, carried: tuple[str, str] | None = None,
                 handoff: Handoff | None = None, scoped: bool = False, host_tools: HostTools | None = None) -> dict[str, Any]:
    """The body for :func:`pack`. InvalidRequest for a turn that belongs to an account or a chat, or needs more than text
    and the client's own files: it cannot be moved to a device."""
    for name in ("token", "project_id", "conversation_id", "parent_id"):
        _need(getattr(chat, name) is None, name)
    _need(not chat.files and not chat.followup and chat.user_action == "chat", "a turn of an existing chat")
    _need(chat.emit_tool_calls, "a turn whose tools the proxy runs")
    _need(chat.preface is None or carried is not None and carried[1] == chat.preface, "preface")
    held = None
    if project is not None:
        name, details = project
        _need(details.listing is not None and len(details.listing) == details.files, "the files of the project")
        held = {"name": name, "instruction": details.instruction,
                "files": [{"name": file, "size": size} for file, size in details.listing]}
    body = _node(
        "turn", turn=turn, grant=grant, account=account, model=chat.model, chat_type=chat.chat_type,
        messages=[_plain_message(m) for m in chat.messages],
        # A tool without a name is offered to no model.
        tools=[_plain_tool(t) for t in chat.tools or [] if isinstance(_function(t).get("name"), str)] or None,
        reasoning_effort=chat.reasoning_effort, thinking_mode=chat.thinking_mode, kind=chat.kind, title=chat.title_text,
        all_files=chat.all_files, sends=sends, project=held,
        carried=None if carried is None else {"project": carried[0], "instruction": carried[1]},
        handoff=None if handoff is None else {
            "messages": [_plain_message(m) for m in handoff.messages], "chars": handoff.chars,
            "known": {"text": handoff.known.text, "tail": handoff.known.tail,
                      "task": None if handoff.known.task is None else list(handoff.known.task)}},
        captcha={"mode": captcha[0], "seconds": captcha[1]}, scoped=scoped, host_tools=_host_data(host_tools))
    _turn(body["node"])
    return body


_TURN = ("v", "op", "turn", "grant", "account", "model", "chat_type", "messages", "tools", "reasoning_effort", "thinking_mode",
         "kind", "title", "all_files", "sends", "project", "carried", "handoff", "captcha", "scoped", "host_tools")


def _turn(node: Any) -> NodeTurn:
    _exact(node, _TURN, "a turn")
    _need(_hex(node["turn"]) and _hex(node["grant"]), "turn or grant")
    _need(is_account(BROWSER, node["account"]), "account")
    _need(node["chat_type"] in CHAT_TYPES, "chat_type")
    _need(node["kind"] in TURN_KINDS, "kind")
    for name in ("reasoning_effort", "thinking_mode"):
        _need(node[name] is None or isinstance(node[name], str), name)
    if node["title"] is not None:
        _text(node["title"], 1000, "title")
    try:
        chat = ChatRequest(
            _model_id(node["model"]), _messages(node["messages"]), chat_type=node["chat_type"], tools=_tools(node["tools"]),
            reasoning_effort=node["reasoning_effort"], thinking_mode=node["thinking_mode"], title_text=node["title"],
            all_files=_flag(node["all_files"], "all_files"), kind=node["kind"], fallback=False)
    except InvalidRequest:
        raise _Bad("reasoning_effort or thinking_mode") from None
    scoped = _flag(node["scoped"], "scoped")
    captcha = _exact(node["captcha"], ("mode", "seconds"), "captcha")
    _need(captcha["mode"] in CAPTCHA_MODES, "captcha")
    return NodeTurn(node["turn"], node["grant"], node["account"], chat, _count(node["sends"], MAX_SENDS, "sends", least=1),
                    (captcha["mode"], _count(captcha["seconds"], CAPTCHA_SECONDS, "captcha")),
                    _project(node["project"]), _carried(node["carried"]), _handoff(node["handoff"]),
                    scoped, _host(node["host_tools"], scoped=scoped, offered=chat.tools))


def _project_name(value: Any) -> str:
    _need(_text(value, MAX_NAME_LENGTH, "the name of a project", least=1).strip() != "", "the name of a project")
    return value


def _project(value: Any) -> tuple[str, ProjectDetails] | None:
    if value is None:
        return None
    _exact(value, ("name", "instruction", "files"), "project")
    _need(isinstance(value["instruction"], str), "the instruction of a project")
    listing = []
    for file in _list(value["files"], 10_000, "the files of a project"):
        _exact(file, ("name", "size"), "a project file")
        listing.append((_text(file["name"], 4096, "a project file", least=1), _count(file["size"], 2**53, "a project file")))
    return _project_name(value["name"]), ProjectDetails(value["instruction"], len(listing), tuple(sorted(listing)))


def _carried(value: Any) -> tuple[str, str] | None:
    if value is None:
        return None
    _exact(value, ("project", "instruction"), "carried")
    _need(isinstance(value["instruction"], str), "carried")
    return _project_name(value["project"]), value["instruction"]


def _handoff(value: Any) -> Handoff | None:
    if value is None:
        return None
    _exact(value, ("messages", "known", "chars"), "handoff")
    known = _exact(value["known"], ("text", "tail", "task"), "handoff")
    task = known["task"]
    if task is not None:
        task = tuple(_count(n, 100_000, "handoff") for n in _list(task, 100_000, "handoff"))
    _need(isinstance(known["text"], str), "handoff")
    return Handoff(_messages(value["messages"]), Known(known["text"], _count(known["tail"], 100_000, "handoff"), task),
                   _count(value["chars"], 2**53, "handoff"), asked=False)


# What the gateway is sent, besides model, messages, tools and stream, and what each may be.
_CODE_BODY: dict[str, Callable[[Any], bool]] = {
    "tool_choice": lambda v: v in ("none", "auto", "required") or _choice(v),
    "parallel_tool_calls": lambda v: type(v) is bool,
    "stream_options": lambda v: isinstance(v, dict) and v.keys() == {"include_usage"} and type(v["include_usage"]) is bool,
    "max_tokens": lambda v: type(v) is int and 0 < v < 2**31,
    "max_completion_tokens": lambda v: type(v) is int and 0 < v < 2**31,
    "temperature": lambda v: _finite(v), "top_p": lambda v: _finite(v),
    "presence_penalty": lambda v: _finite(v), "frequency_penalty": lambda v: _finite(v),
    "stop": lambda v: isinstance(v, str) or isinstance(v, list) and 0 < len(v) <= 16 and all(isinstance(s, str) for s in v),
    "seed": lambda v: type(v) is int and abs(v) < 2**63,
    "response_format": lambda v: _format(v),
    "reasoning_effort": lambda v: v in EFFORTS,
    "enable_thinking": lambda v: type(v) is bool,
    "thinking_budget": lambda v: type(v) is int and 0 <= v < 2**31,
}
# What this proxy reads itself or no route uses.
_NOT_FOR_CODE = ("chat_type", "thinking_mode", "aspect_ratio", "reasoning", "provider", "agent_id", "project_id", "user", "metadata",
                 "store", "n", "token", "conversation_id", "parent_id", "files")


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and abs(value) <= 1e6


def _choice(value: Any) -> bool:
    return (isinstance(value, dict) and value.keys() == {"type", "function"} and value["type"] == "function"
            and isinstance(value["function"], dict) and value["function"].keys() == {"name"}
            and isinstance(value["function"]["name"], str))


def _format(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("type") == "json_schema":
        return value.keys() == {"type", "json_schema"} and isinstance(value["json_schema"], dict)
    return value.keys() == {"type"} and value["type"] in ("text", "json_object")


@_request
def code_request(body: Mapping[str, Any], *, turn: str, grant: str, account: str, automatic: bool,
                 instruction: tuple[str, str, int] | None = None, scoped: bool = False,
                 host_tools: HostTools | None = None) -> dict[str, Any]:
    """``body``: the client's, with the gateway's model as a ``code/`` id. As :func:`turn_request`, and InvalidRequest too for
    a field of the client's that the device would not pass on: the answer could be another one without it."""
    given = {key: value for key, value in body.items() if value is not None}
    for key in ("token", "conversation_id", "parent_id", "files"):
        _need(not given.get(key), key)
    _need(given.get("chat_type", "t2t") == "t2t" and given.get("n", 1) == 1, "chat_type or n")
    known = {"model", "messages", "tools", "stream", *_CODE_BODY}
    _need(given.keys() <= known | set(_NOT_FOR_CODE), "a field of the request")
    plain = {key: value for key, value in given.items() if key in known}
    plain |= {"messages": [_plain_message(m) for m in given["messages"]], "stream": given.get("stream", False)}
    if tools := [_plain_tool(t) for t in given.get("tools") or [] if isinstance(_function(t).get("name"), str)]:
        plain["tools"] = tools
    else:
        plain.pop("tools", None)
    data = _node("code", turn=turn, grant=grant, account=account, automatic=automatic, body=plain, scoped=scoped,
                 host_tools=_host_data(host_tools),
                 instruction=None if instruction is None else dict(zip(("project", "text", "files"), instruction, strict=True)))
    _code_turn(data["node"])
    return data


def _code_turn(node: Any) -> CodeTurn:
    _exact(node, ("v", "op", "turn", "grant", "account", "automatic", "instruction", "body", "scoped", "host_tools"), "a turn")
    _need(_hex(node["turn"]) and _hex(node["grant"]), "turn or grant")
    _need(is_account(CODE, node["account"]), "account")
    body = node["body"]
    _need(isinstance(body, dict) and {"model", "messages", "stream"} <= body.keys()
          <= {"model", "messages", "tools", "stream", *_CODE_BODY}, "fields of the body")
    prefix, _, model = _text(body["model"], 300, "model").partition("/")
    _need(prefix == "code", "model")
    _model_id(model)
    _messages(body["messages"])
    _flag(body["stream"], "stream")
    tools = None
    if "tools" in body:
        tools = _tools(body["tools"])
        _need(tools is not None, "tools")
    for key, right in _CODE_BODY.items():
        _need(key not in body or right(body[key]), key)
    instruction = node["instruction"]
    if instruction is not None:
        _exact(instruction, ("project", "text", "files"), "instruction")
        _need(isinstance(instruction["text"], str), "instruction")
        instruction = (_text(instruction["project"], MAX_NAME_LENGTH, "instruction"), instruction["text"],
                       _count(instruction["files"], 10_000, "instruction"))
    scoped = _flag(node["scoped"], "scoped")
    return CodeTurn(node["turn"], node["grant"], node["account"], _flag(node["automatic"], "automatic"), body, instruction, scoped,
                    _host(node["host_tools"], scoped=scoped, offered=tools))


@_request
def tool_request(grant: str, run: str, call: str) -> dict[str, Any]:
    """``grant``: the revision of ``tools``."""
    body = _node("tool", grant=grant, run=run, call=call)
    _tool_op(body["node"])
    return body


def _tool_op(node: Any) -> ToolRequest:
    _exact(node, ("v", "op", "grant", "run", "call"), "a tool call")
    _need(_hex(node["grant"]) and _hex(node["run"]), "grant or run")
    return ToolRequest(node["grant"], node["run"], _call_id(node["call"]))


@_request
def run_end_request(run: str) -> dict[str, Any]:
    """The device can forget the run. It answers with :func:`manage_reply`."""
    body = _node("run_end", run=run)
    _run_end(body["node"])
    return body


def _run_end(node: Any) -> RunEnd:
    _exact(node, ("v", "op", "run"), "run_end")
    _need(_hex(node["run"]), "run")
    return RunEnd(node["run"])


@_request
def manage_request(grant: str, action: str, kind: str, account: str) -> dict[str, Any]:
    body = _node("manage", grant=grant, action=action, kind=kind, account=account)
    _manage(body["node"])
    return body


def _manage(node: Any) -> ManageRequest:
    _exact(node, ("v", "op", "grant", "action", "kind", "account"), "manage")
    _need(_hex(node["grant"]), "grant")
    action, kind = node["action"], node["kind"]
    _need(action in ACTIONS, "action")
    _need(is_account(kind, node["account"]), "account")
    _need(node["account"] != DEFAULT or action not in ("enable", "disable"), "the default account cannot be switched off")
    return ManageRequest(node["grant"], action, kind, node["account"])


MISSING = ("signed_out", "not_confirmed", "not_allowed")


@dataclass(frozen=True)
class AskRequest:
    """May this computer use the accounts there? Nothing happens twice when it is asked again. ``share_back``: those of the computer
    that asks were offered in return."""

    share_back: bool


@dataclass(frozen=True)
class BackRequest:
    """The answer to an :class:`Asked` with ``back``: where and with which key the other computer may come in return."""

    token: str
    sha256: str
    address: str
    port: int

    def __repr__(self) -> str:
        return "<private device grant>"


@dataclass(frozen=True)
class LeaveRequest:
    """The computer that asks gives back what it may do there."""


class Asked(NamedTuple):
    """``state``: waiting, denied or allowed. ``missing``: the kinds of account that are not given, each with why (:data:`MISSING`)."""

    state: str
    back: bool = False
    missing: tuple[tuple[str, str], ...] = ()


@_request
def ask_request(share_back: bool) -> dict[str, Any]:
    body = _node("ask", share_back=share_back)
    _ask_op(body["node"])
    return body


def _ask_op(node: Any) -> AskRequest:
    _exact(node, ("v", "op", "share_back"), "ask")
    return AskRequest(_flag(node["share_back"], "share_back"))


@_request
def back_request(token: str, sha256: str, address: str, port: int) -> dict[str, Any]:
    body = _node("back", token=token, sha256=sha256, address=address, port=port)
    _back_op(body["node"])
    return body


def _back_op(node: Any) -> BackRequest:
    _exact(node, ("v", "op", "token", "sha256", "address", "port"), "back")
    _need(_hex(node["token"], 64) and _hex(node["sha256"], 64), "token or sha256")
    return BackRequest(node["token"], node["sha256"], _text(node["address"], 15, "address", least=7),
                       _count(node["port"], 65535, "port", least=1024))


def leave_request() -> dict[str, Any]:
    return _node("leave")


def _leave_op(node: Any) -> LeaveRequest:
    _exact(node, ("v", "op"), "leave")
    return LeaveRequest()


def _status_op(node: Any) -> StatusRequest:
    _exact(node, ("v", "op"), "status")
    return StatusRequest()


# By "op". Each gets the whole object under "node" and may raise ValueError for what is wrong with it.
OPS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "status": _status_op, "turn": _turn, "code": _code_turn, "tool": _tool_op, "run_end": _run_end, "manage": _manage,
    "ask": _ask_op, "back": _back_op, "leave": _leave_op}


@_request
def parse(body: Any) -> Any:
    """What ``{"node": {...}}`` asks for, by its ``op``. NodeVersion for another version: answer :func:`version_reply`."""
    node = _exact(body, ("node",), "the request")["node"]
    _need(isinstance(node, dict) and type(node.get("v")) is int, "version")
    if node["v"] != VERSION:
        raise NodeVersion("this device speaks another version of the protocol; update Neura on both")
    _need(isinstance(node.get("op"), str) and node["op"] in OPS, "op")
    return OPS[node["op"]](node)


@_request
def parse_turn(body: Any) -> NodeTurn:
    """:func:`parse` for a body that must be a turn."""
    found = parse(body)
    _need(isinstance(found, NodeTurn), "op")
    return found


# ---------------------------------------------------------------------------
# Status and management replies


class Limit(NamedTuple):
    """As ``UsageState.limits`` gives one; ``model`` only for ``model``."""

    kind: str
    model: str | None = None
    since: float | None = None
    until: float | None = None


class Model(NamedTuple):
    id: str
    context: int | None = None
    output: int | None = None


class Estimate(NamedTuple):
    """The share of a chat model's limit that is used (``chat_estimate``), in percent."""

    model: str
    used_pct: tuple[int, int] | None = None
    at_least: bool = False
    confidence: str = "none"


class SignInState(NamedTuple):
    """Never more of a sign-in than this: with the link or the code of a Qwen Code login the main could approve it itself."""

    state: str
    reason: str | None = None


@dataclass(frozen=True)
class NodeAccount:
    """A granted account. None: the device does not know."""

    id: str
    kind: str
    label: str
    use: bool
    manage: bool
    enabled: bool | None = True
    signed_in: bool | None = None
    running: bool | None = None
    captcha: bool = False
    signin: SignInState | None = None
    limits: tuple[Limit, ...] = ()
    models: tuple[Model, ...] = ()
    weekly_left_pct: float | None = None
    estimate: tuple[Estimate, ...] = ()


@dataclass(frozen=True)
class Status:
    """Times are this computer's. ``skew``: what to add to a time of the device. ``use``, ``manage``, ``tools``: the revision
    of what is granted, None for nothing. ``servers``: the MCP servers that ``tools`` names."""

    name: str
    busy: int
    use: str | None
    manage: str | None
    tools: str | None
    accounts: tuple[NodeAccount, ...]
    skew: float = 0.0
    servers: tuple[str, ...] = ()


def status_reply(name: str, accounts: Iterable[NodeAccount], *, now: float, busy: int = 0, use: str | None = None,
                 manage: str | None = None, tools: str | None = None, servers: Iterable[str] = ()) -> dict[str, Any]:
    """The answer to ``status``: only accounts with ``use`` or ``manage``. TransportError when something in it may not go out."""
    rows = [asdict(a) | {
        "signin": None if a.signin is None else a.signin._asdict(), "limits": [r._asdict() for r in a.limits],
        "models": [r._asdict() for r in a.models],
        "estimate": [r._asdict() | {"used_pct": None if r.used_pct is None else list(r.used_pct)} for r in a.estimate],
    } for a in accounts]
    reply = {"v": VERSION, "now": now, "name": name, "busy": busy, "grant": {"use": use, "manage": manage, "tools": tools},
             "servers": list(servers), "accounts": rows}
    parse_status(reply, now)
    return reply


@_reply
def parse_status(data: Any, now: float) -> Status:
    """``now``: this computer's time as the reply came."""
    check_reply(data)
    _exact(data, ("v", "now", "name", "busy", "grant", "servers", "accounts"), "status")
    skew = now - _number(data["now"], _LATEST, "now")
    grant = _exact(data["grant"], ("use", "manage", "tools"), "grant")
    _need(all(rev is None or _hex(rev) for rev in grant.values()), "grant")
    _need(grant["tools"] is None or grant["use"] is not None, "tools without use")
    servers = tuple(_server_name(name) for name in _list(data["servers"], 64, "servers"))
    _need(len(set(servers)) == len(servers) and bool(servers) == (grant["tools"] is not None), "servers")
    name = _text(data["name"], 64, "name", least=1)
    _need(name.isprintable(), "name")
    rows = tuple(_account(row, skew) for row in _list(data["accounts"], 128, "accounts"))
    _need(len({(row.kind, row.id) for row in rows}) == len(rows), "accounts")
    for right in ("use", "manage"):
        _need(grant[right] is not None or not any(getattr(row, right) for row in rows), right)
    return Status(name, _count(data["busy"], 1000, "busy"), grant["use"], grant["manage"], grant["tools"], rows, skew, servers)


def _account(row: Any, skew: float) -> NodeAccount:
    _exact(row, NodeAccount.__dataclass_fields__, "an account")
    _need(is_account(row["kind"], row["id"]), "account")
    _need(isinstance(row["label"], str) and _LABEL.fullmatch(row["label"]) is not None, "label")
    flags = {key: _flag(row[key], key) for key in ("use", "manage", "captcha")}
    _need(flags["use"] or flags["manage"], "an account that is not granted")
    flags |= {key: _flag(row[key], key, unknown=True) for key in ("enabled", "signed_in", "running")}
    left = row["weekly_left_pct"]
    return NodeAccount(
        row["id"], row["kind"], row["label"], **flags, signin=_signin(row["signin"]),
        limits=tuple(_limit(r, skew) for r in _list(row["limits"], 256, "limits")),
        models=tuple(_model(r) for r in _list(row["models"], 512, "models")),
        weekly_left_pct=None if left is None else _number(left, 100, "weekly_left_pct"),
        estimate=tuple(_estimate(r) for r in _list(row["estimate"], 512, "estimate")))


def _limit(row: Any, skew: float) -> Limit:
    _exact(row, Limit._fields, "a limit")
    _need(row["kind"] in LIMITS and (row["model"] is not None) == (row["kind"] == "model"), "a limit")
    if row["model"] is not None:
        _model_id(row["model"])
    return Limit(row["kind"], row["model"], _time(row["since"], skew, "a limit"), _time(row["until"], skew, "a limit"))


def _model(row: Any) -> Model:
    _exact(row, Model._fields, "a model")
    return Model(_model_id(row["id"]), *(None if row[key] is None else _count(row[key], 2**40, "a model", least=1)
                                         for key in ("context", "output")))


def _estimate(row: Any) -> Estimate:
    _exact(row, Estimate._fields, "an estimate")
    used = row["used_pct"]
    if used is not None:
        used = tuple(_count(n, 100, "an estimate") for n in _list(used, 2, "an estimate", least=2))
        _need(used[0] <= used[1], "an estimate")
    _need(row["confidence"] in ("none", "low"), "an estimate")
    return Estimate(_model_id(row["model"]), used, _flag(row["at_least"], "an estimate"), row["confidence"])


def _signin(value: Any) -> SignInState | None:
    if value is None:
        return None
    _exact(value, SignInState._fields, "signin")
    _need(value["state"] in get_args(State) and value["reason"] in (None, *get_args(Reason)), "signin")
    return SignInState(**value)


def manage_reply(signin: SignInState | None = None) -> dict[str, Any]:
    reply = {"v": VERSION, "ok": True, "signin": None if signin is None else signin._asdict()}
    parse_manage_reply(reply)
    return reply


@_reply
def parse_manage_reply(data: Any) -> SignInState | None:
    check_reply(data)
    _exact(data, ("v", "ok", "signin"), "manage")
    _need(data["ok"] is True, "manage")
    return _signin(data["signin"])


def missing_data(missing: Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"kind": kind, "why": why} for kind, why in missing]


def missing_kinds(value: Any) -> tuple[tuple[str, str], ...]:
    rows = [_exact(row, ("kind", "why"), "missing") for row in _list(value, 2, "missing")]
    _need(all(row["kind"] in (BROWSER, CODE) and row["why"] in MISSING for row in rows), "missing")
    _need(len({row["kind"] for row in rows}) == len(rows), "missing")
    return tuple((row["kind"], row["why"]) for row in rows)


def ask_reply(asked: Asked) -> dict[str, Any]:
    reply = {"v": VERSION, "state": asked.state, "back": asked.back, "missing": missing_data(asked.missing)}
    parse_ask_reply(reply)
    return reply


@_reply
def parse_ask_reply(data: Any) -> Asked:
    check_reply(data)
    _exact(data, ("v", "state", "back", "missing"), "ask")
    _need(data["state"] in ("waiting", "denied", "allowed"), "ask")
    return Asked(data["state"], _flag(data["back"], "back"), missing_kinds(data["missing"]))


def ok_reply() -> dict[str, Any]:
    return {"v": VERSION, "ok": True}


@_reply
def parse_ok_reply(data: Any) -> None:
    check_reply(data)
    _exact(data, ("v", "ok"), "ok")
    _need(data["ok"] is True, "ok")


def error_reply(exc: QwenError) -> dict[str, Any]:
    """Instead of a status, a management reply or a stream that has not begun."""
    return {"v": VERSION, "error": encode_error(exc, sent=False)}


def version_reply() -> dict[str, Any]:
    return {"error": {"code": "version", "versions": [VERSION]}}


@_reply
def check_reply(data: Any) -> dict[str, Any]:
    """``data`` when it is no error and of this version; else the error it is."""
    _need(isinstance(data, dict), "no object")
    if "error" in data:
        if isinstance(data["error"], dict) and data["error"].get("code") == "version":
            raise NodeVersion("the paired device speaks another version of the protocol; update Neura on both")
        _exact(data, ("v", "error"), "an error")
        raise decode_error(data["error"])[0]
    _need(type(data.get("v")) is int and data["v"] == VERSION, "version")
    return data


# ---------------------------------------------------------------------------
# The stream of a turn, device to main


@dataclass(frozen=True)
class Accepted:
    """The device took the turn; nothing went to Qwen yet."""


@dataclass(frozen=True)
class Beat:
    pass


@dataclass(frozen=True)
class CaptchaWait:
    """A captcha waits for the person at the device."""

    since: float
    until: float | None = None


@dataclass(frozen=True)
class CaptchaOver:
    pass


@dataclass(frozen=True)
class Posted:
    """Written before each send to Qwen: from here on Qwen can have the turn."""

    model: str


@dataclass(frozen=True)
class Chunk:
    """A piece of a streamed Qwen Code reply: the text of its server-sent events, unchanged."""

    data: str


@dataclass(frozen=True)
class Answer:
    """A Qwen Code reply that is not streamed: the ``chat.completion`` object."""

    value: dict[str, Any]


class CodeUsage(NamedTuple):
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int | None = None


@dataclass(frozen=True)
class CodeDone:
    """The gateway's reply is complete. ``tool_calls``: the ids of its calls. ``empty``: it had neither content nor a call, also
    when asked again, so nothing was answered and the turn may go on elsewhere. ``tail``: the closing events (finish_reason,
    usage, [DONE]) of an empty streamed reply. No :class:`Chunk` has them, or the client's stream would be over already."""

    tool_calls: tuple[str, ...] = ()
    usage: CodeUsage | None = None
    empty: bool = False
    tail: str | None = None


@dataclass(frozen=True)
class Running:
    """Written before a tool is called: from here on it can have run."""


@dataclass(frozen=True)
class ToolResult:
    """What the tool answered, or with ``error`` what it said went wrong. Masked and cut by the device."""

    text: str
    error: bool = False


@dataclass(frozen=True)
class Failed(ErrorEvent):
    """How a turn or a tool call ended without an answer. ``sent``: Qwen can have it, or the tool can have run."""

    sent: bool = True


Frame = StreamEvent | Accepted | Beat | CaptchaWait | CaptchaOver | Posted | Chunk | Answer | CodeDone | Running | ToolResult
_BARE = {"accepted": Accepted, "beat": Beat, "captcha_over": CaptchaOver, "running": Running}
# What each operation is answered with. "done" is another one for "code".
_FRAMES = {
    "turn": {"accepted", "beat", "captcha", "captcha_over", "posted", "content", "reasoning", "tool_calls", "usage", "done", "error"},
    "code": {"accepted", "beat", "posted", "chunk", "answer", "done", "error"},
    "tool": {"accepted", "beat", "running", "result", "error"},
}


@_reply
def encode_event(event: Frame) -> dict[str, Any]:
    """One frame. An ``ErrorEvent`` comes after output, so it was sent; a :class:`Failed` says it itself. The ids of a
    ``DoneEvent`` stay on the device. TransportError for a picture or a video."""
    for name, cls in _BARE.items():
        if isinstance(event, cls):
            return {"e": name}
    if isinstance(event, ErrorEvent):
        return {"e": "error", "error": encode_error(event.error, sent=getattr(event, "sent", True))}
    if isinstance(event, CaptchaWait):
        data = {"e": "captcha", "since": event.since, "until": event.until}
    elif isinstance(event, Posted):
        data = {"e": "posted", "model": event.model}
    elif isinstance(event, ContentEvent):
        data = {"e": "content", "text": event.text}
    elif isinstance(event, ReasoningEvent):
        data = {"e": "reasoning", "text": event.text, "title": event.title}
    elif isinstance(event, ToolCallsEvent):
        data = {"e": "tool_calls", "calls": [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in event.calls]}
    elif isinstance(event, UsageEvent):
        data = {"e": "usage", "input_tokens": event.input_tokens, "output_tokens": event.output_tokens,
                "total_tokens": event.total_tokens}
    elif isinstance(event, DoneEvent):
        data = {"e": "done", "reusable": event.reusable, "model": event.model}
    elif isinstance(event, Chunk):
        data = {"e": "chunk", "data": event.data}
    elif isinstance(event, Answer):
        data = {"e": "answer", "value": event.value}
    elif isinstance(event, CodeDone):
        data = {"e": "done", "tool_calls": list(event.tool_calls), "usage": None if event.usage is None else event.usage._asdict(),
                "empty": event.empty, "tail": event.tail}
    elif isinstance(event, ToolResult):
        data = {"e": "result", "text": event.text, "error": event.error}
    else:
        raise _Bad("a picture or a video")
    op = "code" if isinstance(event, (Chunk, Answer, CodeDone)) else "tool" if isinstance(event, ToolResult) else "turn"
    _event(data, 0.0, op)
    return data


@_reply
def decode_event(data: Any, skew: float = 0.0, op: str = "turn") -> Frame:
    """The frame ``data`` is in the answer to ``op``; an error comes as :class:`Failed`. A ``DoneEvent`` has no ids: they would
    lead to a chat here."""
    return _event(data, skew, op)


def _event(data: Any, skew: float, op: str) -> Frame:
    name = data.get("e") if isinstance(data, dict) else None
    _need(name in _FRAMES[op], "an unknown event")
    if name in _BARE:
        _exact(data, ("e",), name)
        return _BARE[name]()
    if name == "error":
        return Failed(*decode_error(_exact(data, ("e", "error"), name)["error"], skew))
    if name == "captcha":
        _exact(data, ("e", "since", "until"), name)
        return CaptchaWait(_time(data["since"], skew, name, unknown=False), _time(data["until"], skew, name))
    if name == "posted":
        return Posted(_model_id(_exact(data, ("e", "model"), name)["model"]))
    if name == "content":
        return ContentEvent(_text(_exact(data, ("e", "text"), name)["text"], MAX_FRAME, name))
    if name == "reasoning":
        _exact(data, ("e", "text", "title"), name)
        return ReasoningEvent(_text(data["text"], MAX_FRAME, name), _flag(data["title"], name))
    if name == "usage":
        keys = ("input_tokens", "output_tokens", "total_tokens")
        _exact(data, ("e", *keys), name)
        return UsageEvent(*(_count(data[key], 2**40, name) for key in keys))
    if name == "tool_calls":
        calls = []
        for call in _list(_exact(data, ("e", "calls"), name)["calls"], 1000, name, least=1):
            _exact(call, ("id", "name", "arguments"), "a tool call")
            _need(isinstance(call["arguments"], dict), "the arguments of a tool call")
            calls.append(ToolCall(_called(call["name"]), call["arguments"], _call_id(call["id"])))
        _need(len({call.id for call in calls}) == len(calls), "the id of a tool call")
        return ToolCallsEvent(tuple(calls))
    if name == "chunk":
        return Chunk(_text(_exact(data, ("e", "data"), name)["data"], MAX_FRAME, name, least=1))
    if name == "answer":
        value = _exact(data, ("e", "value"), name)["value"]
        _need(isinstance(value, dict) and value.get("object") == "chat.completion" and "error" not in value, name)
        [choice] = _list(value.get("choices"), 1, name, least=1)
        _need(isinstance(choice, dict) and isinstance(choice.get("message"), dict), name)
        _answer_calls(choice["message"])
        return Answer(value)
    if name == "result":
        _exact(data, ("e", "text", "error"), name)
        return ToolResult(_text(data["text"], MAX_RESULT, name), _flag(data["error"], name))
    if op == "code":
        return _code_done(data)
    _exact(data, ("e", "reusable", "model"), name)
    return DoneEvent("", None, _flag(data["reusable"], name), None if data["model"] is None else _model_id(data["model"]))


def _answer_calls(message: dict[str, Any]) -> list[str]:
    """The ids of the calls in a whole reply."""
    _need(message.get("function_call") is None, "a call without an id")
    ids = []
    for call in _list([] if message.get("tool_calls") is None else message["tool_calls"], 1000, "tool calls"):
        _need(isinstance(call, dict) and call.get("type", "function") == "function" and isinstance(call.get("function"), dict), "a tool call")
        _called(call["function"].get("name"))
        _need(isinstance(call["function"].get("arguments"), str), "the arguments of a tool call")
        ids.append(_call_id(call.get("id")))
    _need(len(set(ids)) == len(ids), "the id of a tool call")
    return ids


def _code_done(data: Any) -> CodeDone:
    _exact(data, ("e", "tool_calls", "usage", "empty", "tail"), "done")
    calls = [_call_id(i) for i in _list(data["tool_calls"], 1000, "tool calls")]
    usage = data["usage"]
    if usage is not None:
        _exact(usage, CodeUsage._fields, "usage")
        cached = usage["cached_tokens"]
        usage = CodeUsage(*(_count(usage[key], 2**40, "usage") for key in ("prompt_tokens", "completion_tokens")),
                          None if cached is None else _count(cached, 2**40, "usage"))
    empty, tail = _flag(data["empty"], "empty"), data["tail"]
    _need(len(set(calls)) == len(calls) and not (empty and calls), "tool calls")
    _need(tail is None or empty and bool(_text(tail, MAX_FRAME, "tail")), "tail")
    return CodeDone(tuple(calls), usage, empty, tail)


@_reply
def frame(event: Frame) -> bytes:
    """One server-sent event."""
    raw = json.dumps(encode_event(event), ensure_ascii=False, allow_nan=False).encode()
    _need(len(raw) <= (MAX_REPLY if isinstance(event, Answer) else MAX_FRAME), "a frame that is too long")
    return b"data: " + raw + b"\n\n"


class _Stream:
    """The main's side of one stream: :meth:`read` each frame's data, then :meth:`end` when the connection is over, however
    it ended. ``posted``: how many sends, or runs of the tool, the device announced."""

    _op: ClassVar[str]
    _most: ClassVar[int] = MAX_REPLY
    _lost = "the connection to the paired device was lost, and Qwen may have the turn already"

    def __init__(self, *, skew: float = 0.0) -> None:
        self.posted = 0
        self.finished = False
        self._skew = skew
        self._began = False
        self._answered = False  # a part of the answer came
        self._size = 0

    @_reply
    def read(self, raw: bytes) -> Frame:
        self._size += len(raw)
        _need(len(raw) <= MAX_REPLY and self._size <= self._most, "too long")
        _need(not self.finished, "more after its end")
        data = _decode(raw)
        if data.get("e") == "error":
            self.finished = True
            return self._failed(_exact(data, ("e", "error"), "error")["error"])
        event = _event(data, self._skew, self._op)
        _need(len(raw) <= MAX_FRAME or isinstance(event, Answer), "too long")
        _need(isinstance(event, Accepted) != self._began, "the order of its events")
        self._began = True
        if isinstance(event, (Posted, Running)):
            self.posted += 1
        elif not isinstance(event, (Accepted, Beat, CaptchaWait, CaptchaOver)):
            _need(self.posted > 0, "an answer to nothing")
            self._take(event)
            self._answered = True
            self.finished = isinstance(event, (DoneEvent, CodeDone, ToolResult))
        return event

    @property
    def accepted(self) -> bool:
        """Whether the device took the request."""
        return self._began

    def _take(self, event: Frame) -> None:
        """Refuse a part of the answer that does not fit what came before."""

    def _failed(self, data: Any) -> Failed:
        return Failed(*decode_error(data, self._skew, posted=self.posted > 0, answered=self._answered))

    def end(self) -> None:
        """TransportError unless it ended as it should. It counts as sent even when nothing was announced: the last frames can
        be lost. Never an AccountError, which would send the turn to the next account too."""
        if not self.finished:
            raise TransportError(self._lost)


class Reply(_Stream):
    """The answer to ``turn``. ``tools``: the names that were offered."""

    _op = "turn"

    def __init__(self, *, skew: float = 0.0, tools: Collection[str] = ()) -> None:
        super().__init__(skew=skew)
        self._tools = frozenset(tools)
        self._ids: set[str] = set()

    def _take(self, event: Frame) -> None:
        if isinstance(event, ToolCallsEvent):
            _need(all(call.name in self._tools for call in event.calls), "a tool that was not offered")
            ids = {call.id for call in event.calls}
            _need(self._ids.isdisjoint(ids), "the id of a tool call")
            self._ids |= ids


class CodeReply(_Stream):
    """The answer to ``code``. Three ends are to be told apart: a :class:`CodeDone` that is ``empty``, after which the turn goes on
    as after an empty reply here; a limit or a refused request (RateLimited, InvalidRequest), which has the class it has here;
    and everything else after a send, which is a TransportError as nobody knows what became of the turn. That one is never sent
    again. ``stream``: whether it was asked for."""

    _op = "code"
    _most = MAX_CODE_STREAM

    def __init__(self, *, stream: bool, skew: float = 0.0) -> None:
        super().__init__(skew=skew)
        self._stream = stream
        self._closed = False  # the client's stream has its [DONE]
        self._ids: set[str] = set()  # the calls of an answer that is whole

    def _take(self, event: Frame) -> None:
        if isinstance(event, CodeDone):
            _need(self._answered or self._stream and event.empty, "done without an answer")
            _need((event.tail is not None) == (event.empty and self._stream) and not (event.empty and self._closed), "tail")
            _need(self._stream or self._ids == set(event.tool_calls), "other tool calls than the answer has")
            return
        _need(isinstance(event, Chunk) == self._stream and (self._stream or not self._answered), "an answer of the other kind")
        if isinstance(event, Chunk):
            self._closed = self._closed or _DONE_LINE.search(event.data) is not None
        else:
            self._ids = set(_answer_calls(event.value["choices"][0]["message"]))

    def _failed(self, data: Any) -> Failed:
        failed = super()._failed(data)
        if not failed.sent or isinstance(failed.error, (RateLimited, InvalidRequest, TransportError)):
            return failed
        return Failed(TransportError(f"{failed.error.message}; Qwen Code may have the turn already"), True)


class ToolReply(_Stream):
    """The answer to ``tool``. After :class:`Running`, or when the connection is lost, the tool may have run, whatever the device
    says: it is never called again."""

    _op = "tool"
    _lost = "the connection to the paired device was lost, and the tool may have run"

    def _failed(self, data: Any) -> Failed:
        return Failed(*decode_error(data, self._skew, answered=self.posted > 0))


# ---------------------------------------------------------------------------
# Errors on the wire

_ERROR = ("type", "message", "said", "sent", "taken", "output", "model", "recovers_at", "retry_after", "retry_at")
_MESSAGE = 500
_LIMITED = (QuotaExhausted, ModelQuotaExhausted, UploadQuotaExhausted)
# What a device may have ``said``: it stands among this computer's own words in what a client is told of a group, and a client can be a
# model. Of anything else only the kind of error counts, whose words are its class's.
_SAID = frozenset({
    "is not signed in", "is being signed in", "could not be checked", "could not be started", "is still starting", "is disabled",
    "cannot take a project with files yet", "has too few free projects for this one",
})
_EMAIL = re.compile(r"[^\s@<>\"'(),;:]+@[^\s@<>\"'(),;:]+")
# To the end of the line or the quote: a folder can have spaces in its name.
_PATH = re.compile(r"""(?:\b[A-Za-z]:[\\/]|\bfile:|\\\\|(?:(?<=[\s'"(=:])|^)(?:~|\.{1,2})?/(?=\w))[^'"\n]*""", re.M)


def _safe(text: Any) -> str:
    from ..server.eventlog import mask

    # What is said of a problem on the device names its folders, and Qwen's answers can name the login.
    text = _PATH.sub("[path]", _EMAIL.sub("[email]", mask(str(text or ""))))
    return line(text)


def line(text: str) -> str:
    """``text`` as one short line: what a device says stands in logs, and between words of this computer."""
    text = "".join(c if c.isprintable() else " " for c in text[:_MESSAGE + 1])
    return text if len(text) <= _MESSAGE else text[:_MESSAGE - 1] + "…"


def encode_error(exc: QwenError, *, sent: bool) -> dict[str, Any]:
    """``sent``: whether Qwen can have the turn. An error that says it never went out is believed. Its text is masked here,
    and the label of another account (``WrongLogin.other``) stays on the device."""
    cls = next((c for c in type(exc).__mro__ if c in _NAMES), QwenError)
    model = getattr(exc, "model", None) if cls is ModelQuotaExhausted else None
    retry_after = getattr(exc, "retry_after", None)
    return {
        "type": _NAMES[cls], "message": _safe(exc.message), "said": _safe(exc.said) or None,
        "sent": bool(sent and exc.posted and getattr(exc, "sent", True)), "taken": bool(exc.taken),
        "output": bool(getattr(exc, "output", False)), "model": model,
        "recovers_at": exc.recovers_at if isinstance(exc, _LIMITED) else None,
        "retry_after": None if retry_after is None else max(0, retry_after), "retry_at": getattr(exc, "retry_at", None),
    }


@_reply
def decode_error(data: Any, skew: float = 0.0, *, posted: bool = False, answered: bool = False) -> tuple[QwenError, bool]:
    """The error, of the class it had, and whether Qwen can have the turn. ``posted``: the device announced a send,
    ``answered``: a part of the reply came. An error of the device itself is an AccountError, which moves a turn even after a
    send, so after one it is a TransportError."""
    _exact(data, _ERROR, "error")
    name = _text(data["type"], 100, "error", least=1)
    message = line(_text(data["message"], MAX_FRAME, "error")).strip() or "the paired device failed"
    said = None if data["said"] is None else line(_text(data["said"], MAX_FRAME, "error"))
    taken, output = _flag(data["taken"], "error"), _flag(data["output"], "error")
    sent = _flag(data["sent"], "error") or answered
    model = None if data["model"] is None else _model_id(data["model"])
    recovers_at, retry_at = (_time(data[key], skew, "error") for key in ("recovers_at", "retry_at"))
    retry_after = None if data["retry_after"] is None else _number(data["retry_after"], _LATEST, "error")
    own = _NODE_ERRORS.get(name)
    exc: QwenError
    if own is not None:
        sent = sent or posted
        exc = TransportError(f"{message}; it came after the send") if sent else own(message)
    elif (cls := _ERRORS.get(name, QwenError)) is QwenBlocked:
        _need(retry_after is not None, "error")
        exc = QwenBlocked(message, retry_after=retry_after, retry_at=retry_at)
        exc.sent = sent
    elif cls is ModelQuotaExhausted:
        exc = ModelQuotaExhausted(message, model=model, recovers_at=recovers_at)
    elif cls in _LIMITED:
        exc = cls(message, recovers_at=recovers_at)
    else:
        exc = cls(message)
        if issubclass(cls, RateLimited) and retry_after is not None:
            exc.retry_after = retry_after  # as Qwen Code's has it (rotation._back_at)
        if isinstance(exc, UpstreamStalled):
            exc.output = output or answered
    if said in _SAID:
        exc.said = said
    exc.posted, exc.taken = sent, taken
    return exc, sent
