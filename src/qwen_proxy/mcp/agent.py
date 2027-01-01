"""The agent loop over /v1/chat/completions and MCP tools (spec §9).

Public API: AgentResult, Agent. Extra public names: DENIED, NOT_ALLOWED, MAX_RESULT_CHARS,
TOOL_WARNING_COUNT, HttpStatusError, truncate, api_base, post_json, request_json, model_error,
catalog_ids, local_model_error, local_failure.

The loop talks to a running qwen-proxy over HTTP only; it never imports the client.
With ``hosts`` it asks there whose Qwen a reply came from: the calls of a paired device's run on that device.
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
HOST_TIMEOUT = 20.0
_HOST_CALLS = 700.0  # a device gives one call 600 s, and four run at once

DENIED = (
    "The user declined to run this tool call. Do not try it again; "
    "carry on without it, or explain what you would need."
)
NOT_ALLOWED = (
    "This tool needs the user's approval and nobody can approve it in this session, "
    "so it was not run. Carry on without it."
)
MOVED = (
    " Tools run on more than one computer in this task. From here on each result names its own: files, paths, repositories "
    "and running programs may differ between them, and the next call may run on another one."
)
_closing: set[asyncio.Task[None]] = set()
_BREAKS = re.compile("[\x7f-\x9f\u2028\u2029]")  # what JSON lets through, in a paired device's arguments

Approver = Callable[[ToolInfo, dict], Any]
"""``approver(tool, arguments)`` -> ``"run" | "deny" | "always"`` (may be async)."""
HttpPost = Callable[[str, dict], Awaitable[dict]]
HostPost = Callable[[str, dict, float], Awaitable[dict]]
"""``hosts(url, payload, timeout)`` -> the JSON answer of ``/v1/node_tools/...``."""


@dataclass
class AgentResult:
    """How a run ended. ``stopped`` is ``final``, ``max_steps`` or ``error`` (see ``error``). ``hosts``: how many calls ran on
    each computer, when a paired device could have taken them; ``moved``: one did; ``skipped``: which did not, and why."""

    answer: str
    calls: list[str]
    steps: int
    stopped: str
    error: str | None = None
    used_servers: set[str] = field(default_factory=set)
    hosts: dict[str, int] = field(default_factory=dict)
    moved: bool = False
    skipped: list[str] = field(default_factory=list)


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


def own_provider(model: str) -> str | None:
    """The provider of a model that is not Qwen's."""
    prefix, slash, _ = model.partition("/")
    return prefix if slash and prefix in ("local", "freebuff") else None


def catalog_ids(body: dict) -> list[str]:
    cards = body.get("data") if isinstance(body, dict) else None
    if not isinstance(cards, list) or body.get("error") is not None or body.get("partial"):
        return []
    ids = []
    for card in cards:
        if not isinstance(card, dict) or model_error(card.get("id")):
            continue
        model = card["id"]
        owner = card.get("owned_by")
        if own_provider(model) == (owner if owner in ("local", "freebuff") else None):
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
    """Never accept a stale mixed catalog or send a local prompt unchecked. For Freebuff too, which is asked for without Qwen."""
    if own_provider(model) == "freebuff":
        return await _freebuff_error(api, model, http)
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


async def _freebuff_error(api: str, model: str, http: Callable[..., Awaitable[dict]] | None) -> str | None:
    url = api + "/models?provider=freebuff"
    try:
        body = await (request_json("GET", url, timeout=CATALOG_TIMEOUT, allow_redirects=False) if http is None
                      else http("GET", url, None, CATALOG_TIMEOUT))
    except Exception as exc:
        return f"Cannot use {model}: {str(exc) or type(exc).__name__}. Is Freebuff switched on? No prompt was sent."
    base, at, project = model.partition("@")
    if base not in catalog_ids(body) or at and not project:
        return f"Unknown Freebuff model {model!r}. No prompt was sent."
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
    host: str = ""  # set once a paired device ran a call of this run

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


def _unknown(exc: Exception) -> str:
    import aiohttp

    from ..terminal import product

    if isinstance(exc, (OSError, aiohttp.ClientError)) and not isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return f"the connection to {product()} was lost. Nothing was run again."
    return str(exc) or type(exc).__name__


class _Hosts:
    """The computers of one run. The server knows which reply came from which; the loop knows which calls are alike."""

    def __init__(self, post: HostPost, api: str, run: str) -> None:
        self._post, self._url, self._run = post, api + "/node_tools/", run
        self._alike: dict[tuple[str, Any], str] = {}
        self.counts: dict[str, int] = {}
        self.moved = False
        self.told = 0  # replies that ran nothing, as the model first had to hear where its tools run now
        self.skipped: list[str] = []
        self.lost: str | None = None

    async def open(self, tools: Sequence[ToolInfo]) -> bool:
        """False when the server does not take the run: then nobody can say where a reply came from, and no call is run."""
        from ..nodes.wire import tool_fingerprint

        try:
            rows = [{"name": t.name, "server": t.server, "tool": t.tool, "fp": tool_fingerprint(t.server, t.tool, t.schema)}
                    for t in tools]
            await self._post(self._url + "run", {"run": self._run, "tools": rows}, HOST_TIMEOUT)
        except Exception as exc:
            log.warning("the tool run could not be registered, so no tool can run in it: %s", exc)
            return False
        return True

    async def place(self, calls: list[_Call]) -> list[_Call]:
        """Run the calls of a paired device there. Returns those to run here. After ``lost`` nothing more may run."""
        started = time.monotonic()
        names = ", ".join(call.name for call in calls)
        rows = [{"id": call.id, "same": self._alike.get(call.key)} for call in calls]
        try:
            answer = await self._post(self._url + "calls", {"run": self._run, "calls": rows}, _HOST_CALLS * (1 + len(calls) // 4))
            host, here, refused = answer["host"], answer["here"], answer["refused"]
            results, unknown = answer["results"], answer["unknown"]
            self.moved = self.moved or answer["moved"] is True
            self.told += answer["told"] is True
            given = answer["given"]
        except Exception as exc:
            known = isinstance(exc, HttpStatusError) and 400 <= exc.status < 500  # refused before anything was called
            self.lost = (f"{names} was not run: {exc.message}" if known else
                         f"Whether {names} ran, and on which computer, is unknown: {_unknown(exc)}")
            for call in calls:
                call.decision, call.result = "lost", f"Error: {self.lost}"
            return []
        mine = []
        for call in calls:
            if call.id in refused:
                call.decision, call.result = "not run", str(refused[call.id])
                if call.id in given:
                    self._alike.setdefault(call.key, call.id)
                continue
            self._alike.setdefault(call.key, call.id)
            self.counts[host or here] = self.counts.get(host or here, 0) + 1
            call.host = (host or here) if self.moved else ""
            if host is None:
                mine.append(call)
                continue
            call.seconds = time.monotonic() - started
            if call.id in results:
                call.result = results[call.id]["text"]
            else:
                call.decision = "outcome unknown"
                call.result = f"Error: whether it ran on {host} is unknown"
                self.lost = (f"Whether {call.name} ran on {host} is unknown: {unknown.get(call.id, 'no answer')}. "
                             f"Look there before you ask for it again.")
        return mine

    async def close(self) -> None:
        try:
            self.skipped = list((await self._post(self._url + "end", {"run": self._run}, HOST_TIMEOUT))["skipped"])
        except Exception as exc:
            log.info("the end of a tool run was not told: %s", exc)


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
        hosts: HostPost | None = None,
        nodes: Callable[[], bool] | None = None,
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
        self._hosts = hosts
        self._nodes = nodes  # whether replies can come from paired devices now; read in a thread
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
        """Loop until a final answer, ``max_steps``, a failed completion or a call on a paired device whose outcome is unknown."""
        agent_id = uuid.uuid4().hex
        hosts = None
        if self._hosts is not None and (offered := self.offered()):
            hosts = _Hosts(self._hosts, self.api, agent_id)
            hosts = hosts if await hosts.open(offered) else None
        try:
            result = await self._loop(task, system, agent_id, hosts)
        except BaseException:
            if hosts is not None:
                # The one who asked is gone; the devices still hear that the run is over.
                closing = asyncio.create_task(hosts.close())
                _closing.add(closing)
                closing.add_done_callback(_closing.discard)
            raise
        if hosts is not None:
            await hosts.close()
            result.hosts, result.moved, result.skipped = hosts.counts, hosts.moved, hosts.skipped
        return result

    async def _loop(self, task: str, system: str | None, agent_id: str, hosts: _Hosts | None) -> AgentResult:
        if error := model_error(self.model):
            return AgentResult("", [], 0, "error", error)
        model = self.model.strip()
        local = model.startswith("local/")
        own = own_provider(model) is not None
        provider = model if own else "Qwen"
        # An injected transport owns discovery; QwenTools checks before starting MCP servers.
        post = self._http
        if post is None:
            if own and (error := await local_model_error(self.api, model)):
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
        history = _History()
        labelled = False

        step, most = 0, self.max_steps
        while step < most:
            step += 1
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
                if own:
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
            lost = None
            if pending and hosts is not None:
                pending = await hosts.place(pending)
                lost = hosts.lost
            elif pending and (self._hosts is not None or self._nodes is not None and await asyncio.to_thread(self._nodes)):
                # Not registered, or devices came in use since it began: this reply can be one of theirs.
                lost = ("it is not known which computer asked for " + ", ".join(call.name for call in pending)
                        + ", so nothing was run. Start the task again.")
                for call in pending:
                    call.decision, call.result = "lost", f"Error: {lost}"
                pending = []
            if pending:
                await self._execute(pending)
            for call, source in batch:
                result = source.result
                error = result.startswith("Error: ")
                if source.decision not in ("skipped", "not run") and (error or source.decision in ("deny", "not_allowed")):
                    history.refused[call.key] = source
                decision = source.decision if call is source else "replay"
                self._emit("result", {"name": call.name, "chars": len(result), "seconds": call.seconds, "error": error})
                on = f" on {source.host}" if source.host else ""
                asked = _short(call.raw if hosts is None else _BREAKS.sub(" ", call.raw))
                calls.append(f"{call.name}({asked}){on} - {decision}, {len(result)} chars, "
                             f"{call.seconds:.1f} s" + (", error" if error else ""))
                if source.host:
                    result = f"[ran on {source.host}]{'' if labelled else MOVED}\n{result}"
                    labelled = True
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
            if lost is not None:
                return AgentResult(last_text, calls, step, "error", lost, used)
            if hosts is not None:  # a move takes no step from the task, but moves without end do end
                most = self.max_steps + min(hosts.told, self.max_steps)
        return AgentResult(last_text, calls, step, "max_steps", None, used)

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
