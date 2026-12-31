"""Neura entry points and compatibility with existing qwen-proxy installations."""

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Mapping
from pathlib import Path


def env_name(key: str) -> str:
    """QWEN_PROXY_X and QWEN_X become NEURA_X; QWEN_CODE_X keeps CODE_."""
    if key.startswith("QWEN_PROXY_"):
        return "NEURA_" + key.removeprefix("QWEN_PROXY_")
    if key.startswith("QWEN_"):
        return "NEURA_" + key.removeprefix("QWEN_")
    return key


def env(key: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Read a direct environment override. An explicit empty secret must stay empty."""
    source = os.environ if environ is None else environ
    return source.get(env_name(key), source.get(key))


def is_neura() -> bool:
    """A Neura launcher, python -m neura, the desktop tray or its child."""
    path = Path(sys.argv[0] if sys.argv else "")
    name, package = path.name.lower(), path.parent.name.lower()
    return (name in {"neura", "neura.exe", "neura-script.py"}
            or (name == "__main__.py" and package == "neura")
            or (name == "tray.py" and package == "qwen_proxy")
            or os.environ.get("NEURA_ENTRY") == "neura")


def system_name() -> str:
    """This computer's whole name, which can go on with that of its network; "" when it has none."""
    try:
        return socket.gethostname()
    except (OSError, ValueError):
        return ""


def computer_name() -> str:
    """This computer's own name, as pairing offers it; "" when it has none."""
    return system_name().split(".", 1)[0]


def _has_data(root: Path) -> bool:
    return any(item.name not in {"migration-backups", "tray.pid"}
               and not item.name.endswith(".lock") and not item.name.startswith("tray-show-")
               for item in root.iterdir())


def data_dir() -> Path:
    """Choose the data home without creating it or moving data on a read."""
    home = Path.home()
    legacy, current = home / ".qwen-proxy", home / ".neura"
    marker = current / "migration.json"
    if marker.exists() or marker.is_symlink():
        from .data_migration import migrated

        if migrated():
            return legacy
    if legacy.is_dir():
        if not current.is_dir() or not _has_data(current):
            return legacy
        if not _has_data(legacy) or is_neura():
            return current
        return legacy
    if current.is_dir() or is_neura():
        return current
    return legacy
