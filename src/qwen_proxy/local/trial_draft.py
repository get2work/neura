"""Reconstruct requested settings from host measurements, never a recommendation or a launch."""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict

from ..providers.errors import ProviderError
from . import (compatibility, context, library, model_queue, optimizer, planning, profiles, quality,
               results, runtime_options, runtimes, service)
from .config import Config


def _check(ok) -> None:
    if not ok:
        raise ValueError


def _measurement(row: dict, trial: Config) -> None:
    objective, metrics = row["objective"], row["metrics"]
    optimize = objective == "optimize"
    _check(row["validated"] is True and objective != "mcp" and results._eligible(row)
           and type(row["extended"]) is bool and type(row["workload"]) is int
           and row["workload"] == (results._OPTIMIZATION if optimize else results._WORKLOAD)
           and type(row["at"]) is int and row["at"] > 0 and metrics.get("miss_tokens") is None)
    if not optimize:
        elapsed = metrics.get("total_ms")
        _check(type(elapsed) in (float, int) and 0 < elapsed < 1e15)
        if objective == "context":
            count = metrics.get("verified_context")
            _check(metrics.get("retained") is True and type(count) is int and 0 < count <= trial.context)
        else:
            _check(metrics.get("retained") is None and metrics.get("verified_context") is None)
        return
    limit = optimizer.target(trial, row["target_context"], find_fit=row["find_fit"])
    _check(row["reason"] == "" and re.fullmatch("[0-9a-f]{32}", row["run_id"])
           and type(row["model_index"]) is int and 1 <= row["model_index"] <= 4 and type(row["baseline"]) is bool
           and (trial.context == limit.context or row["find_fit"] and trial.context < limit.context)
           and ("quick_context" not in metrics or trial.max_tokens <= metrics["quick_context"] < row["target_context"])
           and results.score(row) is not None and set(metrics["quality_checks"]) == set(quality.CHECKS)
           and results.calibrated(trial, dict(metrics, prompt_tokens=metrics.get("context_prompt_tokens"))))


def _matches(trial: Config, other: Config) -> bool:
    return (other.mode == "managed" and other.preset == trial.preset and other.engine in ("auto", trial.engine)
            and other.model == trial.model and other.runtime_id == trial.runtime_id
            and (trial.engine != "llama" or other.llama_quant == trial.llama_quant)
            and other.revision in ("", trial.revision) and other.weights_id == trial.weights_id
            and other.model_file == trial.model_file and other.vision == trial.vision and other.projector == trial.projector)


def _installed(trial: Config, row: dict) -> Config:
    inventory = service._inventory()
    if trial.weights_id:
        item, = [entry for entry in inventory if entry.get("id") == trial.weights_id]
    else:
        item, = [entry for entry in inventory if entry.get("source") == "managed"
                 and entry.get("engine") == trial.engine and entry.get("repo") == row["repo"]
                 and entry.get("revision") == trial.revision and entry.get("quant") == row["quant"].upper()
                 and (not trial.model_file or entry["files"][0] == trial.model_file)
                 and bool(entry.get("projector")) == trial.vision
                 and (trial.projector == "auto" or entry["projector"] == trial.projector)]
    _check(re.fullmatch("[0-9a-f]{32}", item["id"]))
    installed = model_queue._selection(trial, item, remote=False)
    _check(installed.resolve(trial.engine) == row["repo"] and installed.revision == trial.revision
           and installed.weights_id == trial.weights_id)
    named = trial.updated({"alias": installed.alias})
    _check(not trial.weights_id or library.matches(named, item))
    return named


def _selection(trial: Config, current: Config, row: dict) -> Config:
    if trial.runtime_id:
        # Static fingerprints only: runtimes.resolve can execute a version probe.
        runtime, = [item for item in runtimes.discover({}) if item.get("id") == trial.runtime_id]
        _check(runtime["engine"] == trial.engine and runtime["source"] != "managed" and runtime["usable"] is True
               and (runtime["version"] == row["version"] or trial.engine == "llama" and runtime["version"] == ""))
    if trial.weights_id:
        return _installed(trial, row)
    if trial.preset != "custom" and trial.preset == compatibility.model_key(trial):
        return _installed(trial, row) if trial.model_file else trial
    # A preset supplies its own model ID, but its override must be saved or installed.
    saved = (Config().updated(settings) for settings in profiles.model_configs(current))
    aliases = {other.alias for other in saved if _matches(trial, other)}
    if not aliases:
        return _installed(trial, row)
    alias, = aliases
    if trial.model_file:
        _installed(trial, row)
    return trial.updated({"alias": alias})


def _settings(current: Config, displayed: dict) -> dict:
    row, = [r for r in results.load() if r["id"] == displayed["id"]]
    _check(results._digest({k: v for k, v in displayed.items() if k != "id"}) == row["id"]
           and row["key"] == results._digest({k: v for k, v in row.items()
                                              if k not in ("id", "key", "at", "metrics", "validated")})
           and service.valid_config_stamp(row["hardware"]) and service.valid_config_stamp(row["base"]))
    trial = Config().updated(row["settings"])
    engine = trial.engine
    _check(results._runtime(trial) == row["settings"] and trial.mode == "managed"
           and engine == row["engine"] != "auto" and trial.accelerator == row["accelerator"] != "auto"
           and planning._repository(trial, engine, compatibility.model_key(trial)) == (row["repo"], "")
           and (not trial.weights_id or trial.revision)
           and row["quant"] == (trial.llama_quant if engine == "llama" else "")
           and row["revision"] and trial.revision in ("", row["revision"])
           and type(row["context"]) is int and trial.context == row["context"]
           and trial.context <= (context.native(trial) or trial.context)
           and compatibility._version(engine, row["version"]))
    runtime_options.check(trial, engine, trial.accelerator)
    _measurement(row, trial)
    # Pin even a previously floating choice to the measured revision. Never inherit a different installation.
    trial = trial.updated(dict(revision=row["revision"], memory_override=False, download_timeout=current.download_timeout,
                               install_timeout=current.install_timeout, upgrade_timeout=current.upgrade_timeout))
    settings = asdict(_selection(trial, current, row))
    del settings["url"]
    return settings


async def load(local: service.LocalService, result_id: str, stamp: str) -> dict:
    def history():
        if (local._closed or local._controls.locked() or local._committing or local.state == "starting"
                or not local.benchmark or local.benchmark.busy):
            raise ProviderError("local_busy", "Wait for the local server and benchmark to finish changing.", 409)
        if results._digest(asdict(local.config)) != stamp:
            raise ProviderError("local_stale", "Local settings changed. Refresh and choose a result again.", 409)
        return local.benchmark._rows

    rows = history()
    try:
        displayed, = [row for row in rows if row["id"] == result_id]
        settings = await asyncio.to_thread(_settings, local.config, displayed)
        _check(history() is rows)
        return settings
    except (ProviderError, KeyError, ValueError, TypeError, IndexError, AttributeError, OSError, RecursionError):
        raise ProviderError("local_stale", "Cannot identify a complete trial and its model. Refresh the library "
                            "and choose a validated full result.", 409) from None
