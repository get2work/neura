"""The native Code tool protocol for a scoped turn. Only a completed batch can leave the relay."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..providers.errors import ProviderError
from ..providers.protocol import _identity, decode_arguments, tool_instructions, validate_call, validate_messages

# A whole event (including one with no terminating newline), and all the tool fragments together.
MAX_BYTES = 4 * 1024 * 1024
MAX_CALLS = 128
_LOCAL = {"provider", "agent_id", "project_id", "idempotency_key", "prompt_cache_key", "prompt_cache_retention",
          "cache_control", "previous_response_id", "conversation_id", "parent_id", "metadata", "user", "session_id"}
_HEAD = {"id", "object", "model", "created", "system_fingerprint"}


def _unmarked(item: dict) -> dict:
    return {k: v for k, v in item.items() if k != "cache_control"}


def unmarked(body: dict) -> dict:
    """DashScope's ephemeral markers have no namespace. Don't even forward caller-supplied ones."""
    out = {key: value for key, value in body.items() if key not in _LOCAL}
    messages = []
    for message in body["messages"]:
        clean = _unmarked(message)
        if isinstance(clean.get("content"), list):
            clean["content"] = [_unmarked(p) if isinstance(p, dict) else p for p in clean["content"]]
        messages.append(clean)
    out["messages"] = messages
    if "tools" in out:
        out["tools"] = [_unmarked(t) for t in out["tools"]]
        for tool in out["tools"]:
            if "function" in tool:
                tool["function"] = _unmarked(tool["function"])
    return out


def _invalid() -> ProviderError:
    return ProviderError("invalid_tool_call", "Qwen Code returned an invalid, incomplete or disallowed tool batch.")


@dataclass
class _Call:
    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)

    def add(self, fragment: dict) -> None:
        if fragment.keys() - {"id", "index", "type", "function"} or fragment.get("type") not in (None, "function"):
            raise _invalid()
        ident, fn = fragment.get("id"), fragment.get("function")
        if ident is not None:
            if self.id or not isinstance(ident, str) or not ident.strip():
                raise _invalid()
            self.id = ident
        if not isinstance(fn, dict) or fn.keys() - {"name", "arguments"}:
            raise _invalid()
        name, arguments = fn.get("name"), fn.get("arguments")
        if name is not None:
            if not isinstance(name, str) or len(self.name) + len(name) > 64:
                raise _invalid()
            self.name += name
        if arguments is not None:
            if not isinstance(arguments, str):
                raise _invalid()
            self.arguments.append(arguments)


class CheckedReply:
    """One gateway attempt. Pass ordinary deltas on; withhold calls and terminal events until a clean EOF."""

    def __init__(self, body: dict) -> None:
        if type(body.get("n", 1)) is not int or body.get("n", 1) != 1:
            raise ProviderError("invalid_request", "Scoped Qwen Code requests require n=1.", 400)
        tools = body.get("tools", [])
        choice = body.get("tool_choice")
        self.parallel = body.get("parallel_tool_calls", True)
        # Validate declarations and selection, but never send text instructions to a native tool API.
        tool_instructions(tools, choice, self.parallel)
        validate_messages(body["messages"])
        self.tools = {t.get("function", t)["name"]: t for t in tools} if choice != "none" else {}
        self.named = choice["function"]["name"] if isinstance(choice, dict) else None
        self.required = choice == "required" or self.named is not None
        self.ids = {c["id"] for m in body["messages"] for c in m.get("tool_calls") or []}
        self.calls: dict[int, _Call] = {}
        self.size = 0
        self.done = False
        self.end: dict | None = None
        self.usage: dict | None = None

    def event(self, raw: bytes) -> dict | None:
        if len(raw) > MAX_BYTES:
            raise _invalid()
        data = [line[5:].strip() for line in raw.splitlines() if line.startswith(b"data:")]
        if not data:
            if any(line and not line.startswith(b":") for line in raw.splitlines()):
                raise _invalid()
            return None
        if self.done:
            raise _invalid()
        if data == [b"[DONE]"]:
            self.done = True
            return None
        try:
            event = decode_arguments(b"\n".join(data).decode())
        except (ProviderError, UnicodeError):
            raise _invalid() from None
        if event.get("error") is not None:
            error = event["error"]
            if not isinstance(error, dict):
                raise _invalid()
            return {"error": {k: error[k] for k in ("message", "code", "type") if isinstance(error.get(k), str)}}
        choices = event.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 1 or event.keys() & {"tool_calls", "function_call"}:
            raise _invalid()
        head = {k: v for k, v in event.items() if k in _HEAD and isinstance(v, (int, str))}
        usage = event.get("usage")
        if usage is not None and (not isinstance(usage, dict) or type(usage.get("completion_tokens", 0)) is not int):
            raise _invalid()
        if not choices:
            if usage is not None:
                self.usage = {**head, "choices": [], "usage": usage}
            return None
        choice = choices[0]
        if (self.end is not None or not isinstance(choice, dict) or type(choice.get("index", 0)) is not int
                or choice.get("index", 0) != 0 or choice.keys() & {"tool_calls", "function_call"}):
            raise _invalid()
        if "message" in choice:
            if "delta" in choice:
                raise _invalid()
            choice["delta"] = choice.pop("message")
        part = choice.get("delta", {})
        if (not isinstance(part, dict) or part.get("function_call") is not None
                or part.get("role") not in (None, "", "assistant")):
            raise _invalid()
        calls = part.pop("tool_calls", None)
        if calls is not None:
            self._add(calls, len(raw))
        reason = choice.get("finish_reason")
        if reason is not None:
            if not isinstance(reason, str):
                raise _invalid()
            self.end = {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}
            if usage is not None:
                self.end["usage"] = usage
        elif usage is not None:
            head["usage"] = usage
        delta = {k: part[k] for k in ("role", "content", "reasoning_content", "refusal") if k in part}
        if any(value is not None and not isinstance(value, str) for value in delta.values()):
            raise _invalid()
        return {**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]} if delta else None

    def _add(self, calls: Any, size: int) -> None:
        self.size += size
        if not isinstance(calls, list) or self.size > MAX_BYTES:
            raise _invalid()
        for fragment in calls:
            if not isinstance(fragment, dict):
                raise _invalid()
            index = fragment.get("index")
            if index is None:
                if not fragment.get("id") and len(self.calls) > 1:
                    raise _invalid()  # an unindexed continuation would be ambiguous
                index = len(self.calls) if fragment.get("id") else 0
            if type(index) is not int or not 0 <= index < MAX_CALLS:
                raise _invalid()
            self.calls.setdefault(index, _Call()).add(fragment)

    def finish(self) -> list[dict]:
        reason = self.end["choices"][0]["finish_reason"] if self.end else None
        if (self.required and not self.calls or bool(self.calls) != (reason == "tool_calls")
                or reason == "function_call" or not self.parallel and len(self.calls) > 1):
            raise _invalid()
        events = []
        if self.calls:
            assert self.end is not None
            batch = []
            seen = set()
            for index, call in sorted(self.calls.items()):
                if (index != len(batch) or not call.id or call.id in self.ids or call.name not in self.tools
                        or self.named and call.name != self.named):
                    raise _invalid()
                self.ids.add(call.id)
                raw = "".join(call.arguments)
                arguments = decode_arguments(raw)
                validate_call(self.tools[call.name], arguments)
                key = call.name, _identity(arguments)
                if key in seen:
                    raise _invalid()
                seen.add(key)
                batch.append({"index": index, "id": call.id, "type": "function",
                              "function": {"name": call.name, "arguments": raw}})
            head = {k: v for k, v in self.end.items() if k in _HEAD}
            events.append({**head, "choices": [{"index": 0, "delta": {"tool_calls": batch}, "finish_reason": None}]})
        return events + [e for e in (self.end, self.usage) if e is not None]
