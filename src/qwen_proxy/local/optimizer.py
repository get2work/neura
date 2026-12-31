"""Bounded offline tuning at one exact per-sequence context."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Iterator

from ..providers.errors import ProviderError
from . import context, runtime_options
from .config import Config

MAX_TRIALS = 6


def _strix_adapters(machine: dict) -> list[dict]:
    if (not isinstance(machine, dict) or machine.get("platform") != "Windows"
            or machine.get("arch") not in ("x86_64", "amd64", "AMD64") or machine.get("vulkan_available") is not True):
        return []
    cpu = machine.get("cpu")
    devices = machine.get("gpu_devices")
    if (not isinstance(cpu, str) or not re.search(r"\bRyzen\s+AI\s+Max\s*\+\s*395\b", cpu, re.I)
            or not isinstance(devices, list)):
        return []
    if any(not isinstance(gpu, dict) or not isinstance(gpu.get("runtimes"), list) for gpu in devices):
        return []
    return [gpu for gpu in devices if "vulkan" in gpu["runtimes"]]


def ambiguous_vulkan(machine: dict) -> bool:
    # llama.cpp can exclude the integrated GPU even when Vulkan lists it first.
    devices = _strix_adapters(machine)
    return len(devices) > 1 and any(gpu.get("unified") is True for gpu in devices)


def strix_halo(machine: dict) -> bool:
    devices = _strix_adapters(machine)
    if len(devices) != 1:
        return False
    gpu = devices[0]
    name = gpu.get("name")
    return (gpu.get("vendor") == "amd" and gpu.get("unified") is True and isinstance(name, str)
            and bool(re.search(r"\bRadeon(?:\(TM\))?\s+8060S\b", name, re.I)))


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


def valid_layer_total(config: Config, total: int | None) -> bool:
    # The attention layout excludes the output and optional NextN layer. Only the worker knows the total.
    layout = context.layout(config)
    return type(total) is int and layout is not None and total - len(layout.layers) in (1, 2)


def _strix_choices(config: Config, cores: int | None = None, *, large: bool = True,
                   gpu_layers_total: int | None = None) -> list[Config]:
    values = config.tuning
    layers = config.gpu_layers
    if (layers == -1 and valid_layer_total(config, gpu_layers_total)
            and not {"gpu_reserve_mb", "cpu_moe"}.intersection(values)):
        layers = gpu_layers_total

    # Keep a lower-workspace automatic placement in contention if full offload won't fit.
    trials = [config]
    menu = [(config.gpu_layers, 1024, 256, 0), (layers, 2048, 512, 0)]
    if large and config.context >= 4096:
        menu.append((layers, 4096, 1024, 0))
    if not {"threads", "threads_batch", "cpu_mask"}.intersection(values):
        menu.extend([(layers, 2048, 512, 8), (config.gpu_layers, 1024, 256, 16)])
    for placement, batch, micro, threads in menu:
        if cores is not None and threads > cores:
            continue
        tuning = {"flash_attention": "on", "kv_offload": "on", **values}
        if not {"batch", "ubatch"}.intersection(values):
            tuning.update(batch=min(config.context, batch), ubatch=256 if config.context < 1024 else micro)
        if threads:
            tuning.update(threads=threads // 2, threads_batch=threads)
        trial = replace(config, tuning=tuning, gpu_layers=placement)
        if trial not in trials:
            trials.append(trial)
    return trials


def _kv_choices(config: Config, tune_kv: bool) -> Iterator[Config]:
    if type(tune_kv) is not bool:
        raise ProviderError("local_benchmark", "Choose whether to compare KV precision.", 400)
    if not tune_kv:
        return
    if config.engine != "llama":
        raise ProviderError("local_benchmark", "KV precision comparison requires llama.cpp.", 400)
    if config.tuning.get("flash_attention") == "off":
        raise ProviderError("local_benchmark", "Choose On or Auto for flash attention to compare KV precision.", 400)
    for key, value in (("f16", "f16"), ("q8_0", "q8_0"), ("q8_0", "q4_0"), ("q4_0", "q4_0")):
        tuning = dict(config.tuning, kv_k=key, kv_v=value)
        if value != "f16":
            tuning["flash_attention"] = "on"
        yield replace(config, tuning=tuning)


def variants(config: Config, machine: dict, *, gpu_layers_total: int | None = None,
             tune_kv: bool = False) -> list[Config]:
    """The coordinator checks fresh memory budgets after unloading, before each launch."""
    selected = target(config, config.context)
    trials = [selected]
    trials.extend(t for t in _kv_choices(selected, tune_kv) if t != selected)
    cores = machine.get("physical_cores")
    cores = cores if type(cores) is int and cores > 0 else 0
    if selected.engine == "llama" and selected.accelerator == "vulkan" and strix_halo(machine):
        speed = machine.get("memory_speed_mts")
        normal = _strix_choices(selected, cores, large=type(speed) is int and 8000 <= speed <= 16000,
                                gpu_layers_total=gpu_layers_total)
    else:
        normal = _choices(selected, cores)
    for trial in normal:
        if trial not in trials:
            trials.append(trial)
        if len(trials) == MAX_TRIALS:
            break
    return trials


def valid_change(base: Config, trial: Config, *, tune_kv: bool = False) -> bool:
    """Both settings must already refer to the same resolved engine and accelerator."""
    try:
        selected = target(base, trial.context)
        # Validate types before equality: e.g. True compares equal to a thread count of 1.
        target(trial, trial.context)
        return trial in _kv_choices(selected, tune_kv) or trial in _choices(selected) or (
            selected.engine == "llama" and selected.accelerator == "vulkan"
            and trial in _strix_choices(selected, gpu_layers_total=trial.gpu_layers))
    except (ProviderError, TypeError, ValueError):
        return False
