"""The captcha view on a real headless Chrome: a drag in each layout, at each browser zoom and at two device scales, what is in the
picture, and what a capture does to the page.

Local pages (tests/fixtures/captcha_view), a Chrome of its own per zoom with its own port and profile (never the user's 9222), no
network. From the WebSocket of the app to Chrome nothing is fake. Skipped when no Chromium-based browser is found.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import http.server
import json
import logging
import math
import random
import socket
import subprocess
import threading
import time
from pathlib import Path

import aiohttp
import pytest

from captcha_view_fakes import PORT, Page, reach
from qwen_proxy import captcha, captcha_view, cdp, notify
from qwen_proxy.browser import BrowserTransport
from qwen_proxy.captcha import CaptchaState, wait_for_human
from qwen_proxy.cdp import CDPPage
from qwen_proxy.client import QwenClient
from qwen_proxy.errors import TransportError
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, get_settings, set_settings

FIXTURES = Path(__file__).parent / "fixtures" / "captcha_view"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:
        if path.startswith("/baxia/"):                    # the fixtures of test_captcha_page
            self.directory = str(FIXTURES.parent / "captcha")
            path = path.removeprefix("/baxia")
        return super().translate_path(path)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(FIXTURES)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def start(executable, folder: Path, zoom: float, scale: float) -> tuple[subprocess.Popen, int]:
    """A browser zoom is a preference of the profile; DevTools has none."""
    (folder / "Default").mkdir(parents=True)
    level = math.log(zoom) / math.log(1.2)
    (folder / "Default" / "Preferences").write_text(json.dumps({"partition": {"default_zoom_level": {"x": level}}}), encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != cdp.DEFAULT_PORT
    args = cdp._chrome_args(executable, port, folder, True)
    args[-1:] = [f"--force-device-scale-factor={scale}", "--window-size=1280,1000", args[-1]]
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), port


@pytest.fixture(scope="module", params=[(1, 1), (0.8, 1), (1.5, 1), (1, 1.5), (1, 2), (1.5, 2)], ids=lambda value: f"zoom{value[0]}-scale{value[1]}")
def chrome(request, tmp_path_factory):
    try:
        executable = cdp.find_browser(None)
    except TransportError:
        pytest.skip("no Chromium-based browser installed")
    zoom, scale = request.param
    proc, port = start(executable, tmp_path_factory.mktemp("chrome"), zoom, scale)
    yield port, zoom, scale
    cdp._terminate(proc)


@pytest.fixture
async def open_captcha(chrome, site, monkeypatch):
    """Opens a captcha in the Chrome, and the view on it through the app."""
    port, zoom, scale = chrome
    monkeypatch.setattr(captcha, "CAPTCHA", CaptchaState())
    monkeypatch.setattr(captcha, "_POLL", 0.02)
    monkeypatch.setattr(notify, "_focus_os_window", lambda title, page: None)
    monkeypatch.setattr(BrowserTransport, "_BAXIA_TIMEOUT", 0.0)
    notify.set_sound(False)
    notify.set_focus(False)
    set_settings(Settings(port=PORT, captcha_view=True, code_mode="off", update_check=False, chat_title=""))
    until = time.monotonic() + 90
    while await cdp.probe(port) is None:
        assert time.monotonic() < until, "Chrome did not open DevTools"
        await asyncio.sleep(0.2)
    opened: list[BrowserTransport] = []
    tabs: list[CDPPage] = []

    async def opener(kind: str, scroll: int = 0, address: str = "", ready: str = "window.ready === true"):
        async with aiohttp.ClientSession() as http, http.put(f"http://127.0.0.1:{port}/json/new?about:blank") as response:
            target = await response.json(content_type=None)
        blank = await CDPPage.connect(target["webSocketDebuggerUrl"])
        tabs.append(blank)
        await blank.send("Page.bringToFront")             # one behind another tab draws nothing
        # The transport takes the tab whose address has this in it.
        await blank.send("Page.navigate", {"url": f"{site}/{address or f'page.html?kind={kind}'}&chat.qwen.ai"})
        async with asyncio.timeout(60):
            while not await look(blank, f"{ready} && document.readyState === 'complete'"):
                await asyncio.sleep(0.05)
        await look(blank, f"scrollTo(0, {scroll})")
        async with asyncio.timeout(60):                   # its first frame brings a scrollbar, and with that a resize of its own
            while scroll and not await look(blank, "windows.some((text) => text.includes('scroll'))"):
                await asyncio.sleep(0.02)
        await look(blank, "windows.length = 0")
        transport = BrowserTransport(get_settings(), port=port)
        opened.append(transport)
        await transport.start()
        app = create_app(backend_factory=lambda: None)
        app.state.backend = QwenClient(transport)
        assert await look(blank, "devicePixelRatio") == pytest.approx(zoom * scale)
        return blank, transport, Page(app)

    yield opener
    for transport in opened:
        await transport.close()
    for tab in tabs:
        with contextlib.suppress(Exception):
            await tab.send("Page.close", timeout=5)
        await tab.close()
    notify.set_sound(None)
    notify.set_focus(None)


async def look(page: CDPPage, expression: str):
    with contextlib.suppress(TransportError):
        return await page.evaluate(expression, timeout=20)
    return None


async def colours(page: CDPPage, jpeg: bytes) -> dict:
    """How many pixels of the picture are red (beside the captcha) and green (its handle), and where the green ones begin."""
    return await page.evaluate("""(async () => {
      const bitmap = await createImageBitmap(await (await fetch('data:image/jpeg;base64,%s')).blob());
      const canvas = new OffscreenCanvas(bitmap.width, bitmap.height), ink = canvas.getContext('2d');
      ink.drawImage(bitmap, 0, 0);
      const {data} = ink.getImageData(0, 0, bitmap.width, bitmap.height);
      const found = {width: bitmap.width, height: bitmap.height, red: 0, reddish: 0, green: 0, left: bitmap.width, top: bitmap.height};
      for (let i = 0; i < data.length; i += 4) {
        const [r, g, b] = data.subarray(i, i + 3);
        if (r > 150 && g < 100 && b < 100) found.red++;
        if (r - g > 30 && r - b > 30) found.reddish++;
        if (g > 120 && r < 90 && b < 90) {
          found.green++;
          found.left = Math.min(found.left, (i / 4) %% bitmap.width);
          found.top = Math.min(found.top, Math.floor(i / 4 / bitmap.width));
        }
      }
      return found;
    })()""" % base64.b64encode(jpeg).decode())


def drag() -> list[tuple[str, float, float, float]]:
    """A finger on the handle, 230 px to the right: what, x and y in the captcha, when (ms)."""
    dice = random.Random(3)
    steps = [("down", 70.0, 177.0, 1234.5)]
    while steps[-1][1] < 300:
        _, x, y, at = steps[-1]
        steps.append(("move", x + dice.uniform(0, 6), y + dice.uniform(-1, 1), at + dice.uniform(3, 14)))
    return [*steps, ("up", *steps[-1][1:3], steps[-1][3] + 40)]


# In "shade" and the ones after it the element that holds the captcha is larger than the captcha, and most of it shows the chat.
@pytest.mark.parametrize("kind", ["frame", "page", "puzzle", "parts", "shade", "loose", "big", "grown", "wrapper"])
async def test_a_drag_reaches_the_captcha_as_it_was_made_and_the_picture_shows_nothing_else(chrome, open_captcha, kind):
    _, zoom, scale = chrome
    page, transport, phone = await open_captcha(kind, scroll=300)
    number = await phone.live()
    head, jpeg = phone.pictures[0]
    seen = await colours(page, jpeg)
    size = head["width"], head["height"]
    assert size == pytest.approx((420, 320), abs=2.1 / zoom)
    assert (seen["width"], seen["height"]) == pytest.approx((size[0] * zoom * scale, size[1] * zoom * scale), abs=1)
    assert seen["red"] == 0 and seen["green"] > 0
    assert (seen["left"], seen["top"]) == pytest.approx((50 * zoom * scale, 160 * zoom * scale), abs=2 * zoom * scale)

    steps, began, sent = drag(), asyncio.get_running_loop().time(), []
    for what, x, y, at in steps:
        await asyncio.sleep(max(0, (at - steps[0][3]) / 1000 - (asyncio.get_running_loop().time() - began)))
        sent.append((what, x / size[0], y / size[1], at))
        phone.event(*sent[-1], number)
    assert await phone.end() == "solved"
    got = await page.evaluate("got")
    assert [event["type"] for event in got] == [f"pointer{what}" for what, *_ in steps]
    slack = 1.5 + 1 / zoom                                # whole pixels of the box, and Chrome's own of an event
    for event, (what, x, y, at) in zip(got, steps, strict=True):
        assert (event["x"], event["y"]) == pytest.approx((x, y), abs=slack), what
        assert event["t"] - got[0]["t"] == pytest.approx(at - steps[0][3], abs=0.5)
        assert event["buttons"] == (0 if what == "up" else 1) and event["trusted"] and event["pointer"] == "mouse"
    assert await page.evaluate("windows") == []           # no capture made the page believe that its window changed
    assert len(phone.pictures) > 3                        # and there were some during the drag
    for _, jpeg in phone.pictures[1:]:
        assert (await colours(page, jpeg))["red"] == 0


async def test_a_round_corner_shows_nothing_of_what_is_behind_it(chrome, open_captcha):
    page, _, phone = await open_captcha("round")
    await phone.live()
    head, jpeg = phone.pictures[0]
    assert 400 < head["width"] < 412 and 300 < head["height"] < 312 and (await colours(page, jpeg))["red"] == 0


async def test_a_frame_with_an_opaque_page_over_the_whole_window_is_cut_to_the_captcha(chrome, open_captcha):
    _, _, phone = await open_captcha("sheet")
    await phone.live()
    assert (phone.pictures[0][0]["width"], phone.pictures[0][0]["height"]) == pytest.approx((420, 320), abs=3)


@pytest.mark.parametrize("kind", [*(f"{kind}&radius={radius}" for kind in ("framed", "dialog", "clipped", "halves", "uneven") for radius in (8, 12, 16)),
                                  "framed&radius=0", "clipped&radius=0", "pill"])
async def test_the_edge_of_an_ordinary_dialog_is_cut_off(chrome, open_captcha, kind):
    """Round corners, a half transparent border, a shadow, a part that is narrower: the box goes in by that, and no further."""
    page, transport, phone = await open_captcha(kind, scroll=300)
    number = await phone.live()
    head, jpeg = phone.pictures[0]
    seen, box = await colours(page, jpeg), captcha_view.VIEW._session._now.box
    name, _, radius = kind.partition("&radius=")
    drawn = chrome[1] * chrome[2]                         # a border is whole pixels of the screen
    border = 2 * max(1, math.floor(drawn)) / drawn if name in ("framed", "dialog", "clipped") else 0
    # At each side: the corner (half the width in "pill"), what is not the captcha's there, and the rest of a pixel.
    most = 2 * (0.3 * int(radius or 210) + {"framed": border / 2, "clipped": border / 2, "uneven": 3}.get(name, 0) + 1 / chrome[1])
    for side, whole in ((head["width"], 420 + border), (head["height"], 320 + border)):
        assert whole - most - 0.01 <= side <= whole + 0.01
    assert seen["reddish"] == 0 and seen["green"] > 0
    place = (61 + 70 - box.left) / box.width, (47 + 177 - box.top) / box.height
    for what, at in (("down", 10), ("up", 60)):
        phone.event(what, *place, at, number)
    async with asyncio.timeout(30):
        while len(got := await page.evaluate("got")) < 2:
            await asyncio.sleep(0.02)
    assert [(event["type"], event["x"], event["y"]) for event in got] == [
        (what, pytest.approx(70, abs=2), pytest.approx(177, abs=2)) for what in ("pointerdown", "pointerup")]
    phone.leave()
    await phone.done()


@pytest.mark.parametrize("kind,size", [
    ("in:contain", (200, 150)), ("in:willchange", (200, 150)), ("in:clip", "effect"), ("in:collapse", "transparent"), ("in:details", "not filled"),
    ("contain", (390, 290)), ("willchange", (390, 290)), ("strip", "covered"), ("column", "covered"), ("dot", "covered")])
async def test_nothing_of_the_chat_shows_where_the_captcha_is_cut_or_crossed(chrome, open_captcha, kind, size):
    """``size``: of the part that is shown, without the round corners, or why there is no picture of it."""
    page, transport, _ = await open_captcha(kind)
    seen = await captcha_view.look(transport._page)
    if isinstance(size, str):
        assert seen.kind == "elsewhere" and seen.box is None and seen.why.startswith(size + "; ")
        return
    assert (seen.box.width, seen.box.height) == pytest.approx(size, abs=2.1 / chrome[1])
    assert (await colours(page, await captcha_view.capture(transport._page, seen.box)))["reddish"] == 0


@pytest.mark.parametrize("kind", ["framed", "clipped", "dialog", "halves"])
async def test_no_pixel_beside_the_captcha_wherever_it_lies(chrome, open_captcha, kind):
    """Between the pixels of the page and of the screen, with a border that is no whole pixel of the page."""
    page, transport, _ = await open_captcha(f"{kind}&radius=0")
    for step in range(8):
        await look(page, f"document.querySelector('.box').style.cssText += ';left:{61 + step * 0.137}px;top:{47 + step * 0.231}px'")
        seen = await captcha_view.look(transport._page)
        assert seen.box is not None and seen.box.width > 416
        assert (await colours(page, await captcha_view.capture(transport._page, seen.box)))["reddish"] == 0, step


HOLDS = [("fixed", css, True) for css in ("will-change:transform", "will-change:top, filter", "will-change:-webkit-transform", "will-change:offset-path",
                                          "will-change:contain", "transform-style:preserve-3d", "contain:layout", "perspective:0px")]
HOLDS += [("fixed", css, False) for css in ("will-change:opacity", "will-change:top, contents", "will-change:scroll-position", "will-change:position",
                                            "will-change:transform-origin", "contain:size", "contain:style")]
HOLDS += [("absolute", "will-change:position", True), ("absolute", "will-change:opacity", False)]


async def test_a_captcha_is_cut_by_what_holds_it_and_by_nothing_else(chrome, open_captcha):
    if chrome[1:] != (1, 1):
        pytest.skip("once is enough")
    page, transport, _ = await open_captcha("held")
    wrong = []
    for position, css, holds in HOLDS:
        await page.evaluate(f"""(() => {{
          document.getElementById('held').style.cssText = 'margin:47px 0 0 61px;width:200px;height:150px;overflow:hidden;{css}';
          document.querySelector('.box').style.position = '{position}';
        }})()""")
        # What Chrome itself does with these values.
        assert await page.evaluate("document.querySelector('.box').getBoundingClientRect().left") == (61 if holds else 0), css
        seen = await captcha_view.look(transport._page)
        if seen.box is None or (seen.box.width, seen.box.height) != ((200, 150) if holds else (420, 320)):
            wrong.append((position, css, seen))
        else:
            assert (await colours(page, await captcha_view.capture(transport._page, seen.box)))["reddish"] == 0, css
    assert wrong == []


@pytest.mark.parametrize("css", ["transform:translate(-50%,-50%)", "translate:-50% -50%", "translate:-50% -50%;scale:0.98"])
async def test_no_pixel_beside_a_captcha_that_a_transform_puts_between_the_pixels(chrome, open_captcha, css):
    _, zoom, scale = chrome
    size = 0.98 if "scale" in css else 1
    page, transport, phone = await open_captcha("page")
    for step in range(8):
        await look(page, f"document.querySelector('.box').style.cssText = 'left:{271 + step * 0.137}px;top:{207 + step * 0.231}px;{css}'")
        await look(page, "new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done(1))))")
        seen = await captcha_view.look(transport._page)
        assert seen.box is not None and seen.box.width > 420 * size - 4 / (zoom * scale)
        assert (await colours(page, await captcha_view.capture(transport._page, seen.box)))["reddish"] == 0, step
    number = await phone.live()                           # and a tap on the handle in the picture is one on the handle
    shown = await colours(page, phone.pictures[0][1])
    place = [(shown[edge] + half * size * zoom * scale) / shown[side] for edge, half, side in (("left", 20, "width"), ("top", 17, "height"))]
    for what, at in (("down", 10), ("up", 60)):
        phone.event(what, *place, at, number)
    async with asyncio.timeout(30):
        while len(got := await page.evaluate("got")) < 2:
            await asyncio.sleep(0.02)
    assert (got[0]["x"], got[0]["y"]) == pytest.approx((70 * size, 177 * size), abs=1.5)
    phone.leave()
    await phone.done()


def reasons(caplog) -> list[str]:
    """What the log says of captchas that cannot be shown; nothing else of the page is in there."""
    said = [record.getMessage() for record in caplog.records if record.name == captcha_view.__name__ and "cannot" in record.getMessage()]
    for private in ("secret", "http", "localhost", ".html", "data:", "svg"):
        assert private not in " ".join(said)
    return said


@pytest.mark.parametrize("kind,why,more", [
    ("gap", "not filled", "; box 61,47 420x320; parts 61,187 420x180 + 61,47 420x130; "), ("glass", "transparent", "; aliyunCaptcha-window 61,47 420x320; "),
    ("faded", "fading", " fading"), ("toast", "covered", " points under DIV"), ("bare", "transparent", " transparent"),
    ("cross", "other origin", "; baxia-dialog-content 61,47 420x320")])
async def test_where_the_chat_would_be_in_the_picture_there_is_none_and_the_log_says_why(chrome, open_captcha, caplog, monkeypatch, kind, why, more):
    caplog.set_level(logging.INFO)
    _, zoom, scale = chrome
    _, transport, phone = await open_captcha(kind)
    assert await phone.hello().end() == "elsewhere" and phone.pictures == []
    [said] = reasons(caplog)
    assert said.startswith(f"captcha view: cannot be shown, account default: {why}; {'slider' if kind == 'cross' else 'puzzle'}; window ")
    assert f", zoom {zoom}, scale {scale}, pinch 1; " in said and more in said + "; "
    caplog.clear()
    monkeypatch.setattr(captcha_view, "_UNCLEAR", 0)
    for _ in range(4):                                    # the list has no button for it, so no session would say why
        assert await captcha_view.kind_of(transport) == "elsewhere"
    assert reasons(caplog) == [said]


@pytest.mark.parametrize("nc", ["", "page"])
async def test_the_dialog_that_baxia_renders(chrome, open_captcha, nc):
    """tests/fixtures/captcha/top.html: a transparent shade, and a white round dialog with the frame or the slider in it."""
    _, transport, _ = await open_captcha("frame", address=f"baxia/top.html?nc={nc}", ready="window.__rendered === true")
    seen = await captcha_view.look(transport._page)
    assert seen.kind == "slider" and seen.box is not None
    assert 400 < seen.box.width < 420 and 300 < seen.box.height < 320


async def test_a_frame_of_another_origin_is_solved_at_the_computer(chrome, open_captcha):
    """A clipped capture leaves the mouse in such a frame shifted by where the clip began."""
    page, transport, phone = await open_captcha("cross")
    assert await phone.hello().end() == "elsewhere" and phone.pictures == []
    assert await captcha_view.kind_of(transport) == "elsewhere"


async def test_a_reload_here_ends_no_wait_with_an_error_and_shows_the_next_captcha(chrome, open_captcha):
    if chrome[1:] != (1, 1):
        pytest.skip("once is enough")
    page, transport, phone = await open_captcha("frame")
    waiting = asyncio.ensure_future(wait_for_human(transport._page, timeout=60))
    first = await phone.live()
    phone.event("down", 70 / 420, 177 / 320, 10, first)
    phone.say({"t": "reload"})
    await phone.until("loading")
    while (await phone.hear(30)).get("state") != "live":
        pass
    assert await phone.picture() > first
    if waiting.done():                                    # the load without a captcha was seen: gone, not solved
        assert captcha.CAPTCHA.last_outcome == "reloaded" and waiting.exception() is None
    else:
        await reach(lambda: captcha.CAPTCHA._reloaded is None)
        waiting.cancel()
    phone.leave()
    await phone.done()


async def test_the_page_sees_no_user_gesture_and_no_trace_of_a_look(chrome, open_captcha):
    if chrome[1:] != (1, 1):
        pytest.skip("once is enough")
    page, transport, _ = await open_captcha("puzzle")
    await transport._page.send("Page.reload")             # opening it here did make gestures
    async with asyncio.timeout(60):
        while (await page.send("Runtime.evaluate", {"expression": "window.ready === true && !navigator.userActivation.hasBeenActive"})).get(
                "result", {}).get("value") is not True:
            await asyncio.sleep(0.05)
    names = "JSON.stringify(Object.getOwnPropertyNames(window).sort())"
    before = await page.send("Runtime.evaluate", {"expression": names, "returnByValue": True})
    for _ in range(3):
        seen = await captcha_view.look(transport._page)
    after = await page.send("Runtime.evaluate", {"expression": names + " + navigator.userActivation.hasBeenActive", "returnByValue": True})
    assert seen.kind == "puzzle" and after["result"]["value"] == before["result"]["value"] + "false"
