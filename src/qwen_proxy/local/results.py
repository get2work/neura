"""Bounded local measurements. Keep settings and numbers, never prompts or worker paths."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict

from ..providers.errors import ProviderError
from ..settings import config_dir
from ..settings_store import _write_atomic
from .config import Config

_LIMIT = 64
_WORKLOAD = 1
# A median after long retrieval isn't the single workload used for device routing.
_OPTIMIZATION = 2
_FIELDS = {"key", "base", "workload", "objective", "extended", "at", "hardware", "engine", "accelerator",
           "settings", "context", "version", "quant", "repo", "revision", "metrics", "validated"}
_RUN_FIELDS = {"run_id", "model_index", "baseline", "target_context", "find_fit", "reason"}
_OBJECTIVES = {
    "generation": "generation_tps", "prompt": "prompt_tps", "throughput": "throughput_tps",
    "context": "verified_context", "sustained": "sustained_tps", "power": "tokens_per_watt",
    "quality": "weight_bits", "model": "weights_gb", "optimize": "generation_tps", "mcp": "mcp_passed",
}
_TUNABLE = ("engine", "accelerator", "gpu_layers", "context", "concurrency")


def _number(value) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e15


def _digest(data: dict) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def hardware_key(machine: dict) -> str:
    # Free space, memory usage and other active workloads change between probes.
    keys = ("platform", "os_version", "arch", "cpu", "ram_gb", "gpu", "gpu_vendor", "vram_gb", "unified",
            "cuda_compute_capability", "driver", "driver_version", "gpu_driver", "drivers")
    identity = {name: machine.get(name) for name in keys}
    # Keep legacy keys when the host reports no memory speed.
    speed = machine.get("memory_speed_mts")
    if type(speed) is int and speed > 0:
        identity["memory_speed_mts"] = speed
    devices = []
    for gpu in machine.get("gpu_devices", []):
        device = {k: v for k, v in gpu.items() if k not in ("vram_available_gb", "gpu_budget_gb", "gpu_budget_source")}
        if "runtime_limits" in device:
            device["runtime_limits"] = {
                runtime: {k: v for k, v in limits.items() if k != "gpu_budget_gb"}
                for runtime, limits in gpu["runtime_limits"].items()
            }
        devices.append(device)
    identity["devices"] = devices
    return _digest(identity)


def _runtime(config: Config) -> dict:
    ignored = ("url", "alias", "autostart", "auto_update", "download_timeout", "install_timeout", "upgrade_timeout")
    # Keep legacy measurement keys when neither inventory is selected.
    if not config.runtime_id and not config.weights_id:
        ignored += ("runtime_id", "weights_id")
    return {key: value for key, value in asdict(config).items() if key not in ignored}


def identity(config: Config, machine: dict, engine: str, worker) -> dict:
    return {"hardware": hardware_key(machine), "engine": engine, "version": worker.version,
            "repo": config.resolve(engine), "revision": worker.revision,
            "quant": config.llama_quant if engine == "llama" else ""}


def _base(config: Config, accelerator: str) -> str:
    return _digest({"settings": _runtime(config), "accelerator": accelerator})


def calibrated_count(config: Config, sample: dict, count: int | None) -> bool:
    # Match workload._run's output reservation and _calibrate's tolerance exactly.
    budget = config.context - min(config.max_tokens, 128, config.context // 8)
    return (type(count) is int and type(sample.get("prompt_tokens")) is int and sample["prompt_tokens"] == count
            and budget - max(12, budget // 50) <= count <= budget)


def calibrated(config: Config, sample: dict) -> bool:
    return sample.get("retained") is True and calibrated_count(config, sample, sample.get("verified_context"))


def _eligible(row: dict, *, screening: bool = False) -> bool:
    metrics = row.get("metrics")
    if (not isinstance(metrics, dict) or type(screening) is not bool
            or metrics.get("screening", False) is not screening):
        return False
    if row["objective"] != "optimize":
        return not screening and not {"quick_context", "tune_kv", "reused_at"}.intersection(metrics)
    quick = metrics.get("quick_context")
    reused = metrics.get("reused_at")
    return (type(metrics.get("tune_kv", False)) is bool
            and (not screening or type(row.get("context")) is int and row["context"] == quick)
            and ("quick_context" not in metrics or type(quick) is int and quick in (32768, 65536))
            and ("reused_at" not in metrics or type(reused) is int and type(row.get("at")) is int
                 and 0 < reused <= row["at"]))


def score(row: dict, *, screening: bool = False) -> float | None:
    if (row["validated"] is not True or row.get("stale") or row["objective"] == "mcp"
            or not _eligible(row, screening=screening)):
        return None
    if row["objective"] == "optimize":
        from . import quality

        metrics = row["metrics"]
        checks = metrics.get("quality_checks")
        if (row["extended"] is not True or row.get("reason") or metrics.get("retained") is not True
                or type(metrics.get("parallel")) is not int or metrics["parallel"] != 1
                or type(metrics.get("repetitions")) is not int or metrics["repetitions"] != 3
                or type(metrics.get("quality_version")) is not int or metrics["quality_version"] != quality.VERSION
                or type(metrics.get("quality_total")) is not int or metrics["quality_total"] != len(quality.CHECKS)
                or not isinstance(checks, dict) or len(checks) != metrics["quality_total"]
                or not all(type(v) is bool for v in checks.values())
                or type(metrics.get("quality_passed")) is not int or not metrics["quality_passed"]
                or metrics["quality_passed"] != sum(checks.values())):
            return None
    value = row["metrics"].get(_OBJECTIVES[row["objective"]])
    if type(value) in (int, float) and 0 < value < 1e15:
        return value
    return None


def record(current: dict, original: Config, accelerator: str, config: Config, objective: str,
           extended: bool, metrics: dict, validated: bool, *, optimization: dict | None = None) -> dict:
    row = {**current, "objective": objective, "extended": extended, "workload": _WORKLOAD,
           "base": _base(original, accelerator), "accelerator": config.accelerator,
           "context": config.context, "settings": _runtime(config)}
    if objective == "optimize":
        row.update(workload=_OPTIMIZATION, **(optimization or {}))
    row.update(key=_digest(row), at=int(time.time()), metrics=metrics, validated=validated)
    return dict(row, id=_digest(row))


def matches(row: dict, config: Config, accelerator: str, current: dict) -> bool:
    """A current tool check can be displayed, but never recommends settings."""
    if row["objective"] == "mcp":
        metrics = row.get("metrics")
        if not isinstance(metrics, dict):
            return False
        checks = metrics.get("mcp_checks")
        if (row["extended"] is not False or not isinstance(checks, dict) or not checks
                or not all(type(v) is bool for v in checks.values())
                or type(metrics.get("mcp_total")) is not int or metrics["mcp_total"] != len(checks)
                or type(metrics.get("mcp_passed")) is not int or metrics["mcp_passed"] != sum(checks.values())
                or type(metrics.get("mcp_version")) is not int or metrics["mcp_version"] < 1
                or metrics.get("verified_context") is not None or metrics.get("retained") is not None):
            return False
    return _matching_trial(row, config, accelerator, current) is not None


def candidate(row: dict, config: Config, accelerator: str, current: dict) -> Config | None:
    if row["objective"] == "mcp":
        return None
    return _matching_trial(row, config, accelerator, current)


def _matching_trial(row: dict, config: Config, accelerator: str, current: dict) -> Config | None:
    optimize = row["objective"] == "optimize"
    if (not _eligible(row) or type(row["workload"]) is not int
            or row["workload"] != (_OPTIMIZATION if optimize else _WORKLOAD)
            or not current or any(row[k] != value for k, value in current.items())):
        return None
    try:
        keys = (*_TUNABLE, "tuning") if optimize else _TUNABLE
        trial = config.updated({key: row["settings"][key] for key in keys})
        if optimize or row["objective"] == "mcp":
            if row["id"] != _digest({k: v for k, v in row.items() if k not in ("id", "stale")}):
                return None
            base = config.updated({"engine": current["engine"], "accelerator": accelerator})
            if row["objective"] == "mcp" and (trial != base or not base.tools):
                return None
        if optimize:
            from . import optimizer, runtime_options

            limit = optimizer.target(base, row["target_context"], find_fit=row["find_fit"])
            metrics = row["metrics"]
            observed = {k: metrics.get("observed_" + k) for k in ("kv_k", "kv_v", "flash_attention")}
            evidence = dict(metrics, prompt_tokens=metrics.get("context_prompt_tokens"))
            if (row["model_index"] != 1 or type(row["model_index"]) is not int
                    or row["extended"] is not True or type(row["context"]) is not int
                    or type(row["baseline"]) is not bool or type(row["validated"]) is not bool
                    or "quick_context" in metrics and not base.max_tokens <= metrics["quick_context"] < row["target_context"]
                    or not optimizer.valid_change(base, trial, tune_kv=metrics.get("tune_kv", False))
                    or not runtime_options.kv_confirmed(base, trial, observed) or trial.context > limit.context
                    or not row["find_fit"] and trial.context != limit.context
                    or row["validated"] and not calibrated(trial, evidence)):
                return None
    except (ProviderError, TypeError, KeyError, ValueError):
        return None
    if (_runtime(trial) != row["settings"] or trial.engine != current["engine"]
            or trial.accelerator != row["accelerator"] or trial.context != row["context"]):
        return None
    if row["base"] == _base(config, accelerator) or (trial == config and accelerator == trial.accelerator):
        return trial
    return None


def _path():
    return config_dir() / "local_benchmarks.json"


def load() -> list[dict]:
    try:
        with _path().open("rb") as handle:
            raw = handle.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return []
        rows = json.loads(raw)
        if not isinstance(rows, list):
            return []
        saved = []
        for row in rows[:_LIMIT]:
            if not isinstance(row, dict):
                continue
            digest = row.pop("id", None)
            if (digest == _digest(row) and row.get("objective") in _OBJECTIVES
                    and type(row.get("validated")) is bool and isinstance(row.get("metrics"), dict)
                    and row.keys() == (_FIELDS | _RUN_FIELDS if row["objective"] == "optimize" else _FIELDS)):
                saved.append(dict(row, id=digest))
        return saved
    except (OSError, ValueError, TypeError, RecursionError):
        return []


def save(rows: list[dict], row: dict) -> list[dict]:
    latest = [row, *(r for r in rows if r["key"] != row["key"])][:_LIMIT]
    _write_atomic(_path(), json.dumps(latest, allow_nan=False) + "\n")
    return latest
