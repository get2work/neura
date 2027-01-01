"""The one Freebuff window: a Chrome of its own with a profile of its own, and who may use it when.

Public API: QUEUE, FreebuffSession, profile.

It is a plain Chrome (``cdp.launch_chrome(plain=True)``), always with a window, and it is never told that it has the focus or that
somebody acted. The person signs in there; the login stays in the profile. One message at a time, the next ones wait in order.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import cdp, notify, timing
from ..cdp import CDPPage
from ..errors import QwenError, TransportError, UpstreamTimeout
from ..settings import config_dir, get_settings
from .page import SITE, FreebuffError, FreebuffPage, NotSent, PageState
from .store import Store

__all__ = ["QUEUE", "FreebuffSession", "profile"]

log = logging.getLogger(__name__)

QUEUE = 4  # messages that may wait
CONNECTED_AGE = 600.0
READ_AGAIN = 30.0  # for requests that would be refused only because the services could not be read
TIDY_EVERY = 0.5
TIDY_MOST = 3  # the next message tries again
CLOSE_WAIT = 4.0


def profile() -> Path:
    return config_dir() / "freebuff-browser"


def _off() -> FreebuffError:
    return FreebuffError("freebuff_off", "Freebuff is switched off.", 503)


class FreebuffSession:
    """``page_of`` makes the page for a DevTools session, for tests."""

    def __init__(self, page_of: Callable[[CDPPage], FreebuffPage] = FreebuffPage) -> None:
        self.store = Store()
        self._page_of = page_of
        self._turns = asyncio.Lock()  # wakes its waiters in the order they came
        self._opening = asyncio.Lock()
        self._page: FreebuffPage | None = None
        self._tab: CDPPage | None = None
        self._process: subprocess.Popen | None = None
        self._port: int | None = None  # of a Chrome on our profile, whoever started it
        self.waiting = 0
        self.starting = False
        self.visible: bool | None = None
        self.model: str | None = None  # what answered last, as their page names it
        self.last_error: dict[str, Any] | None = None
        self.projects: dict[str, int | None] = {}  # used since the start -> how many files, when known
        self.connected: tuple[str, ...] | None = None  # None too whenever the next line is: an old list never stands for one not read
        self._connected_at: float | None = None
        self._reading: asyncio.Task[None] | None = None
        self._gave_way = False  # to somebody who writes in the window
        self._card_rests = False  # its reading failed: it does not try again by itself, a request with tools does
        self._tidying: asyncio.Task[None] | None = None

    # -- the Chrome -----------------------------------------------------------

    @property
    def attached(self) -> bool:
        return self._page is not None and not self._page.closed

    async def _ready(self) -> FreebuffPage:
        async with self._opening:
            if not get_settings().freebuff:
                raise _off()
            if self._page is not None and not self._page.closed:
                return self._page
            self.starting = True
            try:
                return await self._open()
            finally:
                self.starting = False

    async def _open(self) -> FreebuffPage:
        port = get_settings().freebuff_port
        await self._drop()
        info = await cdp.probe(port)
        fresh = info is None
        if info is None:
            try:
                self._process = await cdp.launch_chrome(port=port, profile=profile(), headless=False, plain=True,
                                                        executable=get_settings().browser_choice)
            except cdp.BrowserMissing:
                raise
            except TransportError as exc:
                log.warning("Freebuff's Chrome did not start: %s", exc.message)
                raise FreebuffError("freebuff_window", "Freebuff's Chrome did not start. Another one may still use its profile.", 503) from None
        elif not cdp.has_window(info) or not await _runs_on(info, profile()):
            raise FreebuffError("freebuff_port", f"Port {port} belongs to another program or to another Chrome, which Neura does not use for "
                                "Freebuff. Set QWEN_PROXY_FREEBUFF_PORT to a free port.", 503)
        self._port = port
        tab = await CDPPage.attach(port, url_contains="about:blank" if fresh else SITE.partition("//")[2])
        tab.process = self._process
        try:
            page = self._page_of(tab)
            if fresh or SITE not in tab.url:
                await page.open()
            elif urlsplit(tab.url).path == "/chat":  # a page about the app, not the app
                with contextlib.suppress(NotSent):  # somebody writes there
                    await page.back()
        except BaseException:
            await tab.close()
            raise
        page.left, page.keep = self.store.left, self._keep
        self._tab, self._page = tab, page
        self._tidy_soon(page)
        return page

    async def _drop(self) -> None:
        tab, self._tab, self._page = self._tab, None, None
        self.connected = self._connected_at = None
        self._card_rests = False
        if self._tidying is not None:
            self._tidying.cancel()
        if tab is not None:
            await tab.close()

    async def close(self) -> None:
        """Close the window and what runs in it. The next message opens it again, if Freebuff is on then."""
        await self._drop()
        async with self._opening:  # a Chrome that is just starting is closed too
            await self._drop()
            process, self._process, port, self._port = self._process, None, self._port, None
            if port is not None:  # as its own Quit does, so that the login is saved
                with contextlib.suppress(asyncio.TimeoutError, QwenError):
                    await asyncio.wait_for(cdp.close_browser(port, profile()), CLOSE_WAIT)
            if process is not None and process.poll() is None:
                await asyncio.to_thread(cdp._terminate, process)

    # -- turns ----------------------------------------------------------------

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[FreebuffPage]:
        """The page, for one message and its answer. Waits for those that came before."""
        if self._turns.locked() and self.waiting >= QUEUE:
            raise FreebuffError("freebuff_queue_full", f"{QUEUE} messages wait for Freebuff's window already.", 429)
        began, self.waiting = timing.clock(), self.waiting + 1
        try:
            await self._turns.acquire()
        finally:
            self.waiting -= 1
        timing.current().queued += timing.clock() - began
        page: FreebuffPage | None = None
        try:
            page = await self._ready()
            page.posted = False
            yield page
        except (TransportError, UpstreamTimeout) as exc:
            if isinstance(exc, cdp.BrowserMissing):
                raise
            # Its text can hold what DevTools said of the page.
            log.warning("Freebuff's window: %s", type(exc).__name__)
            message = "Freebuff's window was switched off or closed." if not get_settings().freebuff or page is None or page.closed else (
                "Freebuff's window does not answer. If it is minimized, open it from Neura's dashboard.")
            raise FreebuffError("freebuff_window", message, 503, uncertain=page is not None and page.posted) from None
        finally:
            self._turns.release()
            if page is not None:
                self._tidy_soon(page)

    def _tidy_soon(self, page: FreebuffPage) -> None:
        if self._tidying is not None:
            self._tidying.cancel()
        self._tidying = asyncio.create_task(self._tidy(page)) if page.left else None

    async def _tidy(self, page: FreebuffPage) -> None:
        """Take Neura's text out of the message box as soon as the window is free again, when it was not sent and had to stay there."""
        tries = 0
        while page is self._page and not page.closed:
            with contextlib.suppress(QwenError):
                if not self._turns.locked():  # a message takes it out itself
                    text, free = await page.leftover()
                    if not text and not self._turns.locked():  # gone, or changed: what is there from now on is somebody's
                        page.left = ""
                        self._keep("")
                        return
                    if free and tries == TIDY_MOST:
                        return
                    if free:
                        tries += 1
                        async with self._turns:
                            await page.tidy(text)
            await asyncio.sleep(TIDY_EVERY)

    def _keep(self, left: str) -> None:
        with contextlib.suppress(QwenError):  # a message does not fail for it
            self.store.leave(left)

    def note_error(self, exc: QwenError) -> None:
        self.last_error = {"message": exc.message, "at": time.time()}

    async def look(self, page: FreebuffPage, *, back: bool = False) -> PageState:
        """What the page shows. ``back``: from another view of the app, go to the message box first."""
        state = await page.state()
        if back and state.state == "unknown":
            await page.back()
            state = await page.state()
        if state.state == "signed_out":  # the next account has other services
            self.connected = self._connected_at = None
            self._card_rests = False
        return state

    async def check_connected(self, page: FreebuffPage) -> None:
        """Refuse tools while services are connected to the account that the person did not confirm: what a program's tools return
        could make Freebuff's agent act there."""
        age = CONNECTED_AGE if self.connected is not None or self.store.confirmed(None) else READ_AGAIN
        if self._connected_at is None or time.monotonic() - self._connected_at > age:
            await self._read_connected(page)
        if self.connected != () and not self.store.confirmed(self.connected):
            raise FreebuffError("freebuff_unconfirmed", "Requests with tools wait for you: " + (
                "services are connected to the Freebuff account" if self.connected else
                "Neura cannot read which services are connected to the Freebuff account") + ". Confirm that on Neura's dashboard, under "
                "Freebuff. Nothing was sent.", 409)

    async def _read_connected(self, page: FreebuffPage) -> None:
        try:
            self.connected = await page.connected()
        except BaseException:  # also when it was cancelled
            self.connected = self._connected_at = None
            raise
        self._connected_at = time.monotonic()
        self._gave_way = self._card_rests = False
        self.store.seen(self.connected)

    # -- the dashboard --------------------------------------------------------

    async def state(self) -> PageState | None:
        """What the window shows now; None: it is not open. Nothing is started for it."""
        page = self._page
        if page is None or page.closed:
            return None
        if self._reading is not None and not self._reading.done():
            return self._while_reading()
        if self._turns.locked():
            return PageState("busy", visible=self.visible)
        try:
            state = await self.look(page)
        except QwenError:
            return PageState("unknown", "Freebuff's window does not answer.")
        self.visible = state.visible
        if state.state == "ready" and self._connected_at is None and not self._card_rests and not self._turns.locked():
            self._reading = asyncio.create_task(self._read_once(page))
            return self._while_reading()
        return state

    def _while_reading(self) -> PageState:
        """Not ready yet while nothing is known of the services: the card then looks again soon."""
        if self._connected_at is not None or self._gave_way or self._card_rests:
            return PageState("ready", visible=self.visible)
        return PageState("starting", "Neura is reading which services are connected to Freebuff.", visible=self.visible)

    async def _read_once(self, page: FreebuffPage) -> None:
        """The services, for the card, when somebody has just signed in. Once: also when they cannot be read. A request with tools then
        reads them itself."""
        async with self._turns:
            if page is not self._page or self._connected_at is not None:
                return
            try:
                if (await self.look(page)).state == "ready":
                    await self._read_connected(page)
                    if self.connected is None:
                        self._connected_at, self._card_rests = None, True
            except NotSent:
                self._gave_way = True  # somebody writes there; nothing was touched, so the next look can try again
            except QwenError as exc:
                log.info("Freebuff's connected services were not read: %s", type(exc).__name__)
                self._card_rests = page is self._page

    async def open_window(self) -> None:
        """Start the Chrome, or bring its window to the front. The person has just asked for it."""
        try:
            page = await self._ready()
            await self._raise()
            if not self._turns.locked():
                async with self._turns:
                    with contextlib.suppress(FreebuffError):  # the window is open, which is what was asked for
                        if (await self.look(page, back=True)).state == "ready":
                            await self._read_connected(page)
                            await page.new_chat()
        except (TransportError, UpstreamTimeout) as exc:
            if isinstance(exc, cdp.BrowserMissing):
                raise
            log.warning("Freebuff's window: %s", type(exc).__name__)
            raise FreebuffError("freebuff_window", "Freebuff's window could not be opened.", 503) from None

    async def _raise(self) -> None:
        # Not notify.bring_forward: that one counts for the order of the Qwen accounts' windows.
        tab = self._tab
        if tab is None:
            return
        with contextlib.suppress(QwenError):
            found = await tab.send("Browser.getWindowForTarget", timeout=5)
            if (found.get("bounds") or {}).get("windowState") == "minimized":
                await tab.send("Browser.setWindowBounds", {"windowId": found["windowId"], "bounds": {"windowState": "normal"}}, timeout=5)
            await tab.send("Page.bringToFront", timeout=5)
            title = str(await tab.evaluate("document.title", await_promise=False, timeout=5, gesture=False) or "")
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.to_thread(notify._focus_os_window, title, tab), notify._FOCUS_OS_TIMEOUT)


async def _runs_on(info: dict[str, Any], folder: Path) -> bool:
    """Whether the Chrome of a ``cdp.probe`` answer has the profile ``folder`` open."""
    try:
        browser = await CDPPage.connect(str(info["webSocketDebuggerUrl"]))
        try:
            line = str((await browser.send("SystemInfo.getInfo", timeout=5)).get("commandLine") or "")
        finally:
            await browser.close()
    except (KeyError, TransportError, UpstreamTimeout):
        return False
    return cdp._has_profile(line, folder)
