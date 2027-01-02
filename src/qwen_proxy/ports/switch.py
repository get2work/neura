"""Whether the ports and firewall manager is on. Only the Neura app's own window and ``config set`` on this computer say so.

Public API: KEY, state, stamp, at_rest, turn, follow. The server reads config.env anew each time it is asked, so the switch counts at once.
"""

from __future__ import annotations

import time

from ..errors import ConfigError
from ..settings import SPECS_BY_KEY, Settings, config_file_path, parse_value, read_layers
from ..settings_store import set_value, stored_values

__all__ = ["KEY", "state", "stamp", "at_rest", "turn", "follow"]

KEY = "QWEN_PROXY_PORT_MANAGER"
_SOURCES = {"env": "in the environment", ".env": "in a .env file"}


def _read(raw: str | None) -> bool:
    try:
        return bool(raw and raw.strip()) and parse_value(SPECS_BY_KEY[KEY], raw)
    except ConfigError:
        return False


def state() -> tuple[bool, str]:
    """For the app: on or off, and where else it is set when the app cannot switch it. Raises OSError or ValueError."""
    raw, source = read_layers().winner(KEY)
    return _read(raw), _SOURCES.get(source, "")


def stamp() -> tuple[int, int]:
    """Changes whenever config.env does. Looking at it does not open the file: Windows replaces none that another program has open, so
    an app that read it again and again would now and then make the server fail to save a setting."""
    try:
        found = config_file_path().stat()
    except OSError:
        return 0, 0
    return found.st_mtime_ns, found.st_size


def at_rest(seen: tuple[int, int]) -> bool:
    """Whether the last change is over a second ago: settings are often saved one after another."""
    return abs(time.time() - seen[0] / 1e9) > 1


def turn(on: bool) -> None:
    """Raises ConfigError or OSError."""
    if where := state()[1]:
        raise ConfigError(f"{KEY} is set {where}, which wins. Change it there.")
    set_value(KEY, "1" if on else "0")


def follow(running: Settings) -> bool:
    """Give the running server what config.env says now, and say whether the manager is on. When in doubt it is off."""
    if running.winning_source(KEY) not in ("flag", "env", ".env"):
        try:
            raw = stored_values(running.config_path or config_file_path()).get(KEY)
        except (OSError, ValueError):
            raw = None
        running.port_manager = _read(raw)
        running.sources[KEY] = "config" if raw and raw.strip() else "default"
    return running.port_manager is True
