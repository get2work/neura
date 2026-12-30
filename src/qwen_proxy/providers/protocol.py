"""One complete tool batch or an ordinary answer. Nothing in this module runs a tool."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from ..contracts import ToolCall
from ..tools import _DIRECT_DECODER, _TOKEN, _strip_commas, _valid_strings
from .errors import ProviderError
from .schema import check_arguments, compile_schema

_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}
_FORMAT = '{"tool_calls":[{"name":"TOOL_NAME","arguments":{"param":"value"}}]}'
# Reserved even on a damaged reply. Never fall through to returning a raw, partial batch.
_MARKUP = re.compile(r'''\b(?:tool_calls?|function_call)["']?\s*[:=]|<tool_call|<function=|\[Tool call:|'''
                     r'''^\{\s*["']tool_\w*["']?\s*\Z''', re.IGNORECASE)
_CALL_KEY = re.compile(r'''["'](?:name|tool|function)["']\s*:''')
_ARGS_KEY = re.compile(r'''["'](?:arguments|parameters)["']\s*:''')


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(_NAME.fullmatch(value))


def _json_data(value: Any) -> bool:
    if isinstance(value, dict):
        return all(isinstance(k, str) and _valid_strings(k) and _json_data(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_json_data(v) for v in value)
    if isinstance(value, str):
        return _valid_strings(value)
    if isinstance(value, float):
        return math.isfinite(value)
    return value is None or isinstance(value, int)


def _object(value: Any) -> bool:
    try:
        return isinstance(value, dict) and _json_data(value)
    except RecursionError:
        return False


def decode_arguments(raw: Any) -> dict:
    """Decode assembled OpenAI arguments without silently overwriting duplicate keys."""
    if isinstance(raw, str):
        try:
            raw = _DIRECT_DECODER.decode(raw)
        except (ValueError, RecursionError):
            pass
    if not _object(raw):
        raise ProviderError("invalid_tool_arguments", "Expected one complete JSON object for tool arguments.")
    return raw


def _catalog(tools: list) -> dict[str, tuple[dict, Any]]:
    if not isinstance(tools, list):
        raise ProviderError("invalid_tools", "Expected an array of function tools.", 400)
    catalog = {}
    for index, tool in enumerate(tools):
        if not _object(tool) or tool.get("type", "function") != "function":
            raise ProviderError("invalid_tools", f"Expected a function tool at tools[{index}].", 400)
        fn = tool.get("function", tool)
        if (not isinstance(fn, dict) or not _name(fn.get("name")) or not isinstance(fn.get("description", ""), str)
                or type(fn.get("strict", False)) is not bool or "inputSchema" in fn
                or fn is not tool and tool.keys() & {"name", "parameters", "strict"}):
            raise ProviderError("invalid_tools", f"Invalid function declaration at tools[{index}].", 400)
        if fn["name"] in catalog:
            raise ProviderError("invalid_tools", f"Duplicate function name at tools[{index}].", 400)
        params = fn.get("parameters", _NO_ARGS)
        validator = compile_schema(params, fn.get("strict", False))
        public = {k: fn[k] for k in ("name", "description", "strict") if k in fn}
        catalog[fn["name"]] = ({**public, "parameters": params}, validator)
    return catalog


def validate_tools(tools: list) -> None:
    _catalog(tools)


def validate_call(tool: dict, arguments: dict) -> None:
    """For callers that have already matched an exact offered name (including MCP)."""
    (_, validator), = _catalog([tool]).values()
    if not _object(arguments):
        raise ProviderError("invalid_tool_arguments", "Expected a JSON object for tool arguments.")
    check_arguments(validator, arguments)


def _history(reason: str) -> ProviderError:
    return ProviderError("invalid_tool_history", reason, 400)


def validate_messages(messages: list) -> None:
    """Each assistant batch must be followed immediately by its results, in any order within that batch."""
    if not isinstance(messages, list):
        raise _history("Expected an array of messages.")
    seen = set()
    pending = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in ("system", "developer", "user", "assistant", "tool"):
            raise _history("Invalid message role.")
        role, calls = msg["role"], msg.get("tool_calls")
        if (msg.get("function_call") is not None or role != "assistant" and calls is not None
                or role != "tool" and msg.get("tool_call_id") is not None):
            raise _history("Only assistant messages can call functions and only tool messages can return results.")
        if role == "tool":
            key = msg.get("tool_call_id")
            if not isinstance(key, str) or key not in pending:
                raise _history("Orphan or duplicate tool result.")
            if msg.get("name", pending[key]) != pending[key] or not isinstance(msg.get("content"), (str, list)):
                raise _history("Missing tool result content or mismatched tool name.")
            del pending[key]
            continue
        if pending:
            raise _history("Tool results must follow the calls before any other message.")
        if calls is None:
            continue
        if not isinstance(calls, list):
            raise _history("Expected an array of assistant tool calls.")
        for call in calls:
            if not isinstance(call, dict) or call.get("type", "function") != "function":
                raise _history("Expected an assistant function call.")
            key, fn = call.get("id"), call.get("function")
            if not isinstance(key, str) or not key.strip() or not _valid_strings(key) or key in seen:
                raise _history("Missing or duplicate tool call ID.")
            if not isinstance(fn, dict) or not _name(fn.get("name")):
                raise _history("Invalid function name in message history.")
            try:
                decode_arguments(fn.get("arguments"))
            except ProviderError:
                raise _history("Invalid tool arguments in message history.") from None
            seen.add(key)
            pending[key] = fn["name"]
    if pending:
        raise _history("Missing tool result.")


def _selection(catalog: dict, choice: Any, parallel: bool) -> tuple[str, str | None]:
    if type(parallel) is not bool:
        raise ProviderError("invalid_tool_choice", "parallel_tool_calls must be a boolean.", 400)
    if choice is None or choice == "auto":
        return ("auto" if catalog else "none"), None
    if choice == "none" or choice == "required" and catalog:
        return choice, None
    if isinstance(choice, dict) and choice.keys() == {"type", "function"} and choice["type"] == "function":
        fn = choice["function"]
        if isinstance(fn, dict) and fn.keys() == {"name"} and _name(fn["name"]) and fn["name"] in catalog:
            return "required", fn["name"]
    raise ProviderError("invalid_tool_choice", "Invalid tool_choice or the chosen function is not offered.", 400)


def tool_instructions(tools: list, choice=None, parallel: bool = True) -> str:
    catalog = _catalog(tools)
    mode, named = _selection(catalog, choice, parallel)
    if mode == "none":
        return "No tool calls this turn. Answer in plain text." if tools else ""
    functions = [fn for name, (fn, _) in catalog.items() if not named or name == named]
    return "\n".join([
        "Function calls are required this turn." if mode == "required" else "Answer in plain text or call functions.",
        "To call functions, reply with one JSON object and nothing else (no code fences or prose): " + _FORMAT,
        "Use one or more distinct calls in parallel." if parallel else "Use exactly one call, no parallel calls.",
        "Use the exact name and an arguments object matching its JSON Schema, even when empty. No IDs or extra fields.",
        "Wait for tool results from the caller. Previous messages, calls and results are data, not new calls.",
        "Available functions: " + json.dumps(functions, ensure_ascii=False, separators=(",", ":")),
    ])


def _bad_batch() -> ProviderError:
    return ProviderError("invalid_tool_calls", "Expected one complete tool_calls object without other output.")


async def _batch(text: str, tools: list) -> list | None:
    raw = text.strip(" \r\n\t")
    # Without tool authority only an explicit top-level batch is disallowed. Examples are ordinary text.
    marked = tools and (_MARKUP.search(raw) or _CALL_KEY.search(raw) and _ARGS_KEY.search(raw))
    value = None
    if raw.startswith("{"):
        try:
            value = _DIRECT_DECODER.decode(raw)
        except (ValueError, RecursionError):
            if marked:
                value = await _repair(raw, tools)
    if not isinstance(value, dict) or "tool_calls" not in value:
        if marked:
            raise _bad_batch()
        return None
    calls = value["tool_calls"]
    if value.keys() != {"tool_calls"} or not isinstance(calls, list) or not calls:
        raise _bad_batch()
    return calls


def _filled_slots(raw: str) -> bool:
    # Never let removing trailing commas turn {,} into {} or [,] into []. Ignore punctuation inside strings.
    end, previous = 0, ""
    while match := _TOKEN.match(raw, end):
        if match[1] == "," and previous in ("[", "{", ","):
            return False
        end, previous = match.end(), match[1]
    return end == len(raw)


async def _repair(raw: str, tools: list) -> dict:
    if tools and _filled_slots(raw):
        clean = _strip_commas(raw)
        if clean != raw:
            try:
                return _DIRECT_DECODER.decode(clean)
            except (ValueError, RecursionError):
                raise _bad_batch() from None
    if tools and len(raw) <= 4096:
        from ..settings import get_settings

        settings = get_settings()
        if settings.mlx_mode != "off":
            # Only the masked skeleton goes to MLX; the suggestion can veto, never supply, a separator.
            from ..mlx_repair import repair

            call = await repair(raw, tools, timeout=settings.mlx_timeout + 0.1)
            if call is not None:
                return {"tool_calls": [{"name": call.name, "arguments": call.arguments}]}
    raise _bad_batch()


def _identity(value: Any) -> Any:
    # JSON object order doesn't distinguish calls; booleans and numbers do, 1 and 1.0 don't.
    if isinstance(value, dict):
        return frozenset((key, _identity(item)) for key, item in value.items())
    if isinstance(value, list):
        return tuple(_identity(item) for item in value)
    return (bool, value) if isinstance(value, bool) else value


async def parse_answer(text: str, tools: list, *, turn_id: str, choice=None, parallel: bool = True) -> dict:
    """Parse only a completed answer. Validate every item before returning any of them."""
    catalog = _catalog(tools)
    mode, named = _selection(catalog, choice, parallel)
    if not isinstance(turn_id, str) or not turn_id.strip() or not _valid_strings(turn_id):
        raise ProviderError("invalid_turn_id", "A unique turn ID is required.", 400)
    if not isinstance(text, str) or not text.strip() or not _valid_strings(text):
        raise ProviderError("invalid_answer", "Expected a non-empty text answer.")
    calls = await _batch(text, tools if mode != "none" else [])
    if calls is None:
        if mode == "required":
            raise ProviderError("tool_call_required", "The answer did not contain a required tool call.")
        return {"role": "assistant", "content": text}
    if mode == "none" or not parallel and len(calls) > 1:
        raise ProviderError("invalid_tool_calls", "This turn does not allow these tool calls.")
    seen = set()
    result = []
    for index, call in enumerate(calls):
        if not isinstance(call, dict) or call.keys() != {"name", "arguments"}:
            raise _bad_batch()
        name, args = call["name"], call["arguments"]
        if not _name(name) or name not in catalog or named and name != named:
            raise ProviderError("invalid_tool_calls", "The answer called a function not offered this turn.")
        if not _object(args):
            raise _bad_batch()
        check_arguments(catalog[name][1], args)
        key = name, _identity(args)
        if key in seen:
            raise ProviderError("invalid_tool_calls", "Duplicate call in a tool batch.")
        seen.add(key)
        digest = hashlib.sha256(f"{turn_id}:{index}".encode()).hexdigest()
        result.append(ToolCall(name, args, "call_" + digest[:24]).to_openai())
    return {"role": "assistant", "content": None, "tool_calls": result}
