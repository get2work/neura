"""Private TLS listeners and a single pinned pairing exchange. ``link`` looks for other computers, nothing here does."""

from __future__ import annotations

import asyncio
import ctypes
import ipaddress
import json
import logging
import re
import socket
import ssl
import sys
from collections.abc import Callable

import aiohttp
from uvicorn import Config
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.server import ServerState

from ..providers.errors import ProviderError
from ..wireguard import _PRIVATE
from . import transport

_CONNECTIONS = 32
_UNREAD = 16            # of them, those whose request has not come yet
_UNREAD_EACH = 6        # and of one address, behind which there can be several computers
_HANDSHAKE_SECONDS = 3
_HEADER_SECONDS = 5
_BODY_SECONDS = 5       # of the short ones
_PAIR_LIMIT = 16384
_SHORT = (b"/pair", b"/hello", b"/ask", b"/wait", b"/cancel", b"/back", b"/prove")  # answered at once, unlike a turn


def _private(address: str) -> bool:
    if not isinstance(address, str):
        return False
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return str(ip) == address and any(ip in network for network in _PRIVATE)


class _Interface(ctypes.Structure):
    pass


_Interface._fields_ = [("next", ctypes.POINTER(_Interface)), ("name", ctypes.c_char_p),
                       ("flags", ctypes.c_uint), ("address", ctypes.c_void_p)]


def _unix() -> list[tuple[str, str]]:
    libc = ctypes.CDLL(None)
    first = ctypes.POINTER(_Interface)()
    if libc.getifaddrs(ctypes.byref(first)):
        return []
    results = []
    try:
        current = first
        while current:
            row = current.contents
            current = row.next
            if not row.address or not row.flags & 1 or row.flags & 8:  # IFF_UP, IFF_LOOPBACK
                continue
            # Darwin's sockaddr starts with a length byte before the family.
            prefix = ctypes.string_at(row.address, 2)
            family = prefix[1] if sys.platform == "darwin" else int.from_bytes(prefix, sys.byteorder)
            if family == socket.AF_INET:
                results.append((row.name.decode(errors="replace"), socket.inet_ntoa(ctypes.string_at(row.address + 4, 4))))
    finally:
        libc.freeifaddrs(first)
    return results


# Leading fields of IP_ADAPTER_UNICAST_ADDRESS and IP_ADAPTER_ADDRESSES.
class _Unicast(ctypes.Structure):
    pass


class _Adapter(ctypes.Structure):
    pass


_Unicast._fields_ = [("alignment", ctypes.c_uint64), ("next", ctypes.POINTER(_Unicast)),
                     ("address", ctypes.c_void_p), ("size", ctypes.c_int)]
_Adapter._fields_ = [("alignment", ctypes.c_uint64), ("next", ctypes.POINTER(_Adapter)), ("id", ctypes.c_void_p),
                     ("first", ctypes.POINTER(_Unicast)), ("anycast", ctypes.c_void_p), ("multicast", ctypes.c_void_p),
                     ("dns", ctypes.c_void_p), ("suffix", ctypes.c_void_p), ("description", ctypes.c_wchar_p),
                     ("name", ctypes.c_wchar_p), ("physical", ctypes.c_ubyte * 8), ("length", ctypes.c_uint32),
                     ("flags", ctypes.c_uint32), ("mtu", ctypes.c_uint32), ("kind", ctypes.c_uint32), ("status", ctypes.c_uint32)]


def _windows() -> list[tuple[str, str]]:
    read = ctypes.WinDLL("iphlpapi").GetAdaptersAddresses
    size = ctypes.c_uint32(16384)
    for _ in range(3):
        buffer = ctypes.create_string_buffer(size.value)
        error = read(socket.AF_INET, 0, None, buffer, ctypes.byref(size))
        if not error:
            break
        if error != 111 or size.value > 4 * 1024 * 1024:  # ERROR_BUFFER_OVERFLOW
            return []
    else:
        return []
    results = []
    current = ctypes.cast(buffer, ctypes.POINTER(_Adapter))
    while current:
        row = current.contents
        current = row.next
        if row.status != 1 or row.kind == 24:  # IfOperStatusUp, IF_TYPE_SOFTWARE_LOOPBACK
            continue
        name = (row.name or "") + " " + (row.description or "")
        entry = row.first
        while entry:
            item = entry.contents
            entry = item.next
            if item.address and item.size >= 8 and ctypes.c_ushort.from_address(item.address).value == socket.AF_INET:
                results.append((name, socket.inet_ntoa(ctypes.string_at(item.address + 4, 4))))
    return results


def _rank(row: tuple[str, str]) -> int:
    name = row[0].lower()
    if re.search(r"virtual|vmware|vbox|vethernet|docker|hyper-v|host.only|^(veth|virbr|br-|bridge|vmnet)", name):
        return 3
    if re.search(r"wireguard|vpn|tailscale|zerotier|^(wg|utun|tun|tap|ppp)", name):
        return 2
    return 0 if name.startswith(("en", "eth", "wl", "wi-fi", "wifi")) else 1


def interfaces() -> list[tuple[str, str]]:
    """The name and the private address of each interface that is up."""
    try:
        rows = _windows() if sys.platform == "win32" else _unix()
    except (OSError, AttributeError, ValueError):
        return []
    return [(name, ip) for name, ip in sorted(rows, key=_rank) if _private(ip)]


def addresses() -> list[str]:
    return list(dict.fromkeys(ip for _, ip in interfaces()))


class _Protocol(H11Protocol):
    def __init__(self, config: Config, state: ServerState, listener: Listener) -> None:
        super().__init__(config=config, server_state=state, app_state={})
        self.listener = listener
        # Config(access_log=False) would change the dashboard's global logger.
        self.access_log = False
        self.logger = logging.Logger(__name__, logging.CRITICAL + 1)
        self.app = self._serve
        self._timer: asyncio.TimerHandle | None = None
        self._request: asyncio.Task | None = None

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        if (self.listener._state is not self.server_state or self.scheme != "https"
                or self.server != (self.config.host, self.config.port) or not self.client or not _private(self.client[0])
                or not self.listener._accepts(self.client[0])
                or len(self.tasks) >= _CONNECTIONS or not self.listener._room(self.client[0], len(self.connections))):
            transport.abort()
            return
        self.listener._unread[self] = self.client[0]
        self._timer = self.loop.call_later(_HEADER_SECONDS, transport.abort)

    def connection_lost(self, exc) -> None:
        self.listener._unread.pop(self, None)
        if self._timer:
            self._timer.cancel()
        if self._request and not self.cycle.response_complete and self.listener._state is self.server_state:
            self._request.cancel()
        super().connection_lost(exc)

    async def _serve(self, scope, receive, send) -> None:
        if not self._timer or self.listener._state is not self.server_state or self.transport.is_closing():
            self.transport.abort()
            return
        self._timer.cancel()
        self._request = asyncio.current_task()
        short = scope["raw_path"] in _SHORT
        end = self.loop.time() + (_BODY_SECONDS if short else 60)
        if not short:  # its key is looked at before its body
            self.listener._unread.pop(self, None)
        received = 0
        complete = False

        async def limited_receive():
            nonlocal received, complete
            if complete:
                return await receive()  # SSE disconnect watcher
            message = await asyncio.wait_for(receive(), end - self.loop.time())
            received += len(message.get("body", b""))
            if received > transport._MAX_REQUEST:
                self.transport.abort()
                raise ValueError
            complete = not message.get("more_body")
            if complete:
                self.listener._unread.pop(self, None)
            return message

        try:
            await asyncio.wait_for(self.config.app(scope, limited_receive, send), 20 if short else 86400)
        finally:
            self._request = None


class Listener:
    """``accepts``: which private addresses may ask at all."""

    def __init__(self, accepts: Callable[[str], bool] = lambda address: True) -> None:
        self._accepts = accepts
        self._server: asyncio.Server | None = None
        self._state: ServerState | None = None
        self._lock = asyncio.Lock()
        self._unread: dict[_Protocol, str] = {}  # the oldest first, with its address

    def _room(self, address: str, connections: int) -> bool:
        """Whether one more may come. One that says nothing makes place, the oldest first: a request follows its connection at once, so a
        computer that has one always gets through."""
        same = [row for row, source in self._unread.items() if source == address]
        if len(same) < _UNREAD_EACH:
            if len(self._unread) < _UNREAD and connections <= _CONNECTIONS:
                return True
            sources = list(self._unread.values())
            same = [row for row, source in self._unread.items() if sources.count(source) == max(map(sources.count, sources))]
        if not same:
            return False
        del self._unread[same[0]]
        same[0].transport.abort()
        return True

    @property
    def running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def start(self, address: str, port: int, context: ssl.SSLContext, app) -> int:
        async with self._lock:
            if (self._server is not None or not _private(address) or type(port) is not int
                    or port != 0 and not 1024 <= port <= 65535 or not callable(app)
                    or not isinstance(context, ssl.SSLContext) or context.protocol != ssl.PROTOCOL_TLS_SERVER
                    or address not in await asyncio.to_thread(addresses)):
                raise ProviderError("local_pair", "Cannot listen on this device address.", 503)
            try:
                return await self._bind(address, port, context, app)
            except (OSError, ValueError, RuntimeError):
                raise ProviderError("local_pair", "Cannot listen on this device address.", 503) from None

    async def _bind(self, address: str, port: int, context: ssl.SSLContext, app) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            option = socket.SO_EXCLUSIVEADDRUSE if sys.platform == "win32" else socket.SO_REUSEADDR
            sock.setsockopt(socket.SOL_SOCKET, option, 1)
            sock.bind((address, port))
            host, actual = sock.getsockname()
            if host != address or actual < 1024 or port and actual != port:
                raise ValueError

            # Uvicorn probes its argument as a zero-argument app factory on load.
            def dispatch(scope, receive, send):
                return app(scope, receive, send)

            config = Config(dispatch, host=address, port=actual, http="h11", ws="none", interface="asgi3", workers=1,
                            log_config=None, proxy_headers=False, lifespan="off", h11_max_incomplete_event_size=16384)
            config.load()
            state = ServerState()
            state.default_headers = [(b"connection", b"close")]
            server = await asyncio.get_running_loop().create_server(
                lambda: _Protocol(config, state, self), sock=sock, ssl=context, ssl_handshake_timeout=_HANDSHAKE_SECONDS,
                backlog=_CONNECTIONS, start_serving=False)
        except BaseException:
            sock.close()
            raise
        try:
            await server.start_serving()
        except BaseException:
            server.close()
            raise
        self._server, self._state = server, state
        return actual

    async def close(self) -> None:
        async with self._lock:
            server, state = self._server, self._state
            if server is None or state is None:
                return
            self._server = self._state = None
            server.close()
            if hasattr(server, "abort_clients"):
                server.abort_clients()  # includes pending TLS handshakes on Python 3.13+
            for connection in tuple(state.connections):
                connection.transport.abort()
            tasks = list(state.tasks)
            for task in tasks:
                task.cancel()
            closed = asyncio.create_task(server.wait_closed())
            try:
                await asyncio.wait([closed, *tasks], timeout=2)
            finally:
                closed.cancel()


async def exchange(endpoint: str, sha256: str, body: dict) -> dict:
    try:
        match = re.fullmatch(r"https://([0-9.]+):([1-9][0-9]{0,4})", endpoint)
        if (not match or not _private(match[1]) or not 1024 <= int(match[2]) <= 65535
                or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256) or not isinstance(body, dict)):
            raise ValueError
        data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > _PAIR_LIMIT:
            raise ValueError
        pin = aiohttp.Fingerprint(bytes.fromhex(sha256))
        headers = {"Accept": "application/json", "Content-Type": "application/json", "Accept-Encoding": "identity"}
        limits = aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
        async with aiohttp.ClientSession(timeout=limits, trust_env=False, auto_decompress=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as http:
            async with http.post(endpoint + "/pair", data=data, headers=headers, ssl=pin, allow_redirects=False) as reply:
                if (reply.status != 200 or reply.content_type != "application/json"
                        or reply.headers.get("Content-Encoding", "identity").lower() != "identity"):
                    raise ValueError
                return await transport._json(reply, _PAIR_LIMIT, "")
    except asyncio.TimeoutError:
        error = ProviderError("local_pair", "Device pairing timed out.", 504, uncertain=True)
    except (aiohttp.ClientError, OSError, ValueError, TypeError, RecursionError):
        error = ProviderError("local_pair", "Could not pair with this device.", 502, uncertain=True)
    raise error  # Do not chain TLS pins or remote payloads.
