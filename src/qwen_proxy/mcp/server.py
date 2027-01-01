"""The tools served to MCP clients at /mcp (spec §10).

Public API: QwenTools, ToolError, TOOL_SPECS,
build_model_id, base_model, explain, build_server.

Exposes ``ask_qwen``, ``list_qwen_models`` and ``qwen_agent`` to an MCP client (Claude
Code, Cursor...). Both Qwen and local models use the running proxy's HTTP API.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from ..contracts import DEFAULT_MODEL
from ..errors import ConfigError
from ..models import parse_model_id
from ..settings import get_settings
from ..terminal import product, program
from .agent import (CATALOG_TIMEOUT, Agent, AgentResult, HttpStatusError, _answer, api_base, catalog_ids,
                    local_failure, local_model_error, model_error, own_provider, request_json)
from .config import config_path, load_servers, log_path_for
from .manager import McpManager

log = logging.getLogger("qwen_proxy.mcp.server")

CATALOG_TTL = 60.0
MAX_AGENT_STEPS = 50
_paired_agent = ContextVar("paired_agent", default=False)

HttpFn = Callable[[str, str, "dict | None", float], Awaitable[dict]]
"""``http(method, url, payload, timeout)`` -> decoded JSON object."""


class ToolError(Exception):
    """A tool failure, returned to the MCP client as an error result with this text."""


# ---------------------------------------------------------------------------
# Model ids


def _split_project(model: str) -> tuple[str, str | None]:
    base, sep, project = model.partition("@")
    return base, (project if sep else None)


def base_model(model: str) -> str:
    """Strip Qwen suffixes and projects, never parts of a local id."""
    return model if model.startswith("local/") else parse_model_id(model).base


def build_model_id(model: str, *, thinking: bool = False, search: bool = False) -> str:
    """``model`` plus ``-search`` and/or ``-thinking``, never doubled; ``@project`` stays last."""
    if error := model_error(model):
        raise ToolError(error)
    if own_provider(model):
        if thinking or search:
            raise ToolError("thinking and search are Qwen-only flags. Use the exact "
                            + ("local model id" if model.startswith("local/") else "Freebuff model id") + " without flags.")
        return model
    base, project = _split_project(model.strip())
    while True:
        low = base.lower()
        if low.endswith("-thinking"):
            base, thinking = base[: -len("-thinking")], True
        elif low.endswith("-search"):
            base, search = base[: -len("-search")], True
        else:
            break
    if not base.strip():
        raise ToolError("model is required")
    model_id = base + ("-search" if search else "") + ("-thinking" if thinking else "")
    return model_id + (f"@{project}" if project else "")


# ---------------------------------------------------------------------------
# Errors for the calling agent


def _is_unreachable(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, OSError)):
        return True
    return any(c.__module__.startswith("aiohttp") and "Connect" in c.__name__ for c in type(exc).__mro__)


def explain(exc: BaseException, *, root: str, timeout: float) -> str:
    """A message the calling agent can act on."""
    if isinstance(exc, ToolError):
        return str(exc)
    name = product()
    if isinstance(exc, HttpStatusError):
        message = exc.message or ""
        if exc.code == "qwen_blocked":
            return (f"Qwen is blocking requests from {name}'s browser for now (a hard block on its captcha). "
                    f"Retry this call later; {name} answers at once until the block ends.")
        if exc.status == 503 or exc.code == "captcha_required" or "captcha" in message.lower():
            return (f"Qwen is showing a captcha. A human must solve it in the Chrome window {name} uses "
                    f"(or run `{program()} warmup`), then retry this call.")
        if exc.status == 401:
            return (f"Qwen refused the login (401). Log in to chat.qwen.ai in {name}'s Chrome window, "
                    f"or set a fresh QWEN_API_KEY and restart {name}.")
        if exc.status == 429:
            # Of a group of accounts (rotation.verdict, code_moving): which are out, and why.
            each = f" {message}" if re.search(r"; (no account of|nor can Qwen Code) ", message) else ""
            return "Qwen is rate limiting requests (429). Wait a minute, then retry." + each
        if exc.status == 504:
            return (f"Qwen did not answer in time (504). Retry; if it keeps happening, check {name}'s "
                    "Chrome window for a captcha.")
        return f"{name} answered HTTP {exc.status}: {message or 'no details'}"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return (f"{name} did not answer within {timeout:g} s. If a captcha is showing in its Chrome "
                "window, solve it; otherwise retry or raise QWEN_PROXY_MCP_TIMEOUT.")
    if _is_unreachable(exc):
        return f"{name} is not running at {root}; start it with `{program()}`."
    return f"{type(exc).__name__}: {exc}"


async def _default_http(method: str, url: str, payload: dict | None, timeout: float) -> dict:
    return await request_json(method, url, payload, timeout=timeout, allow_redirects=False)


# ---------------------------------------------------------------------------
# Paired devices


def _uses_nodes() -> bool:
    """Whether turns may go to a paired device. If not, an agent run asks for nothing that it did not ask for before."""
    from ..nodes import store

    return store.config().routes


def _where(result: AgentResult) -> list[str]:
    """Which computers ran the tools, and which device was passed over."""
    lines = ["", *result.skipped] if result.moved or result.skipped else []
    if lines and result.hosts:
        lines.insert(1, "Tools ran on: " + ", ".join(f"{name} ({count})" for name, count in result.hosts.items()))
    return lines


# ---------------------------------------------------------------------------
# The tools


class QwenTools:
    """The three MCP tools, independent of the MCP wire (tests call them directly)."""

    def __init__(
        self,
        *,
        url: str,
        model: str = DEFAULT_MODEL,
        timeout: float = 300,
        mcp_config: Path | None = None,
        http: HttpFn | None = None,
        manager_factory: Callable[..., McpManager] = McpManager,
        tool_bridge: Any = None,
    ) -> None:
        self.api = api_base(url)
        self.root = self.api[: -len("/v1")]
        self.model = model
        self.timeout = float(timeout)
        self.mcp_config = mcp_config
        self._http: HttpFn = http or _default_http
        self._manager_factory = manager_factory
        self.tool_bridge = tool_bridge
        self._catalog: tuple[float, list[str]] | None = None

    async def _call(self, method: str, url: str, payload: dict | None, timeout: float) -> dict:
        try:
            return await self._http(method, url, payload, timeout)
        except (asyncio.CancelledError, ToolError):
            raise
        except Exception as exc:
            if payload and own_provider(payload["model"]):
                raise ToolError(local_failure(payload["model"], exc)) from exc
            raise ToolError(explain(exc, root=self.root, timeout=timeout)) from exc

    def _wait(self, model_id: str) -> float:
        """How long to wait for an answer of ``model_id``. Neura itself ends one of Freebuff's: after its own limit for each of at
        most two messages, and some time to open the window and the chats. All parts of a long conversation count as one."""
        if own_provider(model_id) == "freebuff":
            return max(self.timeout, 2 * max(get_settings().freebuff_timeout, 240) + 120)
        return self.timeout

    async def catalog(self) -> list[str]:
        """Live model ids from ``/v1/models``, cached 60 s. Raises ToolError."""
        now = time.monotonic()
        if self._catalog is not None and now - self._catalog[0] < CATALOG_TTL:
            return self._catalog[1]
        body = await self._call("GET", self.api + "/models", None, CATALOG_TIMEOUT)
        ids = catalog_ids(body)
        self._catalog = (now, ids)
        return ids

    async def base_models(self) -> list[str]:
        bases: list[str] = []
        for model_id in await self.catalog():
            base = base_model(model_id)
            if base not in bases:
                bases.append(base)
        return bases

    async def _check_model(self, model_id: str, *, agent: bool = False) -> None:
        if own_provider(model_id):
            if error := await local_model_error(self.api, model_id, self._http):
                raise ToolError(error)
            return
        if agent:
            return
        try:
            bases = await self.base_models()
        except ToolError as exc:
            log.info("model catalog unavailable, sending unchecked: %s", exc)
            bases = []
        base = base_model(model_id)
        if bases and base not in bases and base.removeprefix("qwen/") not in bases:
            raise ToolError(f"unknown model {base!r}. Base models: {', '.join(bases)}")

    async def ask_qwen(
        self, prompt: str, system: str | None = None, model: str | None = None, thinking: bool = False,
        search: bool = False, include_reasoning: bool = False,
    ) -> str:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ToolError("prompt is required")
        model_id = build_model_id(self.model if model is None else model, thinking=bool(thinking), search=bool(search))
        await self._check_model(model_id)
        own = own_provider(model_id) is not None
        provider = model_id if own else "Qwen"
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        payload = {"model": model_id, "messages": messages, "stream": False}
        body = await self._call("POST", self.api + "/chat/completions", payload, self._wait(model_id))
        try:
            if own and _answer(body)[1]:
                raise ValueError("unexpected tool calls")
            message = body["choices"][0]["message"]
            answer = (message.get("content") or "").strip()
            reasoning = (message.get("reasoning_content") or "").strip()
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            raise ToolError(f"{provider} returned a malformed or incomplete answer") from None
        if not answer:
            raise ToolError(f"{provider} returned an empty answer")
        if include_reasoning and reasoning:
            return f"## {provider} reasoning\n\n{reasoning}\n\n## {provider} answer\n\n{answer}"
        return answer

    async def list_qwen_models(self) -> str:
        bases = await self.base_models()
        default = None if model_error(self.model) else base_model(self.model)
        if default and default not in bases:
            default = default.removeprefix("qwen/")
        lines = [f"- {b}" + (" (default)" if b == default else "") for b in bases]
        mixed = any(b.startswith("local/") for b in bases)
        freebuff = any(own_provider(b) == "freebuff" for b in bases)
        text = ("Proxy models:\n" if mixed or freebuff else "Qwen base models:\n") + "\n".join(lines)
        if mixed:
            text += ("\n\nUse the exact local/<slug> id in ask_qwen or qwen_agent. "
                     "The flags below are for Qwen only.")
        if freebuff:
            text += ("\n\nfreebuff/chat, or freebuff/chat@project, is Freebuff's own chat page: one request at a time, and only when "
                     "you name it. It takes no flags.")
        if default and default not in bases and default.startswith("local/"):
            text += f"\n\nThe default local model {default} is not active. Check the local model settings."
        elif default and default not in bases and own_provider(default):
            text += f"\n\nThe default model {default} is not available: Freebuff is switched off."
        elif default and default not in bases:
            text += (f"\n\nThe default model {default} is not in the list: {product()} is probably not logged in "
                     "to Qwen (guests get fewer models).")
        return text + "\n\nUse ask_qwen's thinking=true and search=true flags instead of -thinking/-search model ids."

    async def qwen_agent(
        self, task: str, system: str | None = None, model: str | None = None, max_steps: int = 10,
        servers: Sequence[str] | None = None,
    ) -> str:
        from anyio import CancelScope

        if not isinstance(task, str) or not task.strip():
            raise ToolError("task is required")
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= MAX_AGENT_STEPS:
            raise ToolError(f"max_steps must be an integer from 1 to {MAX_AGENT_STEPS}")
        if _paired_agent.get():
            raise ToolError("Cannot run a nested agent.")
        if servers is not None and (not isinstance(servers, (list, tuple))
                                    or not all(isinstance(s, str) for s in servers)):
            raise ToolError("servers must be a list of names")
        if servers and any(s.startswith("paired:") for s in servers):
            from . import peer_tools

            if model is None:
                raise ToolError("Paired tools require an explicit local/<slug> model.")

            async def local(method: str, url: str, payload: dict | None, timeout: float) -> dict:
                transport = peer_tools.local_http if self._http is _default_http else self._http
                return await transport(method, url, payload, self.timeout if method == "POST" else timeout)

            if self.tool_bridge is None:
                raise ToolError("Paired tools require a direct local request.")
            with self.tool_bridge.turn(agent=True):
                paired = await peer_tools.run(self.tool_bridge, api=self.api, model=model, task=task, system=system,
                                              servers=list(servers), max_steps=max_steps, http=local)
            calls = paired["calls"]
            return "\n".join([paired["answer"], "", f"## Tool calls ({len(calls)})", *calls])
        model_id = build_model_id(self.model if model is None else model)
        await self._check_model(model_id, agent=True)
        provider = model_id if own_provider(model_id) else "Qwen"
        path = config_path(self.mcp_config)
        if not path.exists():
            raise ToolError(f"no MCP servers are configured ({path} does not exist). "
                            f"Add one with `{program()} mcp add NAME -- COMMAND ARGS`.")
        errors: list[str] = []
        try:
            entries = load_servers(path, errors=errors)
        except ConfigError as exc:
            raise ToolError(f"invalid MCP config: {exc}") from None
        if servers:
            names = [e.name for e in entries]
            unknown = [s for s in servers if s not in names]
            if unknown:
                raise ToolError(f"unknown MCP server(s): {', '.join(unknown)}. Configured: {', '.join(names) or 'none'}")
            entries = [e for e in entries if e.name in servers]
        manager = self._manager_factory(entries, log_path=log_path_for(path))
        try:
            await manager.start()
            agent = Agent(
                manager, base_url=self.api, model=model_id, approver=None,
                max_steps=max_steps, http=self._agent_post,
                hosts=self._host_post if provider == "Qwen" and await asyncio.to_thread(_uses_nodes) else None,
                nodes=_uses_nodes if provider == "Qwen" else None,
            )
            offered = agent.offered()
            report = manager.report()
            hidden = [t.name for t in manager.tools() if not agent.is_auto(t)]
            if not offered:
                lines = [f"  {name}: {state}" for name, state in report.items()] + [f"  {e}" for e in errors]
                raise ToolError(
                    "no MCP tool can run without approval. Set autoApprove in the MCP config.\nServers:\n"
                    + "\n".join(lines)
                )
            result = await agent.run(task, system=system)
        finally:
            # The SDK's disconnect scope otherwise cancels each await in close() too.
            with CancelScope(shield=True):
                await manager.close()
        log_text = "\n".join([*(result.calls or ["(none)"]), *_where(result)])
        if result.stopped == "error":
            raise ToolError(f"the agent stopped: {result.error}\n\n## Tool calls\n{log_text}")
        if result.stopped != "final":
            raise ToolError(f"the agent stopped after {result.steps} step(s) without a final answer; "
                            f"raise max_steps or narrow the task.\n\n## Tool calls\n{log_text}")
        out = [result.answer, "", f"## Tool calls ({len(result.calls)}, {result.steps} step(s))", log_text,
               f"Tools {provider} could run: " + ", ".join(t.name for t in offered)]
        if hidden:
            out.append(f"Not allowed without approval (hidden from {provider}): " + ", ".join(hidden))
        unused = [f"{name} ({state})" if not state.startswith("ready") else name
                  for name, state in report.items() if name not in result.used_servers]
        if unused:
            out.append("Servers not used: " + ", ".join(unused))
        return "\n".join(out)

    async def _host_post(self, url: str, payload: dict, timeout: float) -> dict:
        return await self._http("POST", url, payload, timeout)

    async def _agent_post(self, url: str, payload: dict) -> dict:
        # Agent reports local delivery failures itself, including errors after tool execution.
        if own_provider(payload["model"]):
            return await self._http("POST", url, payload, self._wait(payload["model"]))
        return await self._call("POST", url, payload, self.timeout)

    async def dispatch(self, name: str, arguments: dict | None) -> tuple[str, bool]:
        """Run tool ``name``; returns ``(text, is_error)``."""
        if _paired_agent.get():
            return "Cannot call Neura from a paired agent.", True
        handler = {"ask_qwen": self.ask_qwen, "list_qwen_models": self.list_qwen_models,
                   "qwen_agent": self.qwen_agent}.get(name)
        if handler is None:
            return f"unknown tool {name}", True
        args = dict(arguments or {})
        accepted = set(inspect.signature(handler).parameters)
        extra = sorted(set(args) - accepted)
        if extra:
            return f"{name}: unknown argument(s) {', '.join(extra)}", True
        try:
            return await handler(**args), False
        except ToolError as exc:
            return str(exc), True
        except TypeError as exc:
            return f"{name}: {exc}", True


_STR = {"type": "string"}
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "ask_qwen",
        "description": "Ask Qwen or an explicitly selected local model through qwen-proxy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The question or task."},
                "system": {"type": "string", "description": "Optional system prompt."},
                "model": {"type": "string", "description": "Qwen base id or exact local/<slug> id; see list_qwen_models."},
                "thinking": {"type": "boolean", "default": False, "description": "Deep reasoning (Qwen only)."},
                "search": {"type": "boolean", "default": False, "description": "Web search (Qwen only)."},
                "include_reasoning": {"type": "boolean", "default": False,
                                      "description": "Also return reasoning when available."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "list_qwen_models",
        "description": "List Qwen base models and available local models on qwen-proxy.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "qwen_agent",
        "description": ("Let Qwen or a local model use the MCP tools configured for qwen-proxy; only tools "
                        "allowed without approval are offered. Returns the answer and a log of tool calls."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "What the model should do."},
                "system": {"type": "string", "description": "Optional system prompt."},
                "model": {"type": "string", "description": "Qwen base id or exact local/<slug> id; see list_qwen_models."},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": MAX_AGENT_STEPS, "default": 10},
                "servers": {"type": "array", "items": _STR, "description": "Only these MCP servers."},
            },
            "required": ["task"],
        },
    },
]


# ---------------------------------------------------------------------------
# MCP wire


def build_server(tools: QwenTools) -> Any:
    """A lowlevel MCP Server exposing :data:`TOOL_SPECS` (SDK v2 callbacks or v1 decorators)."""
    import mcp.types as types
    from mcp.server.lowlevel import Server

    from .. import __version__

    def specs() -> list[Any]:
        name = product()
        result = []
        for spec in TOOL_SPECS:
            description = spec["description"].replace("qwen-proxy", name)
            if spec["name"] == "qwen_agent" and tools.tool_bridge is not None:
                description += (" For shared tools, explicitly select a managed local/<slug> model and only "
                                "paired:<device>:<revision>:<server> keys in servers.")
            if get_settings().freebuff:
                description += " The model freebuff/chat is Freebuff's own chat page; it is used only when you name it."
            result.append(types.Tool.model_validate({**spec, "description": description}))
        return result

    if "on_call_tool" in inspect.signature(Server.__init__).parameters:
        async def on_list(ctx: Any, params: Any) -> Any:
            return types.ListToolsResult(tools=specs())

        async def on_call(ctx: Any, params: Any) -> Any:
            text, is_error = await tools.dispatch(params.name, params.arguments)
            return types.CallToolResult.model_validate(
                {"content": [{"type": "text", "text": text}], "isError": is_error})

        return Server("qwen-proxy", version=__version__, on_list_tools=on_list, on_call_tool=on_call)

    server = Server("qwen-proxy", version=__version__)  # SDK v1

    @server.list_tools()
    async def _list() -> list[Any]:
        return specs()

    @server.call_tool()
    async def _call(name: str, arguments: dict) -> list[Any]:
        text, is_error = await tools.dispatch(name, arguments)
        if is_error:
            raise ToolError(text)
        return [types.TextContent(type="text", text=text)]

    return server
