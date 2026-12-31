"""Saved model choices, performance profiles and the last verified managed restore candidate."""

from __future__ import annotations

import hashlib
import json
import logging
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
_MODELS = "local_model_settings.json"
_LIMIT = 64
_MAX_BYTES = 256 * 1024
_MODEL_FIELDS = (*_SETTINGS, "mode", "engine", "accelerator", "preset", "model", "alias", "quant", "vision",
                 "projector", "revision", "model_file", "runtime_id", "weights_id", "profile", "tools", "structured",
                 "download_timeout", "install_timeout", "startup_timeout", "load_timeout", "upgrade_timeout")


def _identity(config: Config) -> tuple:
    identity = (config.mode, config.model_id, config.model, config.engine, config.accelerator,
                config.quant, config.revision, config.model_file, config.vision, config.projector,
                config.url if config.mode == "external" else "")
    if config.runtime_id or config.weights_id:
        identity += (config.runtime_id, config.weights_id)
    return identity


def _folder(config: Config) -> Path:
    key = hashlib.sha256(json.dumps(_identity(config)).encode()).hexdigest()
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


def _model_history() -> list[Config]:
    try:
        with (config_dir() / _MODELS).open("rb") as handle:
            raw = handle.read(_MAX_BYTES + 1)
        rows = json.loads(raw) if len(raw) <= _MAX_BYTES else []
    except (FileNotFoundError, ValueError, RecursionError):
        return []
    if not isinstance(rows, list) or len(rows) > _LIMIT:
        return []
    keys = set(_MODEL_FIELDS)
    return [Config(**row) for row in rows if isinstance(row, dict) and row.keys() == keys]


def _latest(*configs: Config) -> list[Config]:
    latest = {}
    for config in configs:
        if config.mode != "managed":
            continue
        try:
            _check_candidate(config)
            latest.setdefault(_identity(config), config)
        except (ProviderError, TypeError, ValueError, RecursionError):
            continue
        if len(latest) == _LIMIT:
            break
    return list(latest.values())


def _model_row(config: Config) -> dict:
    return {key: getattr(config, key) for key in _MODEL_FIELDS}


def record_models(previous: Config, current: Config) -> None:
    """Under the selection lease, only after the active file was replaced."""
    if "managed" not in (previous.mode, current.mode):
        return
    try:
        configs = _latest(current, previous, *_model_history())
        rows = [_model_row(config) for config in configs]
        _write_atomic(config_dir() / _MODELS, json.dumps(rows, allow_nan=False) + "\n")
    except OSError:
        # A failed history write must not roll back a successful settings save in memory.
        logging.getLogger(__name__).warning("Could not save per-model settings history.")


def model_configs(current: Config) -> list[dict]:
    """Host dashboard only. Recheck installed IDs without starting any executable."""
    from . import compatibility, library, planning, runtimes

    try:
        history = _model_history()
    except OSError:
        history = []
    configs = _latest(current, *history)
    inventory = {}
    if any(config.runtime_id for config in configs):
        try:
            inventory["runtimes"] = runtimes.discover({})
        except Exception:
            logging.getLogger(__name__).warning("Installed runtime inventory unavailable.")
    if any(config.weights_id for config in configs):
        try:
            inventory["library"] = library.inventory()
        except Exception:
            logging.getLogger(__name__).warning("Installed model inventory unavailable.")
    rows = []
    for config in configs:
        if config.runtime_id:
            runtime = planning.selected_runtime(config, inventory)
            if not runtime or runtime.get("usable") is not True:
                continue
            floor = compatibility.minimum(config.engine, config, tools=config.tools, structured=config.structured)
            version = runtime.get("version")
            if not (config.engine == "llama" and version == "" or compatibility.meets(config.engine, version, floor)):
                continue
        if config.weights_id and not planning.selected_weights(config, inventory):
            continue
        rows.append(dict(_model_row(config), autostart=False, auto_update=False, memory_override=False))
    return rows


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
