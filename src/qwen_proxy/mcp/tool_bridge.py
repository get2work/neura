"""Paired tools over the existing private listener. No forwarding to another bridge.

The outbound end can ask directly, or offer its own tools on a short long poll.
Each poll can carry one job back; its response frees the socket before execution.
Only the original pair can renew or complete that job, on separate short requests.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import random
import re
import secrets
import time
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass, field

from ..local import devices, pair_store, pairing, transport
from ..settings import get_settings
from ..tools import _DIRECT_DECODER
from . import sharing

_WIRE = 512 * 1024
_TEXT = 64 * 1024
_DEFINITIONS = 256 * 1024
_POLL = 6
_GRACE = 3
_CHECK = 2
_LEASE = 8
_WORK = 135
_SHORT = 4
_EMPTY = {"revision": None, "tools": []}


def _require(condition) -> None:
    if not condition:
        raise devices.forbidden()


def _keys(value, *keys: str) -> None:
    _require(isinstance(value, dict) and value.keys() == set(keys))


def _id(value) -> None:
    _require(isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value))


def _name(value) -> None:
    _require(pair_store.mcp_name(value) and sharing._safe_text(value, set()) and not sharing._recursive(value))


def _json(value, limit: int, token: str = "") -> str:
    from ..server import eventlog

    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    _require(len(text.encode()) <= limit and (not token or token not in text) and eventlog.mask(text) == text)
    return text


def _catalog(value: dict) -> dict:
    _keys(value, "revision", "tools")
    tools = value["tools"]
    _require(isinstance(tools, list) and len(tools) <= pair_store.MAX_MCP_TOOLS)
    if tools or value["revision"] is not None:
        _id(value["revision"])
    seen = set()
    for item in tools:
        _keys(item, "server", "tool")
        _name(item["server"])
        _name(item["tool"])
        seen.add((item["server"], item["tool"]))
    _require(len(seen) == len(tools))
    _json(value, _DEFINITIONS)
    return value


def _validate(request: dict) -> None:
    if request["op"] == "describe":
        _keys(request, "op", "revision", "server")
    else:
        _keys(request, "op", "revision", "server", "tool", "arguments")
        _require(request["op"] == "call" and isinstance(request["arguments"], dict))
        _name(request["tool"])
        _require(sharing._safe_text(_json(request["arguments"], _TEXT), set()))
    _id(request["revision"])
    _name(request["server"])


def _allowed(catalog: dict, request: dict) -> set[str]:
    names = {item["tool"] for item in catalog["tools"] if item["server"] == request["server"]}
    _require(names and request["revision"] == catalog["revision"]
             and (request["op"] == "describe" or request["tool"] in names))
    return names


def _result(value: dict, request: dict, catalog: dict, token: str = "") -> dict:
    allowed = _allowed(catalog, request)
    if request["op"] == "call":
        _keys(value, "text")
        text = value["text"]
        _require(isinstance(text, str) and len(text.encode()) <= _TEXT and not text.startswith("Error:")
                 and sharing._safe_text(text, set()))
        _json(value, _WIRE, token)
    else:
        _keys(value, "tools")
        tools = value["tools"]
        _require(isinstance(tools, list) and len(tools) == len(allowed))
        for item in tools:
            _keys(item, "tool", "description", "schema")
            _require(item["tool"] in allowed and isinstance(item["description"], str)
                     and isinstance(item["schema"], dict) and item["schema"].get("type") == "object")
            allowed.remove(item["tool"])
        _require(sharing._safe_text(_json(value, _DEFINITIONS, token), set()))
    return value


def _inbound(token: str) -> dict:
    _require(pairing._token(token))
    digest = pairing._digest(token)
    for row in pair_store.read()["inbound"]:
        if hmac.compare_digest(row["digest"], digest):
            return row
    raise devices.forbidden()


def _pair(key: str) -> dict | devices._Device:
    _require(isinstance(key, str) and re.fullmatch("d-[0-9a-f]{32}", key))
    data = pair_store.read()
    matches = [r for side in ("inbound", "outbound") for r in data[side] if r["id"] == key]
    _require(len(matches) == 1)
    if "digest" in matches[0]:
        return matches[0]
    device = devices._select(key)
    _require(device.paired and device == devices._device(matches[0], paired=True))
    return device


@dataclass
class _Offer:
    digest: str = field(repr=False)
    catalog: dict
    nonce: str
    expiry: float
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    job: _Job | None = None
    waiting: bool = True


@dataclass
class _Job:
    request: dict = field(repr=False)
    answer: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    delivered: bool = False


class ToolBridge:
    def __init__(self, local_ready=None, *, turn=None) -> None:
        from .transfer import Transfers

        self.transfers = Transfers(self._open)
        self.local_ready = local_ready or (lambda model: False)
        self.turn = turn or (lambda *, agent=False: nullcontext())
        self._watcher: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._arrived = asyncio.Event()
        self._workers: dict[str, tuple[str, asyncio.Task]] = {}
        self._running: set[asyncio.Task] = set()
        self._offers: dict[str, _Offer] = {}
        self._tickets: dict[str, tuple[str, str, float]] = {}
        self._history = deque(maxlen=100)
        self._discovery = asyncio.Lock()

    def _open(self) -> None:
        _require(self._watcher is not None and get_settings().ui is True)

    async def start(self) -> None:
        if self._watcher is None and get_settings().ui is True:
            self._watcher = asyncio.create_task(self._watch())

    async def close(self) -> None:
        self.transfers.clear()
        if self._watcher is None:
            return
        tasks = [self._watcher, *self._running, *(task for _, task in self._workers.values())]
        self._watcher = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
        self._offers.clear()
        self._tickets.clear()
        self._discovery = asyncio.Lock()
        self._wake = asyncio.Event()
        self._arrived = asyncio.Event()

    def changed(self) -> None:
        self._wake.set()

    def activity(self) -> list[dict]:
        return [dict(item) for item in self._history]

    async def _run(self, function, *args):
        try:
            self._open()
            # Reserve room for active/reply messages even if local callers pile up.
            _require(len(self._running) < (48 if function == self._peer else 32))
            task = asyncio.create_task(function(*args))
            self._running.add(task)
            try:
                return await asyncio.wait_for(task, _WORK + 20)
            finally:
                self._running.discard(task)
        except asyncio.CancelledError:
            if self._watcher is not None:
                raise
        except Exception:
            pass
        raise devices._failed() from None

    async def peer(self, token: str, body: dict) -> dict:
        return await self._run(self._peer, token, body)

    async def request(self, device: str, request: dict) -> dict:
        return await self._run(self._request, device, request)

    async def sources(self) -> list[dict]:
        return await self._run(self._sources)

    async def _post(self, device: devices._Device, payload: dict, timeout: int = _SHORT,
                    *, offering: dict | None = None) -> dict:
        _json(payload, _WIRE, device.token)
        _require(await asyncio.to_thread(_pair, device.id) == device)
        if offering is not None:
            _require(await asyncio.to_thread(sharing.catalog, device.id) == offering)
        self._open()
        async with devices._request(device, {"mcp": payload}, timeout=timeout) as response:
            result = await transport._json(response, _WIRE, device.token)
        _require(await asyncio.to_thread(_pair, device.id) == device)
        self._open()
        return result

    async def _source(self, row: dict) -> dict:
        source = {"id": row["id"], "name": row["name"]}
        try:
            device = devices._device(row, paired=True)
            catalog = _catalog(await self._post(device, {"op": "catalog"}))
            return dict(source, online=True, **catalog)
        except Exception:
            return dict(source, online=False, revision=None, tools=[])

    def _live(self, row: dict) -> _Offer | None:
        offer = self._offers.get(row["id"])
        if offer and offer.digest == row["digest"] and offer.expiry > time.monotonic():
            return offer
        return None

    async def _sources(self) -> list[dict]:
        async with self._discovery:
            before = await asyncio.to_thread(pair_store.read)
            rows = await asyncio.gather(*(self._source(row) for row in before["outbound"]))
            data = await asyncio.to_thread(pair_store.read)
        self._open()
        result = [row for pair, row in zip(before["outbound"], rows) if pair in data["outbound"]]
        for row in data["inbound"]:
            offer = self._live(row)
            catalog = offer.catalog if offer else _EMPTY
            result.append({"id": row["id"], "name": row["name"], "online": bool(offer),
                           "revision": catalog["revision"], "tools": [dict(t) for t in catalog["tools"]]})
        return result

    async def _record(self, direction: str, key: str, name: str, request: dict, operation):
        start = time.monotonic()
        status = "error"
        try:
            result = await operation
            status = "ok"
            return result
        finally:
            if request["op"] == "call":
                label = name if sharing._safe_text(name, set()) else "Paired device"
                self._history.appendleft({"at": int(time.time()), "device": key, "name": label,
                                          "server": request["server"], "tool": request["tool"],
                                          "direction": direction, "status": status,
                                          "duration_ms": int((time.monotonic() - start) * 1000)})

    async def _request(self, key: str, request: dict) -> dict:
        # Snapshot nested arguments before preflight; do not permit JSON coercions.
        snapshot = _DIRECT_DECODER.decode(_json(request, _TEXT + 1024))
        _require(snapshot == request)
        _validate(snapshot)
        pair = await asyncio.to_thread(_pair, key)
        if isinstance(pair, dict):
            work = self._reverse(pair, snapshot)
            name = pair["name"]
        else:
            work = self._direct(pair, snapshot)
            name = pair.name
        return await self._record("sent", key, name, snapshot, work)

    async def _direct(self, device: devices._Device, request: dict) -> dict:
        ready = await self._post(device, {"op": "prepare"})
        _keys(ready, "catalog", "ticket")
        _id(ready["ticket"])
        catalog = _catalog(ready["catalog"])
        _allowed(catalog, request)
        payload = {"op": "execute", "ticket": ready["ticket"], "request": request}
        result = await self._post(device, payload, _WORK + 10)
        return _result(result, request, catalog, device.token)

    async def _peer(self, token: str, body: dict) -> dict:
        _keys(body, "mcp")
        message = body["mcp"]
        _json(message, _WIRE, token)
        row = await asyncio.to_thread(_inbound, token)
        self._open()
        key, op = row["id"], message["op"]
        if op in ("catalog", "prepare"):
            _keys(message, "op")
            catalog = _catalog(await asyncio.to_thread(sharing.catalog, key))
            _require((await asyncio.to_thread(_inbound, token))["id"] == key)
            self._open()
            if op == "catalog":
                return catalog
            now = time.monotonic()
            self._tickets = {k: t for k, t in self._tickets.items() if t[2] > now}
            _require(catalog["tools"] and len(self._tickets) < 128
                     and sum(t[0] == key for t in self._tickets.values()) < 8)
            ticket = secrets.token_hex(16)
            self._tickets[ticket] = (key, catalog["revision"], now + 10)
            return {"catalog": catalog, "ticket": ticket}
        if op == "execute":
            _keys(message, "op", "ticket", "request")
            _id(message["ticket"])
            request = message["request"]
            _validate(request)
            owner, revision, expires = self._tickets[message["ticket"]]
            _require(key == owner and revision == request["revision"] and time.monotonic() < expires)
            del self._tickets[message["ticket"]]  # Consume before any await, even on failure.
            with self.turn():
                _allowed(_catalog(await asyncio.to_thread(sharing.catalog, key)), request)
                return await self._serve(row, token, request)
        if op == "poll":
            _keys(message, "op", "id", "catalog")
            _id(message["id"])
            catalog = _catalog(message["catalog"])
            _require(catalog["tools"])
            return await self._poll(row, token, catalog, message["id"])
        if op == "active":
            _keys(message, "op", "id")
        else:
            _require(op == "reply")
            _keys(message, "op", "id", "result")
        _id(message["id"])
        offer = self._live(row)
        _require(offer and message["id"] == offer.nonce)
        job = offer.job
        _require(job and job.delivered and not job.answer.done())
        if op == "active":
            offer.expiry = time.monotonic() + _LEASE
        else:
            result = message["result"]
            if result is not None:
                _result(result, job.request, offer.catalog, token)
            job.answer.set_result(result)
            offer.expiry = time.monotonic() + _GRACE
        return {"ok": True}

    async def _poll(self, row: dict, token: str, catalog: dict, nonce: str) -> dict:
        # Leave at least half the listener's 32 connections for real traffic.
        key = row["id"]
        old = self._offers.get(key)
        _require(sum(o.waiting for o in self._offers.values()) < 16)
        if old:
            _require(not old.waiting and old.nonce != nonce)
            if old.job and not old.job.answer.done():
                old.job.answer.set_result(None)  # Reconnect does not re-deliver an interrupted job.
        offer = _Offer(row["digest"], catalog, nonce, time.monotonic() + _POLL + _GRACE)
        self._offers[key] = offer
        self._arrived.set()
        self._arrived = asyncio.Event()
        try:
            try:
                await asyncio.wait_for(offer.ready.wait(), _POLL)
            except asyncio.TimeoutError:
                pass
            _require((await asyncio.to_thread(_inbound, token))["id"] == key)
            self._open()
            job = offer.job
            if job is None or job.answer.done():
                offer.expiry = time.monotonic() + _GRACE
                return {"id": nonce, "request": None}
            _require(self._live(row) is offer)
            offer.expiry = time.monotonic() + _LEASE
            job.delivered = True
            return {"id": nonce, "request": job.request}
        except BaseException:
            self._offers.pop(key, None)
            if offer.job and not offer.job.answer.done():
                offer.job.answer.set_result(None)
            raise
        finally:
            offer.waiting = False

    async def _reverse(self, row: dict, request: dict) -> dict:
        # A describe can finish just before the next poll arrives. Wait for it,
        # never enqueue arguments for a disconnected or differently granted peer.
        while True:
            offer = self._live(row)
            _require(offer)
            _allowed(offer.catalog, request)
            if offer.waiting and offer.job is None:
                break
            try:
                await asyncio.wait_for(self._arrived.wait(), offer.expiry - time.monotonic())
            except asyncio.TimeoutError:
                # A busy owner may have renewed this lease without starting a new poll.
                continue
        job = offer.job = _Job(request)
        offer.ready.set()
        try:
            while not job.answer.done():
                await asyncio.wait({job.answer}, timeout=_CHECK)
                _require(self._live(row) is offer or job.answer.done())
                pair = await asyncio.to_thread(_pair, row["id"])
                _require(pair["digest"] == row["digest"])
                self._open()
            result = job.answer.result()
            _require(result is not None)
            return result
        finally:
            job.answer.cancel()
            offer.job = None

    async def _serve(self, pair, token: str, request: dict, nonce: str | None = None) -> dict:
        reverse = nonce is not None
        key = pair.id if reverse else pair["id"]
        name = pair.name if reverse else pair["name"]

        async def check() -> dict:
            catalog = _catalog(await asyncio.to_thread(sharing.catalog, key))
            _allowed(catalog, request)
            if reverse:
                _require(await asyncio.to_thread(_pair, key) == pair)
            else:
                _require((await asyncio.to_thread(_inbound, token))["id"] == key)
            self._open()
            return catalog

        async def execute() -> dict:
            if reverse:
                await self._active(pair, nonce)
            await check()
            task = asyncio.create_task(sharing.execute(key, request))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=_CHECK)
                    if not task.done():
                        await check()
                        if reverse:
                            await self._active(pair, nonce)
                return _result(task.result(), request, await check(), token)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        return await self._record("served", key, name, request, asyncio.wait_for(execute(), _WORK))

    async def _active(self, device: devices._Device, nonce: str) -> None:
        ack = await self._post(device, {"op": "active", "id": nonce})
        _keys(ack, "ok")
        _require(ack["ok"] is True)

    async def _watch(self) -> None:
        while self._watcher is asyncio.current_task():
            self._wake.clear()
            try:
                self._open()
                grants = await asyncio.to_thread(sharing.grants)
                wanted = {key: row["revision"] for key, row in grants.items()
                          if row["direction"] == "outbound" and row["tools"]}
            except Exception:
                wanted = {}
            now = time.monotonic()
            self._offers = {k: o for k, o in self._offers.items() if o.waiting or o.expiry > now}
            for key, (revision, task) in list(self._workers.items()):
                if task.done() or wanted.get(key) != revision:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    del self._workers[key]
            for key, revision in wanted.items():
                if key not in self._workers:
                    self._workers[key] = revision, asyncio.create_task(self._worker(key, revision))
            try:
                await asyncio.wait_for(self._wake.wait(), _POLL)
            except asyncio.TimeoutError:
                pass

    async def _worker(self, key: str, revision: str) -> None:
        retry = 0.5
        while self._watcher is not None:
            try:
                self._open()
                device = await asyncio.to_thread(_pair, key)
                catalog = _catalog(await asyncio.to_thread(sharing.catalog, key))
                if not catalog["tools"] or catalog["revision"] != revision:
                    return
                nonce = secrets.token_hex(16)
                poll = {"op": "poll", "id": nonce, "catalog": catalog}
                response = await self._post(device, poll, _POLL + _SHORT, offering=catalog)
                _keys(response, "id", "request")
                _require(response["id"] == nonce)
                request = response["request"]
                if request is not None:
                    _validate(request)
                    _allowed(catalog, request)
                    with self.turn():
                        try:
                            result = await self._serve(device, device.token, request, nonce)
                        except Exception:
                            result = None
                        # The consumer might have cancelled during execution. Never
                        # send a result to an expired mailbox or after a revoke.
                        await self._active(device, nonce)
                        reply = {"op": "reply", "id": nonce, "result": result}
                        ack = await self._post(device, reply, offering=catalog)
                        _keys(ack, "ok")
                        _require(ack["ok"] is True)
                retry = 0.5
                await asyncio.sleep(0.05 if request is not None else random.uniform(0.1, 0.4))
            except Exception:
                await asyncio.sleep(random.uniform(retry, retry * 2))
                retry = min(retry * 2, 4)
