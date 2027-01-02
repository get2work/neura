"""Captcha detection and waiting for a human (spec §2.8).

Public API: CAPTCHA, CaptchaState, CHALLENGE_MARKERS, is_challenge, visible_captcha, wait_for_human, block_seconds,
block_error, clear_block, look_again, LEAVES, AGAIN.

A person solves every captcha, in the Chrome where it appears. This module only reads the page: which kind it shows, and
whether the baxia punish slider (Aliyun NoCaptcha, in the ``#baxia-dialog-content`` iframe) shows a hard block. Nothing here
presses, drags or types.

A hard block (nc.js verdict 300/69634, or the WAF block page) cannot be solved: every waiter, and every request
for ``QWEN_PROXY_BLOCK_BACKOFF`` seconds, fails at once with :class:`QwenBlocked` (503 + Retry-After).

With ``QWEN_PROXY_ROTATE_CAPTCHA`` on, a captcha that a turn of a group met outlives the requests that wait for it: one task
per account keeps it pending until it is solved (:meth:`CaptchaState.keep`), and a turn that another account can take
(:data:`LEAVES`) leaves it at once, or when the captcha is as old as ``QWEN_PROXY_ROTATE_CAPTCHA_WAIT`` says, 3 minutes at most.

Clients that give up and ask again meet the same captcha again and again: the window comes forward and the phone is alerted once
in 3 minutes, when that got through (:class:`_Way`); the sound plays whenever somebody waits.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

from . import tab_state, waits
from .breaker import BREAKER
from .contracts import CaptchaSnapshot
from .errors import CaptchaRequired, QwenBlocked, QwenError
from .front_window import FRONT
from .settings import get_settings

if TYPE_CHECKING:
    from .cdp import CDPPage

__all__ = [
    "CHALLENGE_MARKERS", "is_challenge", "CaptchaState", "CAPTCHA", "visible_captcha", "wait_for_human",
    "block_seconds", "block_error", "clear_block", "look_again", "LEAVES", "AGAIN",
]

log = logging.getLogger(__name__)

CaptchaKind = Literal["puzzle", "slider", "block"]

CHALLENGE_MARKERS: tuple[str, ...] = ("FAIL_SYS_USER_VALIDATE", "RGV587", "rgv587", "_____tmd_____", "aliyun_waf_aa")
_HEAD = 800

_POLL = 0.25
_KEEP_POLL = 2.0         # once nobody waits for the captcha any more
_BEEP_EVERY = 30.0
_FOCUS_TIMEOUT = 5.0
_LOOK_TIMEOUT = 2.0
_BLOCK_CHECK = 2.0       # during the wait for a person, how often the slider is checked for a hard block
_TELL_EVERY = 180.0      # how often the person is told of the same captcha
_TELL_AGAIN = 15.0       # and when that did not get through
_RELOAD_SECONDS = 60.0   # how long a page reloaded from the captcha view may take, and what goes meanwhile was not solved

# Selectors are Qwen's/Aliyun's and may change; only verifiable live (spec §15).
_VISIBLE_JS = """(() => {
  const shown = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  if (shown('#aliyunCaptcha-img')) return 'puzzle';
  if (shown('#baxia-dialog-content') || shown('#baxia-nc-container')) return 'slider';
  if (shown('#waf_nc_block')) return 'block';
  if (document.readyState !== 'complete' || !document.body) return 'loading';
  return null;
})()"""
_KINDS = ("puzzle", "slider", "block")
_RELOADED_JS = "({load: performance.timeOrigin, kind: " + _VISIBLE_JS + "})"

# Whether the NoCaptcha slider shows a hard block. nc.js renders it in baxia's same-origin iframe, or (renderNC) in the page.
_NC_JS = r"""(() => {
  const frame = document.getElementById('baxia-dialog-content');
  let doc = null;
  if (frame && frame.tagName === 'IFRAME') {
    try { doc = frame.contentDocument; } catch (e) { return {state: 'none'}; }
  } else if (document.getElementById('baxia-nc-container')) {
    doc = document;
  }
  const err = doc && doc.querySelector('.errloading');
  if (err && /\(error:/.test(err.textContent || '')) {
    return {state: 'blocked', code: ((err.textContent || '').match(/\(error:([^)]*)\)/) || [])[1] || ''};
  }
  return {state: 'none'};
})()"""


# Set by a turn that may go to another account (``server.moving``): asked with whether this request posted the turn, it
# says how the turn leaves a captcha: ``now``, ``wait``, or None when it stays. Not set: the request cannot move at all. One with an
# attribute ``seconds`` speaks for a turn of another computer: that one's rules count, not the settings here, and so long it waits.
LEAVES: contextvars.ContextVar[Callable[[bool], str | None] | None] = contextvars.ContextVar("captcha_leaves", default=None)
# Awaited when the captcha is gone and the request goes out again: raises when the account may not have it any more.
AGAIN: contextvars.ContextVar[Callable[[], Awaitable[None]] | None] = contextvars.ContextVar("captcha_again", default=None)


class _NoCaptchaAppeared(CaptchaRequired):
    """No captcha became visible within ``appear_timeout``."""


def is_challenge(body_head: str) -> bool:
    """True when the start of a response body is a WAF/baxia challenge instead of data."""
    head = body_head[:_HEAD]
    return any(marker in head for marker in CHALLENGE_MARKERS)


def block_seconds() -> int:
    """``QWEN_PROXY_BLOCK_BACKOFF`` (read now): how long a hard block answers 503 at once; 0 = off."""
    try:
        return max(0, int(getattr(get_settings(), "block_backoff", 300)))
    except (TypeError, ValueError):
        return 300


class _Way:
    """One way to tell the person of a captcha, the window or the phone. Only what got through starts the long pause."""

    def __init__(self) -> None:
        self.which: tuple[Any, str] | None = None  # the captcha: its tab and kind
        self.late = False            # that one's time was over already
        self.at = 0.0
        self.reached = False
        self.task: asyncio.Future[Any] | None = None  # on its way

    def due(self, which: tuple[Any, str], late: bool, now: float, came: bool) -> bool:
        """``came``: a request just began to wait there. It tries again at once what failed, and tells once more of a captcha
        whose time is over since."""
        if which != self.which:
            return True
        if self.task is not None:
            return False
        if came and (not self.reached or (late and not self.late)):
            return True
        return not 0 <= now - self.at < (_TELL_EVERY if self.reached else _TELL_AGAIN)

    def start(self, task: asyncio.Future[Any] | None, now: float) -> None:
        """``task`` is True when it got through; None: there is nothing to send."""
        self.task, self.at, self.reached = task, now, task is None
        if task is not None:
            task.add_done_callback(self._over, context=contextvars.Context())

    def _over(self, task: asyncio.Future[Any]) -> None:
        if self.task is task:
            self.task = None
            if not task.cancelled() and task.exception() is None and task.result() is True:
                self.reached = True


class CaptchaState:
    """One account's view of a pending captcha, for ``/health``. :data:`CAPTCHA` is the default account's.

    Refcounted: several requests can wait on the same captcha; ``count`` grows
    only when the first one starts waiting, and the state clears when the last ends.
    ``handed_to_human`` counts the captchas left to a person. ``tab`` counts captchas by how the Qwen tab was when
    they appeared; :meth:`block` starts a hard block, which :attr:`blocked` reports until it ends.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._waiters = 0
        self._seen = 0  # another sighting invalidates a deadline check in progress
        self._since: float | None = None
        self._timeout = 0.0
        self.count = 0
        self.last_outcome: str | None = None
        self.handed_to_human = 0
        self._handed = False
        self.tab = {"hidden": 0, "visible": 0, "unknown": 0}
        self.last_tab: dict[str, Any] | None = None
        self.blocks = 0
        self._block: dict[str, Any] | None = None
        self._block_page: CDPPage | None = None
        self._alert: asyncio.Future | None = None
        self._keeper: asyncio.Future[str] | None = None
        self._kept_on: CDPPage | None = None
        self._calls: asyncio.Event | None = None  # the keeper is to wake up
        self._attending = 0          # requests that wait for the person, as long as each of them may
        self._window, self._phone = _Way(), _Way()
        self._reloaded: tuple[CDPPage, float, float] | None = None  # the page, the load it had, until when it counts

    def begin(self, timeout: float = 180) -> None:
        if self._waiters == 0:
            self._since = self._clock()
            self._timeout = timeout
            self.count += 1
            self._handed = False
        self._seen += 1
        self._waiters += 1

    def end(self, outcome: str) -> None:
        self.last_outcome = outcome
        if self._waiters == 0:
            return
        self._waiters -= 1
        if self._waiters == 0:
            self._since = None
            self._timeout = 0.0

    def hand_to_human(self) -> bool:
        """True only for the first manual handoff among all current waiters."""
        if self._handed:
            return False
        self._handed = True
        self.handed_to_human += 1
        return True

    @property
    def told(self) -> tuple[Any, str] | None:
        """The captcha the person was told of, until it is seen :meth:`gone`."""
        return self._window.which or self._phone.which

    def gone(self) -> None:
        """The captcha is no longer on the page: the next one is a new one."""
        self._window, self._phone = _Way(), _Way()

    def reloading(self, page: CDPPage, load: float) -> None:
        """The person reloads ``page`` from the captcha view. ``load``: its ``performance.timeOrigin`` until then."""
        self._seen += 1
        self._reloaded = page, load, time.monotonic() + _RELOAD_SECONDS

    def reloaded(self, page: CDPPage) -> float | None:
        """The load that ``page`` had before such a reload, until a captcha is seen on the next one."""
        if self._reloaded is None or self._reloaded[0] is not page or time.monotonic() > self._reloaded[2]:
            return None
        return self._reloaded[1]

    def came_back(self) -> None:
        self._reloaded = None

    @property
    def since(self) -> float | None:
        return self._since

    def remaining(self) -> float:
        """Seconds until the pending captcha has waited for a person as long as any request does."""
        return self._timeout - (self._clock() - self._since) if self._since is not None else 0.0

    def moves(self, seconds: float | None = None) -> bool:
        """The pending captcha is as old as ``QWEN_PROXY_ROTATE_CAPTCHA_WAIT`` or, for another computer, ``seconds``: what another
        account can take goes there."""
        whole = get_settings().rotate_captcha_wait if seconds is None else seconds
        return self._since is not None and self._clock() - self._since >= whole

    def keep(self, page: CDPPage, kind: CaptchaKind, on_block: Callable[[], None] | None = None) -> None:
        """Keep the captcha pending until it is gone, whatever becomes of the requests."""
        if self.kept:
            return
        self._dismiss()  # its tab is gone, and it would end soon
        self.begin(self._timeout)
        self._kept_on, self._calls = page, asyncio.Event()
        keeper = self._keeper = contextvars.Context().run(asyncio.ensure_future, _keep(page, kind, self, on_block))

        def over(task: asyncio.Future[str]) -> None:
            if self._keeper is keeper:
                self._keeper = None
                self.end("cancelled" if task.cancelled() else "error" if task.exception() else task.result())

        keeper.add_done_callback(over)

    def forget(self) -> None:
        """The browser is closed: nobody can solve the captcha any more."""
        self.gone()
        self._dismiss()

    def _dismiss(self) -> None:
        keeper, self._keeper = self._keeper, None
        if keeper is not None:
            self.end("cancelled")
            with contextlib.suppress(RuntimeError):  # its loop is closed (tests)
                keeper.cancel()

    @property
    def kept(self) -> bool:
        """A keeper sounds and tells the person again, for everybody who waits."""
        return self._keeper is not None and not getattr(self._kept_on, "closed", False)

    @property
    def left_over(self) -> bool:
        """The captcha is only kept (:meth:`keep`): its time is over and nobody waits for it."""
        return self.kept and not self._attending and self.remaining() <= 0

    def attend(self) -> None:
        """A request waits for the person from now on, until :meth:`leave`: the keeper of a :attr:`left_over` captcha sounds
        again."""
        if self.left_over and self._calls is not None:
            self._calls.set()
        self._attending += 1

    def leave(self) -> None:
        self._attending -= 1

    async def until_solved(self, until: float) -> bool:
        """Wait for the person with everybody else, for a turn that another account can take: whether the pending captcha went
        before ``until`` (monotonic), before :meth:`remaining` was over and before it :meth:`moves` such turns."""
        seconds = getattr(LEAVES.get(), "seconds", None)
        until = min(until, time.monotonic() + waits.move_after(seconds))
        while self.pending and not self.blocked:
            if self.remaining() <= 0 or self.moves(seconds) or time.monotonic() >= until:
                return await self._just_solved()
            await asyncio.sleep(_POLL)
        return not self.blocked

    async def _just_solved(self) -> bool:
        """The turn may come back before the keeper looks. One look during a redraw is not enough, even for this turn alone."""
        keeper, page = self._keeper, self._kept_on
        if keeper is None or page is None or keeper.done() or not self.pending:
            return False
        seen, blocks, count = self._seen, self.blocks, self.count

        def current() -> bool:
            if (self._kept_on is not page or getattr(page, "closed", False) or _state(page) is not self
                    or self._seen != seen or self.count != count or self.blocks != blocks or self.blocked
                    or self.reloaded(page) is not None):
                return False
            if not keeper.done():
                return self._keeper is keeper and self.pending
            # The same keeper may have confirmed it and retired between the two reads.
            return self._keeper in (None, keeper) and not keeper.cancelled() and keeper.result() == "solved"

        async def clear() -> bool:
            # Only an explicit absence counts, not a loading page or an unrecognised answer.
            return await page.evaluate(_VISIBLE_JS, await_promise=False, timeout=_LOOK_TIMEOUT, gesture=False) is None

        with contextlib.suppress(Exception):  # unreadable or timed out: leave it to the person
            async with asyncio.timeout(_LOOK_TIMEOUT):
                if current() and await clear() and current():
                    await asyncio.sleep(_POLL)
                    return current() and await clear() and current()
        return False

    def note_tab(self, tab: dict[str, Any] | None) -> None:
        hidden = tab_state.is_hidden(tab)
        self.tab["unknown" if hidden is None else "hidden" if hidden else "visible"] += 1
        self.last_tab = tab

    def block(self, seconds: float, code: str, detail: str | None = None, *, page: CDPPage | None = None) -> bool:
        """Start a hard block of ``seconds``; False when one is already in force (it is not lengthened)."""
        if self.blocked:
            return False
        now = self._clock()
        self._block = {"since": now, "until": now + seconds, "code": code, "detail": detail}
        self._block_page = page
        self.blocks += 1
        self.gone()
        return True

    def block_started_on(self, page: CDPPage) -> float | None:
        """Start time only for the attachment that actually saw this block, not another waiter."""
        if self._block_page is page and self._block is not None and self.blocked:
            return self._block["since"]
        return None

    def unblock(self) -> None:
        self._block = None
        self._block_page = None
        alert, self._alert = self._alert, None
        if alert is not None:
            alert.cancel()

    @property
    def blocked(self) -> bool:
        return self._block is not None and self._clock() < self._block["until"]

    def block_remaining(self) -> float:
        return max(0.0, self._block["until"] - self._clock()) if self.blocked and self._block else 0.0

    @property
    def pending(self) -> bool:
        return self._waiters > 0

    def snapshot(self) -> CaptchaSnapshot:
        waited = max(0.0, self._clock() - self._since) if self._since is not None else 0.0
        return CaptchaSnapshot(
            pending=self.pending,
            since=self._since,
            waited=round(waited, 1),
            remaining=round(max(0.0, self._timeout - waited), 1) if self.pending else 0.0,
            count=self.count,
            last_outcome=self.last_outcome,
            state="blocked" if self.blocked else "waiting" if self.pending else "none",
            blocked={**self._block, "remaining": round(self.block_remaining(), 1)} if self.blocked and self._block else None,
            blocks=self.blocks,
            tab=dict(self.tab),
            last_tab=self.last_tab,
            handed_to_human=self.handed_to_human,
        )


CAPTCHA = CaptchaState()


def _account(page: CDPPage) -> str:
    account = getattr(page, "account", None)
    return "default" if account is None else account.id


def _state(page: CDPPage) -> CaptchaState:
    """The captcha state of the account whose tab ``page`` is."""
    account = getattr(page, "account", None)
    return CAPTCHA if account is None else account.captcha


def _chrome(page: CDPPage) -> str:
    """For an error text. Only a caller that may use the added accounts ever waits in the tab of one."""
    account = getattr(page, "account", None)
    return "Chrome" if account is None else f"the Chrome of account {account.label}"


async def visible_captcha(page: CDPPage) -> CaptchaKind | None:
    """Which captcha the page shows right now, if any."""
    kind = await page.evaluate(_VISIBLE_JS, await_promise=False, timeout=10)
    return kind if kind in _KINDS else None


async def _ended(page: CDPPage) -> str | None:
    """How the captcha on the page ended, ``solved`` or ``reloaded``; None while it is there. After a reload from the captcha view
    a page that cannot be read yet ends nothing."""
    captcha = _state(page)
    before = captcha.reloaded(page)
    if before is None:
        kind = await page.evaluate(_VISIBLE_JS, await_promise=False, timeout=10)
        if kind is None:
            return "solved"
        captcha._seen += 1
        return None
    try:
        seen = await page.evaluate(_RELOADED_JS, await_promise=False, timeout=10)
    except QwenError:
        if page.closed:
            raise
        return None
    if seen["kind"] is not None and seen["kind"] not in _KINDS:
        return None
    if seen["load"] == before:
        return None if seen["kind"] in _KINDS else "solved"
    if seen["kind"] in _KINDS:
        captcha.came_back()
        return None
    return "reloaded"


async def look_again(page: CDPPage) -> None:
    """Before a request goes out: nobody looks at a captcha that clients gave up on, so see whether it was solved since."""
    captcha = _state(page)
    told = captcha.told
    if told is None or (captcha.pending and not captcha.left_over):
        return
    with contextlib.suppress(Exception):  # a read only; the request goes on
        if await visible_captcha(page) is None and captcha.told is told:
            captcha.gone()


_raises: set[asyncio.Future[None]] = set()


async def _raise(page: CDPPage) -> None:
    from . import notify

    with contextlib.suppress(Exception):
        await asyncio.wait_for(notify.focus_chrome(page), _FOCUS_TIMEOUT)


def _tell(page: CDPPage, kind: CaptchaKind, captcha: CaptchaState, *, came: bool = False) -> None:
    """Bring the window forward and alert the phone, each when it is due (:meth:`_Way.due`), in tasks of their own: a client that
    leaves at once must not cut them off. ``came``: for a request that just began to wait."""
    from . import notify, phone_alert

    which = (getattr(page, "target_id", page), kind)  # a lost connection to the same tab changes nothing
    late, now = captcha.remaining() <= 0, captcha._clock()
    window, phone = captcha._window, captcha._phone
    if notify.focus_enabled():
        if window.due(which, late, now, came) or (came and window.task is None and FRONT.covered(page)):
            window.which, window.late = which, late
            task = contextvars.Context().run(asyncio.ensure_future, _raise(page))
            _raises.add(task)
            task.add_done_callback(_raises.discard)
            window.start(task, now)
        elif came:
            FRONT.claim(page)  # its window is there already, and keeps its place
    if kind != "block" and not captcha.blocked and phone.due(which, late, now, came):
        phone.which, phone.late = which, late
        phone.start(phone_alert.schedule(get_settings(), getattr(page, "account", None)), now)


async def _alert_loop() -> None:
    from . import notify

    while True:
        if notify.sound_enabled():
            notify.beep()
        await asyncio.sleep(_BEEP_EVERY)


def block_error(state: CaptchaState | None = None) -> QwenBlocked | None:
    """The error every request of an account gets while its hard block is in force; None when there is none.
    ``state`` defaults to the default account's."""
    state = state or CAPTCHA
    if not state.blocked or state._block is None:
        return None
    remaining = state.block_remaining()
    code = state._block["code"]
    what = "its block page" if code == "waf_nc_block" else f"verdict {code}"
    return QwenBlocked(f"Qwen is blocking requests from this browser for now (a hard block on its captcha, {what}); "
                       f"retry later, in about {math.ceil(remaining)} s", retry_after=remaining,
                       retry_at=state._block["until"], clock=state._clock)


def clear_block(why: str, state: CaptchaState | None = None) -> None:
    """End a hard block early (the Qwen tab was reloaded)."""
    state = state or CAPTCHA
    if state.blocked:
        log.info("captcha hard block cleared: %s; sending to Qwen again", why)
    state.unblock()


async def _block_alert(page: CDPPage) -> None:
    """While a hard block lasts: the browser to the front once, and the beep every ``_BEEP_EVERY`` s."""
    from . import notify

    if notify.focus_enabled():
        with contextlib.suppress(Exception):
            await asyncio.wait_for(notify.focus_chrome(page), _FOCUS_TIMEOUT)
    state = _state(page)
    while state.blocked:
        if notify.sound_enabled():
            notify.beep()
        await asyncio.sleep(_BEEP_EVERY)


async def _probe(page: CDPPage) -> dict[str, Any]:
    """What the slider shows; a read only."""
    value = await page.evaluate(_NC_JS, await_promise=False, timeout=10)
    return value if isinstance(value, dict) else {"state": "none"}


async def _hard_block(page: CDPPage, kind: CaptchaKind) -> bool:
    """True when a hard block is in force, or the captcha on the page is one (which starts it)."""
    captcha = _state(page)
    if captcha.blocked:
        return True
    seconds = block_seconds()
    if not seconds or kind == "puzzle":
        return False
    detail = None
    if kind == "slider":
        try:
            state = await _probe(page)
        except Exception:  # a read only; the wait goes on
            return False
        if state.get("state") != "blocked":
            return False
        code, detail = "300", str(state.get("code") or "") or None
    else:
        code = "waf_nc_block"
    if captcha.block(seconds, code, detail, page=page):
        log.warning("captcha: Qwen hard-blocked it (%s%s); every request gets 503 at once for %d s, or until the "
                    "Qwen tab is reloaded", "its block page" if code == "waf_nc_block" else "verdict 300/69634",
                    f", error:{detail}" if detail else "", seconds)
        captcha._alert = asyncio.ensure_future(_block_alert(page))
        BREAKER.note(_account(page))
    return True


async def _note_tab(page: CDPPage, kind: CaptchaKind) -> None:
    tab = await tab_state.read(page)
    _state(page).note_tab(tab)
    log.info("captcha (%s) appeared: %s", kind, tab_state.describe(tab))


def _kept() -> bool:
    settings = get_settings()
    return bool(getattr(settings, "rotate", False)) and str(getattr(settings, "rotate_captcha", "never")).lower() != "never"


async def _keep(page: CDPPage, kind: CaptchaKind, captcha: CaptchaState, on_block: Callable[[], None] | None) -> str:
    """How the captcha ended. The sound goes on, and the person is told again when it is due, until the captcha's time is over and
    nobody waits any more."""
    calls, late = captcha._calls, False
    assert calls is not None
    alerts: asyncio.Task | None = None
    checked = time.monotonic()
    try:
        while True:
            try:
                if (ended := await _ended(page)) is not None:
                    if ended == "solved":
                        BREAKER.solved(_account(page))
                    captcha.gone()
                    return ended
                blocked = captcha.blocked
                if not blocked and time.monotonic() - checked >= _BLOCK_CHECK:
                    checked = time.monotonic()
                    blocked = await _hard_block(page, kind)
                if blocked:
                    if on_block is not None:
                        on_block()
                    return "blocked"
            except QwenError:
                if page.closed:
                    return "error"
            calls.clear()
            if captcha.left_over:
                if alerts is not None:
                    alerts.cancel()
                    alerts = None
            else:
                _tell(page, kind, captcha)
                if alerts is None:
                    alerts = asyncio.ensure_future(_alert_loop())
            if not late and captcha.remaining() <= 0:
                late = True
                log.warning("the captcha in the Chrome of account %s was not solved in time%s", _account(page), "" if BREAKER.open
                            else ": until it is, turns that another account can take go there at once")
            if alerts is not None:
                await asyncio.sleep(_POLL)
            else:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(calls.wait(), _KEEP_POLL)
    finally:
        if alerts is not None:
            alerts.cancel()


async def wait_for_human(page: CDPPage, *, appear_timeout: float = 5, timeout: float = 180, taken: bool | None = None,
                         on_block: Callable[[], None] | None = None) -> None:
    """Wait until a person in Chrome solved the captcha.

    Raises CaptchaRequired when none appears or time runs out, QwenBlocked at once during a hard block, and CaptchaRequired
    when the turn leaves it to another account (:data:`LEAVES`). ``taken``: this request posted the turn, and whether Qwen
    may have it (None: it did not post it). Such a turn stays. ``on_block``: for a block that comes later.
    """
    from . import timing

    captcha = _state(page)
    blocked = block_error(captcha)
    if blocked is not None:
        raise blocked
    started = timing.clock()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + appear_timeout
    kind = await visible_captcha(page)
    while kind is None:
        if loop.time() >= deadline:
            raise _NoCaptchaAppeared("the WAF challenged the request but no captcha appeared in Chrome")
        await asyncio.sleep(_POLL)
        kind = await visible_captcha(page)

    first = not captcha.pending
    captcha.begin(timeout)
    outcome = "error"
    attends = False
    alerts: asyncio.Task | None = None
    try:
        if first:  # read before anything here brings the window forward
            await _note_tab(page, kind)
        deadline = loop.time() + timeout
        if await _hard_block(page, kind):
            raise _blocked(captcha)
        handed = captcha.hand_to_human()
        if handed:
            BREAKER.note(_account(page), "captcha")
        leaves = LEAVES.get()
        seconds = getattr(leaves, "seconds", None)
        if seconds is None and not _kept():
            leaves = None
        how = leaves(taken is not None) if leaves is not None and not taken else None
        if leaves is not None:
            captcha.keep(page, kind, on_block)
            stays = min(deadline, loop.time() + waits.person_left(moves=False))
            deadline = min(deadline, loop.time() + waits.person_left(moves=how is not None))
            leave_at = loop.time() + waits.move_after(seconds)
        if how is None:  # the person is all it has
            captcha.attend()
            attends = True
        if handed or how is None:
            _tell(page, kind, captcha, came=True)
        if how == "now":
            outcome = "left"
            raise CaptchaRequired(f"a {kind} captcha waits for you in {_chrome(page)}")
        if not captcha.kept:
            if captcha._window.task is not None:
                await asyncio.wait({captcha._window.task})  # the window first, then the sound
            alerts = asyncio.ensure_future(_alert_loop())
        checked = loop.time()
        while (ended := await _ended(page)) is None:
            if captcha.blocked:  # another waiter saw it
                raise _blocked(captcha)
            if loop.time() - checked >= _BLOCK_CHECK:  # a person's drag can end in a block too
                checked = loop.time()
                if await _hard_block(page, kind):
                    raise _blocked(captcha)
            if loop.time() >= deadline or (how == "wait" and captcha.remaining() <= 0):
                outcome = "timeout"
                raise CaptchaRequired(f"a {kind} captcha is waiting in {_chrome(page)} and was not solved within {timeout:g} s")
            if how == "wait" and (captcha.moves(seconds) or loop.time() >= leave_at):
                how = leaves(taken is not None)
                if how is not None:
                    outcome = "left"
                    raise CaptchaRequired(f"a {kind} captcha is waiting in {_chrome(page)}, and the turn does not wait longer for it")
                # Whoever could take the turn is gone since: the person has their whole time.
                deadline, attends = stays, True
                captcha.attend()
                _tell(page, kind, captcha, came=True)
            if not captcha.kept:
                _tell(page, kind, captcha)
            await asyncio.sleep(_POLL)
        outcome = ended
        captcha.gone()
        if ended == "solved":
            BREAKER.solved(_account(page))
    except QwenBlocked:
        outcome = "blocked"
        raise
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        if alerts is not None:
            alerts.cancel()
        if attends:
            captcha.leave()
        captcha.end(outcome)
        timing.note_captcha(started)  # from the challenge on; a challenge that never showed a captcha is not counted


def _blocked(state: CaptchaState) -> QwenBlocked:
    error = block_error(state)
    # The block can only have ended in between when its whole backoff passed; that still answers like a block.
    return error if error is not None else QwenBlocked("Qwen blocked its captcha; retry later", retry_after=1)
