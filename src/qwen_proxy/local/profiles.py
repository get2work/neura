"""Local performance preferences and the last verified managed restore candidate."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, fields
from pathlib import Path

from ..providers.errors import ProviderError
from ..settings import config_dir
from ..settings_store import _write_atomic
from . import options
from .config import PROFILES, Config

_SETTINGS = ("context", "max_tokens", "concurrency", "gpu_layers", "temperature", "top_p", "tuning",
             "timeout", "queue_timeout", "prompt_timeout", "first_token_timeout", "idle_timeout")
_LAST = "local_last_working.json"


def _folder(config: Config) -> Path:
    identity = (config.mode, config.model_id, config.model, config.engine, config.accelerator,
                config.quant, config.revision, config.model_file, config.vision, config.projector,
                config.url if config.mode == "external" else "")
    if config.runtime_id or config.weights_id:
        identity += (config.runtime_id, config.weights_id)
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return config_dir() / "local-profiles" / key


def _read(path: Path) -> dict:
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        return row if isinstance(row, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _write(path: Path, row: dict) -> None:
    try:
        _write_atomic(path, json.dumps(row, indent=2) + "\n")
    except OSError:
        raise ProviderError("settings_unavailable", "Could not save the local inference profile.", 503) from None


def remember(config: Config) -> None:
    if config.mode == "off":
        return
    config._validate()
    # Separate files let independent profile writes coexist without a read/modify/write race.
    _write(_folder(config) / f"{config.profile}.json", {key: getattr(config, key) for key in _SETTINGS})


def saved(config: Config) -> dict[str, dict]:
    if config.mode == "off":
        return {}
    folder = _folder(config)
    result = {}
    for profile in PROFILES:
        row = _read(folder / f"{profile}.json")
        if row.keys() != set(_SETTINGS):
            continue
        try:
            config.updated(row)
        except ProviderError:
            continue
        result[profile] = row
    return result


def _check_candidate(config: Config) -> None:
    config._validate()
    if config.engine != "auto" and config.accelerator != "auto":
        options.check(config, config.engine, config.accelerator)


def record_working(config: Config) -> None:
    """Called only after the managed worker passes the inference check."""
    if config.mode == "managed":
        _check_candidate(config)
        _write(config_dir() / _LAST, asdict(config))


def last_working() -> Config | None:
    row = _read(config_dir() / _LAST)
    keys = {field.name for field in fields(Config)}
    if row.get("mode") != "managed" or row.keys() not in (keys, keys - {"runtime_id", "weights_id"}):
        return None
    try:
        config = Config(**row)
        _check_candidate(config)
        return config
    except ProviderError:
        return None
