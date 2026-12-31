"""Volatile, review-only MCP configuration offers over an existing device pair."""

from __future__ import annotations

import asyncio
import hmac
import secrets
from copy import deepcopy
from dataclasses import dataclass
from time import monotonic

from ..local import devices, pair_store, transport
from . import portable, sharing
from .tool_bridge import _id, _inbound, _json, _keys, _pair, _require

_TTL = 15 * 60
_LIMIT = 4
_WIRE = 256 * 1024
_SHORT = 4


@dataclass(repr=False)
class _Offer:
    binding: tuple[str, str]
    expiry: float
    entry: dict | None
    reader: str | None = None
    reviewed: bool = False


@dataclass(repr=False)
class _Review:
    binding: bytes
    expiry: float
    reader: str
    stamp: str | None


def _binding(row: dict) -> tuple[str, str]:
    return row["digest"], row["name"]


def _put(box: dict, key: str, item: str, offer: _Offer | _Review, limit: int = _LIMIT) -> None:
    _require((key, item) not in box and len(box) < 32 * limit and sum(k == key for k, _ in box) < limit)
    box[key, item] = offer


class Transfers:
    def __init__(self, check_open) -> None:
        self._open = check_open
        self._inbox: dict[tuple[str, str], _Offer] = {}
        self._outbox: dict[tuple[str, str], _Offer] = {}
        self._reviews: dict[tuple[str, str], _Review] = {}
        self.clear()

    def clear(self) -> None:
        self._session = secrets.token_bytes(32)
        self._inbox.clear()
        self._outbox.clear()
        self._reviews.clear()

    def _check(self, session: bytes) -> None:
        self._open()
        _require(session is self._session)
        now = monotonic()
        for box in (self._inbox, self._outbox, self._reviews):
            for key, offer in list(box.items()):
                if offer.expiry <= now:
                    del box[key]

    async def _post(self, session: bytes, device: devices._Device, message: dict) -> dict:
        _json(message, _WIRE, device.token)
        _require(await asyncio.to_thread(_pair, device.id) == device)
        self._check(session)
        async with devices._request(device, {"mcp_copy": message}, timeout=_SHORT) as response:
            result = await transport._json(response, _WIRE, device.token)
        _require(await asyncio.to_thread(_pair, device.id) == device)
        self._check(session)
        return result

    async def send(self, device: str, entry: dict) -> str:
        try:
            self._open()
            session = self._session
            entry = portable.validate(entry)
            pair = await asyncio.to_thread(_pair, device)
            self._check(session)
            if isinstance(pair, dict):
                item = secrets.token_hex(16)
                _put(self._outbox, device, item, _Offer(_binding(pair), monotonic() + _TTL, entry))
                return item
            ready = await self._post(session, pair, {"op": "prepare"})
            _keys(ready, "id")
            item = ready["id"]
            _id(item)
            ack = await self._post(session, pair, {"op": "push", "id": item, "entry": entry})
            _keys(ack, "id")
            _require(ack["id"] == item)
            return item
        except Exception:
            pass
        raise devices._failed() from None

    async def peer(self, token: str, body: dict) -> dict:
        try:
            self._open()
            session = self._session
            _keys(body, "mcp_copy")
            _json(body, 40 * 1024, token)
            message = deepcopy(body["mcp_copy"])
            row = await asyncio.to_thread(_inbound, token)
            self._check(session)
            result = self._receive(row, message)
            _json(result, _WIRE, token)
            return result
        except Exception:
            pass
        raise devices.forbidden() from None

    def _receive(self, row: dict, message: dict) -> dict:
        key, binding, op = row["id"], _binding(row), message["op"]
        if op == "prepare":
            _keys(message, "op")
            # Only the receiver can mint a push ID. Replaying a push cannot recreate it.
            item = secrets.token_hex(16)
            _put(self._inbox, key, item, _Offer(binding, monotonic() + 12, None))
            return {"id": item}
        if op == "push":
            _keys(message, "op", "id", "entry")
            item = message["id"]
            _id(item)
            ticket = self._inbox[key, item]
            _require(ticket.binding == binding and ticket.entry is None)
            ticket.entry = portable.validate(message["entry"])
            ticket.expiry = monotonic() + _TTL
            return {"id": item}

        reader, nonce = message["reader"], message["nonce"]
        _id(reader)
        _id(nonce)
        if op == "list":
            _keys(message, "op", "reader", "nonce")
            items = []
            for (owner, item), offer in self._outbox.items():
                if owner == key and offer.binding == binding and offer.reader in (None, reader):
                    try:
                        entry = portable.validate(offer.entry)
                    except ValueError:
                        continue
                    offer.reader = reader
                    items.append({"id": item, "entry": entry})
            return {"nonce": nonce, "items": items}
        _keys(message, "op", "reader", "nonce", "id", "stamp")
        _require(op == "take")
        item = message["id"]
        _id(item)
        offer = self._outbox[key, item]
        _require(offer.binding == binding and offer.reader == reader and sharing._digest(offer.entry) == message["stamp"])
        entry = portable.validate(offer.entry)
        del self._outbox[key, item]
        return {"nonce": nonce, "id": item, "entry": entry}

    async def _poll(self, session: bytes, row: dict) -> list[dict] | None:
        try:
            device = devices._device(row, paired=True)
            binding = device.binding()
            # A listed offer belongs to this review session, not a replacement pair or a restarted app.
            reader = hmac.digest(session, binding, "sha256").hex()[:32]
            nonce = secrets.token_hex(16)
            previous = {item: review for (key, item), review in self._reviews.items() if key == device.id}
            reply = await self._post(session, device, {"op": "list", "reader": reader, "nonce": nonce})
            _keys(reply, "nonce", "items")
            items = reply["items"]
            _require(reply["nonce"] == nonce and isinstance(items, list) and len(items) <= _LIMIT)
            entries = {}
            for item in items:
                _keys(item, "id", "entry")
                _id(item["id"])
                _require(item["id"] not in entries)
                entries[item["id"]] = item["entry"]
            # Retire missing offers, but not reviews opened by another poll during the wait.
            for item in previous.keys() - entries.keys():
                previous[item].stamp = None
            result = []
            for item, raw in entries.items():
                review = self._reviews.get((device.id, item))
                try:
                    entry = portable.validate(raw)
                except ValueError:
                    if review is not None:
                        review.stamp = None
                    continue
                stamp = sharing._digest(entry)
                if review is None:
                    review = _Review(binding, monotonic() + _TTL, reader, stamp)
                    _put(self._reviews, device.id, item, review, limit=64)
                if review.binding != binding or review.stamp != stamp:
                    review.stamp = None
                    continue
                result.append(dict(device=device.id, name=device.name, id=item, entry=entry))
            return result
        except Exception:
            return None  # A failed poll cannot confirm an empty inbox.

    async def pending(self, *, unavailable: list[str] | None = None) -> list[dict]:
        self._open()
        session = self._session
        rows = (await asyncio.to_thread(pair_store.read))["outbound"]
        self._check(session)
        offered = await asyncio.gather(*(self._poll(session, row) for row in rows))
        current = await asyncio.to_thread(pair_store.read)
        self._check(session)
        inbound = {row["id"]: _binding(row) for row in current["inbound"]}
        outbound = {row["id"]: devices._device(row, paired=True).binding() for row in current["outbound"]}
        active = set()
        for (key, _), review in self._reviews.items():
            if outbound.get(key) != review.binding:
                review.stamp = None
            elif review.stamp is not None:
                active.add(key)
        for box in (self._inbox, self._outbox):
            for (key, item), offer in list(box.items()):
                if inbound.get(key) != offer.binding:
                    del box[key, item]
        result = []
        for (key, item), offer in list(self._inbox.items()):
            if offer.entry is not None:
                try:
                    entry = portable.validate(offer.entry)
                except ValueError:
                    del self._inbox[key, item]
                    continue
                offer.reviewed = True
                result.append(dict(device=key, name=inbound[key][1], id=item, entry=entry))
        for row, items in zip(rows, offered):
            if row not in current["outbound"]:
                continue
            if items is None:
                if unavailable is not None and row["id"] in active:
                    unavailable.append(row["id"])
                continue
            for item in items:
                review = self._reviews.get((item["device"], item["id"]))
                if review and review.stamp == sharing._digest(item["entry"]):
                    result.append(item)
        return result

    async def take(self, device: str, id: str, entry: dict) -> None:
        try:
            self._open()
            session = self._session
            _id(id)
            entry = portable.validate(entry)
            pair = await asyncio.to_thread(_pair, device)
            self._check(session)
            if isinstance(pair, dict):
                offer = self._inbox[device, id]
                _require(offer.reviewed and offer.binding == _binding(pair) and offer.entry == entry)
                del self._inbox[device, id]
                return
            review = self._reviews[device, id]
            stamp = sharing._digest(entry)
            _require(review.binding == pair.binding() and review.stamp == stamp)
            review.stamp = None  # Retain a bounded tombstone, even if the acknowledgement is lost.
            nonce = secrets.token_hex(16)
            reply = await self._post(session, pair, {"op": "take", "id": id, "reader": review.reader,
                                                     "nonce": nonce, "stamp": stamp})
            _keys(reply, "nonce", "id", "entry")
            _require(reply["nonce"] == nonce and reply["id"] == id and portable.validate(reply["entry"]) == entry
                     and review.expiry > monotonic())
            return
        except Exception:
            pass
        raise devices.stale() from None
