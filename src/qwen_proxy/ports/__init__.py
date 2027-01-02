"""The ports of this computer and what its firewall does with them.

Public API: check, Report. ``check`` is the light look at one of Neura's own ports, also with the manager switched off; the manager
(``neura``, ``doors``, ``changes``) belongs to ``server/firewall_api.py`` and its switch.
"""

from __future__ import annotations

import os
import sys

from .report import Report

__all__ = ["check", "Report"]


def check(address: str, port: int, *, local: bool = False) -> Report:
    """Whether the firewall lets the network of ``address``, with its prefix, in to a port that this process listens on. Blocks for a
    moment, changes nothing and never raises. ``local``: the address may be of an ordinary network."""
    try:
        if sys.platform == "win32":
            from .. import windows_firewall

            return windows_firewall.inspect(address, port, os.getpid(), local=local)
        if sys.platform == "darwin":
            from . import mac

            return mac.inspect(address, port, os.getpid(), local=local)
    except Exception as exc:
        return Report("unknown", f"The firewall could not be read ({type(exc).__name__}).", next="Check again.")
    return Report("not_checked", "Neura does not check the firewall of Linux.")
