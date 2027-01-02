"""The main's side of an account on a paired device: what the device says about it, and one turn sent there.

Public API: status, refresh, known, row_of, trouble, skew, manage, stream, ask, runtime, RemoteRuntime, RemoteCaptcha,
RemoteBackend, clear, close.

Each request goes over TLS to the certificate of the pairing, which is read again for it, and again while its answer comes:
a device that was forgotten here, or a computer that is no longer the main, ends what runs. The device decides everything
that concerns its account; nothing here asks Qwen.

``posted`` of an error that leaves this module says what became of the request. False only when it is certain that Qwen has
nothing: there was no connection yet, or the device refused the request before it ran. A connection that is lost later
is a TransportError and counts as sent, whether or not the device had announced a send: what it wrote last can be lost.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
import math
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Iterable, Mapping
from contextlib import ExitStack, aclosing, asynccontextmanager
from types import SimpleNamespace
from typing import Any, TypeVar

import aiohttp

from .. import accounts, captcha, timing as timings, waits
from ..accounts import BROWSER
from ..breaker import BREAKER
from ..captcha import CaptchaState
from ..contracts import (
    ChatRequest, ContentEvent, DoneEvent, ErrorEvent, ReasoningEvent, StreamEvent, ToolCallsEvent, UploadSource, UsageEvent,
)
from ..errors import (
    AccountDisabled, AccountError, CaptchaRequired, InvalidRequest, ModelQuotaExhausted, ProjectError, QuotaExhausted, QwenBlocked,
    QwenError, RateLimited, TransportError, UploadQuotaExhausted, UpstreamStalled, UpstreamTimeout, WafBlocked,
)
from ..fallback import MAX_SENDS, SendBudget
from ..handoff import Handoff
from ..local import devices
from ..model_info import LiveModels
from ..projects import ProjectDetails
from ..providers import scope
from ..providers.errors import ProviderError
from ..settings import config_dir
from ..tools import tool_names
from ..usage import _NO_RESET_SECONDS, MODEL_PROBE_SECONDS, UsageState, model_key
from . import store, wire
from .wire import NodeRevoked, NodeSignedOut, NodeUnavailable, NodeUnknown, NodeVersion

T = TypeVar("T")

log = logging.getLogger(__name__)

STATUS_SECONDS = 3.0
FRESH_SECONDS = 5.0      # how long an answer of the device counts
SILENT_SECONDS = 30.0    # and that it gave none, or no use: else each turn would wait for it
CONNECT_SECONDS = 5.0
IDLE_SECONDS = 40.0      # the device writes every 10 s
HEAD_SECONDS = 105.0     # until an answer begins: the connection, the 60 s the device gives the body, and the silence
MANAGE_SECONDS = 30.0
LOOK_SECONDS = 1.0       # how often the pairing is looked at while nothing comes
SAME_SECONDS = 5.0       # two reports of when a limit was met that are this close are of the same one
_WENT_ON = ContentEvent, ReasoningEvent, ToolCallsEvent, UsageEvent, DoneEvent  # Qwen answers, so no captcha is in the way


# ---------------------------------------------------------------------------
# The pairing


class _Gone(Exception):
    """The pairing is not what it was when the request began."""


def _unsent(exc: QwenError) -> QwenError:
    exc.posted = False
    return exc


def _files() -> list[tuple[int, int, int] | None]:
    """What tells that one of the files :func:`_read` reads was replaced, without reading them for every frame."""
    folder, found = config_dir(), []
    for path in (folder / "local-pairing" / "pairs.json", folder / "local-pairing" / "nodes.json", folder / "local-devices.json"):
        try:
            info = path.stat()
        except OSError:
            found.append(None)
        else:
            found.append((info.st_mtime_ns, info.st_size, info.st_ino))
    return found


def _read(device: str, sends: bool) -> devices._Device:
    """The pairing, in a thread. ``sends``: for a request that only the main may make."""
    for pause in (*accounts.BUSY_WAITS, None):
        try:
            row = devices._select(device)
            break
        except ProviderError as exc:
            if exc.http_status == 404:
                raise _unsent(NodeRevoked("the device is not paired with this computer any more")) from None
            if pause is None:
                raise _unsent(NodeUnavailable("the pairings of this computer cannot be read")) from None
        time.sleep(pause)  # it is just being replaced
    if not row.paired:
        raise _unsent(NodeRevoked("the device is not paired with this computer"))
    if sends and not store.config().routes:
        raise _unsent(NodeRevoked("this computer is not the main one, so it sends nothing to other devices"))
    return row


class _Pair:
    """The pairing one request goes to."""

    def __init__(self, device: str, sends: bool) -> None:
        self.device = device
        self.sends = sends
        self._files = _files()  # before it is read: a change in between is seen
        self.row = _read(device, sends)

    async def still(self) -> None:
        now = _files()
        if now == self._files:
            return
        try:
            row = await asyncio.to_thread(_read, self.device, self.sends)
        except AccountError:
            row = None
        if row != self.row:
            raise _Gone
        self._files = now


async def _paired(device: str, *, sends: bool = True) -> _Pair:
    return await asyncio.to_thread(_Pair, device, sends)


# ---------------------------------------------------------------------------
# One request


async def _watched(work: Awaitable[T], pair: _Pair, seconds: float | None = None) -> T:
    """``work``, while the pairing is looked at. A TimeoutError after ``seconds``."""
    task = asyncio.ensure_future(work)
    until = None if seconds is None else time.monotonic() + seconds
    try:
        while not (await asyncio.wait({task}, timeout=LOOK_SECONDS))[0]:
            await pair.still()
            if until is not None and time.monotonic() >= until:
                raise asyncio.TimeoutError
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})


@asynccontextmanager
async def _post(pair: _Pair, body: Mapping[str, Any], *, accept: str, unknown: str,
                seconds: float | None = None) -> AsyncIterator[aiohttp.ClientResponse]:
    """The answer to ``body``, a JSON one or of the type ``accept``. ``unknown``: what nobody can say when the connection is lost."""
    row, connected, gone, status = pair.row, False, False, None
    try:
        data = await asyncio.to_thread(wire.pack, body)
    except InvalidRequest as exc:  # too long: another account may take it
        raise _unsent(exc)
    if row.token.encode() in data:
        raise _unsent(InvalidRequest("the request holds the key of the pairing, so it was not sent"))

    async def made(*_: Any) -> None:
        nonlocal connected
        connected = True  # with the certificate of the pairing. From here on the request can have left

    trace = aiohttp.TraceConfig()
    trace.on_connection_create_end.append(made)
    headers = {devices.PEER_HEADER: row.token, "Accept": accept, "Accept-Encoding": "identity", "Content-Type": "application/json"}
    limits = aiohttp.ClientTimeout(total=seconds, connect=CONNECT_SECONDS, sock_read=IDLE_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=limits, trust_env=False, auto_decompress=False, trace_configs=[trace],
                                         cookie_jar=aiohttp.DummyCookieJar()) as http:
            async with await _watched(http.post(row.endpoint + devices.PEER_PATH, data=data, headers=headers, allow_redirects=False,
                                                ssl=aiohttp.Fingerprint(row.pin)), pair, HEAD_SECONDS) as reply:
                status = reply.status
                if 400 <= status < 500:
                    raise _refused(row.name, status)
                if (status != 200 or reply.content_type not in (accept, "application/json")
                        or reply.headers.get("Content-Encoding", "identity") != "identity"):
                    raise ValueError
                yield reply
                return
    except _Gone:
        said, gone = f"{row.name} is no longer paired with this computer, or this computer is no longer the main one", True
    except (aiohttp.ClientError, OSError) as exc:
        said = f"{row.name} went silent" if isinstance(exc, asyncio.TimeoutError) else f"the connection to {row.name} was lost"
        status = None
    except (ValueError, RecursionError):
        said = f"{row.name} sent an answer that this Neura cannot read"
    # None of them says what it came from: that holds the address and the pin.
    if connected:
        raise TransportError(f"{said}, and {unknown}", status=status) from None
    if gone:
        raise _unsent(NodeRevoked(said)) from None
    _node(pair.device).lost()
    raise _unsent(NodeUnavailable(f"{row.name} cannot be reached")) from None


def _refused(name: str, status: int) -> QwenError:
    """The device turned the request away before it looked at it."""
    if status == 403:
        exc: QwenError = NodeRevoked(f"{name} does not take requests from this computer")
        exc.status = status
    elif status in (400, 413):
        exc = InvalidRequest(f"{name} does not take this request")
    else:
        exc = NodeVersion(f"Neura on {name} does not know this request; update it there")
    return _unsent(exc)


async def _whole(reply: aiohttp.ClientResponse, pair: _Pair) -> dict[str, Any]:
    data = bytearray()
    while chunk := await _watched(reply.content.readany(), pair):
        data += chunk
        if len(data) > wire.MAX_STATUS:
            raise ValueError
    if pair.row.token.encode() in data:
        raise ValueError
    return wire._decode(bytes(data))


def _checked(data: dict[str, Any], device: str) -> dict[str, Any]:
    """``data``, or the error it is: the device sends one instead of an answer when nothing was done."""
    try:
        return wire.check_reply(data)
    except NodeVersion as exc:
        raise _unsent(exc)
    except AccountError:
        _node(device).forget()
        raise


async def _json(pair: _Pair, body: Mapping[str, Any], seconds: float) -> dict[str, Any]:
    async with _post(pair, body, accept="application/json", unknown="whether it was done is not known", seconds=seconds) as reply:
        return await _whole(reply, pair)


async def ask(device: str, body: Mapping[str, Any], *, seconds: float = MANAGE_SECONDS, sends: bool = True) -> dict[str, Any]:
    """The JSON answer to ``body`` (``wire.run_end_request``, ...); raises the error it is. ``sends`` False: also while this computer
    is not the main one."""
    return _checked(await _json(await _paired(device, sends=sends), body, seconds), device)


async def _frames(content: aiohttp.StreamReader, pair: _Pair, most: int) -> AsyncIterator[bytes]:
    """The data of each event as ``wire.frame`` writes them. ``local.stream.events`` stops at 1 MiB."""
    pending = bytearray()
    while chunk := await _watched(content.readany(), pair):
        start = max(0, len(pending) - 1)
        pending += chunk
        while (end := pending.find(b"\n\n", start)) >= 0:
            raw = bytes(pending[:end])
            del pending[:end + 2]
            start = 0
            if not raw.startswith(b"data: ") or pair.row.token.encode() in raw:
                raise ValueError
            await pair.still()
            yield raw[6:]
        if len(pending) > most:
            raise ValueError


async def stream(device: str, body: Mapping[str, Any], reader: wire.Reply | wire.CodeReply | wire.ToolReply) -> AsyncIterator[wire.Frame]:
    """Post ``body`` and give every frame of the answer, up to the last one: the done, the result or a ``wire.Failed``. Closing this
    closes the connection, and the device ends what it does for it. What is raised says by ``posted`` whether it can have
    begun."""
    pair = await _paired(device)
    unknown = ("the tool may have run" if isinstance(reader, wire.ToolReply)
               else "Qwen may have the message already, so it was not sent again")
    most = wire.MAX_REPLY if isinstance(reader, wire.CodeReply) else wire.MAX_FRAME
    async with _post(pair, body, accept="text/event-stream", unknown=unknown) as reply:
        if reply.content_type == "application/json":
            _checked(await _whole(reply, pair), device)
            raise ValueError
        async with aclosing(_frames(reply.content, pair, most + 16)) as frames:
            async for raw in frames:
                yield reader.read(raw)
                if reader.finished:
                    return
        raise aiohttp.ServerDisconnectedError  # it ended as if all had come


# ---------------------------------------------------------------------------
# What the device says


class _Node:
    """The last answer of one device, for everybody who asks."""

    def __init__(self, device: str) -> None:
        self.device = device
        self.name = "the paired device"
        self.state = "offline"  # which keeps every turn away until it has answered
        self.heard = False
        self.status: wire.Status | None = None
        self.seen: float | None = None
        # On perf_counter: Python 3.11 has a monotonic clock of 15 ms steps on Windows, and an answer can take less.
        self.began: float | None = None  # when the question was asked that this is the answer to
        self.changed = -math.inf  # what was asked before this says nothing any more
        self.task: asyncio.Future[None] | None = None
        self.runtimes: dict[str, RemoteRuntime] = {}

    def stale(self, came: float, max_age: float | None) -> bool:
        if max_age is None:
            max_age = FRESH_SECONDS if self.state in ("online", "not_granted") else SILENT_SECONDS
        return self.began is None or self.began < came - max_age

    def start(self) -> asyncio.Future[None]:
        if self.task is None or self.task.done():
            # An empty context: it is not part of the request that asks first, and goes on when that one leaves.
            self.task = contextvars.Context().run(asyncio.ensure_future, self._ask())
        return self.task

    def lost(self) -> None:
        self.state, self.heard, self.began = "offline", True, time.perf_counter()

    def forget(self) -> None:
        """Something changed there: the next one who wants to know asks again."""
        self.began, self.changed = None, time.perf_counter()

    async def _ask(self) -> None:
        began, asked, found = time.perf_counter(), time.time(), None
        try:
            state, found = await self._answer()
        except Exception as exc:
            state = "error"
            log.warning("the state of a paired device could not be read: %s", type(exc).__name__)
        self.state, self.heard, self.began = state, True, began if began >= self.changed else None
        if found is not None:
            self.seen = time.time()
        if found is not None or state not in ("offline", "error"):
            self.status = found
            for account, web in self.runtimes.items():
                web.update(row_of(self.device, BROWSER, account), asked)

    async def _answer(self) -> tuple[str, wire.Status | None]:
        try:
            pair = await _paired(self.device, sends=False)
        except NodeRevoked:
            return "unpaired", None
        except NodeUnavailable:
            return "error", None
        self.name = pair.row.name
        try:
            data = wire.check_reply(await _json(pair, wire.status_request(), STATUS_SECONDS))
        except NodeVersion:
            return "unsupported", None
        except NodeRevoked as exc:
            return await _too_old(pair) if exc.status == 403 else "not_granted", None
        except NodeUnavailable:
            return "offline", None
        except TransportError as exc:
            return "offline" if exc.status is None else "error", None
        except QwenError:
            return "error", None
        try:
            found = wire.parse_status(data, time.time())
            await pair.still()
        except TransportError:
            return "error", None
        except _Gone:
            return "unpaired", None
        return "online" if found.accounts else "not_granted", found

    def view(self) -> dict[str, Any]:
        found = self.status if self.state in ("online", "not_granted", "offline") else None
        shown = None
        if found is not None:
            # A clock that is ahead there makes the oldest times negative here.
            rows = [dataclasses.replace(a, limits=tuple(r._replace(since=_no_less(r.since), until=_no_less(r.until)) for r in a.limits))
                    for a in found.accounts]
            shown = wire.status_reply(found.name, rows, now=time.time(), busy=found.busy, use=found.use, manage=found.manage,
                                      tools=found.tools, servers=found.servers)
        return {"id": self.device, "name": self.name, "state": self.state if self.heard else "checking", "seen": self.seen, "status": shown}


def _no_less(at: float | None) -> float | None:
    return None if at is None else max(0.0, at)


async def _too_old(pair: _Pair) -> str:
    """A 403 is the answer to a pairing that was revoked there, and that of a Neura that does not know these requests. The
    request every version knows tells them apart."""
    try:
        async with devices._request(pair.row, {"method": "GET", "path": "/local", "body": {}}, timeout=STATUS_SECONDS):
            return "unsupported"
    except ProviderError as exc:
        return "unpaired" if exc.http_status == 403 else "unsupported"


_nodes: dict[str, _Node] = {}


def _node(device: str) -> _Node:
    return _nodes.get(device) or _nodes.setdefault(device, _Node(device))


def clear() -> None:
    """Forget every device (tests)."""
    _nodes.clear()


async def close() -> None:
    """Server shutdown."""
    tasks = {node.task for node in _nodes.values() if node.task is not None and not node.task.done()}
    clear()
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks)


async def status(device: str, *, max_age: float | None = None) -> dict[str, Any]:
    """The device as the dashboard shows it: ``id``, ``name``, ``state``, ``seen`` and ``status`` (``wire.status_reply``, in this
    computer's time; the last one known while it is offline). It is asked when what is known is older than ``max_age``
    seconds. ``math.inf``: what is known, at once; ``checking`` before its first answer. Never raises."""
    node, came = _node(device), time.perf_counter()
    if max_age == math.inf:
        return node.view()
    while node.stale(came, max_age):
        [task], _ = await asyncio.wait({node.start()})
        if task.cancelled():  # Neura stops
            break
    return node.view()


async def refresh(ids: Iterable[str], *, max_age: float | None = None) -> None:
    """:func:`status` of several devices at once, before :func:`known`, :func:`trouble` and the runtimes are read."""
    await asyncio.gather(*(status(device, max_age=max_age) for device in dict.fromkeys(ids)))


def known(device: str) -> wire.Status | None:
    """What the device said last."""
    return _node(device).status


def row_of(device: str, kind: str, account: str) -> wire.NodeAccount | None:
    found = known(device)
    return None if found is None else next((a for a in found.accounts if (a.kind, a.id) == (kind, account)), None)


def skew(device: str) -> float:
    """For the readers of :mod:`wire`: this computer's clock minus the device's."""
    found = known(device)
    return 0.0 if found is None else found.skew


def _label(node: _Node, row: wire.NodeAccount | None, account: str) -> str:
    return f"{node.name} ({account if row is None else row.label})"


def trouble(device: str, kind: str, account: str) -> tuple[str, AccountError] | None:
    """What is known to keep an account from a turn, but its limits and captchas: ``offline``, ``version``, ``revoked``,
    ``unknown``, ``disabled`` or ``signed_out``, and the error."""
    node, row = _node(device), row_of(device, kind, account)
    label = _label(node, row, account)
    found = _node_trouble(node)
    if found is not None:
        event, exc = found
    elif row is None or not row.use:
        event, exc = "revoked", NodeRevoked(f"{node.name} does not let this computer use account {account}; that is allowed there, "
                                            "in Neura under Accounts")
    elif row.enabled is None:
        event, exc = "unknown", NodeUnknown(f"{node.name} cannot say what state account {label} is in now; look at it there, in Neura "
                                            "under Accounts")
    elif not row.enabled:
        event, exc = "disabled", AccountDisabled(f"account {label} is switched off there")
        exc.said = "is disabled"
    elif row.signed_in is False:
        event, exc = "signed_out", NodeSignedOut(f"account {label} is not signed in; sign in on {node.name}")
    else:
        return None
    _unsent(exc)
    return event, exc


def _node_trouble(node: _Node) -> tuple[str, AccountError] | None:
    if node.state in ("offline", "error"):
        exc: AccountError = NodeUnavailable(f"{node.name} does not answer; see whether it is on and Neura runs there" if node.state == "offline"
                                            else f"{node.name} answers, but not as it should; see whether Neura works there")
        exc.said = "is offline" if node.state == "offline" else "does not answer as it should"
        return "offline", exc
    if node.state == "unsupported":
        return "version", NodeVersion(f"{node.name} has another version of Neura that cannot do this; update it on both")
    if node.state in ("unpaired", "not_granted"):
        return "revoked", NodeRevoked(f"{node.name} is not paired with this computer any more" if node.state == "unpaired" else
                                      f"{node.name} does not let this computer use any account; that is allowed there, in Neura under Accounts")
    return None


async def manage(device: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Ask the device for ``{"action", "kind", "account"}`` (``wire.ACTIONS``). The answer has at most the state of a sign-in: its
    window opens there."""
    if not isinstance(payload, Mapping) or payload.keys() != {"action", "kind", "account"}:
        raise _unsent(InvalidRequest("name an action, the kind and the account"))
    node, old = _node(device), None
    while True:
        await status(device, max_age=None if old is None else 0)
        found = _node_trouble(node)
        if found is not None:
            raise _unsent(found[1])
        rev = node.status.manage if node.status is not None else None
        if rev is None or rev == old:
            raise _unsent(NodeRevoked(f"{node.name} does not let this computer manage its accounts; that is allowed there, in Neura "
                                      "under Accounts"))
        try:
            body = wire.manage_request(rev, payload["action"], payload["kind"], payload["account"])
        except InvalidRequest as exc:
            raise _unsent(exc)
        try:
            signin = wire.parse_manage_reply(await ask(device, body))
            return {"signin": None if signin is None else signin._asdict()}
        except NodeRevoked as exc:
            if exc.posted or old is not None:
                raise
            old = rev  # something else was granted meanwhile, which is a new revision
        finally:
            node.forget()


# ---------------------------------------------------------------------------
# The account


class RemoteCaptcha(CaptchaState):
    """The captcha in the device's Chrome, as far as the device tells. Only the person there can solve it: nothing here opens,
    shows or answers it."""

    def __init__(self, web: RemoteRuntime) -> None:
        super().__init__()
        self._web = web
        self.heard_at = 0.0  # epoch s, when a turn said last whether it waits

    def newer(self, asked: float) -> bool:
        """Whether a status that was asked for then is older than what a turn said. Not when this computer's clock was put back."""
        return asked < self.heard_at <= time.time()

    def waits(self, since: float | None = None, until: float | None = None) -> None:
        if not self.pending:
            self._since = self._clock() if since is None else since
            self._timeout = waits.PERSON
            self._waiters, self._handed = 1, True
            self.count += 1
        if until is not None and self._since is not None:
            self._timeout = until - self._since

    def over(self) -> None:
        self._waiters, self._since, self._timeout, self._handed = 0, None, 0.0, False

    def stop(self, since: float | None, until: float | None) -> None:
        now = self._clock()
        if until is None:
            until = self._block["until"] if self.blocked and self._block else now + captcha.block_seconds()
        self._block = {"since": now if since is None else since, "until": until, "code": "300", "detail": None}

    def error(self) -> QwenBlocked | None:
        """``captcha.block_error``, which speaks of this computer's browser."""
        found = captcha.block_error(self)
        if found is not None:
            found.message = (f"Qwen is blocking requests from the Chrome of account {self._web.label} for now; retry later, in about "
                             f"{found.retry_seconds()} s")
            found.args = (found.message,)
        return found


class _NoCache:
    """The device keeps the chats of its account, and their summaries."""

    def handoff_of(self, request: ChatRequest, *, any_project: bool = False) -> None:
        return None

    def holding(self, request: ChatRequest) -> None:
        return None

    def _plan(self, request: ChatRequest) -> Any:
        return SimpleNamespace(record=None, rollover=None)


class _NoProjects:
    """The device finds the project itself, by the name that goes along with the turn."""

    def id_of(self, name: str | None) -> None:
        return None

    def name_of(self, project_id: str | None) -> None:
        return None

    def last_details(self, name: str) -> None:
        return None


class RemoteRuntime:
    """A granted browser account of a paired device, for the places that read an ``account_runtime.WebAccount``. ``row``: what the
    device said of it last. Get it from :func:`runtime`, which keeps it up to date."""

    remote = True
    started = True  # the device starts its Chrome
    signing_in = False
    profile = None

    def __init__(self, device: str, account: str, row: wire.NodeAccount | None = None) -> None:
        self.device = device
        self.account = account
        self.id = store.member_id(device, BROWSER, account)
        self.usage = UsageState()
        self.captcha = RemoteCaptcha(self)
        self.live = LiveModels()
        self.cache = _NoCache()
        self.projects = _NoProjects()
        self.switches = SimpleNamespace(logged_in=None)
        self.enabled = True
        self.update(row, time.time())

    @property
    def name(self) -> str:
        """The device, as this computer calls it."""
        return _node(self.device).name

    @property
    def label(self) -> str:
        return _label(_node(self.device), row_of(self.device, BROWSER, self.account), self.account)

    @property
    def trouble(self) -> tuple[str, AccountError] | None:
        return trouble(self.device, BROWSER, self.account)

    def check_usable(self) -> None:
        found = self.trouble
        if found is not None:
            raise found[1]

    def client(self, *, project: tuple[str, ProjectDetails] | None = None, carried: tuple[str, str] | None = None) -> RemoteBackend:
        """For one turn. ``project``: its name and what it holds on the turn's own account; ``carried``: the project and the
        instruction the conversation began with (``moving.Carried``)."""
        return RemoteBackend(self, project, carried)

    def update(self, row: wire.NodeAccount | None, asked: float) -> None:
        """What the device answered to a question of ``asked`` (epoch s)."""
        if row is None:
            return
        self.enabled, self.switches.logged_in = row.enabled, row.signed_in
        _load_limits(self.usage, row.limits, self.label, asked)
        block = next((r for r in row.limits if r.kind == "block"), None)
        if block is not None:
            self.captcha.stop(block.since, block.until)
        else:
            self.captcha.unblock()
        if self.captcha.newer(asked):
            pass
        elif row.captcha:
            self.captcha.waits()
        else:
            self.captcha.over()
        entries = [{"id": m.id, "info": {"meta": {"max_context_length": m.context, "max_generation_length": m.output}}} for m in row.models]
        self.live.clear()
        self.live.remember(entries)


def _load_limits(usage: UsageState, limits: Iterable[wire.Limit], label: str, asked: float) -> None:
    """The limits the device knows of, as if turns of this computer had met them. Not with ``UsageState.note_*``, which say each time
    that a limit was reached and put off the next turn that finds out whether it is over: asked every few seconds, a
    limit without a reset time would never end. What a turn met after ``asked`` stays."""
    now = usage._wall()
    rows = {(r.kind, model_key(r.model)): r for r in limits if r.until is None or r.until > now}

    def entry(row: wire.Limit | None, old: dict[str, Any] | None, what: str) -> dict[str, Any] | None:
        met = None if old is None else old.get("since", old.get("seen_at"))
        if row is None:
            return old if met is not None and met > asked else None
        if old is not None and (row.since is None or abs(row.since - met) <= SAME_SECONDS):
            old.update(recovers_at=row.until, until=row.until or old.get("until"))
            return old  # the same object: a turn that is answered compares it (note_model_ok)
        since = now if row.since is None else row.since
        said = f"{what} is used up"
        return {"since": since, "seen_at": since, "recovers_at": row.until, "until": row.until or now + _NO_RESET_SECONDS,
                "next_probe": now + MODEL_PROBE_SECONDS, "said": said, "message": said, "details": None}

    usage.chat_limited = entry(rows.get(("chat", "")), usage.chat_limited, f"Qwen's chat limit of account {label}")
    usage.upload = entry(rows.get(("upload", "")), usage.upload, f"Qwen's daily file-upload limit of account {label}")
    keys = {*usage.model_limits, *(key for kind, key in rows if kind == "model")}
    found = {key: entry(rows.get(("model", key)), usage.model_limits.get(key), f"Qwen's limit for {key} on account {label}") for key in keys}
    usage.model_limits = {key: value for key, value in found.items() if value is not None}


def runtime(device: str, account: str) -> RemoteRuntime:
    """The one there is for a browser account of a device. Nothing is asked: :func:`refresh` before it."""
    node = _node(device)
    found = node.runtimes.get(account)
    if found is None:
        found = node.runtimes[account] = RemoteRuntime(device, account, row_of(device, BROWSER, account))
    return found


# ---------------------------------------------------------------------------
# One turn


class _Elsewhere:
    """The transport to Qwen is the device's: this one only answers what is asked of any."""

    kind = "node"

    def __init__(self, web: RemoteRuntime) -> None:
        self._web = web

    async def running(self) -> bool:
        return self._web.trouble is None

    async def logged_in(self, *, relogin: bool = False) -> bool:
        return self._web.switches.logged_in is not False


class RemoteBackend:
    """The ChatBackend of one turn on a paired device's account."""

    def __init__(self, web: RemoteRuntime, project: tuple[str, ProjectDetails] | None = None,
                 carried: tuple[str, str] | None = None) -> None:
        self.account = web
        self.transport = _Elsewhere(web)
        self._project = project
        self._carried = carried

    async def create_chat(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        """The turn on the device, which decides about its chat, its project and its captcha. Its sends count as this
        request's own. Never sent twice from here, but when the device refused it before it ran and grants it anew."""
        web = self.account
        budget = request.sends if request.sends is not None else SendBudget()
        request = dataclasses.replace(request, sends=budget)
        timings.current().failed()
        try:
            stop = budget.stopped.get(web.id) or web.usage.limit_of(request.model)
            if stop is not None:
                raise stop
            if not budget.left:
                raise budget.last_error or QwenError(f"no sends left after {budget.limit} to Qwen")
            made = await request.carry() if request.carry is not None else None
        except QwenError as exc:
            raise _unsent(exc)  # a summary may have gone out, this turn did not
        old = None
        while True:
            await status(web.device)
            now = known(web.device)
            found = web.trouble
            if found is not None:
                raise found[1]
            assert now is not None and now.use is not None
            if old is None and (stop := web.usage.model_limit(request.model)) is not None:  # one turn at a time finds out
                raise _unsent(stop)
            try:
                async with aclosing(self._turn(request, budget, made, now)) as events:
                    async for event in events:
                        yield event
                return
            except NodeRevoked as exc:
                if exc.posted or old is not None:
                    raise
                old = now.use
                await status(web.device, max_age=0)
                if (now := known(web.device)) is None or now.use in (None, old):
                    raise
                # Another account was granted meanwhile, which is a new revision.

    async def _turn(self, request: ChatRequest, budget: SendBudget, made: Handoff | None, now: wire.Status) -> AsyncIterator[StreamEvent]:
        from ..server import host_tools

        web, usage, timing = self.account, self.account.usage, timings.current()
        run = None if request.kind == "summary" else host_tools.run_of()  # a summary is offered no tools
        try:
            body = await asyncio.to_thread(
                wire.turn_request, request, turn=uuid.uuid4().hex, grant=now.use, account=web.account,
                sends=min(budget.left, MAX_SENDS),
                captcha=_captcha_rule(), project=self._project, carried=self._carried, handoff=made, scoped=scope.scoped(),
                host_tools=None if run is None else host_tools.host_of(run, web.device, web.name))
            if request.may_send is not None:
                await request.may_send()
        except QwenError as exc:
            if run is not None:
                host_tools.no_reply(run, web.device)
            raise _unsent(exc)
        reader = wire.Reply(skew=now.skew, tools=tool_names(request.tools or []))
        limits = usage.chat_limited, usage.model_limits.get(model_key(request.model))
        sends, shown, waited, person = 0, False, False, ExitStack()
        try:
            async with aclosing(stream(web.device, body, reader)) as frames:
                async for frame in frames:
                    if isinstance(frame, wire.CaptchaWait):
                        if not web.captcha.pending:
                            BREAKER.note(web.id, "captcha")
                        web.captcha.waits(frame.since, frame.until)
                        web.captcha.heard_at, waited = time.time(), True
                        person.close()
                        person.callback(timings.note_captcha, timings.clock())
                        person.enter_context(waits.person())
                        continue
                    if isinstance(frame, (wire.Accepted, wire.Beat)):
                        continue
                    person.close()
                    if isinstance(frame, wire.CaptchaOver) or waited and isinstance(frame, _WENT_ON):
                        web.captcha.over()
                        web.captcha.heard_at, waited = time.time(), False
                        BREAKER.solved(web.id)
                    if isinstance(frame, wire.CaptchaOver):
                        continue
                    if isinstance(frame, wire.Posted):
                        if not budget.take():
                            raise TransportError(f"{web.name} sent the message to Qwen more often than it may")
                        budget.posted += 1
                        sends += 1
                        timing.attempt()
                        timing.send()
                        if request.on_model is not None:
                            request.on_model(frame.model)
                    elif isinstance(frame, wire.Failed):
                        frame.error.posted = frame.sent
                        raise frame.error
                    else:
                        timing.chunk((frame,))
                        if isinstance(frame, ToolCallsEvent) and run is not None:
                            host_tools.replied(run, web.device, [call.id for call in frame.calls])
                        elif isinstance(frame, DoneEvent):
                            timing.end()
                            usage.note_chat_ok(limits[0])
                            usage.note_model_ok(request.model, limits[1])
                        shown = True
                        yield frame
        except QwenError as exc:
            if exc.posted and not sends:
                budget.take()  # the word that it went out can be what was lost
                budget.posted += 1
            elif sends and not exc.posted:
                budget.posted -= 1
            error = budget.last_error = self._met(exc, request)
        else:
            return
        finally:
            person.close()
        if shown:
            yield ErrorEvent(error)
            return
        if run is not None:
            host_tools.no_reply(run, web.device)
        raise error

    def _met(self, exc: QwenError, request: ChatRequest) -> QwenError:
        """``exc`` as the turn ends with it here, and what it says about the account for the next ones."""
        web = self.account
        if exc.posted and isinstance(exc, (AccountError, ProjectError)):
            # As ``Turn`` has it, both mean that the turn never went out, and would send it to the next account too.
            exc = TransportError(f"{exc.message}; Qwen may have the message already, so it was not sent again")
        elif exc.posted and isinstance(exc, UpstreamStalled):
            exc = UpstreamTimeout(exc.message)  # a stall gives the turn to Qwen Code
        if isinstance(exc, RateLimited):  # a verdict over the group begins with it, so not in words of the device's choice
            what = ("Qwen's chat limit" if isinstance(exc, QuotaExhausted) else "Qwen's daily file-upload limit" if isinstance(
                exc, UploadQuotaExhausted) else f"Qwen's limit for {model_key(request.model)}" if isinstance(exc, ModelQuotaExhausted) else None)
            exc.message = f"Qwen rate-limits account {web.label}" if what is None else f"{what} on account {web.label} is used up"
            exc.args = (exc.message,)
        elif isinstance(exc, (CaptchaRequired, WafBlocked)):  # nor here: it is told when every account has something in the way
            exc.message = (f"a captcha waits for the person at {web.name}, in the Chrome of account {web.label}" if type(exc) is CaptchaRequired
                           else f"Qwen is blocking requests from the Chrome of account {web.label} for now")
            exc.args = (exc.message,)
        elif web.name not in exc.message and not isinstance(exc, wire.NodeTools):  # host_tools.skipped names the device itself
            exc.message = f"{web.label}: {exc.message}"
            exc.args = (exc.message,)
        if isinstance(exc, QuotaExhausted):
            web.usage.note_chat_limit(exc)
        elif isinstance(exc, ModelQuotaExhausted):
            exc.model = exc.model or model_key(request.model)
            web.usage.note_model_limit(exc)
        elif isinstance(exc, UploadQuotaExhausted):
            web.usage.note_upload_limit(exc)
        elif isinstance(exc, QwenBlocked):  # Moving tells the BREAKER of what a turn ends with
            web.captcha.stop(None, exc.retry_at if exc.retry_at is not None else time.time() + exc.retry_after)
        elif isinstance(exc, CaptchaRequired):
            web.captcha.waits()
            web.captcha.heard_at = time.time()
        return exc

    async def fetch_models(self, token: str | None = None) -> list[str]:
        return list(self.account.live.entries())

    async def logged_in(self, token: str | None = None) -> bool:
        return await self.transport.logged_in()

    async def upload(self, source: UploadSource, *, token: str | None = None) -> Any:
        raise _not_there("a file of its own")

    async def speech(self, request: Any) -> Any:
        raise _not_there("speech")

    async def tts_config(self, token: str | None = None) -> Any:
        raise _not_there("speech")

    async def close(self) -> None:
        """Nothing is kept open."""


def _not_there(what: str) -> QwenError:
    return _unsent(InvalidRequest(f"not possible on a paired device: {what}"))


def _captcha_rule() -> tuple[str, int]:
    """How this turn takes a captcha there, and for how many seconds its person may be waited for: what the captcha code of this
    computer asks before it waits (``captcha.LEAVES``)."""
    leaves = captcha.LEAVES.get()
    how = leaves(False) if leaves is not None else None
    if how == "now":
        return "now", 0
    left = min(waits.person_left(moves=how is not None), wire.CAPTCHA_SECONDS)
    return ("never", int(left)) if how is None else (how, int(min(left, waits.move_after())))
