"""A slider captcha is only looked at: a person solves it, whatever an old config says.

captcha.py runs through ``wait_for_human`` (what BrowserTransport calls) against tests/fixtures/captcha/: a fake chat
page with baxia's dialog and a punish page with nc.js's slider or its hard block. A local HTTP server serves it to a
headless Chrome launched for this module on its own port and profile (never the user's 9222). Every CDP call is
recorded and audited. Those tests skip when no Chromium-based browser is found.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import http.server
import socket
import subprocess
import threading
import warnings
from pathlib import Path

import aiohttp
import pytest

from qwen_proxy import captcha, cdp, notify, tab_state
from qwen_proxy.browser import BrowserTransport
from qwen_proxy.captcha import CaptchaState, wait_for_human
from qwen_proxy.cdp import CDPPage
from qwen_proxy.errors import CaptchaRequired, QwenBlocked, TransportError
from qwen_proxy.settings import Settings, get_settings, load_settings, set_settings

FIXTURES = Path(__file__).parent / "fixtures" / "captcha"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name, value in {"_POLL": 0.02, "_BEEP_EVERY": 0.05, "_BLOCK_CHECK": 0.1}.items():
        monkeypatch.setattr(captcha, name, value)
    monkeypatch.setattr(captcha, "CAPTCHA", CaptchaState())
    beeps: list[int] = []
    monkeypatch.setattr(notify, "beep", lambda: beeps.append(1))
    monkeypatch.setattr(notify, "_focus_os_window", lambda title, page: None)
    notify.set_focus(False)
    yield beeps
    captcha.CAPTCHA.unblock()
    notify.set_sound(None)
    notify.set_focus(None)


@pytest.fixture
def old_config(monkeypatch):
    """The settings of the slider solver that Neura once had, still in somebody's environment."""
    monkeypatch.setenv("QWEN_PROXY_CAPTCHA_SOLVE", "1")
    monkeypatch.setenv("QWEN_PROXY_CAPTCHA_SOLVE_ATTEMPTS", "2")
    set_settings(load_settings())


# -- the fake punish page in a private headless Chrome --------------------------------------


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(FIXTURES)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


class Chrome:
    """The module's headless Chrome (own port and profile, never 9222), launched again when it died.

    Once, mid-suite, it went away ("DevTools socket closed", then connection refused) and every later test of
    the module failed; :meth:`port` checks it before each page is opened.
    """

    def __init__(self, executable: str, profiles) -> None:
        self.executable = executable
        self.profiles = profiles
        self.proc: subprocess.Popen | None = None
        self._port = 0
        self.launches = 0

    async def port(self) -> int:
        if self.proc is not None and self.proc.poll() is None and await cdp.probe(self._port) is not None:
            return self._port
        if self.proc is not None:
            # The exit code tells a crash from a kill by something else; keep it for whoever reads the run.
            warnings.warn(f"headless Chrome on port {self._port} is gone (exit code {self.proc.poll()}); "
                          "launching another", stacklevel=1)
            cdp._terminate(self.proc)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self._port = sock.getsockname()[1]
        assert self._port != cdp.DEFAULT_PORT
        self.proc = await cdp.launch_chrome(port=self._port, profile=self.profiles.mktemp("chrome-profile"),
                                            headless=True, executable=self.executable)
        self.launches += 1
        return self._port

    def stop(self) -> None:
        if self.proc is not None:
            cdp._terminate(self.proc)


@pytest.fixture(scope="module")
def headless_chrome(tmp_path_factory):
    try:
        executable = cdp.find_browser(None)
    except TransportError:
        pytest.skip("no Chromium-based browser installed")
    browser = Chrome(executable, tmp_path_factory)
    yield browser
    browser.stop()


class RecordingPage(CDPPage):
    """A real DevTools session that keeps every command sent through it."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[tuple[str, dict]] = []

    async def send(self, method, params=None, *, timeout=30):
        self.calls.append((method, dict(params or {})))
        return await super().send(method, params, timeout=timeout)

    async def look(self, expression: str):
        """Read the page without the read showing up in ``calls``."""
        result = await CDPPage.send(self, "Runtime.evaluate", {"expression": expression, "returnByValue": True})
        return (result.get("result") or {}).get("value")


@pytest.fixture
async def open_page(headless_chrome, site):
    pages: list[RecordingPage] = []

    async def opener(query: str) -> RecordingPage:
        port = await headless_chrome.port()
        async with aiohttp.ClientSession() as session:
            async with session.put(f"http://127.0.0.1:{port}/json/new?about:blank") as resp:
                target = await resp.json(content_type=None)
        page = await RecordingPage.connect(target["webSocketDebuggerUrl"], _target=target)
        pages.append(page)
        await CDPPage.send(page, "Page.navigate", {"url": f"{site}/top.html?{query}"})
        for _ in range(200):
            if await page.look("window.__rendered === true && document.readyState === 'complete'"):
                break
            await asyncio.sleep(0.025)
        else:
            raise AssertionError("the fake page did not load")
        return page

    yield opener
    for page in pages:
        if not page.closed:
            with contextlib.suppress(Exception):
                await CDPPage.send(page, "Page.close", timeout=5)
        await page.close()


FOCUS = {"Page.bringToFront"}                                     # notify.focus_chrome, for the person
READS = {captcha._VISIBLE_JS, captcha._NC_JS, tab_state.TAB_JS}   # the tab read adds getWindowForTarget


async def untouched(page: RecordingPage, *, focus: bool = False) -> None:
    """No input was sent to the page and none reached it; besides reads only (with focus on) bringToFront."""
    assert [call for call in page.calls if call[0].startswith("Input.")] == []
    assert await page.look("window.__events") == []
    assert {method for method, _ in page.calls} <= {"Runtime.evaluate", "Browser.getWindowForTarget"} | (FOCUS if focus else set())
    reads = {params["expression"] for method, params in page.calls if method == "Runtime.evaluate"}
    assert reads <= READS | ({"document.title"} if focus else set())


async def handed_over(*waiting: asyncio.Future) -> None:
    for _ in range(800):
        if captcha.CAPTCHA.handed_to_human or all(w.done() for w in waiting):
            break
        await asyncio.sleep(0.02)
    assert captcha.CAPTCHA.handed_to_human == 1 and captcha.CAPTCHA.pending


async def person_solves(page: RecordingPage, *waiting: asyncio.Future) -> list:
    """Once the captcha is handed over, the person in Chrome solves it; returns what each waiter ended with."""
    await handed_over(*waiting)
    await asyncio.sleep(0.12)                     # a beep or two
    await page.look("document.getElementById('dialog').style.display = 'none'")
    results = await asyncio.gather(*waiting, return_exceptions=True)
    assert captcha.CAPTCHA.snapshot()["last_outcome"] == "solved" and not captcha.CAPTCHA.pending
    return results


def waiter(page: RecordingPage, timeout: float = 30) -> asyncio.Future:
    return asyncio.ensure_future(wait_for_human(page, timeout=timeout))


@pytest.mark.parametrize("query", ["mode=ok", "mode=ok&nc=page"])
async def test_a_slider_gets_no_input_and_goes_to_the_person_at_once(open_page, fast, old_config, query):
    notify.set_focus(True)
    page = await open_page(query)
    began = asyncio.get_running_loop().time()
    waiting = [waiter(page), waiter(page)]
    await handed_over(*waiting)
    assert asyncio.get_running_loop().time() - began < 2
    assert captcha.CAPTCHA.snapshot()["state"] == "waiting"
    assert await person_solves(page, *waiting) == [None, None]
    assert fast and ("Page.bringToFront", {}) in page.calls       # the person was called
    assert captcha.CAPTCHA.count == 1
    await untouched(page, focus=True)


async def test_a_slider_nobody_solves_times_out_untouched(open_page, fast, old_config):
    page = await open_page("mode=ok")
    with pytest.raises(CaptchaRequired, match="not solved within"):
        await wait_for_human(page, timeout=1)
    assert captcha.CAPTCHA.snapshot()["last_outcome"] == "timeout" and fast
    await untouched(page)


@pytest.mark.parametrize("query", ["mode=blocknow", "mode=blocknow&nc=page"])
async def test_a_block_already_showing_answers_every_waiter_at_once(open_page, query):
    page = await open_page(query)
    began = asyncio.get_running_loop().time()
    results = await asyncio.wait_for(asyncio.gather(waiter(page), waiter(page), return_exceptions=True), 10)
    assert asyncio.get_running_loop().time() - began < 2
    assert all(isinstance(r, QwenBlocked) for r in results), results
    assert 295 < results[0].retry_after <= 300 and results[0].http_status == 503
    snap = captcha.CAPTCHA.snapshot()
    assert snap["state"] == "blocked" and snap["last_outcome"] == "blocked" and not snap["pending"]
    assert snap["blocked"]["code"] == "300" and snap["blocked"]["detail"] == "aB3xYz" and snap["handed_to_human"] == 0
    calls = len(page.calls)
    with pytest.raises(QwenBlocked):                              # a later waiter: no wait, no page read
        await wait_for_human(page, timeout=30)
    assert len(page.calls) == calls
    await untouched(page)


async def test_a_persons_drag_that_ends_in_a_block_ends_the_wait(open_page):
    page = await open_page("mode=ok")
    waiting = waiter(page)
    await handed_over(waiting)
    frame = "document.querySelector('iframe').contentDocument"
    await page.look(f"{frame}.getElementById('nocaptcha').innerHTML = '<div class=\"errloading\">blocked (error:xY12ab)</div>'")
    with pytest.raises(QwenBlocked):
        await asyncio.wait_for(waiting, 5)
    assert captcha.CAPTCHA.snapshot()["blocked"]["detail"] == "xY12ab"
    await untouched(page)


async def test_block_backoff_zero_waits_for_a_person(open_page):
    set_settings(Settings(block_backoff=0))
    page = await open_page("mode=blocknow")
    await person_solves(page, waiter(page))
    assert not captcha.CAPTCHA.blocked
    await untouched(page)


async def test_a_dead_browser_is_launched_again_for_the_next_page(open_page, headless_chrome):
    await open_page("mode=ok")
    launches, old = headless_chrome.launches, headless_chrome.proc
    old.kill()                                           # what the review run saw: Chrome gone mid-module
    old.wait(timeout=10)
    with pytest.warns(UserWarning, match=r"is gone \(exit code"):
        page = await open_page("mode=ok")
    assert headless_chrome.launches == launches + 1 and headless_chrome.proc is not old
    await person_solves(page, waiter(page))


# -- through BrowserTransport (the caller), on the fake DevTools of test_b_browser -----------------


async def test_a_request_behind_a_slider_waits_for_the_person_without_any_input(old_config):
    from test_b_browser import CHALLENGE, FakeChrome, Resp
    from test_b_browser import fast as fast_transport

    async with FakeChrome() as chrome:
        tab = chrome.add_tab("https://chat.qwen.ai/c/abc")
        plain = tab.evaluate

        def evaluate(expression):
            if "baxia-nc-container" in expression and expression != captcha._VISIBLE_JS:
                return {"state": "ready", "index": 1, "distance": 260, "left": 0, "x": 300.0, "y": 200.0, "scale": 1}
            return plain(expression)

        tab.evaluate = evaluate
        answers = iter([Resp(ct="text/html", text=CHALLENGE), Resp(text='{"success": true}')])

        def route(args):
            tab.captcha = "slider" if len(tab.started) == 1 else None
            return next(answers)

        chrome.routes["/api/v2/x"] = route
        transport = fast_transport(BrowserTransport(get_settings(), port=chrome.port))
        try:
            sending = asyncio.ensure_future(transport.fetch_json("/api/v2/x"))
            await handed_over(sending)
            await asyncio.sleep(0.2)
            assert not sending.done() and tab.inputs == []
            tab.captcha = None                           # the person solved it
            assert await sending == {"success": True}
        finally:
            await transport.close()
    assert tab.inputs == [] and captcha.CAPTCHA.snapshot()["last_outcome"] == "solved"


def test_health_and_dashboard_status_count_what_was_left_to_the_person():
    from test_dashboard_api import serve

    captcha.CAPTCHA.begin()
    assert captcha.CAPTCHA.hand_to_human() and not captcha.CAPTCHA.hand_to_human()      # once per captcha
    with serve(Settings()) as http:
        health = http.get("/health").json()["captcha"]
        status = http.get("/ui/api/status").json()["health"]["captcha"]
    for snap in (health, status):
        assert snap["handed_to_human"] == 1 and snap["state"] == "waiting" and "solver" not in snap
