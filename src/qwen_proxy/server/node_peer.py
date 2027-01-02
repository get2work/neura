"""What a paired main computer asks of this one (``nodes.wire``): the state of the accounts it was granted, turns on them, tool
calls, switching or signing in, and asking for an account or giving it back (``link_api``).

Public API: MAX_TURNS, Peer, Call, peer, revoked, see_default, close.

Only the private pairing listener gets here (``pair_api._peer``), after it knew the token. What a main may do is a grant given at
this computer (``nodes.store``), asked for before each request to Qwen, while a turn runs, and at once when something is taken
away; nothing else of the pairing counts. A turn runs on exactly the account it names, with its own login, project, pacing and
chats, and never goes on to another account or model here: a turn of a main is not forwarded.

A captcha is solved by the person here. The main is told that one waits, and nothing more.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from copy import copy
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send

from .. import account_changes, accounts, captcha, timing, waits
from ..account_runtime import DEFAULT_WEB, RUNTIMES
from ..accounts import BROWSER, CODE, DEFAULT
from ..attachments import check_messages
from ..browser import RUNNING_ONLY, BrowserTransport
from ..chat_cache import ChatCache
from ..client import QwenClient, existing_backend, new_chat_chars
from ..contracts import ChatBackend, ChatRequest, DoneEvent, ErrorEvent, StreamEvent, ToolCallsEvent, UsageEvent
from ..errors import (
    AccountConflict, AccountDisabled, AccountError, AccountNotSignedIn, AccountsUnreadable, AuthError, CaptchaRequired, ConfigError,
    ConversationTooLong, KeyExpired, LoginUnchecked, ModelQuotaExhausted, QuotaExhausted, QwenBlocked, QwenError,
    RateLimited, TransportError, UploadQuotaExhausted, WrongLogin, classify,
)
from ..fallback import SendBudget
from ..identity import computer_name
from ..local import devices, pair_store, pairing
from ..model_info import context_for, overrides_from, prompt_cap, prompt_chars
from ..nodes import store, wire
from ..projects import ProjectRef
from ..providers import scope as provider_scope
from ..providers.errors import ProviderError
from ..providers.registry import _slot
from ..rotation import CAPTCHA, Ask, Member, why_not
from ..send_log import SENDS
from ..settings import get_settings
from ..signin import SIGNINS, SignIn
from . import accounts_api, eventlog, moving, node_code, node_projects, node_tools, shared

__all__ = ["MAX_TURNS", "Peer", "Call", "peer", "revoked", "see_default", "close"]

log = logging.getLogger("qwen_proxy.server")

MAX_TURNS = 4  # for all mains together: the listener takes 32 connections, and the person here wants to use Qwen too
LOOK_SECONDS = 1.0  # how often a running turn asks whether it is still granted
BEAT_SECONDS = 10.0
TICK_SECONDS = 0.25
STUCK_SECONDS = 60.0  # a main that takes nothing for this long is gone
ESTIMATE_SECONDS = 60.0  # they are read from sends.db, and a main asks for the state every few seconds
LOGIN_SECONDS = 5.0  # how often the default Chrome is asked who is signed in in it. Only a new login is a question to Qwen
LOGIN_WAIT = 1.0
_ENDS = (DoneEvent, wire.CodeDone, wire.ToolResult, ErrorEvent)
# What this computer itself says, before a send; ``wire`` never lets one move a turn after it.
_NODE_ERRORS = (wire.NodeRevoked, wire.NodeBusy, wire.NodeSignedOut, wire.NodeUnavailable, wire.NodeReserve, wire.NodeUnverified,
                wire.NodeTools)
_LIMITS = (QuotaExhausted, ModelQuotaExhausted, UploadQuotaExhausted)


class _Gone(Exception):
    """The main does not read any more."""


@dataclass(frozen=True)
class Peer:
    """A paired main that asks. ``name``: what it is called here."""

    app: FastAPI
    pair: str
    name: str
    token: str = field(repr=False)


def _peer_of(app: FastAPI, token: str) -> Peer:
    digest = pairing._digest(token)
    for row in pair_store.read()["inbound"]:
        if hmac.compare_digest(row["digest"], digest):
            return Peer(app, row["id"], row["name"], token)
    raise devices.forbidden()


def _private(app: FastAPI, token: str) -> tuple[str, ...]:
    return tuple(filter(None, (token, app.state.ui.token, app.state.providers.local.api_key)))


def _holds(value: Any, private: tuple[str, ...]) -> bool:
    left = [value]
    while left:
        item = left.pop()
        if isinstance(item, str):
            if any(key in item for key in private):
                return True
        elif isinstance(item, dict):
            left += [*item, *item.values()]
        elif isinstance(item, list):
            left += item
    return False


# ---------------------------------------------------------------------------
# What runs


class Node:
    """The turns and tool calls of mains that run in one app, and the chats they had."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.calls: set[Call] = set()
        self.signins: dict[store.Account, tuple[str, SignIn]] = {}  # the pair that asked for the latest one
        self.making = asyncio.Lock()  # a project for a main: two turns at once must not make two
        self._caches: dict[tuple[str, str], tuple[store.GrantedAccount, Any, ChatCache]] = {}  # by pair and account
        self._estimates: tuple[float, list[dict[str, Any]]] | None = None
        self._seeing: tuple[float, asyncio.Future[None]] | None = None
        self._forget: Callable[[], None] | None = None

    @property
    def closed(self) -> bool:
        return self.app.state.shared_turns is None or not get_settings().ui

    def check_open(self) -> None:
        if self.closed:
            raise wire.NodeUnavailable("Neura is stopping on that device")

    def listen(self) -> None:
        if self._forget is None:
            loop = asyncio.get_running_loop()

            def told(pair: str) -> None:  # in the thread that wrote the grant
                with contextlib.suppress(RuntimeError):  # that loop is closed
                    loop.call_soon_threadsafe(self.revoked, pair)

            self._forget = store.on_revoke(told)

    def revoked(self, pair: str) -> None:
        for call in self.calls:
            if call.peer.pair == pair:
                call.look()
        self.spawn(node_tools.revoked(pair))
        self.spawn(self._forget_chats(pair))

    def spawn(self, work: Any) -> None:
        """In the background, until the server's shutdown."""
        turns = self.app.state.shared_turns
        if turns is None:
            work.close()
            return
        task = asyncio.ensure_future(work)
        turns.add(task)
        task.add_done_callback(turns.discard)
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    def close(self) -> None:
        if self._forget is not None:
            self._forget()
            self._forget = None
        self._caches.clear()

    def cache(self, found: store.GrantedAccount, web: Any) -> ChatCache:
        """Apart from the person's own chats and from those of other mains: each continues only what it began, under the same grant and
        with the same login. What is deleted or forgotten here is told to it through the account's own cache."""
        for key, (_, of, _) in list(self._caches.items()):
            if of is not DEFAULT_WEB and RUNTIMES._web.get(key[1]) is not of:
                del self._caches[key]  # the account was removed
        held = self._caches.get((found.pair, found.id))
        if held is None or held[0] != found or held[1] is not web:
            held = self._caches[found.pair, found.id] = found, web, web.cache.apart()
        return held[2]

    async def _forget_chats(self, pair: str) -> None:
        for key, held in list(self._caches.items()):
            if key[0] == pair:
                try:
                    await asyncio.to_thread(store.still, held[0])
                except wire.NodeRevoked:
                    if self._caches.get(key) is held:
                        del self._caches[key]
                except AccountDisabled:
                    pass  # switched off, and granted all the same

    def read_first(self, web: Any, backend: ChatBackend) -> None:
        """What a first use of the account reads: its models, switches and limits."""
        from .app import _first_use

        if getattr(web, "unread", False) or not web.live.entries():
            if web is not DEFAULT_WEB:
                web.unread = False
            self.spawn(_first_use(backend))

    def signing_in(self, grant: store.Grant, kind: str, account: str) -> bool:
        """Whether a grant to manage is void only because a sign-in that this main asked for is not confirmed: a Qwen Code one takes
        the old login's confirmation away first. The main may see, cancel and repeat that sign-in, and nothing else."""
        asked = self.signins.get((kind, account))
        return ((kind, account) in grant.manage.void and asked is not None and asked == (grant.pair, SIGNINS.get(account))
                and store.login_of(kind, account) is None)

    async def estimates(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if self._estimates is None or now - self._estimates[0] >= ESTIMATE_SECONDS:
            try:
                rows = (await asyncio.to_thread(SENDS.estimates))["rows"]
            except Exception as exc:  # the rest of the state does not need them
                log.warning("the shares of the limits could not be read for a paired device: %s", type(exc).__name__)
                rows = []
            self._estimates = now, rows
        return self._estimates[1]

    async def see_default(self) -> None:
        """Look who is signed in in the default Chrome, if it runs, and note it. A login can change there without Neura, and what was
        given is only given for the one it was. Waits for it a moment; it goes on by itself."""
        now = time.monotonic()
        if self._seeing is None or self._seeing[1].done() and now - self._seeing[0] >= LOGIN_SECONDS:
            if self.app.state.shared_turns is None:
                return
            self._seeing = now, asyncio.ensure_future(self._see())
            self.app.state.shared_turns.add(self._seeing[1])
            self._seeing[1].add_done_callback(self.app.state.shared_turns.discard)
        await asyncio.wait({self._seeing[1]}, timeout=LOGIN_WAIT)

    async def _see(self) -> None:
        only = RUNNING_ONLY.set(True)
        DEFAULT_WEB.watched = True
        try:
            if not get_settings().browser or DEFAULT_WEB.signing_in:
                return
            transport = (await self.app.state.shared_backend()).transport
            if isinstance(transport, BrowserTransport) and transport.account is DEFAULT_WEB and await transport.running():
                DEFAULT_WEB.switches.logged_in = await transport.logged_in()
        except Exception as exc:  # what was known before counts on
            log.debug("the default account's Chrome could not say who is signed in: %s", type(exc).__name__)
        finally:
            DEFAULT_WEB.watched = False
            RUNNING_ONLY.reset(only)

    @contextlib.contextmanager
    def running(self, call: Call, **about: Any) -> Iterator[eventlog.RequestSummary]:
        """Count the call as a request of this server, so that a removal of its account, a restart, an update and the shutdown see
        it, before it waits for anything."""
        self.check_open()
        turn = call.op != "tool"
        if turn and sum(c.op != "tool" for c in self.calls) >= MAX_TURNS:
            raise wire.NodeBusy("that device answers as many turns for others as it takes at once")
        registry, turns, task = self.app.state.providers, self.app.state.shared_turns, asyncio.current_task()
        with contextlib.ExitStack() as stack:
            if turn:
                try:
                    stack.enter_context(_slot(registry.adapters["qwen"], registry.choices.qwen_concurrency))
                except ProviderError:
                    raise wire.NodeBusy("that device answers as many turns as it takes at once") from None
            turns.add(task)
            stack.callback(turns.discard, task)
            self.calls.add(call)
            stack.callback(self.calls.discard, call)
            requests = eventlog.REQUESTS
            row = eventlog.RequestSummary(uuid.uuid4().hex[:12], eventlog._iso(time.time()),
                                          f"node {'turn' if turn else 'tool'} from {call.peer.name}", stream=True, **about)
            stack.callback(eventlog._CURRENT.reset, eventlog._CURRENT.set(row))
            stack.callback(timing.CURRENT.reset, timing.CURRENT.set(row.timing))
            requests.begin(row)
            requests.running += 1
            try:
                yield row
            except asyncio.CancelledError:
                row.status, row.error = 499, row.error or "the main left"
                raise
            finally:
                row.status = row.status or 200
                row.duration_ms = int((time.monotonic() - row.started) * 1000)
                row.chat = row.chat or ("new" if row.chat_id else "none")
                requests.running -= 1
                requests.add(row)
                if (line := eventlog.timing_line(row)) is not None:
                    log.info("%s", line)


def _node(app: FastAPI) -> Node:
    found = getattr(app.state, "node_peer", None)
    if found is None:
        found = app.state.node_peer = Node(app)
    return found


def revoked(app: FastAPI, pair: str) -> None:
    """Something was taken from the pair, or it is gone: what runs for it asks now whether it may go on."""
    if getattr(app.state, "node_peer", None) is not None:
        app.state.node_peer.revoked(pair)


async def see_default(app: FastAPI) -> None:
    await _node(app).see_default()


async def close(app: FastAPI) -> None:
    """The server's shutdown, which has cancelled the turns itself (``shared_turns``)."""
    if getattr(app.state, "node_peer", None) is not None:
        app.state.node_peer.close()
        await node_tools.close()


# ---------------------------------------------------------------------------
# One stream


class Call:
    """One turn or tool call, answered with a stream. ``found``: the grant of the turn's account, None for a tool call.
    ``preface``: what a new conversation begins with, when the tools of its run ran elsewhere before. ``posted``: how many sends, or
    runs of the tool, the main was told of."""

    def __init__(self, node: Node, who: Peer, op: str) -> None:
        self.peer = who
        self.op = op
        self.found: store.GrantedAccount | None = None
        self.preface: str | None = None
        self.posted = 0
        self.captcha: captcha.CaptchaState | None = None  # of the turn's account
        self.sends: SendBudget | None = None  # of a web turn, which knows which of its sends went out
        self._node = node
        self._held: list[store.GrantedAccount] = []
        self._private = tuple(key.encode() for key in _private(who.app, who.token))
        self._wake = asyncio.Event()
        self._writing = asyncio.Lock()
        self._output: Send | None = None
        self._ended = False
        self._answered = False
        self._waits = False  # the main was told of a captcha, and not yet that it is over

    def look(self) -> None:
        self._wake.set()

    async def grant(self, right: str, kind: str, account: str, rev: str | None = None, *, server: str | None = None) -> store.GrantedAccount:
        """``store.check`` for this pair. From then on :meth:`still`, and so the look every second, asks for it too. ``rev`` None:
        the revision of now."""
        token = self.peer.token

        def check() -> store.GrantedAccount:
            now = rev
            if now is None:
                granted = store.granted(token)
                now = getattr(granted, right).rev if granted is not None else None
            return store.check(token, right, kind, account, now, server=server)

        found = await asyncio.to_thread(check)
        self._held.append(found)
        return found

    async def still(self) -> None:
        """Raises unless everything the call holds is still granted. To be awaited right before each send and each tool."""
        self._node.check_open()
        if not self._held:
            try:
                await asyncio.to_thread(_peer_of, self.peer.app, self.peer.token)
            except Exception:
                raise wire.NodeRevoked("this device is not paired any more") from None
        for found in list(self._held):
            await asyncio.to_thread(store.still, found)

    async def send(self, event: wire.Frame) -> None:
        """Write one frame; when it returns, the connection has it. A TransportError for one that may not go out."""
        raw = wire.frame(event)
        if any(key in raw for key in self._private):
            raise TransportError("the answer has an access token of that device in it, so it was not sent on")
        async with self._writing:
            if self._ended:
                return
            await self._captcha_over()  # first: the main passes the account over until it knows
            self._ended = isinstance(event, _ENDS)
            if isinstance(event, (wire.Posted, wire.Running)):
                self.posted += 1
            self._answered = self._answered or not isinstance(event, (wire.Accepted, wire.Beat, wire.CaptchaWait, wire.CaptchaOver, wire.Posted))
            await self._write({"type": "http.response.body", "body": raw, "more_body": not self._ended})

    async def _captcha_over(self) -> None:
        """Say so once the captcha was seen gone. ``pending`` tells that later, or of a turn that left: a captcha that is still there is
        not over. With ``_writing`` held."""
        if self._waits and self.captcha is not None and self.captcha.told is None and not self.captcha.blocked:
            self._waits = False
            await self._write({"type": "http.response.body", "body": wire.frame(wire.CaptchaOver()), "more_body": True})

    async def _write(self, message: Message) -> None:
        assert self._output is not None
        try:
            await asyncio.wait_for(self._output(message), STUCK_SECONDS)
        except (asyncio.TimeoutError, OSError):
            raise _Gone from None

    async def answer(self, receive: Receive, output: Send, work: Callable[[], Awaitable[None]]) -> None:
        """The stream: ``work`` with its frames, beats, and how it ended. Whatever ends it early cancels ``work`` first and waits
        until that has closed what it had open."""
        self._output = output
        await self._write({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream; charset=utf-8")]})
        await self.send(wire.Accepted())
        working, watching, telling, leaving = tasks = [
            asyncio.ensure_future(part) for part in (work(), self._watch(), self._tell(), _left(receive))]
        ended: BaseException | None = None
        cancelled = gone = False
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if self._ended:  # the main closes as soon as it has the last frame
                await asyncio.wait({working}, timeout=STUCK_SECONDS)
            elif not working.done():
                ended = watching.exception() if watching.done() else None
                gone = ended is None
        except asyncio.CancelledError:
            cancelled, gone = True, not self._node.closed
            ended = wire.NodeUnavailable("Neura is stopping on that device")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if ended is None and not gone:
            ended = working.exception()
        if isinstance(ended, _Gone):
            gone = True
        if not self._ended and not gone:
            await self._fail(ended)
        if (cancelled or gone) and not self._ended:
            raise asyncio.CancelledError

    async def _fail(self, exc: BaseException | None) -> None:
        if isinstance(exc, ConfigError):
            exc = wire.NodeUnavailable("the accounts of that device cannot be read right now")
        if not isinstance(exc, QwenError):
            log.error("a request of the paired device %s ended with %s", self.peer.name, "no end" if exc is None else type(exc).__name__)
            exc = QwenError("something went wrong on the paired device")
        failed = self._failed(exc)
        eventlog.note_error(failed.error)
        eventlog.note(status=classify(failed.error).http_status)
        log.info("a request of the paired device %s was not answered: %s", self.peer.name, exc.message)
        with contextlib.suppress(_Gone):
            try:
                await self.send(failed)
            except QwenError:  # not even that text may go out
                await self.send(wire.Failed(TransportError("the paired device failed"), failed.sent))

    def _failed(self, exc: QwenError) -> wire.Failed:
        """Whether it can have been taken. An error that says it never went out speaks for its own send, not for an earlier one."""
        if type(exc) is CaptchaRequired:  # its text says which kind of captcha it is
            exc = copy(exc)
            exc.message = "a captcha waits for the person at that device"
        went = exc.posted and getattr(exc, "sent", True)
        if self.sends is not None:
            sent = self.posted > 0 and self.sends.posted > 0
        else:
            sent = self.posted > (0 if went else 1)
        if sent and (not went or isinstance(exc, AccountError) and not isinstance(exc, _NODE_ERRORS)):
            # An AccountError would send the turn to the next account too.
            what = "the tool may have run" if self.op == "tool" else "Qwen may have the turn already"
            return wire.Failed(TransportError(f"{exc.message}; {what}"), True)
        return wire.Failed(exc, sent)

    async def _watch(self) -> None:
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), LOOK_SECONDS)
            self._wake.clear()
            await self.still()

    async def _tell(self) -> None:
        """The beats, and whether a captcha waits for the person here. Apart from :meth:`_watch`, which a main that reads slowly must
        not hold up."""
        loop = asyncio.get_running_loop()
        beat = loop.time() + BEAT_SECONDS
        while True:
            await asyncio.sleep(TICK_SECONDS)
            async with self._writing:
                state = self.captcha
                if not self._ended:
                    await self._captcha_over()
                    if not (self._waits or self._answered) and state is not None and state.pending and state.told is not None:
                        self._waits = True
                        waits = wire.CaptchaWait(state.since or time.time(), time.time() + max(0.0, state.remaining()))
                        await self._write({"type": "http.response.body", "body": wire.frame(waits), "more_body": True})
            if loop.time() >= beat:
                beat = loop.time() + BEAT_SECONDS
                await self.send(wire.Beat())


async def _left(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


class _Stream(Response):
    """The answer to ``turn``, ``code`` and ``tool``. A refusal before it begins is a JSON object."""

    def __init__(self, who: Peer, asked: wire.NodeTurn | wire.CodeTurn | wire.ToolRequest) -> None:
        super().__init__()
        self.who, self.asked = who, asked

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        call: Call | None = None
        try:
            node, asked = _node(self.who.app), self.asked
            op = {wire.NodeTurn: "turn", wire.CodeTurn: "code"}.get(type(asked), "tool")
            call = Call(node, self.who, op)
            if op == "tool":
                about, work = {}, lambda: node_tools.run(call, asked)
            else:
                about, work = await self._turn(call)
            with node.running(call, **about):
                await call.answer(receive, send, work)
        except _Gone:
            return
        except (QwenError, ConfigError) as exc:
            if call is not None and call._output is not None:
                raise
            refusal = exc if isinstance(exc, QwenError) else wire.NodeUnavailable("the accounts of that device cannot be read right now")
            await JSONResponse(wire.error_reply(refusal))(scope, receive, send)

    async def _turn(self, call: Call) -> tuple[dict[str, Any], Callable[[], Awaitable[None]]]:
        asked = self.asked
        kind = CODE if call.op == "code" else BROWSER
        run = node_code.run if kind == CODE else _web_turn
        call.found = await call.grant("use", kind, asked.account, asked.grant)
        config = (await asyncio.to_thread(accounts.load)).find(asked.account) if asked.account != DEFAULT else None

        async def work() -> None:
            host = asked.host_tools
            agent = ":".join(["node", self.who.pair, *([] if host is None else [host.run])])
            with provider_scope.request_scope(agent, "", None) if asked.scoped else contextlib.nullcontext():
                if host is not None:
                    call.preface = await node_tools.ready(call, host)
                await run(call, asked)

        model = asked.body["model"] if kind == CODE else asked.chat.model
        return {"model": model, "account": asked.account, "account_label": DEFAULT if config is None else config.label,
                "provider": "qwen", "backend": "code" if kind == CODE else "web"}, work


# ---------------------------------------------------------------------------
# A turn on a web account


def _own_words(exc: QwenError) -> QwenError:
    """An error of getting an account ready, before anything went out, as what the main tells apart."""
    said = exc.message
    if isinstance(exc, (*_NODE_ERRORS, *_LIMITS, QwenBlocked, CaptchaRequired, ConversationTooLong, AccountsUnreadable, AccountDisabled)):
        found = exc
    elif isinstance(exc, WrongLogin):
        found = wire.NodeRevoked("another Qwen login is signed in there than the one that was granted")
    elif isinstance(exc, (AccountNotSignedIn, AuthError)):
        found = wire.NodeSignedOut(said)
    elif isinstance(exc, (LoginUnchecked, RateLimited)):
        found = wire.NodeUnverified(said)
    elif isinstance(exc, (AccountError, TransportError)):
        found = wire.NodeUnavailable(said)
    else:
        found = exc
    found.posted = False
    return found


class _Leaves:
    """``captcha.LEAVES`` as the main has it, with ``seconds`` for the person instead of this computer's own settings."""

    def __init__(self, mode: str, seconds: int, sends: SendBudget) -> None:
        self._mode, self.seconds, self._sends = mode, seconds, sends

    def __call__(self, posting: bool) -> str | None:
        return None if self._sends.posted > posting else self._mode


class _Transport:
    """The account's transport for one turn. Each request, those of the project and of the chat's title too, first asks whether the
    turn is still granted, and goes out only with the login that was granted (``BrowserTransport.deleting`` has the page compare it in
    the same step that sends)."""

    def __init__(self, real: BrowserTransport, call: Call) -> None:
        assert call.found is not None
        self._real, self._call, self._identity = real, call, call.found.identity

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    async def ready(self) -> None:
        real = self._real
        try:
            real.account.check_usable()
            if real.account.signing_in:
                raise wire.NodeUnavailable(f"somebody signs in to account {real.account.label} there right now")
            real.deleting.set(None)  # a renewal sends no login, so it would be refused
            if not await real.renew_login():
                raise wire.NodeSignedOut(f"nobody is signed in to account {real.account.label} there")
            await self._call.still()
            real.deleting.set(self._identity)
        except QwenError as exc:
            raise _own_words(exc) from None

    async def fetch_json(self, path: str, payload: dict[str, Any] | None = None, *, method: Any = "POST", token: str | None = None,
                         before_send: Any = None) -> dict[str, Any]:
        await self.ready()
        try:
            return await self._real.fetch_json(path, payload, method=method, token=token, before_send=before_send)
        finally:
            self._real.deleting.set(None)

    async def create_chat(self, **about: Any) -> str:
        from ..chat_log import CREATOR

        await self.ready()
        try:
            made = await self._real.create_chat(**about)
        finally:
            self._real.deleting.set(None)
        CREATOR.set(self._identity)
        return made

    async def stream(self, path: str, payload: dict[str, Any], *, token: str | None = None) -> AsyncIterator[str]:
        await self.ready()
        await self._call.send(wire.Posted(payload["model"]))
        chunks = self._real.stream(path, payload, token=token)
        try:
            async for chunk in chunks:
                yield chunk
        finally:
            self._real.deleting.set(None)
            await chunks.aclose()


class _Client(QwenClient):
    """Never another model than the one asked for, also not for the summary of a chat that got too long."""

    def create_chat(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return super().create_chat(replace(request, fallback=False))


async def _account_ready(call: Call, turn: wire.NodeTurn) -> tuple[Any, _Client, _Transport]:
    """The turn's account with its Chrome running, the granted login in it, and nothing known that keeps it from answering."""
    app, found = call.peer.app, call.found
    assert found is not None
    config = (await asyncio.to_thread(accounts.load)).enabled(found.id) if found.id != DEFAULT else None
    web = DEFAULT_WEB if config is None else RUNTIMES.web(config)
    web.check_usable()
    call.captcha = web.captcha
    if web is DEFAULT_WEB:
        backend = await app.state.shared_backend()
    else:
        web.unread = web.unread or not web.started
        backend = web.client()
    real = backend.transport
    if not isinstance(real, BrowserTransport) or real.account is not web:
        raise wire.NodeUnavailable("the account uses an API key and no Chrome there")
    member = Member(found.id, web.label, runtime=web)
    files = turn.chat.all_files and any(map(moving._binary, moving._parts(turn.chat.messages)))
    trouble = why_not(member, Ask(turn.chat.model, new_file=files))
    if trouble is not None and trouble.event != CAPTCHA:
        raise trouble.error
    await _person(member, *turn.captcha)

    async def opened(member: Member) -> None:
        await moving.open_account(member, backend)

    await moving.usable(member, app.state.shared_backend, opened)
    transport = _Transport(real, call)
    captcha.AGAIN.set(transport.ready)
    await transport.ready()
    if await real.shared_owner() != found.identity:
        raise WrongLogin("another login")
    client = _Client(transport, account=None if web is DEFAULT_WEB else web)
    client._background = getattr(backend, "_background", client._background)  # the shutdown ends what is left of the turn
    _node(app).read_first(web, backend)
    return web, client, transport


async def _person(member: Member, mode: str, seconds: int) -> None:
    """A captcha that was there before the turn: nothing is sent into it. ``never`` goes on as a turn of this computer does."""
    state = member.runtime.captcha
    if not state.pending or mode == "never":
        return
    solved = False
    if mode == "wait":
        with shared.waiting_for_person(member.id), waits.person():
            solved = await state.until_solved(time.monotonic() + min(seconds, waits.person_left(moves=False)))
    if (blocked := captcha.block_error(state)) is not None:
        blocked.sent = False
        raise blocked
    if not solved:
        error = CaptchaRequired(f"a captcha waits for the person there, in the Chrome of account {member.label}")
        error.taken = False
        raise error


async def _web_turn(call: Call, turn: wire.NodeTurn) -> None:
    await asyncio.to_thread(check_messages, turn.chat.messages)
    waits.begin(True)
    sends = call.sends = SendBudget(limit=turn.sends)
    captcha.LEAVES.set(None if turn.captcha[0] == "never" else _Leaves(*turn.captcha, sends))
    name = turn.project[0] if turn.project is not None else ""
    provider_scope.bind_turn(turn.chat.model, turn.chat.chat_type, turn.chat.tools, turn.chat.messages, project=name)
    try:
        web, client, transport = await _account_ready(call, turn)
        placed = moving.Placed()
        if turn.project is not None:
            assert call.found is not None
            copy_here = node_projects.Copy(name, call.found, web.projects, transport, _node(call.peer.app).making)
            placed = await moving.place(ProjectRef(name, None, "suffix", True), turn.project[1],
                                        moving.Carried(*turn.carried) if turn.carried is not None else None, client, None, web.id, copy_here)
    except QwenError as exc:
        raise _own_words(exc) from None

    async def carry() -> Any:
        return turn.handoff

    preface = [text for text in (call.preface, placed.carried.instruction if placed.carried is not None else None) if text]
    chat = replace(turn.chat, account=web.id, project_id=placed.id, sends=sends, preface="\n\n".join(preface) or None,
                   carry=carry if turn.handoff is not None else None)
    if chat.all_files and turn.handoff is None:  # as moving._address: a project adds its instruction to the prompt
        size, most = new_chat_chars(chat) + prompt_chars(placed.instruction), prompt_cap(chat.model, web.live, get_settings())
        if size > most:
            raise ConversationTooLong(f"the conversation is too long for account {web.label} (about {size} of at most {most} characters)")
    cache, renewed = _node(call.peer.app).cache(call.found, web), False
    while True:
        events, began = cache.chat(chat, client), False
        try:
            with waits.answering():
                async for event in events:
                    began = True
                    await _pass_on(call, turn, event)
                    if isinstance(event, _ENDS):
                        return
            return
        except AuthError as exc:  # as app._turn_events
            if began or renewed or isinstance(exc, (KeyExpired, AccountError)) or not await transport.renew_login():
                raise
            renewed = True
        finally:
            await events.aclose()


async def _pass_on(call: Call, turn: wire.NodeTurn, event: StreamEvent) -> None:
    if isinstance(event, UsageEvent):
        eventlog.note(tokens={"prompt": event.input_tokens, "completion": event.output_tokens})
    elif isinstance(event, DoneEvent):
        eventlog.note(chat_id=event.conversation_id, model_used=event.model)
    elif isinstance(event, ToolCallsEvent) and turn.host_tools is not None:
        node_tools.emitted(call, turn.host_tools, event.calls)  # before the main can ask for one
    if isinstance(event, ErrorEvent):
        eventlog.note_error(event.error)
        event = call._failed(event.error)
    await call.send(event)


# ---------------------------------------------------------------------------
# The state of what is granted


def _name() -> str:
    name = computer_name()[:64].strip()
    return name if name and name.isprintable() else "My device"


def _signin_state(account: str) -> wire.SignInState | None:
    found = SIGNINS.get(account)
    return None if found is None else wire.SignInState(found.state, found.reason)


def _estimated(rows: list[dict[str, Any]], account: str) -> tuple[wire.Estimate, ...]:
    return tuple(wire.Estimate(row["model"], None if row["used_pct"] is None else tuple(row["used_pct"]), row["at_least"], row["confidence"])
                 for row in rows if row["account"] == account and wire._MODEL.fullmatch(row["model"]))


def _web_row(app: FastAPI, account: str) -> dict[str, Any]:
    web = DEFAULT_WEB if account == DEFAULT else RUNTIMES._web.get(account)
    if web is None:  # nothing used it yet, and nothing is started to say more
        return {}
    backend = (app.state.backend or existing_backend()) if web is DEFAULT_WEB else web.client() if web.started else None
    limits = [wire.Limit(*limit) for limit in web.usage.limits() if limit[1] is None or wire._MODEL.fullmatch(limit[1])]
    if blocked := web.captcha.snapshot().get("blocked"):
        limits.append(wire.Limit("block", None, blocked["since"], blocked["until"]))
    overrides, models = overrides_from(get_settings()), []
    for model, entry in web.live.entries().items():
        if wire._MODEL.fullmatch(model):
            size = context_for(model, entry, overrides=overrides)
            models.append(wire.Model(model, size.context, size.max_output))
    return {"signed_in": web.switches.logged_in, "running": accounts_api._running(web, getattr(backend, "transport", None)),
            "captcha": web.captcha.pending, "limits": tuple(limits), "models": tuple(models)}


def _code_row(app: FastAPI, config: Any, known: accounts.Accounts, login: str | None) -> dict[str, Any]:
    # Refreshed, as a main sends nothing automatic while the weekly limit is not known.
    if config is None:
        runtime = RUNTIMES.shared_code
        node_code.refresh(runtime, getattr(app.state.backend or existing_backend(), "transport", None))
        if login is None or runtime.login != login:  # its limits are nobody's business
            return {"signed_in": runtime.route.auth.load() is not None}
    else:
        runtime = RUNTIMES._code_of(config, known)
        if config.enabled:
            node_code.refresh(runtime)
    return {"signed_in": runtime.route.auth.load() is not None, "limits": node_code.limits(runtime),
            "weekly_left_pct": node_code.weekly_left(runtime)}


def _granted_state(node: Node, who: Peer) -> tuple[store.Grant | None, tuple[store.Account, ...], accounts.Accounts]:
    """The grant, what may be managed, and the accounts."""
    try:
        known = accounts.load()
    except ConfigError:
        return None, (), accounts.Accounts()
    grant = store.granted(who.token)
    if grant is None:
        return None, (), known
    return grant, (*grant.manage.items, *(i for i in grant.manage.void if node.signing_in(grant, *i))), known


async def _status(node: Node, who: Peer) -> dict[str, Any]:
    """Only what is granted. No Chrome is started for it, and it waits for no answer of Qwen's for longer than a moment."""
    login = RUNTIMES.shared_code.login  # before the grant is read: another one that comes meanwhile is not the granted one
    rows, estimates = [], await node.estimates()
    grant, manage, known = await asyncio.to_thread(_granted_state, node, who)
    # Also when it is void: the login it was given for can be back.
    if grant is not None and (BROWSER, DEFAULT) in (*grant.use.items, *grant.use.void, *grant.manage.items, *grant.manage.void):
        await node.see_default()
        grant, manage, known = await asyncio.to_thread(_granted_state, node, who)
    configs = {account.id: account for account in known}
    now, busy = time.time(), len(node.calls)
    if grant is None:
        return wire.status_reply(_name(), (), now=now, busy=busy)
    revs = {"use": grant.use.live, "manage": grant.manage.rev if manage else None}
    for kind, account in dict.fromkeys((*grant.use.items, *manage)):
        config = configs.get(account)
        row = wire.NodeAccount(account, kind, DEFAULT if config is None else config.label, (kind, account) in grant.use.items,
                               (kind, account) in manage, enabled=None)
        try:
            about = _web_row(who.app, account) if kind == BROWSER else _code_row(who.app, config, known, login)
            full = replace(row, enabled=config is None or config.enabled,
                           signin=None if (kind, account) == (CODE, DEFAULT) else _signin_state(account),  # that id is the browser's there
                           estimate=_estimated(estimates, account) if kind == BROWSER else (), **about)
            wire.status_reply(_name(), [full], now=now, **revs)
            row = full
        except Exception as exc:  # as unknown: the others are still there, and nothing is sent to this one
            log.warning("the state of account %s could not be told to a paired device: %s", row.label, type(exc).__name__)
        rows.append(row)
    return wire.status_reply(_name(), rows, now=now, busy=busy, tools=grant.tools.live,
                             servers=grant.tools.items if grant.tools.live else (), **revs)


# ---------------------------------------------------------------------------
# Management


def _account_of(known: accounts.Accounts, kind: str, account: str) -> Any:
    """The account of that kind; None for the default browser one alone. An id says too little: "default" is of both kinds."""
    if (kind, account) == (BROWSER, DEFAULT):
        return None
    found = next((a for a in getattr(known, kind) if a.id == account), None)
    if found is None:
        raise wire.NodeUnavailable("the account is not on that device any more")
    return found


def _allowed(who: Peer, asked: wire.ManageRequest) -> None:
    store.check(who.token, "manage", asked.kind, asked.account, asked.grant)


def _may_sign_in(node: Node, who: Peer, asked: wire.ManageRequest) -> None:
    try:
        _allowed(who, asked)
    except wire.NodeRevoked:
        grant = store.granted(who.token)
        if grant is None or asked.grant != grant.manage.rev or not node.signing_in(grant, asked.kind, asked.account):
            raise


def _change(who: Peer, asked: wire.ManageRequest) -> None:
    def edit(known: accounts.Accounts) -> accounts.Accounts:
        return account_changes.edited(known, _account_of(known, asked.kind, asked.account).id, enabled=asked.action == "enable")

    _allowed(who, asked)
    try:
        account_changes.change(edit)
    except (ConfigError, OSError):
        raise AccountConflict("the accounts of that device could not be changed right now") from None


async def _manage(node: Node, who: Peer, asked: wire.ManageRequest) -> dict[str, Any]:
    if (asked.kind, asked.account) == (CODE, DEFAULT):
        raise wire.NodeRevoked("the default Qwen Code login of that device can be used from others, not managed")
    if asked.action not in ("signin", "cancel_signin"):
        await asyncio.to_thread(_change, who, asked)
        log.info("paired device %s: %s %s", who.name, asked.action, asked.account)
        return wire.manage_reply()
    await asyncio.to_thread(_may_sign_in, node, who, asked)
    if asked.action == "cancel_signin":
        if SIGNINS.waits(asked.account) and node.signins.get((asked.kind, asked.account)) != (who.pair, SIGNINS.get(asked.account)):
            raise wire.NodeRevoked("that sign-in was not started from this device, so it can only be cancelled where it was")
        await SIGNINS.cancel(asked.account)
    else:
        known = await asyncio.to_thread(accounts.load)
        account = _account_of(known, asked.kind, asked.account)

        def signed_in(web: Any, backend: ChatBackend) -> None:
            shared.STARTS.forget(asked.account)
            node.read_first(web, backend)

        before = SIGNINS.get(asked.account)
        begun = await accounts_api.start_sign_in(known, account, who.app.state.shared_backend,
                                                 lambda: who.app.state.backend or existing_backend(), signed_in, asked_by=who.name)
        if begun is not before:
            node.signins[asked.kind, asked.account] = who.pair, begun
    log.info("paired device %s: %s %s", who.name, asked.action, asked.account)
    return wire.manage_reply(_signin_state(asked.account))


# ---------------------------------------------------------------------------


async def peer(app: FastAPI, token: str, body: dict[str, Any]) -> Response:
    """Answer ``{"node": …}`` of the pair that ``token`` belongs to. A malformed request is an InvalidRequest without more words."""
    def read() -> tuple[Peer, Any]:
        if _holds(body, _private(app, token)):
            raise devices.forbidden()
        return _peer_of(app, token), wire.parse(body)

    try:
        who, asked = await asyncio.to_thread(read)
    except wire.NodeVersion:
        return JSONResponse(wire.version_reply())
    node = _node(app)
    node.listen()
    links = wire.AskRequest, wire.BackRequest, wire.LeaveRequest
    if not isinstance(asked, (wire.StatusRequest, wire.ManageRequest, wire.RunEnd, *links)):
        return _Stream(who, asked)
    try:
        node.check_open()
        if isinstance(asked, wire.StatusRequest):
            return JSONResponse(await _status(node, who))
        if isinstance(asked, wire.ManageRequest):
            return JSONResponse(await _manage(node, who, asked))
        if isinstance(asked, links):
            from . import link_api

            return JSONResponse(await link_api.op(app, who, asked))
        await node_tools.end(who, asked.run)
        return JSONResponse(wire.manage_reply())
    except QwenError as exc:
        return JSONResponse(wire.error_reply(exc))
    except ConfigError:
        return JSONResponse(wire.error_reply(wire.NodeUnavailable("the accounts of that device cannot be read right now")))
