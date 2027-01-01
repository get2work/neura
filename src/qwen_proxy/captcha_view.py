"""The captcha of an account's Chrome, live on another device of its owner, who solves it there (``QWEN_PROXY_CAPTCHA_VIEW``).

Public API: VIEW, CaptchaView, Session, Look, Box, look, capture, kind_of.

A person solves it. Each event of their finger or mouse becomes one DevTools mouse event at the same place of the captcha and with
the same time since the press, sent when it arrives. Nothing here makes, smooths, fills in, delays, keeps or repeats one. The one
event of our own is the release where the pointer was last, when the connection or the captcha goes while it is down. Only the box
of the captcha is ever captured, and neither a position nor a picture is written anywhere.

One session in all, for one account. The simulated activity of ``QWEN_PROXY_ACTIVITY`` rests meanwhile (``BrowserTransport.viewed``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import captcha
from .errors import ConnectionLost, TransportError, UpstreamTimeout
from .settings import get_settings

if TYPE_CHECKING:
    from .browser import BrowserTransport
    from .cdp import CDPPage

__all__ = ["VIEW", "CaptchaView", "Session", "Look", "Box", "look", "capture", "kind_of"]

log = logging.getLogger(__name__)

# In seconds; tests shorten them.
IDLE = 120.0             # without an event of the person
WHOLE = 600.0
_SILENT = 2.0            # nothing at all from a page whose pointer is down: it is let go of
_GONE = 4.0              # and from any page, which pings once a second: it makes room for the next
_PICTURE_EVERY = 0.125
_PAUSE = 0.02
_WATCH_EVERY = 0.1
_PRESS_LOOK = 1.0        # for the look right before a press
_SETTLE = 0.5            # a captcha away for less than this was not solved: a puzzle hides while it gets its next picture
_UNCLEAR = 1.0           # with one that cannot be shown: it may still be fading in or loading its frame
_PATIENCE = 5.0          # with a page that cannot be read or captured
_RELOAD_WAIT = 20.0      # for a captcha to come after a reload
_LAST_WORDS = 2.0
_CDP_TIMEOUT = 5.0
_MAX_A_SECOND = 3000     # a fast mouse sends 1000 events, and a stalled network delivers them at once
_MAX_WAITING = 64        # messages for a page that does not read them; it gets one answer a second

_MOUSE = {"down": "mousePressed", "move": "mouseMoved", "up": "mouseReleased"}

# What the log may name when a captcha cannot be shown.
_KNOWN = {
    "baxia-dialog": ".baxia-dialog", "baxia-dialog-content": "#baxia-dialog-content", "baxia-nc-container": "#baxia-nc-container",
    "aliyunCaptcha-window": '[id^="aliyunCaptcha-window"]', "aliyunCaptcha-img": "#aliyunCaptcha-img",
    "aliyunCaptcha-img-box": "#aliyunCaptcha-img-box", "aliyunCaptcha-sliding-body": "#aliyunCaptcha-sliding-body",
    "aliyunCaptcha-sliding-slider": "#aliyunCaptcha-sliding-slider", "aliyunCaptcha-mask": "#aliyunCaptcha-mask"}
# And every word of the script: it runs in the page's own world, which could make it say anything.
_WORDS = ("hidden", "other origin", "fading", "effect", "background picture", "no part in the window", "transparent", "fills the window",
          "too many parts", "not filled", "picture outside", "covered", "script failed", "filled")

# The box is a part of the window that the captcha's own opaque surfaces fill without a gap and nothing else lies on: a frame or a
# wrapper may be larger than what it shows, and the chat would be seen through the rest. No such part: no box. A thing of the page
# that lies on it and takes no clicks, or is smaller than 30 by 10 pixels, may go unnoticed. ``why``: a fixed word and measurements, never what the page says.
_FIND_JS = r"""(look, kind) => {
  const no = (word, more) => { look.why = {word, ...more}; };
  const css = (el) => el.ownerDocument.defaultView.getComputedStyle(el);
  const seen = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && css(el).visibility === 'visible';
  };
  const ALIYUN = '[id^="aliyunCaptcha"]';
  let frame = null, scope, belongs, inside, img = null;
  if (kind === 'slider') {
    const el = ['baxia-dialog-content', 'baxia-nc-container'].map((id) => document.getElementById(id)).find((e) => e && seen(e));
    if (!el) return no('hidden');
    const dialog = el.closest('.baxia-dialog') || el;
    belongs = (e) => dialog.contains(e);
    scope = [dialog, ...dialog.querySelectorAll('*')];
    inside = [el];
    if (el.tagName === 'IFRAME') {
      // One of another origin cannot be read, and after a capture Chrome puts the mouse beside its place in there.
      if (!el.contentDocument) return no('other origin');
      look.mark = el.src + ' ' + el.contentWindow.performance.timeOrigin;
      inside = [el.contentDocument.documentElement];
      scope.push(...el.contentDocument.querySelectorAll('*'));
      frame = el;
    }
  } else {
    img = document.getElementById('aliyunCaptcha-img');
    const src = String(img.currentSrc || img.src || '');
    look.mark = src.length + ' ' + src.slice(-64);
    const own = img.closest('[id^="aliyunCaptcha-window"]');
    belongs = (e) => e.closest(ALIYUN);
    inside = own && seen(own) ? [own] : [...document.querySelectorAll(ALIYUN)].filter(seen);
    scope = [...new Set(inside.flatMap((e) => [e, ...e.querySelectorAll('*')]))];
  }
  const text = (e) => e.tagName !== 'INPUT' || ['text', 'search', 'tel', 'url', 'email', 'password', 'number'].includes(e.type);
  look.field = inside.some((root) => [...root.querySelectorAll('input, textarea, [contenteditable=""], [contenteditable="true"]')]
    .some((e) => text(e) && seen(e)));

  // Areas are [left, top, right, bottom] in the window, also of what is in the frame.
  const whole = [0, 0, document.documentElement.clientWidth, document.documentElement.clientHeight];
  const cut = (a, b) => [Math.max(a[0], b[0]), Math.max(a[1], b[1]), Math.min(a[2], b[2]), Math.min(a[3], b[3])];
  const size = (a) => Math.max(0, a[2] - a[0]) * Math.max(0, a[3] - a[1]);
  const covers = (a) => a[0] <= 2 && a[1] <= 2 && a[2] >= whole[2] - 2 && a[3] >= whole[3] - 2;  // zoomed, it is a part of a pixel less
  let hole = null, paper = false;
  const area = (el) => {
    const r = el.getBoundingClientRect();
    if (el.ownerDocument === document) return [r.left, r.top, r.right, r.bottom];
    return [hole[0] + r.left * hole[4], hole[1] + r.top * hole[5], hole[0] + r.right * hole[4], hole[1] + r.bottom * hole[5]];
  };
  // Behind a round corner is the page: each side goes in by 0.3 of its corners' radii, a little more than 1 - 1 / sqrt(2).
  const round = (el, a) => {
    const s = css(el), b = area(el), sides = [a[2] - a[0], a[3] - a[1]];
    const drawn = [(b[2] - b[0]) / (el.offsetWidth || 1), (b[3] - b[1]) / (el.offsetHeight || 1)];
    const radii = ['TopLeft', 'TopRight', 'BottomRight', 'BottomLeft'].map((c) => {
      const given = s[`border${c}Radius`].split(' ');
      return [0, 1].map((n) => { const v = given[n] || given[0]; return parseFloat(v) * (v.endsWith('%') ? sides[n] / 100 : drawn[n]); });
    });
    const fit = Math.min(1, ...[[0, 1, 0], [3, 2, 0], [0, 3, 1], [1, 2, 1]].map(([i, j, n]) => sides[n] / (radii[i][n] + radii[j][n])));
    const off = (n, i, j) => Math.max(radii[i][n], radii[j][n]) * fit * 0.3;
    return [a[0] + off(0, 0, 3), a[1] + off(1, 0, 1), a[2] - off(0, 1, 2), a[3] - off(1, 2, 3)];
  };
  // Without its border, which is whole pixels of the screen; the client sizes are rounded to those of the page.
  const inner = (el) => {
    const a = area(el), s = css(el), x = (a[2] - a[0]) / (el.offsetWidth || 1), y = (a[3] - a[1]) / (el.offsetHeight || 1);
    const line = (side) => parseFloat(s[`border${side}Width`]);
    return [a[0] + Math.max(el.clientLeft, line('Left')) * x, a[1] + Math.max(el.clientTop, line('Top')) * y,
      Math.min(a[0] + (el.clientLeft + el.clientWidth) * x, a[2] - line('Right') * x),
      Math.min(a[1] + (el.clientTop + el.clientHeight) * y, a[3] - line('Bottom') * y)];
  };
  const coloured = (s) => s.backgroundColor.startsWith('rgb(');  // with any transparency it is rgba()
  if (frame) {
    const a = area(frame), s = css(frame), x = (a[2] - a[0]) / frame.offsetWidth, y = (a[3] - a[1]) / frame.offsetHeight;
    const edge = (side) => parseFloat(s[`border${side}Width`]) + parseFloat(s[`padding${side}`]);
    const left = a[0] + edge('Left') * x, top = a[1] + edge('Top') * y;
    hole = [left, top, Math.min(left + frame.contentWindow.innerWidth * x, a[2] - edge('Right') * x),
      Math.min(top + frame.contentWindow.innerHeight * y, a[3] - edge('Bottom') * y), x, y];
    const html = css(frame.contentDocument.documentElement), body = frame.contentDocument.body;
    paper = solid(html) && (coloured(html) || html.backgroundColor === 'rgba(0, 0, 0, 0)' && html.backgroundImage === 'none' && body && coloured(css(body)));
  }
  function solid(s) {
    return s.opacity === '1' && s.clipPath === 'none' && (s.maskImage || s.webkitMaskImage || 'none') === 'none' && s.mixBlendMode === 'normal'
      && s.clip === 'auto' && (s.contentVisibility || 'visible') === 'visible' && !/opacity|blur|url/.test(s.filter) && (s.rotate || 'none') === 'none' && /^(none|matrix\([^,]+, 0, 0, .*\))$/.test(s.transform);
  }
  // Whether an element holds (and so may cut) what is fixed or absolute in it: what Chrome does, not every value that could matter.
  const HOLDING = ['transform', 'translate', 'rotate', 'scale', 'perspective', 'filter', 'backdrop-filter', 'offset-path'];
  const holds = (s, position) => HOLDING.some((name) => (s.getPropertyValue(name) || 'none') !== 'none')
    || s.transformStyle === 'preserve-3d' || /layout|paint|content|strict/.test(s.contain)
    || s.willChange.split(', ').some((name) => name === 'position' ? position === 'absolute'
      : [...HOLDING, 'offset', 'transform-style', 'contain'].includes(name.replace('-webkit-', '')));
  const up = (el) => el.parentElement || (frame && el.ownerDocument !== document ? frame : null);
  const fails = new Map();
  // The part of the window that an opaque element fills, after what its ancestors cut off; null when something shows through it.
  const filled = (el) => {
    const not = (word) => { fails.set(el, word); return null; };
    const dim = () => not(s.opacity === '1' ? 'effect' : 'fading');
    let s = css(el);
    if (el !== frame && ['inline', 'contents'].includes(s.display) || !seen(el)) return null;
    // A frame's own border may be half transparent, and so may one outside the background.
    const ground = coloured(s) && {'border-box': area, 'padding-box': inner}[s.backgroundClip] || el === frame && paper && (() => hole);
    if (!ground) return not(s.backgroundImage === 'none' ? 'transparent' : 'background picture');
    if (!solid(s)) return dim();
    let a = cut(round(el, ground(el)), whole), position = s.position;
    for (let e = up(el); e; e = up(e)) {
      s = css(e);
      if (!solid(s)) return dim();
      if (e === frame) {
        a = cut(a, round(e, hole));
        position = s.position;
        continue;
      }
      if ((position === 'fixed' || position === 'absolute' && s.position === 'static') && !holds(s, position)) continue;
      const html = e.ownerDocument.documentElement;
      const window_ = e === html || e === e.ownerDocument.body && css(html).overflow === 'visible';  // that cuts at the window
      if (!window_ && s.overflow !== 'visible' || /paint|content|strict/.test(s.contain)) a = cut(a, round(e, inner(e)));
      position = s.position;
    }
    return size(a) > 0 ? a : not('no part in the window');
  };

  const fills = new Map();
  for (const e of scope) {
    const a = filled(e);
    if (a) fills.set(e, a);
  }
  // The handle and the like lie in a larger surface and move: they do not make the box.
  const mains = [];
  for (const [e, a] of [...fills].filter(([, a]) => !covers(a)).sort((p, q) => size(q[1]) - size(p[1]))) {
    if (!mains.some((m) => size(cut(a, m[1])) > size(a) / 2)) mains.push([e, a]);
  }
  const counts = {filled: fills.size};
  for (const word of fails.values()) counts[word] = (counts[word] || 0) + 1;
  const found = {parts: mains.slice(0, 6).map(([, a]) => a), counts};
  const cause = (els) => ['fading', 'effect', 'background picture', 'no part in the window', 'transparent']
    .find((word) => els.some((e) => fails.get(e) === word));
  // An icon is often a picture or faded: only what is large says why.
  if (!mains.length) return no(cause([...fails.keys()].filter((e) => size(area(e)) >= 1e4)) || 'fills the window', found);
  if (mains.length > 12) return no('too many parts', found);
  const backs = new Map(mains);
  for (const [main] of mains) for (let e = up(main); e; e = up(e)) if (fills.has(e)) backs.set(e, fills.get(e));
  const gapless = (box) => {
    const [xs, ys] = [0, 1].map((n) => [box[n], box[n + 2], ...[...backs.values()].flatMap((a) => [a[n], a[n + 2]])]
      .filter((v) => v >= box[n] && v <= box[n + 2]).sort((p, q) => p - q));
    for (let i = 1; i < xs.length; i++) for (let j = 1; j < ys.length; j++) {
      if (xs[i] - xs[i - 1] < 0.1 || ys[j] - ys[j - 1] < 0.1) continue;
      const x = (xs[i] + xs[i - 1]) / 2, y = (ys[j] + ys[j - 1]) / 2;
      if (![...backs.values()].some((a) => a[0] <= x && x <= a[2] && a[1] <= y && y <= a[3])) return false;
    }
    return true;
  };
  let box = [0, 1].map((n) => Math.min(...mains.map(([, a]) => a[n]))).concat([2, 3].map((n) => Math.max(...mains.map(([, a]) => a[n]))));
  if (!gapless(box)) {
    // One part a little smaller than the rest: the largest box without the gap that this leaves at the edge.
    const edges = box.map((v, n) => [...new Set([v, ...[...backs.values()].map((a) => a[n])])]
      .filter((w) => n < 2 ? w >= v && w <= v + 16 : w <= v && w >= v - 16).sort((p, q) => n < 2 ? p - q : q - p).slice(0, 5));
    const less = edges[0].flatMap((l) => edges[1].flatMap((t) => edges[2].flatMap((r) => edges[3].map((b) => [l, t, r, b]))))
      .sort((p, q) => size(q) - size(p)).find((b) => size(b) > 0 && gapless(b));
    if (!less) return no('not filled', {...found, box});
    box = less;
  }
  if (img && size(cut(area(img), box)) < size(area(img)) / 2) {
    const around = [];
    for (let e = img.parentElement; e; e = e.parentElement) around.push(e);
    return no(cause(around) || 'picture outside', {...found, box});
  }
  // On an opaque page of its own the captcha's text around the slider belongs to it.
  for (let e = up(mains[0][0]); e && scope.includes(e); e = up(e)) {
    const a = cut(area(e), whole);
    if (!covers(a) && size(cut(a, box)) >= size(box) && gapless(a)) box = a;
  }
  // The frame may cut off what is in it in a way that is not known here.
  const drawn = (x, y) => {
    if (fills.has(frame)) return true;
    const at = [(x - hole[0]) / hole[4], (y - hole[1]) / hole[5]], page = frame.contentDocument;
    return fills.has(page.elementFromPoint(...at)) || page.elementsFromPoint(...at).some((e) => fills.has(e));
  };
  // Each row begins 10 pixels beside the last: what is 10 pixels thin and 30 long is hit, and a look stays as short as it can.
  const columns = Math.ceil((box[2] - box[0]) / 30), rows = Math.ceil((box[3] - box[1]) / 10);
  let points = 0, by = null;
  for (let j = 0; j < rows; j++) for (let i = (j % 3 + 0.5) / 3; i < columns; i++) {
    const at = [box[0] + (box[2] - box[0]) * i / columns, box[1] + (box[3] - box[1]) * (j + 0.5) / rows];
    const opaque = (e) => e === frame ? drawn(...at) : fills.has(e);
    if (opaque(document.elementFromPoint(...at))) continue;  // the whole stack takes ten times as long
    const stack = document.elementsFromPoint(...at), ground = stack.findIndex(opaque);
    const foreign = ground < 0 ? null : stack.slice(0, ground).find((e) => !belongs(e));
    if (ground < 0 || foreign) points++;
    if (foreign) by = by || foreign.tagName;
  }
  if (points) return no(by ? 'covered' : 'not filled', {...found, box, points, of: columns * rows, by});
  // Under a transform an edge may lie between two pixels of the screen, which then mix it with what is beside it.
  const shifted = (e) => e && (['transform', 'translate', 'scale'].some((name) => (css(e)[name] || 'none') !== 'none') || shifted(up(e)));
  const less = mains.some(([e]) => shifted(e)) ? 1 / devicePixelRatio : 0;
  look.box = [box[0] + less, box[1] + less, box[2] - less, box[3] - less];
}"""

# A read only, without a user gesture. ``mark`` tells one captcha from the next in the same box.
_LOOK_JS = """(() => {
  const kind = """ + captcha._VISIBLE_JS + """;
  const look = {kind, load: performance.timeOrigin, mark: '', box: null, field: false, why: null, ratio: devicePixelRatio, known: {},
    blocked: kind === 'slider' && """ + captcha._NC_JS + """.state === 'blocked'};
  if (!kind) return look;
  for (const [name, selector] of Object.entries(""" + json.dumps(_KNOWN) + """)) {
    const r = document.querySelector(selector)?.getBoundingClientRect();
    if (r) look.known[name] = [r.left, r.top, r.right, r.bottom];
  }
  if (kind !== 'slider' && kind !== 'puzzle') return look;
  try {
    (""" + _FIND_JS + """)(look, kind);
  } catch (e) {
    look.why = {word: 'script failed'};
  }
  return look;
})()"""


@dataclass(frozen=True)
class Box:
    """The part of a captcha that is in the window, in CSS pixels of the window, which mouse events are in. ``clip``: the same for a
    capture, which counts from the top of the page and in pixels that do not grow with the browser's zoom."""

    left: float
    top: float
    width: float
    height: float
    window: tuple[float, float]
    clip: tuple[float, float, float, float]


@dataclass(frozen=True)
class Look:
    """What the page shows. ``kind``: ``slider`` or ``puzzle``, with a box; ``blocked``; ``elsewhere``: one that cannot be solved
    from another device, ``why`` for the log; None: no captcha. ``load``: which load of the page this is."""

    kind: str | None
    load: float
    mark: str = ""
    box: Box | None = None
    why: str = field(default="", compare=False)

    @property
    def captcha(self) -> tuple[Any, ...]:
        """Which one it is and where. The page behind it may scroll."""
        box = self.box
        return self.kind, self.load, self.mark, box and (box.left, box.top, box.width, box.height)


async def look(page: CDPPage) -> Look:
    # CDPPage.evaluate grants a user gesture, and nobody made one.
    reply = await page.send("Runtime.evaluate", {"expression": _LOOK_JS, "returnByValue": True, "userGesture": False},
                            timeout=_CDP_TIMEOUT)
    seen = (reply.get("result") or {}).get("value")
    if "exceptionDetails" in reply or not isinstance(seen, dict):
        raise TransportError("the page could not be read")
    kind, load = seen["kind"], float(seen["load"])
    if seen["blocked"]:
        return Look("blocked", load)
    if kind is None:
        return Look(None, load)
    if kind not in captcha._KINDS:
        raise TransportError("the page could not be read")
    metrics = await page.send("Page.getLayoutMetrics", timeout=_CDP_TIMEOUT)
    box = _box(seen["box"], metrics, seen["ratio"]) if seen["box"] is not None and not seen["field"] else None
    if box is None:
        return Look("elsewhere", load, seen["mark"], why=_why(seen, metrics["cssVisualViewport"]))
    return Look(kind, load, seen["mark"], box)


def _why(seen: dict[str, Any], view: dict[str, Any]) -> str:
    """One line for the log: fixed words, places and sizes, and a tag name. Nothing else that is the page's."""
    def place(edges: list[float]) -> str:
        left, top, right, bottom = edges
        return "{:g},{:g} {:g}x{:g}".format(*(round(value, 1) for value in (left, top, right - left, bottom - top)))

    found = seen["why"] or {}
    zoom, pinch = float(view.get("zoom") or 1), float(view.get("scale", 1))
    word = ("block page" if seen["kind"] == "block" else "text field" if seen["field"] else
            (found["word"] if found["word"] in _WORDS else "unknown") if found.get("word") else
            "pinch zoom" if pinch != 1 else "no part in the window")
    said = [f"{word}; {seen['kind']}", f"window {view['clientWidth']:g}x{view['clientHeight']:g}, zoom {zoom:.3g}, "
            f"scale {seen['ratio'] / zoom:.3g}, pinch {pinch:.3g}"]
    said += [f"{name} {place(seen['known'][name])}" for name in _KNOWN if name in seen["known"]]
    if box := found.get("box") or seen["box"]:
        said.append(f"box {place(box)}")
    if parts := found.get("parts"):
        said.append("parts " + " + ".join(map(place, parts)))
    if counts := found.get("counts"):
        said.append("elements: " + ", ".join(f"{count:d} {name}" for name, count in counts.items() if name in _WORDS))
    if points := found.get("points"):
        tag = str(found.get("by") or "")
        said.append(f"{points:d} of {found['of']:d} points" + (f" under {tag}" if re.fullmatch("[A-Za-z0-9-]{1,30}", tag) else ""))
    return "; ".join(said)


def _box(edges: list[float], metrics: dict[str, Any], ratio: float) -> Box | None:
    view = metrics["cssVisualViewport"]
    zoom = float(view.get("zoom") or 1)
    if view.get("scale", 1) != 1:
        return None  # pinched larger: positions mean something else then
    width, height = float(view["clientWidth"]), float(view["clientHeight"])
    # Whole pixels of the screen inside the captcha: no edge of what is beside it gets into the picture.
    scale = round(ratio / zoom, 5)  # the page has its ratio as a 32-bit float
    drawn = zoom * scale
    left, top = (math.ceil(max(0.0, edge) * drawn - 1e-3) for edge in edges[:2])
    right, bottom = (math.floor(min(edge, whole) * drawn + 1e-3) for edge, whole in zip(edges[2:], (width, height), strict=True))
    if right <= left or bottom <= top:
        return None
    return Box(left / drawn, top / drawn, (right - left) / drawn, (bottom - top) / drawn, (width, height),
               (left / scale + view["pageX"] * zoom, top / scale + view["pageY"] * zoom, (right - left) / scale, (bottom - top) / scale))


async def capture(page: CDPPage, box: Box) -> bytes:
    """The box as a JPEG. Nothing else of the page leaves Chrome."""
    x, y, width, height = box.clip
    reply = await page.send("Page.captureScreenshot", {
        "format": "jpeg", "quality": 80, "clip": {"x": x, "y": y, "width": width, "height": height, "scale": 1},
        "captureBeyondViewport": False, "optimizeForSpeed": True}, timeout=_CDP_TIMEOUT)
    return base64.b64decode(reply["data"])


def _signs_in(transport: BrowserTransport) -> bool:
    return bool(transport.account.relogin.running or transport.account.signing_in)


async def kind_of(transport: BrowserTransport) -> str | None:
    """Which captcha the account's tab shows, if any: ``slider``, ``puzzle`` or ``elsewhere``. A tab that cannot be read shows none."""
    page = transport._page
    if not transport.attached or page is None:
        return None
    try:
        seen = await asyncio.wait_for(look(page), 2)
    except (TransportError, UpstreamTimeout, asyncio.TimeoutError, LookupError, TypeError, ValueError):
        return None
    why = None
    if seen.kind == "blocked" or seen.kind and transport.account.captcha.blocked:
        why = "blocked"
    elif seen.kind and _signs_in(transport):
        why = f"sign-in; {seen.kind}"
    elif seen.kind == "elsewhere":
        why = seen.why
    VIEW.listed(transport, seen, why)
    return seen.kind if why is None else "elsewhere"


class Session:
    """One open view. ``said``: what every state says too (account, label, computer). ``receive``: the next message of the page, None
    when it left; ``send``: one message to it. Raising ValueError, ``receive`` ends the session."""

    def __init__(self, transport: BrowserTransport, said: dict[str, str], receive: Callable[[], Awaitable[str | None]],
                 send: Callable[[str | bytes], Awaitable[None]], clock: Callable[[], float] = time.monotonic) -> None:
        assert transport._page is not None
        self.closed = asyncio.Event()
        self._transport, self._page, self._said = transport, transport._page, said
        self._receive, self._send, self._clock = receive, send, clock
        self._over: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._out: asyncio.Queue[tuple[str | bytes, ...]] = asyncio.Queue()
        self._sending = False
        self._sent: set[asyncio.Future[Any]] = set()
        self._began = self._heard = self._touched = clock()
        self._second, self._messages = 0, 0
        # The captcha on show, and since when it cannot be seen or read.
        self._now: Look | None = None
        self._load: float | None = None
        self._live = self._changed = False
        self._looked = 0.0                    # when the page was seen last; tests wait for the next time
        self._missed: float | None = None
        self._unclear: float | None = None
        self._trouble: float | None = None
        self._loading: float | None = None    # until when a captcha may come after a reload
        # Pictures, numbered; a press needs one of the captcha that is there.
        self._number, self._first = 0, 1
        self._jpeg = b""
        # The pointer. ``_offset``: from the page's clock to ours.
        self._pressed = False
        self._at = (0.0, 0.0)
        self._stamp = self._offset = 0.0

    # -- its life -----------------------------------------------------------------

    async def run(self) -> None:
        self._transport.viewed = True
        raising = asyncio.ensure_future(self._transport.focus())  # a minimised window has no picture
        raising.add_done_callback(lambda task: task.cancelled() or task.exception())
        writing = asyncio.ensure_future(self._write())
        parts = [asyncio.ensure_future(part) for part in (self._read(), self._show(), self._watch())]
        try:
            await asyncio.wait({self._over, writing, *parts}, return_when=asyncio.FIRST_COMPLETED)
            for part in parts:
                if part.done() and not self._over.done():
                    log.error("captcha view: %s", type(part.exception()).__name__)
        finally:
            self.end("lost")
            state = self._over.result()
            for part in parts:
                part.cancel()
            try:
                if state is not None:
                    self._say(state)
                if self._sent:
                    await asyncio.wait(self._sent, timeout=_LAST_WORDS)
                if not writing.done():
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._out.join(), _LAST_WORDS)
            finally:
                writing.cancel()
                self._transport.viewed = False
                log.info("captcha view closed after %.0f s, account %s: %s", self._clock() - self._began, self._said["label"], state or "done")

    def end(self, state: str | None) -> None:
        """``state``: the last one the page is told; None: it left or is done."""
        if not self._over.done():
            self._release()
            self._over.set_result(state)

    async def _write(self) -> None:
        while True:
            messages = await self._out.get()
            self._sending = True
            for message in messages:
                try:
                    await self._send(message)
                except Exception:  # whatever the server raises for a connection that is gone
                    self.end(None)
                    return
            self._sending = False
            self._out.task_done()

    def _put(self, *messages: str | bytes) -> None:
        self._out.put_nowait(messages)
        if self._out.qsize() > _MAX_WAITING:  # the page reads nothing
            self.end("expired")

    def _say(self, state: str) -> None:
        self._put(json.dumps({"state": state, **self._said}))

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(_WATCH_EVERY)
            now = self._clock()
            if now - self._heard > _SILENT:
                self._release()
            if not get_settings().captcha_view:
                self.end("off")
            elif self._page.closed or self._transport._page is not self._page:
                self.end("lost")
            elif now - self._heard > _GONE or now - self._touched > IDLE or now - self._began > WHOLE:
                self.end("expired")

    # -- the picture --------------------------------------------------------------

    async def _show(self) -> None:
        while True:
            began = self._clock()
            try:
                seen = await look(self._page)
            except ConnectionLost:
                self.end("lost")
                return
            except (TransportError, UpstreamTimeout):  # it loads, or hangs
                self._lose()
                self._suffer()
            else:
                if self._follow(seen) and self._out.empty() and not self._sending:  # a slow connection gets fewer pictures, not old ones
                    await self._picture(seen)
                else:
                    self._trouble = None
            await asyncio.sleep(max(_PAUSE, _PICTURE_EVERY - (self._clock() - began)))

    async def _picture(self, seen: Look) -> None:
        assert seen.box is not None
        try:
            jpeg = await capture(self._page, seen.box)
            after = await look(self._page)
        except ConnectionLost:
            self.end("lost")
            return
        except (TransportError, UpstreamTimeout):
            self._suffer()
            return
        self._trouble = None
        # Whatever came into its place while it was captured is not shown.
        if after == seen and self._now is seen and jpeg != self._jpeg:
            self._jpeg = jpeg
            self._number += 1
            assert seen.box is not None
            self._put(json.dumps({"picture": self._number, "width": seen.box.width, "height": seen.box.height}), jpeg)

    def _suffer(self) -> None:
        now = self._clock()
        self._trouble = now if self._trouble is None else self._trouble
        if now - self._trouble > (_PATIENCE if self._loading is None else _RELOAD_WAIT):
            self.end("lost")

    def _lose(self) -> None:
        """What was on show is not there: no press until the next picture."""
        self._release()
        self._now, self._first, self._jpeg = None, self._number + 1, b""

    def _follow(self, seen: Look) -> bool:
        """Whether there is a captcha to show."""
        now = self._looked = self._clock()
        if self._loading is not None and (seen.load == self._load or seen.kind is None):
            if now > self._loading:
                self.end("gone" if seen.load != self._load else "lost")
            return False
        if seen.kind == "blocked" or self._transport.account.captcha.blocked:
            self.end("blocked")
        elif _signs_in(self._transport):  # it clicks there itself
            self._cannot(f"sign-in; {seen.kind or 'no captcha'}")
        elif seen.kind == "elsewhere":
            self._lose()
            self._unclear = now if self._unclear is None else self._unclear
            if now - self._unclear >= _UNCLEAR:
                self._cannot(seen.why)
        elif seen.kind is None:
            self._unclear = None
            self._miss(seen, now)
        else:
            self._missed = self._unclear = self._loading = None
            if self._now is None or seen.captcha != self._now.captcha:
                self._lose()
                self._changed = self._live
                self._say("changed" if self._changed else "live")
                self._live = True
            self._now, self._load = seen, seen.load
            return True
        return False

    def _cannot(self, why: str) -> None:
        if not self._over.done():
            _log_why(self._said["label"], why)
            self.end("elsewhere")

    def _miss(self, seen: Look, now: float) -> None:
        self._lose()
        if not self._live:
            self.end("gone")
        elif self._missed is None:
            self._missed = now
        elif now - self._missed >= _SETTLE:
            self.end("solved" if seen.load == self._load else "gone")  # somebody reloaded it at the computer

    def _reload(self) -> None:
        seen = self._now
        if seen is None:
            return
        self._lose()
        self._live = self._changed = False
        self._touched = self._clock()
        self._loading = self._touched + _RELOAD_WAIT
        self._transport.account.captcha.reloading(self._page, seen.load)
        self._say("loading")
        log.info("captcha view: the page is reloaded, account %s", self._said["label"])
        self._command("Page.reload", {})

    # -- the person ---------------------------------------------------------------

    async def _read(self) -> None:
        while not self._over.done():
            try:
                text = await self._receive()
                if text is None:
                    self.end(None)
                if self._over.done():  # nothing is pressed after the release
                    return
                self._heard = self._clock()
                self._count()
                await self._take(json.loads(text))
            except (ValueError, LookupError, TypeError, OverflowError, RecursionError):  # not a message of our page
                self.end("refused")

    def _count(self) -> None:
        second = int(self._heard)
        if second != self._second:
            self._second, self._messages = second, 0
        self._messages += 1
        if self._messages > _MAX_A_SECOND:
            raise ValueError

    async def _take(self, message: dict[str, Any]) -> None:
        what = message["t"]
        if what in _MOUSE:
            u, v, at = (_number(message[name]) for name in ("u", "v", "at"))
            picture = message["picture"]
            self._touched = self._heard
            if what != "down" or await self._may_press(u, v, at, picture):
                self._pointer(what, u, v, at)
        elif what == "ping":
            self._put('{"pong": true}')
        elif what == "cancel":
            self._release()
        elif what == "reload":
            self._reload()
        elif what == "done":
            self.end(None)
        else:
            raise ValueError

    async def _may_press(self, u: float, v: float, at: float, picture: Any) -> bool:
        """Look once more: a press where the captcha was would click in the chat. What the person does meanwhile waits behind it, and
        keeps its own times."""
        if self._pressed or not (0 <= u <= 1 and 0 <= v <= 1) or not self._shows(picture):
            return False
        came = max(time.time(), self._stamp)
        try:
            seen = await asyncio.wait_for(look(self._page), _PRESS_LOOK)
        except (TransportError, UpstreamTimeout, asyncio.TimeoutError):
            return False
        if self._over.done() or not self._shows(picture) or self._now is None or seen.captcha != self._now.captcha:
            return False
        if self._changed:  # the page was told to press anew
            self._changed = False
            self._say("live")
        self._pressed = True
        self._offset = came - at / 1000
        return True

    def _shows(self, picture: Any) -> bool:
        """Whether that picture is one of the captcha that is there."""
        return self._now is not None and type(picture) is int and self._first <= picture <= self._number

    def _pointer(self, what: str, u: float, v: float, at: float) -> None:
        if not self._pressed:
            return
        assert self._now is not None and self._now.box is not None
        box = self._now.box
        # A drag may leave the captcha, not the window.
        x = min(max(box.left + u * box.width, 0.0), box.window[0])
        y = min(max(box.top + v * box.height, 0.0), box.window[1])
        self._pressed = what != "up"
        self._mouse(what, x, y, self._offset + at / 1000)

    def _release(self) -> None:
        """The connection or the captcha went while the pointer was down: let go of it where it was."""
        if self._pressed:
            self._pressed = False
            self._mouse("up", *self._at, max(time.time(), self._stamp))

    def _mouse(self, what: str, x: float, y: float, stamp: float) -> None:
        self._at, self._stamp = (x, y), stamp
        self._command("Input.dispatchMouseEvent", {
            "type": _MOUSE[what], "x": x, "y": y, "button": "left", "buttons": 0 if what == "up" else 1, "timestamp": stamp,
            **({} if what == "move" else {"clickCount": 1})})

    def _command(self, method: str, params: dict[str, Any]) -> None:
        """Out at once and in order. Waiting for Chrome's answer would hold the next event back."""
        task = asyncio.ensure_future(self._page.send(method, params, timeout=_CDP_TIMEOUT))
        self._sent.add(task)
        task.add_done_callback(self._answered)

    def _answered(self, task: asyncio.Future[Any]) -> None:
        self._sent.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.end("lost")


def _log_why(label: str, why: str) -> None:
    log.info("captcha view: cannot be shown, account %s: %s", label, why)


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError
    return float(value)


class CaptchaView:
    """Who has the view: one session in all."""

    def __init__(self) -> None:
        self._session: Session | None = None
        # By account: the captcha listed last that cannot be shown, since when, and whether the log has it.
        self._listed: dict[str | None, tuple[tuple[float, str], float, bool]] = {}

    def clear(self) -> None:
        """Forget everything (tests)."""
        self._session = None
        self._listed.clear()

    def listed(self, transport: BrowserTransport, seen: Look, why: str | None) -> None:
        """Log once per captcha why it cannot be shown: the page has no button for it then, so no session would. One that was only
        fading in is not logged."""
        account, now = transport.account, time.monotonic()
        if why is None:
            self._listed.pop(account.id, None)
            return
        which = seen.load, seen.mark
        last, since, told = self._listed.get(account.id, (None, now, False))
        if last != which:
            since, told = now, False
        elif not told and now - since >= _UNCLEAR:
            _log_why(account.label, why)
            told = True
        self._listed[account.id] = which, since, told

    def take(self, session: Session) -> bool:
        """False: somebody has it. After True comes :meth:`leave`."""
        if self._session is not None:
            return False
        self._session = session
        return True

    def leave(self, session: Session) -> None:
        session.closed.set()
        if self._session is session:
            self._session = None

    def end(self, state: str) -> None:
        if self._session is not None:
            self._session.end(state)

    async def close(self) -> None:
        """The server stops: let go of the mouse while Chrome is still there."""
        session = self._session
        if session is not None:
            session.end("off")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(session.closed.wait(), 2 * _LAST_WORDS)


VIEW = CaptchaView()
