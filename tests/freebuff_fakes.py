"""Freebuff without its page: the app, its queue and its session are real, the Chrome and the page in it are not."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

import httpx

from qwen_proxy import cdp
from qwen_proxy.freebuff import prompt as prompts
from qwen_proxy.freebuff import session as session_mod
from qwen_proxy.freebuff.page import Finished, PageState, ProjectInfo, RunInfo
from qwen_proxy.freebuff.prompt import BATCH
from qwen_proxy.freebuff.stream import Delta, NativeTool
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, set_settings

LOCAL = "http://127.0.0.1:8090"
MODEL = "freebuff/chat"
CHAT = "/v1/chat/completions"


class FakePage:
    """``replies``: for each message what the page gives: a text, or a list of items, errors and events to wait for."""

    def __init__(self) -> None:
        self.replies: list = []
        self.sent: list[tuple[str | None, str | None, str]] = []  # chat, project, text
        self.log: list[str] = []
        self.shown = PageState("ready", visible=True)
        self.services: tuple[str, ...] | None = ()
        self.there = ["Work"]
        self.alive: dict[str, str] = {}
        self.chat: str | None = None
        self.project: str | None = None
        self.posted = self.closed = False
        self.left = ""
        self.native: str | None = None
        self.exact = True
        self.tokens: dict[str, float] = {}  # chat -> what it holds
        self.density, self.compacts_at, self.compactions = 0.25, 300_000, 0
        self.parts: dict[int, object] = {}  # what it says to a part, where that is not the confirmation
        self.waits: list[float] = []
        self.send_error: Exception | None = None
        self.elsewhere = False

    async def open(self, path: str = "/") -> None:
        self.log.append("open")

    async def state(self) -> PageState:
        return self.shown

    async def back(self) -> None:
        if self.elsewhere:
            self.log.append("back")
            self.shown = PageState("ready", visible=True)

    async def select_mode(self, mode: str = "chat") -> None:
        self.log.append(f"mode {mode}")

    async def new_chat(self) -> None:
        self.log.append("new chat")
        self.chat = self.project = None

    async def open_project(self, name: str, *, create: bool) -> ProjectInfo | None:
        self.log.append(f"project {name} {create}")
        if name not in self.there:
            if not create:
                return None
            self.there.append(name)
        self.chat, self.project = None, name
        return ProjectInfo(name, "p")

    async def open_chat(self, chat_id: str, *, last_message: str) -> bool:
        self.log.append(f"open {chat_id}")
        self.chat = chat_id
        return self.alive.get(chat_id) == last_message

    async def connected(self) -> tuple[str, ...] | None:
        self.log.append("connected")
        return self.services

    async def send(self, text: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.posted = True
        self.chat = self.chat or f"t{len(self.sent) + 1}"
        self.sent.append((self.chat, self.project, text))
        self.tokens[self.chat] = self.tokens.get(self.chat, 10_700) + len(text) * self.density

    async def reply(self, timeout: float):
        self.waits.append(timeout)
        part = re.search(r"Reply with exactly: OK (\d+)$", self.sent[-1][2])
        items = self.replies.pop(0) if part is None else self.parts.get(int(part[1]), f"OK {part[1]}")
        text, native = [], self.native
        for item in [Delta(items)] if isinstance(items, str) else items:
            if isinstance(item, Exception):
                raise item
            if isinstance(item, asyncio.Event):
                await item.wait()
                continue
            if isinstance(item, NativeTool):
                native = item.name
            elif not item.thinking:
                text.append(item.text)
            yield item
        self.posted = False
        last = f"m{len(self.sent)}"
        self.alive[self.chat] = last
        yield Finished(self.chat, last, "".join(text), self.exact, native, int(self.tokens[self.chat]), self.compacts_at, self.compactions,
                       {"input_tokens": 11, "output_tokens": 5, "total_tokens": 16}, RunInfo("fbc/some-model", "running"))

    async def stop(self) -> bool:
        self.log.append("stop")
        self.posted = False
        return True


class World:
    """An app with Freebuff on, and everything that it started."""

    def __init__(self, monkeypatch, **settings) -> None:
        self.page = FakePage()
        self.launches: list[dict] = []
        self.closed: list[int] = []
        self.running = False

        async def probe(port, *args, **kwargs):
            return {"Browser": "Chrome/1", "webSocketDebuggerUrl": "ws://127.0.0.1:1/x"} if self.running else None

        async def launch(**kwargs):
            self.launches.append(kwargs)
            self.running = True
            return SimpleNamespace(poll=lambda: 0, pid=1)

        async def attach(port, **kwargs):
            return SimpleNamespace(url="about:blank", closed=False, process=None, close=_nothing, send=_nothing, evaluate=_nothing)

        async def close_browser(port, profile, **kwargs):
            self.closed.append(port)
            self.running, self.page.closed = False, True

        monkeypatch.setattr(cdp, "probe", probe)
        monkeypatch.setattr(cdp, "launch_chrome", launch)
        monkeypatch.setattr(cdp, "close_browser", close_browser)
        monkeypatch.setattr(session_mod.CDPPage, "attach", attach)
        set_settings(Settings(**{"freebuff": True, "project_header": True, **settings}))
        self.touched: list[str] = []
        self.app = create_app(backend_factory=self._qwen)
        self.adapter = self.app.state.providers.freebuff
        self.session = self.adapter.session
        self.session._page_of = self._page_of

    def _page_of(self, tab) -> FakePage:
        self.page.closed = False
        return self.page

    def _qwen(self):
        self.touched.append("qwen")
        raise AssertionError("Qwen was asked")

    def client(self, *, peer: str = "127.0.0.1", base: str = LOCAL) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=(peer, 50000)), base_url=base, timeout=60)

    async def ask(self, messages="hi", *, headers=None, **body) -> httpx.Response:
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
        async with self.client() as http:
            return await http.post(CHAT, json={"model": MODEL, "messages": messages, **body}, headers=headers)


async def _nothing(*args, **kwargs):
    return {}


def tool(name: str = "read_file", **schema) -> dict:
    return {"type": "function", "function": {"name": name, "description": "Reads.", "parameters": schema or {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}


def calls(*items: tuple[str, dict]) -> str:
    return json.dumps({BATCH: [{"name": name, "arguments": arguments} for name, arguments in items]})


def pieces(sent: list[str]) -> list[str]:
    """What the parts carry of the conversation."""
    return [re.search(r"=== Part \d+ of \d+ ===\n(.*)\n=== End of part \d+ of \d+ ===", text, re.S)[1] for text in sent]


def whole(messages: list, tools: list | None = None) -> str:
    """The conversation as one message has it, without what goes around it."""
    return prompts.render_history(prompts._plain(messages, prompts.ToolNames([t["function"]["name"] for t in tools or ()])))


def events(text: str) -> list:
    rows = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
    return [row if row == "[DONE]" else json.loads(row) for row in rows]
