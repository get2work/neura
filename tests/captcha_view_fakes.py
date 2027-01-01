"""For the tests of the captcha view: a fake Chrome whose tab shows a captcha, and a WebSocket client without a network.

The app, the guard, BrowserTransport and captcha_view are real; only the DevTools page and the socket are fake.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from qwen_proxy import captcha, captcha_view
from test_b_browser import FakeChrome, FakeTab

PORT = 18432
LOCAL = f"http://127.0.0.1:{PORT}"
TUNNEL = "10.77.0.5/24"
ROOT = f"http://10.77.0.5:{PORT}"
PEER = "10.77.0.9"
PATH = "/ui/api/captcha-view"
SOCKET = PATH + "/socket"
LAST = ("solved", "blocked", "elsewhere", "gone", "busy", "expired", "refused", "off", "lost")


class ViewTab(FakeTab):
    """``captcha``: the kind; ``edges``: where it is, in CSS pixels of the window; ``log``: every command but the reads."""

    def __init__(self, chrome, tid, url) -> None:
        super().__init__(chrome, tid, url)
        self.edges = [100.0, 50.0, 520.0, 370.0]
        self.mark, self.field, self.nc = "first", False, False
        self.why: dict | None = None         # what the script says of one that it found no box for
        self.zoom, self.scale, self.scroll = 1.0, 1, 0.0
        self.screen = 1.0                    # the device scale
        self.view = (1200.0, 800.0)
        self.jpeg = b"picture 1"
        self.log: list[tuple[str, dict]] = []
        self.captures: list[dict] = []
        self.on_capture = lambda: None
        self.failing = 0                     # so many reads fail, as while a page loads; -1: all
        self.after_reload: Any = None        # the captcha that the next load shows
        self.reload_fails = 3

    def evaluate(self, expression):
        if expression in (captcha_view._LOOK_JS, captcha._RELOADED_JS, captcha._VISIBLE_JS) and self.failing:
            self.failing -= 1
            raise ValueError("Execution context was destroyed")
        if expression == captcha_view._LOOK_JS:
            box = self.edges if self.captcha in ("slider", "puzzle") else None
            return {"kind": self.captcha, "load": self.load, "mark": self.mark, "box": None if self.why else box, "field": self.field,
                    "blocked": self.nc, "why": self.why, "ratio": self.zoom * self.screen, "known": {"aliyunCaptcha-img": self.edges}}
        if expression == captcha._RELOADED_JS:
            return {"load": self.load, "kind": self.captcha}
        return super().evaluate(expression)

    def command(self, conn, method, params):
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": 0, "pageY": self.scroll, "clientWidth": self.view[0], "clientHeight": self.view[1],
                                          "zoom": self.zoom, "scale": self.scale}}
        if method == "Page.captureScreenshot":
            self.captures.append(params)
            shot = self.jpeg
            self.on_capture()
            return {"data": base64.b64encode(shot).decode()}
        if method.startswith("Input.") or method == "Page.reload":
            self.log.append((method, params))
        if method == "Page.reload":
            self.load += 1
            self.captcha, self.failing = self.after_reload, self.reload_fails
        return super().command(conn, method, params)

    @property
    def mouse_events(self) -> list[dict]:
        return [params for method, params in self.log if method == "Input.dispatchMouseEvent"]

    def releases(self) -> list[dict]:
        return [event for event in self.mouse_events if event["type"] == "mouseReleased"]


class ViewChrome(FakeChrome):
    def add_tab(self, url: str) -> ViewTab:
        self.next_id += 1
        tab = ViewTab(self, f"T{self.next_id}", url)
        self.tabs[tab.id] = tab
        return tab


def scope(root: str = LOCAL, client: str = "127.0.0.1", *, path: str = SOCKET, headers: list | None = None, **changes) -> dict:
    """A WebSocket handshake as uvicorn hands it over."""
    host, port = root.removeprefix("http://").split(":")
    given = [("Host", f"{host}:{port}"), ("Origin", root)] if headers is None else headers
    return {"type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1", "scheme": "ws",
            "server": (host, int(port)), "client": (client, 40001), "path": path, "raw_path": path.encode(), "root_path": "",
            "query_string": b"", "headers": [(k.encode(), v.encode()) for k, v in given], "subprotocols": [], "state": {},
            "extensions": {}, **changes}


class Page:
    """The page's side of the socket."""

    def __init__(self, app, handshake: dict | None = None) -> None:
        self._in: asyncio.Queue[dict] = asyncio.Queue()
        self._out: asyncio.Queue[dict] = asyncio.Queue()
        self._in.put_nowait({"type": "websocket.connect"})
        self._task = asyncio.ensure_future(app(handshake or scope(), self._in.get, self._out.put))
        self.pictures: list[tuple[dict, bytes]] = []
        self.states: list[str] = []
        self.pongs = 0
        self.closed = False

    async def hear(self, seconds: float = 10) -> dict:
        """The next message of the server, sorted."""
        message = await asyncio.wait_for(self._out.get(), seconds)
        if message["type"] == "websocket.close":
            self.closed = True
        elif message["type"] == "websocket.send":
            if message.get("text") is not None:
                said = json.loads(message["text"])
                if "state" in said:
                    self.states.append(said["state"])
                elif "pong" in said:
                    self.pongs += 1
                else:
                    self.pictures.append((said, b""))
                return said
            head, _ = self.pictures.pop()
            self.pictures.append((head, message["bytes"]))
        return message

    async def until(self, state: str) -> dict:
        while (said := await self.hear()).get("state") != state:
            assert not self.closed and said.get("state") not in LAST, said
        return said

    async def picture(self) -> int:
        """Wait for the next picture; its number."""
        before = len(self.pictures)
        while len(self.pictures) == before or not self.pictures[-1][1]:
            await self.hear()
            assert not self.closed
        return self.pictures[-1][0]["picture"]

    def say(self, message: Any) -> None:
        self._in.put_nowait({"type": "websocket.receive", "text": message if isinstance(message, str) else json.dumps(message)})

    def hello(self, account: str = "default") -> Page:
        self.say({"account": account})
        return self

    async def live(self) -> int:
        """Say hello and wait for the first picture."""
        self.hello()
        await self.until("live")
        return await self.picture()

    def event(self, what: str, u: float, v: float, at: float, picture: int | None) -> None:
        self.say({"t": what, "u": u, "v": v, "at": at, "picture": picture})

    def leave(self) -> None:
        self._in.put_nowait({"type": "websocket.disconnect", "code": 1006})

    async def end(self) -> str | None:
        """Wait for the server to close; the last state it said."""
        while not self.closed:
            await self.hear()
        await asyncio.wait_for(self._task, 10)
        return self.states[-1] if self.states else None

    async def done(self) -> None:
        await asyncio.wait_for(self._task, 10)


async def reach(what, seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not what():
            await asyncio.sleep(0.002)
