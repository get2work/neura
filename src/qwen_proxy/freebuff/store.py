"""What Neura keeps about Freebuff in ``freebuff.json``: the instructions of projects, and which connected services were confirmed.

Public API: Store, UNCONFIRMED. No login, no message and nothing else of the account is in it. While a text of Neura is in the
message box and not sent, its hash is.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..errors import QwenError
from ..settings import config_dir
from ..settings_store import _write_atomic

__all__ = ["Store", "UNCONFIRMED"]

log = logging.getLogger(__name__)

UNCONFIRMED: Any = object()
Connected = tuple[str, ...] | None  # None: cannot be read


class Store:
    """Read at the first use, written whole at each change."""

    def __init__(self) -> None:
        self._instructions: dict[str, str] | None = None
        self._confirmed: Any = UNCONFIRMED
        self._left = ""

    def _load(self) -> dict[str, str]:
        if self._instructions is None:
            self._instructions = {}
            try:
                saved = json.loads((config_dir() / "freebuff.json").read_text(encoding="utf-8"))
                projects, confirmed = saved.get("instructions", {}), saved.get("confirmed", UNCONFIRMED)
                self._left = str(saved.get("left") or "")
                self._instructions = {name: text for name, text in projects.items() if isinstance(text, str) and text}
                if confirmed is None or isinstance(confirmed, list) and all(isinstance(name, str) for name in confirmed):
                    self._confirmed = None if confirmed is None else tuple(sorted(confirmed))
            except FileNotFoundError:
                pass
            except (OSError, ValueError, AttributeError, RecursionError):
                log.warning("freebuff.json cannot be read; the instructions of Freebuff's projects and the confirmed services are unset")
        return self._instructions

    def _save(self, instructions: dict[str, str], confirmed: Any) -> None:
        data: dict[str, Any] = {"instructions": instructions}
        if confirmed is not UNCONFIRMED:
            data["confirmed"] = confirmed
        if self._left:
            data["left"] = self._left
        try:
            _write_atomic(config_dir() / "freebuff.json", json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            raise QwenError(f"freebuff.json cannot be written ({type(exc).__name__}); nothing was changed") from None
        self._instructions, self._confirmed = instructions, confirmed

    @property
    def instructions(self) -> dict[str, str]:
        return dict(self._load())

    def instruct(self, name: str, text: str) -> None:
        """Empty ``text`` removes the instructions of the project."""
        kept = {**self._load(), name: text}
        self._save({key: value for key, value in kept.items() if value}, self._confirmed)

    @property
    def left(self) -> str:
        """The hash of what Neura left in the message box: another Neura, or a new connection to the window, knows its text by it."""
        self._load()
        return self._left

    def leave(self, left: str) -> None:
        before = self.left
        if left == before:
            return
        self._left = left
        try:
            self._save(self._load(), self._confirmed)
        except QwenError:
            self._left = before
            raise

    def confirmed(self, connected: Connected) -> bool:
        self._load()
        return self._confirmed is not UNCONFIRMED and self._confirmed == connected

    def confirm(self, connected: Connected) -> None:
        self._save(self._load(), connected)

    def seen(self, connected: Connected) -> None:
        """A list was read. A confirmation of another one is over; one of "cannot be read" only when something is connected."""
        self._load()
        if self._confirmed is UNCONFIRMED or connected is None or connected == self._confirmed:
            return
        if self._confirmed is not None or connected:
            self._save(self._load(), UNCONFIRMED)
