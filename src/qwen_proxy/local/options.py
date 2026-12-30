"""Managed tuning allowlists. An absent option leaves the runtime's default alone."""

from __future__ import annotations

import sys
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from ..providers.errors import ProviderError

if TYPE_CHECKING:
    from .config import Config


def _integer(label: str, low: int, high: int, help_text: str, *choices: str) -> dict:
    return {"label": label, "type": "int", "min": low, "max": high, "choices": list(choices), "help": help_text}


def _select(label: str, help_text: str, *choices: str) -> dict:
    return {"label": label, "type": "select", "min": None, "max": None,
            "choices": list(choices or ("on", "off")), "help": help_text}


_PREFIX = _select("Prefix cache", "Reuse shared prompt prefixes across requests. Uses additional memory.")
_LLAMA = {
    "kv_k": _select("Key cache", "Lower precision saves memory but can reduce quality.", "f16", "q8_0", "q4_0"),
    "kv_v": _select("Value cache", "Quantized values require flash attention.", "f16", "q8_0", "q4_0"),
    "flash_attention": _select("Flash attention", "Use optimized attention kernels where supported."),
    "kv_offload": _select("GPU KV cache", "Turn off to save GPU memory at the cost of speed."),
    "threads": _integer("Generation threads", 1, 512, "CPU threads used when generating tokens."),
    "threads_batch": _integer("Prompt threads", 1, 512, "CPU threads used to process a prompt."),
    "cpu_mask": _integer("CPU affinity mask", 1, 4294967295, "Decimal bit mask; 1 selects CPU 0, 3 selects CPUs 0 and 1."),
    "batch": _integer("Logical batch", 1, 1048576, "Maximum tokens processed per batch."),
    "ubatch": _integer("Physical batch", 1, 1048576, "Tokens per microbatch. Smaller batches need less working memory."),
    "cpu_moe": _integer("Expert layers on CPU", 0, 999, "Keep experts in the first N MoE layers in system memory."),
    "mmap": _select("Memory map", "Map the model file instead of copying weights into memory."),
    "mlock": _select("Lock weights", "Ask the OS to keep weights resident. Requires permission and enough RAM."),
    "prompt_cache": _select("Prompt cache", "Reuse matching parts of earlier prompts."),
    "continuous_batching": _select("Continuous batching", "Batch concurrent requests together as they arrive."),
    "cuda_graphs": _select("CUDA graphs", "Disable graph capture if it causes CUDA compatibility issues.", "off"),
    "numa": _select("NUMA", "Distribute work across nodes or isolate it on the starting node.", "distribute", "isolate"),
    "gpu_reserve_mb": _integer("GPU reserve (MiB)", 0, 1048576, "Target free memory for automatic layer placement, not a hard limit."),
    "reasoning_budget": _integer("Reasoning budget", 0, 1048576, "Thinking token budget for compatible reasoning templates."),
    "speculative": _select("Speculative decoding", "Predict repeated text from the prompt without a draft model.", "ngram-simple"),
}
_OPTIONS = {
    "llama": _LLAMA,
    "vllm": {
        "prefix_cache": _PREFIX,
        "gpu_memory_percent": _integer("GPU memory (%)", 1, 100, "Share of GPU memory for this engine, including its cache."),
        "kv_dtype": _select("KV cache format", "FP8 requires compatible hardware and can affect quality.", "auto", "fp8"),
    },
    "mlx": {
        "prefix_cache": _PREFIX,
        "kv_bits": _integer("KV cache bits", 4, 8, "Lower precision saves memory. Disable prefix caching first.", "4", "8"),
    },
}
_BACKENDS = {"llama": ("cuda", "vulkan", "rocm", "metal", "cpu"), "vllm": ("cuda",), "mlx": ("metal",)}


def schema(engine: str, accelerator: str, model: str) -> dict[str, dict[str, Any]]:
    if engine not in _OPTIONS or accelerator not in ("auto", *_BACKENDS[engine]):
        return {}
    result = deepcopy(_OPTIONS[engine])
    if engine == "mlx" and model.startswith("qwen4-"):
        # MLX-VLM's QSAKVCache.to_batch cannot batch quantized caches.
        del result["kv_bits"]
    if engine == "llama":
        if accelerator != "cuda":
            del result["cuda_graphs"]
        if sys.platform != "linux":
            del result["numa"]
        if accelerator in ("cpu", "auto"):
            del result["kv_offload"], result["gpu_reserve_mb"]
        if accelerator in ("cpu", "auto") or model not in ("qwen4-35b-a3b", "qwen4-35b-uncensored",
                                                          "nemochonk-nano-95b", "custom"):
            del result["cpu_moe"]
    return result


def _invalid(message: str) -> ProviderError:
    return ProviderError("invalid_settings", message, 400)


def validate(config: Config) -> None:
    """Check shape and scope even when Auto has not yet picked a backend."""
    values = config.tuning
    if not isinstance(values, dict):
        raise _invalid("Local tuning must be an object.")
    if not values:
        return
    if config.mode == "external":
        raise _invalid("Clear managed tuning before using an external server.")
    settings = next((fields for engine, fields in _OPTIONS.items()
                     if config.engine in ("auto", engine) and values.keys() <= fields.keys()), None)
    if settings is None:
        raise _invalid("Choose tuning settings supported by a single selected engine.")
    for key, value in values.items():
        field = settings[key]
        if field["type"] == "int":
            if type(value) is not int or not field["min"] <= value <= field["max"]:
                raise _invalid(f"{key} must be an integer from {field['min']} to {field['max']}.")
        elif type(value) is not str:
            raise _invalid(f"Choose a supported value for {key}.")
        if field["choices"] and str(value) not in field["choices"]:
            raise _invalid(f"Choose a supported value for {key}.")
    if "batch" in values and "ubatch" in values and values["ubatch"] > values["batch"]:
        raise _invalid("Physical batch cannot exceed logical batch.")
    if values.get("kv_v", "f16") != "f16" and values.get("flash_attention") == "off":
        raise _invalid("Quantized value cache requires flash attention.")
    if "kv_bits" in values and values.get("prefix_cache") == "on":
        raise _invalid("Disable prefix caching before quantizing the MLX cache.")
    if "gpu_reserve_mb" in values and config.gpu_layers != -1:
        raise _invalid("GPU reserve requires automatic layer placement.")


def check(config: Config, engine: str, accelerator: str) -> None:
    """Check the actual candidate, including automatic and fallback selections."""
    from .compatibility import model_key

    validate(config)
    fields = schema(engine, accelerator, model_key(config))
    if not fields or config.engine not in ("auto", engine):
        raise _invalid("Choose a compatible engine and accelerator.")
    if engine != "llama" and (config.model_file or config.projector != "auto"):
        raise _invalid("GGUF files and vision projectors require llama.cpp.")
    if engine == "mlx" and "kv_bits" in config.tuning and "kv_bits" not in fields:
        raise _invalid("MLX cannot quantize Qwen4's batched KV cache.")
    if config.tuning.keys() - fields.keys():
        raise _invalid("Some tuning settings are unavailable for this engine, accelerator or model.")
    if "gpu_reserve_mb" in config.tuning and config.tuning.get("cpu_moe"):
        raise _invalid("Automatic GPU reserve cannot override CPU expert placement.")
