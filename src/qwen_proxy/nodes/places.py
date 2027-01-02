"""The place of each account of another computer among the accounts here: its group, its turn in the order, on or off.

Public API: Seat, Draft, look, change, in_groups, replaced.

Three files hold it. ``accounts.json`` has the groups and the accounts of this computer, ``nodes.json`` the accounts of other
computers that are used, and ``nodes-page.json`` (``nodes.page``) those that are not. A :class:`Draft` is all three as one list, and
:func:`change` writes what was made of it.

Nobody can write three files at once. The order is such that an account never gets requests that neither the old nor the new
state gives it, also for an older Neura, which does not know the third file: first what stops or moves is stopped, then the groups
change, and what is to be used comes last. After an interruption an account is off that should be on, never the other way round.

Everything here reads files, and :func:`change` waits for a lock: call it in a thread.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from .. import account_changes, accounts
from ..account_changes import Refused
from ..accounts import BROWSER, CODE, DEFAULT, Accounts, Group
from ..errors import ConfigError, UnknownAccount
from ..rotation import NO_GROUP
from . import page, store
from .page import Kept, Page
from .store import SELF, NodesConfig, RemoteMember

KINDS = (BROWSER, CODE)
_MADE = Group("main", (DEFAULT,), (DEFAULT,), other_projects=True)  # as account_changes.with_home makes it


@dataclass(frozen=True)
class Seat:
    """``where``: the name of a group here, which can be gone, ``NO_GROUP`` for the requests in none, None for nowhere."""

    device: str
    kind: str
    account: str
    where: str | None
    on: bool

    @property
    def id(self) -> str:
        return store.member_id(self.device, self.kind, self.account)


def _spot(row: RemoteMember | Kept) -> str | None:
    if row.group is not None:
        return row.group
    return NO_GROUP if isinstance(row, RemoteMember) or row.loose else None


def _put(line: list[str], rows: Iterable[RemoteMember | Kept]) -> None:
    """As ``members.members`` does it: each at its position of the whole list, those without one last."""
    for row in sorted(rows, key=lambda r: (r.position is None, r.position or 0)):
        line.insert(len(line) if row.position is None else row.position, row.id)


class Draft:
    """The accounts as they are, to be edited. ``known``: accounts.json. ``seats``: the accounts of other computers by id.
    ``usable`` False: a file about those cannot be read, so there are none and none can be changed."""

    def __init__(self, known: Accounts, config: NodesConfig, held: Page) -> None:
        self.known = known
        self.usable = not (config.damaged or held.damaged)
        self.seats: dict[str, Seat] = {}
        self.removed = list(held.removed)
        self.aliases = dict(held.aliases)
        self.names = dict(held.names)
        self.pins = dict(held.pins)
        self._config, self._held = config, held
        self._raw: dict[str, RemoteMember | Kept] = {}
        self._lines: dict[tuple[str, str], list[str]] = {}  # only those with an account of another computer
        if self.usable:
            self._read()
        self._was = dict(self.seats), {key: list(line) for key, line in self._lines.items()}

    def _read(self) -> None:
        used = [row for row in self._config.members if row.id not in self._held.stopped]
        kept = [row for row in self._held.kept if row.id not in self.removed]
        # Positions in nodes.json count without those that are off, as that list is all an older Neura knows.
        for rows, on in ((used, lambda _: self._config.routes), (kept, lambda row: row.on)):
            found: dict[tuple[str, str], list[RemoteMember | Kept]] = {}
            for row in rows:
                spot = _spot(row)
                if spot and (group := self.known.group(spot)) is not None:
                    spot = group.name
                self._raw[row.id] = row
                self.seats[row.id] = Seat(row.device, row.kind, row.account, spot, on(row))
                if self._there(spot):
                    found.setdefault((spot, row.kind), []).append(row)
            for key, members in found.items():
                line = self.line(*key)
                _put(line, members)
                self._lines[key] = line

    def _there(self, where: str | None) -> bool:
        return where == NO_GROUP or where is not None and self.known.group(where) is not None

    def _here(self, where: str, kind: str) -> list[str]:
        """The accounts of this computer in that group."""
        if where == NO_GROUP:
            return [DEFAULT]
        group = self.known.group(where)
        return [] if group is None else list(getattr(group, kind))

    # -- what is shown --------------------------------------------------------------------------------

    def line(self, where: str, kind: str) -> list[str]:
        """The accounts of a group, or of the requests in none, in their order: those of this computer and the others."""
        return list(self._lines.get((where, kind)) or self._here(where, kind))

    def loose(self) -> dict[str, list[str]] | None:
        """The order for requests in no group; None while no account of another computer is there."""
        return {kind: self.line(NO_GROUP, kind) for kind in KINDS} if any(s.where == NO_GROUP for s in self.seats.values()) else None

    def group_of(self, account_id: str) -> str | None:
        where = self.seats[account_id].where
        return where if where and self._there(where) else None

    def idle(self) -> set[tuple[str, str]]:
        """The groups (name and kind) whose projects get no answer of that kind, as none of their accounts is on."""
        def on(account_id: str) -> bool:
            if account_id in self.seats:
                return self._sends(account_id)
            return account_id == DEFAULT or (found := self.known.find(account_id)) is not None and found.enabled

        return {(group.name, kind) for group in self.known.groups if group.projects or group.other_projects
                for kind in KINDS if not any(map(on, self.line(group.name, kind)))}

    def titles(self, paired: Mapping[str, str]) -> dict[str, str]:
        """What each computer with an account here is called: its name, with a number behind it where another one or an account here
        has that. ``paired``: the names of the pairings. What :attr:`names` has of it stays, so that no two change places."""
        taken = {name.casefold() for name in (DEFAULT, *(a.label for a in self.known), *self.aliases.values())}
        unnamed = {seat.device for seat in self.seats.values() if seat.id not in self.aliases}
        found: dict[str, str] = {}

        def both(name: str) -> set[str]:
            return {name.casefold(), f"{name} (Qwen Code)".casefold()}

        def take(device: str, name: str) -> None:
            found[device] = name
            if device in unnamed:
                taken.update(both(name))

        later = []
        for device in dict.fromkeys(seat.device for seat in self.seats.values()):
            kept = self.names.get(device)
            if (name := paired.get(device) or kept) is None:
                continue
            if (kept is not None and re.fullmatch(rf"{re.escape(name)}( \(\d+\))?", kept)
                    and (device not in unnamed or not both(kept) & taken)):
                take(device, kept)
            else:
                later.append((device, name))
        for device, name in later:
            take(device, next(n for n in (name, *(f"{name[:56]} ({i})" for i in range(2, 1000))) if not both(n) & taken))
        return found

    # -- what can be changed --------------------------------------------------------------------------

    def need(self, account_id: str) -> Seat:
        if not self.usable:
            raise page.unusable()
        seat = self.seats.get(account_id)
        if seat is None:
            raise UnknownAccount(f"no account {account_id[:40]!r} of another computer is used here")
        return seat

    def local(self, edit: Callable[[Accounts], Accounts]) -> None:
        """Change accounts.json. In each group the accounts of other computers stay behind the one they were behind. Those of a
        group that is gone go to the group a new account joins; when there is none they are in no group, and get nothing."""
        before, lines, self._lines = self.known, self._lines, {}
        self.known = edit(before)
        gone = []
        for (where, kind), old in lines.items():
            far = [i for i in old if i in self.seats]
            if not self._there(where):
                gone += far
                continue
            line = self._here(where, kind)
            for account_id in far:
                ahead = next((i for i in reversed(old[:old.index(account_id)]) if i in line), None)
                line.insert(0 if ahead is None else line.index(ahead) + 1, account_id)
            self._lines[where, kind] = line
        home = account_changes.home_group(self.known)
        for account_id in gone:
            self.move(account_id, None if home is None else home.name)

    def move(self, account_id: str, where: str | None) -> None:
        """To the end of a group; None: to none."""
        seat = self.need(account_id)
        self._leave(account_id)
        self.seats[account_id] = replace(seat, where=where)
        if where is not None:
            self._lines[where, seat.kind] = [*self.line(where, seat.kind), account_id]

    def _leave(self, account_id: str) -> None:
        for key, line in list(self._lines.items()):
            if account_id in line:
                line = [i for i in line if i != account_id]
                self._lines[key] = line
                if not any(i in self.seats for i in line):
                    del self._lines[key]

    def order(self, where: str, kind: str, ids: Sequence[str]) -> None:
        """The whole list of a group. What joins it leaves its old place, and what is left out is in no group."""
        far = [i for i in ids if i.startswith("node-")]
        for account_id in far:
            if self.need(account_id).kind != kind:
                raise UnknownAccount(f"{account_id} is no {kind} account")
        for account_id in [i for i in self.line(where, kind) if i in self.seats and i not in far]:
            self.move(account_id, None)
        for account_id in far:
            if self.seats[account_id].where != where:
                self.move(account_id, where)
        if far:
            self._lines[where, kind] = list(ids)

    def home(self) -> str:
        """Where a further account goes, as ``account_changes.taking_over`` has it. But no new group is made while an account of
        another computer is there for the requests in none: the group would take them away from it."""
        group = account_changes.home_group(self.known)
        if group is None:
            if self.loose() is not None:
                return NO_GROUP
            self.known, group = account_changes.with_home(self.known)
        return group.name

    def gather(self) -> None:
        """The group that was just made for a new account takes the requests in none: those who had them come along, in front of it."""
        group = account_changes.home_group(self.known)
        if group is None or self.loose() is None:
            return
        for kind in KINDS:
            line = self.line(NO_GROUP, kind)
            if any(i in self.seats for i in line):
                self.order(group.name, kind, [*line, *(i for i in self.line(group.name, kind) if i not in line)])

    def switch(self, account_id: str, on: bool) -> None:
        seat = self.need(account_id)
        self.seats[account_id] = replace(seat, on=on)
        if on and seat.where is not None and not self._there(seat.where):
            self.move(account_id, self.home())

    def take_over(self, account_id: str, yes: bool) -> None:
        if not yes:
            self.move(account_id, None)
        elif self.group_of(account_id) is None:
            self.move(account_id, self.home())

    def remove(self, account_id: str) -> None:
        self.need(account_id)
        self._leave(account_id)
        seat = self.seats.pop(account_id)
        self.removed = [*(i for i in self.removed if i != account_id), account_id]
        for names in (self.aliases, self.names):
            names.pop(account_id, None)
        if not self.of_device(seat.device):
            for about in (self.names, self.pins):
                about.pop(seat.device, None)
        # The group that the first link made goes with the last account. One that the person made stays, with its projects, and so
        # does this one while an account waits for the requests in no group: those would all go to it.
        if not self.known and self.known.groups == (_MADE,) and not any(self._there(s.where) for s in self.seats.values()):
            self.known = replace(self.known, groups=())

    def of_device(self, device: str) -> list[str]:
        return [i for i, seat in self.seats.items() if seat.device == device]

    def renew(self, device: str, pin: str, paired: Iterable[str]) -> None:
        """What was known of the computer with this certificate under a pairing that is gone is now of ``device``: the place, the switch and
        the name of each account. A name does not say that it is the same computer."""
        gone = {old for old, its in self.pins.items() if its == pin and old != device and old not in paired}
        seats, self.seats = self.seats, {}
        for account_id, seat in seats.items():
            made = replace(seat, device=device)
            if seat.device not in gone:
                self.seats[account_id] = seat
            elif made.id in seats or made.id in self.removed:
                self._leave(account_id)
            else:
                self.seats[made.id] = made
                self._raw[made.id] = self._raw[account_id]
                self._lines = {key: [made.id if i == account_id else i for i in line] for key, line in self._lines.items()}
                for names in (self.aliases, self.names):
                    if account_id in names:
                        names[made.id] = names[account_id]
            if seat.device in gone:
                for names in (self.aliases, self.names):
                    names.pop(account_id, None)
        for old in gone:
            for about in (self.names, self.pins):
                about.pop(old, None)

    def join(self, device: str, kind: str, account: str, *, asked: bool) -> str | None:
        """As the last spare. ``asked``: the person chose this computer just now, so what was removed or off comes back too."""
        if not self.usable:
            raise page.unusable()
        made = Seat(device, kind, account, None, True)
        if (seat := self.seats.get(made.id)) is not None:
            if asked:
                self.switch(made.id, True)
                if seat.where is None or seat.where == NO_GROUP and self.known.rest is not None:  # where nothing reaches it
                    self.move(made.id, self.home())
            return made.id
        if made.id in self.removed:
            if not asked:
                return None
            self.removed.remove(made.id)
        self.seats[made.id] = made
        self.move(made.id, self.home())
        return made.id

    # -- what is written ------------------------------------------------------------------------------

    def _sends(self, account_id: str) -> bool:
        seat = self.seats[account_id]
        return seat.on and seat.where is not None

    def _result(self) -> tuple[NodesConfig, Page]:
        # Without what an interrupted change left in nodes.json, where an older Neura would use it.
        members, kept = tuple(row for row in self._config.members if row.id not in self._held.stopped), self._held.kept
        if self._was != (self.seats, self._lines):
            members, kept = self._placed()
        main = SELF if members and any(map(self._sends, self.seats)) else self._config.main
        return (NodesConfig(main, members),
                replace(self._held, kept=kept, removed=tuple(self.removed), aliases=self.aliases, names=self.names, pins=self.pins))

    def _placed(self) -> tuple[tuple[RemoteMember, ...], tuple[Kept, ...]]:
        used, kept = [], []
        for account_id, seat in self.seats.items():
            who, where, raw = (seat.device, seat.kind, seat.account), seat.where, self._raw.get(account_id)
            line, sends = self._lines.get((where or NO_GROUP, seat.kind), []), self._sends(account_id)
            place = len(line)
            if account_id in line:
                before = line[:line.index(account_id)]
                place = sum(i not in self.seats or self._sends(i) for i in before) if sends else len(before)
            elif raw is not None:  # its group is gone
                place = raw.position
            if sends:
                used.append(RemoteMember(*who, where or None, place))
            else:
                kept.append(Kept(*who, where or None, place if where is not None else None, seat.on, where == NO_GROUP))
        return tuple(used), tuple(kept)


# ---------------------------------------------------------------------------
# The files


def look(known: Accounts) -> Draft:
    """To show. Two files that are written one after the other can be a moment apart."""
    return Draft(known, store.config(), page.read())


def in_groups(known: Accounts) -> bool:
    """Whether a group of ``known`` has an account of another computer, on or off."""
    draft = look(known)
    return any(draft.group_of(i) is not None for i in draft.seats)


def change(edit: Callable[[Draft], None]) -> tuple[Accounts, Accounts]:
    """``account_changes.change`` for all three files. A ProviderError when those about other computers cannot be written."""
    with accounts.changing():
        draft = Draft(accounts.load(), store.config(), page.read())
        before = draft.known
        edit(draft)
        try:
            accounts._check(draft.known)
        except ConfigError as exc:
            raise Refused(str(exc)) from None
        _write(before, draft)
    return before, draft.known


def _keep(held: Page) -> None:
    """Write what belongs here; links and blocks can have changed since it was read."""
    page.edit(lambda now: replace(now, kept=held.kept, removed=held.removed, aliases=held.aliases, names=held.names, pins=held.pins))


def _write(before: Accounts, draft: Draft) -> None:
    groups = draft.known != before
    if not draft.usable:
        if groups:
            accounts.save(draft.known)
        return
    old, was = draft._config, draft._held
    new, wanted = draft._result()
    used = {row.id: row.group for row in old.members if old.routes and row.id not in was.stopped}
    begins = [row for row in new.members if used.get(row.id, NO_GROUP) != row.group]  # a group is never named NO_GROUP
    halted = {row.id: row for row in (*new.members, *old.members, *was.kept)}  # the old place wins
    first = replace(wanted, kept=(*wanted.kept, *(Kept(r.device, r.kind, r.account, r.group, r.position, False, _spot(r) == NO_GROUP)
                                                  for r in (halted[row.id] for row in begins))))
    moving = {row.id for row in begins}
    still = {row.id for row in new.members} - moving
    between = NodesConfig(old.main, tuple(row for row in old.members if row.id in still))
    now = old
    try:
        if first != was:
            _keep(first)
        if groups:
            if between != old:
                now = store.set_config(between.main, between.members)
            accounts.save(draft.known)
    except Exception:
        # As it was: the nodes first, which the page still stops.
        with contextlib.suppress(Exception):
            if now != old:
                store.set_config(old.main, old.members)
            if first != was:
                _keep(was)
        raise
    if new != now:
        store.set_config(new.main, new.members)
    if wanted != first:
        _keep(wanted)


def replaced(write: Callable[[], NodesConfig]) -> NodesConfig:
    """``write`` sets ``nodes.json`` as a whole, as the page of an older version does: what it names is in use, and no longer off."""
    with accounts.changing():
        found = write()
        ids = {row.id for row in found.members}
        held = page.read()
        if ids & held.stopped:
            _keep(replace(held, kept=tuple(row for row in held.kept if row.id not in ids),
                          removed=tuple(i for i in held.removed if i not in ids)))
    return found


__all__ = ["KINDS", "Seat", "Draft", "look", "change", "in_groups", "replaced"]
