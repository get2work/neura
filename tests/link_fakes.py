"""Two computers in one process for the tests of linking (local/link.py, server/link_api.py).

Real: two apps with a home each, their link listeners with TLS, certificates, pairings, grants and the page's file. Fake: the
interfaces (two loopback addresses that are called wg0), the routes, which lead through them, and, unless a test brings a Chrome, who is signed in to Qwen. Which computer
runs is a context variable, which tasks, threads and the connections of a listener take over from whoever started them."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import socket
import sys
import time
from contextvars import ContextVar, copy_context
from types import SimpleNamespace

import httpx
import pytest

from qwen_proxy import accounts, identity
from qwen_proxy.local import devices, link, pair_network, pair_store
from qwen_proxy.nodes import client, page
from qwen_proxy.ports.report import Report
from qwen_proxy.server import link_api, link_ports, nodes_api, shared_web
from qwen_proxy.server.app import create_app

HERE: ContextVar = ContextVar("computer")
_ENTERED: ContextVar[tuple] = ContextVar("entered", default=())  # of this task: others can be in the same computer
NETWORK = "127.0.0.0/24"
LINK = "/ui/api/link"
BASE = "http://127.0.0.1:8090"


class Computer:
    """``web``, ``code``: who is signed in to the default accounts. ``rows``: its interfaces.
    ``routed``: whether the tunnel is the way to an address."""

    def __init__(self, name: str, address: str, home, backend=None) -> None:
        self.name, self.address, self.home = name, address, home
        self.rows = [("wg0", address)]
        self.routed = lambda address: True
        self.web: str | None = f"{name}@example.com"
        self.code: str | None = None
        self.seen = {"web": False, "code": False}  # whether Qwen was asked whose they are
        self.asked = 0
        with self:
            self.app = create_app(backend or (lambda: (_ for _ in ()).throw(AssertionError("Qwen"))))
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 5)), base_url=BASE, timeout=60)
        self.safe: dict[str, str] = {}

    def __enter__(self):
        _ENTERED.set((*_ENTERED.get(), HERE.set(self)))
        return self

    def __exit__(self, *_):
        *before, token = _ENTERED.get()
        _ENTERED.set(tuple(before))
        HERE.reset(token)

    @property
    def links(self) -> link_api.Links:
        return self.app.state.link

    async def start(self, *, network: str | None = NETWORK) -> None:
        with self:
            self.home.mkdir(parents=True, exist_ok=True)
            if network is not None:
                await asyncio.to_thread(page.set_network, f"{self.address}/{network.partition('/')[2]}", "wg0")
            await self.app.state.pairing.start()
            await link_api.start(self.app)
            token = (await self.http.get("/ui/api/session")).json()["token"]
            self.safe = {"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"}

    async def stop(self) -> None:
        with self:
            await link_api.stop(self.app)
            await self.app.state.pairing.close()
            await self.http.aclose()

    async def restart(self) -> None:
        """Of what links it; the rest of the app stays."""
        with self:
            await link_api.stop(self.app)
            link_api.mount(self.app)
            await link_api.start(self.app)
        await self.listens()

    async def listens(self, on: bool = True) -> None:
        """Once its link listener runs, or does not: it is started in the background."""
        async with asyncio.timeout(60):
            while (self.links._listener is not None and self.links._listener.running) is not on:
                await asyncio.sleep(0.01)

    def login(self, *, web: str | None = None, code: str | None = None) -> None:
        """Somebody signs in; Neura has not asked who."""
        if web is not None:
            self.web, self.seen["web"] = web, False
        if code is not None:
            self.code, self.seen["code"] = code, False

    async def call(self, method: str, path: str = "", body=None, *, code: int = 200, **more):
        with self:
            reply = await self.http.request(method, path if path.startswith("/ui") else LINK + path, json=body,
                                            headers=self.safe if method != "GET" else {}, **more)
        assert reply.status_code == code, (self.name, method, path, reply.status_code, reply.text)
        self.private(reply.text)
        return reply.json() if code == 200 else reply.json()["error"]

    def private(self, text: str) -> None:
        """Nothing of the pairings, the links or the logins is in an answer."""
        with self:
            data = pair_store.read()
            secret = [*(row["digest"] for row in data["inbound"]), *(v for row in data["outbound"] for v in (row["token"], row["sha256"])),
                      self.links.pin, *filter(None, (self.web, self.code))]
            secret += [v for row in self.links.inbox.requests for v in (row.ours, row.theirs, row.token, row.digest, row.wire, row.commit) if v]
            secret += [v for out in self.links._out.values() for v in (out.pin, out.nonce, out.wire, (out.reply or {}).get("token")) if v]
            secret += [login for a in (("browser", "default"), ("code", "default")) if (login := accounts.confirmed_login(
                "default" if a[0] == "browser" else accounts.CODE_LOGIN))]
        assert not any(word and word in text for word in secret)

    async def view(self) -> dict:
        return await self.call("GET")

    async def incoming(self, seconds: float = 60) -> dict:
        """The one request that waits for the person here."""
        async with asyncio.timeout(seconds):
            while not (rows := (await self.view())["incoming"]):
                await asyncio.sleep(0.02)
        [row] = rows
        return row

    async def allow(self, row: dict | None = None, *kinds: str, back: bool = False, manage: bool = True, code: int = 200, **more):
        """Open the banner and allow the default accounts that can be, or only those of ``kinds``."""
        row = await self.call("POST", f"/requests/{(row or await self.incoming())['id']}/open", {})
        chosen = [{key: a[key] for key in ("kind", "id", "stamp")} for a in row["accounts"] if a["stamp"] and (not kinds or a["kind"] in kinds)]
        return await self.call("POST", f"/requests/{row['id']}", {
            "answer": "allow", "accounts": chosen, "manage": manage, "back": back, "confirm": True, **more}, code=code)

    async def refuse(self, answer: str = "deny", row: dict | None = None):
        row = row or await self.incoming()
        return await self.call("POST", f"/requests/{row['id']}", {
            "answer": answer, "accounts": [], "manage": False, "back": False, "confirm": True})

    async def ask(self, other, *, share_back: bool = False, code: int = 200):
        """Choose Link for the address of ``other``; the accounts body."""
        return await self.call("POST", "", {"address": other.address, "share_back": share_back}, code=code)

    def rows_of(self, body: dict, state: str | None = None) -> list[dict]:
        return [row for kind in ("browser", "code") for row in body[kind] if row["device"] and state in (None, row["device"]["state"])]

    async def until(self, state: str, count: int = 1, seconds: float = 60) -> list[dict]:
        """The rows of other computers in that state, once there are so many."""
        end = time.monotonic() + seconds
        while len(rows := self.rows_of(body := await self.call("GET", "/ui/api/accounts"), state)) < count:
            assert time.monotonic() < end, [(row["label"], row["device"]) for row in self.rows_of(body)]
            await asyncio.sleep(0.02)
        self.last = body
        return rows

    def pairs(self) -> dict:
        with self:
            return pair_store.read()

    def file(self, name: str) -> dict:
        path = self.home / "local-pairing" / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def free_port() -> int:
    with socket.socket() as one, socket.socket() as two:
        while True:
            one.bind(("127.0.0.1", 0))
            try:
                two.bind(("127.0.0.2", one.getsockname()[1]))
                return one.getsockname()[1]
            except OSError:
                one.close()
                one.__init__()


def firewall(address: str, port: int) -> Report:
    """In place of this computer's own."""
    return Report("unknown", "")


def prepare(monkeypatch, *, chrome: bool = False) -> int:
    """``chrome``: a test has real accounts with fake Chromes, so nothing about the logins is replaced."""
    monkeypatch.setattr(link_ports, "check", lambda *where: firewall(*where))
    for module in (pair_network, pair_store, devices):
        monkeypatch.setattr(module, "_PRIVATE", (ipaddress.IPv4Network("127.0.0.0/8"),))
    real = identity.data_dir
    monkeypatch.setattr(identity, "data_dir", lambda: found.home if (found := HERE.get(None)) is not None else real())
    monkeypatch.setattr(identity, "system_name", lambda: found.name if (found := HERE.get(None)) is not None else "")
    monkeypatch.setattr(pair_network, "interfaces", lambda: HERE.get().rows)
    monkeypatch.setattr(link, "leaving_by", lambda source, addresses: [
        address for address in addresses if (found := HERE.get(None)) is None or found.routed(address)], raising=False)
    monkeypatch.setattr(client, "contextvars", SimpleNamespace(Context=copy_context))  # a status is asked in an empty one
    port = free_port()
    monkeypatch.setenv("NEURA_LINK_PORT", str(port))
    for name, seconds in {"LOOK_SECONDS": 0.2, "WAIT_SECONDS": 0.05, "ASK_SECONDS": 0.05, "MISSING_SECONDS": 0.2}.items():
        monkeypatch.setattr(link_api, name, seconds)
    if not chrome:
        _logins(monkeypatch)
    return port


def _logins(monkeypatch) -> None:
    class Code:
        @property
        def confirmed(self):
            return HERE.get().code is not None and HERE.get().seen["code"]

        problem = None

        async def confirm(self):
            here = HERE.get()
            here.asked += 1
            if here.code is not None:
                await asyncio.to_thread(accounts.note_code_login, here.code)
                here.seen["code"] = True

    class Switches:
        @property
        def logged_in(self):
            return HERE.get().web is not None

    async def ask(app) -> None:
        here = HERE.get()
        here.asked += 1
        if here.web is not None:
            await asyncio.to_thread(accounts.note_default_login, here.web)
            here.seen["web"] = True

    def available() -> list[dict]:
        here = HERE.get()
        return [{"id": "default", "label": "default", "identity": accounts.confirmed_login("default")}] if here.web and here.seen["web"] else []

    auth = SimpleNamespace(load=lambda: HERE.get().code)
    for module in (link_api, nodes_api):
        monkeypatch.setattr(module, "DEFAULT_CODE", SimpleNamespace(route=SimpleNamespace(auth=auth)))
        monkeypatch.setattr(module, "DEFAULT_WEB", SimpleNamespace(switches=Switches()))
    monkeypatch.setattr(nodes_api, "RUNTIMES", SimpleNamespace(shared_code=Code()))
    monkeypatch.setattr(nodes_api, "_ask_default", ask)
    monkeypatch.setattr(shared_web, "available", available)


@contextlib.asynccontextmanager
async def two(monkeypatch, tmp_path, *, chrome: bool = False, start: bool = True, **backends):
    """(the Mac mini, which has no account of its own in most tests, and the Flow Z13)"""
    if sys.platform == "darwin":
        pytest.skip("macOS has no loopback address but 127.0.0.1")
    port = prepare(monkeypatch, chrome=chrome)
    mac = Computer("Mac mini", "127.0.0.1", tmp_path / "mac", backends.get("mac"))
    z13 = Computer("Flow Z13", "127.0.0.2", tmp_path / "z13", backends.get("z13"))
    mac.port = z13.port = port
    try:
        if start:
            for computer in (mac, z13):
                await computer.start()
            for computer in (mac, z13):
                await computer.listens()
        yield mac, z13
    finally:
        for computer in (mac, z13):
            await computer.stop()


async def post(port: int, path: str, body, *, to: str = "127.0.0.2", source: str = "127.0.0.1", pin: str | None = None, headers=None) -> tuple[int, dict]:
    """A raw request to a link listener: (status, answer); status 0 when it closed the connection."""
    import aiohttp

    connector = aiohttp.TCPConnector(local_addr=(source, 0), force_close=True)
    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=20)) as http:
        try:
            async with http.post(f"https://{to}:{port}{path}", data=body if isinstance(body, bytes) else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})},
                                 ssl=aiohttp.Fingerprint(bytes.fromhex(pin)) if pin else False) as reply:
                return reply.status, await reply.json()
        except (aiohttp.ClientError, OSError):
            return 0, {}


__all__ = ["Computer", "HERE", "LINK", "NETWORK", "free_port", "link", "post", "prepare", "two"]
