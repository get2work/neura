"""Validate historical measurements against a newly planned trial, never restore a saved recommendation."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

from . import optimizer, quality, results, runtime_options
from .config import Config

if TYPE_CHECKING:
    from .benchmark import _Optimization


_OPTIONAL = {"prompt_tps", "cache_hit_rate", "context_prompt_tps", "context_generation_tps", "mean_power_w",
             "tokens_per_watt", "peak_ram_gb", "peak_vram_gb", "peak_gpu_shared_gb", "peak_swap_gb",
             "peak_temperature_c", "peak_power_w", "peak_cpu_percent", "peak_gpu_percent", "weights_gb"}
_LOAD = {"context_cpu_avg_percent", "context_cpu_samples", "context_gpu_avg_percent", "context_gpu_samples"}
_KV = ("kv_k", "kv_v", "flash_attention")
_FLAGS = {"resume_scope", "quick_context", "screening", "tune_kv", "reused_at"}
_FIELDS = {"startup_mode", "startup_ms", "parallel", "retained", "context_prompt_tokens", "verified_context",
           "context_ttft_ms", "context_input_tps", "observed_gpu_layers", "observed_gpu_layers_total", "weight_bits",
           "generation_tps", "throughput_tps", "ttft_ms", "total_ms", "prompt_tokens", "completion_tokens",
           "quality_checks", "quality_passed", "quality_total", "quality_version", "repetitions", "context_priority"}


def source(run: _Optimization) -> list[dict]:
    # The newest matching run owns the whole resume. Never fill its holes with older successes.
    rows = results.load()
    for row in rows:
        if (row["objective"] != "optimize" or row["target_context"] != run.target or row["find_fit"] is not run.find_fit
                or row["base"] != results._base(run.original, run.base.accelerator)
                or not isinstance(row["run_id"], str) or not re.fullmatch("[0-9a-f]{32}", row["run_id"])
                or any(row[k] != run.bench._current[k] for k in ("hardware", "version", "engine"))):
            continue
        metrics = row["metrics"]
        if metrics.get("resume_scope") == run.scope:
            return [r for r in rows if r.get("run_id") == row["run_id"] and r["metrics"].get("resume_scope") == run.scope]
        # Before scope stamps, only the original model's full baseline was unambiguous.
        if (not (_FLAGS | _LOAD | {"peak_gpu_shared_gb"}).intersection(metrics)
                and row["baseline"] is True and row["model_index"] == 1):
            return [row]
    return []


def _number(value) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e15


def _evidence(base: Config, trial: Config, row: dict, prioritize: bool, screening: bool) -> bool:
    metrics = row["metrics"]
    observed = {k: metrics["observed_" + k] for k in _KV if "observed_" + k in metrics}
    for device in ("cpu", "gpu"):
        avg, count = f"context_{device}_avg_percent", f"context_{device}_samples"
        if avg in metrics or count in metrics:
            if (not _number(metrics.get(avg)) or metrics[avg] > 100
                    or type(metrics.get(count)) is not int or not 1 <= metrics[count] <= trial.timeout):
                return False
    if (metrics.keys() - _FIELDS - _FLAGS - _OPTIONAL - _LOAD - {"observed_" + k for k in _KV}
            or any(type(v) is not str or trial.tuning.get(k) != v for k, v in observed.items())
            or not runtime_options.kv_confirmed(base, trial, observed)
            or not results.calibrated(trial, dict(metrics, prompt_tokens=metrics.get("context_prompt_tokens")))
            or results.score(row, screening=screening) is None or set(metrics["quality_checks"]) != set(quality.CHECKS)
            or metrics.get("startup_mode") != "cached" or not _number(metrics.get("startup_ms"))
            or any(not _number(metrics[k]) for k in _OPTIONAL if metrics.get(k) is not None)
            or any(not _number(metrics.get(k)) or not metrics[k] for k in ("throughput_tps", "total_ms"))
            or not _number(metrics.get("ttft_ms")) or metrics["ttft_ms"] > metrics["total_ms"]
            or (metrics.get("cache_hit_rate") or 0) > 1 or (metrics.get("peak_temperature_c") or 0) >= 95):
        return False
    prompt, completion = metrics.get("prompt_tokens"), metrics.get("completion_tokens")
    if (type(completion) is not int or not 2 <= completion <= min(trial.max_tokens, 128)
            or type(prompt) is not int or not 1 <= prompt <= trial.context - completion
            or metrics.get("weight_bits") is not None and type(metrics["weight_bits"]) is not int):
        return False
    ttft = metrics.get("context_ttft_ms")
    rate = metrics.get("context_input_tps")
    if (ttft is not None and (not _number(ttft) or not ttft) or rate is not None and not _number(rate)
            or rate != (1000 * metrics["verified_context"] / ttft if ttft else None)
            or metrics.get("context_priority") is not (prioritize and bool(rate))):
        return False
    layers, total = metrics.get("observed_gpu_layers"), metrics.get("observed_gpu_layers_total")
    if layers is not None and (type(layers) is not int or layers < 0 or trial.gpu_layers >= 0 and layers != trial.gpu_layers):
        return False
    if total is not None and (trial.accelerator != "vulkan" or not optimizer.valid_layer_total(trial, total)
                              or not layers or layers > total):
        return False
    if (trial.accelerator == "vulkan" and base.gpu_layers != trial.gpu_layers
            and optimizer.valid_layer_total(trial, trial.gpu_layers)):
        return layers == total == trial.gpu_layers
    return True


def match(run: _Optimization, trial: Config, *, baseline: bool, screening: bool, prioritize: bool) -> dict | None:
    for row in run.previous:
        metrics = row["metrics"]
        if (row["model_index"] != run.index or row["context"] != trial.context or row["baseline"] is not baseline
                or row["validated"] is not True or row["settings"] != results._runtime(trial)):
            continue
        stamp = metrics.get("reused_at", row["at"])
        if type(stamp) is not int or type(row["at"]) is not int or not 0 < stamp <= row["at"] <= time.time():
            continue
        if "resume_scope" in metrics:
            if (metrics.get("screening", False) is not screening or metrics.get("tune_kv", False) is not run.tune_kv
                    or metrics.get("quick_context") != run.quick_context
                    or "quick_context" in metrics and type(metrics["quick_context"]) is not int):
                continue
        elif screening:
            continue
        metadata = dict(run_id=row["run_id"], model_index=run.index, baseline=baseline, reason="",
                        target_context=run.target, find_fit=run.find_fit)
        # Recreate both digests, including typed settings, workload, active base and comparison identity.
        expected = results.record(run.identity, run.original, run.base.accelerator, trial, "optimize", True,
                                  metrics, True, optimization=metadata)
        expected.pop("id")
        expected["at"] = row["at"]
        if (row["id"] == results._digest(expected) and row["key"] == expected["key"]
                and _evidence(run.base, trial, row, prioritize, screening)):
            return dict(metrics, reused_at=stamp)
    return None


def fitted(run: _Optimization, target: Config, safe: int | None, strix: bool) -> Config | None:
    if not safe:
        return None
    for row in run.previous:
        size = row["context"]
        if (row["model_index"] == run.index and row["baseline"] is True and not row["metrics"].get("screening")
                and type(size) is int and max(512, target.max_tokens) <= size <= min(safe, target.context)):
            trial = target.updated({"context": size})
            if match(run, trial, baseline=True, screening=False, prioritize=strix and size >= 32768):
                return trial
    return None
