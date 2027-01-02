"""freebuff/page.py in a real headless Chrome of its own (test_captcha_page's) on a fake of Freebuff's page, tests/fixtures/freebuff/site.html.

It shows that the page is used with real input and read from its own stream. Whether the real page still looks like the fake, nothing
here can show. The product itself never starts a headless Chrome."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import aiohttp
import pytest

from qwen_proxy.cdp import CDPPage
from qwen_proxy.errors import UpstreamTimeout
from qwen_proxy.freebuff import page as page_mod
from qwen_proxy.freebuff import session as session_mod
from qwen_proxy.freebuff.page import Finished, FreebuffError, FreebuffPage, MessageTooLong, NotSent, PageState, _screen, _time_in, trouble
from qwen_proxy.freebuff.stream import Delta
from qwen_proxy.settings import Settings, config_dir, set_settings
from test_captcha_page import RecordingPage, headless_chrome  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures" / "freebuff"
HARD = "Format\n\n\n        eight spaces\n\tone tab\ndouble  spaces\ntrailing   \n- a dash\n- another\n# hash\n1. one\n```\ncode\n```\n@ at\n/ slash\n\U0001f642\n\nlast"


def frame(*events, status="running", **more) -> dict:
    return {"v": 1, "status": status, "error": None, "events": list(events), "questions": [], **more}


def event(number: int, kind: str, payload) -> dict:
    return {"id": str(number), "kind": kind, "payload": payload}


def answer(*pieces: str) -> list[dict]:
    """An answer as it was seen: live text first, then the same text committed."""
    found = [frame(event(2, "event", {"type": "start"}))]
    for n, piece in enumerate(pieces, 3):
        found += [frame(preview={"base": str(n - 1), "parts": [{"kind": "text", "text": piece[:3]}]}), frame(event(n, "chunk", piece))]
    return [*found, frame(event(90, "event", {"type": "finish"})), frame(status="completed")]


def apps(*connections: dict) -> dict:
    return {"available": True, "connections": list(connections), "featured": [{"slug": "gmail", "name": "Gmail"}], "categories": [
        {"name": "Mail", "apps": [{"slug": "gmail", "name": "Gmail"}, {"slug": "slack", "name": "Slack"}]}, {"name": "Notes", "apps": [{"slug": "notion", "name": "Notion"}]}]}


class Site(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.reset()

    def reset(self) -> None:
        self.prompts: list[dict] = []
        self.asked: list[str] = []
        self.projects: list[str] = []
        self.newcomer = False  # a new account has a card with its first steps
        self.advert, self.suggests = False, None  # what comes after an answer
        self.chats: dict[str, list[str]] = {}
        self.script: list[dict] = answer("Hello")
        self.answers = None  # prompt -> script
        self.cut: int | None = None  # frames until the stream breaks off, once
        self.skip = 0  # frames that the next stream leaves out
        self.runs: dict[str, str] = {}
        self.chat_of: dict[str, str] = {}
        self.says = lambda chat: chat  # what the record of a run says of its chat
        self.post_wait = 0.0
        self.list_wait, self.list_status, self.list_more = 0.25, 200, None
        self.apps: dict = apps()
        self.servers: dict[str, object] = {"/custom-mcp": [], "/custom-mcp/local": []}
        self.broken: str | None = None  # the list of services that is answered with an error
        self.status, self.kind, self.echo = 200, "submitted", lambda prompt: prompt
        self.cancelled = threading.Event()
        self.goes = threading.Event()
        self.goes.set()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def reply(self, body: bytes, kind: str = "application/json", status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        site, body = self.server, self.rfile.read(int(self.headers.get("Content-Length") or 0))
        site.asked.append("POST " + self.path)
        if self.path == "/api/cancel":
            site.cancelled.set()
            return self.reply(b"{}")
        sent = json.loads(body)
        site.prompts.append(sent)
        if site.status != 200:
            return self.reply(b"{}", status=site.status)
        thread = sent["thread"] or f"t-{len(site.prompts)}"
        site.thread = thread
        site.chats.setdefault(thread, []).append(sent["prompt"])
        site.runs[thread] = f"r-{len(site.prompts)}"
        site.chat_of[site.runs[thread]] = thread
        time.sleep(site.post_wait)
        self.reply(json.dumps({"kind": site.kind, "instanceId": "i-" + thread, "thread": thread, "run": site.runs[thread]}).encode())

    def do_GET(self) -> None:
        site, path = self.server, urlsplit(self.path).path
        if path.startswith("/api/"):
            site.asked.append("GET " + path)
        if path == "/api/state":
            self.reply(json.dumps({"chats": site.chats, "runs": site.runs, "newcomer": site.newcomer, "advert": site.advert, "suggests": site.suggests}).encode())
        elif path.endswith("/history/projects"):
            time.sleep(site.list_wait)
            items = [{"id": "p-" + name, "name": name, "mode": "chat"} for name in site.projects]
            self.reply(b"" if site.list_status == 304 else json.dumps({"items": items, "nextCursor": site.list_more}).encode(), status=site.list_status)
        elif path.endswith("/cloud/integrations") or "/cloud/custom-mcp" in path:
            what = "" if path.endswith("/integrations") else path.partition("/cloud")[2]
            self.reply(json.dumps(site.servers[what] if what else site.apps).encode(), status=500 if what == site.broken else 200)
        elif path.endswith("/events"):
            self.events(site, int(path.split("/")[-2].removeprefix("r-")))
        elif path == "/api/made":
            site.projects.append(unquote(urlsplit(self.path).query))
            self.reply(b"{}")
        elif "/history/runs/" in path:
            self.reply(json.dumps({"model": "fbc/fake-model", "status": "running", "chatId": site.says(site.chat_of.get(path.rsplit("/", 1)[1]))}).encode())
        elif path.endswith("/stream"):
            self.stream(site)
        elif path.startswith("/api/") or path == "/favicon.ico":
            self.reply(b'data: {"v": 9}\n\n', "text/event-stream")
        else:
            self.reply((FIXTURES / "site.html").read_bytes(), "text/html")

    def events(self, site: Site, run: int) -> None:
        """The stored run, in two parts."""
        if run > len(site.prompts):  # the page of a test that is over
            return self.reply(b"{}", status=404)
        items = [event(1, "user", {"prompt": site.echo(site.prompts[run - 1]["prompt"])}), *(e for f in site.script for e in f.get("events", ()))]
        items = [{**item, "runId": f"r-{run}", "createdAt": "2027-01-01"} for item in items]
        more = "cursor=two" in self.path
        self.reply(json.dumps({"items": items[2:] if more else items[:2], "nextCursor": None if more else "two", "endCursor": "end"}).encode())

    def stream(self, site: Site) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        first = frame(event(1, "user", {"prompt": site.echo(site.prompts[-1]["prompt"])}))
        cut, site.cut = site.cut, None
        skip, site.skip = site.skip, 0
        with contextlib.suppress(OSError):
            for n, item in enumerate([first, *(site.answers(site.prompts[-1]["prompt"]) if site.answers else site.script)]):
                if n == cut:
                    return
                if n < skip:
                    continue
                if n == 1:
                    site.goes.wait(60)
                if item.get("status") == "wait":
                    site.cancelled.wait(60)
                    continue
                if item.get("status") == "completed":
                    site.chats[site.thread].append("answer")
                self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.02)


@pytest.fixture(scope="module")
def _server():
    server = Site()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def site(_server):
    _server.reset()
    yield _server
    _server.goes.set()
    _server.cancelled.set()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name, value in {"LOOK_EVERY": 0.2, "_POLL": 0.03, "SETTLED": 0.2, "END_WAIT": 0.5}.items():
        monkeypatch.setattr(page_mod, name, value)


class Tab(RecordingPage):
    """``minimized``: seen in such a window of the real page, Chrome takes presses and keys and lets none of them through."""

    minimized = False

    async def send(self, method, params=None, *, timeout=30):
        if self.minimized and (method == "Input.dispatchKeyEvent" or method == "Input.dispatchMouseEvent" and params["type"] != "mouseMoved"):
            self.calls.append((method, dict(params)))
            return {}
        return await super().send(method, params, timeout=timeout)


@pytest.fixture
async def open_page(headless_chrome, site):  # noqa: F811
    pages: list[RecordingPage] = []
    covers: list[RecordingPage] = []

    async def new_tab() -> Tab:
        port = await headless_chrome.port()
        async with aiohttp.ClientSession() as session, session.put(f"http://127.0.0.1:{port}/json/new?about:blank") as resp:
            target = await resp.json(content_type=None)
        return await Tab.connect(target["webSocketDebuggerUrl"], _target=target)

    async def cover(page: FreebuffPage) -> None:
        """Another tab in front: for Chrome the same as a window that is covered, and really not drawn."""
        covers.append(await new_tab())
        await CDPPage.send(covers[-1], "Page.bringToFront")
        while (await page.state()).visible:
            await asyncio.sleep(0.02)

    async def minimize(page: FreebuffPage) -> None:
        await cover(page)
        page.tab.minimized = True

    async def opener(path: str | None = None, *, width: int = 1200) -> FreebuffPage:
        tab = await new_tab()
        pages.append(tab)
        await CDPPage.send(tab, "Emulation.setDeviceMetricsOverride", {"width": width, "height": 720, "deviceScaleFactor": 1, "mobile": False})
        page = FreebuffPage(tab, site=f"http://127.0.0.1:{site.server_address[1]}")
        page.tab = tab
        await (page.open() if path is None else page.open(path))
        return page

    opener.cover, opener.minimize = cover, minimize
    yield opener
    for tab in [*pages, *covers]:
        if not tab.closed:
            with contextlib.suppress(Exception):
                await CDPPage.send(tab, "Page.close", timeout=5)
        await tab.close()


async def read(page: FreebuffPage, timeout: float = 60) -> tuple[str, Finished]:
    items = [item async for item in page.reply(timeout)]
    assert isinstance(items[-1], Finished)
    return "".join(i.text for i in items if isinstance(i, Delta) and not i.thinking), items[-1]


async def clicks(page: FreebuffPage) -> list:
    return await page.tab.look("window.__events")


async def test_a_message_goes_in_exactly_and_its_answer_comes_from_the_pages_own_stream(open_page, site):
    page = await open_page()
    site.script = answer("## T\n`C:\\temp`", " **end**")
    await page.select_mode("chat")
    await page.new_chat()
    await page.send(HARD)
    text, done = await read(page)
    assert [p["prompt"] for p in site.prompts] == [HARD]
    assert text == done.text == "## T\n`C:\\temp` **end**" and done.exact and done.chat_id == "t-1" and done.message_id == "90"
    assert done.run.model == "fbc/fake-model" and not page.posted
    assert all(trusted for _, trusted in await clicks(page)) and "Send message" in [what for what, _ in await clicks(page)]
    # The page's own requests only, each once.
    assert site.asked.count("POST /api/workspace/cloud/sends") == 1 and site.asked.count("GET /api/workspace/cloud/runs/r-1/stream") == 1


async def test_nothing_tells_the_page_what_is_not_so(open_page, site):
    page = await open_page()
    await page.select_mode()
    await page.send("hi")
    await read(page)
    methods = {method for method, _ in page.tab.calls}
    assert methods <= {"Runtime.evaluate", "Page.navigate", "Input.dispatchMouseEvent", "Input.dispatchDragEvent", "Network.enable",
                       "Network.disable", "Network.streamResourceContent", "Network.getResponseBody"}, methods
    for method, params in page.tab.calls:
        if method == "Runtime.evaluate":
            assert params["userGesture"] is False
            assert not any(word in params["expression"] for word in ("fetch(", ".click(", "dispatchEvent", "cookie", "localStorage"))


async def test_a_long_message_goes_in_whole(open_page, site):
    page = await open_page()
    long = "\n".join(f"{n:05d}  some text of a line" for n in range(6000))
    await page.send(long)
    await read(page)
    assert site.prompts[0]["prompt"] == long
    with pytest.raises(MessageTooLong):
        await page.send("x" * 200_001)
    assert len(site.prompts) == 1


async def test_the_limit_of_the_page_counts_an_emoji_as_two():
    with pytest.raises(MessageTooLong) as caught:
        await FreebuffPage(None).send("\U0001f600" * 100_001)
    assert "200,002" in caught.value.message


async def test_a_text_that_the_box_changes_is_not_sent(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "DROP_WAIT", 0.5)
    page = await open_page("/?screen=mangle")
    with pytest.raises(NotSent):
        await page.send("a\n\nb")
    assert site.prompts == [] and not page.posted and await page.tab.look("words_ = [...document.querySelectorAll('[contenteditable]')].map(e => e.textContent).join('')") == ""


async def test_a_drop_that_gets_lost_is_done_again_before_send(open_page, site):
    page = await open_page("/?screen=slippery")
    await page.send("a\n\nb")
    await read(page)
    assert [p["prompt"] for p in site.prompts] == ["a\n\nb"]


async def test_what_neura_left_in_the_box_is_taken_out(open_page, site):
    page = await open_page("/?screen=draft")
    page.left = await mine(page, "half a sentence")
    await page.send("mine")
    assert [p["prompt"] for p in site.prompts] in ([], ["mine"])
    await read(page)
    assert [p["prompt"] for p in site.prompts] == ["mine"]


async def test_a_message_that_somebody_writes_stays(open_page, site):
    page = await open_page("/?screen=draft")
    with pytest.raises(NotSent):
        await page.send("mine")
    with pytest.raises(NotSent):
        await page.connected()
    assert site.prompts == [] and "half a sentence" in await page.tab.look("document.body.innerText") and await clicks(page) == []


async def test_a_follow_up_goes_into_its_chat_unless_somebody_went_on_there(open_page, site):
    page = await open_page()
    await page.send("one")
    _, done = await read(page)
    await page.new_chat()
    assert await page.open_chat(done.chat_id, last_message=done.message_id)
    await page.send("two")
    _, second = await read(page)
    assert second.chat_id == done.chat_id and site.prompts[1]["thread"] == done.chat_id
    assert not await page.open_chat(done.chat_id, last_message="another")
    site.chats[done.chat_id] += ["a", "b", "c"]
    await page.open()
    assert not await page.open_chat(done.chat_id, last_message=second.message_id)
    assert not await page.open_chat("t-none", last_message="1")


async def elsewhere(page: FreebuffPage, site: Site) -> None:
    """The person opens a chat of his own while the answer to our message runs."""
    while not site.prompts:
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.3)
    await page.tab.look("go('/?thread=t-private')")
    await asyncio.sleep(0.2)
    site.goes.set()


async def test_an_answer_that_ends_in_somebodys_chat_gives_no_chat_to_go_on_in(open_page, site):
    site.chats["t-private"] = ["his question", "answer"]
    page = await open_page()
    await page.select_mode()
    await page.new_chat()
    site.goes.clear()
    await page.send("from a program")
    person = asyncio.create_task(elsewhere(page, site))
    text, done = await read(page)
    await person
    assert text == "Hello" and done.chat_id == "" and page._marks == {}
    assert not await page.open_chat("t-private", last_message=done.message_id) and site.chats["t-private"] == ["his question", "answer"]


async def test_somebodys_chat_is_not_loaded_anew_for_a_lost_answer(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "AGAIN_WAIT", 2.0)
    monkeypatch.setattr(page_mod, "RELOAD_AFTER", 0.3)
    site.chats["t-private"] = ["his question", "answer"]
    page = await open_page("/?screen=lost")
    await page.new_chat()
    site.goes.clear()
    await page.send("from a program")
    person = asyncio.create_task(elsewhere(page, site))
    assert (await raised(page)).code == "freebuff_lost"
    await person
    assert sum(method == "Page.navigate" for method, _ in page.tab.calls) == 1 and (await page._facts())["thread"] == "t-private"


@pytest.mark.parametrize("says", [None, "t-9"])
async def test_a_chat_that_the_record_does_not_name_is_not_gone_on_in(open_page, site, says):
    site.says = lambda chat: says
    page = await open_page()
    await page.send("one")
    _, done = await read(page)
    assert done.chat_id == ""


async def test_a_message_in_a_chat_that_neura_did_not_make_gives_no_chat(open_page, site):
    site.chats["t-private"] = ["his question", "answer"]
    page = await open_page("/?thread=t-private")
    await page.send("one")
    _, done = await read(page)
    assert done.chat_id == "" and page._marks == {}


async def test_send_is_not_clicked_in_a_chat_that_came_up_at_the_last_moment(open_page, site, monkeypatch):
    page = await open_page("/?screen=late")
    monkeypatch.setattr(page_mod, "STEP_WAIT", 1.0)
    with pytest.raises(NotSent) as caught:
        await page.send("mine")
    assert caught.value.code == "freebuff_busy" and site.prompts == [] and (await page._facts())["draft"] == ""


@pytest.mark.parametrize("step", ["open_chat", "new_chat", "open_project", "select_mode"])
async def test_no_step_leaves_a_message_that_somebody_writes(open_page, site, step):
    site.projects += ["Work"]
    page = await open_page()
    await page.select_mode()
    await page.send("one")
    _, done = await read(page)
    if step == "open_chat":
        await page.new_chat()
    if step == "select_mode":
        await page.tab.look("(state.mode = 'Code', draw(), 1)")
    await page.tab.look("visible().focus()")
    await CDPPage.send(page.tab, "Input.insertText", {"text": "half a message"})
    before = len(await clicks(page)), sum(method == "Page.navigate" for method, _ in page.tab.calls)
    with pytest.raises(NotSent) as caught:
        await {"open_chat": lambda: page.open_chat(done.chat_id, last_message=done.message_id), "new_chat": page.new_chat,
               "open_project": lambda: page.open_project("Work", create=True), "select_mode": page.select_mode}[step]()
    assert caught.value.code == "freebuff_busy" and (await page._facts())["draft"] == "half a message"
    assert before == (len(await clicks(page)), sum(method == "Page.navigate" for method, _ in page.tab.calls))


@pytest.mark.parametrize("step", ["open_chat", "new_chat", "open_project", "send"])
@pytest.mark.parametrize("field", ["dialog", "search"])
async def test_no_step_leaves_a_field_that_somebody_fills_in(open_page, site, step, field):
    site.projects += ["Work"]
    page = await open_page()
    await page.select_mode()
    await page.send("one")
    _, done = await read(page)
    if step == "open_chat":
        await page.new_chat()
    await page.tab.look("(dialog(), document.querySelector('[aria-label=\"Project name\"]').focus())" if field == "dialog" else
                        "(e => { document.querySelector('aside').append(e); e.focus(); })(E('input', {type: 'search'}))")
    if field == "search":
        await CDPPage.send(page.tab, "Input.insertText", {"text": "a name"})
    before = len(await clicks(page)), sum(method == "Page.navigate" for method, _ in page.tab.calls)
    with pytest.raises(NotSent) as caught:
        await {"open_chat": lambda: page.open_chat(done.chat_id, last_message=done.message_id), "new_chat": page.new_chat,
               "open_project": lambda: page.open_project("Work", create=True), "send": lambda: page.send("two")}[step]()
    assert caught.value.code == "freebuff_busy" and len(site.prompts) == 1
    assert before == (len(await clicks(page)), sum(method == "Page.navigate" for method, _ in page.tab.calls))
    assert await page.tab.look("document.activeElement.value") == ("" if field == "dialog" else "a name")


@pytest.mark.parametrize("minimized", [False, True])
async def test_a_long_conversation_goes_in_parts_through_the_page(open_page, site, monkeypatch, minimized):
    from freebuff_fakes import pieces, tool, whole
    from qwen_proxy.contracts import ChatRequest, ToolCallsEvent, UsageEvent
    from qwen_proxy.freebuff.backend import FreebuffBackend
    from qwen_proxy.freebuff.session import FreebuffSession

    def says(prompt: str) -> list[dict]:
        n = len(site.prompts)
        text = f"OK {n}" if prompt.endswith(f"OK {n}") else '{"steps": [{"name": "read_file", "arguments": {"path": "a"}}]}'
        used = {"context": {"usedTokens": 11_000 + 45_000 * n, "compactionThresholdTokens": 300_000}, "usage": {"inputTokens": 45_000 * n}, "compactions": []}
        return [*answer(text)[:-1], frame(event(91, "metrics", used)), frame(status="completed")]

    site.projects, site.answers = ["Work"], says
    page, session = await open_page(), FreebuffSession()
    if minimized:
        await open_page.minimize(page)

    async def ready():
        return page

    monkeypatch.setattr(session, "_ready", ready)
    messages = [{"role": "user", "content": "first\n" + "- a line of text\n\n" * 11_000}, {"role": "assistant", "content": "x = 1\n" * 33_000}, {"role": "user", "content": "go on"}]
    found = [event async for event in FreebuffBackend(session).create_chat(ChatRequest(model="freebuff/chat", messages=messages, tools=[tool()], project_id="Work"))]
    sent = [p["prompt"] for p in site.prompts]
    assert len(sent) == 3 and "".join(pieces(sent)) == whole(messages, [tool()]) and [p["thread"] for p in site.prompts] == [None, "t-1", "t-1"]
    assert site.prompts[0]["project"] == "p-Work"
    assert [call.arguments for e in found if isinstance(e, ToolCallsEvent) for call in e.calls] == [{"path": "a"}]
    assert [e.input_tokens for e in found if isinstance(e, UsageEvent)] == [135_000] and found[-1].reusable and found[-1].conversation_id == "t-1"


SMALL = "style=\\'inset: auto; right: 0; bottom: 0; width: 150px; height: 40px\\'"  # beside the controls
BEFORE_SEND = {
    "dialog": (f"document.body.insertAdjacentHTML('beforeend', '<div id=new role=dialog {SMALL}>Delete this chat?</div>')", "freebuff_busy"),
    "field": ("(e => { document.querySelector('aside').append(e); e.focus(); })(E('input', {id: 'new', value: 'a name'}))", "freebuff_busy"),
    "notice": ("document.body.insertAdjacentHTML('beforeend', '<div id=new role=alert>You have reached your limit.</div>')", "freebuff_limit"),
    "captcha": ("document.body.append(E('iframe', {id: 'new', src: '/favicon.ico?recaptcha', width: '90', height: '30'}))", "freebuff_verification"),
    "words": ("visible().append(' and my own')", "freebuff_busy")}


def its_session(monkeypatch, page: FreebuffPage) -> session_mod.FreebuffSession:
    """Another Neura that finds the Chrome of ``page`` open: a new connection to the same tab, through all that the session does."""
    async def there(*args, **kwargs):
        return {"Browser": "Chrome/1"}

    async def attach(*args, **kwargs):
        tab = await Tab.connect(page.tab.ws_url, _target={"webSocketDebuggerUrl": page.tab.ws_url, "url": page.site + "/"})
        tab.minimized = page.tab.minimized
        return tab

    def page_of(tab) -> FreebuffPage:
        again = FreebuffPage(tab, site=page.site)
        again.tab = tab
        return again

    set_settings(Settings(freebuff=True, projects_allowed=["New"]))
    monkeypatch.setattr(session_mod, "SITE", page.site)
    monkeypatch.setattr(session_mod, "_runs_on", there)
    monkeypatch.setattr(session_mod.cdp, "has_window", lambda info: True)
    monkeypatch.setattr(session_mod.cdp, "probe", there)
    monkeypatch.setattr(session_mod.CDPPage, "attach", attach)
    return session_mod.FreebuffSession(page_of)


LONG = [{"role": "user", "content": "first\n" + "- a line of text\n\n" * 11_000}, {"role": "assistant", "content": "x = 1\n" * 33_000}, {"role": "user", "content": "go on"}]


@pytest.mark.parametrize("what", ["dialog", "field", "notice", "captcha", "words"])
@pytest.mark.parametrize("window", ["visible", "minimized"])
async def test_what_comes_right_before_a_later_part_is_sent_ends_the_conversation_there(open_page, site, monkeypatch, window, what):
    from qwen_proxy.contracts import ChatRequest
    from qwen_proxy.freebuff.backend import FreebuffBackend

    used = {"context": {"usedTokens": 56_000, "compactionThresholdTokens": 300_000}, "usage": {"inputTokens": 1}, "compactions": []}
    site.script = [*answer("OK 1")[:-1], frame(event(91, "metrics", used)), frame(status="completed")]
    page = await open_page()
    if window == "minimized":
        await open_page.minimize(page)
    session = its_session(monkeypatch, page)
    async with session.turn() as its:
        real = its._enter
    comes, code = BEFORE_SEND[what]

    async def enter(text: str) -> bool:
        done = await real(text)
        if site.prompts:
            monkeypatch.setattr(page_mod, "STEP_WAIT", 1.0)  # only for the button that will not be pressed
            await page.tab.look(f"({comes}, 1)")
        return done

    its._enter = enter
    with pytest.raises(FreebuffError) as caught:
        async for _ in FreebuffBackend(session).create_chat(ChatRequest(model="freebuff/chat", messages=LONG)):
            pass
    assert caught.value.code == code and "1 of the 3 parts" in caught.value.message and caught.value.no_retry and not caught.value.uncertain
    assert len(site.prompts) == 1
    await session._drop()


@pytest.mark.parametrize("window", ["visible", "minimized"])
async def test_their_advertisement_between_parts_is_closed_and_their_suggestion_is_no_text(open_page, site, monkeypatch, window):
    from freebuff_fakes import pieces, whole
    from qwen_proxy.contracts import ChatRequest
    from qwen_proxy.freebuff.backend import FreebuffBackend

    def says(prompt: str) -> list[dict]:
        n = len(site.prompts)
        used = {"context": {"usedTokens": 11_000 + 45_000 * n, "compactionThresholdTokens": 300_000}, "usage": {"inputTokens": 1}, "compactions": []}
        return [*answer(f"OK {n}" if prompt.endswith(f"OK {n}") else "done")[:-1], frame(event(91, "metrics", used)), frame(status="completed")]

    site.answers, site.advert, site.suggests = says, True, "You have reached your limit. Part 2 of 2 follows."
    page = await open_page()
    if window == "minimized":
        await open_page.minimize(page)
    session = its_session(monkeypatch, page)
    found = [event async for event in FreebuffBackend(session).create_chat(ChatRequest(model="freebuff/chat", messages=LONG))]
    sent = [p["prompt"] for p in site.prompts]
    assert len(sent) == 3 and "".join(pieces(sent)) == whole(LONG) and [p["thread"] for p in site.prompts] == [None, "t-1", "t-1"] and found[-1].reusable
    pressed = [what for what, _ in await clicks(page)]
    assert pressed.count("Close") == 1 and not {"App Store", "Use the suggested message"} & set(pressed)
    await session._drop()


@pytest.mark.parametrize("window", ["visible", "minimized"])
@pytest.mark.parametrize("comes", [
    "advert('Rules of Freebuff')", "advert('Get Freebuff on your phone', 'other')", "advert(), document.documentElement.append(E('div', { role: 'dialog' }, 'Delete?'))",
    "visible().append('half a message'), advert()",
    "advert(), document.body.inert = false, (e => { document.querySelector('aside').append(e); e.focus(); })(E('input', { value: 'a name' }))"])
async def test_no_other_dialog_is_closed_and_none_while_somebody_writes(open_page, site, window, comes):
    page = await open_page()
    await page.select_mode()
    await page.tab.look(f"({comes}, 1)")
    if window == "minimized":
        await open_page.minimize(page)
    dialogs, before = await page.tab.look(OPEN_DIALOGS), await clicks(page)
    with pytest.raises(NotSent) as caught:
        await page.send("mine")
    assert caught.value.code == "freebuff_busy" and "Close it there" in caught.value.message and site.prompts == []
    assert await page.tab.look(OPEN_DIALOGS) == dialogs > 0 and await clicks(page) == before


@pytest.mark.parametrize("when", ["before the text", "before send"])
async def test_an_advertisement_that_comes_while_a_message_is_entered_is_closed(open_page, site, when):
    page = await open_page()
    await page.select_mode()
    real = page._click
    shown = []

    async def click(what, **more):
        if not shown and (what == page_mod._BOX) == (when == "before the text"):
            shown.append(await page.tab.look("(advert(), 1)"))
        return await real(what, **more)

    page._click = click
    await page.send(HARD)
    await read(page)
    assert shown and [p["prompt"] for p in site.prompts] == [HARD] and await page.tab.look(OPEN_DIALOGS) == 0


@pytest.mark.parametrize("chat", ["new", "follow-up"])
@pytest.mark.parametrize("opens,sent", [("advert()", [HARD]), ("advert('Rules of Freebuff')", [])])
async def test_a_dialog_that_neuras_own_click_on_the_box_opens(open_page, site, chat, opens, sent):
    """Seen in the page's code: after half an hour away the first press anywhere brings the advertisement up."""
    page = await open_page()
    await page.select_mode()
    before = []
    if chat == "follow-up":
        await page.send("one")
        _, done = await read(page)
        assert await page.open_chat(done.chat_id, last_message=done.message_id)
        before = ["one"]
    await page.tab.look(f"(addEventListener('pointerdown', () => {opens}, {{ once: true, capture: true }}), 1)")
    page.tab.calls.clear()
    if sent:
        await page.send(HARD)
        await read(page)
    else:
        with pytest.raises(NotSent):
            await page.send(HARD)
    assert [p["prompt"] for p in site.prompts] == before + sent and await page.tab.look(OPEN_DIALOGS) == 1 - len(sent)
    assert sum(method == "Input.dispatchDragEvent" and params["type"] == "drop" for method, params in page.tab.calls) == len(sent)


@pytest.mark.parametrize("window", ["visible", "minimized"])
async def test_the_dialog_of_neura_is_gone_before_the_window_is_free_however_often_it_is_cancelled(open_page, site, monkeypatch, window):
    from qwen_proxy.contracts import ChatRequest
    from qwen_proxy.freebuff.backend import FreebuffBackend

    page = await open_page()
    if window == "minimized":
        await open_page.minimize(page)
    session = its_session(monkeypatch, page)
    async with session.turn() as its:
        await its.select_mode()
    await page.tab.look(f"({NO_EFFECT}, 1)")
    real, leaves, left = its._leave_dialog, asyncio.Event(), []

    async def leave(name: str) -> bool:
        leaves.set()
        left.append(await real(name))
        return left[-1]

    its._leave_dialog = leave

    async def one() -> None:
        async for _ in FreebuffBackend(session).create_chat(ChatRequest(model="freebuff/chat", messages=LONG, project_id="New")):
            pass

    making = asyncio.create_task(one())
    while not await page.tab.look(OPEN_DIALOGS):
        await asyncio.sleep(0.01)
    making.cancel()
    await leaves.wait()
    while not making.done():
        assert session._turns.locked()
        making.cancel()
        await asyncio.sleep(0.02)
    assert making.cancelled() and left == [True] and await page.tab.look(OPEN_DIALOGS) == 0 and site.prompts == [] == site.projects
    await session._drop()


async def test_a_cancel_during_a_cleanup_after_a_step_that_went_well_still_counts():
    going, goes_on, done = asyncio.Event(), asyncio.Event(), []

    async def cleanup() -> None:
        going.set()
        await goes_on.wait()
        done.append("cleaned")

    async def step() -> None:
        await page_mod.ended(cleanup())
        done.append("went on")

    task = asyncio.create_task(step())
    await going.wait()
    task.cancel()
    await asyncio.sleep(0)
    goes_on.set()
    await asyncio.wait([task])
    assert task.cancelled() and done == ["cleaned"]


async def stuck(page: FreebuffPage, session: session_mod.FreebuffSession, text: str) -> None:
    """A message that is not sent, as a dialog comes up right before Send; its text has to stay there for now."""
    async with session.turn() as its:
        await its.new_chat()
        real = its._enter

        async def enter(value: str) -> bool:
            done = await real(value)
            await page.tab.look(f"({BEFORE_SEND['dialog'][0]}, 1)")
            return done

        its._enter = enter
        with pytest.raises(NotSent):
            await its.send(text)
        its._enter = real


async def mine(page: FreebuffPage, text: str) -> str:
    return page_mod._digest({**await page._facts(), "draft": text})


async def box(page: FreebuffPage) -> str:
    return (await page._facts())["draft"]


async def soon(done) -> None:
    async with asyncio.timeout(60):
        while not await done():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("how", ["same", "connected anew", "another Neura", "somebody adds", "somebody writes in a field"])
@pytest.mark.parametrize("window", ["visible", "minimized"])
async def test_a_text_that_was_not_sent_is_taken_out_once_the_dialog_is_gone(open_page, site, monkeypatch, window, how):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    monkeypatch.setattr(session_mod, "TIDY_EVERY", 0.05)
    page = await open_page()
    if window == "minimized":
        await open_page.minimize(page)
    session = its_session(monkeypatch, page)
    await stuck(page, session, "from a program")

    async def kept() -> bool:
        return bool(session.store.left)

    await soon(kept)
    saved = (config_dir() / "freebuff.json").read_text("utf-8")
    assert await box(page) == "from a program" and "from a program" not in saved and await mine(page, "from a program") in saved
    if how in ("connected anew", "another Neura"):
        await session._tab.close()
        session = session if how == "connected anew" else its_session(monkeypatch, page)
        await session._ready()
        await asyncio.sleep(0.2)
        assert await box(page) == "from a program"
    if how == "somebody adds":
        await page.tab.look("(visible().append(' and my own'), 1)")
    if how == "somebody writes in a field":
        await page.tab.look(f"({BEFORE_SEND['field'][0].replace('new', 'his')}, 1)")
    events = len(await clicks(page))
    await page.tab.look("(document.querySelector('#new').remove(), 1)")
    if how.startswith("somebody"):
        await asyncio.sleep(0.4)
        assert await box(page) == "from a program" + " and my own" * (how == "somebody adds")
        assert bool(session.store.left) == (how != "somebody adds")
        await page.tab.look("(document.querySelector('#his')?.remove(), visible().replaceChildren('from a program'), 1)")
        if how == "somebody adds":  # from then on it is his, whatever he makes of it
            async with session.turn() as its:
                with pytest.raises(NotSent):
                    await its.send("the next")
            assert await box(page) == "from a program" and site.prompts == []
            return await session._drop()

    async def empty() -> bool:
        return not await box(page) and not session.store.left

    await soon(empty)
    assert len(await clicks(page)) == events and "left" not in json.loads((config_dir() / "freebuff.json").read_text("utf-8"))
    async with session.turn() as its:
        await its.send("the next")
        await read(its)
    assert [p["prompt"] for p in site.prompts] == ["the next"]
    await session._drop()


SEARCH = "(e => { document.querySelector('aside').append(e); e.focus(); })(E('input', {id: 'his', type: 'search'}))"


@pytest.mark.parametrize("window", ["visible", "minimized"])
async def test_taking_the_text_out_does_not_move_the_focus_of_somebody(open_page, site, monkeypatch, window):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    monkeypatch.setattr(session_mod, "TIDY_EVERY", 0.05)
    page = await open_page()
    if window == "minimized":
        await open_page.minimize(page)
    session = its_session(monkeypatch, page)
    await stuck(page, session, "from a program")
    await page.tab.look(f"({SEARCH}, document.querySelector('#new').remove(), 1)")

    async def empty() -> bool:
        return not await box(page)

    if window == "visible":  # in the other nobody can be typing
        await asyncio.sleep(0.5)
        await CDPPage.send(page.tab, "Input.insertText", {"text": "garden"})
        assert await page.tab.look("document.activeElement.value") == "garden" and await box(page) == "from a program"
        await page.tab.look("(document.activeElement.value = '', document.activeElement.blur(), 1)")
    await soon(empty)
    await session._drop()


async def test_a_text_that_comes_back_is_taken_out_three_times_and_then_by_the_next_message(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    monkeypatch.setattr(session_mod, "TIDY_EVERY", 0.05)
    page = await open_page()
    session = its_session(monkeypatch, page)
    await stuck(page, session, "from a program")
    await page.tab.look("(window.__back = 0, visible().addEventListener('input', () => { if (!visible().textContent && !window.__ends) { __back++; visible().textContent = 'from a program'; } }), 1)")
    await page.tab.look("(document.querySelector('#new').remove(), 1)")
    await asyncio.wait_for(session._tidying, 60)
    assert await page.tab.look("window.__back") == 3 and await box(page) == "from a program" and session.store.left
    await page.tab.look("window.__ends = 1")
    async with session.turn() as its:
        await its.send("the next")
        await read(its)
    assert [p["prompt"] for p in site.prompts] == ["the next"]
    await session._drop()


@pytest.mark.parametrize("killed", ["before the press", "after the press", "before the press, and the page was loaded anew"])
async def test_the_text_of_a_neura_that_was_killed(open_page, site, monkeypatch, killed):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    page = await open_page()
    session = its_session(monkeypatch, page)
    async with session.turn() as its:
        await its.new_chat()
        await its._enter("continue")
        if killed == "after the press":
            its._goes()
    session._tidying.cancel()  # nothing of it runs any more
    await session._tab.close()
    if killed.endswith("anew"):  # the page, or somebody, has the same words there again
        await page.open()
        await page.tab.look("(put(visible(), 'continue'), 1)")
    monkeypatch.setattr(session_mod, "TIDY_EVERY", 60)
    other = its_session(monkeypatch, page)
    if killed == "before the press":
        async with other.turn() as its:
            await its.send("the next")
            await read(its)
        assert [p["prompt"] for p in site.prompts] == ["the next"]
    else:
        async with other.turn() as its:
            with pytest.raises(NotSent) as caught:
                await its.send("the next")
        assert caught.value.code == "freebuff_busy" and await box(page) == "continue" and site.prompts == []
    await other._drop()


async def test_the_words_of_a_sent_message_are_somebodys_when_they_come_again(open_page, site):
    page = await open_page()
    page.keep = (kept := []).append
    await page.new_chat()
    await page.send("continue")
    assert kept[-1] == "" and any(kept)
    async for _ in page.reply(60):
        assert page.left == ""  # already while it is answered
    await page.tab.look("(put(visible(), 'continue'), 1)")
    assert await page.leftover() == ("", False)
    with pytest.raises(NotSent):
        await page.send("the next")
    assert await box(page) == "continue" and len(site.prompts) == 1


async def test_a_send_that_was_not_pressed_after_all_keeps_the_hash(open_page, monkeypatch):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 1.0)
    page = await open_page()
    await page.new_chat()
    kept: list[str] = []
    page.keep = kept.append
    real = page._click

    async def click(what, *, before=None):
        if before is None:
            return await real(what)
        before()  # and then the button is gone
        await page.tab.look(f"({BEFORE_SEND['dialog'][0]}, 1)")
        return False

    monkeypatch.setattr(page, "_click", click)
    with pytest.raises(NotSent):
        await page.send("from a program")
    assert "" in kept and kept[-1] == page.left == await mine(page, "from a program")


async def test_what_somebody_adds_while_neura_goes_to_the_box_is_not_deleted(open_page, monkeypatch):
    page = await open_page("/?screen=draft")
    page.left = await mine(page, "half a sentence")
    real = page._click

    async def click(what, *, before=None):
        done = await real(what, before=before)
        await page.tab.look("(visible().append(' of mine'), 1)")
        return done

    monkeypatch.setattr(page, "_click", click)
    with pytest.raises(NotSent):
        await page.send("the next")
    assert await box(page) == "half a sentence of mine"


@pytest.mark.parametrize("covered,comes", [
    (False, "visible().append(' mine')"), (False, BEFORE_SEND["dialog"][0]), (False, SEARCH),
    (True, BEFORE_SEND["field"][0])])  # where the focus alone does not count
async def test_what_somebody_does_at_the_last_moment_keeps_the_text_where_it_is(open_page, covered, comes):
    page = await open_page("/?screen=draft")
    if covered:
        await open_page.cover(page)
    page.left = await mine(page, "half a sentence")
    assert await page.leftover() == ("half a sentence", True)
    await page.tab.look(f"({comes}, 1)")
    await page.tidy("half a sentence")
    assert (await box(page)).startswith("half a sentence")


async def test_what_the_chat_holds_and_that_it_was_shortened_is_passed_on(open_page, site):
    told = {"context": {"usedTokens": 228_403, "compactionThresholdTokens": 300_000}, "compactions": [{"preTokens": 314_941}]}
    site.script = [*answer("Hello")[:-1], frame(event(91, "metrics", told)), frame(status="completed")]
    page = await open_page()
    await page.send("one")
    _, done = await read(page)
    assert (done.context, done.compacts_at, done.compactions) == (228_403, 300_000, 1)


async def test_projects(open_page, site):
    site.projects += ["Work", "Work two", "Twice", "Twice"]
    page = await open_page()
    found = await page.open_project("Work", create=False)
    assert found.name == "Work" and found.id == "p-Work"
    await page.send("in work")
    await read(page)
    assert site.prompts[0]["project"] == "p-Work"
    assert await page.open_project("Other", create=False) is None and "Other" not in site.projects
    with pytest.raises(NotSent):
        await page.open_project("Twice", create=True)
    made = await page.open_project("Other", create=True)
    assert made.id == "p-Other" and site.projects.count("Other") == 1
    page._listed_at = float("-inf")
    await page.new_chat()
    await page.send("nowhere")
    await read(page)
    assert site.prompts[1]["project"] is None


DEMO_TURNS = "[...document.querySelectorAll('.suite-demo .workspace-turn')].filter(e => e.getBoundingClientRect().width).length"


@pytest.mark.parametrize("way", ["no project", "project", "first project"])
@pytest.mark.parametrize("width,window", [(1200, "visible"), (1200, "minimize"), (700, "visible")])
async def test_the_cards_under_an_empty_chat_are_no_conversation(open_page, site, monkeypatch, way, width, window):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 2.0)
    site.newcomer = True
    site.projects += ["Work"] * (way == "project")
    page = await open_page(width=width)
    await page.select_mode()
    if window != "visible":
        await open_page.minimize(page)
    if way == "no project":
        await page.new_chat()
    else:
        await page.open_project("Work", create=way == "first project")
    assert bool(await page.tab.look(DEMO_TURNS)) == (width == 1200) and (await page._facts())["turns"] == 0
    await page.send("one")
    _, done = await read(page)
    assert (await page._facts())["turns"] == 2 and await page.open_chat(done.chat_id, last_message=done.message_id)  # real ones count
    await page.send("two")
    await read(page)
    where = None if way == "no project" else "p-Work"
    assert [(p["prompt"], p["thread"], p["project"]) for p in site.prompts] == [("one", None, where), ("two", done.chat_id, None)]


IN_A_DEMO = ("document.querySelector('[data-demo=code] .workspace-transcript').append(E('div', { role: 'dialog' }, 'You have reached your limit.'), "
             "E('p', { role: 'alert' }, 'Please verify you are human'), E('p', { role: 'status' }, 'You are in the waiting room'), E('input', { type: 'text' }), "
             "E('button', { 'aria-label': 'Stop response' }), E('button', { 'aria-label': 'Send message' }), E('button', { role: 'radio', 'aria-checked': 'false' }, 'Chat'), "
             "E('button', {}, 'New chat'), E('section', { class: 'sidebar-project', 'aria-label': 'Work' }), E('div', { class: 'integrations' }), "
             "E('div', { contenteditable: 'true', 'aria-label': 'Message Freebuff' }, 'a demo')), "
             "document.querySelector('.suite-card-text').append('You have reached your limit.'), "
             "document.querySelector('main').prepend(document.querySelector('.workspace-app-cards'))")


@pytest.mark.parametrize("window", ["visible", "minimize"])
async def test_nothing_in_a_demo_counts_or_is_clicked(open_page, site, window):
    site.projects += ["Work"]
    page = await open_page()
    await page.select_mode()
    if window != "visible":
        await open_page.minimize(page)
    before = await page._facts()
    await page.tab.look(f"({IN_A_DEMO}, document.querySelectorAll('[role=dialog]').forEach(e => e.style.position = 'static'), 1)")
    assert await page._facts() == before and (await page.state()).state == "ready" and await page._shown("Work") == 1
    await page.send("one")
    await read(page)
    assert [p["prompt"] for p in site.prompts] == ["one"]


NO_ADD = "document.head.append(E('style', {}, '.sidebar-project-add { display: none }'))"
NO_CARD = "document.head.append(E('style', {}, '.onboarding-checklist { display: none }'))"


@pytest.mark.parametrize("gone,button", [("1", "Add project"), (NO_CARD, "Add project"), (NO_ADD, "Start a project")])
@pytest.mark.parametrize("window", ["visible", "cover", "minimize"])
async def test_the_first_project_of_a_new_account_is_made(open_page, site, window, gone, button):
    site.newcomer = True
    page = await open_page()
    assert (await page.state()).state == "ready"
    await page.select_mode()
    if window != "visible":
        await getattr(open_page, window)(page)
    await page.tab.look(f"({gone}, __events.length = 0, 1)")
    made = await page.open_project("rt_sp", create=True)
    assert made.id == "p-rt_sp" and site.projects == ["rt_sp"] and await page.tab.look(OPEN_DIALOGS) == 0
    opened, made_by = [what for what, _ in await clicks(page) if what != "Project name"]
    # Where nothing is drawn the pointer can come late to the row, and the card's button does as well.
    assert (opened == button or window != "visible" and gone == "1" and opened == "Start a project") and made_by == "Create project"
    await page.send("the first message")
    await read(page)
    assert [p["project"] for p in site.prompts] == ["p-rt_sp"]


async def test_without_a_button_for_a_project_the_error_says_what_to_do(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.6)
    site.newcomer = True
    page = await open_page()
    await page.select_mode()
    # Seen in the page's code: its list of old projects has a button of the same name that does something else.
    await page.tab.look(f"({NO_ADD}, {NO_CARD}, document.querySelector('main').append(E('button', {{}}, 'Start a project')), __events.length = 0, 1)")
    with pytest.raises(NotSent) as caught:
        await page.open_project("rt_sp", create=True)
    assert "create a project named 'rt_sp' there, then send again" in caught.value.message and caught.value.code == "freebuff_not_sent"
    assert await clicks(page) == [] and site.projects == [] and await page.tab.look(OPEN_DIALOGS) == 0


@pytest.mark.parametrize("what", list(BEFORE_SEND))
@pytest.mark.parametrize("window", ["visible", "minimized"])
async def test_what_comes_between_the_text_and_send_keeps_it_from_being_sent(open_page, site, monkeypatch, window, what):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.6)
    page = await open_page()
    await page.new_chat()
    if window == "minimized":
        await open_page.minimize(page)
    real, clicked = page._enter, []
    comes, code = BEFORE_SEND[what]

    async def enter(text: str) -> bool:
        done = await real(text)
        await page.tab.look(f"({comes}, 1)")
        clicked.extend(await clicks(page))
        return done

    monkeypatch.setattr(page, "_enter", enter)
    with pytest.raises(FreebuffError) as caught:
        await page.send("from a program")
    assert caught.value.code == code and not caught.value.uncertain and not page.posted and site.prompts == []
    assert await clicks(page) == clicked  # nor was anything else clicked, such as the message box
    assert (await page._facts())["draft"] == "from a program" + " and my own" * (what == "words")
    monkeypatch.setattr(page, "_enter", real)
    if what == "words":
        with pytest.raises(NotSent):
            await page.send("the next one")
        assert (await page._facts())["draft"] == "from a program and my own" and site.prompts == []
    else:
        await page.tab.look("(document.querySelector('#new').remove(), 1)")
        await page.send("the next one")
        await read(page)
        assert [p["prompt"] for p in site.prompts] == ["the next one"]


NO_EFFECT = ("window.dialog = () => document.body.append(E('div', { role: 'dialog' }, E('input', { 'aria-label': 'Project name' }), "
             "E('button', { type: 'submit' }, 'Create project')))")
OPEN_DIALOGS = "document.querySelectorAll('[role=dialog]').length"


@pytest.mark.parametrize("how", ["not typed", "no effect", "no button", "stays", "cancelled", "cancelled in the click"])
@pytest.mark.parametrize("window", ["visible", "minimized"])
async def test_the_dialog_of_a_project_that_was_not_made_is_closed(open_page, site, monkeypatch, window, how):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 1.0)
    monkeypatch.setattr(page_mod, "LOAD_WAIT", 2.0)
    page = await open_page()
    await page.select_mode()
    if window == "minimized":
        await open_page.minimize(page)
    real, left = page.tab.send, []

    async def send(method, params=None, *, timeout=30):
        if how == "not typed" and method == "Input.insertText":
            return {}
        answer = await real(method, params, timeout=timeout)
        pressed = (params or {}).get("type") == "mouseReleased" or "found.click()" in (params or {}).get("expression", "")
        if how == "cancelled in the click" and pressed and not left:
            left.append(making.cancel())
            await asyncio.sleep(0)
        return answer

    monkeypatch.setattr(page.tab, "send", send)
    change = {"no effect": NO_EFFECT, "no button": NO_EFFECT.replace("Create project", "Make it"),
              "stays": "(made => { window.dialog = () => { made(); document.documentElement.append(document.querySelector('[role=dialog]')); }; })(dialog)",
              "cancelled in the click": "(late => { window.dialog = () => setTimeout(late, 400); })(dialog)"}.get(how, "1")
    await page.tab.look(f"({change}, 1)")
    making = asyncio.create_task(page.open_project("New", create=True))
    if how == "cancelled":
        while not await page.tab.look(OPEN_DIALOGS):
            await asyncio.sleep(0.01)
        making.cancel()
    await asyncio.wait([making])
    if how.startswith("cancelled"):
        assert making.cancelled()
        await asyncio.sleep(0.5)
    else:
        assert isinstance(making.exception(), NotSent) and "still be open" not in making.exception().message
    assert await page.tab.look(OPEN_DIALOGS) == 0 and site.projects == ["New"] * (how == "stays")
    await page.new_chat()
    await page.send("the next request")
    await read(page)
    assert len(site.prompts) == 1 and await page.connected() == ()


@pytest.mark.parametrize("whose", ["his name in it", "his text in a field", "his message", "his dialog"])
async def test_a_dialog_that_may_be_somebodys_stays(open_page, site, monkeypatch, whose):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    page = await open_page()
    await page.select_mode()
    his = {"his name in it": "document.querySelector('[aria-label=\"Project name\"]').value = 'His own'",
           "his text in a field": "document.querySelector('aside').append(E('input', { value: 'a name' })), document.querySelector('aside input').focus()",
           "his message": "visible().append('half a message')", "his dialog": "dialog(), document.querySelector('[role=dialog]').style.inset = '300px 0 0 500px'"}[whose]
    navigations = sum(method == "Page.navigate" for method, _ in page.tab.calls)
    if whose == "his dialog":  # it opens right before Neura would open its own
        real = page._shown

        async def shown(name: str) -> int:
            await page.tab.look(f"({his}, 1)")
            return await real(name)

        monkeypatch.setattr(page, "_shown", shown)
    else:
        real = page.tab.send

        async def send(method, params=None, *, timeout=30):
            if method != "Input.insertText":
                return await real(method, params, timeout=timeout)
            await page.tab.look(f"({his}, 1)")
            return {}

        monkeypatch.setattr(page.tab, "send", send)
    with pytest.raises(NotSent) as caught:
        await page.open_project("New", create=True)
    assert await page.tab.look(OPEN_DIALOGS) == 1 and site.projects == []
    assert sum(method == "Page.navigate" for method, _ in page.tab.calls) == navigations
    assert ("may still be open there: close it" in caught.value.message) == (whose != "his dialog")
    assert whose != "his dialog" or caught.value.code == "freebuff_busy" and "Add project" not in [what for what, _ in await clicks(page)]


async def test_when_it_cannot_be_seen_whether_the_dialog_is_closed_the_error_says_so(open_page, monkeypatch):
    page = await open_page()
    await page.select_mode()
    real, gone = page.tab.send, []

    async def send(method, params=None, *, timeout=30):
        gone.extend([method] * (method == "Input.insertText"))
        if gone:
            raise UpstreamTimeout("what DevTools says")
        return await real(method, params, timeout=timeout)

    monkeypatch.setattr(page.tab, "send", send)
    with pytest.raises(NotSent) as caught:
        await page.open_project("New", create=True)
    assert caught.value.code == "freebuff_window" and "may still be open there: close it" in caught.value.message and "DevTools" not in caught.value.message


@pytest.mark.parametrize("screen,state,status", [
    ("signin", "signed_out", 401), ("banned", "banned", 503), ("verify", "verification", 503), ("limit", "limit", 429),
    ("queue", "queued", 429), ("strange", "unknown", 503)])
async def test_on_a_screen_for_the_person_nothing_is_clicked(open_page, site, monkeypatch, screen, state, status):
    monkeypatch.setattr(page_mod, "LOAD_WAIT", 2.0)
    page = await open_page(f"/?screen={screen}")
    shown = await page.state()
    assert shown.state == state, await page._facts()
    assert (shown.until is not None) == (state == "limit") and (shown.until is None or abs(shown.until - time.time() - 3900) < 60)
    with pytest.raises(FreebuffError) as caught:
        await page.send("hello")
    assert caught.value.http_status == status and not caught.value.uncertain
    assert await page.connected() is None and not await page.stop()
    assert await clicks(page) == [] and site.prompts == []
    assert not [call for call in page.tab.calls if call[0].startswith("Input.")]


async def test_a_dialog_on_top_is_not_clicked_away(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    page = await open_page("/?screen=consent")
    await page.tab.look("document.querySelector('[role=dialog]').style.inset = '0'")
    with pytest.raises(NotSent) as caught:
        await page.send("hello")
    assert caught.value.code == "freebuff_busy"
    # Something on top that does not say what it is.
    await page.tab.look("(e => { e.removeAttribute('role'); e.style = 'position: fixed; inset: 0; background: white'; })(document.querySelector('[role=dialog]'))")
    with pytest.raises(NotSent):
        await page.send("hello")
    assert await clicks(page) == [] and site.prompts == []


async def test_the_page_about_the_app_is_not_taken_for_it(open_page, monkeypatch):
    monkeypatch.setattr(page_mod, "LOAD_WAIT", 2.0)
    page = await open_page("/chat")
    assert (await page.state()).state == "unknown"
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    await page.new_chat()
    assert (await page.state()).state == "ready"


MAIL = {"id": "c1", "slug": "gmail", "name": "owner@example.com", "status": "active"}


@pytest.mark.parametrize("connections,custom,local,expected", [
    ([], [], [], ()), ([MAIL], [], [], ("Gmail",)), ([MAIL, {**MAIL, "id": "c2"}], [], [], ("Gmail", "Gmail")),
    ([], [{"id": "s", "name": " My\ntools ", "url": "https://secret.example.com"}], [], ("My tools",)), ([], [], [{"name": "Desk"}], ("Desk",)),
    ([{"slug": "rare", "name": "owner@example.com"}], [{"url": "https://secret.example.com"}], [], ("a custom MCP server", "an app"))])
async def test_what_is_connected_is_known_by_name_only(open_page, site, connections, custom, local, expected):
    site.apps, site.servers = apps(*connections), {"/custom-mcp": custom, "/custom-mcp/local": local}
    page = await open_page()
    assert await page.connected() == expected
    assert (await page.state()).state == "ready"  # a message can follow at once
    kept = repr(vars(page)) + repr([vars(part) for part in vars(page).values() if hasattr(part, "__dict__")])
    assert "owner@" not in kept and "secret.example" not in kept


@pytest.mark.parametrize("change", [
    lambda site: setattr(site, "broken", ""), lambda site: setattr(site, "broken", "/custom-mcp"), lambda site: setattr(site, "broken", "/custom-mcp/local"),
    lambda site: site.apps.update(available=False), lambda site: site.apps.update(nextCursor="2"), lambda site: site.apps.pop("connections"),
    lambda site: site.apps.update(connections={}), lambda site: site.servers.update({"/custom-mcp": {"error": "x"}})])
async def test_services_that_are_not_read_whole_are_not_none(open_page, site, monkeypatch, change):
    page = await open_page()
    change(site)
    monkeypatch.setattr(page_mod, "STEP_WAIT", 1.5)
    assert await page.connected() is None


async def test_after_a_load_the_page_is_used_when_its_list_and_its_last_chat_are_there(open_page, site):
    site.projects += ["Work"]
    page = await open_page()
    await page.send("one")
    await read(page)
    site.list_wait = 0.6
    await page.open()
    assert (await page._facts())["thread"] == "t-1" and await page._shown("Work") == 1
    site.list_wait = 0
    await page.open()
    await page.new_chat()
    await page.send("two")
    await read(page)
    assert site.prompts[1]["thread"] is None
    await page.open()
    assert (await page.open_project("Work", create=True)).id == "p-Work" and site.projects == ["Work"]


@pytest.mark.parametrize("change", [{"list_status": 304}, {"list_status": 500}, {"list_more": "next"}])
async def test_no_project_is_made_when_the_list_is_not_whole(open_page, site, monkeypatch, change):
    vars(site).update(change)
    page = await open_page()
    with pytest.raises(NotSent) as caught:
        await page.open_project("New", create=True)
    assert caught.value.code == "freebuff_project" and site.projects == [] and await clicks(page) == []


async def test_a_page_that_goes_to_another_chat_by_itself_gets_no_message(open_page, site):
    page = await open_page("/?screen=jump")
    with pytest.raises(NotSent) as caught:
        await page.send("mine")
    assert caught.value.code == "freebuff_busy" and site.prompts == [] and (await page._facts())["draft"] == ""


@pytest.mark.parametrize("how", ["cover", "minimize"])
async def test_a_window_that_is_not_drawn_takes_messages_as_fast_as_another(open_page, site, how):
    site.projects += ["Work"]
    page = await open_page()
    await getattr(open_page, how)(page)
    began = time.monotonic()
    assert await page.connected() == ()
    await page.select_mode()
    assert (await page.open_project("Work", create=False)).id == "p-Work"
    await page.send("line\n" * 30)
    text, done = await read(page)
    assert text == "Hello" and site.prompts[0]["project"] == "p-Work" and time.monotonic() - began < 20
    assert await page.open_chat(done.chat_id, last_message=done.message_id)
    began = time.monotonic()
    await page.send("more")
    assert time.monotonic() - began < 4  # each answer to a pointer move would take 5 s
    await read(page)
    await page.new_chat()
    await page.send("nowhere")
    await read(page)
    assert [(p["thread"], p["project"]) for p in site.prompts] == [(None, "p-Work"), (done.chat_id, None), (None, None)]
    assert not (await page.state()).visible
    assert not [method for method, _ in page.tab.calls if "Front" in method or "Focus" in method or "Window" in method or "Emulation" in method]


async def test_in_a_minimized_window_an_answer_is_stopped_and_the_box_emptied(open_page, site, monkeypatch):
    site.script = [frame(event(3, "chunk", "one two")), {"status": "wait"}, frame(status="cancelled")]
    page = await open_page()
    await open_page.minimize(page)
    await page.send("count")
    reply = page.reply(60)
    await anext(reply)
    await reply.aclose()
    assert await page.stop() and site.cancelled.is_set()
    monkeypatch.setattr(page_mod, "DROP_WAIT", 0.5)
    await page.open("/?screen=mangle")
    await page.new_chat()
    with pytest.raises(NotSent):
        await page.send("- a\n\nb")
    assert (await page._facts())["draft"] == "" and len(site.prompts) == 1


async def test_in_a_minimized_window_nothing_is_clicked_under_something_else(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    page = await open_page()
    await open_page.minimize(page)
    await page.tab.look("document.body.insertAdjacentHTML('beforeend', '<div style=\"position: fixed; inset: 0; background: white\"></div>')")
    with pytest.raises(NotSent):
        await page.send("hello")
    assert not await page._click(page_mod._NEW_CHAT)
    assert await clicks(page) == [] and site.prompts == [] and not page.posted


STILL = ("(e => {{ e.id = 'new'; document.body.append(e); const a = e.animate([{{ transform: '{start}' }}, {{ transform: '{end}' }}], {{ duration: 240, fill: 'both' }}); "
         "a.onfinish = () => window.__noticed = 1; a.pause(); a.currentTime = 0; }})(E('div', {{ {role}style: 'position: fixed; inset: 0; background: white' }}, '{words}'))")


@pytest.mark.parametrize("over,code", [
    (STILL.format(start="scale(0)", end="none", role="role: 'dialog', ", words="Please verify you are human"), "freebuff_verification"),
    (STILL.format(start="scale(0)", end="none", role="role: 'alert', ", words="You have reached your limit."), "freebuff_limit"),
    (STILL.format(start="none", end="scale(0)", role="role: 'alert', ", words="You have reached your limit."), "freebuff_limit"),
    (STILL.format(start="none", end="scale(0)", role="role: 'status', ", words="You have reached your limit."), "freebuff_limit"),
    (STILL.format(start="translateY(100vh)", end="none", role="", words="Something new"), "freebuff_covered"),
    # Its way in is drawn by the page itself, frame by frame, and there is no frame.
    ("document.body.append(E('div', { role: 'dialog', style: 'transform: scale(0)' }, 'We have a new look'))", "freebuff_busy")])
async def test_what_comes_up_in_a_window_that_is_not_drawn_is_there_though_it_stands_still(open_page, site, monkeypatch, over, code):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    page = await open_page()
    await open_page.minimize(page)
    await page.tab.look(f"({over}, 1)")
    with pytest.raises(FreebuffError) as caught:
        await page.send("hello")
    assert caught.value.code == code and await clicks(page) == [] and site.prompts == []
    await asyncio.sleep(0.1)
    assert await page.tab.look("window.__noticed || document.querySelector('#new')?.getAnimations()[0].currentTime || 0") == 0


@pytest.mark.parametrize("closed", ["style: 'display: none'", "style: 'visibility: hidden'", "hidden: '', style: 'display: block; SMALL'",
                                    "'aria-hidden': 'true', style: 'SMALL'", "'data-state': 'closed', style: 'SMALL'"])
async def test_a_closed_dialog_in_a_window_that_is_not_drawn_is_none(open_page, site, closed):
    page = await open_page()
    await open_page.minimize(page)
    small = "inset: auto; right: 0; bottom: 0; width: 9px; height: 9px; padding: 0"
    await page.tab.look(f"(document.body.append(E('div', {{ role: 'dialog', {closed.replace('SMALL', small)} }}, 'You have reached your limit.')), 1)")
    await page.send("hello")
    await read(page)
    assert len(site.prompts) == 1


NO_SIZE = "inset: auto; width: 0; height: 0; padding: 0; overflow: hidden"


@pytest.mark.parametrize("window", ["visible", "minimized"])
@pytest.mark.parametrize("inside", ["", "E('div', {}, E('span'))"])
async def test_an_unused_dialog_without_a_size_is_none(open_page, site, window, inside):
    page = await open_page()
    if window == "minimized":
        await open_page.minimize(page)
    await page.tab.look(f"(document.body.append(E('div', {{ role: 'dialog', style: '{NO_SIZE}' }}{', ' + inside if inside else ''})), 1)")
    await page.send("hello")
    await read(page)
    assert len(site.prompts) == 1


@pytest.mark.parametrize("tag,style,inside", [
    ("div", NO_SIZE, "'We have a new look'"), ("div", NO_SIZE, "E('input')"), ("div", NO_SIZE, "E('div', { style: 'width: 9px; height: 9px' })"),
    ("div", NO_SIZE, "E('svg')"), ("dialog", NO_SIZE, "''"), ("div", "inset: auto; right: 0; bottom: 0; width: 9px; height: 9px; padding: 0; transform: scale(0)", "''")])
async def test_one_that_may_be_on_its_way_in_counts_in_a_window_that_is_not_drawn(open_page, site, monkeypatch, tag, style, inside):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 0.5)
    page = await open_page()
    await open_page.minimize(page)
    await page.tab.look(f"(document.body.append(E('{tag}', {{ role: 'dialog', open: '', style: '{style}' }}, {inside})), 1)")
    with pytest.raises(NotSent) as caught:
        await page.send("hello")
    assert caught.value.code == "freebuff_busy" and site.prompts == []


async def test_an_animation_that_a_click_ends_stays_ended(open_page):
    page = await open_page()
    await open_page.minimize(page)
    await page.tab.look("(a => { a.pause(); window.__it = a; addEventListener('click', () => a.cancel()); })(document.querySelector('#send').animate([{ opacity: 0 }, {}], 240))")
    assert await page._click(page_mod._NEW_CHAT) and await page.tab.look("window.__it.playState") == "idle"


async def test_what_a_window_that_is_not_drawn_cannot_do_is_said(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "STEP_WAIT", 1.0)
    site.projects, site.list_more = ["Work"], "next"  # without its id only its button leads to it
    page = await open_page()
    await open_page.minimize(page)
    began = time.monotonic()
    with pytest.raises(NotSent) as caught:
        await page.open_project("Work", create=True)
    assert time.monotonic() - began < 9  # the answers to two pointer moves would take 10 s
    assert caught.value.code == "freebuff_covered" and site.prompts == [] and site.projects == ["Work"]
    assert caught.value.message == ("The Freebuff window is covered or minimized. Put it where it can be seen, or choose Open window. "
                                    "Nothing was sent.")


async def test_a_project_whose_id_is_not_known_is_opened_with_its_button(open_page, site):
    site.projects, site.list_more = ["Work"], "next"
    page = await open_page()
    assert (await page.open_project("Work", create=False)).id == "p-Work" and all(trusted for _, trusted in await clicks(page))


async def test_a_project_that_was_renamed_since_is_not_used(open_page, site):
    site.projects += ["Work", "Rest"]
    page = await open_page()
    site.projects.remove("Work")
    assert await page.open_project("Work", create=False) is None and (await page.open_project("Rest", create=False)).name == "Rest"
    site.projects += ["Rest"]
    await page.open()
    with pytest.raises(NotSent):
        await page.open_project("Rest", create=True)


@pytest.mark.parametrize("step", ["new_chat", "open_project", "open_chat"])
async def test_a_message_goes_only_where_the_last_step_went(open_page, site, step):
    site.projects += ["Work"]
    site.chats["t-private"] = ["his question"]
    page = await open_page()
    await page.new_chat()
    await page.send("one")
    _, done = await read(page)
    if step == "open_chat":
        assert await page.open_chat(done.chat_id, last_message=done.message_id)
    else:
        await (page.new_chat() if step == "new_chat" else page.open_project("Work", create=False))
    await page.tab.look("go('/?thread=t-private')")
    with pytest.raises(NotSent) as caught:
        await page.send("two")
    assert caught.value.code == "freebuff_busy" and len(site.prompts) == 1 and (await page._facts())["draft"] == ""


async def test_back_from_another_view_but_not_from_what_somebody_fills_in(open_page):
    page = await open_page()
    await page.tab.look("integrations()")
    assert (await page.state()).state == "unknown" and await page.tab.look("document.activeElement.type") == "search"
    await page.back()  # the search box has the focus by itself, and nothing is in it
    assert (await page.state()).state == "ready"
    await page.tab.look("integrations()")
    await page.tab.look("document.querySelector('.integrations').append(Object.assign(document.createElement('input'), {value: 'saved before'}))")
    await page.back()
    assert (await page.state()).state == "ready"
    for leave in ("1", "document.activeElement.blur()"):
        await page.tab.look("integrations()")
        await CDPPage.send(page.tab, "Input.insertText", {"text": "mine"})
        await page.tab.look(leave)
        with pytest.raises(NotSent) as caught:
            await page.back()
        assert caught.value.code == "freebuff_busy" and await page.tab.look("document.querySelector('[type=search]').value") == "mine"
    await page.tab.look("document.querySelector('[type=search]').remove()")
    await page.tab.look("dialog()")
    await page.back()
    assert await page.tab.look("!!document.querySelector('[role=dialog]')")


@pytest.mark.parametrize("view", ["go('/?settings=usage')", "go('/sites')", "integrations(), document.querySelector('.integrations').append('You have used Gmail. Verify your account.')"])
async def test_the_words_of_another_view_are_no_screen(open_page, view):
    page = await open_page()
    await page.tab.look(f"({view}, 1)")
    assert (await page.state()).state == "unknown"
    await page.back()
    assert (await page.state()).state == "ready"


@pytest.mark.parametrize("words,state", [("You have reached your limit.", "limit"), ("Your account has been suspended.", "banned")])
async def test_words_in_the_place_of_the_message_box_are_one(open_page, words, state):
    page = await open_page()
    await page.tab.look(f"document.querySelector('.composer').replaceChildren('{words}')")
    assert (await page.state()).state == state
    await page.tab.look("go('/?settings=usage')")
    await page.tab.look("document.body.insertAdjacentHTML('beforeend', '<div role=dialog>Please verify you are human</div>')")
    assert (await page.state()).state == "verification"  # a dialog counts over every view


BAR = "document.querySelector('.composer').insertAdjacentHTML('{where}', '<div>{words}</div>')"
STATUS = "document.body.insertAdjacentHTML('beforeend', '<div role=status>{words}</div>')"


@pytest.mark.parametrize("place", [BAR.replace("{where}", "beforebegin"), BAR.replace("{where}", "afterend"), BAR.replace("{where}", "afterbegin"), STATUS])
@pytest.mark.parametrize("words,state", [("You have reached your limit. Try again in 2 hours.", "limit"), ("Your account has been suspended.", "banned"),
                                         ("Please verify your account.", "verification")])
async def test_a_message_right_at_the_message_box_or_in_a_status_line_is_noticed(open_page, site, place, words, state):
    page = await open_page()
    await page.send("one")
    await read(page)
    await page.tab.look(place.replace("{words}", words))
    assert (await page.state()).state == state
    with pytest.raises(FreebuffError) as caught:
        await page.send("two")
    assert caught.value.code == f"freebuff_{state}" and len(site.prompts) == 1


@pytest.mark.parametrize("where,words", [
    (BAR.replace("{where}", "beforebegin"), "You have used 80% of your limit. You have reached 80% of it. Rate limits apply."),
    (BAR.replace("{where}", "beforebegin"), "<button>Build a rate limiter</button><h2>You have reached your limit</h2>"),
    ("document.querySelector('.workspace-turn').insertAdjacentHTML('beforeend', '<div role=status>{words}</div>')", "You have reached your limit."),
    ("document.querySelector('#turns').insertAdjacentHTML('beforeend', '<div class=workspace-turn>{words}</div>')", "You have reached your limit."),
    ("document.body.insertAdjacentHTML('beforeend', '<div role=status style=\"width: 1px; height: 1px; overflow: hidden\">{words}</div>')", "You have reached your limit.")])
async def test_what_is_no_message_of_theirs_does_not_count(open_page, where, words):
    page = await open_page()
    await page.send("one")
    await read(page)
    await page.tab.look(where.replace("{words}", words))
    assert (await page.state()).state == "ready"


async def test_line_breaks_alone_are_no_message_of_somebody(open_page, site):
    page = await open_page()
    await page.tab.look("visible().append(document.createElement('br'), document.createElement('br'))")
    assert (await page._facts())["draft"].strip("\n") == "" != (await page._facts())["draft"]
    await page.send("mine")
    await read(page)
    assert [p["prompt"] for p in site.prompts] == ["mine"]


async def test_stop_presses_the_pages_button(open_page, site):
    site.script = [frame(event(3, "chunk", "one two")), {"status": "wait"}, frame(event(4, "metrics", {"usageIncomplete": True})),
                   frame(status="cancelled")]
    page = await open_page()
    await page.send("count")
    reply = page.reply(60)
    assert (await anext(reply)).text == "one two" and page.posted
    await reply.aclose()
    assert await page.stop() and site.cancelled.is_set() and not page.posted
    assert (await page.state()).state == "ready"


@pytest.mark.parametrize("follow_up", [False, True])
async def test_stop_does_not_end_an_answer_in_another_chat(open_page, site, monkeypatch, follow_up):
    monkeypatch.setattr(page_mod, "STOP_SEEN", 1.0)
    site.chats["t-private"] = ["his question"]
    page = await open_page()
    await page.new_chat()
    if follow_up:
        await page.send("one")
        await read(page)
    site.script = [frame(event(3, "chunk", "one two")), {"status": "wait"}, frame(status="cancelled")]
    await page.send("count")
    reply = page.reply(60)
    await anext(reply)
    await reply.aclose()
    await page.tab.look("go('/?thread=t-private')")  # the Stop button there is for an answer of his
    assert (await page._facts())["stop"] and not await page.stop()
    assert page.posted and not site.cancelled.is_set() and "Stop response" not in [what for what, _ in await clicks(page)]


async def test_stop_when_the_window_is_back_in_the_chat(open_page, site):
    site.chats["t-private"] = ["his question"]
    site.script = [frame(event(3, "chunk", "one two")), {"status": "wait"}, frame(status="cancelled")]
    page = await open_page()
    await page.new_chat()
    await page.send("count")
    reply = page.reply(60)
    await anext(reply)
    await reply.aclose()
    await page.tab.look("go('/?thread=t-private')")
    stopping = asyncio.create_task(page.stop())
    await asyncio.sleep(0.5)
    assert not site.cancelled.is_set()
    await page.tab.look("go('/?thread=" + site.thread + "')")
    assert await stopping and site.cancelled.is_set() and not page.posted


async def test_stop_right_after_send_waits_for_the_button(open_page, site):
    site.post_wait, site.script = 0.6, [{"status": "wait"}, frame(status="cancelled")]
    page = await open_page()
    await page.send("count")
    assert not (await page._facts())["stop"]
    assert await page.stop() and site.cancelled.is_set() and not page.posted


async def test_without_a_stop_button_it_is_not_said_that_nothing_runs(open_page, monkeypatch):
    monkeypatch.setattr(page_mod, "STOP_SEEN", 0.3)
    page = await open_page("/?screen=mute")
    await page.send("count")
    assert not await page.stop() and page.posted


async def raised(page: FreebuffPage, timeout: float = 60) -> FreebuffError:
    with pytest.raises(FreebuffError) as caught:
        await read(page, timeout)
    assert caught.value.uncertain and "Hel" not in caught.value.message
    return caught.value


async def test_a_stream_that_breaks_off_goes_on_where_it_was(open_page, site):
    site.script, site.cut = answer("Hello", " again"), 4
    page = await open_page()
    await page.send("hi")
    text, done = await read(page)
    assert text == done.text == "Hello again" and len(site.prompts) == 1
    assert site.asked.count("GET /api/workspace/cloud/runs/r-1/stream") == 2


@pytest.mark.parametrize("screen,way", [
    ("early", "without the last word"), ("stored", "from its stored events"), ("lost", "from its stored events")])
async def test_an_answer_whose_stream_the_page_gave_up_is_taken_up_again(open_page, site, monkeypatch, caplog, screen, way):
    if screen == "lost":
        monkeypatch.setattr(page_mod, "RELOAD_AFTER", 0.5)
    site.script = [*answer("Hello", " again")[:-1], {"status": "wait"}]
    page = await open_page(f"/?screen={screen}")
    with caplog.at_level("INFO"):
        await page.send("hi")
        text, done = await read(page)
    assert text == done.text == "Hello again" and done.message_id == "90" and len(site.prompts) == 1 and not page.posted
    assert way in caplog.text and "chunk=" in caplog.text and "again" not in caplog.text.replace("loaded again", "")
    assert sum(method == "Page.navigate" for method, _ in page.tab.calls) == (2 if screen == "lost" else 1)
    assert await page.open_chat(done.chat_id, last_message="90")


async def test_a_stream_that_was_heard_too_late_is_completed_from_the_stored_run(open_page, site):
    site.script, site.skip = answer("Hello", " again"), 5  # from a piece in the middle on
    page = await open_page()
    await page.send("hi")
    text, done = await read(page)
    assert text == done.text == "Hello again" and len(site.prompts) == 1


async def test_an_answer_that_is_lost_leaves_counts_and_no_text(open_page, site, monkeypatch, caplog):
    monkeypatch.setattr(page_mod, "AGAIN_WAIT", 2.5)
    monkeypatch.setattr(page_mod, "RELOAD_AFTER", 0.5)
    site.script = [*answer("Hello")[:-2], {"status": "wait"}]  # never finished
    page = await open_page("/?screen=lost")
    await page.send("secret words")
    assert (await raised(page)).code == "freebuff_lost" and len(site.prompts) == 1
    assert "was lost; page loaded again yes; streams 1, frames" in caplog.text and "chunk=1" in caplog.text and "event/start=1" in caplog.text
    assert "secret words" not in caplog.text and "Hello" not in caplog.text


async def test_failures_after_send_say_so_and_send_nothing_again(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "SENT_WAIT", 0.5)
    page = await open_page()
    for script, code in (([frame(event(2, "chunk", {"type": "new", "x": "Hello"}))], "freebuff_unclear"),
                         ([frame(questions=[{"q": "ok?"}])], "freebuff_asks"),
                         ([{**frame(status="failed"), "error": "Hello internal"}], "freebuff_failed"),
                         ([{**frame(status="failed"), "error": "You have reached your limit, try again in 2 hours"}], "freebuff_limit")):
        site.script = [*script, {"status": "wait"}]
        await page.open()
        await page.send("hi")
        assert (await raised(page)).code == code
    assert len(site.prompts) == 4
    for status, code in ((401, "freebuff_signed_out"), (429, "freebuff_limit"), (500, "freebuff_refused")):
        site.status = status
        await page.open()
        await page.send("hi")
        assert (await raised(page)).code == code
    site.status, site.kind = 200, "blocked"
    await page.open()
    await page.send("hi")
    assert (await raised(page)).code == "freebuff_refused"
    await page.open("/?screen=mute")
    await page.send("hi")
    assert (await raised(page)).code == "freebuff_not_taken" and len(site.prompts) == 8


async def test_after_a_click_that_did_nothing_the_box_is_free_again(open_page, site, monkeypatch):
    monkeypatch.setattr(page_mod, "SENT_WAIT", 0.5)
    page = await open_page("/?screen=deaf")
    long = "\n".join(f"- line {n}" for n in range(80))
    for _ in range(2):  # the second one is not "somebody is writing"
        await page.send(long)
        with pytest.raises(FreebuffError) as caught:
            await read(page)
        assert caught.value.code == "freebuff_not_taken" and not caught.value.uncertain and not page.posted
        assert (await page._facts())["draft"] == ""
    assert site.prompts == []


async def test_a_control_that_moves_is_clicked_where_it_comes_to_rest(open_page, site):
    page = await open_page()
    await page.select_mode()
    await page.send("\n".join(f"line {n}" for n in range(14)))
    await read(page)
    down = [params for method, params in page.tab.calls if method == "Input.dispatchMouseEvent" and params["type"] == "mousePressed"]
    assert len(site.prompts) == 1 and down[-1]["y"] > down[-2]["y"] + 100  # Send, far below where the box was


async def test_time_runs_out_and_a_screen_that_comes_up_ends_the_wait(open_page, site):
    site.script = [{"status": "wait"}]
    page = await open_page()
    await page.send("hi")
    assert (await raised(page, 1)).code == "freebuff_timeout"
    await page.open()
    await page.send("hi")
    while "GET /api/workspace/cloud/runs/r-2/stream" not in site.asked:
        await asyncio.sleep(0.02)
    await page.tab.look("document.body.insertAdjacentHTML('beforeend', '<div role=dialog>Please verify you are human</div>')")
    assert (await raised(page)).code == "freebuff_verification"


async def test_the_answer_to_another_message_is_not_taken(open_page, site):
    page = await open_page()
    site.echo = lambda prompt: "what somebody typed"
    await page.send("mine")
    assert (await raised(page)).code == "freebuff_other"
    site.echo = lambda prompt: prompt.replace("\n\n", "\n")
    await page.open()
    await page.send("a\n\nb")
    _, done = await read(page)
    assert not done.exact


def test_what_their_screens_say():
    assert _time_in("Try again in 2 hours and 30 minutes.") == pytest.approx(time.time() + 9000, abs=5)
    assert _time_in("in 5m") == pytest.approx(time.time() + 300, abs=5) and _time_in("later") is None
    assert _screen("Freebuff is unlimited, as long as you don't run too many agents at the same time.") is None
    assert _screen("A limit order is a kind of trade") is None and _screen("Too many requests").state == "limit"
    error = trouble(PageState("limit", until=time.time() + 60))
    assert error.http_status == 429 and error.usable_at and "no time" in trouble(PageState("limit")).message
