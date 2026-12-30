"""Config.env editing, quoting, masking and listing (spec §7).

Public API: quote_value, mask, set_value, set_values, unset_value, list_lines.

Values are stored as ``KEY='value'`` so python-dotenv reads them back exactly
(Windows paths, quotes and a trailing backslash included). The file is rewritten
in place: other lines and comments are kept, and the write is atomic.
"""

from __future__ import annotations

import io
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path

from dotenv.parser import parse_stream

from .errors import ConfigError
from .settings import (
    KEY_PATTERN,
    SETTINGS,
    SPECS_BY_KEY,
    _read_env_file,
    check_value,
    config_file_path,
    find_dotenv_file,
    format_value,
    layer_has_value,
    parse_value,
    read_layers,
    registry_key,
    registry_values,
)

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD")
_HEADER = (
    "# Neura settings, written by `neura config set KEY VALUE`.\n"
    "# Precedence: command-line flags > environment > .env > this file > defaults.\n"
)


def quote_value(value: str) -> str:
    """``value`` single-quoted for a dotenv file.

    python-dotenv unescapes only ``\\\\`` and ``\\'`` inside single quotes, so a
    backslash is doubled only where it would otherwise be read as one of those
    (before ``\\``, ``'`` or the closing quote).
    """
    out: list[str] = []
    for i, ch in enumerate(value):
        if ch == "'":
            out.append("\\'")
        elif ch == "\\":
            nxt = value[i + 1] if i + 1 < len(value) else None
            out.append("\\\\" if nxt in (None, "\\", "'") else "\\")
        else:
            out.append(ch)
    return "'" + "".join(out) + "'"


def is_secret(key: str) -> bool:
    """Whether KEY's value must be masked when shown."""
    key = registry_key(key.upper())
    spec = SPECS_BY_KEY.get(key)
    return (bool(spec and spec.is_secret) or bool(_SECRET_NAME.search(key))
            or key.startswith(("NEURA_LOCAL_DEVICE_", "QWEN_PROXY_LOCAL_DEVICE_")))


def mask(key: str, value: str) -> str:
    """``value`` as shown to the user: secrets become ``***`` (+ last 4 chars when longer than 12; never of a
    password or ntfy topic)."""
    key = registry_key(key.upper())
    if value and (key == "QWEN_PROXY_NTFY_URL" or key.startswith(("NEURA_LOCAL_DEVICE_", "QWEN_PROXY_LOCAL_DEVICE_"))):
        return "***"
    # Hand-edited settings can contain credentials that config set would refuse.
    if value and key in SPECS_BY_KEY and (key.startswith(("QWEN_PROXY_MLX_", "QWEN_PROXY_NTFY_"))
                                         or key == "QWEN_PROXY_SHARE_VERIFICATION"):
        spec = SPECS_BY_KEY[key]
        try:
            check_value(spec, parse_value(spec, value))
        except ConfigError:
            return "***"
    if not value or not is_secret(key):
        return value
    return "***" + value[-4:] if len(value) > 12 and "PASSWORD" not in key.upper() else "***"


def _normalize_key(key: str) -> str:
    key = key.strip().upper()
    if not KEY_PATTERN.fullmatch(key):
        raise ConfigError(f"invalid key {key!r}: use letters, digits and _ (not starting with a digit)")
    return registry_key(key)


def _stored_form(key: str, value: str, *, force: bool) -> str:
    if "\n" in value or "\r" in value:
        raise ConfigError(f"{key}: value must be one line")
    key = registry_key(key.upper())
    spec = SPECS_BY_KEY.get(key)
    if spec is None:
        if not force:
            raise ConfigError(f"unknown setting {key} (use --force to store it anyway)")
        return value
    parsed = parse_value(spec, value)
    check_value(spec, parsed)
    # Paths keep what the user typed (``~`` and separators), so the file stays portable.
    return value.strip() if spec.kind == "path" else format_value(spec, parsed)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _with_lines(text: str, lines: Mapping[str, str | None]) -> tuple[str, set[str]]:
    """Edit only the named settings, including any shadowed spelling of each one."""
    # Parse whole assignments: a quoted key is valid, and a line inside a multiline value isn't a key.
    present: set[str] = set()
    out = ["\ufeff"] if text.startswith("\ufeff") else []
    for row in parse_stream(io.StringIO(text.removeprefix("\ufeff"))):
        key = registry_key(row.key) if row.key is not None else None
        raw = row.original.string
        if key is None or key not in lines:
            out.append(raw)
            continue
        # dotenv attaches preceding blank lines to the assignment.
        prefix = raw[:len(raw) - len(raw.lstrip())]
        out.append(prefix[:prefix.rfind("\n") + 1])
        if key not in present and (line := lines[key]) is not None:
            out.append(line + ("\r\n" if raw.endswith("\r\n") else "\n"))
        present.add(key)
    result = "".join(out)
    added = [line for key, line in lines.items() if key not in present and line is not None]
    if added:
        if result not in ("", "\ufeff") and not result.endswith("\n"):
            result += "\n"
        result += "\n".join(added) + "\n"
    return result, present


def _rewrite(path: Path, updates: Mapping[str, str | None]) -> set[str]:
    """Set (str) or remove (None) keys in ``path``; returns the keys that were present before."""
    lines = {}
    for name, value in updates.items():
        key = registry_key(name)
        if key in lines:
            raise ConfigError(f"duplicate setting {key}")
        if value and is_secret(key) and re.fullmatch(r"\*\*\*(?:.{4})?", value):
            previous = stored_values(path).get(key)
            if previous and previous != value and mask(key, previous) == value:
                raise ConfigError(f"{key}: re-enter the secret, not its masked value")
        lines[key] = None if value is None else f"{key}={quote_value(value)}"
    before = path.read_bytes().decode("utf-8") if path.is_file() else _HEADER
    after, present = _with_lines(before, lines)
    if after != before:
        _write_atomic(path, after)
    return present


def _override_note(key: str, path: Path) -> str | None:
    """A note when a source above the config file (env, .env) also sets KEY."""
    key = registry_key(key)
    if layer_has_value(key, registry_values(os.environ).get(key)):
        return f"note: {key} is also set in the environment, which wins over {path}"
    dotenv_path = find_dotenv_file()
    if dotenv_path is not None and dotenv_path.resolve() != path.resolve():
        dotenv = _read_env_file(dotenv_path, interpolate=True)
        if layer_has_value(key, registry_values(dotenv).get(key)):
            return f"note: {key} is also set in {dotenv_path}, which wins over {path}"
    return None


def set_value(key: str, value: str, *, force: bool = False, path: Path | None = None) -> str | None:
    """Validate and store KEY=value in the config file. Returns an override note, if any.

    Raises ConfigError for a bad key, an unknown key without ``force``, or a bad value.
    """
    key = _normalize_key(key)
    stored = _stored_form(key, value, force=force)
    target = path if path is not None else config_file_path()
    _rewrite(target, {key: stored})
    return _override_note(key, target)


def set_values(updates: Mapping[str, str | None], *, path: Path | None = None) -> list[str]:
    """Store (str) or remove (None) several known settings in one write, after every value is validated
    as ``set_value`` does; nothing is written when one is bad. Returns the override notes."""
    target = path if path is not None else config_file_path()
    stored: dict[str, str | None] = {}
    for key, value in updates.items():
        key = _normalize_key(key)
        if key in stored:
            raise ConfigError(f"duplicate setting {key}")
        stored[key] = None if value is None else _stored_form(key, value, force=False)
    if not stored or (not target.is_file() and all(v is None for v in stored.values())):
        return []
    _rewrite(target, stored)
    return [note for key in stored if (note := _override_note(key, target))]


def unset_value(key: str, *, path: Path | None = None) -> bool:
    """Remove KEY from the config file. Returns False if it was not stored."""
    key = _normalize_key(key)
    target = path if path is not None else config_file_path()
    if not target.is_file():
        return False
    return key in _rewrite(target, {key: None})


def stored_values(path: Path | None = None) -> dict[str, str]:
    """Uninterpolated config, using registry keys for known settings and keeping unknowns."""
    target = path if path is not None else config_file_path()
    return registry_values(_read_env_file(target, interpolate=False))


def list_lines(*, all_keys: bool = False) -> list[str]:
    """``config list``: stored ``KEY=value`` lines, or with ``all_keys`` every known
    setting as ``KEY  value  [source]``. Secrets are masked."""
    if not all_keys:
        return [f"{key}={mask(key, value)}" for key, value in stored_values().items()]
    layers = read_layers()
    width = max(len(spec.key) for spec in SETTINGS)
    lines = []
    for spec in SETTINGS:
        raw, source = layers.winner(spec.key)
        if raw is None:
            raw = format_value(spec, spec.default_value())
        lines.append(f"{spec.key:<{width}}  {mask(spec.key, raw) or '-'}  [{source}]")
    return lines
