"""Finding another Neura in this computer's WireGuard network and asking it for its accounts, before the two are paired.

Public API: PORT, port, Tunnel, Networks, networks, number, commitment, Deadline, Rates, Tries, Request, Inbox, LinkError, leaving_by,
certificate, post, hello, Found, search.

Nobody can be told apart by an address: a hub relays, and one range can hide several computers. So both sides show a number made of
the certificate each of them sees and of one random value from each. The side that asks fixes its value (``commit``) before it
hears the other's and shows it only afterwards: whoever stands in the middle has one chance in a million with each try, and ``TRIES``
says how many there are for all of them together.

WireGuard itself cannot be asked for its peers without being administrator. Only an interface that is named like a tunnel, or that
the person confirmed, is searched or listened on: never a LAN.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import ssl
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from .. import wireguard
from ..identity import env
from . import devices, pair_network, transport

PORT = 47873
LIMIT = 16 * 1024
REQUEST_SECONDS = 3600
REVEAL_SECONDS = 30.0    # from /ask to the first /wait, which comes at once
ALIVE_SECONDS = 10.0     # one that asks every 2 s and was not heard of for this long has gone
MOST_WAITING = 3
ASKS = 3, 600.0          # per address
TRIES = (40, 3600.0), (200, 86400.0)  # from everybody: a chance of 1 in 5,000 a day, and a short flood is over in an hour
HELLOS = 5, 1.0
WAITS = 10, 1.0
SEARCH_AT_ONCE = 32
SEARCH_SECONDS = 1.0
POST_SECONDS = 10.0
_TUNNEL = re.compile(r"wireguard|^(wg|utun|tun)", re.I)


def port() -> int:
    """NEURA_LINK_PORT is for two computers that are played by one."""
    text = env("QWEN_PROXY_LINK_PORT") or ""
    return int(text) if re.fullmatch("[0-9]{4,5}", text) and 1024 <= int(text) <= 65535 else PORT


def is_hex(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


# ---------------------------------------------------------------------------
# The network


@dataclass(frozen=True)
class Tunnel:
    """This computer's place in the network that is searched, and that may ask."""

    address: str
    network: ipaddress.IPv4Network
    interface: str

    def accepts(self, address: str) -> bool:
        try:
            return wireguard._usable(ipaddress.IPv4Address(address), self.network)
        except ValueError:
            return False

    def others(self) -> list[str]:
        return [str(ip) for ip in self.network.hosts() if str(ip) != self.address]


@dataclass(frozen=True)
class Networks:
    """``tunnel`` None while there is none to use. ``network``: the one that was set or confirmed, also while it is not connected.
    ``choices``: (this computer's address there with the size of the network, interface) that the person could confirm. ``changed``: he
    confirmed one, and it is another one now."""

    tunnel: Tunnel | None = None
    network: str | None = None
    choices: tuple[tuple[str, str], ...] = ()
    changed: bool = False


def _like_a_tunnel(name: str) -> bool:
    return _TUNNEL.search(name) is not None and pair_network._rank((name, "")) != 3


def networks(setting: str, confirmed: tuple[str, str] | None) -> Networks:
    """``setting``: QWEN_PROXY_WIREGUARD. ``confirmed``: one of ``choices``. Only the very same address on the very same interface counts
    as confirmed: another VPN can have the same range."""
    rows = pair_network.interfaces()
    try:
        own = wireguard.interface(setting)
    except ValueError:
        own = None
    if own is not None:
        network = str(own.network)
        for name, address in rows:
            if address == str(own.ip):
                if _like_a_tunnel(name) or confirmed == (str(own), name):
                    return Networks(Tunnel(address, own.network, name), network)
                return Networks(choices=((str(own), name),), changed=confirmed is not None)
        return Networks(network=network)
    if confirmed is not None:
        was = ipaddress.IPv4Interface(confirmed[0])
        tunnels = [(name, address) for name, address in rows if _like_a_tunnel(name)]
        if (confirmed[1], str(was.ip)) in tunnels:
            return Networks(Tunnel(str(was.ip), was.network, confirmed[1]), str(was.network))
        others = [(f"{address}/24", name) for name, address in tunnels if name == confirmed[1] or ipaddress.IPv4Address(address) in was.network]
        return Networks(choices=tuple(others), changed=True) if others else Networks(network=str(was.network))
    return Networks(choices=tuple(dict.fromkeys((f"{address}/24", name) for name, address in rows if _like_a_tunnel(name))))


# ---------------------------------------------------------------------------
# The number


def commitment(nonce: str) -> str:
    return hashlib.sha256(bytes.fromhex(nonce)).hexdigest()


def number(pin: str, asks: str, answers: str) -> str:
    """``pin``: the certificate of the side that is asked, as the side that calls this sees it. ``asks``, ``answers``: the random
    values of the two."""
    digest = hashlib.sha256(b"neura-link-1" + bytes.fromhex(pin) + bytes.fromhex(asks) + bytes.fromhex(answers)).digest()
    return f"{int.from_bytes(digest, 'big') % 1_000_000:06d}"


# ---------------------------------------------------------------------------
# Who asks here


class Deadline:
    """By both clocks: one can stand still while the computer sleeps, the other can be put back."""

    def __init__(self, seconds: float) -> None:
        self.at = time.time() + seconds
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        return min(self.at - time.time(), self._end - time.monotonic())


class Rates:
    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], deque[float]] = {}

    def take(self, what: str, source: str, limit: tuple[int, float]) -> bool:
        most, seconds = limit
        now, times = time.monotonic(), self._seen.setdefault((what, source), deque(maxlen=most))
        if len(times) == most and now - times[0] < seconds:
            return False
        times.append(now)
        return True


class Tries:
    """How often a number was made here for somebody who asked, also when nobody saw it. ``before``: the times of an earlier run."""

    def __init__(self, before: Iterable[float] = ()) -> None:
        now = time.time()
        self._made: list[tuple[float, float | None]] = [(min(at, now), None) for at in before]

    def _recent(self, seconds: float) -> int:
        wall, steady = time.time(), time.monotonic()
        # By the clock that says it was later: one can be put forward.
        return sum(min(wall - at, wall - at if since is None else steady - since) < seconds for at, since in self._made)

    def full(self) -> bool:
        return any(self._recent(seconds) >= most for most, seconds in TRIES)

    def add(self) -> None:
        self._made = [*self._made[1 - TRIES[-1][0]:], (time.time(), time.monotonic())]

    def times(self) -> tuple[float, ...]:
        return tuple(at for at, _ in self._made)


@dataclass(eq=False)
class Request:
    """Somebody wants to use the accounts here. ``source``: the address that asks without a pairing, ``pair``: the inbound pairing that
    does, ``back``: the computer that this one uses already and that wants the same in return. ``state``: waiting, allowed, denied or
    expired, or left: a paired one gave everything back meanwhile. ``add``: for a pairing that may use something already, the kinds of account it still lacks."""

    name: str
    source: str = ""
    pair: str | None = None
    back: Any = field(default=None, repr=False)
    share_back: bool = False
    commit: str = field(default="", repr=False)
    pin: str = field(default="", repr=False)
    add: tuple[str, ...] = ()
    state: str = "waiting"
    number: str | None = None
    wants: bool = False  # the person here wants to use theirs too
    id: str = field(default_factory=lambda: "r-" + secrets.token_hex(6))
    wire: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    ours: str = field(default_factory=lambda: secrets.token_hex(32), repr=False)
    theirs: str | None = field(default=None, repr=False)
    token: str | None = field(default=None, repr=False)   # until it is handed over, once
    digest: str | None = field(default=None, repr=False)  # of the token
    used: bool = False                                    # the other side came with it
    until: Deadline = field(default_factory=lambda: Deadline(REQUEST_SECONDS))
    seen: float = field(default_factory=time.monotonic)

    @property
    def paired(self) -> bool:
        return self.pair is not None and not self.digest or self.back is not None

    @property
    def shown(self) -> bool:
        """Whether the person here is asked: without the other side's value there is no number yet."""
        return self.state == "waiting" and self.until.left() > 0 and (self.paired or self.theirs is not None)


class Inbox:
    """The requests of this run. A restart forgets them, and the other side asks again."""

    def __init__(self) -> None:
        self.requests: list[Request] = []

    def add(self, row: Request) -> None:
        """A paired one that asks again and again takes one place."""
        self.requests = [old for old in self.requests if old.commit or old.pair != row.pair or old.back != row.back or old.state == "waiting"]
        self.requests.append(row)

    def sweep(self) -> None:
        """Those that nobody answered, or that nobody came back for, are over."""
        now = time.monotonic()
        for row in list(self.requests):
            left = row.until.left()
            if row.state == "waiting" and (left <= 0 or row.commit and row.theirs is None and now - row.seen > REVEAL_SECONDS):
                row.state = "expired"
            elif row.state == "allowed" and row.digest and not row.used and left <= 0:
                row.state, row.token = "expired", None
            if left <= -600:
                self.requests.remove(row)

    def waiting(self) -> list[Request]:
        return [row for row in self.requests if row.state == "waiting" and row.until.left() > 0]

    def find(self, request_id: str) -> Request | None:
        return next((row for row in self.requests if row.id == request_id and row.shown), None)

    def of_pair(self, pair: str) -> Request | None:
        return next((row for row in self.waiting() if row.pair == pair), None)

    def busy(self, source: str) -> bool:
        """Whether an address has to wait. One that left without a word (``ALIVE_SECONDS``) may ask anew in its own place."""
        for row in self.waiting():
            if row.commit and row.source == source:
                if time.monotonic() - row.seen < ALIVE_SECONDS:
                    return True
                row.state = "expired"
        return len(self.waiting()) >= MOST_WAITING

    def known(self, wire: str, source: str) -> Request | None:
        return next((row for row in self.requests if row.source == source and row.commit and hmac.compare_digest(row.wire, wire)), None)

    def reveal(self, row: Request, nonce: str) -> bool:
        """Whether ``nonce`` is the value the other side had fixed. A wrong first one ends the request."""
        if not hmac.compare_digest(commitment(nonce), row.commit):
            if row.theirs is None:
                row.state = "expired"
            return False
        row.seen = time.monotonic()
        if row.theirs is None and row.state == "waiting":
            row.theirs, row.number = nonce, number(row.pin, nonce, row.ours)
        return True


# ---------------------------------------------------------------------------
# Asking another computer


class LinkError(Exception):
    """``status``: what the other side answered, None when nothing did. Never with an address, a pin or what was sent."""

    def __init__(self, status: int | None = None) -> None:
        super().__init__("no answer" if status is None else f"HTTP {status}")
        self.status = status


def _way(address: str) -> str | None:
    """Which of its addresses this computer would send from. Nothing is sent: to connect a UDP socket only looks the route up."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect((address, 9))
            return sock.getsockname()[0]
        except OSError:
            return None


def leaving_by(source: str, addresses: Iterable[str]) -> list[str]:
    """Those that this computer reaches through the interface with the address ``source``. To bind a connection to ``source`` is enough on
    Windows, which then refuses every other way; Linux and macOS choose the interface by the destination alone, so that what WireGuard
    does not route would leave by the default one. In a thread."""
    names = {address: name for name, address in pair_network.interfaces()}
    here = names.get(source)
    return [address for address in addresses if (way := _way(address)) == source or here is not None and names.get(way or "") == here]


async def _only_by(source: str, address: str) -> None:
    if not await asyncio.to_thread(leaving_by, source, [address]):
        raise LinkError


async def certificate(address: str, to: int, source: str, seconds: float = POST_SECONDS) -> str:
    """The certificate that answers there, as the pin for everything after it. ``source``: this computer's address in the tunnel, and
    nothing leaves by another interface."""
    await _only_by(source, address)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE  # the number, or a pin that is known, says whose it is
    writer = None
    try:
        async with asyncio.timeout(seconds):
            _, writer = await asyncio.open_connection(address, to, ssl=context, local_addr=(source, 0))
        return hashlib.sha256(writer.get_extra_info("ssl_object").getpeercert(binary_form=True)).hexdigest()
    except (OSError, ValueError, TypeError, asyncio.TimeoutError):
        raise LinkError from None
    finally:
        if writer is not None:
            writer.transport.abort()


async def post(address: str, to: int, pin: str, path: str, body: dict[str, Any], source: str, seconds: float = POST_SECONDS, *,
               token: str | None = None) -> dict[str, Any]:
    """The answer of the computer with the certificate ``pin``, and of no other. ``token``: the key of a pairing with it."""
    await _only_by(source, address)
    headers = {"Accept": "application/json", "Content-Type": "application/json", "Accept-Encoding": "identity"}
    if token is not None:
        headers[devices.PEER_HEADER] = token
    limits = aiohttp.ClientTimeout(total=seconds)
    status = None
    try:
        connector = aiohttp.TCPConnector(local_addr=(source, 0), force_close=True)
        async with aiohttp.ClientSession(connector=connector, timeout=limits, trust_env=False, auto_decompress=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as http:
            async with http.post(f"https://{address}:{to}{path}", data=json.dumps(body).encode(), headers=headers,
                                 ssl=aiohttp.Fingerprint(bytes.fromhex(pin)), allow_redirects=False) as reply:
                status = reply.status
                if (status == 200 and reply.content_type == "application/json"
                        and reply.headers.get("Content-Encoding", "identity") == "identity"):
                    return await transport._json(reply, LIMIT, "")
    except (aiohttp.ClientError, OSError, ValueError, TypeError, RecursionError, asyncio.TimeoutError):
        status = None
    raise LinkError(status)


async def hello(address: str, to: int, pin: str, source: str, seconds: float = POST_SECONDS) -> str:
    """The name of the Neura that answers there."""
    from .pairing import _name

    reply = await post(address, to, pin, "/hello", {}, source, seconds)
    if reply.keys() != {"neura", "name"} or reply["neura"] != 1 or not _name(reply["name"]):
        raise LinkError
    return reply["name"]


@dataclass(frozen=True)
class Found:
    address: str
    port: int
    pin: str = field(repr=False)
    name: str


async def search(tunnel: Tunnel, addresses: Iterable[str] | None = None) -> list[Found]:
    """Each Neura that wants to be found in the tunnel's network, or at ``addresses`` of it (:func:`leaving_by`)."""
    free, to = asyncio.Semaphore(SEARCH_AT_ONCE), port()

    async def look(address: str) -> Found | None:
        async with free:
            try:
                pin = await certificate(address, to, tunnel.address, SEARCH_SECONDS)
                return Found(address, to, pin, await hello(address, to, pin, tunnel.address, SEARCH_SECONDS))
            except LinkError:
                return None

    rows = await asyncio.gather(*map(look, tunnel.others() if addresses is None else addresses))
    return [row for row in rows if row is not None]
