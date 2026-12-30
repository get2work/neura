"""Qwen's request-local conversation identity, inherited by the stream and its child tasks."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import unquote

from ..contracts import ChatRequest, ToolCallsEvent
from ..errors import InvalidRequest
from ..projects import check_project_name
from .errors import ProviderError


@dataclass(frozen=True)
class _Scope:
    agent: str
    project: str
    idempotency_key: str | None
    turn: str = ""
    native_project: str = ""


_current: ContextVar[_Scope] = ContextVar("qwen_scope", default=_Scope("", "", None))


@contextmanager
def request_scope(agent: str, project: str, idempotency_key: str | None) -> Iterator[None]:
    """One dispatch. An idempotency key identifies one send, never the next turn of its conversation."""
    token = _current.set(_Scope(agent.strip(), project.strip(), idempotency_key))
    try:
        yield
    finally:
        _current.reset(token)


def scoped() -> bool:
    here = _current.get()
    return bool(here.agent or here.project)


_LOCAL = re.compile(r"(?:^|[/\\:])\s*local(?=$|[^a-z0-9_])", re.I)


def local_model(model: str) -> bool:
    """Reserve local names even behind a Qwen alias, Code prefix or malformed separator."""
    # Only a valid, literal @project can hide a colon like the one in dev:local.
    base, _, project = model.partition("@")
    if project and base.strip():
        with suppress(ValueError):
            check_project_name(project)
            model = base
    return bool(_LOCAL.search(unquote(model)))


def retired_model(model: str) -> bool:
    # Never treat a retired provider prefix as a catalog ID, even behind qwen/ or code/.
    return any(part.strip().lower() == "gemini" for part in model.partition("@")[0].split("/")[:-1])


def check_id(value: Any) -> None:
    if isinstance(value, str) and value.strip().lower().startswith(("gemini-", "local-", "local/", "local:")):
        raise InvalidRequest("This conversation or parent ID cannot be used with Qwen")


def check_ids(conversation_id: str | None, parent_id: str | None) -> None:
    check_id(conversation_id)
    check_id(parent_id)
    if parent_id and not conversation_id and scoped():
        raise InvalidRequest("parent_id requires conversation_id")


def _digest(*parts: Any) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _instructions(messages: Sequence[Mapping[str, Any]]) -> list:
    return [(i, m) for i, m in enumerate(messages) if m.get("role") in ("system", "developer")]


def bind_turn(model: str, chat_type: str, tools: list | None, messages: list, *, project: str = "") -> None:
    """Before rotation, when the project has a name but no account-specific id yet."""
    if scoped():
        from ..settings import get_settings

        turn = _digest(model, chat_type, tools or [], project, _instructions(messages), get_settings().prompt_style)
        _current.set(replace(_current.get(), turn=turn, native_project=project))


def native_project() -> str:
    return _current.get().native_project


def affinity(messages: Sequence[Mapping[str, Any]]) -> str:
    if not scoped():
        return ""
    here = _current.get()
    return _digest("qwen", here.agent, here.project, here.turn, _instructions(messages))


def cache_seed(request: ChatRequest, account: str | None) -> str:
    """Include the actual account/project even on the way to a handoff or a smaller model."""
    from ..payload import prompt_style
    from ..settings import get_settings

    style = prompt_style(request)
    return _digest(affinity(request.messages), account, request.project_id, request.preface, request.model,
                   request.chat_type, request.reasoning_effort, request.thinking_mode, request.tools or [],
                   style, get_settings().title_skip if style == "user" else None)


def validate_calls(request: ChatRequest, event: ToolCallsEvent) -> None:
    from ..tools import _function
    from .protocol import _identity, validate_call

    if not event.calls:
        raise ProviderError("invalid_tool_calls", "Qwen returned an empty tool batch.")
    ids, seen = set(), set()
    for call in event.calls:
        offered = [tool for tool in request.tools or () if isinstance(tool, dict) and _function(tool).get("name") == call.name]
        if len(offered) != 1 or not call.id or call.id in ids:
            raise ProviderError("invalid_tool_call", "Qwen returned an unknown or ambiguous tool call")
        validate_call(offered[0], call.arguments)
        key = call.name, _identity(call.arguments)
        if key in seen:
            raise ProviderError("invalid_tool_calls", "Duplicate call in a tool batch.")
        seen.add(key)
        ids.add(call.id)
