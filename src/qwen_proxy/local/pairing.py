"""One-use invitations to a dedicated, pinned local-model listener."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ..identity import computer_name
from ..providers.errors import ProviderError
from . import devices, pair_network, pair_store
from .pair_store import _FLAGS

_TTL = 300
_RETRY = 1
_CHECK = 30
_CODE = struct.Struct("!4sH32s16s")  # IPv4, port, leaf SHA-256, one-use secret
_NETWORK = "Connect both devices to the same private Wi-Fi, Ethernet or VPN, then try again."
_LISTENER = "Cannot listen on the selected address. Check the private network and firewall."
_STORAGE = "Cannot read or save paired devices. Check access to Neura's settings."


def _error(message: str, status: int = 400) -> ProviderError:
    return ProviderError("local_pairing", message, status)


def _name(value) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 64 and value == value.strip() and value.isprintable()


def _grants(values: dict, *, complete: bool = False) -> dict:
    if (not isinstance(values, dict) or values.keys() - set(_FLAGS) or complete and len(values) != len(_FLAGS)
            or any(type(value) is not bool for value in values.values())
            or values.get("allow_automatic") and not values.get("allow_inference")):
        raise _error("Check the permissions. Automatic selection requires inference.")
    return {key: values.get(key, False) for key in _FLAGS}


def _token(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and devices.valid_token(value)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _addresses() -> list[str]:
    try:
        return [address for address in pair_network.addresses() if pair_network._private(address)]
    except (OSError, ValueError, ProviderError):
        return []


def _decode(code: str) -> tuple[str, int, str, str]:
    if isinstance(code, str) and re.fullmatch(r"N1-[A-Za-z0-9_-]{72}", code):
        raw, port, pin, secret = _CODE.unpack(base64.urlsafe_b64decode(code[3:]))
        address = str(ipaddress.IPv4Address(raw))
        if port >= 1024 and pair_network._private(address):
            return address, port, pin.hex(), secret.hex()
    raise _error("Paste the complete pairing code from the other device.")


def _inbound(name: str, grants: dict) -> tuple[dict, str]:
    """A row for a computer that may come in, and its token, which only that computer keeps."""
    token = secrets.token_hex(32)
    while not _token(token):
        token = secrets.token_hex(32)
    return {"id": "d-" + secrets.token_hex(16), "name": name, "digest": _digest(token), **grants}, token


def _bound(data: dict) -> bool:
    """Whether a computer that is paired knows this listener's address. Those without one all come through ``server.link_api``."""
    return bool(data["inbound"] and data["port"])


def _without(data: dict, side: str, device_id: str) -> None:
    data[side] = [row for row in data[side] if row["id"] != device_id]
    if side == "inbound" and not data[side]:
        data.update(port=0, address="")


async def _store(function, *args):
    try:
        if function is not pair_store.mutate:
            return await asyncio.to_thread(function, *args)
        # Disconnecting cannot cancel an atomic file write. Keep the lock until it ends
        # so the listener never decides it is idle from the pre-commit snapshot.
        write = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(write)
        except asyncio.CancelledError:
            await asyncio.gather(write, return_exceptions=True)
            raise
    except ProviderError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        raise _error(_STORAGE, 503) from None


@dataclass(frozen=True)
class _Offer:
    name: str
    grants: dict
    digest: str = field(repr=False)
    expires_at: float
    deadline: float
    consent: Callable[[str], None] | None = field(default=None, repr=False)  # gives the new pairing what the code stands for

    def remaining(self) -> float:
        return min(self.expires_at - time.time(), self.deadline - time.monotonic())


class Pairing:
    def __init__(self, peer_app):
        self._app = peer_app
        self._lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self._watcher: asyncio.Task | None = None
        self._offer: _Offer | None = None
        self._listener = pair_network.Listener()
        self._address = self._pin = self._problem = ""
        self._port = 0
        self._closed = False
        self._joining = False

    async def start(self) -> None:
        self._closed = False
        self._wake()

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._offer = None
            self._changed.set()
            await self._stop()
        if self._watcher:
            await self._watcher

    def _wake(self) -> None:
        self._changed.set()
        if not self._closed and (not self._watcher or self._watcher.done()):
            self._watcher = asyncio.create_task(self._watch())

    async def _stop(self) -> None:
        if self._port:
            await self._listener.close()
            self._address = self._pin = ""
            self._port = 0

    async def _bind(self, address: str, port: int) -> None:
        if self._listener.running and self._address == address and (not port or port == self._port):
            return
        await self._stop()
        context, pin = await _store(pair_store.identity)
        try:
            actual = await self._listener.start(address, port, context, self._app)
            if not 1024 <= actual <= 65535 or port and port != actual:
                raise ValueError
        except BaseException:
            await self._listener.close()
            raise
        self._address, self._port, self._pin = address, actual, pin

    async def _idle(self, data: dict) -> bool:
        if self._offer and self._offer.remaining() <= 0:
            self._offer = None
        if self._offer or _bound(data):
            return False
        await self._stop()
        self._problem = ""
        return True

    async def _watch(self) -> None:
        # The saved socket is part of each hub's binding. Never pick a new one on retry.
        retry = _RETRY
        while True:
            async with self._lock:
                if self._closed:
                    return
                self._changed.clear()
                try:
                    data = await _store(pair_store.read)
                    if await self._idle(data):
                        return
                    address, port = self._address, self._port
                    if _bound(data):
                        address, port = data["address"], data["port"]
                    # A socket can still report is_serving() after losing its NIC.
                    if not port or address not in await asyncio.to_thread(_addresses):
                        raise _error(_NETWORK)
                    if not self._listener.running or (address, port) != (self._address, self._port):
                        self._offer = None
                        if await self._idle(data):
                            return
                        await self._bind(address, port)
                    self._problem = ""
                    delay, retry = _CHECK, _RETRY
                except (ProviderError, OSError, RuntimeError, ValueError):
                    self._offer = None
                    await self._stop()
                    self._problem = _LISTENER
                    delay, retry = retry, min(retry * 2, _CHECK)
                if self._offer:
                    remaining = self._offer.remaining()
                    if remaining <= 0:
                        self._offer = None
                        continue
                    delay = min(delay, remaining)
            try:
                await asyncio.wait_for(self._changed.wait(), delay)
            except asyncio.TimeoutError:
                pass

    async def status(self) -> dict:
        addresses = await asyncio.to_thread(_addresses)
        async with self._lock:
            data = await _store(pair_store.read)
            name = computer_name()
            address = self._address or data["address"]
            listening = self._listener.running and address in addresses
            if self._listener.running and not listening:
                self._changed.set()
            problem = self._problem or ("" if addresses else _NETWORK)
            if address and address not in addresses:
                problem = ("Reconnect to the selected private network. Neura will retry automatically."
                           if _bound(data) else "Reconnect to the selected private network and create a new code.")
            offer = self._offer
            return {"name": name if _name(name) else "My device", "addresses": addresses,
                    "address": address, "listening": listening, "problem": problem,
                    "expires_at": offer.expires_at if listening and offer and offer.remaining() > 0 else None,
                    **{side: [{key: row[key] for key in ("id", "name", *_FLAGS)} for row in data[side]]
                       for side in ("inbound", "outbound")}}

    async def invite(self, name: str, address: str, grants: dict, consent: Callable[[str], None] | None = None) -> dict:
        """``consent``: called in a thread with the id of the pairing that the code makes; when it raises there is no pairing."""
        if not _name(name):
            raise _error("Enter a device name of 1 to 64 characters.")
        flags = _grants(grants)
        async with self._lock:
            if self._closed:
                raise devices.forbidden()
            data = await _store(pair_store.read)
            addresses = await asyncio.to_thread(_addresses)
            if address == "":
                address = data["address"] if _bound(data) else next(iter(addresses), "")
            if address not in addresses:
                raise _error(_NETWORK)
            if len(data["inbound"]) >= 32:
                raise _error("Revoke an existing device before adding another.", 409)
            if _bound(data) and address != data["address"]:
                raise _error("Revoke existing access before changing the sharing address.", 409)
            self._offer = None
            try:
                await self._bind(address, data["port"] if _bound(data) else 0)
            except (ProviderError, OSError, RuntimeError, ValueError):
                self._problem = _LISTENER
                raise _error(_LISTENER, 503) from None
            self._problem = ""
            secret = secrets.token_bytes(16)
            payload = _CODE.pack(ipaddress.IPv4Address(address).packed, self._port, bytes.fromhex(self._pin), secret)
            expires_at = time.time() + _TTL
            self._offer = _Offer(name, flags, _digest(secret.hex()), expires_at, time.monotonic() + _TTL, consent)
            self._wake()
            return {"code": "N1-" + base64.urlsafe_b64encode(payload).decode("ascii"), "expires_at": expires_at}

    async def cancel(self) -> dict:
        async with self._lock:
            self._offer = None
            self._changed.set()
            await self._idle(await _store(pair_store.read))
        return await self.status()

    async def redeem(self, body: dict) -> dict:
        if (not self._offer or not isinstance(body, dict) or body.keys() != {"name", "secret"}
                or not _name(body["name"]) or not isinstance(body["secret"], str)
                or not re.fullmatch("[a-f0-9]{32}", body["secret"]) or body["secret"] in body["name"]):
            raise devices.forbidden()
        async with self._lock:
            offer = self._offer
            if (not offer or offer.remaining() <= 0 or not self._listener.running
                    or not hmac.compare_digest(offer.digest, _digest(body["secret"]))):
                raise devices.forbidden()
            row, token = _inbound(body["name"], offer.grants)
            address, port = self._address, self._port

            def add(data):
                if _bound(data) and (data["address"], data["port"]) != (address, port):
                    raise devices.forbidden()
                data.update(address=address, port=port)
                data["inbound"].append(row)

            self._offer = None
            self._changed.set()
            await _store(pair_store.mutate, add)
            if offer.consent is not None:
                try:
                    await _store(offer.consent, row["id"])
                except BaseException as exc:  # a login changed since the code was made
                    await _store(pair_store.mutate, lambda data: _without(data, "inbound", row["id"]))
                    if isinstance(exc, Exception):
                        raise devices.forbidden() from None
                    raise
            return {"name": offer.name, "token": token}

    async def admit(self, name: str) -> tuple[str, str]:
        """The id and the token of a new pairing that was agreed on without a code (``server.link_api``). It may do nothing yet."""
        row, token = _inbound(name, dict.fromkeys(_FLAGS, False))

        def add(data):
            if len(data["inbound"]) >= 32:
                raise _error("Revoke an existing device before adding another.", 409)
            data["inbound"].append(row)

        await _store(pair_store.mutate, add)
        return row["id"], token

    async def adopt(self, name: str, endpoint: str, pin: str, token: str) -> str:
        """The id of the pairing that leads to a computer which agreed without a code. One that led to the same certificate keeps
        its id, and so what is saved about its accounts. Another computer that had this address is gone from there."""
        made, before = "d-" + secrets.token_hex(16), []

        def put(data):
            before[:] = data["outbound"]
            old = next((row for row in data["outbound"] if row["sha256"].lower() == pin), None)
            data["outbound"] = [row for row in data["outbound"] if row is not old and row["endpoint"] != endpoint]
            row = {**(old or {"id": made, **dict.fromkeys(_FLAGS, True)}), "endpoint": endpoint, "sha256": pin, "name": name, "token": token}
            data["outbound"].append(row)
            return row["id"]

        found = await _store(pair_store.mutate, put)
        try:
            await _store(devices._roster)  # with the devices of local-devices.json
        except ProviderError:
            await _store(pair_store.mutate, lambda data: data.update(outbound=before))
            raise ProviderError("local_devices", "Invalid or conflicting device, or roster full.", 409) from None
        return found

    def authorize(self, token: str) -> set[str]:
        if not self._closed and _token(token):
            digest = _digest(token)
            try:
                for row in pair_store.read()["inbound"]:
                    if hmac.compare_digest(row["digest"], digest):
                        return {key.removeprefix("allow_") for key in _FLAGS if row[key] is True}
            except (ProviderError, OSError, ValueError, TypeError, KeyError, RuntimeError):
                pass
        raise devices.forbidden()

    async def join(self, code: str, name: str) -> dict:
        address, port, pin, secret = _decode(code)
        endpoint = f"https://{address}:{port}"
        if not _name(name) or secret in name:
            raise _error("Enter a device name of 1 to 64 characters.")
        if self._joining:
            raise _error("Pairing is already in progress.", 409)
        self._joining = True
        try:
            addresses = await asyncio.to_thread(_addresses)
            if not addresses:
                raise _error(_NETWORK)
            if self._closed or address in addresses or pin == self._pin or address == self._address:
                raise _error("Use a code from another device.")
            await _store(devices.validate_join, endpoint, pin)
            # Do not hold the listener lock across a network round trip.
            try:
                reply = await pair_network.exchange(endpoint, pin, {"name": name, "secret": secret})
            except (ProviderError, OSError, ValueError, RuntimeError, asyncio.TimeoutError):
                raise _error("Pairing failed. Check the private network and try a new code.", 502) from None
            if (not isinstance(reply, dict) or reply.keys() != {"name", "token"}
                    or not _name(reply["name"]) or not _token(reply["token"])
                    or secret in reply["name"] or reply["name"] in (reply["token"], pin, _digest(reply["token"]))):
                raise _error("The device did not return a valid pairing response.", 502)
            # Local IDs are never chosen by a remote device. Host permissions are checked live.
            row = {"id": "d-" + secrets.token_hex(16), "endpoint": endpoint, "sha256": pin,
                   **reply, **dict.fromkeys(_FLAGS, True)}
            async with self._lock:
                if self._closed or pin == self._pin:
                    raise devices.forbidden()
                await _store(devices.validate_add, row)
                await _store(pair_store.mutate, lambda data: data["outbound"].append(row))
        finally:
            self._joining = False
        return await self.status()

    async def _edit(self, side: str, device_id: str, grants: dict | None = None,
                    expected: dict | None = None) -> dict:
        def edit(data):
            for row in data[side]:
                if row["id"] == device_id:
                    if grants is None:
                        data[side].remove(row)
                    else:
                        if expected != {key: row[key] for key in _FLAGS}:
                            raise _error("Permissions changed. Refresh and review them before saving.", 409)
                        row.update(grants)
                    if side == "inbound" and not data[side]:
                        data.update(port=0, address="")
                    return data
            raise _error("Unknown paired device.", 404)

        async with self._lock:
            data = await _store(pair_store.mutate, edit)
            if side == "inbound":
                self._changed.set()
                await self._idle(data)
        return await self.status()

    async def permissions(self, id: str, grants: dict, expected: dict) -> dict:
        return await self._edit("inbound", id, _grants(grants, complete=True), _grants(expected, complete=True))

    async def revoke(self, id: str) -> dict:
        return await self._edit("inbound", id)

    async def forget(self, id: str) -> dict:
        return await self._edit("outbound", id)
