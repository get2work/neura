"""The accounts of paired devices as members of the groups here: what ``rotation.members`` gives, and those that ``nodes.json``
puts next to them.

Public API: NO_GROUP, said, members, group_of, extend.

A request in no group stays on the default accounts, unless nodes.json has an account for such requests: then it runs in a group
that is made here, of the default accounts and those. Without nodes.json, or while this computer is not the main, everything is
as ``rotation`` has it. An account that is switched off or removed (``nodes.page``) is as not there. Nothing is asked or sent: what is known of a device is in the runtime of its accounts.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import accounts, rotation
from ..accounts import BROWSER, DEFAULT, Accounts, Group
from ..local import pair_store
from ..rotation import NO_GROUP, Member, said
from ..settings import config_dir
from . import page, store

if TYPE_CHECKING:
    from ..account_runtime import Chosen

__all__ = ["NO_GROUP", "said", "members", "group_of", "extend"]

_MADE = Group(NO_GROUP, (DEFAULT,), (DEFAULT,))
_read: tuple[Path, tuple[int, ...], store.NodesConfig] | None = None  # nodes.json as it was read last


def _config() -> store.NodesConfig:
    """``store.config``, read again only once the file was replaced: one request looks several times, on the event loop, and a change
    must count at the next look, also in the middle of a turn."""
    global _read
    path = config_dir() / "local-pairing" / store._NODES
    try:
        info = path.stat()  # before it is read: a change in between is seen next time
    except FileNotFoundError:
        return store.NodesConfig()
    except OSError:
        return store.config()
    stamp, kept = (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino), _read
    if kept is not None and kept[:2] == (path, stamp):
        return kept[2]
    found = store.config()
    if not found.damaged:  # that can be over with the same file: it is just being replaced
        _read = path, stamp, found
    return found


def _rows(group: Group, kind: str | None = None) -> list[store.RemoteMember]:
    config = _config()
    if not config.routes or not config.members:
        return []
    held = page.current()
    if held.damaged:  # it may say that one of them is off
        return []
    return [row for row in config.members if kind in (None, row.kind)
            and (row.group or NO_GROUP).casefold() == group.name.casefold()
            and row.id not in held.stopped and row.device not in held.unconfirmed]


def _runtime(row: store.RemoteMember) -> Any:
    if row.kind == BROWSER:
        from . import client

        return client.runtime(row.device, row.account)
    from . import client_code

    return client_code.runtime_of(row)


def _label(row: store.RemoteMember, state: Any) -> str:
    from . import client

    if client.known(row.device) is None:  # it told nothing yet: the pairing has its name
        try:
            name = next(pair["name"] for pair in pair_store.read()["outbound"] if pair["id"] == row.device)
            return f"{name} ({row.account})"
        except Exception:
            pass
    return state.label


def members(known: Accounts, group: Group, kind: str, runtime: Callable[[Any], Any] | None = None) -> tuple[Member, ...]:
    """``rotation.members`` with the remote accounts of the group. One with a ``position`` is at that place of the whole list, the
    others come last. ``runtime`` is for the accounts of this computer; with it a remote one gets its own too. A remote account
    always counts as enabled: only its device knows, and says so in its status."""
    found = list(rotation.members(known, group, kind, runtime))
    rows = _rows(group, kind)
    for row in sorted((r for r in rows if r.position is not None), key=lambda r: r.position) + [r for r in rows if r.position is None]:
        state = _runtime(row) if runtime else None
        member = Member(row.id, "a paired device" if state is None else _label(row, state), kind, runtime=state, remote=True)
        found.insert(len(found) if row.position is None else row.position, member)
    return tuple(found)


def group_of(known: Accounts, name: str) -> Group | None:
    """The group of that name now, also the one that :func:`extend` makes."""
    return _MADE if name == NO_GROUP else known.group(name)


def extend(chosen: Chosen, known: Accounts | None = None) -> Chosen:
    """``chosen`` for a request in no group, whose caller may choose accounts: with the group made for it when a paired device has an
    account for such requests, else as it is."""
    if chosen.group is not None or chosen.only_default or not chosen.is_default or not _rows(_MADE):
        return chosen
    return replace(chosen, group=_MADE, known=accounts.load_groups() if known is None else known)
