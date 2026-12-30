"""Synthetic interfaces and real pinned TLS only on the test loopback."""

from __future__ import annotations

import asyncio
import ctypes
import ipaddress
import logging
import socket
import ssl
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import aiohttp
import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from qwen_proxy.local import pair_network as network, pair_store
from qwen_proxy.providers.errors import ProviderError

HOST = "127.0.0.1"
PIN = "ab" * 32


def test_addresses_only_lan_and_vpn(monkeypatch):
    rows = [("docker0", "172.17.0.1"), ("utun0", "10.9.1.1"), ("WireGuard", "172.31.255.254"),
            ("en0", "192.168.0.100"), ("Wi-Fi", "10.1.1.1"), ("wg0", "10.1.1.1"), ("Ethernet", "172.16.0.1")]
    rows += [("en0", ip) for ip in (HOST, "10.1", "10.0.01.1", "::1", "::ffff:10.1.1.1", "172.32.0.1", "172.15.1.1",
                                   "192.0.2.1", "169.254.1.1", "100.64.0.1", "8.8.8.8", "0.0.0.0", "localhost")]
    native = "_windows" if sys.platform == "win32" else "_unix"
    monkeypatch.setattr(network, native, lambda: rows)
    assert network.addresses() == ["192.168.0.100", "10.1.1.1", "172.16.0.1", "10.9.1.1", "172.31.255.254", "172.17.0.1"]
    monkeypatch.setattr(network, native, Mock(side_effect=OSError))
    assert network.addresses() == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_getifaddrs(monkeypatch, platform):
    family = b"\x10\x02" if platform == "darwin" else socket.AF_INET.to_bytes(2, sys.byteorder)
    sockaddr = ctypes.create_string_buffer(family + b"\0\0" + socket.inet_aton("192.168.1.4"))
    entries = []

    def get(first):
        pointer = None
        for name, flags in [(b"en0", 1), (b"down", 0), (b"loop", 9)]:
            entries.append(network._Interface(pointer, name, flags, ctypes.addressof(sockaddr)))
            pointer = ctypes.pointer(entries[-1])
        ctypes.memmove(first, ctypes.byref(pointer), ctypes.sizeof(pointer))
        return 0

    free = Mock()
    monkeypatch.setattr(network, "sys", SimpleNamespace(platform=platform, byteorder=sys.byteorder))
    monkeypatch.setattr(ctypes, "CDLL", lambda _: SimpleNamespace(getifaddrs=get, freeifaddrs=free))
    assert network.addresses() == ["192.168.1.4"]
    free.assert_called_once()


def test_windows_adapter_list(monkeypatch):
    sockaddr = ctypes.create_string_buffer(b"\x02\0\0\0" + socket.inet_aton("10.1.1.8"))
    entry = network._Unicast(address=ctypes.addressof(sockaddr), size=16)
    loop = network._Adapter(status=1, kind=24, name="Loopback", first=ctypes.pointer(entry))
    down = network._Adapter(status=2, kind=6, name="Down", next=ctypes.pointer(loop), first=ctypes.pointer(entry))
    wifi = network._Adapter(status=1, kind=71, name="Wi-Fi", description="LAN", next=ctypes.pointer(down),
                            first=ctypes.pointer(entry))

    def read(family, flags, reserved, buffer, size):
        assert family == socket.AF_INET
        if len(buffer) < 32768:
            ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32))[0] = 32768
            return 111
        ctypes.memmove(buffer, ctypes.byref(wifi), ctypes.sizeof(wifi))
        return 0

    monkeypatch.setattr(ctypes, "WinDLL", lambda _: SimpleNamespace(GetAdaptersAddresses=read), raising=False)
    assert network._windows() == [("Wi-Fi LAN", "10.1.1.8")]


@pytest.fixture
def loopback(monkeypatch):
    monkeypatch.setattr(network, "_PRIVATE", (ipaddress.IPv4Network(HOST + "/32"),))
    monkeypatch.setattr(network, "addresses", lambda: [HOST])
    return pair_store.identity()


async def test_no_bind_for_invalid_or_nonlocal(monkeypatch):
    listener = network.Listener()
    monkeypatch.setattr(network, "addresses", lambda: [HOST, "0.0.0.0", "10.0.0.1", "8.8.8.8"])
    bind = Mock(side_effect=AssertionError("unexpected socket"))
    monkeypatch.setattr(listener, "_bind", bind)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    for address, port, context in [(HOST, 0, ctx), ("0.0.0.0", 0, ctx), ("8.8.8.8", 0, ctx), ("10.0.0.2", 0, ctx),
                                   ("10.0.0.1", 0, None), ("10.0.0.1", 0, ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)),
                                   *(("10.0.0.1", p, ctx) for p in (False, -1, 443, 1023, 1.5, 65536, "2000"))]:
        with pytest.raises(ProviderError) as error:
            await listener.start(address, port, context, Response())
        assert error.value.http_status == 503
        assert not listener.running
    bind.assert_not_called()
    await listener.close()


async def test_endpoint_and_pin_before_any_network(monkeypatch):
    session = Mock(side_effect=AssertionError("unexpected request"))
    monkeypatch.setattr(aiohttp, "ClientSession", session)
    for endpoint in ("http://10.1.2.3:1234", "https://10.1.2.3", "https://127.0.0.1:8443", "https://localhost:8443",
                     "https://192.168.1.1:04444", "https://10.0.0.1:1023", "https://172.32.0.1:8443",
                     "https://10.0.0.1:65536", "https://8.8.8.8:8443", "https://10.0.0.1:8443/", "https://10.0.0.1:8443?",
                     "https://10.0.0.1:8443#", "https://SECRET@10.0.0.1:8443", "https://[::ffff:10.0.0.1]:8443"):
        with pytest.raises(ProviderError) as error:
            await network.exchange(endpoint, PIN, {})
        assert "SECRET" not in str(error.value)
    for pin, body in [(PIN + "\n", {}), ("gg" * 32, {}), (PIN[:-2], {}), (PIN, []), (PIN, {"x": float("nan")}),
                      (PIN, {"x": "x" * 16384})]:
        with pytest.raises(ProviderError):
            await network.exchange("https://10.1.2.3:1234", pin, body)
    session.assert_not_called()


async def test_exchange_real_tls_and_wrong_leaf(loopback, caplog, monkeypatch):
    calls = []

    async def app(scope, receive, send):
        request = Request(scope, receive)
        calls.append((scope, dict(request.headers), await request.json()))
        await JSONResponse({"paired": True})(scope, receive, send)

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    listener = network.Listener()
    ctx, pin = loopback
    port = await listener.start(HOST, 0, ctx, app)
    try:
        assert 1024 <= port <= 65535 and listener.running
        assert [s.getsockname() for s in listener._server.sockets] == [(HOST, port)]
        endpoint = f"https://{HOST}:{port}"
        with pytest.raises(ProviderError) as error:
            await network.exchange(endpoint, PIN, {"invite": "SECRET"})
        assert not calls and PIN not in str(error.value) and error.value.__context__ is None
        assert await network.exchange(endpoint, pin.upper(), {"invite": "SECRET"}) == {"paired": True}
        [(scope, headers, body)] = calls
        assert scope["server"] == (HOST, port) and scope["client"][0] == HOST
        assert (scope["scheme"], scope["method"], scope["raw_path"]) == ("https", "POST", b"/pair")
        assert not {"authorization", "cookie", "proxy-authorization", "x-qp-local-peer"} & headers.keys()
        assert headers["content-type"] == "application/json" and headers["accept-encoding"] == "identity"
        assert body == {"invite": "SECRET"}
        assert "/pair" not in caplog.text and "SECRET" not in caplog.text
    finally:
        await listener.close()
    assert not listener.running
    try:
        assert await listener.start(HOST, port, ctx, app) == port
    finally:
        await listener.close()


async def test_reject_bad_responses_without_following_or_retry(loopback):
    calls = []

    async def app(scope, receive, send):
        calls.append(scope["path"])
        await Request(scope, receive).body()
        await reply(scope, receive, send)

    async def oversized():
        yield b'{"x":"'
        yield b"x" * network._PAIR_LIMIT
        yield b'"}'

    ctx, pin = loopback
    listener = network.Listener()
    port = await listener.start(HOST, 0, ctx, app)
    try:
        replies = [Response("SECRET", 307, {"Location": "/target"}), JSONResponse({"x": "SECRET"}, 403),
                   JSONResponse({"x": "SECRET"}, headers={"content-encoding": "gzip"}), Response("{}", media_type="text/plain"),
                   StreamingResponse(oversized(), media_type="application/json"), JSONResponse([{}]),
                   Response(b'{"x":1,"x":2}', media_type="application/json"), Response(b'{"x":', media_type="application/json")]
        for reply in replies:
            with pytest.raises(ProviderError) as error:
                await network.exchange(f"https://{HOST}:{port}", pin, {"invite": "SECRET"})
            assert "SECRET" not in str(error.value) and error.value.code == "local_pair"
        assert calls == ["/pair"] * len(replies)
    finally:
        await listener.close()


async def test_sse_stop_disconnect_and_restart(loopback):
    started, stopped = asyncio.Event(), asyncio.Event()
    seen = []

    async def events():
        try:
            yield b"data: hello\n\n"
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def app(scope, receive, send):
        seen.append((scope["scheme"], scope["client"][0]))
        await StreamingResponse(events(), media_type="text/event-stream")(scope, receive, send)

    listener = network.Listener()
    ctx, pin = loopback
    port = await listener.start(HOST, 0, ctx, app)
    try:
        with pytest.raises(ProviderError):
            await listener.start(HOST, 0, ctx, app)
        with pytest.raises(ProviderError):
            await network.Listener().start(HOST, port, ctx, app)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            headers = {"X-Forwarded-For": "1.1.1.1", "X-Forwarded-Proto": "http"}
            async with http.post(f"https://{HOST}:{port}/events", headers=headers, ssl=aiohttp.Fingerprint(bytes.fromhex(pin))) as reply:
                assert await reply.content.readline() == b"data: hello\n"
                assert started.is_set() and not stopped.is_set()
                assert seen == [("https", HOST)]
                await asyncio.wait_for(listener.close(), 4)
                assert stopped.is_set() and not listener.running
        await listener.close()
        assert await listener.start(HOST, port, ctx, app) == port
    finally:
        await listener.close()


async def test_no_plaintext_or_nonprivate_peer(loopback, monkeypatch):
    ctx, pin = loopback
    calls = []

    async def app(scope, receive, send):
        calls.append(scope)
        await JSONResponse({})(scope, receive, send)

    listener = network.Listener()
    port = await listener.start(HOST, 0, ctx, app)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
            with pytest.raises(aiohttp.ClientError):
                await http.post(f"http://{HOST}:{port}/pair")
            monkeypatch.setattr(network, "_PRIVATE", ())
            with pytest.raises(aiohttp.ClientError):
                await http.post(f"https://{HOST}:{port}/pair", ssl=aiohttp.Fingerprint(bytes.fromhex(pin)),
                                headers={"X-Forwarded-For": "10.0.0.1"})
        assert not calls
    finally:
        await listener.close()


async def test_capacity_and_request_limit(loopback, monkeypatch):
    ctx, pin = loopback
    listener = network.Listener()
    delivered = []

    async def app(scope, receive, send):
        delivered.append(await Request(scope, receive).body())
        await JSONResponse({})(scope, receive, send)

    port = await listener.start(HOST, 0, ctx, app)
    endpoint = f"https://{HOST}:{port}"
    try:
        with monkeypatch.context() as limits:
            limits.setattr(network, "_CONNECTIONS", 0)
            with pytest.raises(ProviderError):
                await network.exchange(endpoint, pin, {})
        with monkeypatch.context() as limits:
            limits.setattr(network.transport, "_MAX_REQUEST", 1)
            with pytest.raises(ProviderError):
                await network.exchange(endpoint, pin, {})
        assert not delivered
        assert await network.exchange(endpoint, pin, {}) == {}
        assert delivered == [b"{}"]
    finally:
        await listener.close()


async def test_exchange_timeout_is_generic(loopback, monkeypatch):
    def fail(*args, **kwargs):
        raise asyncio.TimeoutError("SECRET")

    monkeypatch.setattr(aiohttp.ClientSession, "post", fail)
    with pytest.raises(ProviderError) as error:
        await network.exchange("https://127.0.0.1:8443", PIN, {})
    assert error.value.http_status == 504 and "SECRET" not in str(error.value) and error.value.__context__ is None
