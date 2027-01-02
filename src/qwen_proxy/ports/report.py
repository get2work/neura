"""The answer of the light check, on every system, and how the text of other programs is shown."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["Report", "shown"]


def shown(text: str, limit: int = 300) -> str:
    """Text of another program for the page and the dialog: one line, no control characters."""
    return "".join(c if c.isprintable() else " " for c in text)[:limit].strip()


@dataclass(frozen=True)
class Report:
    """``state``: ok, partial, missing, blocked, off, waiting, unknown or not_checked. ``rule`` is the one that decides, as the
    person sees it, ``neura`` whether Neura made it, and ``next`` what to do. ``proposal`` and ``scope`` belong to ``apply``."""

    state: str
    message: str
    proposal: str = ""
    scope: Any = None
    rule: str = ""
    neura: bool = False
    next: str = ""
