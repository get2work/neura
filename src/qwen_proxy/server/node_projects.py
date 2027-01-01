"""The Qwen projects this computer made for the turns of paired mains (``node-projects.json``, in the private pairing folder).

Public API: Copy.

A main names a project of its own. Here that name can be one of the person's projects, whose files and instruction are nobody
else's, so a project is never looked up by its name: a turn enters only one that was made here for the same main, account and
login, by the id that was noted then, also after its grant was taken away and given back. The file holds those ids and hashes, no
name and no login. An account takes few projects (Qwen: 10), so some places are always left to the person.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import AuthError, ProjectError, ProjectLimitReached
from ..local import pair_store
from ..nodes import store, wire
from ..projects import MAX_NAME_LENGTH, PROJECT_ICON, ProjectRegistry, _failure

__all__ = ["Copy"]

log = logging.getLogger("qwen_proxy.server")

_FILE = "node-projects.json"
_MOST = 512
_FREE = 3  # as many projects the person can still make in the account after one was made for a main
_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


def _rows(folder: Path | None) -> list[dict[str, str]]:
    data = store._load(folder, _FILE)
    if data is None:
        return []
    rows = data["projects"]
    store._need(data.keys() == {"v", "projects"} and isinstance(rows, list))
    for row in rows:
        store._need(isinstance(row, dict) and row.keys() == {"pair", "key", "id"} and store._device(row["pair"]))
        store._need(wire._hex(row["key"], 64) and isinstance(row["id"], str) and _ID.fullmatch(row["id"]) is not None)
    return rows


def _change(edit: Callable[[list[dict[str, str]]], list[dict[str, str]]]) -> None:
    with pair_store._locked() as folder:
        pairs = {row["id"] for row in pair_store._load(folder)["inbound"]}
        rows = [row for row in edit(_rows(folder)) if row["pair"] in pairs]
        store._save(folder, _FILE, {"v": 1, "projects": rows[-_MOST:]})


async def _safely(work: Callable[..., Any], *args: Any) -> Any:
    try:
        return await asyncio.to_thread(work, *args)
    except Exception as exc:
        log.warning("%s cannot be used (%s): turns of paired devices in a project are refused", _FILE, type(exc).__name__)
    raise wire.NodeUnavailable("that device cannot say which projects it made for others, so no turn in a project runs there now")


class Copy:
    """The project ``name`` of a main, as this computer has it for ``found``. For ``moving.place``."""

    def __init__(self, name: str, found: store.GrantedAccount, projects: ProjectRegistry, transport: Any, lock: asyncio.Lock) -> None:
        self._name, self._pair = name, found.pair
        self._key = hashlib.sha256(json.dumps([found.pair, found.id, found.identity, name]).encode()).hexdigest()
        self._projects, self._transport, self._lock = projects, transport, lock
        origin = f" ({found.pair_name})"
        self._title = name[:MAX_NAME_LENGTH - len(origin) - 4].rstrip() + origin

    async def _noted(self) -> str | None:
        rows = await _safely(lambda: _rows(pair_store._folder(create=False)))
        return next((row["id"] for row in rows if row["key"] == self._key), None)

    async def find(self) -> str | None:
        """Its id; None when there is none yet, or the person deleted it: Qwen would take chats in a deleted one without a word."""
        project_id = await self._noted()
        if project_id is None:
            return None
        if await self._projects._still_exists(project_id, self._transport, None):
            self._projects._names.setdefault(project_id, self._title)  # for the list of chats here
            return project_id
        # By its id too: another turn can have made a new one by now.
        await _safely(_change, lambda rows: [row for row in rows if (row["key"], row["id"]) != (self._key, project_id)])
        return None

    async def create(self, instruction: str) -> str:
        """Its name says whose it is, so that no turn of this computer takes it for the person's own."""
        async with self._lock:
            if (project_id := await self._noted()) is not None:
                return project_id  # by another turn that began at the same time
            rows = await self._projects._list(self._transport, None)
            if len(rows) >= await self._projects._limit(self._transport, None) - _FREE:
                full = ProjectLimitReached(f"project {self._name} cannot be made on that device: the account there has too few free "
                                           "projects, so this device is passed over")
                full.said = "has too few free projects for this one"
                raise full
            taken, title, n = {str(row.get("name")).casefold() for row in rows}, self._title, 1
            while title.casefold() in taken:
                n += 1
                title = f"{self._title} {n}"
            body = {"name": title, "icon": PROJECT_ICON, "custom_instruction": instruction, "memory_span": "project_only", "files": []}
            answer = await self._transport.fetch_json("/api/v2/projects/", body, method="POST")
            data = answer.get("data")
            project_id = data.get("id") if isinstance(data, dict) and answer.get("success") is not False else None
            if not isinstance(project_id, str) or _ID.fullmatch(project_id) is None:
                # Not looked for by its name, as ProjectRegistry does.
                failure = _failure(answer, "create the project")
                log.warning("no project was made for a paired device: %s", failure.message)
                raise failure if isinstance(failure, AuthError) else ProjectError(f"project {self._name} could not be made on that device")
            await _safely(_change, lambda rows: [*rows, {"pair": self._pair, "key": self._key, "id": project_id}])
            self._projects._names[project_id] = title
            log.info("made project %s (%s) for a paired device", title, project_id)
            return project_id
