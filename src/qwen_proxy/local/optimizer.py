"""Bounded offline tuning at one exact per-sequence context."""

from __future__ import annotations

from dataclasses import replace
from typing import Iterator

from ..providers.errors import ProviderError
from . import context, runtime_options
from .config import Config

MAX_TRIALS = 6


def target(config: Config, tokens: int, *, find_fit: bool = False) -> Config:
    if type(find_fit) is not bool:
        raise ProviderError("local_benchmark", "Choose whether to search for a smaller fit.", 400)
    if type(tokens) is not int or not 512 <= tokens <= 1048576:
        raise ProviderError("local_benchmark", "Choose an integer context from 512 to 1048576 tokens.", 400)
    if config.mode != "managed" or config.engine == "auto" or config.accelerator == "auto":
        raise ProviderError("local_benchmark", "Optimization requires a resolved managed engine and accelerator.", 400)
    if config.memory_override:
        raise ProviderError("local_benchmark", "Disable memory override before optimizing.", 400)
    if config.engine != "llama" and config.quant:
        raise ProviderError("local_benchmark", "The selected GGUF quantization requires llama.cpp.", 400)
    selected = config.updated({"context": tokens})
    native = context.native(selected)
    if native is not None and tokens > native:
        if not find_fit:
            raise ProviderError("local_benchmark", f"Context exceeds the model's native limit of {native} tokens.", 400)
        selected = selected.updated({"context": native})
    runtime_options.check(selected, selected.engine, selected.accelerator)
    return selected


def _choices(config: Config, cores: int | None = None) -> Iterator[Config]:
    # Only fill unset controls. The same finite menu checks saved results without probing the host.
    values = config.tuning
    yield config
    if config.engine == "mlx":
        # Managed MLX explicitly disables APC by default.
        if "prefix_cache" not in values and "kv_bits" not in values:
            yield replace(config, tuning=dict(values, prefix_cache="on"))
        return
    if config.engine == "vllm":
        # vLLM enables prefix caching by default. Don't retest that default by itself.
        if "prefix_cache" not in values:
            yield replace(config, tuning=dict(values, prefix_cache="off"))
        if "gpu_memory_percent" not in values:
            caches = (values["prefix_cache"],) if "prefix_cache" in values else ("on", "off")
            for percent in (85, 80):
                for cache in caches:
                    yield replace(config, tuning=dict(values, gpu_memory_percent=percent, prefix_cache=cache))
        return

    flash = "flash_attention" not in values
    if not {"batch", "ubatch"}.intersection(values):
        for batch, micro in ((512, 128), (1024, 256)):
            tuning = dict(values, batch=min(config.context, batch), ubatch=micro)
            if flash:
                tuning["flash_attention"] = "on"
            yield replace(config, tuning=tuning)
    if flash and values.get("kv_v", "f16") == "f16":
        yield replace(config, tuning=dict(values, flash_attention="off"))

    if not {"threads", "threads_batch", "cpu_mask"}.intersection(values):
        # Prefill can use more cores than bandwidth-bound decoding. Try one pair per host.
        for count in (32, 16, 8, 4, 2):
            if cores is None or count <= cores:
                yield replace(config, tuning=dict(values, threads=count // 2, threads_batch=count))
                if cores is not None:
                    break
    if (config.accelerator != "cpu" and config.gpu_layers == -1
            and not {"gpu_reserve_mb", "cpu_moe"}.intersection(values)):
        layout = context.layout(config)
        if layout:
            yield replace(config, gpu_layers=max(1, len(layout.layers) // 2))


def variants(config: Config, machine: dict) -> list[Config]:
    """The coordinator checks fresh memory budgets after unloading, before each launch."""
    selected = target(config, config.context)
    cores = machine.get("physical_cores")
    return list(_choices(selected, cores if type(cores) is int else 0))[:MAX_TRIALS]


def valid_change(base: Config, trial: Config) -> bool:
    """Both settings must already refer to the same resolved engine and accelerator."""
    try:
        selected = target(base, trial.context)
        # Validate types before equality: e.g. True compares equal to a thread count of 1.
        target(trial, trial.context)
        return trial in _choices(selected)
    except (ProviderError, TypeError, ValueError):
        return False
