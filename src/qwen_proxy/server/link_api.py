"""Linking two computers: the listener in the WireGuard network that another Neura finds and asks, what the person here answers, and
asking another one.

Public API: mount, start, stop, add_routes, waiting, confirming, wanted, op, leave, revoked.

Nobody gets a permission without a click on this computer's own dashboard (``_direct_dashboard``). A new computer is known by the
number that both show (``local.link``): the one that is asked compares it before it allows, and the one that asks before it sends
anything or gives its own accounts in return. Two that are paired already know each other by the certificate and the token, so
they compare nothing. A permission is for the logins the person saw. It is an ordinary pairing with an ordinary grant.

What a request or a link needs until it is answered (random values, the token that is handed over once) is only in memory: after a
restart the other side asks again. Everything here waits for another computer or for a file between two looks at a link, and it can be
cancelled meanwhile: ``_Out.over`` is set at once and asked for after each wait, and ``page.change_link`` never brings a row back. No token, login or certificate is in an answer of these routes or in the log.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse

from ..account_runtime import DEFAULT_CODE, DEFAULT_WEB
from ..accounts import BROWSER, CODE, DEFAULT
from ..errors import InvalidRequest, QwenError, TransportError
from ..local import devices, link, pair_network, pair_store, pairing
from ..local.link import Deadline, LinkError
from ..nodes import client, page, places, store, wire
from ..nodes.wire import NodeRevoked, NodeUnavailable, NodeVersion, is_account
from ..providers.errors import ProviderError
from ..settings import get_settings
from . import device_api, link_ports, node_peer, nodes_api, pair_api
from .local_api import _direct_dashboard

__all__ = ["mount", "start", "stop", "add_routes", "waiting", "confirming", "wanted", "op", "leave", "revoked"]

log = logging.getLogger("qwen_proxy.server")

_PATH = "/ui/api/link"
_MAX_BODY = 64 * 1024
LOOK_SECONDS = 5.0       # how often the network is looked at: an address can go to another interface
WAIT_SECONDS = 2.0       # between two questions whether a new computer was allowed
ASK_SECONDS = 5.0        # the same of a paired one
MISSING_SECONDS = 30.0   # and about a kind of account that it did not give
OP_SECONDS = 10.0
LEAVE_SECONDS = 3.0
STOP_SECONDS = 1.0
FOUND_SECONDS = 30.0
KEY_SECONDS = 600.0
CANCEL_SECONDS = 60.0    # after a link was made, one that is cancelled is undone
SILENCE_SECONDS = 24 * 3600
_KINDS = (BROWSER, CODE)
_DEFAULTS = tuple((kind, DEFAULT) for kind in _KINDS)
_MINE = ("/hello", "/ask", "/wait", "/cancel", "/back", "/prove")

_SIGN_IN = "Sign in to Qwen here first."
_NO_CODE = "Not logged in here."
_OFF = "Switched off here."
_NOTHING_FOUND = ("No other computer found. On the other computer: start Neura, update it, connect WireGuard, and let it through the "
                  "firewall. Or use a code.")
_NOT_CONNECTED = "WireGuard is not connected on this computer."
_CHANGED = "The WireGuard connection is not the one you confirmed. Connect that one, or confirm this one."
_FLOODED = ("Too many computers asked to be linked, so new requests are not shown for now. Computers that are linked already are not "
            "affected. To link one now, use a code.")


def _error(code: str, message: str, status: int) -> ProviderError:
    return ProviderError(code, message, status)


def _gone() -> ProviderError:
    return _error("link_gone", "That request is over. Ask again from the other computer.", 404)


def _no_network() -> ProviderError:
    return _error("link_no_network", "Neura does not know your WireGuard network yet.", 409)


def _unreachable(where: str, more: str = "") -> ProviderError:
    return _error("link_unreachable", f"Nothing answered at {where}. Start Neura there, update it, and connect WireGuard.{more}", 502)


def _not_routed(where: str) -> str:
    return f"This computer does not send {where} through WireGuard. Check AllowedIPs in its WireGuard settings, or use a code."


def _old(name: str) -> ProviderError:
    return _error("link_old", f"Update Neura on {name}, then choose Link again.", 409)


def _busy(name: str) -> ProviderError:
    return _error("link_busy", f"{name} already has a request waiting.", 409)


def _spaced(number: str) -> str:
    return f"{number[:3]} {number[3:]}"


def _missing_note(name: str, kind: str, why: str) -> str:
    if why == "not_allowed":
        return f"{name} does not let this computer use this account."
    if why == "not_confirmed":
        return f"Not allowed yet. On {name}, choose Allow it too."
    todo = ("Log in there (Overview → Log in to Qwen Code)" if kind == CODE else "Sign in there (Accounts → Sign in)")
    return f"Not logged in on {name}. {todo}, then choose Allow it too there."


@dataclass(eq=False)
class _Out:
    """A link that waits. ``row``: as the page shows it. ``known``: its certificate is that of a computer that was linked before.
    ``logins``: whose accounts the person offered in return, asked when he did. ``reply``: what the other side gave, until
    the person here said that the numbers are the same. ``lets``: this is no question of ours: the computer with this request, or
    this pairing, was let in and was told that we want the same. ``saved``: the row in the file, ``filed``: from then on it is only
    changed there. ``over``: cancelled, and nothing of it is shown, used or given any more, whatever still runs. ``taking``: held while
    its accounts are saved here. ``took``: those that were not here before, ``gave``: the pairing that lets the other computer in."""

    row: page.Link
    address: str = ""
    port: int = 0
    pin: str = field(default="", repr=False)
    wire: str = field(default="", repr=False)
    nonce: str = field(default="", repr=False)
    known: bool = False
    logins: asyncio.Task[dict[store.Account, str | None]] | None = field(default=None, repr=False)
    reply: dict[str, Any] | None = field(default=None, repr=False)
    back: bool = False
    lets: link.Request | str | None = None
    until: Deadline = field(default_factory=lambda: Deadline(link.REQUEST_SECONDS))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    saved: page.Link | None = None
    filed: bool = False
    over: bool = False
    taking: asyncio.Lock = field(default_factory=asyncio.Lock)
    took: tuple[str, ...] = ()
    gave: str | None = None


@dataclass(frozen=True)
class _Back:
    """The computer that wants the accounts here in return. ``wire`` and ``nonce``: of the question it allowed, for a new one."""

    device: str
    address: str
    port: int
    pin: str = field(repr=False)
    wire: str = field(default="", repr=False)
    nonce: str = field(default="", repr=False)


def _give(pair: str, logins: Mapping[store.Account, str], manage: bool) -> None:
    """Add the accounts to what the pairing may use, each for the login the person saw. In a thread."""
    held = store.grants(pair) or store.Grant(pair)
    now = {account: store.login_of(*account) for account in {*held.use.items, *held.manage.items, *logins}}
    if any(now[account] != login for account, login in logins.items()):
        raise devices.stale()
    # Read after the logins: what another login voided is left out, and is never granted anew without being named.
    before = store.grants(pair) or store.Grant(pair)
    use = dict.fromkeys([*(a for a in before.use.items if a in now), *logins])
    managed = dict.fromkeys([*(a for a in before.manage.items if a in now), *(a for a in logins if manage and a != (CODE, DEFAULT))])
    store.set_grant(pair, use=use, manage=managed, tools=before.tools.items, expected=before.expected, logins=now)


class Links:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.inbox = link.Inbox()
        self.rates = link.Rates()
        self.tunnel: link.Tunnel | None = None  # where the listener is
        self.wants: link_ports.Port | None = None  # where it should be, also while another program has the port
        self.pin = ""
        self.problem = ""
        self._listener: pair_network.Listener | None = None
        self._changed = asyncio.Event()
        self._placing = asyncio.Lock()
        self._answering = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._out: dict[str, _Out] = {}
        self._done: dict[str, tuple[float, _Out]] = {}  # linked just now: the page can still show Cancel
        self._unused: dict[str, tuple[str, Deadline]] = {}  # by digest of the key: pairings nobody came with yet
        self._first: dict[str, str] = {}                # and those that came once
        self._owed: set[str] = set()                    # and those that could not be taken back yet
        self._looked = -LOOK_SECONDS                    # when the default Chrome was asked who is signed in
        self._giving: dict[str, str] = {}               # by digest: to which certificate a key is being given in return
        self.tries = link.Tries()
        self._keys: dict[str, tuple[float, link.Found, str | None]] = {}
        self._found: tuple[float, link.Tunnel, asyncio.Task[list[link.Found] | None]] | None = None
        self._before: dict[str, set[str]] = {}   # by pairing: kinds that could not be allowed although somebody was signed in
        self._refused: dict[str, set[str]] = {}  # and those the person left out
        self._running = False

    @property
    def pairs(self) -> pairing.Pairing:
        found = self.app.state.pairing
        if found is None:
            raise _error("pairing", "Device pairing unavailable.", 503)
        return found

    # -- the listener ------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        self._running = True
        held = await asyncio.to_thread(page.read)
        self.tries = link.Tries(held.tries)
        if held.unused:
            try:
                await self._read_unused(held.unused)
            except ProviderError as exc:  # then nobody gets in either
                log.warning("the pairings that nobody used yet could not be read: %s", exc.message)
        for row in held.links:
            if row.state in ("waiting", "confirm"):
                out = _Out(row, saved=row, filed=True)
                if row.state == "waiting" and row.device is not None:
                    self._follow(out)
                else:
                    await self._end(out, "expired", f"No answer from {row.name}.")
        self._spawn(self._watch())
        self._spawn(self._ask_for_missing())

    async def _read_unused(self, unused: Mapping[str, float]) -> None:
        digests = {row["id"]: row["digest"] for row in (await asyncio.to_thread(pair_store.read))["inbound"]}
        for pair, until in unused.items():
            if pair in digests:
                self._unused[digests[pair]] = pair, Deadline(min(until - time.time(), link.REQUEST_SECONDS))
            else:
                await nodes_api._finish(lambda pair=pair: page.set_unused(pair, None))

    async def stop(self) -> None:
        self._running = False
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # Only this run could go on with them. The other computer hears it, else it refuses a new one for a while.
        over = [self._undo(out, (out.reply or {}).get("token"), STOP_SECONDS) for out in self._out.values() if out.row.device is None and not out.over]
        await asyncio.gather(*over, return_exceptions=True)
        async with self._placing:
            await self._close()
        for row in self.inbox.requests:
            if row.state == "allowed" and row.token is not None:  # nobody has it, and nobody can ask for it any more
                row.token = None
                await self._take_back(row.pair)

    def _spawn(self, work: Any) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        return task

    async def _networks(self) -> link.Networks:
        return await asyncio.to_thread(lambda: link.networks(get_settings().wireguard, page.network()))

    async def _watch(self) -> None:
        pause = 1.0
        while True:
            self._changed.clear()
            try:
                await self._place()
                pause = LOOK_SECONDS
            except Exception:
                async with self._placing:
                    await self._close()
                self.problem = (f"Neura cannot listen on port {link.port()} of the WireGuard address, so other computers do not find this one. "
                                "Another program may use that port.")
                pause = min(pause * 2, 30.0)
            try:
                await self._sweep()
            except Exception as exc:
                log.warning("a permission that was never used could not be taken back: %s", type(exc).__name__)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._changed.wait(), pause)

    async def _sweep(self) -> None:
        """What nobody came back for is over, and so is what a pairing asked that is gone."""
        self.inbox.sweep()
        for pair in self._owed | {pair for pair, until in self._unused.values() if until.left() <= 0}:
            await self._take_back(pair)
        asking = {row.pair for row in self.inbox.waiting() if row.pair} | {out.lets for out in self._out.values() if isinstance(out.lets, str)}
        if asking:
            for pair in asking - await self._inbound():
                self.revoked(pair)

    async def _place(self) -> None:
        """The listener where it belongs now, or none."""
        async with self._placing:
            wanted = (await self._networks()).tunnel
            if wanted is not None and not (self._lets_in() or await asyncio.to_thread(_is_open)):
                wanted = None
            self.wants = None if wanted is None else (f"{wanted.address}/{wanted.network.prefixlen}", link.port())
            running = self._listener is not None and self._listener.running
            if running and wanted == self.tunnel or not running and wanted is None:
                self.problem = ""
                return
            await self._close()
            if wanted is not None:
                context, self.pin = await pairing._store(pair_store.identity)
                self._listener = pair_network.Listener(wanted.accepts)
                await self._listener.start(wanted.address, link.port(), context, pair_api.private_app(self._answer))
                self.tunnel, self.app.state.link_port = wanted, self.wants
                log.info("other computers in the WireGuard network can find this one")
            self.problem = ""

    async def _close(self) -> None:
        listener, self._listener, self.tunnel, self.app.state.link_port = self._listener, None, None, None
        if listener is not None:
            await listener.close()

    def _lets_in(self) -> bool:
        """Whether somebody still has to come back for an answer."""
        now = time.monotonic()
        return (any(row.state == "waiting" or row.state == "allowed" and row.commit and not row.used
                    or row.state == "denied" and now - row.seen < link.ALIVE_SECONDS
                    for row in self.inbox.requests if row.until.left() > 0)
                or any(out.lets is not None for out in self._out.values()))

    async def _listens(self) -> link.Tunnel:
        await self._place()
        if self.tunnel is None:
            raise _no_network()
        return self.tunnel

    async def _take_back(self, pair: str | None) -> None:
        """The pairing and its grant go: the other side never came with the token, or does not want it."""
        if pair is not None:
            self._owed.discard(pair)
            try:
                await self.pairs.revoke(pair)
            except ProviderError as exc:
                if exc.http_status != 404:  # tried again at each look
                    self._owed.add(pair)
                    log.warning("a permission could not be taken back yet: %s", exc.message)
                    return
            node_peer.revoked(self.app, pair)
            await self._is_used(pair)
            self.revoked(pair)

    def revoked(self, pair: str) -> None:
        """The pairing is gone or gave everything back, and with it what it asked and what was asked of it."""
        for row in self.inbox.requests:
            if row.pair == pair and row.state == "waiting":
                row.state = "left"
        for out in list(self._out.values()):
            if out.lets == pair:
                self._spawn(self._drop(out))
        for known in (self._refused, self._before):
            known.pop(pair, None)
        self._first = {digest: known for digest, known in self._first.items() if known != pair}

    async def _admit(self, name: str, until: Deadline) -> tuple[str, str]:
        """A new pairing, which is taken back when nobody comes with its key until then, also after a restart."""
        pair, token = await self.pairs.admit(name)
        try:
            self._unused[pairing._digest(token)] = pair, until
            await nodes_api._finish(lambda: page.set_unused(pair, until.at))
        except BaseException:
            await self._take_back(pair)
            raise
        return pair, token

    async def _is_used(self, pair: str) -> None:
        digest = next((key for key, row in self._unused.items() if row[0] == pair), None)
        if digest is None:
            return
        del self._unused[digest]
        try:
            await nodes_api._finish(lambda: page.set_unused(pair, None))
        except ProviderError as exc:
            log.warning("that a linked computer came could not be saved: %s", exc.message)

    # -- what another computer asks of the listener ---------------------------------------------------------------------------

    async def _answer(self, request: Request) -> Response:
        path = request.scope["path"]
        if not pair_api._known_path(request.scope, (*_MINE, devices.PEER_PATH)):
            return device_api._failure(404)
        if path == devices.PEER_PATH:
            await self._came(request.headers.get(devices.PEER_HEADER, ""))
            return await pair_api._peer(self.app, request)
        pair_api._check_headers(request)
        if devices.PEER_HEADER in request.headers:
            raise devices.forbidden()
        source = request.scope["client"][0]
        if not self.rates.take(path, source, link.HELLOS if path == "/hello" else link.WAITS):
            return device_api._failure(429)
        body = await pair_api._body(request, link.LIMIT)
        # The socket stays when its address goes to another interface, and the next look can be seconds away.
        if (tunnel := self.tunnel) is None or (await self._networks()).tunnel != tunnel:
            self._changed.set()
            return device_api._failure(503)
        handle = {"/hello": self._hello, "/ask": self._asked, "/wait": self._waits, "/cancel": self._cancelled, "/back": self._let_back,
                  "/prove": self._proves}[path]
        return JSONResponse(await handle(source, body))

    async def _came(self, token: str) -> None:
        if not pairing._token(token):
            return
        digest = pairing._digest(token)
        for row in self.inbox.requests:
            if row.digest is not None and hmac.compare_digest(row.digest, digest):
                row.used = True
        self._first.pop(digest, None)
        if (found := self._unused.get(digest)) is not None:
            self._first[digest] = found[0]
            await self._is_used(found[0])

    async def _hello(self, source: str, body: dict[str, Any]) -> dict[str, Any]:
        _fields(body)
        if not await asyncio.to_thread(page.discoverable):
            raise _error("local_peer", "", 404)
        return {"neura": 1, "name": node_peer._name()}

    async def _asked(self, source: str, body: dict[str, Any]) -> dict[str, Any]:
        name, commit, share_back = _fields(body, "name", "commit", "share_back")
        if not pairing._name(name) or not link.is_hex(commit) or type(share_back) is not bool:
            raise InvalidRequest("Invalid link fields.")
        blocked, found = await asyncio.to_thread(lambda: (page.blocks(), page.discoverable()))
        if any(row.address == source for row in blocked):
            raise devices.forbidden()
        if not found:
            raise _error("local_peer", "", 404)
        if self.inbox.busy(source):
            raise _error("link_busy", "", 409)
        if self.tries.full() or not self.rates.take("asks", source, link.ASKS):  # last: one that was refused is no try
            raise _error("link_rate", "", 429)
        self.tries.add()
        row = link.Request(name, source=source, commit=commit, pin=self.pin, share_back=share_back)
        self.inbox.add(row)
        # A restart must not give anybody new tries. Read when it is written: two can come at once.
        await nodes_api._finish(lambda: page.edit(lambda held: replace(held, tries=self.tries.times())))
        return {"id": row.wire, "nonce": row.ours}

    def _of(self, source: str, body: dict[str, Any]) -> link.Request:
        """The request that only whoever made it can name: by its id, its address and the value it had fixed."""
        if not wire._hex(body["id"]) or not link.is_hex(body["nonce"]):
            raise InvalidRequest("Invalid link fields.")
        row = self.inbox.known(body["id"], source)
        if row is None:
            raise _error("local_peer", "", 404)
        if not self.inbox.reveal(row, body["nonce"]):
            raise devices.forbidden()
        return row

    async def _waits(self, source: str, body: dict[str, Any]) -> dict[str, Any]:
        _fields(body, "id", "nonce")
        row = self._of(source, body)
        await self._sweep()
        if row.state == "waiting":
            return {"state": "waiting", "why": "signed_out" if await self._nobody_here() else None}
        if row.state != "allowed":
            return {"state": row.state}
        missing = await self._missing(row.pair)
        token, row.token = row.token, None
        if token is None:
            # It went out before, so this is a second one that asks, or the answer was lost: whoever has it, it must not stay good.
            if not row.used:
                row.state = "expired"
                await self._take_back(row.pair)
            return {"state": "expired"}
        return {"state": "allowed", "name": node_peer._name(), "token": token, "back": row.wants, "missing": wire.missing_data(missing)}

    async def _cancelled(self, source: str, body: dict[str, Any]) -> dict[str, Any]:
        _fields(body, "id", "nonce")
        row = self._of(source, body)
        if row.state == "waiting" or row.state == "allowed" and not row.used:
            pair, row.state, row.token = row.pair, "expired", None
            await self._take_back(pair)
            for out in [out for out in self._out.values() if out.lets is row]:
                await self._drop(out)
        return {"ok": True}

    async def _let_back(self, source: str, body: dict[str, Any]) -> dict[str, Any]:
        *_, token, pin, to = _fields(body, "id", "nonce", "token", "sha256", "port")
        row = self._of(source, body)
        out = next((out for out in self._out.values() if out.lets is row), None)
        if row.state != "allowed" or not row.wants or out is None:
            raise devices.forbidden()
        if not pairing._token(token) or not link.is_hex(pin) or type(to) is not int or not 1024 <= to <= 65535:
            raise InvalidRequest("Invalid link fields.")
        await self._use_back(out, source, to, pin, token)
        return {"ok": True}

    async def _use_back(self, out: _Out, address: str, to: int, pin: str, token: str) -> None:
        """The other computer lets this one in return, as the person here asked when he allowed it. It can name the certificate of a
        third one and pass on what that one says, so the owner of the certificate is asked whether it gives this key to this computer."""
        tunnel = self.tunnel
        if tunnel is None or not tunnel.accepts(address):
            raise InvalidRequest("Invalid link fields.")
        try:
            said = await link.post(address, to, pin, "/prove", {"digest": pairing._digest(token), "sha256": self.pin}, tunnel.address)
        except LinkError as exc:
            raise (devices._failed() if exc.status is None else devices.forbidden()) from None
        async with out.lock:
            if said != {"ok": True} or out.over or out.lets is None or self._out.get(out.row.id) is not out:
                raise devices.forbidden()
            before = (await self._pairings()).get(pin)
            device = await self.pairs.adopt(out.row.name, f"https://{address}:{to}", pin, token)
            client._node(device).forget()
            out.lets = None
            await self._led_to(out, device, before)
        if before is not None:  # that permission has no key any more
            with contextlib.suppress(LinkError):
                await link.post(address, to, pin, devices.PEER_PATH, wire.leave_request(), tunnel.address, LEAVE_SECONDS, token=before.token)
        self._spawn(self._step(out))

    async def _proves(self, source: str, body: dict[str, Any]) -> dict[str, Any]:
        digest, pin = _fields(body, "digest", "sha256")
        if not link.is_hex(digest) or not link.is_hex(pin):
            raise InvalidRequest("Invalid link fields.")
        if self._giving.get(digest) != pin:
            raise devices.forbidden()
        return {"ok": True}

    async def _led_to(self, out: _Out, device: str, before: devices._Device | None) -> None:
        """The link has a pairing now. Cancelled meanwhile, a new one goes again."""
        try:
            await self._show(out, device=device, state="waiting", number=None, note=f"Linking with {out.row.name}…")
        except ProviderError:
            if out.over and before is None:
                await self.leave(device)
                with contextlib.suppress(ProviderError):
                    await self.pairs.forget(device)
            raise

    # -- what a paired computer asks (nodes.wire) -------------------------------------------------------------------------------

    async def op(self, who: node_peer.Peer, asked: Any) -> dict[str, Any]:
        if isinstance(asked, wire.AskRequest):
            return wire.ask_reply(await self._paired_asks(who, asked.share_back))
        if isinstance(asked, wire.BackRequest):
            out = next((out for out in self._out.values() if out.lets == who.pair), None)
            if out is None:
                raise NodeRevoked("nobody here asked for that")
            await self._use_back(out, asked.address, asked.port, asked.sha256, asked.token)
            return wire.ok_reply()
        unused = who.pair in self._first.values()
        self.revoked(who.pair)
        if unused:  # its key was never good for anything else
            await self._take_back(who.pair)
        else:
            await nodes_api._finish(lambda: _drop_grant(who.pair))
        self._changed.set()
        log.info("paired device %s gave back what it could use here", who.name)
        return wire.ok_reply()

    async def _paired_asks(self, who: node_peer.Peer, share_back: bool) -> wire.Asked:
        blocked = any(row.pair == who.pair for row in await asyncio.to_thread(page.blocks))
        grant = await asyncio.to_thread(store.grants, who.pair)
        back = any(out.lets == who.pair for out in self._out.values())
        waits = self.inbox.of_pair(who.pair)
        if grant is not None and grant.use.items:
            missing, rows = await self._missing(who.pair, told=True), await self.rows()
            more = () if blocked else tuple(kind for kind, why in missing if why == "not_confirmed" and self._ready(kind, who.pair, rows))
            if more and waits is None and self.inbox.of_pair(who.pair) is None and len(self.inbox.waiting()) < link.MOST_WAITING:
                self.inbox.add(link.Request(who.name, pair=who.pair, add=more))
            return wire.Asked("allowed", back, missing)
        if blocked or not await asyncio.to_thread(_is_open, who.pair):
            return wire.Asked("denied")
        if waits is None and self.inbox.of_pair(who.pair) is None and len(self.inbox.waiting()) < link.MOST_WAITING:
            self.inbox.add(link.Request(who.name, pair=who.pair, share_back=share_back))
        return wire.Asked("waiting")

    # -- the accounts here ------------------------------------------------------------------------------------------------------

    async def rows(self, *, ask: bool = False) -> list[dict[str, Any]]:
        """The accounts that can be allowed, each with why not. Only ``ask`` asks Qwen whose the default logins are."""
        if ask:
            await asyncio.gather(nodes_api._ask_code(), nodes_api._ask_default(self.app))
        no_code = nodes_api._why_no_code()
        found = []
        for row in await asyncio.to_thread(nodes_api._local, self.app, no_code):
            reason = row["reason"] or (None if row["enabled"] else _OFF)
            if (row["kind"], row["id"]) == (CODE, DEFAULT) and reason == nodes_api._NO_CODE:
                reason = _NO_CODE
            elif (row["kind"], row["id"]) == (BROWSER, DEFAULT) and reason and DEFAULT_WEB.switches.logged_in is False:
                reason = _SIGN_IN
            found.append({"kind": row["kind"], "id": row["id"], "label": row["label"], "stamp": None if reason else row["stamp"], "reason": reason})
        return found

    @staticmethod
    def _signed_in(kind: str) -> bool:
        return DEFAULT_CODE.route.auth.load() is not None if kind == CODE else DEFAULT_WEB.switches.logged_in is True

    def _look_again(self, rows: Iterable[dict[str, Any]]) -> None:
        """Somebody waits for an account that cannot be allowed: a person can sign in in the Chrome itself, which tells nobody, and a
        captcha or a closed Chrome ends. Less often when somebody is signed in, as Qwen can be asked each time then."""
        pause = LOOK_SECONDS * (3 if DEFAULT_WEB.switches.logged_in is True else 1)
        if (time.monotonic() - self._looked >= pause
                and any((row["kind"], row["id"]) == (BROWSER, DEFAULT) and row["reason"] not in (None, _OFF) for row in rows)):
            self._looked = time.monotonic()
            self._spawn(self._look())

    async def _look(self) -> None:
        await node_peer.see_default(self.app)
        if self._signed_in(BROWSER):
            await nodes_api._ask_default(self.app)

    async def _nobody_here(self) -> bool:
        if DEFAULT_WEB.switches.logged_in is not True:
            self._look_again(await self.rows())
        if any(map(self._signed_in, _KINDS)) or DEFAULT_WEB.switches.logged_in is None:
            return False
        return all(row["reason"] for row in await self.rows())

    def _ready(self, kind: str, pair: str, rows: Iterable[dict[str, Any]]) -> bool:
        """Whether an account of that kind can be allowed now and could not when the person was asked."""
        if any(row["kind"] == kind and not row["reason"] for row in rows):
            return True
        return self._signed_in(kind) and kind not in self._before.get(pair, ())

    async def _missing(self, pair: str | None, *, told: bool = False) -> tuple[tuple[str, str], ...]:
        """The kinds the pairing may not use. ``told``: it has asked since, so what it lacks can have become possible."""
        grant = await asyncio.to_thread(store.grants, pair) if pair is not None else None
        given = {kind for kind, _ in grant.use.items} if grant is not None else set()
        rows, found = await self.rows(), []
        if BROWSER not in given and DEFAULT_WEB.switches.logged_in is not True:
            self._look_again(rows)
        for kind in _KINDS:
            if kind in given:
                continue
            if kind in self._refused.get(pair or "", ()):
                why = "not_allowed"
            elif any(row["kind"] == kind and not row["reason"] for row in rows):
                why = "not_confirmed" if told else "not_allowed"
            else:
                why = "not_confirmed" if self._signed_in(kind) else "signed_out"
            found.append((kind, why))
        return tuple(found)

    async def _logins(self, accounts: Sequence[tuple[store.Account, str | None]]) -> dict[store.Account, str]:
        """Whose the accounts are, asked anew, when that is who the person saw."""
        names = [account for account, _ in accounts]
        if (BROWSER, DEFAULT) in names:
            await nodes_api._ask_default(self.app)
        if (CODE, DEFAULT) in names:
            await nodes_api._ask_code()
        no_code = nodes_api._why_no_code()

        def look() -> dict[store.Account, str]:
            found = {}
            for account, stamp in accounts:
                login = nodes_api._login(account, no_code)
                if not hmac.compare_digest((stamp or "").encode(), (nodes_api._stamp(self.app, account, login) or "").encode()):
                    raise devices.stale()
                if (reason := nodes_api._why_no_login(self.app, account, login, no_code)) is not None:
                    raise _error("node_grant", reason, 409)
                assert login is not None
                found[account] = login
            return found

        return await asyncio.to_thread(look)

    async def _default_logins(self) -> dict[store.Account, str | None]:
        """Whose the two default accounts are now, None for one that cannot be allowed."""
        await asyncio.gather(nodes_api._ask_code(), nodes_api._ask_default(self.app))
        no_code = nodes_api._why_no_code()

        def look() -> dict[store.Account, str | None]:
            found = {}
            for account in _DEFAULTS:
                login = nodes_api._login(account, no_code)
                found[account] = None if nodes_api._why_no_login(self.app, account, login, no_code) else login
            return found

        return await asyncio.to_thread(look)

    async def _offered(self) -> dict[store.Account, str]:
        """Whose accounts a person gives who ticks that now. One that was another's until now is not given without a look at it."""
        before = await asyncio.to_thread(lambda: {account: store.login_of(*account) for account in _DEFAULTS})
        now = await self._default_logins()
        return {account: login for account, login in now.items() if login is not None and before[account] in (None, login)}

    # -- what the person here answers ------------------------------------------------------------------------------------------

    async def answer(self, request_id: str, answer: str, accounts: Sequence[tuple[store.Account, str | None]], manage: bool, back: bool) -> None:
        async with self._answering:
            row = self.inbox.find(request_id)
            if row is None:
                raise _gone()
            if answer != "allow":
                await self._refuse(row, for_good=answer == "block")
                return
            logins = await self._logins(accounts)
            shown = await self.rows()
            if row.pair is not None and row.pair not in await self._inbound():
                self.revoked(row.pair)
            if not row.shown:
                raise _gone()
            if row.back is not None:
                await self._give_back(row.name, row.back, logins, manage)
                row.state = "allowed"
                return
            await self._allow(row, logins, manage)
            self._remember(row.pair, logins, shown, row.add or _KINDS)
            if back and not row.add:
                await self._want_back(row)
            log.info("dashboard: %s may use %d accounts here", row.name, len(logins))

    async def _inbound(self) -> set[str]:
        return {row["id"] for row in (await asyncio.to_thread(pair_store.read))["inbound"]}

    async def _allow(self, row: link.Request, logins: dict[store.Account, str], manage: bool) -> None:
        if row.pair is not None:
            await nodes_api._finish(lambda: _give(row.pair, logins, manage))
            if row.state == "left":
                await nodes_api._finish(lambda: _drop_grant(row.pair))
                raise _gone()
            row.state = "allowed"
            return
        pair, token = await self._admit(row.name, row.until)
        try:
            await nodes_api._finish(lambda: _give(pair, logins, manage))
            if not row.shown:  # the other side left meanwhile
                raise _gone()
        except BaseException:
            await self._take_back(pair)
            raise
        row.pair, row.token, row.digest, row.state = pair, token, pairing._digest(token), "allowed"

    def _remember(self, pair: str | None, logins: Iterable[store.Account], shown: Sequence[dict[str, Any]], kinds: Iterable[str]) -> None:
        if pair is None:
            return
        given = {kind for kind, _ in logins}
        for kind in kinds:
            able = any(row["kind"] == kind and not row["reason"] for row in shown)
            for known, here in ((self._refused, able and kind not in given), (self._before, not able and self._signed_in(kind))):
                known.setdefault(pair, set()).discard(kind)
                if here:
                    known[pair].add(kind)

    async def _refuse(self, row: link.Request, *, for_good: bool) -> None:
        row.state, row.seen = "denied", time.monotonic()
        if row.add:  # it keeps what it has
            self._refused.setdefault(row.pair or "", set()).update(row.add)
            if not for_good:
                return
        until = None if for_good else time.time() + SILENCE_SECONDS
        await asyncio.to_thread(page.block, row.name, "" if row.pair else row.source, pair=row.pair, until=until)
        log.info("dashboard: a request of %s was refused", row.name)

    async def _want_back(self, row: link.Request) -> None:
        """Wait for the computer that was just allowed to let this one in return."""
        made = page.Link("l-" + secrets.token_hex(6), BROWSER, row.name, "waiting", address=f"{row.source}:{link.port()}" if row.source else "",
                         note=f"Waiting for {row.name}: answer there.")
        out = _Out(made, lets=row if row.commit else row.pair)
        row.wants = True
        await self._show(out)
        self._follow(out)

    async def allow_paired(self, device: str, accounts: Sequence[tuple[store.Account, str | None]], manage: bool) -> None:
        async with self._answering:
            if device not in await self._inbound():
                raise devices.stale()
            logins = await self._logins(accounts)
            await nodes_api._finish(lambda: _give(device, logins, manage))
            self._remember(device, logins, await self.rows(), {kind for kind, _ in logins})
            if (row := self.inbox.of_pair(device)) is not None:
                row.state = "allowed"

    async def code(self, accounts: Sequence[tuple[store.Account, str | None]], manage: bool) -> dict[str, Any]:
        logins = await self._logins(accounts)
        tunnel = (await self._networks()).tunnel
        bound = pairing._bound(await asyncio.to_thread(pair_store.read))
        # The tunnel's address is good wherever the two computers are.
        return await self.pairs.invite(node_peer._name(), tunnel.address if tunnel is not None and not bound else "",
                                       dict.fromkeys(pair_store._FLAGS, False), lambda pair: _give(pair, logins, manage))

    async def _give_back(self, name: str, to: _Back, logins: dict[store.Account, str], manage: bool, out: _Out | None = None) -> None:
        """Let a computer that this one uses come in return: a pairing of its own, whose token goes only to that certificate. ``out``:
        the link that says so, for as long as it is not cancelled."""
        pair, token = await self._admit(name, Deadline(link.REQUEST_SECONDS))
        digest = pairing._digest(token)
        try:
            if out is not None:
                out.gave = pair
                if out.over:
                    raise _gone()
            await nodes_api._finish(lambda: _give(pair, logins, manage))
            self._giving[digest] = to.pin
            tunnel = await self._listens()
            try:
                if to.wire:
                    reply = await link.post(to.address, to.port, to.pin, "/back", {
                        "id": to.wire, "nonce": to.nonce, "token": token, "sha256": self.pin, "port": link.port()}, tunnel.address)
                    if reply != {"ok": True}:
                        raise LinkError
                else:
                    wire.parse_ok_reply(await client.ask(to.device, wire.back_request(token, self.pin, tunnel.address, link.port()),
                                                         seconds=OP_SECONDS, sends=False))
            except (LinkError, NodeUnavailable, TransportError, NodeRevoked):
                raise _error("link_unreachable", f"{name} did not take it. Look whether Neura runs there, or choose Link there.", 502) from None
        except BaseException:
            await self._take_back(pair)
            raise
        finally:
            self._giving.pop(digest, None)
        log.info("%s may use %d accounts here in return", name, len(logins))

    # -- asking another computer --------------------------------------------------------------------------------------------------

    async def _show(self, out: _Out, **changes: Any) -> None:
        """Raises when it was cancelled, here or in the file."""
        row = replace(out.row, **changes)
        if out.over:
            raise _gone()
        self._out[row.id] = out  # first: who sees the row can cancel it
        if row == out.saved:
            return
        try:
            there = await nodes_api._finish(lambda: page.change_link(row) if out.filed else page.put_links(row) or True)
        except BaseException:
            if not out.filed:
                self._out.pop(row.id, None)
            raise
        if not there:
            out.over = True
            self._out.pop(row.id, None)
        elif out.over:
            await nodes_api._finish(lambda: page.drop_links(row.id))
        if out.over:
            raise _gone()
        out.filed, out.row, out.saved = True, row, row

    async def _end(self, out: _Out, state: str, note: str) -> None:
        await self._show(out, state=state, note=note, number=None)
        self._out.pop(out.row.id, None)

    async def _drop(self, out: _Out) -> None:
        """For good: see ``_Out.over``."""
        out.over, out.reply = True, None
        self._out.pop(out.row.id, None)
        self._done.pop(out.row.id, None)
        if isinstance(out.lets, link.Request):
            out.lets.wants = False
        await nodes_api._finish(lambda: page.drop_links(out.row.id))

    async def _unmake(self, out: _Out, token: str | None = None) -> None:
        """Take away what a link that was dropped has brought, and tell the other computer. ``token``: a key that it gave."""
        device = out.row.device
        if out.gave is not None:  # first: it does not wait for a disk that refuses the rest
            await self._take_back(out.gave)
        async with out.taking:
            if took := out.took:

                def remove(draft: places.Draft) -> None:
                    for account_id in took:
                        if account_id in draft.seats:
                            draft.remove(account_id)

                await nodes_api._finish(lambda: places.change(remove))
                out.took = ()
        if device is None:
            await self._undo(out, token)
            return
        for row in self.inbox.waiting():
            if row.back is not None and row.back.device == device:
                row.state = "left"
        used, known = device in await asyncio.to_thread(_used_devices), client.known(device)
        if not used:
            await nodes_api._finish(lambda: page.drop_links(*(row.id for row in page.links() if row.device == device and row.state == "missing")))
        if not used or known is None or not any(a.use for a in known.accounts):
            await self.leave(device)

    def _follow(self, out: _Out) -> None:
        self._out[out.row.id] = out
        self._spawn(self._follows(out))

    async def _follows(self, out: _Out) -> None:
        while self._out.get(out.row.id) is out:
            await asyncio.sleep(WAIT_SECONDS if out.row.device is None else ASK_SECONDS)
            if self._out.get(out.row.id) is out:
                await self._step(out)

    async def _step(self, out: _Out) -> list[str]:
        """Ask once how it stands. The ids of the accounts that came with it."""
        async with out.lock:
            try:
                if self._out.get(out.row.id) is not out:
                    return []
                if out.until.left() <= 0:
                    await self._undo(out)
                    await self._end(out, "expired", f"No answer from {out.row.name}.")
                elif out.row.device is not None:
                    return await self._settle(out)
                elif out.row.state == "waiting" and out.wire:
                    await self._ask_new(out)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not out.over:
                    log.warning("linking with %s: %s", out.row.name, type(exc).__name__)
            return []

    async def _undo(self, out: _Out, token: str | None = None, seconds: float = LEAVE_SECONDS) -> None:
        """Tell a computer that is not paired with this one that nothing comes of it. It forgets by itself too. ``token``: as in
        :meth:`_unmake`; a computer that was restarted knows nothing else of this link."""
        if not out.wire or (tunnel := (await self._networks()).tunnel) is None:
            return
        try:
            await link.post(out.address, out.port, out.pin, "/cancel", {"id": out.wire, "nonce": out.nonce}, tunnel.address, seconds)
        except LinkError as exc:
            if exc.status is not None and token is not None:
                with contextlib.suppress(LinkError):
                    await link.post(out.address, out.port, out.pin, devices.PEER_PATH, wire.leave_request(), tunnel.address, seconds,
                                    token=token)

    async def _ask_new(self, out: _Out) -> None:
        name = out.row.name
        waits = f"Waiting for {name}: choose Allow there. Check that it shows the number {_spaced(out.row.number or '')}."
        tunnel = (await self._networks()).tunnel
        try:
            if tunnel is None:
                raise LinkError
            reply = await link.post(out.address, out.port, out.pin, "/wait", {"id": out.wire, "nonce": out.nonce}, tunnel.address)
        except LinkError as exc:
            if exc.status in (403, 404):  # it was restarted
                await self._end(out, "expired", f"No answer from {name}.")
            elif exc.status is None:
                await self._show(out, note=f"{name} does not answer. Wake it and start Neura there." if tunnel is not None else _NOT_CONNECTED)
            return
        if out.over:
            return
        state = reply.get("state")
        if state == "waiting" and reply.keys() == {"state", "why"}:
            await self._show(out, note=f"Waiting for {name}: sign in to Qwen there, then choose Allow." if reply["why"] == "signed_out" else waits)
        elif state == "denied":
            await self._end(out, "denied", f"{name} did not allow it. Ask the person there, then choose Ask again.")
        elif state == "allowed":
            if (reply.keys() != {"state", "name", "token", "back", "missing"} or not pairing._name(reply["name"])
                    or not pairing._token(reply["token"]) or type(reply["back"]) is not bool):
                raise LinkError
            if out.known:
                await self._pair(out, reply)
                await self._settle(out)
            else:
                # Somebody in the middle can have said that. Nothing goes there until the person compared the numbers.
                out.reply = reply
                await self._show(out, state="confirm", note=f"Does {name} show the same number, {_spaced(out.row.number or '')}?")
        else:
            await self._end(out, "expired", f"No answer from {name}.")

    async def _pair(self, out: _Out, reply: dict[str, Any]) -> None:
        before = (await self._pairings()).get(out.pin)
        if out.over:
            raise _gone()
        device = await self.pairs.adopt(out.row.name, f"https://{out.address}:{out.port}", out.pin, reply["token"])
        client._node(device).forget()
        out.back = reply["back"]
        await self._led_to(out, device, before)

    async def confirm(self, link_id: str, same: bool) -> None:
        out = self._out.get(await self._on_card(link_id) if link_id.startswith("node-") else link_id)
        reply = out.reply if out is not None else None
        if out is None or reply is None:
            raise _gone()
        out.reply = None  # before anything is waited for: a second click finds nothing
        if not same:
            await self._drop(out)
            await self._unmake(out, reply["token"])
            log.info("dashboard: %s does not show the same number, so it was not linked", out.row.name)
            return
        async with out.lock:
            try:
                if out.until.left() <= 0:
                    raise _gone()
                await self._pair(out, reply)
            except BaseException:
                if not out.over:
                    out.reply = reply
                raise
        await self._step(out)

    async def _settle(self, out: _Out) -> list[str]:
        """Ask the paired computer for its accounts, and take those it gives."""
        from . import accounts_api

        row, name = out.row, out.row.name
        device = row.device
        assert device is not None
        old = False
        try:
            asked = wire.parse_ask_reply(await client.ask(device, wire.ask_request(row.share_back), seconds=OP_SECONDS, sends=False))
        except (InvalidRequest, NodeVersion):  # an older Neura cannot be asked, but what it allowed is there
            asked, old = wire.Asked("allowed"), True
        except NodeRevoked:
            await self._end(out, "expired", f"{name} does not know this computer any more.")
            return []
        except QwenError as exc:
            log.warning("linking with %s: %s", name, exc.message)
            await self._show(out, note=f"{name} does not answer. Wake it and start Neura there.")
            return []
        if out.over:
            return []
        if asked.state == "denied":
            await self._end(out, "denied", f"{name} did not allow it. Ask the person there, then choose Ask again.")
            return []
        if asked.state == "waiting":
            await self._show(out, note=f"Waiting for {name}: choose Allow there.")
            return []
        await client.status(device, max_age=0)
        known = client.known(device)
        given = [(a.kind, a.id) for a in known.accounts if a.use] if known is not None else []
        if not given:
            if old:
                await self._end(out, "expired", f"Update Neura on {name}, then choose Ask again.")
            return []
        async with out.taking:
            if out.over:
                return []
            here = await asyncio.to_thread(_used_ids)
            ids = await accounts_api.joined(self.app, device, given)
            out.took = tuple(i for i in ids if i not in here)
        if out.over:
            return []  # who cancelled it takes them away again
        old = [r.id for r in await asyncio.to_thread(page.links) if r.device == device and r.state == "missing"]
        made = [page.Link("l-" + secrets.token_hex(6), kind, name, "missing", device=device, note=_missing_note(name, kind, why))
                for kind, why in asked.missing]
        now = time.monotonic()
        self._done = {key: done for key, done in self._done.items() if now - done[0] < CANCEL_SECONDS} | {row.id: (now, out)}
        self._out.pop(row.id, None)
        await nodes_api._finish(lambda: (page.put_links(*made), page.drop_links(row.id, *old)))
        if out.over:
            await self._unmake(out)  # once more, for the rows that were made since
            return []
        log.info("linked with %s: %d accounts", name, len(given))
        if out.back or asked.back:
            self._spawn(self._return(out, device))
        return ids

    async def _return(self, out: _Out, device: str) -> None:
        """The other computer wants the accounts here too. The person offered them when he chose Link and then confirmed who it is: the
        logins of then and no others. After a restart nobody knows them any more. Else he is asked."""
        pin = out.pin or (await asyncio.to_thread(devices._select, device)).pin.hex()
        to = _Back(device, out.address, out.port, pin, out.wire if out.back else "", out.nonce if out.back else "")
        if out.row.share_back and out.logins is not None:
            try:
                offered, now = await out.logins, await self._default_logins()
                if offered and all(now[account] == login for account, login in offered.items()):
                    await self._give_back(out.row.name, to, offered, True, out)
                    return
            except QwenError as exc:
                if not out.over:
                    log.warning("%s could not be let in return: %s", out.row.name, exc.message)
        if out.over:
            return
        if not any(row.back is not None and row.back.device == device for row in self.inbox.waiting()):
            source = out.address or devices._select(device).endpoint.removeprefix("https://").partition(":")[0]
            self.inbox.add(link.Request(out.row.name, source=source, back=to))

    async def _ask_for_missing(self) -> None:
        while True:
            await asyncio.sleep(MISSING_SECONDS)
            for device in dict.fromkeys(row.device for row in await asyncio.to_thread(page.links) if row.state == "missing" and row.device):
                try:
                    await self._ask_more(device)
                except Exception as exc:
                    log.warning("asking a linked computer for what it did not give: %s", type(exc).__name__)

    async def _ask_more(self, device: str) -> None:
        from . import accounts_api

        if (await client.status(device))["state"] != "online" or (known := client.known(device)) is None:
            return
        for row in await asyncio.to_thread(page.links):
            if row.state != "missing" or row.device != device:
                continue
            if given := [(a.kind, a.id) for a in known.accounts if a.use and a.kind == row.kind]:
                if not await nodes_api._finish(lambda row=row: page.drop_links(row.id)):
                    continue  # the person took it away meanwhile
                try:
                    await accounts_api.joined(self.app, device, given, asked=False)
                except Exception:
                    await nodes_api._finish(lambda row=row: page.put_links(row))
                    raise
            elif row.note != _missing_note(row.name, row.kind, "not_allowed"):  # who was refused does not ask again by itself
                asked = wire.parse_ask_reply(await client.ask(device, wire.ask_request(False), seconds=OP_SECONDS, sends=False))
                why = dict(asked.missing).get(row.kind)
                if why is not None and (note := _missing_note(row.name, row.kind, why)) != row.note:
                    await nodes_api._finish(lambda new=replace(row, note=note): page.change_link(new))

    async def _pairings(self) -> dict[str, devices._Device]:
        """The computers this one is paired with, by certificate."""
        return {row.pin.hex(): row for row in await asyncio.to_thread(devices._roster) if row.paired}

    async def link_new(self, address: str, to: int, share_back: bool, *, pin: str | None = None, link_id: str | None = None) -> str:
        """Link with what answers there; the id of the row, or of the first account. ``pin``: it must be that one."""
        where = address if to == link.port() else f"{address}:{to}"
        tunnel = (await self._networks()).tunnel
        if tunnel is None:
            raise _no_network()
        if not tunnel.accepts(address) or (address, to) == (tunnel.address, link.port()):
            raise _error("link_address", "Use an address on your WireGuard network.", 400)
        if not await asyncio.to_thread(link.leaving_by, tunnel.address, [address]):
            raise _error("link_not_routed", _not_routed(address), 409)
        try:
            there = await link.certificate(address, to, tunnel.address)
            if pin is not None and pin != there:
                raise LinkError
            name = await link.hello(address, to, there, tunnel.address)
        except LinkError:
            raise _unreachable(where, await link_ports.in_the_way(self.app)) from None
        if there == self.pin:
            raise _error("link_address", "That is this computer.", 400)
        if any(out.pin == there and out.row.id != link_id for out in self._out.values()):
            raise _busy(name)
        known = (await self._pairings()).get(there)
        if known is not None and (found := await self._link_known(known, share_back, link_id, (address, to))) is not None:
            return found
        return await self._question(name, address, to, there, share_back, link_id, tunnel, known is not None)

    async def _question(self, name: str, address: str, to: int, pin: str, share_back: bool, link_id: str | None, tunnel: link.Tunnel,
                        known: bool) -> str:
        nonce = secrets.token_hex(32)
        row = page.Link(link_id or "l-" + secrets.token_hex(6), BROWSER, name, "waiting", address=f"{address}:{to}", pin=pin, share_back=share_back)
        out = _Out(row, address, to, pin, filed=link_id is not None, nonce=nonce, known=known, logins=self._spawn(self._offered()) if share_back else None)
        try:
            reply = await link.post(address, to, pin, "/ask", {"name": node_peer._name(), "commit": link.commitment(nonce), "share_back": share_back},
                                    tunnel.address)
        except LinkError as exc:
            if exc.status == 403:
                await self._end(out, "denied", f"{name} takes no requests from this computer. On {name}, open Accounts → Computers that use "
                                               "my accounts, choose Unblock, then choose Ask again here.")
                return row.id
            if exc.status == 409:
                raise _error("link_busy", f"{name} already has a request waiting. Answer it there, or try again in 10 seconds.", 409) from None
            if exc.status == 429:
                raise _error("link_rate", f"{name} takes no new requests for now, because too many came in. Use a code, or try again in an "
                                          "hour.", 429) from None
            raise (_old(name) if exc.status in (400, 404) else _unreachable(name)) from None
        if reply.keys() != {"id", "nonce"} or not wire._hex(reply["id"]) or not link.is_hex(reply["nonce"]):
            raise _old(name)
        out.wire = reply["id"]
        try:
            await self._show(out, number=link.number(pin, nonce, reply["nonce"]))
        except BaseException:
            await self._undo(out)
            raise
        await self._step(out)
        if self._out.get(row.id) is out:
            self._follow(out)
        return row.id

    async def _link_known(self, device: devices._Device, share_back: bool, link_id: str | None = None,
                          at: tuple[str, int] | None = None) -> str | None:
        """Ask a computer that this one is paired with. ``at``: where it was just seen with its certificate. None when it does not know
        this computer any more."""
        found = await client.status(device.id, max_age=0)
        if found["state"] in ("offline", "error") and at is not None and device.endpoint != f"https://{at[0]}:{at[1]}":
            await self.pairs.adopt(device.name, f"https://{at[0]}:{at[1]}", device.pin.hex(), device.token)  # it has another address now
            found = await client.status(device.id, max_age=0)
        if found["state"] == "unsupported":
            raise _old(device.name)
        if found["state"] == "unpaired":
            return None
        if found["state"] in ("offline", "error"):
            raise _error("link_unreachable", f"{device.name} does not answer. Wake it and start Neura there.", 502)
        row = page.Link(link_id or "l-" + secrets.token_hex(6), BROWSER, device.name, "waiting", pin=device.pin.hex(), device=device.id, share_back=share_back)
        out = _Out(row, pin=device.pin.hex(), filed=link_id is not None, known=True, logins=self._spawn(self._offered()) if share_back else None)
        await self._show(out)
        ids = await self._step(out)
        if ids:
            return ids[0]
        if self._out.get(row.id) is out:
            self._follow(out)
        elif out.row.note and out.row.note.startswith("Update Neura"):
            await asyncio.to_thread(page.drop_links, row.id)
            raise _old(device.name)
        return row.id

    async def again(self, link_id: str) -> None:
        if link_id.startswith("node-"):
            device, share_back = (await asyncio.to_thread(_seat_of, link_id)).device, False
            pin = next((pin for pin, row in (await self._pairings()).items() if row.id == device), "")
            held = [row.id for row in await asyncio.to_thread(page.links) if row.state in ("denied", "expired") and page.belongs(row, device, pin)]
            row_id = held[0] if held else None
            if any(page.belongs(out.row, device, pin) for out in self._out.values()):
                return
        else:
            row = next((r for r in await asyncio.to_thread(page.links) if r.id == link_id), None)
            if row is None:
                raise _gone()
            if row.state not in ("denied", "expired"):
                return
            device, share_back, row_id = row.device, row.share_back, link_id
            if device is None:
                address, _, to = row.address.partition(":")
                if not address:
                    raise _gone()
                await self.link_new(address, int(to), share_back, link_id=row_id)
                return
        known = next((row for row in (await self._pairings()).values() if row.id == device), None)
        if known is None:
            raise _error("local_stale", "That computer is not linked any more. Add it again.", 409)
        if any(out.row.device == device for out in self._out.values()):
            return
        if await self._link_known(known, share_back, row_id) is None:
            address = known.endpoint.removeprefix("https://").partition(":")[0]
            await self.link_new(address, link.port(), share_back, link_id=row_id)

    async def _on_card(self, node_id: str) -> str:
        """The one link that the card of an account shows now. None is meant any more when the account was allowed meanwhile."""
        seat = await asyncio.to_thread(_seat_of, node_id)
        row = client.row_of(seat.device, seat.kind, seat.account)
        pin = next((pin for pin, known in (await self._pairings()).items() if known.id == seat.device), "")
        found = [out.row.id for out in self._out.values() if out.row.state in ("waiting", "confirm") and page.belongs(out.row, seat.device, pin)]
        if len(found) != 1 or client._node(seat.device).state == "online" and row is not None and row.use:
            raise _gone()
        return found[0]

    async def remove(self, link_id: str) -> None:
        if link_id.startswith("node-"):
            link_id = await self._on_card(link_id)
        out = self._out.get(link_id) or self._done.get(link_id, (0.0, None))[1]
        if out is None:
            await nodes_api._finish(lambda: page.drop_links(link_id))
            return
        token = (out.reply or {}).get("token")
        try:
            try:
                await self._drop(out)
            finally:
                await self._unmake(out, token)
        except BaseException:
            self._done[link_id] = time.monotonic(), out  # the next Cancel does the rest
            raise

    async def leave(self, device: str) -> None:
        with contextlib.suppress(QwenError, asyncio.TimeoutError):
            await asyncio.wait_for(client.ask(device, wire.leave_request(), seconds=LEAVE_SECONDS, sends=False), LEAVE_SECONDS)

    async def link_code(self, code: str, share_back: bool) -> str:
        pin = pairing._decode(code)[2]
        await self.pairs.join(code, node_peer._name())
        device = (await self._pairings())[pin]
        try:
            found = await self._link_known(device, share_back)
        except ProviderError as exc:
            if exc.code != "link_old":
                raise
            found = None
        if found is None:
            raise _error("link_old", f"Update Neura on {device.name}, or open Accounts there and choose Let it use my accounts.", 409)
        return found

    async def search(self) -> dict[str, Any]:
        tunnel = (await self._networks()).tunnel
        if tunnel is None:
            if (await self._networks()).network is not None:
                return {"devices": [], "problem": _NOT_CONNECTED}
            raise _no_network()
        now = time.monotonic()
        if self._found is None or self._found[1] != tunnel or self._found[2].done() and now - self._found[0] > FOUND_SECONDS:
            self._found = now, tunnel, self._spawn(self._search(tunnel))
        answered = await asyncio.shield(self._found[2])
        found = [row for row in answered or () if row.pin != self.pin]
        known = await self._pairings()
        seen = {row.pin for row in found}
        rows = [(row, known.get(row.pin)) for row in found]
        for pin, device in known.items():
            if pin not in seen:
                address, _, to = device.endpoint.removeprefix("https://").partition(":")
                rows.append((link.Found(address, int(to), pin, device.name), device))
        await client.refresh([device.id for _, device in rows if device is not None])
        used = await asyncio.to_thread(_used_devices)
        self._keys = {key: value for key, value in self._keys.items() if now - value[0] < KEY_SECONDS}
        shown = []
        for row, device in rows:
            state = None if device is None else client._node(device.id).state
            if device is not None and row.pin not in seen and state in ("offline", "error", "unpaired"):
                continue
            status = ("new" if state in (None, "unpaired") else "old" if state == "unsupported" else
                      "paired" if state != "online" else "linked" if device.id in used else "allowed")
            key = secrets.token_urlsafe(12)
            self._keys[key] = now, row, None if device is None or row.pin in seen and state != "unsupported" else device.id
            name = row.name if device is None else device.name
            shown.append({"key": key, "name": name, "address": row.address, "status": status, "note": f"Update Neura on {name}." if status == "old" else None})
        problem = _not_routed(str(tunnel.network)) if answered is None else None if shown else _NOTHING_FOUND + await link_ports.in_the_way(self.app)
        return {"devices": shown, "problem": problem}

    @staticmethod
    async def _search(tunnel: link.Tunnel) -> list[link.Found] | None:
        """None when WireGuard is not the way to any address of its network."""
        addresses = await asyncio.to_thread(link.leaving_by, tunnel.address, tunnel.others())
        return await link.search(tunnel, addresses) if addresses else None

    async def link_key(self, key: str, share_back: bool) -> str:
        at, found, device = self._keys.get(key) or (0.0, None, None)
        if found is None or time.monotonic() - at > KEY_SECONDS:
            raise _error("local_stale", "The list of computers is old. Search again.", 409)
        if device is not None:
            known = next((row for row in (await self._pairings()).values() if row.id == device), None)
            if known is not None and (made := await self._link_known(known, share_back)) is not None:
                return made
        return await self.link_new(found.address, found.port, share_back, pin=found.pin)

    # -- the page -------------------------------------------------------------------------------------------------------------------

    async def _item(self, row: link.Request, rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
        shown = [account for account in rows if not row.add or account["kind"] in row.add]
        return {"id": row.id, "name": row.name, "address": row.source or None, "number": row.number, "paired": row.paired,
                "wants_back": row.share_back, "expires_at": int(row.until.at), "accounts": shown, "blocked_reason": _blocked_reason(shown),
                "add_to": row.pair if row.add else None}

    async def open(self, request_id: str) -> dict[str, Any]:
        if self.inbox.find(request_id) is None:
            raise _gone()
        rows = await self.rows(ask=True)
        row = self.inbox.find(request_id)
        if row is None:
            raise _gone()
        return await self._item(row, rows)

    def confirms(self) -> list[dict[str, Any]]:
        return [{"id": out.row.id, "name": out.row.name, "number": out.row.number} for out in self._out.values() if out.row.state == "confirm"]

    async def body(self) -> dict[str, Any]:
        networks = await self._networks()
        shown = [row for row in self.inbox.requests if row.shown]
        rows = await self.rows() if shown else []
        self._look_again(rows)
        numbers = {row.pair: row.number for row in self.inbox.requests if row.state == "allowed" and row.digest and not row.used}
        problem = (self.problem or (_NOT_CONNECTED if networks.network and networks.tunnel is None else _CHANGED if networks.changed else None)
                   or (_FLOODED if self.tries.full() else None))

        def read() -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, str | None]:
            try:
                blocked, failed = page.blocks(), None
            except ProviderError as exc:
                blocked, failed = (), exc.message
            return ([{**row, "number": numbers.get(row["id"])} for row in _computers()],
                    [{"id": row.id, "name": row.name, "address": row.address or None} for row in blocked], page.discoverable(), failed)

        computers, blocked, discoverable, failed = await asyncio.to_thread(read)
        return {"name": node_peer._name(), "listening": self._listener is not None and self._listener.running, "discoverable": discoverable,
                "network": networks.network, "network_choices": [_choice(*row) for row in networks.choices],
                "problem": problem or failed, "incoming": [await self._item(row, rows) for row in shown], "confirm": self.confirms(),
                "computers": computers, "blocked": blocked}

    async def settings(self, body: Mapping[str, Any]) -> None:
        if body.keys() == {"discoverable"} and type(body["discoverable"]) is bool:
            await asyncio.to_thread(page.set_discoverable, body["discoverable"])
        elif "network" in body and not body.keys() - {"network", "interface", "address"} and all(isinstance(v, str) for v in body.values()):
            choices = [row for row in (await self._networks()).choices if body.items() <= _choice(*row).items()]
            choice = choices[0] if len(choices) == 1 else None
            if choice is None:
                raise _error("local_stale", "That network is not there any more. Refresh and choose again.", 409)
            await asyncio.to_thread(page.set_network, *choice)
        else:
            raise InvalidRequest("send discoverable (true or false) or network")
        self._found = None
        with contextlib.suppress(Exception):  # the watch says what is wrong
            await self._place()
        self._changed.set()


def _choice(address: str, interface: str) -> dict[str, str]:
    at = ipaddress.IPv4Interface(address)
    return {"network": str(at.network), "interface": interface, "address": str(at.ip)}


def _has_any(grant: store.Grant) -> bool:
    """Also one that is void: it comes back with its login."""
    return any(right.items or right.void for right in (grant.use, grant.manage, grant.tools))


def _has_right(row: Mapping[str, Any]) -> bool:
    """Whether a pairing may do anything here. Yes when nobody can say."""
    if any(row[key] for key in pair_store._FLAGS) or row.get("qwen") or row.get("mcp", {}).get("tools"):
        return True
    try:
        grant = store.grants(row["id"])
    except ProviderError:
        return True
    return grant is not None and _has_any(grant)


def _is_open(pair: str | None = None) -> bool:
    """Whether somebody new may ask here, or else whether any pairing, or this one, has a right left."""
    return page.discoverable() or any(_has_right(row) for row in pair_store.read()["inbound"] if pair in (None, row["id"]))


def _blocked_reason(rows: Iterable[dict[str, Any]]) -> str | None:
    return _SIGN_IN if all(row["reason"] for row in rows) else None


def _drop_grant(pair: str) -> None:
    if (found := store.grants(pair)) is not None and _has_any(found):
        store.set_grant(pair, use=(), manage=(), tools=(), expected=found.expected)


def _computers() -> list[dict[str, Any]]:
    found = []
    for row in pair_store.read()["inbound"]:
        try:
            grant = store.grants(row["id"])
        except ProviderError:
            continue
        if grant is not None and (grant.use.items or grant.manage.items):
            found.append({"id": row["id"], "name": row["name"], "use": nodes_api._named(grant.use.items),
                          "manage": nodes_api._named(grant.manage.items)})
    return found


def _used_ids() -> set[str]:
    return {row.id for row in (*store.config().members, *page.read().kept)}


def _used_devices() -> set[str]:
    return {row.device for row in (*store.config().members, *page.read().kept)}


def _seat_of(node_id: str) -> store.RemoteMember | page.Kept:
    for row in (*store.config().members, *page.read().kept):
        if row.id == node_id:
            return row
    raise InvalidRequest("there is no such account of another computer")


# ---------------------------------------------------------------------------
# For the server


def mount(app: FastAPI) -> Links:
    app.state.link = Links(app)
    return app.state.link


def _links(app: FastAPI) -> Links:
    return getattr(app.state, "link", None) or mount(app)


async def start(app: FastAPI) -> None:
    if app.state.pairing is not None:
        await _links(app).start()


async def stop(app: FastAPI) -> None:
    await _links(app).stop()


def waiting(app: FastAPI) -> int:
    """How many requests the person here has to answer."""
    return sum(row.shown for row in _links(app).inbox.requests)


def confirming(app: FastAPI) -> int:
    """How many computers wait until the person here has compared the number."""
    return len(_links(app).confirms())


def wanted(app: FastAPI) -> link_ports.Port | None:
    """Where the listener should be now. ``app.state.link_port`` says where it is."""
    return _links(app).wants


async def op(app: FastAPI, who: node_peer.Peer, asked: Any) -> dict[str, Any]:
    return await _links(app).op(who, asked)


def revoked(app: FastAPI, pair: str) -> None:
    """A pairing was revoked on its page."""
    _links(app).revoked(pair)


async def leave(app: FastAPI, device: str) -> None:
    """Tell a computer that nothing of it is used here any more. Never raises, and takes 3 s at most."""
    try:
        await nodes_api._finish(lambda: page.drop_links(*(row.id for row in page.links() if row.device == device and row.state in ("denied", "expired"))))
        await _links(app).leave(device)
    except Exception as exc:
        log.warning("a linked computer could not be told that it is not used any more: %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# The routes


def _fields(body: Mapping[str, Any], *names: str) -> list[Any]:
    if body.keys() != set(names):
        raise InvalidRequest("send exactly " + ", ".join(names) if names else "send an empty object")
    return [body[name] for name in names]


def _accounts(value: Any) -> list[tuple[store.Account, str | None]]:
    if (not isinstance(value, list) or not 1 <= len(value) <= 64
            or not all(isinstance(row, dict) and row.keys() == {"kind", "id", "stamp"} and isinstance(row["id"], str)
                       and is_account(row["kind"], row["id"]) and isinstance(row["stamp"], (str, type(None))) for row in value)):
        raise InvalidRequest("choose at least one account of this computer")
    if len({(row["kind"], row["id"]) for row in value}) != len(value):
        raise InvalidRequest("name each account once")
    return [((row["kind"], row["id"]), row["stamp"]) for row in value]


def _flags(*values: Any) -> None:
    if not all(type(value) is bool for value in values):
        raise InvalidRequest("expected true or false")


def _confirmed(value: Any) -> None:
    if value is not True:
        raise InvalidRequest("confirm it")


def _address(text: str) -> tuple[str, int]:
    match = re.fullmatch(r"([0-9]{1,3}(?:\.[0-9]{1,3}){3})(?::([1-9][0-9]{3,4}))?", text.strip())
    if match is None or not pair_network._private(match[1]) or not 1024 <= int(match[2] or 1024) <= 65535:
        raise _error("link_address", "Use an address on your WireGuard network.", 400)
    return match[1], int(match[2] or link.port())


def add_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    from .dashboard import Forbidden

    async def view(links: Links) -> dict[str, Any]:
        return await links.body()

    async def page_body(links: Links, **more: Any) -> dict[str, Any]:
        from . import accounts_api

        return {**await accounts_api.page_body(links.app), **more}

    async def add(links: Links, body: dict[str, Any], _: str) -> dict[str, Any]:
        ways = {"key": links.link_key, "code": links.link_code}
        how = next(iter(body.keys() - {"share_back"}), "")
        value, share_back = _fields(body, how, "share_back")
        _flags(share_back)
        if how not in (*ways, "address") or not isinstance(value, str) or not value.strip():
            raise InvalidRequest("send key, address or code, and share_back")
        made = await (links.link_new(*_address(value), share_back) if how == "address" else ways[how](value.strip(), share_back))
        return await page_body(links, added=made)

    async def search(links: Links, body: dict[str, Any], _: str) -> dict[str, Any]:
        _fields(body)
        return await links.search()

    async def own_accounts(links: Links, body: dict[str, Any], _: str) -> dict[str, Any]:
        _fields(body)
        rows = await links.rows(ask=True)
        return {"accounts": rows, "blocked_reason": _blocked_reason(rows)}

    async def remove(links: Links, body: dict[str, Any], link_id: str) -> dict[str, Any]:
        await links.remove(link_id)
        return await page_body(links)

    async def again(links: Links, body: dict[str, Any], link_id: str) -> dict[str, Any]:
        _fields(body)
        await links.again(link_id)
        return await page_body(links)

    async def confirm(links: Links, body: dict[str, Any], link_id: str) -> dict[str, Any]:
        [same] = _fields(body, "same")
        _flags(same)
        await links.confirm(link_id, same)
        return await page_body(links)

    async def opened(links: Links, body: dict[str, Any], request_id: str) -> dict[str, Any]:
        _fields(body)
        return await links.open(request_id)

    async def answer(links: Links, body: dict[str, Any], request_id: str) -> dict[str, Any]:
        said, accounts, manage, back, sure = _fields(body, "answer", "accounts", "manage", "back", "confirm")
        _flags(manage, back)
        _confirmed(sure)
        if said not in ("allow", "deny", "block") or said != "allow" and accounts != []:
            raise InvalidRequest("answer allow, deny or block, and name accounts only to allow them")
        await links.answer(request_id, said, _accounts(accounts) if said == "allow" else [], manage, back)
        return await view(links)

    async def allow(links: Links, body: dict[str, Any], _: str) -> dict[str, Any]:
        device, accounts, manage, sure = _fields(body, "device", "accounts", "manage", "confirm")
        _flags(manage)
        _confirmed(sure)
        if not isinstance(device, str):
            raise InvalidRequest("name the computer")
        await links.allow_paired(device, _accounts(accounts), manage)
        return await view(links)

    async def code(links: Links, body: dict[str, Any], _: str) -> dict[str, Any]:
        accounts, manage, sure = _fields(body, "accounts", "manage", "confirm")
        _flags(manage)
        _confirmed(sure)
        return await links.code(_accounts(accounts), manage)

    async def unblock(links: Links, body: dict[str, Any], block_id: str) -> dict[str, Any]:
        await asyncio.to_thread(page.unblock, block_id)
        return await view(links)

    async def settings(links: Links, body: dict[str, Any], _: str) -> dict[str, Any]:
        await links.settings(body)
        return await view(links)

    def endpoint(work: Callable[[Links, dict[str, Any], str], Awaitable[dict[str, Any]]] | None,
                 *, empty: bool = False) -> Callable[..., Awaitable[JSONResponse]]:
        async def route(request: Request) -> JSONResponse:
            if not _direct_dashboard(request):
                raise Forbidden("Other computers are linked only from the dashboard of this computer itself.")
            links = _links(request.app)
            try:
                if work is None:
                    return JSONResponse(await view(links))
                body = {} if empty else await asyncio.wait_for(pair_api._body(request, _MAX_BODY), 15)
                return JSONResponse(await work(links, body, request.path_params.get("item", "")))
            except QwenError:
                raise
            except asyncio.TimeoutError:
                raise _error("link", "The request took too long. Refresh and try again.", 504) from None
            except Exception as exc:
                log.warning("dashboard: linking computers: %s", type(exc).__name__)
            raise _error("link", "Linking is not available now. Refresh and try again.", 503) from None
        return route

    router.get(_PATH, name="link_status")(endpoint(None))
    for path, name, work in (("", "add", add), ("/search", "search", search), ("/accounts", "accounts", own_accounts), ("/allow", "allow", allow),
                             ("/code", "code", code), ("/requests/{item}/open", "open", opened), ("/requests/{item}", "answer", answer),
                             ("/{item}/again", "again", again), ("/{item}/confirm", "confirm", confirm)):
        router.post(_PATH + path, name="link_" + name, dependencies=writes)(endpoint(work))
    router.put(_PATH + "/settings", name="link_settings", dependencies=writes)(endpoint(settings))
    router.delete(_PATH + "/blocked/{item}", name="link_unblock", dependencies=writes)(endpoint(unblock, empty=True))
    router.delete(_PATH + "/{item}", name="link_remove", dependencies=writes)(endpoint(remove, empty=True))
