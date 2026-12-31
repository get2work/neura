"""Translate checked local settings into engine switches and verify reported limits."""

from __future__ import annotations

from ..providers.errors import ProviderError
from . import compatibility, options
from .config import Config

# llama.cpp v1.2.0 common/arg.cpp (also b13810). No arbitrary CLI or environment overrides.
_LLAMA_VALUES = {
    "kv_k": "--cache-type-k", "kv_v": "--cache-type-v", "flash_attention": "--flash-attn",
    "threads": "--threads", "threads_batch": "--threads-batch", "batch": "--batch-size",
    "ubatch": "--ubatch-size", "cpu_moe": "--n-cpu-moe", "numa": "--numa",
    "reasoning_budget": "--reasoning-budget", "speculative": "--spec-type",
}
_LLAMA_SWITCHES = {"kv_offload": "kv-offload", "prompt_cache": "cache-prompt", "continuous_batching": "cont-batching"}


def _switch(name: str, value: str) -> str:
    return ("--" if value == "on" else "--no-") + name


def check(config: Config, engine: str, accelerator: str) -> None:
    options.check(config, engine, accelerator)
    if (config.accelerator not in ("auto", accelerator)
            or config.gpu_layers == 0 and accelerator not in ("auto", "cpu")
            or config.gpu_layers > 0 and accelerator == "cpu"):
        raise ProviderError("local_accelerator", "The selected accelerator conflicts with the requested placement.", 400)
    if engine != "llama" and config.gpu_layers != -1:
        raise ProviderError("invalid_settings", "GPU layer placement requires llama.cpp.", 400)
    # MLX-VLM 0.8.6 generate/ar.py rejects quantized batching for QSAKVCache.to_batch().
    if engine == "mlx" and "kv_bits" in config.tuning and compatibility.model_key(config).startswith("qwen4-"):
        raise ProviderError("invalid_settings", "MLX cannot quantize Qwen4's batched KV cache.", 400)


def arguments(config: Config, engine: str, accelerator: str) -> list[str]:
    check(config, engine, accelerator)
    tuning = config.tuning
    slots = str(config.concurrency)
    context = str(config.context)
    if engine == "llama":
        # The pool is total; the slot cap also prevents 256-token padding changing the requested limit.
        args = ["--parallel", slots, "--ctx-size", str(config.context * config.concurrency),
                "--no-kv-unified", "--kv-unified-per-slot", context, "--no-context-shift",
                "--n-predict", str(config.max_tokens)]
        for key, flag in _LLAMA_VALUES.items():
            if key in tuning:
                args.extend([flag, str(tuning[key])])
        for key, name in _LLAMA_SWITCHES.items():
            if key in tuning:
                args.append(_switch(name, tuning[key]))
        if "cpu_mask" in tuning:
            # Explicit --threads-batch stops llama.cpp inheriting the generation mask.
            mask = hex(tuning["cpu_mask"])
            args.extend(["--cpu-mask", mask, "--cpu-mask-batch", mask])
        if "mmap" in tuning or "mlock" in tuning:
            modes = [key for key in ("mmap", "mlock") if tuning.get(key) == "on"]
            mode = "+".join(modes) or ("none" if "mmap" in tuning else "auto")
            args.extend(["--load-mode", mode])
        if "gpu_reserve_mb" in tuning:
            args.extend(["--fit", "on", "--fit-target", str(tuning["gpu_reserve_mb"])])
        return args
    if engine == "mlx":
        # MLX-VLM 0.8.6 server/generation.py checks prompt + max_tokens against this limit
        # before admission. Its continuous BatchGenerator does not receive a rotating KV limit.
        args = ["--max-kv-size", context, "--max-num-seqs", slots, "--max-tokens", str(config.max_tokens)]
        if "kv_bits" in tuning:
            args.extend(["--kv-bits", str(tuning["kv_bits"]), "--kv-quant-scheme", "uniform"])
        return args
    # vLLM 0.35 engine/arg_utils.py uses BooleanOptionalAction for prefix caching.
    args = ["--max-model-len", context, "--max-num-seqs", slots]
    if "prefix_cache" in tuning:
        args.append(_switch("enable-prefix-caching", tuning["prefix_cache"]))
    if "gpu_memory_percent" in tuning:
        args.extend(["--gpu-memory-utilization", str(tuning["gpu_memory_percent"] / 100)])
    if "kv_dtype" in tuning:
        args.extend(["--kv-cache-dtype", tuning["kv_dtype"]])
    return args


def environment(config: Config, engine: str) -> dict[str, str]:
    if engine == "llama" and config.tuning.get("cuda_graphs") == "off":
        # ggml-cuda/graph.cuh tests presence, not the value.
        return {"GGML_CUDA_DISABLE_GRAPHS": "1"}
    if engine == "mlx":
        # mlx_vlm/apc.py defaults to disk persistence when APC is enabled.
        return {"APC_ENABLED": "1" if config.tuning.get("prefix_cache") == "on" else "0", "APC_DISK_ENABLED": "0"}
    return {}


def requested(config: Config, engine: str, accelerator: str) -> dict:
    """Only scalar settings from the validated allowlist, never the command or model path."""
    values = dict(config.tuning, context=config.context, concurrency=config.concurrency, accelerator=accelerator)
    if engine == "llama":
        values.update(gpu_layers=0 if accelerator == "cpu" else config.gpu_layers, context_shift="off")
    if engine == "mlx":
        values.setdefault("prefix_cache", "off")
    if engine != "vllm":
        values["max_tokens"] = config.max_tokens
    return values


def kv_confirmed(base: Config, trial: Config, effective: dict | None) -> bool:
    """A new precision needs positive evidence, not just an absence of contradictions."""
    keys = ("kv_k", "kv_v")
    if all(trial.tuning.get(k) == base.tuning.get(k) for k in keys):
        return True
    if trial.engine != "llama" or not isinstance(effective, dict):
        return False
    if any(type(effective.get(k)) is not str or effective[k] != trial.tuning.get(k) for k in keys):
        return False
    return (trial.tuning["kv_v"] == "f16"
            or trial.tuning.get("flash_attention") == effective.get("flash_attention") == "on")


def _limit(value, expected: int) -> int:
    if type(value) is not int or value != expected:
        raise ProviderError("local_validation", "The engine did not confirm the requested context or slot count.", 503)
    return value


def llama_limits(config: Config, entry: dict, props: dict) -> dict:
    if "model_alias" in props and props["model_alias"] != entry["id"]:
        raise ProviderError("local_validation", "The context report belongs to a different model.", 503)
    settings = props.get("default_generation_settings", {})
    context = _limit(settings.get("n_ctx"), config.context)
    slots = _limit(props.get("total_slots"), config.concurrency)
    meta = entry.get("meta", {})
    if "n_ctx" in meta:
        _limit(meta["n_ctx"], context)
    if "n_ctx_train" in meta and (type(meta["n_ctx_train"]) is not int or meta["n_ctx_train"] < context):
        raise ProviderError("local_validation", "The context exceeds the loaded model's native limit.", 503)
    return {"context": context, "concurrency": slots}


def mlx_limits(config: Config, health: dict) -> dict:
    if health.get("continuous_batching_enabled") is not True:
        raise ProviderError("local_validation", "MLX did not confirm continuous batching with a context guard.", 503)
    context = _limit(health.get("effective_context_limit"), config.context)
    _limit(health.get("configured_context_limit"), context)
    native = health.get("loaded_context_size")
    if native is not None and (type(native) is not int or native < context):
        raise ProviderError("local_validation", "The context exceeds the loaded model's native limit.", 503)
    limits = {"context": context, "continuous_batching": "on"}
    if type(health.get("apc_enabled")) is bool:
        limits["prefix_cache"] = "on" if health["apc_enabled"] else "off"
    if ("prefix_cache" in config.tuning or "prefix_cache" in limits) and (
        config.tuning.get("prefix_cache", "off") != limits.get("prefix_cache")
    ):
        raise ProviderError("local_validation", "MLX did not confirm the requested prefix cache setting.", 503)
    return limits


def vllm_limits(config: Config, entry: dict) -> dict:
    return {"context": _limit(entry.get("max_model_len"), config.context)}
