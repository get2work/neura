"""Which accounts of paired devices this computer uses (``nodes.json``), and what it lets paired devices use here
(``node-grants.json``).

Public API: RIGHTS, Account, RemoteMember, NodesConfig, config, set_main, set_members, set_config, member_id, Right, Grant, grants,
granted, set_grant, GrantedAccount, check, still, on_revoke, login_of.

Both files are in the private ``local-pairing`` folder, under ``pair_store``'s lock and its rules: atomic, never repaired. They
hold ids, revisions and hashes, never an email, a token or a path.

A grant is for one account of one pairing and one Qwen login: another login, a new pairing or a removed account voids it. So
does everything that cannot be read or is not known: a missing entry is no access, never a default. ``tools`` lets turns of an
account that ``use`` covers call MCP servers of this computer, each named, and is nothing without ``use``.

Everything here reads files and can wait for a lock: call it in a thread.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from .. import accounts
from ..accounts import CODE, DEFAULT
from ..errors import AccountDisabled, ConfigError, InvalidRequest
from ..local import devices, pair_store
from ..providers.errors import ProviderError
from ..tools import _DIRECT_DECODER
from .wire import NodeRevoked, _hex, is_account

P = ParamSpec("P")
T = TypeVar("T")
Account = tuple[str, str]  # kind and id: both lists have a "default"

log = logging.getLogger(__name__)

RIGHTS = ("use", "manage", "tools")
SELF = "self"
_VERSION = 1
_GRANTS, _NODES = "node-grants.json", "nodes.json"
_LIMIT = 1024 * 1024
_MOST = 64  # accounts or MCP servers in one list
_NEURA = {"neura", "neura-mcp", "qwen-proxy", "qwen-proxy-mcp"}  # as mcp.sharing has them
_DEFAULT_CODE = (CODE, DEFAULT)  # only to use: all there is to manage under that id is the browser account
_callbacks: list[Callable[[str], None]] = []


class _Private(dict):
    def __repr__(self) -> str:
        return "<private device grant>"


def _need(ok: bool) -> None:
    if not ok:
        raise ValueError


def _safe(operation: Callable[P, T]) -> Callable[P, T]:
    @wraps(operation)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return operation(*args, **kwargs)
        except (ProviderError, InvalidRequest):
            raise
        except Exception:
            pass
        raise ProviderError("nodes_store", "Cannot verify or save the accounts shared between devices.", 503) from None

    return run


def _patiently(work: Callable[[], T]) -> T:
    """On Windows a file cannot be opened while it is replaced, nor replaced while somebody reads it."""
    for pause in () if accounts._on_a_loop() else accounts.BUSY_WAITS:
        try:
            return work()
        except PermissionError:
            time.sleep(pause)
    return work()


def _load(folder: Path | None, name: str) -> Any:
    raw = None if folder is None else _patiently(lambda: pair_store._read(folder / name, _LIMIT))
    if raw is None:
        return None
    data = _DIRECT_DECODER.decode(raw.decode("utf-8"))
    _need(isinstance(data, dict) and type(data.get("v")) is int and data["v"] == _VERSION)
    return data


def _save(folder: Path, name: str, data: dict[str, Any]) -> None:
    raw = (json.dumps(data) + "\n").encode()
    _need(len(raw) <= _LIMIT)
    _patiently(lambda: pair_store._save(folder / name, raw, replace=True))


# ---------------------------------------------------------------------------
# The main: which accounts of which devices


@dataclass(frozen=True)
class RemoteMember:
    """An account of a paired device in a group here. ``group`` None: for requests in no group. ``position``: where in the
    group's order, None after the accounts of this computer."""

    device: str
    kind: str
    account: str
    group: str | None = None
    position: int | None = None

    @property
    def id(self) -> str:
        return member_id(self.device, self.kind, self.account)


@dataclass(frozen=True)
class NodesConfig:
    """``main``: ``self``, the id of the paired device that is it, or None. ``damaged``: the file cannot be used, which is as
    without one."""

    main: str | None = None
    members: tuple[RemoteMember, ...] = ()
    damaged: bool = False

    @property
    def routes(self) -> bool:
        """Whether this computer sends turns to other devices and manages them."""
        return self.main == SELF


def member_id(device: str, kind: str, account: str) -> str:
    """The id of a remote account in a group. Not one that ``accounts.json`` or a paired device would take."""
    return "node-" + hashlib.sha256(f"{device}\0{kind}\0{account}".encode()).hexdigest()[:12]


def _device(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"d-[0-9a-f]{32}", value) is not None


def _main(value: Any) -> str | None:
    _need(value is None or value == SELF or _device(value))
    return value


def _members(rows: Any) -> tuple[RemoteMember, ...]:
    _need(isinstance(rows, list) and len(rows) <= 256)
    found = []
    for row in rows:
        _need(isinstance(row, dict) and row.keys() == RemoteMember.__dataclass_fields__.keys())
        group, position = row["group"], row["position"]
        _need(_device(row["device"]) and is_account(row["kind"], row["account"]))
        _need(group is None or isinstance(group, str) and accounts._LABEL.fullmatch(group) is not None)
        _need(position is None or type(position) is int and 0 <= position <= 1000)
        found.append(RemoteMember(**row))
    _need(len({m.id for m in found}) == len(found))
    return tuple(found)


def _nodes(folder: Path | None) -> NodesConfig:
    data = _load(folder, _NODES)
    if data is None:
        return NodesConfig()
    _need(data.keys() == {"v", "main", "members"})
    return NodesConfig(_main(data["main"]), _members(data["members"]))


def config() -> NodesConfig:
    """Never raises: a file that cannot be used means no remote accounts."""
    try:
        return _nodes(pair_store._folder(create=False))
    except Exception:
        return NodesConfig(damaged=True)


def _change(**changes: Any) -> NodesConfig:
    with pair_store._locked() as folder:
        try:
            old = _nodes(folder)
        except Exception:
            raise ProviderError("nodes_store", "nodes.json cannot be used, so it was not changed. Remove it from the "
                                "local-pairing folder to begin again.", 503) from None
        data = {"v": _VERSION, "main": old.main, "members": [asdict(m) for m in old.members], **changes}
        _save(folder, _NODES, data)
        return _nodes(folder)


@_safe
def set_main(value: str | None) -> NodesConfig:
    try:
        _main(value)
    except ValueError:
        raise InvalidRequest("the main is this computer (self), a paired device or null") from None
    return _change(main=value)


@_safe
def set_members(rows: Sequence[Mapping[str, Any]]) -> NodesConfig:
    """``rows``: the fields of a :class:`RemoteMember`, all of them. Whether the device is still paired and grants the account
    is asked when it is used."""
    try:
        found = _members([dict(row) for row in rows])
    except (ValueError, TypeError):
        raise InvalidRequest("each member needs device, kind, account, group and position, and is there once") from None
    return _change(members=[asdict(m) for m in found])


@_safe
def set_config(main: str | None, members: Iterable[RemoteMember]) -> NodesConfig:
    """Both at once: a main that is named before its members are right would send to those of before."""
    rows = [asdict(m) for m in members]
    _main(main), _members(rows)
    return _change(main=main, members=rows)


# ---------------------------------------------------------------------------
# The device: what it grants


@dataclass(frozen=True)
class Right:
    """One right of a pairing. ``rev``: its revision, for ``expected``. ``items``: the accounts, or for ``tools`` the MCP
    servers, that are granted now; ``void``: those that were, until their login or their target changed or they were removed."""

    rev: str | None = None
    items: tuple[Any, ...] = ()
    void: tuple[Any, ...] = ()

    @property
    def live(self) -> str | None:
        """The revision a main is told: None when nothing is granted."""
        return self.rev if self.items else None


@dataclass(frozen=True)
class Grant:
    pair: str
    use: Right = Right()
    manage: Right = Right()
    tools: Right = Right()

    @property
    def expected(self) -> dict[str, str | None]:
        return {right: getattr(self, right).rev for right in RIGHTS}


@dataclass(frozen=True)
class GrantedAccount:
    """What :func:`check` allowed. ``identity``: the login it was granted for (``accounts.confirmed_login``); compare it with the
    one the browser has before a send, and never send it anywhere."""

    pair: str
    pair_name: str
    right: str
    kind: str
    id: str
    server: str | None
    identity: str = field(repr=False)
    _digest: str = field(repr=False)
    _since: tuple[str, ...] = field(repr=False)


def _entries(value: Any, tools: bool) -> list[dict[str, str]]:
    name = "servers" if tools else "accounts"
    _need(isinstance(value, dict) and value.keys() == {"rev", name} and _hex(value["rev"]))
    rows = value[name]
    _need(isinstance(rows, list) and len(rows) <= _MOST)
    for row in rows:
        if tools:
            _need(isinstance(row, dict) and row.keys() == {"name", "target", "since"})
            _need(pair_store.mcp_name(row["name"]) and _hex(row["target"], 64) and _hex(row["since"]))
        else:
            _need(isinstance(row, dict) and row.keys() == {"kind", "id", "identity", "since"})
            _need(is_account(row["kind"], row["id"]) and _hex(row["identity"], 64) and _hex(row["since"]))
    _need(len({_key(row) for row in rows}) == len(rows))
    return rows


def _key(row: Mapping[str, str]) -> Any:
    return row["name"] if "name" in row else (row["kind"], row["id"])


def _stored(folder: Path | None) -> dict[str, dict[str, Any]]:
    data = _load(folder, _GRANTS)
    if data is None:
        return {}
    _need(data.keys() == {"v", "grants"} and isinstance(data["grants"], dict))
    for pair, entry in data["grants"].items():
        _need(_device(pair) and isinstance(entry, dict) and entry.keys() == {"digest", *RIGHTS} and _hex(entry["digest"], 64))
        for right in RIGHTS:
            _entries(entry[right], right == "tools")
        _need(bool(entry["use"]["accounts"]) or not entry["tools"]["servers"])
    return {pair: _Private(entry) for pair, entry in data["grants"].items()}


def _snapshot() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """The devices paired to this one and what they are granted, both of one moment."""
    if pair_store._folder(create=False) is None:
        return [], {}
    with pair_store._locked() as folder:
        return _patiently(lambda: pair_store._load(folder))["inbound"], _stored(folder)


def _config_of(kind: str, account: str) -> Any:
    """The account in accounts.json; None for the default one. ValueError when it is not there."""
    _need(is_account(kind, account))
    if account == DEFAULT:
        return None
    found = next((a for a in getattr(accounts.load(), kind) if a.id == account), None)
    _need(found is not None)
    return found


def login_of(kind: str, account: str) -> str | None:
    """The fingerprint of the login that was confirmed last for an account, or None. The default Qwen Code login can be replaced
    without a word: ``account_runtime.SharedCode`` asks whose it is before it is granted and before each send."""
    try:
        _config_of(kind, account)
        login = accounts.confirmed_login(accounts.CODE_LOGIN if (kind, account) == _DEFAULT_CODE else account)
    except (ConfigError, ValueError):
        return None
    return login if _hex(login, 64) else None


def _is_neura(entry: Any) -> bool:
    """Whether an MCP server is Neura itself, which would run a turn within the turn. ``self_reason`` does not know its later names."""
    from ..mcp import config as mcp

    def full(text: str | None) -> str | None:
        # As mcp.expand_vars, which logs each variable that is not set: this is asked every second while a turn runs.
        return text and mcp._VAR_RE.sub(lambda m: os.environ.get(m[1], m[0] if m[2] is None else m[2]), text)

    run = replace(entry, command=full(entry.command), args=[full(arg) or "" for arg in entry.args], url=full(entry.url))
    return bool(mcp.self_reason(run)) or any(mcp._program(word) in _NEURA for word in [run.command or "", *run.args])


def _servers() -> dict[str, str]:
    """The MCP servers of this computer that a grant may name, and a hash of what each one runs or opens. The file is read each
    time: what was taken out of it a moment ago gives nothing."""
    from ..mcp import config as mcp

    try:
        rows = _DIRECT_DECODER.decode(mcp.config_path().read_text(encoding="utf-8-sig"))["mcpServers"].items()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {}
    found = {}
    for name, raw in rows:
        try:
            entry = mcp.entry_from_json(name, raw)
            if pair_store.mcp_name(name) and not (entry.disabled or _is_neura(entry)):
                target = [entry.transport, entry.command, entry.args, entry.cwd, entry.url]
                found[name] = hashlib.sha256(json.dumps(target).encode()).hexdigest()
        except Exception:  # this one gives nothing, the others still do
            continue
    return found


def _view(pair: str, entry: Mapping[str, Any]) -> Grant:
    def right(name: str, holds: Callable[[Mapping[str, str]], bool]) -> Right:
        rows = entry[name]["servers" if name == "tools" else "accounts"]
        good = [_key(row) for row in rows if holds(row)]
        return Right(entry[name]["rev"], tuple(good), tuple(_key(row) for row in rows if _key(row) not in good))

    def same_login(row: Mapping[str, str]) -> bool:
        return login_of(row["kind"], row["id"]) == row["identity"]

    use = right("use", same_login)
    servers = _servers() if use.items and entry["tools"]["servers"] else {}
    return Grant(pair, use, right("manage", same_login), right("tools", lambda row: servers.get(row["name"]) == row["target"]))


@_safe
def grants(pair: str) -> Grant | None:
    """What the paired device ``pair`` is granted; None when it never was, or is not paired. ProviderError when the file cannot
    be used: nobody has access then."""
    rows, stored = _snapshot()
    entry = stored.get(pair)
    row = next((r for r in rows if r["id"] == pair), None)
    return None if entry is None or row is None or entry["digest"] != row["digest"] else _view(pair, entry)


def granted(token: str) -> Grant | None:
    """:func:`grants` of the device that sent ``token``, for its status. None for anything that is wrong."""
    try:
        rows, stored = _snapshot()
        row = _of_digest(rows, _digest(token))
        entry = stored.get(row["id"])
        return None if entry is None or entry["digest"] != row["digest"] else _view(row["id"], entry)
    except Exception:
        return None


def _digest(token: str) -> str:
    _need(isinstance(token, str) and devices.valid_token(token))
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _of_digest(rows: Iterable[dict[str, Any]], digest: str) -> dict[str, Any]:
    for row in rows:
        if hmac.compare_digest(row["digest"], digest):
            return row
    raise ValueError


def _find(digest: str, right: str, kind: str, account: str, server: str | None) -> tuple[GrantedAccount, str]:
    """The grant as it is now, and its revision; an error when there is none."""
    _need(right in RIGHTS and (right == "tools") == (server is not None))
    _need(right != "manage" or (kind, account) != _DEFAULT_CODE)
    # These can take a while: what a person revoked in the meantime is read after them.
    found, login = _config_of(kind, account), login_of(kind, account)
    target = _servers().get(server) if server is not None else None
    rows, stored = _snapshot()
    row = _of_digest(rows, digest)
    entry = stored[row["id"]]
    _need(entry["digest"] == digest)
    mine = next(a for a in entry["manage" if right == "manage" else "use"]["accounts"] if _key(a) == (kind, account))
    _need(login is not None and mine["identity"] == login)
    since = [mine["since"]]
    if server is not None:
        tool = next(s for s in entry["tools"]["servers"] if s["name"] == server)
        _need(target is not None and tool["target"] == target)
        since.append(tool["since"])
    if right != "manage" and found is not None and not found.enabled:
        raise AccountDisabled(f"account {found.label} is disabled")
    return (GrantedAccount(row["id"], row["name"], right, kind, account, server, login, digest, tuple(since)),
            entry[right]["rev"])


def _closed(operation: Callable[P, T]) -> Callable[P, T]:
    """One answer for every reason but a switched-off account, and nothing about which it was."""
    @wraps(operation)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return operation(*args, **kwargs)
        except AccountDisabled:
            raise
        except Exception:
            pass
        raise NodeRevoked("the account is not granted to this device")

    return run


@_closed
def check(token: str, right: str, kind: str, account: str, rev: str, *, server: str | None = None) -> GrantedAccount:
    """What the device that sent ``token`` may do with an account, as of revision ``rev`` of ``right``. ``server``: for
    ``tools``, and only there, the MCP server a turn on the account wants to call. NodeRevoked, or AccountDisabled for
    ``use`` and ``tools`` of an account that is switched off."""
    _need(_hex(rev))
    found, now = _find(_digest(token), right, kind, account, server)
    _need(hmac.compare_digest(rev, now))
    return found


@_closed
def still(found: GrantedAccount) -> None:
    """:func:`check` again while a turn runs. The revision may have moved on, when something else was granted: this account must
    have been granted all the time."""
    _need(_find(found._digest, found.right, found.kind, found.id, found.server)[0] == found)


def _asked(ids: Iterable[Any]) -> list[Account]:
    found = [tuple(i) for i in ids]
    _need(len(found) <= _MOST and len(set(found)) == len(found) and all(len(i) == 2 and is_account(*i) for i in found))
    return found


def _kept(old: Iterable[dict[str, str]], names: Sequence[Any], now: Mapping[Any, str | None], what: str, rev: str) -> list[dict[str, str]]:
    """The rows of a list for ``names``. One that was there stays as it was granted, unless it is confirmed to be another
    one now: naming it again is a new grant. One that nobody can say anything of now stays too, void: it must not keep the
    person from taking away another."""
    before = {_key(row): row for row in old}
    rows = []
    for name in names:
        row, value = before.get(name), now.get(name)
        if row is None or value is not None and value != row[what]:
            if value is None:
                raise ProviderError("node_grant", "Only an account with a confirmed login, or an MCP server that is switched on, "
                                    "can be granted. Refresh and try again.", 409)
            row = {**({"name": name} if isinstance(name, str) else {"kind": name[0], "id": name[1]}), what: value, "since": rev}
        rows.append(row)
    return rows


@_safe
def set_grant(pair: str, *, use: Iterable[Account], manage: Iterable[Account], tools: Iterable[str],
              expected: Mapping[str, str | None], logins: Mapping[Account, str | None] | None = None) -> Grant:
    """Replace what the paired device ``pair`` is granted, all three rights at once. ``expected``: the revisions the person saw
    (:attr:`Grant.expected`, all None for no grant). ``logins``: :func:`login_of` each account as they saw it. A 409
    when either changed. A right whose list changes gets a new revision, and without ``use`` there are no ``tools``. The
    callbacks of :func:`on_revoke` run in this thread, once the file is written."""
    try:
        asked = {"use": _asked(use), "manage": _asked(manage)}
        servers = list(tools)
        _need(len(servers) <= _MOST and len(set(servers)) == len(servers) and all(map(pair_store.mcp_name, servers)))
        _need(expected.keys() == set(RIGHTS) and all(rev is None or _hex(rev) for rev in expected.values()))
    except (ValueError, TypeError, AttributeError):
        raise InvalidRequest("name each account by kind and id, each MCP server by name, and all three revisions") from None
    if _DEFAULT_CODE in asked["manage"]:
        raise ProviderError("node_grant", "The default Qwen Code login can be used from other devices, not managed.", 409)
    with pair_store._locked() as folder:
        rows, stored = _patiently(lambda: pair_store._load(folder))["inbound"], _stored(folder)
        digests = {row["id"]: row["digest"] for row in rows}
        # Those of pairings that are gone go with this write.
        stored = {i: entry for i, entry in stored.items() if digests.get(i) == entry["digest"]}
        old = stored.get(pair)
        if pair not in digests or dict(expected) != {right: old[right]["rev"] if old else None for right in RIGHTS}:
            raise devices.stale()
        before = {right: old[right]["servers" if right == "tools" else "accounts"] if old else [] for right in RIGHTS}
        now = {i: login_of(*i) for i in {*asked["use"], *asked["manage"]}}
        if logins is not None and any(logins.get(i) != login for i, login in now.items()):
            raise devices.stale()
        fresh = {right: secrets.token_hex(16) for right in RIGHTS}
        after = {right: _kept(before[right], asked[right], now, "identity", fresh[right]) for right in ("use", "manage")}
        after["tools"] = _kept(before["tools"], servers, _servers(), "target", fresh["tools"]) if after["use"] and servers else []
        entry = _Private(digest=digests[pair])
        for right in RIGHTS:
            same = old is not None and sorted(after[right], key=_key) == sorted(before[right], key=_key)
            entry[right] = {"rev": old[right]["rev"] if same else fresh[right],
                            "servers" if right == "tools" else "accounts": after[right]}
        _save(folder, _GRANTS, {"v": _VERSION, "grants": {**stored, pair: entry}})
        withdrawn = any(row not in after[right] for right in RIGHTS for row in before[right])
    if withdrawn:
        for callback in list(_callbacks):
            try:
                callback(pair)
            except Exception as exc:
                log.error("a turn of a paired device could not be stopped at once: %s", type(exc).__name__)
    return _view(pair, entry)


def on_revoke(callback: Callable[[str], None]) -> Callable[[], None]:
    """``callback(pair)`` after something was taken away from a paired device, in the thread of :func:`set_grant`: what runs for
    it should ask :func:`still` now. Returns what ends that. A pairing that is removed as a whole is only seen by
    :func:`still`."""
    _callbacks.append(callback)

    def remove() -> None:
        if callback in _callbacks:
            _callbacks.remove(callback)

    return remove
