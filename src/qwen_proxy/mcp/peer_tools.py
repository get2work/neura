"""One local agent, scoped to an explicit set of revisioned paired MCP grants."""

from __future__ import annotations

import hashlib
import re

from ..local.pair_store import MAX_MCP_TOOLS, mcp_name
from ..providers.protocol import validate_tools
from . import sharing
from .agent import CATALOG_TIMEOUT, DEFAULT_HTTP_TIMEOUT, Agent, catalog_ids, request_json
from .http import _loopback_ip
from .manager import ToolInfo, tool_name
from .server import MAX_AGENT_STEPS, ToolError, _paired_agent

_KEY = re.compile(r"paired:(d-[0-9a-f]{32}):([0-9a-f]{32}):([A-Za-z0-9_.-]{1,64})")
_API = re.compile(r"http://(localhost|[0-9.]+|\[::1\])(?::([0-9]{1,5}))?/v1")


def _loopback(api: str) -> str:
    match = _API.fullmatch(api) if isinstance(api, str) else None
    if (not match or not 1 <= int(match[2] or 80) <= 65535
            or match[1] != "localhost" and not _loopback_ip(match[1].strip("[]"))):
        raise ToolError("Paired tools require the local proxy on loopback.")
    return api.replace("localhost", "127.0.0.1")


async def local_http(method: str, url: str, payload: dict | None, timeout: float) -> dict:
    import aiohttp

    if method == "GET":
        return await request_json(method, url, timeout=timeout, allow_redirects=False)
    # Recheck managed placement at dispatch, even if the model changed after discovery.
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout), trust_env=False) as session:
        async with session.post(url, json=payload, headers={"X-Local-Device": "here"},
                                allow_redirects=False) as response:
            if response.status != 200:
                raise ToolError("The local completion failed.")
            return await response.json()


def _public(name: str) -> bool:
    return mcp_name(name) and not sharing._recursive(name) and sharing._safe_text(name, set())


def _selection(servers: list[str]) -> list[tuple[str, str, str]]:
    if not isinstance(servers, list) or not 1 <= len(servers) <= MAX_MCP_TOOLS:
        raise ToolError("Select paired servers explicitly.")
    selected = []
    for key in servers:
        match = _KEY.fullmatch(key) if isinstance(key, str) else None
        if not match or not _public(match[3]) or match.groups() in selected:
            raise ToolError("Use distinct paired:<device>:<revision>:<server> keys without other servers.")
        selected.append(match.groups())
    return selected


def _granted(sources: list, device: str, revision: str, server: str) -> set[str]:
    rows = [row for row in sources if row["id"] == device]
    if len(rows) != 1 or rows[0]["online"] is not True or rows[0]["revision"] != revision:
        raise ValueError
    tools = rows[0]["tools"]
    if not isinstance(tools, list) or len(tools) > MAX_MCP_TOOLS:
        raise ValueError
    names = set()
    for item in tools:
        if item["server"] == server:
            name = item["tool"]
            if not _public(name) or name in names:
                raise ValueError
            names.add(name)
    if not names:
        raise ValueError
    return names


async def _preflight(bridge, api: str, model: str, transport) -> None:
    try:
        if bridge.local_ready(model) is not True:
            raise ValueError
        catalog = await transport("GET", api + "/models?provider=local", None, CATALOG_TIMEOUT)
        if catalog_ids(catalog).count(model) != 1:
            raise ValueError
        card, = (row for row in catalog["data"] if row.get("id") == model)
        if card["capabilities"]["tools"] is not True or bridge.local_ready(model) is not True:
            raise ValueError
    except Exception:
        raise ToolError("An active, verified managed local model with tools is required.") from None


class _PairedTools:
    def __init__(self, bridge, model: str) -> None:
        self.bridge = bridge
        self.model = model
        self.offers: dict[str, ToolInfo] = {}
        self.calls: list[str] = []
        self.failed = False

    def tools(self) -> list[ToolInfo]:
        return list(self.offers.values())

    async def discover(self, selected: list[tuple[str, str, str]]) -> None:
        sources = await self.bridge.sources()
        grants = {key: _granted(sources, *key) for key in selected}
        if sum(map(len, grants.values())) > MAX_MCP_TOOLS:
            raise ValueError
        remaining = sharing._MAX_DEFINITIONS
        for (device, revision, server), names in grants.items():
            response = await self.bridge.request(device, {"op": "describe", "revision": revision, "server": server})
            definitions = response["tools"]
            if response.keys() != {"tools"} or not isinstance(definitions, list) or len(definitions) != len(names):
                raise ValueError
            remaining -= len(sharing._json(response))
            if remaining < 0:
                raise ValueError
            for item in definitions:
                tool = item["tool"]
                names.remove(tool)  # No missing, extra or duplicate tools, even within a server.
                if (item.keys() != {"tool", "description", "schema"} or not isinstance(item["schema"], dict)
                        or item["schema"].get("type") != "object"
                        or not isinstance(item["description"], str)):
                    raise ValueError
                scope = f"paired:{device}:{revision}:{server}"
                tag = hashlib.sha256(f"{scope}:{tool}".encode()).hexdigest()[:16]
                name = tool_name(f"peer_{tag}_{server[:12]}", tool)
                if name in self.offers:
                    raise ValueError
                self.offers[name] = ToolInfo(name, scope, tool, item["description"], item["schema"], True)
        validate_tools([tool.to_openai() for tool in self.tools()])

    async def call(self, name: str, arguments: dict) -> str:
        tool = self.offers[name]
        _, device, revision, server = tool.server.split(":")
        try:
            if (self.failed or self.bridge.local_ready(self.model) is not True
                    or len(sharing._json(arguments)) > sharing._MAX_DATA):
                raise ValueError
            index = len(self.calls)
            self.calls.append(f"{name}: error")
            response = await self.bridge.request(device, {"op": "call", "revision": revision, "server": server,
                                                          "tool": tool.tool, "arguments": arguments})
            text = response["text"]
            if (response.keys() != {"text"} or not isinstance(text, str) or text.startswith("Error:")
                    or len(text.encode()) > sharing._MAX_DATA):
                raise ValueError
        except Exception:
            self.failed = True
            raise ToolError("Paired tool delivery uncertain.") from None
        self.calls[index] = f"{name}: ok"
        return text


async def run(bridge, *, api: str, model: str, task: str, servers: list[str], max_steps: int = 10,
              system: str | None = None, http=None) -> dict:
    """Never read mcp.json, fall back to other models or publish Agent's argument-bearing log."""
    if bridge is None or _paired_agent.get():
        raise ToolError("Paired tools require a direct local request, not a nested agent.")
    if (not isinstance(model, str) or len(model) > 70
            or not re.fullmatch(r"local/[a-z0-9]+(?:[-.][a-z0-9]+)*", model)):
        raise ToolError("Paired tools require an explicit local/<slug> model.")
    if (not isinstance(task, str) or not task.strip() or system is not None and not isinstance(system, str)
            or type(max_steps) is not int or not 1 <= max_steps <= MAX_AGENT_STEPS):
        raise ToolError("Invalid paired agent task, system or max_steps.")
    api = _loopback(api)
    selected = _selection(servers)
    transport = http or local_http
    manager = _PairedTools(bridge, model)

    async def post(url: str, payload: dict) -> dict:
        if manager.failed or bridge.local_ready(model) is not True:
            raise ToolError("Local agent stopped.")
        body = await transport("POST", url, payload, DEFAULT_HTTP_TIMEOUT)
        if body.get("model", model) != model:
            raise ToolError("Local model changed.")
        return body

    token = _paired_agent.set(True)
    try:
        await _preflight(bridge, api, model, transport)
        try:
            await manager.discover(selected)
        except Exception:
            raise ToolError("Paired MCP tools unavailable or invalid. Check the selected grants.") from None
        agent = Agent(manager, base_url=api, model=model, max_steps=max_steps, http=post)
        result = await agent.run(task, system=system)
        if result.stopped != "final" or manager.failed:
            log = "\n".join(manager.calls) or "(none)"
            raise ToolError("Local agent stopped without a final answer. Check delivery before retrying.\n\n"
                            f"## Tool calls\n{log}")
        return {"answer": result.answer, "calls": manager.calls}
    finally:
        _paired_agent.reset(token)
