"""What the firewall of this computer does with the port of linking (``ports.check``), for somebody whose link gets no answer.

Public API: Port, in_the_way.

Two computers of one person often have the same firewall, and for a link each way both have to let the other one in. So when nothing
answers there, this side's port is looked at too. Nothing is changed, and the manager of ports and firewall can be off.
"""

from __future__ import annotations

import asyncio

from fastapi import FastAPI

from ..ports import check

__all__ = ["Port", "in_the_way"]

Port = tuple[str, int]  # the address with its prefix, as ``ports.check`` takes it


async def in_the_way(app: FastAPI) -> str:
    """A sentence to go behind "nothing answered"; "" when nothing here keeps other computers out, or nobody can tell."""
    here: Port | None = getattr(app.state, "link_port", None)
    if here is None:
        return ""
    found = await asyncio.to_thread(check, *here)
    return f" This computer cannot be reached on port {here[1]} either: {found.message}" if found.state in ("missing", "blocked") else ""
