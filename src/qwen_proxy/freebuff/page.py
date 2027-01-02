"""Everything that depends on Freebuff's own page: its controls, its addresses and the requests it makes by itself.

Public API: SITE, MAX_PROMPT, FreebuffError, NotSent, MessageTooLong, PageState, ProjectInfo, RunInfo, Finished, trouble, ended,
FreebuffPage.

As seen signed in on 2027-01-01 (freebuff.com, Chat mode). A page that Chrome draws is used as a person uses it: the pointer, keys
and a text that is dropped into its message box. In one that it does not draw (covered or minimized) presses and keys do not arrive
and animations stand still: there its controls get ``click()`` and ``focus()``, its message box is emptied by a command of the editor,
and the animations that move a control are brought to their end. The page is never told that it is visible or has the focus. Nothing
stays in it, it gets no requests of ours, and a click goes only to a control that is really on top at that place. On a screen that asks
the person for something (sign in, verification, a limit, a ban, an approval) nothing is clicked at all.

Messages of errors are Neura's own words. What the page shows or answers goes into no error and no log.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Literal, TypeVar
from urllib.parse import parse_qs, quote, urlsplit

from ..cdp import CDPPage
from ..errors import ConversationTooLong, QwenError
from ..providers.errors import ProviderError
from .prompt import units
from .stream import Delta, Incomplete, NativeTool, Run, RunStream, SseText, Unclear

__all__ = ["SITE", "MAX_PROMPT", "FreebuffError", "NotSent", "MessageTooLong", "PageState", "ProjectInfo", "RunInfo", "Finished",
           "trouble", "ended", "FreebuffPage"]

log = logging.getLogger(__name__)
T = TypeVar("T")

SITE = "https://freebuff.com"
MAX_PROMPT = 200_000  # the page's own check, in prompt.units

State = Literal["ready", "signed_out", "queued", "limit", "verification", "banned", "busy", "unknown", "starting"]

# Seconds, read at use time so that tests can shorten them.
ANSWER_WAIT = 10.0    # for one answer of DevTools
LOAD_WAIT = 30.0
STEADY = 0.3          # that a control stays where it is before it is clicked
SETTLED = 0.5         # that the address stays the same after a load: the page goes to its last chat by itself
LIST_WAIT = 10.0      # until the page has its list of projects
LIST_AGE = 5.0        # for which that list is taken for what there is
DROP_WAIT = 3.0       # until a dropped text is in the message box
STEP_WAIT = 10.0      # until a click shows its effect
SENT_WAIT = 15.0      # until the page sends what was typed
AGAIN_WAIT = 30.0     # until the page asks again for a stream that broke off
END_WAIT = 2.0        # after a finished answer whose stream the page closed before its last word
RELOAD_AFTER = 6.0    # then the page loads the chat of a broken answer anew
STOP_WAIT = 15.0
STOP_SEEN = 5.0       # until the page has its Stop button after a send
RECORD_WAIT = 2.0     # for the record of a run that is over already
LOOK_EVERY = 1.0
_POLL = 0.1
_DROPS = 3

_SAYS: dict[str, str] = {
    "signed_out": "Nobody is signed in to Freebuff. Open its window from Neura's dashboard and sign in there.",
    "busy": "Somebody is using Freebuff's window, or an earlier answer still runs in it.",
    "queued": "Freebuff has put this account in a waiting queue.",
    "limit": "A limit of Freebuff is reached.",
    "verification": "Freebuff wants a verification. Open its window from Neura's dashboard and do it there yourself.",
    "banned": "Freebuff says that this account is blocked. Look in its window.",
    "unknown": "Freebuff's window shows something that Neura does not understand. Look there.",
}
_STATUS = {"signed_out": 401, "queued": 429, "limit": 429}
# In this order. Read for it are dialogs, alerts, status lines, what is right at the message box and what stands in its place: never a
# conversation, nor another view of the app, whose ordinary words can be the same ("unlimited, as long as you don't run too many agents").
_SCREENS: tuple[tuple[State, re.Pattern[str]], ...] = (
    ("banned", re.compile(r"\b(?:suspended|banned|deactivated)\b|\baccount (?:is |has been |was )?(?:disabled|restricted|blocked)\b", re.I)),
    ("verification", re.compile(r"\bverify (?:you|your|that)\b|\bare you (?:a )?human\b|\bcaptcha\b|\bunusual activity\b|"
                                r"\bsecurity check\b|\bphone number\b", re.I)),
    ("limit", re.compile(r"\byou(?:['’]ve| have) (?:(?:reached|hit)\b(?!\s+\d{1,2}\s*%)|used (?:up|all|your)\b)|"
                         r"\brate.?limit(?!s\b)|\blimit (?:is |was )?(?:reached|exceeded)\b|"
                         r"\btoo many (?:requests|messages)\b", re.I)),
    ("queued", re.compile(r"\bwaiting room\b|\bin (?:the |a )?(?:waiting )?queue\b", re.I)),
)
_SIGN_IN = re.compile(r"\b(?:sign|log) ?in\b|\bcontinue with\b", re.I)
_SPAN = re.compile(r"(\d+)\s*(h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?|d(?:ays?)?)\b", re.I)
_IN = re.compile(r"\b(?:in|after|for)\s+(?:about\s+)?((?:\d+\s*[a-z]+[\s,]*(?:and\s+)?)+)", re.I)
_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}

# A page that is not drawn holds its animations still, mostly at their beginning: what comes up there has no size yet or is out of sight.
# So a script sees them at their end. That is taken back in the same step, and the page does not notice it.
_ENDED = r"""
const stood = new Map();
if (document.visibilityState !== 'visible') for (const a of document.getAnimations()) {
  const end = a.effect?.getComputedTiming().endTime;
  if (a.playbackRate > 0 && Number.isFinite(end)) { stood.set(a, a.currentTime); a.currentTime = end; }
}
"""
_BACK = "for (const [a, time] of stood) if (a.playState !== 'idle') a.currentTime = time;"
# What every look at the page starts with. `words` is the page's own rule for turning its editor back into text: a list line
# keeps what was typed in an attribute and draws a dot instead.
_JS = r"""
// Under the message box of an empty chat Freebuff shows what else it has, with demos that play: turns, notices and controls of the app that are not
// real. Nothing in them counts for anything here. aria-hidden does not tell them: a real turn out of sight has it too.
const real = e => !e.closest('.workspace-app-cards,.suite-demo');
const has = (e, q) => [...e.querySelectorAll(q)].some(real);
const seen = e => { const r = e.getBoundingClientRect(); return real(e) && r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
const all = (q, from = document) => [...from.querySelectorAll(q)].filter(seen);
const label = e => (e.getAttribute('aria-label') || e.innerText || '').trim().split('\n')[0];
// For dialogs and notices. Where nothing is drawn, one that stands still on its way in or out can have any size: it is there unless the page
// says that it is closed.
const there = e => document.visibilityState === 'visible' ? seen(e)
  : real(e) && e.checkVisibility({visibilityProperty: true}) && !e.closest('[hidden],[aria-hidden=true],[data-state=closed]');
const shown = q => [...document.querySelectorAll(q)].filter(there);
// An unused dialog that the page keeps: nothing in it, and no size even without the movements. One with anything in it counts, as its way in can
// begin without a size too.
const shell = e => !e.textContent.trim() && [e, ...e.querySelectorAll('*')].every(n => /^(DIV|SECTION|SPAN)$/.test(n.nodeName)
  && !n.shadowRoot && !(n.offsetWidth && n.offsetHeight));
const dialogs = shown('[role=dialog],[role=alertdialog],dialog[open]').filter(e => !shell(e));
// The Close button of Freebuff's advertisement for its phone app, when that is the only dialog. It comes up by itself, such as after the first answer,
// and the button does nothing but close it. No other dialog is Neura's to close.
const advert = dialogs.length === 1 && dialogs[0].matches('.workspace-mobile-return')
  && dialogs[0].querySelector('h2.workspace-mobile-return-title')?.textContent.trim() === 'Get Freebuff on your phone'
  ? all('button.workspace-mobile-return-close', dialogs[0]).find(e => label(e) === 'Close') : null;
const named = (q, name) => all(q).find(e => label(e) === name && !e.disabled);
const box = all('[aria-label="Message Freebuff"]')[0];
const stop = all('button[aria-label="Stop response"]')[0];
const chat = named('[role=radio]', 'Chat');
const at = new URLSearchParams(location.search);
const project = name => [...document.querySelectorAll('section.sidebar-project')].filter(e => real(e) && e.getAttribute('aria-label') === name);
const line = n => n && n.nodeType === 1 && n.hasAttribute('data-list-line');
const words = n => {
  const typed = n.nodeType === 1 ? n.getAttribute('data-mention-text') : null;
  if (typed !== null) return typed;
  if (n.nodeType === 3) return n.textContent;
  if (n.nodeName === 'BR') return n.hasAttribute('data-composer-tail') ? '' : '\n';
  if (n.childNodes.length === 1 && n.firstChild.nodeName === 'BR') return '';
  let text = '';
  for (const c of n.childNodes) {
    if (line(n) && c.nodeName === 'BR' && !c.nextSibling) continue;
    if (/^(DIV|P)$/.test(c.nodeName) && !line(c) && text && !text.endsWith('\n')) text += '\n';
    text += words(c);
  }
  return line(n) && n.nextSibling ? text + '\n' : text;
};
"""
_FACTS = r"""
// Not innerText: it joins a sentence and the button after it to one word.
const said = (from, but) => {
  const walk = document.createTreeWalker(from, NodeFilter.SHOW_TEXT);
  let text = '';
  while (walk.nextNode() && text.length < 4000) {
    const e = walk.currentNode.parentElement;
    if (e && !e.closest(but) && there(e)) text += walk.currentNode.textContent + ' ';
  }
  return text;
};
// Settings, the services, or an address in the app that is no chat.
const other = !box && (at.has('settings') || all('.integrations').length > 0
  || frame && (location.pathname !== '/' || [...at.keys()].some(key => key !== 'thread' && key !== 'project')));
// Right at the message box: what comes next to it, and next to each part that it is in. Buttons are offers, not messages.
const far = 'main,aside,nav,h1,h2,.workspace-turn', near = [];
for (let e = box; e && !e.matches('main,body') && !has(e, far); e = e.parentElement) {
  for (const way of ['previousElementSibling', 'nextElementSibling']) {
    let n = e[way];
    while (n && !seen(n)) n = n[way];
    if (n && !n.matches(far) && !has(n, far)) near.push(n);
  }
}
const talk = '.workspace-turn,[aria-label="Message Freebuff"]';
// One of a single pixel is for screen readers, and can say the answer.
const lines = other ? [] : shown('[role=status]').filter(e => e.offsetWidth > 1 && !e.closest(talk));
// Somebody wrote in a field. One that the page filled in itself does not count, nor one that is only focused, as a search box is when its
// view opens.
const wrote = all('input,textarea,[contenteditable]').filter(e => !e.closest('[aria-label="Message Freebuff"]') && (e.isContentEditable ? e.textContent.trim()
  : e.matches('input,textarea') && !/^(checkbox|radio|button|submit|reset|image|file|range|color)$/.test(e.type)
    && e.value.trim() && (e === document.activeElement || e.matches(':user-valid,:user-invalid'))));
const on = document.activeElement;
const field = dialogs.length === 1 ? dialogs[0].querySelector('input[aria-label="Project name"]') : null;
return {
  origin: location.origin, load: performance.timeOrigin, ready: document.readyState !== 'loading',
  thread: at.get('thread'), project: at.get('project'), composer: !!box, draft: box ? words(box) : '', stop: !!stop,
  chat: chat ? chat.getAttribute('aria-checked') === 'true' : null, turns: all('.workspace-turn').length,
  notices: [...dialogs, ...(other ? [] : shown('[role=alert]'))].map(e => said(e, 'script,style'))
    .concat([...near, ...lines].map(e => said(e, 'script,style,button,[role=button],[role=menu],.cloud-composer-ads,' + talk))),
  dialog: dialogs.length > 0, advert: !!advert, typed: wrote.length > 0,
  name: field ? field.value : null, besides: wrote.some(e => e !== field),  // for the dialog of a new project
  challenge: all('iframe').some(e => /challenges\.cloudflare\.com|hcaptcha\.com|recaptcha/.test(e.src)),
  page: box || other ? '' : said(document.body || document, 'script,style,noscript,aside,nav,.workspace-turn,.sidebar-project,.sidebar-thread'),
  visible: document.visibilityState === 'visible',
  away: !!on && on !== document.body && on !== document.documentElement && !(box && box.contains(on)),  // the focus is in something else
};
"""
# The middle of what is seen of a control, if nothing else is on top of it there. The message box is as long as its text and is cut off
# by what it scrolls in.
_SPOT = r"""
if (!found) return null;
// What moves it stays at its end (see _ENDED): a drop comes later, and has to find it there.
for (const a of stood.keys()) if (a.effect.target?.contains(found)) { stood.delete(a); a.finish(); }
found.scrollIntoView({block: 'nearest'});
const r = found.getBoundingClientRect(), cut = (found.closest('.composer-input-scroll') || found).getBoundingClientRect();
const x = r.x + Math.min(r.width / 2, %s), y = (Math.max(r.top, cut.top) + Math.min(r.bottom, cut.bottom)) / 2;
const top = document.elementFromPoint(x, y);
return top && found.contains(top) ? {x, y} : null;
"""

# The page's own click. Seen in a minimized window: Chrome says that it took presses and keys, and none gets to the page.
_PRESS = f"const spot = (() => {{{_SPOT % 'Infinity'}}})();" + r"""
if (!spot) return false;
if (found.isContentEditable || found.matches('input')) found.focus(); else found.click();
return true;
"""
_CLEAR = "if (box) { box.focus(); getSelection().selectAllChildren(box); document.execCommand('delete'); }"

_BOX = "box"
_STOP = "stop"
_CHAT = "chat"
_ADVERT = "advert"
_SEND = "named('button', 'Send message')"
_NEW_CHAT = ("all('button,a').find(e => !e.getAttribute('aria-haspopup') && !e.closest('section.sidebar-project') "
             "&& label(e) === 'New chat')")
_LOOK = f"const frame = !!({_NEW_CHAT});{_FACTS}"
_NOTICE = f"new RegExp({json.dumps('|'.join(pattern.pattern for _, pattern in _SCREENS))}, 'i')"
# Both open the same dialog. The second is in the card that a new account has; other places of the page have a button of that name too.
_ADD_PROJECT = "(dialogs.length ? null : named('button', 'Add project'))"
_ADD_PROJECT_ROW = f"{_ADD_PROJECT}?.closest('.sidebar-section-label')"
_START_PROJECT = "(dialogs.length ? null : named('.onboarding-checklist button', 'Start a project'))"
_PROJECT_NAME = "all('[role=dialog] input[aria-label=\"Project name\"]')[0]"
_CREATE_PROJECT = "named('[role=dialog] button[type=submit]', 'Create project')"
_RUN_STREAM = re.compile(r"/api/workspace/cloud/runs/([\w-]+)/stream")
_RUN_RECORD = re.compile(r"/api/workspace/cloud/history/runs/([\w-]+)")
_RUN_EVENTS = re.compile(r"/api/workspace/cloud/history/runs/([\w-]+)/events")
_SENDS = "/api/workspace/cloud/sends"
_PROJECTS = "/api/workspace/cloud/history/projects"
_APPS = "/api/workspace/cloud/integrations"
_SERVICES = "/?view=integrations"  # the page's own address for them
_SERVERS = ("/api/workspace/cloud/custom-mcp", "/api/workspace/cloud/custom-mcp/local")


class FreebuffError(ProviderError):
    """A failure of the Freebuff source. ``uncertain``: the message may have been sent, so nobody sends it again. ``sent``: it was, and its
    answer is of no use. Programs are told not to repeat either by themselves (``no_retry``)."""

    def __init__(self, code: str, message: str, status: int = 502, *, uncertain: bool = False, sent: bool = False) -> None:
        super().__init__(code, message, status, uncertain=uncertain)
        self.sent = sent
        self.no_retry = uncertain or sent


class NotSent(FreebuffError):
    """The message was certainly not sent."""

    def __init__(self, message: str, *, code: str = "freebuff_not_sent", status: int = 503) -> None:
        super().__init__(code, message, status)


class MessageTooLong(ConversationTooLong):
    pass


async def ended(work: Coroutine[Any, Any, T]) -> T:
    """Wait for ``work``, which cleans up, to its end, however often the caller is cancelled meanwhile: the window is not free before."""
    task, left = asyncio.ensure_future(work), None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as exc:
            left = exc
    if left is not None:
        if not task.cancelled():
            task.exception()
        raise left
    return task.result()


def _digest(facts: dict[str, Any]) -> str:
    """A hash of what is in the message box, and of this load of the page: after another one the same words are somebody's."""
    return hashlib.sha256(f"{facts['load']}\0{facts['draft']}".encode("utf-8", "surrogatepass")).hexdigest() if facts["draft"] else ""


def _covered() -> NotSent:
    return NotSent("The Freebuff window is covered or minimized. Put it where it can be seen, or choose Open window. Nothing was sent.",
                   code="freebuff_covered")


@dataclass(frozen=True)
class PageState:
    """What the page shows, and how Neura says it. ``until``: epoch seconds, only when the page shows a time."""

    state: State
    message: str | None = None
    until: float | None = None
    visible: bool | None = None


@dataclass(frozen=True)
class RunInfo:
    model: str | None
    status: str
    chat_id: str | None = None


@dataclass(frozen=True)
class ProjectInfo:
    name: str
    id: str | None = None
    files: int | None = None


@dataclass(frozen=True)
class Finished:
    """The end of an answer. ``chat_id``: empty when it is not certain in which chat it is, or the chat is not Neura's. ``exact``: Freebuff has the message letter for letter as it was typed. ``native``: its agent tried
    or used a tool of its own. ``context``: the tokens that its chat holds now (0: not said), and ``compacts_at`` how many it can hold before
    Freebuff shortens it. ``compactions``: it was shortened, so it does not have all that was sent."""

    chat_id: str
    message_id: str
    text: str
    exact: bool = True
    native: str | None = None
    context: int = 0
    compacts_at: int | None = None
    compactions: int = 0
    usage: dict[str, int] | None = None
    run: RunInfo | None = None


def trouble(state: PageState, *, uncertain: bool = False) -> FreebuffError:
    """The error for a page that cannot take a message, or did not answer it."""
    message = _SAYS.get(state.state, _SAYS["unknown"])
    if state.state in ("queued", "limit"):
        message += " It shows no time." if state.until is None else (
            " It says to try again at " + time.strftime("%Y-%m-%d %H:%M", time.localtime(state.until)) + ".")
    error = FreebuffError(f"freebuff_{state.state}", message, _STATUS.get(state.state, 503), uncertain=uncertain)
    error.usable_at = state.until  # Retry-After
    return error


def _unclear(uncertain: bool = True) -> FreebuffError:
    return FreebuffError("freebuff_unclear", "Freebuff's answer came in a form that Neura does not understand, so nothing of it was "
                         "used. Neura needs an update for Freebuff's page.", 502, uncertain=uncertain)


def _time_in(text: str) -> float | None:
    """The time that a text like "try again in 1 hour 5 minutes" names."""
    for found in _IN.finditer(text):
        seconds = sum(int(number) * _UNITS[unit[0].lower()] for number, unit in _SPAN.findall(found[1]))
        if 0 < seconds <= 31 * 86400:
            return time.time() + seconds
    return None


def _screen(text: str) -> PageState | None:
    for state, pattern in _SCREENS:
        if pattern.search(text):
            return PageState(state, _SAYS[state], _time_in(text) if state in ("queued", "limit") else None)
    return None


def _read(facts: dict[str, Any], site: str) -> PageState:
    visible = bool(facts["visible"])

    def says(state: State, until: float | None = None) -> PageState:
        return PageState(state, _SAYS.get(state), until, visible)

    if facts["origin"] != site:  # the sign-in of another site, such as Google's
        return says("signed_out" if str(facts["origin"]).startswith("https://") else "unknown")
    if facts["challenge"]:
        return says("verification")
    found = _screen("\n".join([*facts["notices"], facts["page"]]))
    if found is not None:
        return says(found.state, found.until)
    if facts["composer"]:
        return says("busy" if facts["stop"] else "ready")
    return says("signed_out" if _SIGN_IN.search(facts["page"]) else "unknown")


def _prompt_in(events: Any) -> str | None:
    """The message that a run answers, which is its first event."""
    first = events[0] if isinstance(events, list) and events and isinstance(events[0], dict) else {}
    payload = first.get("payload")
    prompt = payload.get("prompt") if first.get("kind") == "user" and isinstance(payload, dict) else None
    return prompt if isinstance(prompt, str) else None


def _run_info(record: dict[str, Any]) -> RunInfo:
    model, chat = record.get("model"), record.get("chatId")
    return RunInfo(model if isinstance(model, str) else None, str(record.get("status") or ""), chat if isinstance(chat, str) else None)


def _same(said: str | None, prompt: str) -> bool:
    return said is not None and said.split() == prompt.split()  # spaces may differ


def _complete(value: Any) -> Any:
    """An answer of the page's server that is the whole list, not a part of it or an error."""
    if isinstance(value, dict) and (value.get("error") or value.get("nextCursor") or value.get("available") is False):
        raise ValueError
    return value


def _project_list(value: Any) -> list[ProjectInfo]:
    if isinstance(value, dict):
        value = value["items"] if "items" in value else value["projects"]
    if not isinstance(value, list):
        raise ValueError
    return [ProjectInfo(str(project["name"]), str(project["id"])) for project in value]


def _apps(value: Any) -> list[str]:
    """The connected apps, by the names of the page's own catalogue: a connection can also hold the name of an account."""
    connections, names = value["connections"], {}
    if not isinstance(connections, list):
        raise ValueError

    def collect(part: Any) -> None:
        if isinstance(part, dict) and isinstance(part.get("slug"), str) and isinstance(part.get("name"), str):
            names[part["slug"]] = part["name"]
        for inner in part.values() if isinstance(part, dict) else part if isinstance(part, list) else ():
            collect(inner)

    collect([part for key, part in value.items() if key != "connections"])
    found = []
    for connection in connections:
        said = [inner for inner in connection.values() if isinstance(inner, str)] if isinstance(connection, dict) else []
        found.append(next((_plain(names[slug]) for slug in said if slug in names), "an app"))
    return found


def _servers(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError
    return [_plain(server.get("name") if isinstance(server, dict) else None) or "a custom MCP server" for server in value]


def _plain(name: Any) -> str:
    return " ".join(name.split())[:80] if isinstance(name, str) else ""


class _Network:
    """DevTools tells of the page's requests only as long as somebody here listens."""

    def __init__(self, page: CDPPage) -> None:
        self._page = page
        self._listeners = 0

    async def on(self) -> None:
        self._listeners += 1
        if self._listeners == 1:
            await self._page.send("Network.enable", timeout=ANSWER_WAIT)

    async def off(self) -> None:
        self._listeners -= 1
        if not self._listeners:
            with contextlib.suppress(QwenError):
                await self._page.send("Network.disable", timeout=ANSWER_WAIT)


class _Ear:
    """Hears of the page's own requests between :meth:`start` and :meth:`close`."""

    def __init__(self, page: CDPPage, network: _Network) -> None:
        self._page = page
        self._network = network
        self._off: list[Callable[[], None]] = []

    async def start(self) -> None:
        for event, handler in (("requestWillBeSent", self._asked), ("responseReceived", self._answered), ("dataReceived", self._data),
                               ("loadingFinished", self._ended), ("loadingFailed", self._failed)):
            self._off.append(self._page.on_event(f"Network.{event}", handler))
        await self._network.on()

    async def close(self) -> None:
        if self._off:
            for off in self._off:
                off()
            self._off.clear()
            await self._network.off()

    def _asked(self, event: dict) -> None: ...
    def _answered(self, event: dict) -> Awaitable[None] | None: ...
    def _data(self, event: dict) -> None: ...
    def _ended(self, event: dict) -> Awaitable[None] | None: ...
    def _failed(self, event: dict) -> None: ...

    async def _body(self, request: str) -> Any:
        answer = await self._page.send("Network.getResponseBody", {"requestId": request}, timeout=ANSWER_WAIT)
        return json.loads(base64.b64decode(answer["body"]) if answer.get("base64Encoded") else answer["body"])


class _Lists(_Ear):
    """What the page's server answers to the page for some lists. Of an answer only what its reader takes is kept."""

    def __init__(self, page: CDPPage, network: _Network, readers: dict[str, Callable[[Any], list]]) -> None:
        super().__init__(page, network)
        self._readers = readers
        self._kinds: dict[str, tuple[str, str]] = {}  # request id -> the load of the page that asked, and the path
        self._status: dict[str, int] = {}
        self._found: dict[tuple[str, str], list | None] = {}  # the last answer; None: it is not a complete one
        self._news = asyncio.Event()

    def of(self, load: str) -> dict[str, list | None]:
        return {path: found for (by, path), found in self._found.items() if by == load}

    async def wait(self, done: Callable[[], bool], seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not done():
            self._news.clear()
            try:
                await asyncio.wait_for(self._news.wait(), max(0.01, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                return done()
        return True

    def _asked(self, event: dict) -> None:
        request = event.get("request") or {}
        url = urlsplit(str(request.get("url")))
        if request.get("method") == "GET" and url.path in self._readers and not url.query:  # a query asks for a part
            self._kinds[event["requestId"]] = str(event.get("loaderId")), url.path

    def _answered(self, event: dict) -> None:
        if event["requestId"] in self._kinds:
            self._status[event["requestId"]] = (event.get("response") or {}).get("status")

    def _ended(self, event: dict) -> Awaitable[None] | None:
        request = event["requestId"]
        if request not in self._kinds:
            return None
        if self._status.get(request) == 200:
            return self._read(request)
        self._put(request, None)  # also 304: what the page has then is not seen here
        return None

    def _failed(self, event: dict) -> None:
        if event["requestId"] in self._kinds:
            self._put(event["requestId"], None)

    async def _read(self, request: str) -> None:
        found = None
        with contextlib.suppress(QwenError, ValueError, LookupError, TypeError, AttributeError, RecursionError):
            found = self._readers[self._kinds[request][1]](_complete(await self._body(request)))
        self._put(request, found)

    def _put(self, request: str, found: list | None) -> None:
        self._found[self._kinds[request]] = found
        self._news.set()


class _Wire(_Ear):
    """The requests of the page that belong to one message: the one that sends it, and the stream, record and stored events of its run.
    Everything else that the page does is not looked at."""

    def __init__(self, page: CDPPage, network: _Network) -> None:
        super().__init__(page, network)
        self._news: asyncio.Queue[tuple[str, str, Any]] = asyncio.Queue()
        self._kinds: dict[str, tuple[str, str]] = {}  # request id -> what it is, and its run
        self._cursors: dict[str, str | None] = {}
        self._held: dict[str, list[bytes]] = {}  # pieces that came before the earlier ones were read
        self._texts: dict[str, SseText] = {}
        self._stored: dict[str, tuple[list[Any], tuple[Any, ...]]] = {}
        self._instance = ""  # what the page's server answered to the send
        self.info: dict[str, RunInfo] = {}
        self._prompts: dict[str, str] = {}

    def chats(self, run: str) -> set[str]:
        """What the page's server calls the chat of this message, which ``run`` answers."""
        return {name for name in (self._instance, self.info[run].chat_id if run in self.info else None) if name}

    def run_of(self, prompt: str) -> str:
        return next((run for run, said in self._prompts.items() if _same(said, prompt)), "")

    def stored(self, run: str) -> list[Any]:
        """The events of ``run`` from its first one on, as far as the page loaded them in one piece."""
        return self._stored.get(run, ([], ()))[0]

    async def next(self, seconds: float) -> tuple[str, str, Any] | None:
        try:
            return await asyncio.wait_for(self._news.get(), max(0.01, seconds))
        except asyncio.TimeoutError:
            return None

    def _asked(self, event: dict) -> None:
        request = event.get("request") or {}
        url, method = urlsplit(str(request.get("url"))), request.get("method")
        path = url.path
        if method == "POST" and path == _SENDS:
            kind = ("send", "")
        elif method == "GET" and (found := _RUN_STREAM.fullmatch(path)):
            kind = ("stream", found[1])
        elif method == "GET" and (found := _RUN_RECORD.fullmatch(path)):
            kind = ("record", found[1])
        elif method == "GET" and (found := _RUN_EVENTS.fullmatch(path)):
            kind = ("stored", found[1])
            self._cursors[event["requestId"]] = parse_qs(url.query).get("cursor", [None])[0]
        else:
            return
        self._kinds[event["requestId"]] = kind
        if kind[0] in ("send", "stream"):
            after = parse_qs(url.query).get("after", [""])[0]
            self._news.put_nowait((kind[0], kind[1], int(after) if after.isdecimal() else 0))

    def _answered(self, event: dict) -> Awaitable[None] | None:
        kind, run = self._kinds.get(event["requestId"], ("", ""))
        status = (event.get("response") or {}).get("status")
        if kind == "send":
            self._news.put_nowait(("sent", "", status))
        elif kind == "stream" and status == 200:
            return self._open(event["requestId"], run)
        return None

    async def _open(self, request: str, run: str) -> None:
        self._held[request] = []
        try:
            early = (await self._page.send("Network.streamResourceContent", {"requestId": request}, timeout=ANSWER_WAIT)).get("bufferedData")
            first = base64.b64decode(early or "")
        except QwenError:
            # A short answer can be over already.
            try:
                whole = await self._page.send("Network.getResponseBody", {"requestId": request}, timeout=ANSWER_WAIT)
                first = base64.b64decode(whole["body"]) if whole.get("base64Encoded") else str(whole.get("body") or "").encode()
            except QwenError:
                self._news.put_nowait(("unread", run, None))
                return
        self._texts[request] = SseText()
        for piece in (first, *self._held.pop(request)):
            self._feed(request, run, piece)

    def _data(self, event: dict) -> None:
        request = event["requestId"]
        kind, run = self._kinds.get(request, ("", ""))
        if kind != "stream" or not event.get("data"):
            return
        piece = base64.b64decode(event["data"])
        if request in self._held:
            self._held[request].append(piece)
        elif request in self._texts:
            self._feed(request, run, piece)

    def _feed(self, request: str, run: str, piece: bytes) -> None:
        try:
            for frame in self._texts[request].feed(piece):
                if run not in self._prompts and (prompt := _prompt_in(frame.get("events"))) is not None:
                    self._prompts[run] = prompt
                self._news.put_nowait(("frame", run, frame))
        except Unclear:
            self._news.put_nowait(("unclear", run, None))

    def _ended(self, event: dict) -> Awaitable[None] | None:
        kind, run = self._kinds.get(event["requestId"], ("", ""))
        if kind in ("record", "send", "stored"):
            return self._read(event["requestId"], "said" if kind == "send" else kind, run)
        if kind == "stream":
            self._news.put_nowait(("ended", run, None))
        return None

    def _failed(self, event: dict) -> None:
        kind, run = self._kinds.get(event["requestId"], ("", ""))
        if kind == "stream":
            self._news.put_nowait(("ended", run, None))
        elif kind == "send":
            self._news.put_nowait(("sent", "", 0))

    async def _read(self, request: str, kind: str, run: str) -> None:
        with contextlib.suppress(QwenError, ValueError, LookupError, TypeError, AttributeError):  # the answer itself does not depend on it
            value = await self._body(request)
            if kind == "stored":
                self._store(run, self._cursors[request], value)
            elif kind == "record":
                self.info[run] = _run_info(value)
            elif not self._instance:
                self._instance = str(value.get("instanceId") or "")
            self._news.put_nowait((kind, run, value if kind != "stored" else None))

    def _store(self, run: str, cursor: str | None, value: dict[str, Any]) -> None:
        items, goes_on = value["items"], (value.get("nextCursor"), value.get("endCursor"))
        if not isinstance(items, list):
            return
        if cursor is None:
            self._stored[run] = items, goes_on
        elif run in self._stored and cursor in self._stored[run][1]:
            self._stored[run] = [*self._stored[run][0], *items], goes_on


class FreebuffPage:
    def __init__(self, page: CDPPage, *, site: str = SITE) -> None:
        self._page = page
        self.site = site
        self.posted = False  # a message may be on its way, and its answer is not complete
        self._network = _Network(page)
        self._wire: _Wire | None = None  # open, and nobody reads the answer in it
        self._its: _Wire | None = None   # of the message that was sent last
        self._moves: set[asyncio.Task[None]] = set()
        self._load = ""  # DevTools' name for the document that is open
        self._listed: list[ProjectInfo] | None = None  # the projects when it was loaded; None: that is not known
        self._listed_at = float("-inf")
        self._sent = ""
        self.left = ""  # the hash of the text that Neura put into the message box, as long as it can be there
        self.keep: Callable[[str], None] = lambda left: None  # stores it, for the case that Neura ends
        self._from: str | None = None  # the chat that the message was sent in; None: a new one
        self._meant: tuple[Any, Any] | None = None  # where the next message goes, when a step has gone there
        # Chats that Neura made -> our last answer there, and how many turns the chat had then.
        self._marks: dict[str, tuple[str, int]] = {}

    @property
    def closed(self) -> bool:
        return self._page.closed

    # -- looking --------------------------------------------------------------

    async def _run(self, script: str) -> Any:
        return await self._page.evaluate(f"(() => {{{_ENDED}try {{ return (() => {{{_JS}{script}}})(); }} finally {{ {_BACK} }}}})()",
                                         gesture=False, timeout=ANSWER_WAIT)

    async def _facts(self) -> dict[str, Any]:
        facts = await self._run(_LOOK)
        if not isinstance(facts, dict):
            raise _unclear(self.posted)
        return facts

    async def state(self) -> PageState:
        return _read(await self._facts(), self.site)

    async def _until(self, done: Callable[[dict[str, Any]], bool], seconds: float) -> dict[str, Any] | None:
        """The facts once they are ``done``; None when they are not in time."""
        deadline = time.monotonic() + seconds
        while True:
            facts = await self._facts()
            if done(facts):
                return facts
            if time.monotonic() > deadline:
                return None
            await asyncio.sleep(_POLL)

    # -- the pointer and the keys ---------------------------------------------

    async def _mouse(self, kind: str, spot: dict[str, float], button: str = "none") -> None:
        await self._page.send("Input.dispatchMouseEvent", {"type": kind, **spot, "button": button, "clickCount": int(button != "none")},
                              timeout=ANSWER_WAIT)

    async def _point(self, spot: dict[str, float]) -> None:
        """Move the pointer. In a window that Chrome does not draw the answer to that takes 5 s, as it waits for a frame, while the next
        click takes the pointer there at once: so it is not waited for."""
        move = asyncio.create_task(self._mouse("mouseMoved", spot))
        self._moves.add(move)
        move.add_done_callback(self._moved)
        await asyncio.sleep(0)  # so that it is on its way before what follows

    def _moved(self, move: asyncio.Task[None]) -> None:
        self._moves.discard(move)
        if not move.cancelled():
            move.exception()

    async def _spot(self, what: str, *, left: bool = False) -> dict[str, float] | None:
        """Where to click ``what``, or with ``left`` the left end of it."""
        return await self._run(f"const found = {what};" + _SPOT % ("10" if left else "Infinity"))

    async def _hidden(self) -> bool:
        return bool(await self._run("return document.visibilityState !== 'visible';"))

    async def _click(self, what: str, *, before: Callable[[], None] | None = None) -> bool:
        """Click a control once it stands still: the page moves its controls while the message box grows. False: it was not clicked, as
        it is not there, something is on top of it or it does not come to rest. ``before`` runs right before the button goes down. In a
        page that Chrome does not draw nothing moves."""
        if await self._hidden():
            if await self._spot(what) is None:
                return False
            if before is not None:
                before()
            return bool(await self._run(f"const found = {what};{_PRESS}"))
        spot: dict[str, float] | None = None
        since = began = time.monotonic()
        while True:
            found = await self._spot(what)
            if found is None or time.monotonic() - began > STEP_WAIT:
                return False
            if spot is None or abs(found["x"] - spot["x"]) + abs(found["y"] - spot["y"]) > 1:
                spot, since = found, time.monotonic()
                await self._point(spot)
            elif time.monotonic() - since >= STEADY:
                break
            await asyncio.sleep(_POLL)
        if before is not None:
            before()
        await self._mouse("mousePressed", spot, "left")
        await self._mouse("mouseReleased", spot, "left")
        return True

    async def _click_in(self, row: str, what: str, *, before: Callable[[], None] | None = None) -> bool:
        """:meth:`_click` for a control that takes no click unless the pointer is over ``row``, and only once it came there anew."""
        spot = await self._spot(row, left=True)
        if spot is not None:
            await self._point({"x": spot["x"] + 400, "y": spot["y"]})
            await self._point(spot)
            await asyncio.sleep(_POLL)
        return await self._click(what, before=before)

    async def _key(self, key: str, code: int, *, modifiers: int = 0, commands: tuple[str, ...] = ()) -> None:
        for kind in ("keyDown", "keyUp"):
            await self._page.send("Input.dispatchKeyEvent", {
                "type": kind, "key": key, "code": f"Key{key.upper()}" if len(key) == 1 else key, "windowsVirtualKeyCode": code,
                "modifiers": modifiers, **({"commands": list(commands)} if commands and kind == "keyDown" else {})}, timeout=ANSWER_WAIT)

    async def _enter(self, text: str) -> bool:
        """Put ``text`` into the empty message box; whether it holds exactly that now. Typing loses blank lines and continues
        lists, a dropped text arrives as it is."""
        for _ in range(_DROPS):
            if not await self._click(_BOX) and not ((await self._close_advert())[0] and await self._click(_BOX)):
                return False
            if (spot := await self._spot(_BOX, left=True)) is None:
                continue  # that click itself can bring up the advertisement; under anything else the next one fails
            self._mine(_digest({**await self._facts(), "draft": text}))
            data = {"items": [{"mimeType": "text/plain", "data": text}], "dragOperationsMask": 1}
            for kind in ("dragEnter", "dragOver", "drop"):
                await self._page.send("Input.dispatchDragEvent", {"type": kind, **spot, "data": data}, timeout=LOAD_WAIT)
            if await self._until(lambda facts: facts["draft"] == text, DROP_WAIT) is not None:
                return True
            if (await self._facts())["draft"]:
                return False
            # Seen on the page: a drop can get lost. Nothing was sent yet.
        return False

    async def _empty(self) -> None:
        """Take out what :meth:`_enter` put in. Under a dialog, a screen for the person or while somebody writes in a field it stays for
        now: a click there could close the one and takes the focus from the other. :meth:`tidy` takes it out once that is over."""
        with contextlib.suppress(QwenError):
            facts = await self._facts()
            free = not (facts["dialog"] or facts["typed"]) and _read(facts, self.site).state in ("ready", "busy")
            for _ in range(_DROPS if free else 0):
                if await self._hidden():
                    await self._run(_CLEAR)
                elif await self._click(_BOX):
                    if (await self._facts())["draft"] not in (facts["draft"], ""):
                        return  # somebody has just gone on with it
                    await self._key("a", 65, modifiers=2, commands=("selectAll",))
                    await self._key("Backspace", 8)
                if await self._until(lambda facts: not facts["draft"], 1.0) is not None:
                    self._mine("")
                    return
            log.warning("Neura's text is still in Freebuff's message box")

    async def leftover(self) -> tuple[str, bool]:
        """Neura's own text that is still in the message box, or "", and whether the window is free to take it out."""
        facts = await self._facts()
        if not self._own(facts):
            return "", False
        away = facts["visible"] and facts["away"]
        return facts["draft"], not (facts["dialog"] or facts["typed"] or away) and _read(facts, self.site).state in ("ready", "busy")

    async def tidy(self, text: str) -> None:
        """Take ``text`` out of the message box, or a person could send it. Somebody is at the window then, so all is looked at in the same
        step, no click comes between what he types, and the focus is not taken from where he is."""
        await self._run(f"const now = (() => {{{_LOOK}}})(); if (now.draft === {json.dumps(text)} && !now.dialog && !now.typed "
                        f"&& !(now.visible && now.away)) {{ {_CLEAR} }}")

    def _own(self, facts: dict[str, Any]) -> bool:
        return bool(facts["draft"]) and _digest(facts) == self.left

    def _mine(self, left: str) -> None:
        self.left = left
        self.keep(left)

    # -- where the page is ----------------------------------------------------

    async def open(self, path: str = "/") -> None:
        """Go to an address of the site, and wait until the page is ready to be used. The app is at "/"; "/chat" is a page about it, with
        a box of another name."""
        lists = _Lists(self._page, self._network, {_PROJECTS: _project_list})
        self._listed = None
        try:
            await lists.start()
            before = (await self._facts())["load"]
            await self._navigate(path)
            if (facts := await self._loaded(before)) is not None and _read(facts, self.site).state in ("ready", "busy"):
                # The message box is there first. Then the page goes to its last chat, and its projects come last.
                await lists.wait(lambda: _PROJECTS in lists.of(self._load), LIST_WAIT)
                await self._settled()
                self._listed, self._listed_at = lists.of(self._load).get(_PROJECTS), time.monotonic()
        finally:
            await ended(lists.close())

    async def _navigate(self, path: str) -> None:
        went = await self._page.send("Page.navigate", {"url": self.site + path}, timeout=LOAD_WAIT)
        self._load = str(went.get("loaderId"))

    async def _loaded(self, before: float) -> dict[str, Any] | None:
        def there(facts: dict[str, Any]) -> bool:
            return facts["load"] != before and facts["ready"] and _read(facts, self.site).state != "unknown"

        deadline = time.monotonic() + LOAD_WAIT
        while time.monotonic() < deadline and not self._page.closed:
            with contextlib.suppress(QwenError):  # the old page is going, the new one is not there yet
                if (facts := await self._until(there, 1.0)) is not None:
                    return facts
        return None  # left to state(): it says "unknown", or what there is by now

    async def _settled(self) -> None:
        last, since = None, time.monotonic()
        deadline = since + STEP_WAIT
        while time.monotonic() - since < SETTLED and time.monotonic() < deadline:
            now = self._where(await self._facts())
            if now != last:
                last, since = now, time.monotonic()
            await asyncio.sleep(_POLL)

    @staticmethod
    def _where(facts: dict[str, Any]) -> tuple[Any, Any]:
        return facts["thread"], facts["project"]

    async def back(self) -> None:
        """From another view of the app, such as its services or settings, to the message box. Not away from a dialog or from what
        somebody writes."""
        facts = await self._facts()
        if facts["composer"] or facts["dialog"]:
            return
        await self._free(facts)
        await self.open()

    async def _want(self, done: bool, says: str = "Freebuff's page did not do what Neura asked of it, so nothing was sent. Look in its "
                    "window.") -> None:
        """Raise what the page shows when a step had no effect, or ``says`` when it shows nothing that explains it."""
        if done:
            return
        state = await self.state()
        if state.state not in ("ready", "busy"):
            raise trouble(state)
        if not state.visible:
            raise _covered()
        raise NotSent(says)

    async def select_mode(self, mode: Literal["chat"] = "chat") -> None:
        facts = await self._facts()
        if facts["chat"] is True:
            return
        await self._free(facts)
        await self._want(await self._click(_CHAT) and await self._until(lambda facts: facts["chat"] is True, STEP_WAIT) is not None)

    @staticmethod
    def _new(facts: dict[str, Any]) -> bool:
        return facts["composer"] and not facts["thread"] and not facts["turns"] and not facts["stop"]

    async def new_chat(self) -> None:
        """A new chat without a project."""
        def there(facts: dict[str, Any]) -> bool:
            return self._new(facts) and not facts["project"]

        self._meant = None, None
        facts = await self._facts()
        if there(facts):
            return
        await self._free(facts)
        if not await self._click(_NEW_CHAT) or await self._until(there, STEP_WAIT) is None:
            await self._free(await self._facts())
            await self.open()
            await self.select_mode("chat")
            await self._want(there(await self._facts()) or await self._click(_NEW_CHAT) and await self._until(there, STEP_WAIT) is not None)

    def _named(self, name: str) -> list[ProjectInfo]:
        return [known for known in self._listed or () if known.name == name]

    async def _shown(self, name: str) -> int:
        return await self._run(f"return project({json.dumps(name)}).length;")

    async def open_project(self, name: str, *, create: bool) -> ProjectInfo | None:
        """A new chat in the project ``name``; None: there is none, and it may not be made. What the page does not show is only taken for
        missing when its whole list, just loaded, does not have it."""
        await self._free(await self._facts())
        if not self._named(name) and time.monotonic() - self._listed_at > LIST_AGE:
            await self.open()
            await self.select_mode("chat")
        listed, shown = self._named(name), await self._shown(name)
        if shown > 1 or len(listed) > 1:
            raise NotSent("Freebuff has several projects with this name, so Neura cannot tell which one is meant. Nothing was sent.",
                          code="freebuff_project", status=400)
        if listed:
            return await self._at_project(listed[0], create=create)
        if not shown:
            if self._listed is None:
                raise NotSent("Neura could not read the list of Freebuff's projects, so it does not know whether this one is there. Nothing "
                              "was sent.", code="freebuff_project")
            return await self._create_project(name) if create else None
        # It is there, but its id is not known, as the list could not be read whole.
        section = f"project({json.dumps(name)})[0]"
        deadline = time.monotonic() + STEP_WAIT
        while not await self._click_in(f"{section}?.querySelector('.sidebar-project-heading')",
                                       f"({section} ? all('button.sidebar-project-new', {section})[0] : null)"):
            await self._want(time.monotonic() < deadline)
            await asyncio.sleep(_POLL)
        return await self._in_project(name)

    async def _at_project(self, project: ProjectInfo, *, create: bool) -> ProjectInfo | None:
        """By its address. The button for it gets its width in an animation, which stands still in a window that Chrome does not draw."""
        def there(facts: dict[str, Any]) -> bool:
            return self._new(facts) and facts["project"] == project.id and facts["chat"] is True

        if not there(await self._facts()):
            await self.open("/?project=" + quote(project.id, safe=""))
            if self._listed is not None and self._named(project.name) != [project]:  # renamed, removed or made anew since
                return await self.open_project(project.name, create=create)
            await self.select_mode("chat")
            await self._want(await self._until(there, STEP_WAIT) is not None)
        return await self._in_project(project.name)

    async def _in_project(self, name: str) -> ProjectInfo:
        facts = await self._until(lambda facts: self._new(facts) and bool(facts["project"]), STEP_WAIT)
        await self._want(facts is not None)
        assert facts is not None
        deadline = time.monotonic() + STEP_WAIT
        while not await self._run(f"const found = project({json.dumps(name)}); return found.length === 1 && "
                                  "!!found[0].querySelector('.sidebar-project-heading.active');"):
            await self._want(time.monotonic() < deadline)
            await asyncio.sleep(_POLL)
        self._meant = self._where(facts)
        return ProjectInfo(name, str(facts["project"]))

    async def _create_project(self, name: str) -> ProjectInfo:
        """Once: when it is not certain whether the project was made, no second one is. Its dialog does not stay open."""
        if len(name) > 100:
            raise NotSent("The name of a Freebuff project has at most 100 characters. Nothing was sent.", code="freebuff_project", status=400)
        by_hand = (f"Neura could not make the project {name!r} in Freebuff, so nothing was sent. Choose Chat in Freebuff's window, create a "
                   f"project named {name!r} there, then send again.")
        opens = False

        def goes() -> None:
            nonlocal opens
            opens = True

        try:
            deadline = time.monotonic() + STEP_WAIT
            while not (opens := await self._click_in(_ADD_PROJECT_ROW, _ADD_PROJECT, before=goes)
                       or await self._click(_START_PROJECT, before=goes)):
                await self._free(await self._facts())
                await self._want(time.monotonic() < deadline, by_hand)
                await asyncio.sleep(_POLL)
            deadline = time.monotonic() + STEP_WAIT
            while not await self._click(_PROJECT_NAME):
                await self._want(time.monotonic() < deadline, by_hand)
                await asyncio.sleep(_POLL)
            await self._page.send("Input.insertText", {"text": name}, timeout=ANSWER_WAIT)
            await self._want(await self._run(f"return {_PROJECT_NAME}?.value;") == name and await self._click(_CREATE_PROJECT), by_hand)
            await self._want(await self._until(lambda facts: bool(facts["project"]), LOAD_WAIT) is not None)
            await self._want(await self._until(lambda facts: not facts["dialog"], STEP_WAIT) is not None)
        except BaseException as exc:
            if opens and not await ended(self._leave_dialog(name)) and isinstance(exc, QwenError) and not self._page.closed:
                left = " The dialog for a new project may still be open there: close it in Freebuff's window."
                if not isinstance(exc, FreebuffError):  # its text can hold what DevTools said of the page
                    raise NotSent("Freebuff's window does not answer. Nothing was sent." + left, code="freebuff_window") from None
                exc.message += left
            raise
        return await self._in_project(name)

    async def _leave_dialog(self, name: str) -> bool:
        """Close the dialog that Neura opened for the project ``name``; whether it is certainly gone. The page is loaded anew, as no key gets
        to one that is not drawn, and a dialog that is still to come does not come then. One that holds something of somebody stays."""
        with contextlib.suppress(QwenError):
            facts = await self._facts()
            if not (facts["dialog"] and facts["name"] not in ("", name) or facts["besides"] or facts["draft"].strip()):
                await self.open()
                if not (await self._facts())["dialog"]:
                    return True
        log.warning("Neura's dialog for a new project may still be open in Freebuff's window")
        return False

    async def open_chat(self, chat_id: str, *, last_message: str) -> bool:
        """The chat ``chat_id`` as Neura left it after ``last_message``. False: it is gone, or somebody went on in it."""
        mark = self._marks.get(chat_id)
        if mark is None or mark[0] != last_message:
            return False
        facts = await self._facts()
        if facts["thread"] != chat_id:
            await self._free(facts)
            await self.open("/?thread=" + quote(chat_id, safe=""))
        # Too many turns can only be somebody's; fewer may still be loading.
        facts = await self._until(lambda facts: facts["thread"] != chat_id or facts["composer"] and facts["turns"] >= mark[1], STEP_WAIT)
        if facts is None or facts["thread"] != chat_id or facts["turns"] != mark[1] or facts["stop"] or _read(facts, self.site).state != "ready":
            return False
        self._meant = self._where(facts)
        return True

    async def connected(self) -> tuple[str, ...] | None:
        """The apps and custom MCP servers that are connected to the account, by name. None: that cannot be read. Taken from what the
        page's server answers to the page: on the page itself "none" looks like "not loaded yet"."""
        facts = await self._facts()
        if _read(facts, self.site).state != "ready":
            return None
        await self._free(facts)  # a message that somebody writes would be lost
        readers: dict[str, Callable[[Any], list]] = {_APPS: _apps, **dict.fromkeys(_SERVERS, _servers)}
        lists = _Lists(self._page, self._network, readers)
        try:
            await lists.start()
            await self._navigate(_SERVICES)  # so that the page asks for all of them now

            def found() -> list[list]:
                return [names for names in lists.of(self._load).values() if names is not None]

            await lists.wait(lambda: bool(lists.of(self._load)), LOAD_WAIT)
            if not await lists.wait(lambda: len(found()) == len(readers), STEP_WAIT):
                return None
            return tuple(sorted(name for names in found() for name in names))
        finally:
            await ended(lists.close())
            await self._free(await self._facts())
            await self.open()  # that view has no message box

    # -- a message and its answer ---------------------------------------------

    async def send(self, text: str) -> None:
        """Send ``text`` in the chat that is open. :class:`NotSent` and :class:`MessageTooLong`: it certainly was not."""
        text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip()
        if (size := units(text)) > MAX_PROMPT:
            raise MessageTooLong(f"Freebuff takes {MAX_PROMPT:,} characters in one message, and this one has {size:,}. Nothing was sent.")
        facts = await self._facts()
        state = _read(facts, self.site)
        if state.state != "ready":
            raise trouble(state)
        await self._free(facts)
        meant, self._meant = self._meant, None
        if meant is not None and meant != self._where(facts):
            raise NotSent("Freebuff's window went to another chat meanwhile. Nothing was sent.", code="freebuff_busy")
        await self._close_wire()
        wire, entered = _Wire(self._page, self._network), False
        self._its, self._sent, self._from = wire, text, facts["thread"]
        try:
            entered = await self._enter(text)
            now = await self._facts()
            if self._where(now) != self._where(facts):
                raise NotSent("Freebuff's window went to another chat meanwhile. Nothing was sent.", code="freebuff_busy")
            if not entered:
                if not now["visible"]:
                    raise _covered()
                raise NotSent("Freebuff's message box did not take the text exactly as it is, so it was not sent.")
            await wire.start()
            if not await self._press_send(facts):
                now = await self._facts()
                if self._where(now) != self._where(facts):
                    raise NotSent("Freebuff's window went to another chat meanwhile. Nothing was sent.", code="freebuff_busy")
                if (state := _read(now, self.site)).state != "ready":
                    raise trouble(state)
                await self._free({**now, "draft": "" if now["draft"] == text else now["draft"]})
                if not now["visible"]:
                    raise _covered()
                raise NotSent("Freebuff's page does not let Neura send now. Nothing was sent. Look in its window.")
        except BaseException:
            if self.posted:
                self._wire = wire
                raise
            await ended(wire.close())
            await ended(self._take_back(facts, entered))
            raise
        self._wire = wire

    async def _take_back(self, facts: dict[str, Any], entered: bool) -> None:
        """Empty the message box after a text that was not sent, but not of what somebody made of it, or wrote in another chat."""
        with contextlib.suppress(QwenError):
            now = await self._facts()
            if now["draft"] == self._sent or not entered and self._where(now) == self._where(facts):
                self._mine(_digest(now))  # the page can have changed it
                await self._empty()

    async def _close_wire(self) -> None:
        wire, self._wire = self._wire, None
        if wire is not None:
            await ended(wire.close())

    async def _close_advert(self, facts: dict[str, Any] | None = None) -> tuple[bool, dict[str, Any]]:
        """Close Freebuff's advertisement (see ``advert``) unless somebody writes; whether it was there and is gone, and what the page shows then."""
        facts = facts or await self._facts()
        if not facts["advert"] or facts["typed"] or facts["draft"].strip() and not self._own(facts) or not await self._click(_ADVERT):
            return False, facts
        log.info("Freebuff's advertisement for its phone app was closed")
        gone = await self._until(lambda facts: not facts["dialog"], STEP_WAIT)
        return gone is not None, gone or await self._facts()

    async def _free(self, facts: dict[str, Any]) -> None:
        """Raise when somebody writes in the window or has a dialog open there. What Neura left in the message box, and mere line breaks,
        are taken out."""
        if facts["advert"]:
            facts = (await self._close_advert(facts))[1]
        if facts["dialog"] or facts["typed"]:
            raise NotSent("A dialog is open in Freebuff's window, or there is text in a field. Nothing was sent. Close it there, then send again.",
                          code="freebuff_busy")
        draft = facts["draft"]
        if draft and (self._own(facts) or not draft.strip()):
            await self._empty()
            draft = (await self._facts())["draft"]
        if draft:
            raise NotSent("There is a message in Freebuff's window that somebody is writing. Nothing was sent.", code="freebuff_busy")

    def _goes(self) -> None:
        self.posted = True
        self.keep("")  # from now on the same words in the box can be somebody's

    async def _press_send(self, facts: dict[str, Any]) -> bool:
        """Only in the chat of ``facts``, with exactly the text in the box, and with no dialog, text of somebody or screen for the person:
        each of these can come at any time, so they are looked at in the same step as the button."""
        as_it_was = " && ".join(f"now.{key} === {json.dumps(value)}" for key, value in
                                (("thread", facts["thread"]), ("project", facts["project"]), ("draft", self._sent)))
        send = (f"(now => {as_it_was} && !now.dialog && !now.typed && !now.challenge && !{_NOTICE}.test(now.notices.join('\\n')) "
                f"? {_SEND} : null)((() => {{{_LOOK}}})())")
        deadline = time.monotonic() + STEP_WAIT
        while not await self._click(send, before=self._goes):  # the button needs a moment after the text
            self.posted = False
            if time.monotonic() > deadline:
                return False
            await self._close_advert()
            await asyncio.sleep(_POLL)
        return True

    async def _missed(self, wire: _Wire) -> bool:
        """Whether the click on Send certainly did nothing: the text is still in the box and the page asked for nothing. It is taken out,
        or every later message would find the box in use."""
        if (await self._facts())["draft"] != self._sent:
            return False
        await self._empty()
        while (news := await wire.next(0.5)) is not None:
            if news[0] in ("send", "sent", "stream"):
                return False
        self.posted = False
        return True

    async def reply(self, timeout: float) -> AsyncIterator[Delta | NativeTool | Finished]:
        """The answer to what :meth:`send` sent, from the page's own stream. Raises when it cannot be read whole."""
        wire, self._wire = self._wire, None
        if wire is None:
            raise RuntimeError("nothing was sent")
        try:
            async for item in self._reply(wire, timeout):
                yield item
        except Unclear:
            raise _unclear() from None
        finally:
            if self.posted:
                self._wire = wire  # for stop(), which has to know the chat
            else:
                await ended(wire.close())

    async def _reply(self, wire: _Wire, timeout: float) -> AsyncIterator[Delta | NativeTool | Finished]:
        began = looked = time.monotonic()
        out = began + SENT_WAIT
        broken: float | None = None  # since when no stream gives the answer whole
        reloaded = False
        used = 0  # stored events that were read
        streams: Counter[str] = Counter()
        runs: dict[str, Run] = {}
        ours = ""
        while True:
            now = time.monotonic()
            if now - began > timeout:
                raise FreebuffError("freebuff_timeout", f"Freebuff did not finish its answer within {timeout:g} s.", 504, uncertain=True)
            if out is not None and now > out:
                if await self._missed(wire):
                    raise FreebuffError("freebuff_not_taken", "Freebuff's page did not react to the click on Send, so nothing was sent.", 503)
                raise FreebuffError("freebuff_not_taken", "Send was clicked in Freebuff's window, but the page sent nothing. Neura does not "
                                    "send the message again. Look in the window.", 502, uncertain=True)
            if broken is not None:
                # The page can close the stream before its last word gets here, or lose it. The answer is then taken up from what the page
                # has or loads of it; the message is never sent again.
                how = ""
                if ours and len(events := wire.stored(ours)) > used:
                    used = len(events)
                    with contextlib.suppress(Incomplete):
                        for item in runs[ours].stored(events):
                            yield item
                        how = "from its stored events" if runs[ours].now.whole else ""
                if not how and ours and runs[ours].now.whole and now - broken > END_WAIT:
                    how = "without the last word of its stream"
                if how:
                    log.info("Freebuff's answer was read %s: %s", how, runs[ours].told())
                    await self._record(wire, ours)
                    yield await self._finished(runs[ours].now, wire.info.get(ours), wire.chats(ours))
                    return
                if now - broken > RELOAD_AFTER and not reloaded:
                    # Only while the window is still in this message's chat, and nobody writes there.
                    facts = await self._facts()
                    if facts["thread"] in wire.chats(ours or next(iter(runs), "")) and not (
                            facts["draft"].strip() or facts["dialog"] or facts["typed"]):
                        reloaded = True
                        await self.open("/?thread=" + quote(str(facts["thread"]), safe=""))
                        continue
                if now - broken > AGAIN_WAIT:
                    log.warning("Freebuff's answer was lost; page loaded again %s; %s", "yes" if reloaded else "no",
                                "; ".join(run.told() for run in runs.values()) or "no run was seen")
                    raise FreebuffError("freebuff_lost", "The answer broke off: Freebuff's page lost its connection.", 502, uncertain=True)
            news = await wire.next(LOOK_EVERY)
            if time.monotonic() - looked > LOOK_EVERY:
                looked = time.monotonic()
                await self._check()
            if news is None:
                continue
            kind, run_id, value = news
            if kind == "send":
                out = None
            elif kind == "stream":
                out = None
                streams[run_id] += 1
                runs.setdefault(run_id, Run()).opened(value)
                if not ours or run_id == ours:
                    broken = None
            elif kind == "sent" and value != 200:
                raise self._refused(value)
            elif kind == "said" and isinstance(value, dict) and value.get("kind", "submitted") != "submitted":
                raise self._refused(200)
            elif kind == "stored":
                # No stream of it was read from its beginning. Only a run that the page started to read since Send can be this message's.
                if not ours and broken is not None and run_id in runs and _same(_prompt_in(wire.stored(run_id)), self._sent):
                    ours = run_id
                    self._mine("")
            elif kind == "unclear":
                raise Unclear
            elif kind in ("ended", "unread"):
                streams[run_id] -= kind == "ended"
                if (not ours or run_id == ours) and (kind == "unread" or streams[run_id] < 1):
                    broken = broken or time.monotonic()
            elif kind == "frame":
                run = runs.setdefault(run_id, Run())
                try:
                    found = run.feed(value)
                except Incomplete:
                    if not ours or run_id == ours:
                        broken, used = broken or time.monotonic(), 0
                    continue
                stream = run.now
                if stream.prompt is not None and not ours:
                    # Spaces may differ; anything else is another message, from somebody at the window.
                    if not _same(stream.prompt, self._sent):
                        raise FreebuffError("freebuff_other", "Freebuff answers another message than the one Neura sent: somebody used its "
                                            "window at the same time.", 502, uncertain=True)
                    ours = run_id
                    self._mine("")
                if run_id != ours:
                    if found:
                        raise Unclear
                    continue
                if streams[run_id] > 0:
                    broken = None
                for item in found:
                    yield item
                if stream.asks:
                    raise FreebuffError("freebuff_asks", "Freebuff waits for an answer or an approval in its window. Neura does not give "
                                        "it: do that there yourself.", 503, uncertain=True)
                self.posted = self.posted and not stream.over
                if stream.status == "cancelled":
                    raise FreebuffError("freebuff_stopped", "The answer was stopped in Freebuff's window.", 502, uncertain=True)
                if stream.error or stream.over and stream.status != "completed":
                    raise trouble(shown, uncertain=True) if (shown := _screen(stream.error or "")) else FreebuffError(
                        "freebuff_failed", "Freebuff ended its answer with an error.", 502, uncertain=True)
                if stream.over:
                    await self._record(wire, run_id)
                    yield await self._finished(stream, wire.info.get(run_id), wire.chats(run_id))
                    return

    @staticmethod
    async def _record(wire: _Wire, run_id: str) -> None:
        """A short answer can be over before the record of its run, which names its chat."""
        deadline = time.monotonic() + RECORD_WAIT
        while run_id not in wire.info and await wire.next(deadline - time.monotonic()) is not None:
            pass

    async def _check(self) -> None:
        state = await self.state()
        if state.state in ("verification", "banned", "limit", "signed_out"):
            raise trouble(state, uncertain=True)

    def _refused(self, status: Any) -> FreebuffError:
        known: dict[Any, State] = {401: "signed_out", 429: "limit"}
        if status in known:
            return trouble(PageState(known[status]), uncertain=True)
        return FreebuffError("freebuff_refused", "Freebuff did not take the message"
                             + (f" (HTTP {status})." if status else ": the connection failed."), 502, uncertain=True)

    async def _finished(self, run: RunStream, info: RunInfo | None, chats: set[str]) -> Finished:
        facts = await self._until(lambda facts: bool(facts["thread"]) and not facts["stop"], STEP_WAIT)
        self.posted = False
        # The address alone does not do: somebody can have opened another chat meanwhile.
        known = facts is not None and facts["thread"] in chats and (self._from is None or self._from == facts["thread"] in self._marks)
        chat = str(facts["thread"]) if facts is not None and known else ""
        assert run.finished is not None
        if facts is not None and known:
            self._marks[chat] = run.finished, facts["turns"]
            while len(self._marks) > 256:
                del self._marks[next(iter(self._marks))]
        return Finished(chat, run.finished, run.text, run.prompt == self._sent, run.native, run.context, run.compacts_at, run.compactions,
                        run.usage, info)

    def _in_its_chat(self, facts: dict[str, Any]) -> bool:
        """Whether the window shows the chat of the message that was sent last: somebody can have opened another one, where an answer of
        his own runs."""
        if self._from is not None:
            return facts["thread"] == self._from
        chats = self._its.chats(self._its.run_of(self._sent)) if self._its is not None else set()
        return facts["thread"] in chats if chats else facts["thread"] is None

    async def stop(self) -> bool:
        """End the answer to the message that was sent last, with the page's own button. True: it certainly does not run any more."""
        try:
            if _read(await self._facts(), self.site).state not in ("ready", "busy"):
                return False  # that screen is the person's
            deadline = time.monotonic() + STOP_SEEN  # the button comes a moment after the send
            while self.posted:
                facts = await self._until(lambda facts: facts["stop"] and self._in_its_chat(facts), deadline - time.monotonic())
                if facts is None:
                    return False
                if await self._click(f"(at.get('thread') === {json.dumps(facts['thread'])} ? {_STOP} : null)"):
                    over = await self._until(lambda facts: self._in_its_chat(facts) and not facts["stop"], STOP_WAIT)
                    self.posted = over is None
                    return over is not None
                if time.monotonic() > deadline:
                    return False
            return True
        finally:
            await self._close_wire()
