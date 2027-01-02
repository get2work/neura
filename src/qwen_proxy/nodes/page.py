"""What this computer keeps about the accounts of other computers besides which of them it uses (``nodes-page.json``).

Public API: belongs, Link, Block, Kept, Page, read, current, edit, links, put_links, change_link, drop_links, blocks, block, unblock,
discoverable, set_discoverable, network, set_network, set_unused.

``nodes.json`` keeps its form, which an older Neura reads and which has no place for an account that is switched off. Those are
here instead (``Kept``), so that an older Neura sends nothing to them either. What is ``kept`` or ``removed`` here gets nothing, also
when ``nodes.json`` still has it: ``places`` writes the two files in an order that relies on that.

The file is in the private ``local-pairing`` folder, under ``pair_store``'s lock and its rules: atomic, never repaired. It holds no
token. Everything here but :func:`current` can wait for a lock: call it in a thread.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from .. import accounts
from ..accounts import BROWSER, CODE
from ..local import pair_store
from ..providers.errors import ProviderError
from ..settings import config_dir
from . import store
from .store import RemoteMember, _need, _safe

_FILE = "nodes-page.json"
_MOST = 64
LINK_STATES = ("waiting", "confirm", "denied", "expired", "missing")


@dataclass(frozen=True)
class Link:
    """A row on the page for what is not there yet: a computer that was asked, or one kind of account that a linked one does
    not give. ``confirm``: allowed there, and the person here has yet to say that both show the same ``number``. ``address`` and
    ``pin`` are never shown."""

    id: str
    kind: str
    name: str
    state: str
    address: str = field(default="", repr=False)
    pin: str = field(default="", repr=False)
    device: str | None = None
    number: str | None = None
    note: str | None = None
    share_back: bool = False


def belongs(link: Link, device: str, pin: str) -> bool:
    """Whether a link is with the very computer of a pairing: by its certificate, and by its id once there is one. A name or an address
    says nothing."""
    return bool(pin) and link.pin == pin and link.device in (None, device)


@dataclass(frozen=True)
class Block:
    """A computer whose requests are not shown. ``pair``: the inbound pairing, when it is paired. ``until`` None: for good."""

    id: str
    name: str
    address: str = field(default="", repr=False)
    pair: str | None = None
    until: float | None = None


@dataclass(frozen=True)
class Kept:
    """An account nothing is sent to. ``on``: the person's switch; one that is on is in no group. ``loose``: its place is among
    the requests in no group."""

    device: str
    kind: str
    account: str
    group: str | None = None
    position: int | None = None
    on: bool = False
    loose: bool = False

    @property
    def id(self) -> str:
        return store.member_id(self.device, self.kind, self.account)


@dataclass(frozen=True)
class Page:
    """``removed``: ids the person took away. ``aliases``: names given here, by id. ``names``: how a device (``d-…``) or an
    account on it (``node-…``) was called last. ``network``: this computer's address in the network that the person confirmed, with its
    size, and the interface. ``tries``: when computers asked to be linked here. ``unused``: pairings made here whose key nobody came with
    yet, and until when it may. ``pins``: the certificate (sha256) of a device, to know it again after a new pairing. ``damaged``: the file cannot be used, and then nothing is sent to other computers."""

    kept: tuple[Kept, ...] = ()
    removed: tuple[str, ...] = ()
    aliases: Mapping[str, str] = field(default_factory=dict)
    names: Mapping[str, str] = field(default_factory=dict)
    links: tuple[Link, ...] = ()
    blocked: tuple[Block, ...] = ()
    discoverable: bool = True
    network: tuple[str, str] | None = None
    tries: tuple[float, ...] = ()
    unused: Mapping[str, float] = field(default_factory=dict)
    pins: Mapping[str, str] = field(default_factory=dict, repr=False)
    damaged: bool = False

    @property
    def stopped(self) -> frozenset[str]:
        """The accounts that get nothing, whatever ``nodes.json`` says."""
        return frozenset([*(row.id for row in self.kept), *self.removed])

    @property
    def unconfirmed(self) -> frozenset[str]:
        """The devices that get nothing yet: whether they are the right ones is not confirmed."""
        return frozenset(row.device for row in self.links if row.state == "confirm" and row.device is not None)


# ---------------------------------------------------------------------------
# The file


def _node(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"node-[0-9a-f]{12}", value) is not None


def _name(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 64 and value.isprintable()


def _rows(rows: Any, cls: type, most: int = _MOST) -> list[dict[str, Any]]:
    _need(isinstance(rows, list) and len(rows) <= most)
    for row in rows:
        _need(isinstance(row, dict) and row.keys() == cls.__dataclass_fields__.keys())
    return rows


def _kept(rows: Any) -> tuple[Kept, ...]:
    for row in _rows(rows, Kept, 256):
        _need(type(row["on"]) is bool and type(row["loose"]) is bool)
    store._members([{key: row[key] for key in RemoteMember.__dataclass_fields__} for row in rows])
    return tuple(Kept(**row) for row in rows)


def _links(rows: Any) -> tuple[Link, ...]:
    for row in _rows(rows, Link):
        _need(isinstance(row["id"], str) and re.fullmatch(r"l-[0-9a-f]{12}", row["id"]) is not None)
        _need(row["kind"] in (BROWSER, CODE) and row["state"] in LINK_STATES and _name(row["name"]))
        _need(isinstance(row["address"], str) and len(row["address"]) <= 64 and (row["pin"] == "" or store._hex(row["pin"], 64)))
        _need(row["device"] is None or store._device(row["device"]))
        _need(row["number"] is None or isinstance(row["number"], str) and re.fullmatch(r"[0-9]{6}", row["number"]) is not None)
        _need(row["note"] is None or isinstance(row["note"], str) and len(row["note"]) <= 500)
        _need(type(row["share_back"]) is bool)
    _need(len({row["id"] for row in rows}) == len(rows))
    return tuple(Link(**row) for row in rows)


def _blocks(rows: Any) -> tuple[Block, ...]:
    for row in _rows(rows, Block):
        _need(isinstance(row["id"], str) and re.fullmatch(r"x-[0-9a-f]{12}", row["id"]) is not None and _name(row["name"]))
        _need(isinstance(row["address"], str) and len(row["address"]) <= 64 and (row["pair"] is None or store._device(row["pair"])))
        _need(bool(row["address"]) or row["pair"] is not None)
        _need(row["until"] is None or _time(row["until"]))
    return tuple(Block(**row) for row in rows)


def _network(value: Any) -> tuple[str, str] | None:
    if value is None:
        return None
    _need(isinstance(value, list) and len(value) == 2 and all(isinstance(part, str) and len(part) <= 256 for part in value))
    return str(ipaddress.IPv4Interface(value[0])), value[1]


def _time(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value < 2**40


def _parse(data: Mapping[str, Any] | None) -> Page:
    if data is None:
        return Page()
    _need(data.keys() | {"pins"} == {"pins", "v", "kept", "removed", "aliases", "names", "links", "blocked", "discoverable", "network", "tries", "unused"})
    _need(isinstance(data["removed"], list) and len(data["removed"]) <= 1024 and all(map(_node, data["removed"])))
    for key, text in (("aliases", lambda v: isinstance(v, str) and accounts._LABEL.fullmatch(v)), ("names", _name)):
        _need(isinstance(data[key], dict) and len(data[key]) <= 1024 and all(text(value) for value in data[key].values()))
    _need(all(map(_node, data["aliases"])) and all(_node(key) or store._device(key) for key in data["names"]))
    _need(type(data["discoverable"]) is bool)
    _need(isinstance(data["tries"], list) and len(data["tries"]) <= 1024 and all(map(_time, data["tries"])))
    _need(isinstance(data["unused"], dict) and len(data["unused"]) <= _MOST and all(map(store._device, data["unused"]))
          and all(map(_time, data["unused"].values())))
    pins = data.get("pins", {})
    _need(isinstance(pins, dict) and len(pins) <= 1024 and all(store._device(key) and store._hex(pin, 64) for key, pin in pins.items()))
    return Page(_kept(data["kept"]), tuple(data["removed"]), data["aliases"], data["names"], _links(data["links"]), _blocks(data["blocked"]),
                data["discoverable"], _network(data["network"]), tuple(data["tries"]), data["unused"], pins)


def _dump(page: Page) -> dict[str, Any]:
    return {"v": store._VERSION, "kept": [asdict(row) for row in page.kept], "removed": list(page.removed[-1024:]), "aliases": dict(page.aliases),
            "names": dict(page.names), "links": [asdict(row) for row in page.links], "blocked": [asdict(row) for row in page.blocked],
            "discoverable": page.discoverable, "network": None if page.network is None else list(page.network),
            "tries": list(page.tries), "unused": dict(page.unused), "pins": dict(page.pins)}


def _load(folder: Path | None) -> Page:
    return _parse(store._load(folder, _FILE))


def read() -> Page:
    """Never raises: see ``Page.damaged``."""
    try:
        return _load(pair_store._folder(create=False))
    except Exception:
        return Page(damaged=True)


_seen: tuple[Path, tuple[int, ...], Page] | None = None


def current() -> Page:
    """:func:`read`, but again only once the file was replaced: for the event loop, where one request looks several times."""
    global _seen
    path = config_dir() / "local-pairing" / _FILE
    try:
        info = path.stat()  # before it is read: a change in between is seen next time
    except FileNotFoundError:
        return Page()
    except OSError:
        return read()
    stamp, held = (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino), _seen
    if held is not None and held[:2] == (path, stamp):
        return held[2]
    found = read()
    if not found.damaged:  # that can be over with the same file: it is just being replaced
        _seen = path, stamp, found
    return found


def unusable() -> ProviderError:
    return ProviderError("nodes_store", f"{_FILE} cannot be used, so it was not changed. Remove it from the local-pairing folder to begin "
                         "again.", 503)


@_safe
def edit(change: Callable[[Page], Page]) -> Page:
    """Write what ``change`` makes of the page as it is now; nothing when that is the same."""
    with pair_store._locked() as folder:
        try:
            old = _load(folder)
        except Exception:
            raise unusable() from None
        new = change(old)
        if new != old:
            data = _dump(new)
            _parse(data)
            store._save(folder, _FILE, data)
        return new


# ---------------------------------------------------------------------------
# Links that wait, and kinds that are missing


def links() -> tuple[Link, ...]:
    return read().links


def put_links(*rows: Link) -> None:
    """Add them, or replace those with the same id."""
    new = {row.id: row for row in rows}

    def change(page: Page) -> Page:
        known = {row.id for row in page.links}
        found = (*(new.get(row.id, row) for row in page.links), *(row for row in new.values() if row.id not in known))
        if len(found) > _MOST:
            raise ProviderError("link_busy", "Too many computers are waiting. Remove one of them first.", 409)
        return replace(page, links=found)

    edit(change)


def change_link(row: Link) -> bool:
    """Replace the one with the same id, unless it was taken away: False, and it stays away."""
    page = edit(lambda page: replace(page, links=tuple(row if old.id == row.id else old for old in page.links)))
    return any(old.id == row.id for old in page.links)


def drop_links(*ids: str) -> bool:
    """Whether one of them was there."""
    found = False

    def change(page: Page) -> Page:
        nonlocal found
        rows = tuple(row for row in page.links if row.id not in ids)
        found = len(rows) != len(page.links)
        return replace(page, links=rows)

    page = read()
    if page.damaged or any(row.id in ids for row in page.links):  # "damaged" can be over at once: the file is just being replaced
        edit(change)
    return found


# ---------------------------------------------------------------------------
# Blocked computers, and being found


def _over(row: Block, now: float) -> bool:
    return row.until is not None and row.until <= now


def blocks() -> tuple[Block, ...]:
    """Those in force. A ProviderError when nobody can say: then no request may be shown."""
    page, now = read(), time.time()
    if page.damaged:
        raise unusable()
    return tuple(row for row in page.blocked if not _over(row, now))


def block(name: str, address: str, *, pair: str | None = None, until: float | None = None) -> Block:
    """In the place of the one with the same address or pairing."""
    made = Block("x-" + secrets.token_hex(6), name, address, pair, until)

    def change(page: Page) -> Page:
        now = time.time()
        rows = [row for row in page.blocked if not (_over(row, now) or address and row.address == address or pair and row.pair == pair)]
        if len(rows) >= _MOST:  # one that ends by itself goes before one that the person blocked for good
            rows.remove(next((row for row in rows if row.until is not None), rows[0]))
        return replace(page, blocked=(*rows, made))

    edit(change)
    return made


def unblock(block_id: str) -> bool:
    found = False

    def change(page: Page) -> Page:
        nonlocal found
        rows = tuple(row for row in page.blocked if row.id != block_id)
        found = len(rows) != len(page.blocked)
        return replace(page, blocked=rows)

    edit(change)
    return found


def discoverable() -> bool:
    """False too when the file cannot be used: the person may have switched it off."""
    page = read()
    return page.discoverable and not page.damaged


def set_discoverable(on: bool) -> None:
    edit(lambda page: replace(page, discoverable=on))


def network() -> tuple[str, str] | None:
    """``Page.network``."""
    return read().network


def set_network(value: str | None, interface: str = "") -> None:
    edit(lambda page: replace(page, network=None if value is None else (str(ipaddress.IPv4Interface(value)), interface)))


def set_unused(pair: str, until: float | None) -> None:
    """``until`` None: somebody came with its key, or the pairing is gone."""
    def change(page: Page) -> Page:
        rest = {key: at for key, at in page.unused.items() if key != pair}
        return replace(page, unused=rest if until is None else {**rest, pair: until})

    edit(change)
