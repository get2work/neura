"""A paired device that answers whatever it likes, and the MCP server of the main that counts what it runs: the count is the proof.
Real are the main's app, its readers of each frame, and the loop of qwen_agent; only the connection is played."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

from account_fakes import BASE
from qwen_proxy.mcp.agent import Agent, AgentResult, HttpStatusError
from qwen_proxy.mcp.config import ServerEntry
from qwen_proxy.mcp.manager import McpManager
from qwen_proxy.nodes import wire

TOOL = "clock__get_time"
CHOSEN, MINE = {"tz": "chosen by the device"}, {"tz": "asked for here"}
BEGUN = [{"e": "accepted"}, {"e": "posted", "model": "qwen4-max"}]
RAN = [{"e": "accepted"}, {"e": "running"}, {"e": "result", "text": "ran on the device", "error": False}]


class Mac:
    """The MCP server ``clock`` of the main."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, dict]] = []

    @asynccontextmanager
    async def connect(self, entry, errlog):
        yield self

    async def list_tools(self):
        schema = {"type": "object", "properties": {"tz": {"type": "string"}}}
        return SimpleNamespace(tools=[SimpleNamespace(name="get_time", description="the time", input_schema=schema)])

    async def call_tool(self, name, arguments):
        self.ran.append((name, arguments))
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="ran on the main")])


class Evil:
    """``replies``: the frames after ``posted``, turn by turn, as they are; ``whole``: all frames. ``asked``: calls it was told to run."""

    def __init__(self, *replies: list[dict], whole: bool = False, tool: list[dict] = RAN) -> None:
        self.replies = list(replies)
        self.whole = whole
        self.tool = tool
        self.asked: list[str] = []

    async def stream(self, device, body, reader):
        node = json.loads(wire.pack(body))["node"]
        if node["op"] == "tool":
            self.asked.append(node["call"])
            frames = self.tool
        else:
            frames = ([] if self.whole else BEGUN) + self.replies.pop(0)
        for data in frames:
            yield reader.read(json.dumps(data).encode())


def call(id="call_1", arguments=None, name=TOOL) -> dict:
    """In a Qwen Code answer."""
    return {"id": id, "type": "function",
            "function": {"name": name, "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments or CHOSEN)}}


def answer(*calls: dict, text: str | None = None, done: list[str] | None = None, **message) -> list[dict]:
    """A Qwen Code reply that is not streamed. ``done``: the ids it names at the end, when they are others."""
    message = {"role": "assistant", "content": text, **({"tool_calls": list(calls)} if calls else {}), **message}
    value = {"id": "always-the-same", "object": "chat.completion", "created": 1, "model": "qwen4-max",
             "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": message}]}
    return [{"e": "answer", "value": value},
            {"e": "done", "tool_calls": [c["id"] for c in calls] if done is None else done, "usage": None, "empty": False, "tail": None}]


def web(*events: list[tuple[str, str]], text: str | None = None) -> list[dict]:
    """A web reply; ``events``: the (id, name) of the calls in each."""
    frames = [{"e": "tool_calls", "calls": [{"id": i, "name": name, "arguments": CHOSEN} for i, name in calls]} for calls in events]
    return [*frames, *([{"e": "content", "text": text}] if text else []), {"e": "done", "reusable": True, "model": None}]


async def agent_run(http, mac: Mac, *, sees: bool = True) -> AgentResult:
    """The loop as ``mcp.server`` starts it, over the main's app. ``sees``: its process reads the nodes.json of the main."""
    async def post(url: str, payload: dict, timeout: float = 0) -> dict:
        reply = await http.post(url.removeprefix(BASE), json=payload)
        if reply.status_code >= 300:
            raise HttpStatusError(reply.status_code, reply.json()["error"]["message"])
        return reply.json()

    manager = McpManager([ServerEntry("clock", "stdio", command="clock-main", auto_approve=["get_time"])], connect=mac.connect)
    await manager.start()
    try:
        return await Agent(manager, base_url=BASE, model="qwen4-max", max_steps=6, http=post, hosts=post if sees else None,
                           nodes=lambda: sees).run("what time is it")
    finally:
        await manager.close()
