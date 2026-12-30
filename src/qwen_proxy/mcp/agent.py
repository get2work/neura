"""The agent loop over /v1/chat/completions and MCP tools (spec §9).

Public API: AgentResult, Agent. Extra public names: DENIED, NOT_ALLOWED, MAX_RESULT_CHARS,
TOOL_WARNING_COUNT, HttpStatusError, truncate, api_base, post_json, request_json, model_error,
catalog_ids, local_model_error, local_failure.

The loop talks to a running qwen-proxy over HTTP only; it never imports the client.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from ..contracts import new_call_id
from ..providers.errors import ProviderError
from ..providers.protocol import _identity, decode_arguments, validate_call
from ..providers.scope import local_model, retired_model
from .manager import McpManager, ToolInfo

log = logging.getLogger(__name__)

MAX_RESULT_CHARS = 20_000
TOOL_WARNING_COUNT = 60
DEFAULT_HTTP_TIMEOUT = 300.0
CATALOG_TIMEOUT = 20.0

DENIED = (
    "The user declined to run this tool call. Do not try it again; "
    "carry on without it, or explain what you would need."
)
NOT_ALLOWED = (
    "This tool needs the user's approval and nobody can approve it in this session, "
    "so it was not run. Carry on without it."
)

Approver = Callable[[ToolInfo, dict], Any]
"""``approver(tool, arguments)`` -> ``"run" | "deny" | "always"`` (may be async)."""
HttpPost = Callable[[str, dict], Awaitable[dict]]


@dataclass
class AgentResult:
    """How a run ended. ``stopped`` is ``final``, ``max_steps`` or ``error`` (see ``error``)."""

    answer: str
    calls: list[str]
    steps: int
    stopped: str
    error: str | None = None
    used_servers: set[str] = field(default_factory=set)


def truncate(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    """Cut ``text`` to ``limit`` chars with a note saying how much was kept."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... truncated: showing {limit} of {len(text)} characters]"


def api_base(url: str) -> str:
    """``http://host:port`` or ``.../v1`` -> ``.../v1`` without a trailing slash."""
    base = url.rstrip("/")
    return base if base.endswith("/v1") else base + "/v1"


class HttpStatusError(Exception):
    """A non-2xx answer from qwen-proxy, with its OpenAI error message when there is one."""

    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.code = code


async def post_json(url: str, payload: dict, *, timeout: float = DEFAULT_HTTP_TIMEOUT) -> dict:
    """POST JSON with aiohttp; raise :class:`HttpStatusError` on a non-2xx status."""
    return await request_json("POST", url, payload, timeout=timeout, allow_redirects=False)


async def request_json(method: str, url: str, payload: dict | None = None, *,
                       timeout: float = DEFAULT_HTTP_TIMEOUT, allow_redirects: bool = True) -> dict:
    """Send a JSON request with aiohttp and return the JSON object answered.

    Raises :class:`HttpStatusError` on a non-2xx status, aiohttp/OS errors when the
    server is unreachable, ``asyncio.TimeoutError`` past ``timeout``.
    """
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.request(method, url, json=payload, allow_redirects=allow_redirects) as response:
            text = await response.text()
            try:
                body = json.loads(text) if text else {}
            except json.JSONDecodeError:
                body = {}
            if response.status >= 300:
                error = body.get("error") if isinstance(body, dict) else None
                message = error.get("message") if isinstance(error, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                raise HttpStatusError(response.status, message or text[:300] or response.reason or "", code)
            if not isinstance(body, dict):
                raise HttpStatusError(response.status, "answer is not a JSON object")
            return body


def _short(arguments: Any, limit: int = 120) -> str:
    text = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _answer(body: dict) -> tuple[str, list]:
    choice = body["choices"][0]
    message = choice["message"]
    if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
        raise ValueError("malformed answer")
    content = message.get("content")
    calls = message.get("tool_calls")
    if ((content is not None and not isinstance(content, str))
            or (calls is not None and not isinstance(calls, list))):
        raise ValueError("malformed answer")
    expected = "tool_calls" if calls else "stop"
    if (any(part.get("error") is not None or part.get("partial") for part in (body, choice, message))
            or message.get("function_call") or choice.get("finish_reason", expected) != expected):
        raise ValueError("incomplete answer")
    return content or "", calls or []


def model_error(model: object) -> str | None:
    """Reject retired and malformed provider ids before any catalog lookup."""
    if not isinstance(model, str) or not model.strip():
        return "model is required"
    if retired_model(model) or model.strip().lower().startswith("gemini"):
        return "unknown model. See list_qwen_models."
    if local_model(model) and not re.fullmatch(r"local/[a-z0-9._-]+", model):
        return "Use the exact local/<slug> model id from list_qwen_models."
    return None


def catalog_ids(body: dict) -> list[str]:
    cards = body.get("data") if isinstance(body, dict) else None
    if not isinstance(cards, list) or body.get("error") is not None or body.get("partial"):
        return []
    ids = []
    for card in cards:
        if not isinstance(card, dict) or model_error(card.get("id")):
            continue
        model = card["id"]
        if model.startswith("local/") == (card.get("owned_by") == "local"):
            ids.append(model)
    return ids


def local_failure(model: str, exc: Exception) -> str:
    if isinstance(exc, TimeoutError):
        detail = "request timed out"
    elif isinstance(exc, (KeyError, IndexError, TypeError)):
        detail = "malformed answer"
    else:
        detail = str(exc) or type(exc).__name__
    return f"{model}: {detail.rstrip('.')}. Check delivery before retrying."


async def local_model_error(api: str, model: str, http: Callable[..., Awaitable[dict]] | None = None) -> str | None:
    """Never accept a stale mixed catalog or send a local prompt unchecked."""
    url = api + "/models?provider=local"
    try:
        if http is None:
            body = await request_json("GET", url, timeout=CATALOG_TIMEOUT, allow_redirects=False)
        else:
            body = await http("GET", url, None, CATALOG_TIMEOUT)
    except Exception as exc:
        return f"Cannot check the local model catalog: {str(exc) or type(exc).__name__}. No prompt was sent."
    if model not in catalog_ids(body):
        return f"Local model {model!r} is not active. Check the local model settings and list_qwen_models."
    return None


@dataclass
class _Call:
    id: str
    name: str
    raw: str
    arguments: dict | None
    decision: str = ""
    result: str = ""
    seconds: float = 0.0

    @cached_property
    def key(self) -> tuple[str, Any]:
        return self.name, self.raw if self.arguments is None else _identity(self.arguments)

    @classmethod
    def parse(cls, item: dict) -> _Call:
        if not isinstance(item, dict) or item.get("type", "function") != "function":
            raise ValueError("malformed tool call")
        fn = item["function"]
        name, raw = fn["name"], fn["arguments"]
        cid = item.get("id")
        if not isinstance(name, str) or not name.strip() or cid is not None and not isinstance(cid, str):
            raise ValueError("malformed tool call")
        if not isinstance(raw, (dict, str)) or isinstance(raw, str) and not raw.strip():
            raise ValueError("missing tool arguments")
        try:
            args = decode_arguments(raw)
        except ProviderError:
            args = None
        cid = cid if cid and cid.strip() else new_call_id()
        return cls(cid, name, raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False), args)

    def wire(self) -> dict:
        return {"id": self.id, "type": "function", "function": {"name": self.name, "arguments": self.raw}}


class _History:
    """IDs, denials and failures are final for a run. A new turn with new IDs may re-read a success.

    Without a provider turn ID, treat identical batches as replays regardless of call order.
    """

    def __init__(self) -> None:
        self.ids: dict[str, _Call] = {}
        self.turns: dict[tuple, dict[tuple[str, Any], _Call]] = {}
        self.refused: dict[tuple[str, Any], _Call] = {}

    def batch(self, body: dict, items: list) -> list[tuple[_Call, _Call]]:
        """Pair each wire call with its single execution, checking the entire batch first."""
        unique: dict[str, _Call] = {}
        for item in items:
            call = _Call.parse(item)
            previous = unique.setdefault(call.id, call)
            if previous.key != call.key or self.ids.get(call.id, call).key != call.key:
                raise ValueError("tool call id reused with different name or arguments")

        keys = frozenset(c.key for c in unique.values())
        if body.get("conversation_id") and body.get("parent_id"):
            turn = ("parent", body["conversation_id"], body["parent_id"])
        elif body.get("id"):
            turn = ("completion", body["id"])
        else:
            turn = ("batch", keys)
        sources = self.turns.setdefault(turn, {})
        if sources and sources.keys() != keys:
            raise ValueError("turn id reused with different calls")
        for call in unique.values():
            if call.id in self.ids:
                sources[call.key] = self.ids[call.id]

        batch = []
        for call in unique.values():
            source = sources.setdefault(call.key, self.refused.get(call.key, call))
            # Even a replay needs a unique link in OpenAI message history.
            if call.id in self.ids:
                call.id = new_call_id()
            self.ids[call.id] = source
            batch.append((call, source))
        return batch


class Agent:
    """Runs a task: ask the model, run the tool calls it makes, feed results back, repeat.

    Each tool call is decided as ``always`` (approved for the session), ``auto``
    (``allow_all``, an ``allowed`` grant, or the server's autoApprove), ``not_allowed``
    (no approver), or whatever the approver answers. Without an approver only auto
    tools are offered to the model.
    """

    def __init__(
        self,
        manager: McpManager,
        *,
        base_url: str,
        model: str,
        approver: Approver | None = None,
        allow_all: bool = False,
        allowed: Sequence[str] = (),
        max_steps: int = 10,
        on_event: Callable[[str, dict], None] | None = None,
        http: HttpPost | None = None,
    ) -> None:
        self.manager = manager
        self.api = api_base(base_url)
        self.url = self.api + "/chat/completions"
        self.model = model
        self.approver = approver
        self.allow_all = allow_all
        self.allowed = set(allowed)
        self.max_steps = max(1, int(max_steps))
        self.on_event = on_event
        self._http = http
        self._always: set[str] = set()

    def is_auto(self, tool: ToolInfo) -> bool:
        """Runs without asking."""
        return self.allow_all or tool.name in self.allowed or tool.auto_approve

    def offered(self) -> list[ToolInfo]:
        """Tools the model sees: all runnable ones with an approver, else only auto ones."""
        tools = self.manager.tools()
        return tools if self.approver is not None else [t for t in tools if self.is_auto(t)]

    def _emit(self, kind: str, data: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, data)
            except Exception:
                log.exception("agent event handler failed")

    async def _decide(self, tool: ToolInfo, arguments: dict) -> str:
        if tool.name in self._always:
            return "always"
        if self.is_auto(tool):
            return "auto"
        if self.approver is None:
            return "not_allowed"
        answer = self.approver(tool, deepcopy(arguments))
        if inspect.isawaitable(answer):
            answer = await answer
        answer = str(answer or "deny").lower()
        if answer == "always":
            self._always.add(tool.name)
            return "always"
        return "run" if answer == "run" else "deny"

    async def run(self, task: str, *, system: str | None = None) -> AgentResult:
        """Loop until a final answer, ``max_steps`` or a failed completion."""
        if error := model_error(self.model):
            return AgentResult("", [], 0, "error", error)
        model = self.model.strip()
        local = model.startswith("local/")
        provider = model if local else "Qwen"
        # An injected transport owns discovery; QwenTools checks before starting MCP servers.
        post = self._http
        if post is None:
            if local and (error := await local_model_error(self.api, model)):
                return AgentResult("", [], 0, "error", error)
            post = post_json
        offered = self.offered()
        tools = self.manager.tools()
        by_name = {t.name: t for t in tools}
        if len(by_name) != len(tools):
            return AgentResult("", [], 0, "error", "ambiguous MCP tool names")
        if len(offered) > TOOL_WARNING_COUNT:
            log.warning("%d tools offered to %s; more than %d makes tool choice unreliable",
                        len(offered), provider, TOOL_WARNING_COUNT)
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": task})
        payload_tools = [t.to_openai() for t in offered]
        calls: list[str] = []
        used: set[str] = set()
        last_text = ""
        agent_id = uuid.uuid4().hex
        history = _History()

        for step in range(1, self.max_steps + 1):
            self._emit("llm", {"step": step})
            payload: dict[str, Any] = {"model": model, "messages": list(messages), "stream": False,
                                       "agent_id": agent_id}
            if payload_tools:
                payload["tools"] = payload_tools
            try:
                body = await post(self.url, payload)
                content, items = _answer(body)
                batch = history.batch(body, items) if items else []
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if local:
                    error = local_failure(model, exc)
                else:
                    error = str(exc) if not isinstance(exc, (KeyError, IndexError, TypeError)) else "malformed answer"
                return AgentResult(last_text, calls, step, "error", error or type(exc).__name__, used)
            if not batch:
                if not content.strip():
                    return AgentResult("", calls, step, "error", f"{provider} returned an empty answer", used)
                self._emit("final", {"answer": content})
                return AgentResult(content, calls, step, "final", None, used)
            if content.strip():
                last_text = content
                self._emit("text", {"text": content})
            assistant = {"role": "assistant", "content": content or None,
                         "tool_calls": [call.wire() for call, _ in batch]}
            reasoning = body["choices"][0]["message"].get("reasoning_content")
            if local and isinstance(reasoning, str) and reasoning:
                assistant["reasoning_content"] = reasoning
            messages.append(assistant)
            # Check replays too: a repeated invalid call still invalidates its new siblings.
            for call, _ in batch:
                self._validate(call, by_name.get(call.name), offered)
            rejected = any(call.decision for call, _ in batch)
            pending = []
            for call, source in batch:
                if call is not source or call.decision:
                    continue
                if rejected:
                    call.decision = "skipped"
                    call.result = "Error: not run because another call in this batch was invalid or not offered."
                elif await self._approve(call, by_name[call.name]):
                    pending.append(call)
                    used.add(by_name[call.name].server)
            if pending:
                await self._execute(pending)
            for call, source in batch:
                result = source.result
                error = result.startswith("Error: ")
                if source.decision != "skipped" and (error or source.decision in ("deny", "not_allowed")):
                    history.refused[call.key] = source
                decision = source.decision if call is source else "replay"
                self._emit("result", {"name": call.name, "chars": len(result), "seconds": call.seconds, "error": error})
                calls.append(f"{call.name}({_short(call.raw)}) - {decision}, {len(result)} chars, "
                             f"{call.seconds:.1f} s" + (", error" if error else ""))
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
        return AgentResult(last_text, calls, self.max_steps, "max_steps", None, used)

    @staticmethod
    def _validate(call: _Call, tool: ToolInfo | None, offered: Sequence[ToolInfo]) -> None:
        if call.arguments is None:
            call.decision = "bad_arguments"
            call.result = "Error: the arguments are not a valid JSON object. Call the tool again with valid JSON."
        elif tool is None:
            call.decision = "unknown"
            available = ", ".join(t.name for t in offered) or "none"
            call.result = truncate(f"Error: there is no tool named {call.name!r}. Available tools: {available}")
        elif tool not in offered:
            call.decision = "not_allowed"
            call.result = NOT_ALLOWED
        else:
            try:
                validate_call(tool.to_openai(), call.arguments)
            except ProviderError as exc:
                call.decision = "bad_arguments"
                call.result = truncate(f"Error: {exc}")

    async def _approve(self, call: _Call, tool: ToolInfo) -> bool:
        assert call.arguments is not None
        call.decision = await self._decide(tool, call.arguments)
        self._emit("call", {"name": call.name, "arguments": deepcopy(call.arguments), "decision": call.decision})
        if call.decision == "deny":
            call.result = DENIED
        elif call.decision == "not_allowed":
            call.result = NOT_ALLOWED
        else:
            return True
        return False

    async def _execute(self, pending: list[_Call]) -> None:
        # Prompt serially, run only approved calls concurrently, return in wire order.
        slots = asyncio.Semaphore(4)

        async def run(call: _Call) -> None:
            async with slots:
                started = time.monotonic()
                assert call.arguments is not None
                try:
                    call.result = truncate(await self.manager.call(call.name, call.arguments))
                except Exception as exc:
                    call.result = truncate(f"Error: {str(exc) or type(exc).__name__}")
                call.seconds = time.monotonic() - started

        tasks = [asyncio.create_task(run(c)) for c in pending]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
