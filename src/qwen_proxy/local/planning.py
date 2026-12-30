"""Offline managed-engine recommendations. A plan never changes the user's settings."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from typing import Any

from ..providers.errors import ProviderError
from . import context, optimizer, options, results
from .compatibility import meets, minimum, model_key
from .config import Config

# GiB, like hardware.detect. Rounded from Hub tree/main shard sizes and
# safetensors.totalFileSize (Dec 2026). Qwen4 has a large separate embedding
# table: scaling by quant bits or by the advertised parameter count misses it.
_GGUF = {
    "muse-glimmer-1.5-30b": {
        "UD-IQ2_XXS": 10.00, "UD-IQ2_XS": 10.72, "UD-IQ2_M": 11.41, "UD-Q2_K_XL": 11.59,
        "UD-IQ3_XXS": 12.22, "UD-IQ3_M": 12.44, "UD-Q3_K_XL": 13.15, "UD-IQ4_XS": 14.60,
        "UD-Q4_K_XL": 14.61, "UD-Q5_K_M": 17.88, "UD-Q5_K_L": 18.41, "UD-Q5_K_XL": 20.28,
        "UD-Q6_K_XL": 24.44, "Q8_0": 27.58, "NVFP4": 15.24, "BF16": 51.90,
    },
    "qwen4-35b-a3b": {
        "UD-IQ1_S": 20.39, "UD-IQ1_M": 21.41, "UD-IQ2_XXS": 22.28, "UD-IQ2_XS": 22.84,
        "UD-IQ2_S": 23.79, "UD-IQ2_M": 24.79, "UD-Q2_K_XL": 25.78, "UD-IQ3_XXS": 26.84,
        "UD-IQ3_S": 27.83, "UD-Q3_K_XL": 28.76, "UD-IQ4_XS": 29.84, "UD-IQ4_NL": 30.83,
        "UD-Q4_K_S": 31.83, "UD-Q4_K_M": 32.77, "UD-Q4_K_XL": 34.10, "UD-Q5_K_S": 38.43,
        "UD-Q5_K_M": 39.47, "UD-Q5_K_XL": 40.24, "UD-Q6_K": 47.45, "UD-Q6_K_XL": 48.63,
        "Q8_0": 55.88, "UD-Q8_K_XL": 59.06, "BF16": 105.06,
    },
    "qwen4-35b-uncensored": {
        "AD-IQ2_XXS": 21.55, "AD-IQ2_XS": 22.57, "AD-IQ3_S": 28.95, "AD-IQ4_XS": 33.00,
        "AD-Q4_K_M": 35.92, "AD-Q5_K_M": 40.66, "AD-Q6_K": 50.43, "Q8_0": 55.88,
    },
    "nemochonk-nano-95b": {
        "UD-IQ2_XXS": 24.92, "UD-Q2_K_XL": 35.69, "UD-IQ3_XXS": 38.56,
        "UD-Q3_K_XL": 46.48, "UD-Q4_K_XL": 49.71, "UD-Q8_K_XL": 54.04,
    },
}
_MLX = {"muse-glimmer-1.5-30b": 18.17, "qwen4-35b-a3b": 29.95, "nemochonk-nano-95b": 54.42}
_VLLM = {"muse-glimmer-1.5-30b": 55.46, "qwen4-35b-a3b": 105.84, "nemochonk-nano-95b": 58.98}
_PROJECTOR = {
    "muse-glimmer-1.5-30b": {"BF16": 3.59, "Q4_K_M": 1.55, "Q8_0": 1.92},
    "qwen4-35b-a3b": {"BF16": 0.84, "F16": 0.84, "F32": 1.67},
    "qwen4-35b-uncensored": {"BF16": 0.84, "F16": 0.84},
    "nemochonk-nano-95b": {"BF16": 3.15, "F16": 3.12},
}
_FORMAT = {"llama": "GGUF", "mlx": "MLX", "vllm": "safetensors"}
_OPTIONS = (("mlx", "metal"), ("llama", "metal"), ("vllm", "cuda"), ("llama", "cuda"),
            ("llama", "rocm"), ("llama", "vulkan"), ("llama", "cpu"))


def _device(hw: dict, accelerator: str) -> dict:
    # The server has no device picker. Budget only the first device on this backend.
    return next((d for d in hw.get("gpu_devices", []) if accelerator in d.get("runtimes", [])), hw)


def _platform(hw: dict, engine: str, accelerator: str, reuse: bool) -> tuple[str, str]:
    system, arch = hw.get("platform"), hw.get("arch")
    apple = system == "Darwin" and arch == "arm64"
    x64 = system in ("Windows", "Linux") and arch in ("x86_64", "amd64", "AMD64")
    if engine == "mlx" and not apple:
        return "local_architecture", "Managed MLX-VLM requires Apple Silicon macOS."
    if engine == "vllm" and not (x64 and system == "Linux"):
        return "local_architecture", "Managed vLLM requires Linux x64."
    if not (apple or x64):
        return "local_architecture", "No managed build for this operating system and architecture."
    if accelerator == "cpu":
        if not reuse and "available" in hw and engine not in hw["available"]:
            return "local_build", "No managed CPU build detected."
        return "", ""
    if (accelerator == "metal") != apple or accelerator == "rocm" and system != "Linux":
        return "local_accelerator", f"No managed {accelerator.upper()} backend on this platform."
    device = _device(hw, accelerator)
    vendor = device.get("vendor", hw.get("gpu_vendor", "unknown"))
    expected = {"cuda": "nvidia", "rocm": "amd", "metal": "apple"}.get(accelerator)
    if not hw.get(accelerator + "_available") or expected and vendor not in (expected, "unknown"):
        return "local_accelerator", f"No usable {accelerator.upper()} runtime detected for this GPU."
    compute = device.get("compute_capability", hw.get("cuda_compute_capability"))
    if engine == "vllm" and compute is not None and compute < 7.5:
        return "local_architecture", "Managed vLLM needs CUDA compute capability 7.5 or newer."
    if not reuse and "available" in hw and engine not in hw["available"]:
        return "local_build", "No managed build detected for this runtime."
    return "", ""


def _repository(config: Config, engine: str, model: str) -> tuple[str, str]:
    try:
        repo = config._repository(engine)
    except ProviderError as exc:
        return "", exc.message
    if engine != "llama" and config.quant:
        return repo, "The selected GGUF quantization requires llama.cpp."
    if engine == "vllm" and model == "nemochonk-nano-95b":
        return repo, "The NemoChonk preview calls for a vLLM fork and Mistral loader, not managed safetensors."
    if model == "custom" and engine == "llama" and "safetensors" in re.split(r"[./_-]", repo.lower()):
        return repo, "llama.cpp needs a GGUF repository, not safetensors."
    return repo, ""


def _capacity(total: float | None, free: float | None, reserve: float) -> float | None:
    # Available memory already excludes most OS usage. Do not subtract it twice.
    limits = []
    if total is not None:
        limits.append(max(0.0, total - reserve))
    if free is not None:
        limits.append(max(0.0, free * 0.95))
    return round(min(limits), 2) if limits else None


def selected_runtime(config: Config, hw: dict) -> dict | None:
    if not config.runtime_id:
        return None
    return next((row for row in hw.get("runtimes", []) if row.get("id") == config.runtime_id
                 and row.get("engine") == config.engine and row.get("source") != "managed"), None)


def selected_weights(config: Config, hw: dict) -> dict | None:
    if not config.weights_id:
        return None
    from . import library

    return next((row for row in hw.get("library", []) if row.get("id") == config.weights_id
                 and type(row.get("bytes")) is int and row["bytes"] > 0 and library.matches(config, row)), None)


@dataclass(frozen=True)
class _Budget:
    ram: float | None
    vram: float | None
    reserve: float
    shared: bool
    disk: float | None
    single: float | None
    local_size: float | None

    @classmethod
    def for_backend(cls, hw: dict, accelerator: str, config: Config) -> _Budget:
        total = hw.get("ram_gb")
        reserve = round(max(4.0, min(12.0, (total or 0) / 8)), 2)
        ram = _capacity(total, hw.get("ram_available_gb"), reserve)
        gpu = _device(hw, accelerator)
        disk = hw.get("disk_free_gb")
        local = selected_weights(config, hw)
        size_gb = local["bytes"] / 2**30 if local else None
        if accelerator == "cpu":
            return cls(ram, None, reserve, False, disk, None, size_gb)
        shared = accelerator == "metal" or bool(gpu.get("unified", hw.get("unified")))
        size, free = gpu.get("vram_gb"), gpu.get("vram_available_gb")
        margin = config.tuning.get("gpu_reserve_mb", 0) / 1024
        # A Vulkan heap limit does not constrain CUDA on the same card.
        device = gpu.get("runtime_limits", {}).get(accelerator)
        if device is None:
            device = {**hw, **gpu} if not hw.get("gpu_devices") or gpu is hw["gpu_devices"][0] else gpu
        limits = [_capacity(size, free, max(1.0, (size or 0) * 0.10)),
                  device.get("gpu_budget_gb"), device.get("gpu_addressable_gb")]
        if size is not None and "gpu_memory_percent" in config.tuning:
            limits.append(size * config.tuning["gpu_memory_percent"] / 100)
        if shared:
            limits.append(ram)
        if accelerator == "metal":
            limits.append(device.get("metal_working_set_gb"))
        vram = min((n for n in limits if n is not None), default=None)
        if vram is not None and margin:
            vram = max(0.0, vram - margin)
        return cls(ram, vram, reserve, shared, disk, device.get("max_allocation_gb"), size_gb)

    def available(self, engine: str, accelerator: str) -> float | None:
        if engine != "llama":
            return self.vram
        if accelerator == "cpu" or self.shared:
            return self.ram
        if self.ram is not None and self.vram is not None:
            return round(self.ram + self.vram, 2)
        return None


def _projector(config: Config, engine: str, model: str) -> float | None:
    if not config.vision or engine != "llama":
        return 0.0
    precision = config.projector.upper()
    return _PROJECTOR.get(model, {}).get("BF16" if precision == "AUTO" else precision)


def _placement(config: Config, engine: str, accelerator: str, budget: _Budget, layout: context.Layout,
               cache: context.Cache, weights: float, buffers: float, vision: float) -> tuple[dict, str]:
    layers = len(layout.layers)
    total = weights + buffers + vision + cache.size(layout.layers) / 2**30
    gpu = 0.0
    count = 0
    error = ""
    if accelerator != "cpu":
        # llama.cpp places the last N blocks on the GPU. Only routed experts
        # in the first cpu_moe blocks move back, not the entire FFN or its KV.
        fixed = engine != "llama" or config.gpu_layers > 0
        count = min(layers, config.gpu_layers) if config.gpu_layers > 0 and engine == "llama" else layers
        cpu_moe = config.tuning.get("cpu_moe", 0)
        offload = config.tuning.get("kv_offload") != "off" or engine != "llama"
        # Estimated routed fraction of all parameters incl. embeddings (not active fraction).
        routed = {256: 0.57, 512: 0.94}.get(layout.experts, 0)
        # A stacked projection per MoE block: gate/up/down on Qwen, up/down on Nemo.
        projections = 3 if layout.experts == 256 else 2
        projection = weights * routed / max(1, len(layout.moe_layers)) / projections
        while count:
            start = layers - count
            blocks = layout.layers[start:]
            experts = sum(i >= max(start, cpu_moe) for i in layout.moe_layers)
            share = (1 - routed) * count / layers + routed * experts / max(1, len(layout.moe_layers))
            gpu = weights * share + vision + buffers - (1 if engine == "llama" else 0)
            if offload:
                gpu += cache.size(blocks) / 2**30
            if budget.single is not None and experts and projection > budget.single:
                error = "An estimated expert projection exceeds the GPU's single allocation limit."
            elif (budget.single is not None and offload and "F" in blocks
                  and cache.largest_tensor / 2**30 > budget.single):
                error = "A cache tensor exceeds the GPU's single allocation limit."
            elif budget.vram is not None and gpu > budget.vram:
                error = "Estimated GPU allocation exceeds the GPU memory budget after desktop reserves."
            else:
                error = ""
                break
            if fixed or count == 1:
                break
            count -= 1
    host = total if budget.shared else max(1.0, total - gpu)
    if not error and budget.ram is not None and host > budget.ram:
        error = f"Estimated RAM use {host:.1f} GiB exceeds the {budget.ram:.1f} GiB budget after reserves."
    return {"ram_gb": round(host, 3), "gpu_gb": round(gpu, 3), "gpu_layers": count,
            "ram_budget_gb": budget.ram, "gpu_budget_gb": budget.vram, "shared": budget.shared}, error


def _estimate(config: Config, engine: str, accelerator: str, model: str,
              budget: _Budget) -> tuple[dict, float | None, dict, str]:
    layout = context.layout(config)
    if budget.local_size is not None:
        weights = budget.local_size
    elif engine == "llama":
        # The downloader still requires an exact file to match the selected quant.
        weights = _GGUF.get(model, {}).get(config.llama_quant)
    else:
        weights = (_MLX if engine == "mlx" else _VLLM).get(model)
    # The library size already includes any selected projector.
    projector = 0.0 if budget.local_size is not None else _projector(config, engine, model)
    slots = config.concurrency
    vision = projector + slots if config.vision and projector is not None else projector
    detail = {"weights_gb": weights, "vision_gb": vision, "os_reserve_gb": budget.reserve,
              "kv_cache_gb": None, "index_gb": None, "recurrent_gb": None, "buffers_gb": None}
    if not layout or weights is None or vision is None:
        return detail, None, {}, ""
    cache = layout.cache(config.context, slots, config.tuning, engine)
    buffers = layout.compute(engine, slots, config.tuning)
    index = cache.index * layout.layers.count("F")
    recurrent = cache.recurrent * layout.layers.count("R")
    kv = cache.size(layout.layers) - index - recurrent
    detail.update(kv_cache_gb=kv / 2**30, index_gb=index / 2**30, recurrent_gb=recurrent / 2**30, buffers_gb=buffers)
    allocation, error = _placement(config, engine, accelerator, budget, layout, cache, weights, buffers, vision)
    return detail, sum(detail.values()) - budget.reserve, allocation, error


def _safe(config: Config, engine: str, accelerator: str, model: str, budget: _Budget) -> int | None:
    limit = context.native(config)
    if not limit or budget.ram is None or accelerator != "cpu" and budget.vram is None:
        return None
    low, high = 0, limit
    while low < high:
        length = (low + high + 1) // 2
        _, total, _, error = _estimate(replace(config, context=length), engine, accelerator, model, budget)
        if total is None:
            return None
        if error:
            high = length - 1
        else:
            low = length
    return low if low >= 512 else 0


def _assess(config: Config, engine: str, accelerator: str, model: str, budget: _Budget,
            install: bool, cached: bool) -> tuple[dict, float | None, dict, str, str]:
    detail, total, allocation, error = _estimate(config, engine, accelerator, model, budget)
    projector = _projector(config, engine, model)
    weights = detail["weights_gb"]
    # Cache evidence belongs to this exact selection, never to a different quant.
    runtime = {"llama": 2, "mlx": 3, "vllm": 16}[engine] if install else 0
    space = runtime if cached else (weights or 0) + (projector or 0) + runtime
    if budget.disk == 0:
        return detail, total, allocation, "local_disk", "No free space on the installation drive."
    if budget.disk is not None and budget.disk < space:
        warning = f"Allow about {space:.1f} GiB for setup; only {budget.disk:.1f} GiB free on the installation drive."
        return detail, total, allocation, "local_disk", warning
    available = budget.available(engine, accelerator)
    if total is None and budget.local_size and available is not None and budget.local_size > available:
        error = f"The selected weights alone exceed the {available:.1f} GiB memory budget."
    if budget.ram is not None and budget.ram < 1:
        error = "Less than 1 GiB of RAM remains after reserves for loading the model."
    if accelerator != "cpu" and budget.vram == 0:
        error = "No GPU memory remains after reserves."
    return detail, total, allocation, "local_memory" if error else "", error


def _selection(config: Config, engine: str, accelerator: str) -> str:
    if config.engine not in ("auto", engine):
        return "Another engine is selected."
    if config.accelerator not in ("auto", accelerator):
        return "Another accelerator is selected."
    if config.gpu_layers == 0 and accelerator != "cpu":
        return "Zero GPU layers requests CPU inference."
    if config.gpu_layers > 0 and (engine != "llama" or accelerator == "cpu"):
        return "GPU layer counts require accelerated llama.cpp."
    return ""


def _installation(hw: dict, engine: str, floor: str) -> tuple[bool, str]:
    version = hw.get("installed_engines", hw.get("installed_versions", {})).get(engine)
    state = hw.get("engine_status", {}).get(engine, "installed" if version else "not_installed")
    if state == "installed" and not meets(engine, version, floor):
        state = "outdated"
    return bool(version), state


def _candidate(config: Config, hw: dict, engine: str, accelerator: str, model: str) -> tuple[dict, dict]:
    floor = minimum(engine, config, tools=config.tools, structured=config.structured)
    reuse = bool(config.runtime_id)
    runtime = selected_runtime(config, hw) if engine == config.engine else None
    if reuse:
        installed = runtime is not None
        state = "installed"
    else:
        installed, state = _installation(hw, engine, floor)
    budget = _Budget.for_backend(hw, accelerator, config)
    cached = budget.local_size is not None if config.weights_id else hw.get("weights_cached", {}).get(engine) is True
    unsupported = ""
    try:
        options.check(config, engine, accelerator)
    except ProviderError as exc:
        unsupported = exc.message
    if unsupported:
        detail, total, allocation, limit, warning = {"weights_gb": None}, None, {}, "", ""
    else:
        detail, total, allocation, limit, warning = _assess(config, engine, accelerator, model, budget,
                                                            state != "installed", cached)
    code, reason = _platform(hw, engine, accelerator, reuse)
    if not code and reuse:
        if not runtime:
            code, reason = "local_build", "The selected runtime is missing or belongs to another engine. Detect it again."
        elif runtime.get("usable") is not True:
            code, reason = "local_build", runtime.get("reason") or "The selected runtime is not usable."
        elif not (engine == "llama" and runtime.get("version") == ""
                  or meets(engine, runtime.get("version"), floor)):
            code, reason = "local_build", f"Select an installed runtime at {floor} or newer, or update it separately."
    if not code and config.weights_id and not cached:
        code, reason = "local_format", "Local weights are incomplete, unavailable or do not match these settings."
    if not code and state == "incompatible":
        code, reason = "local_build", "The managed runtime is unavailable on this host."
    available = not code
    repo, error = _repository(config, engine, model)
    excluded = _selection(config, engine, accelerator)
    status = "installable"
    native = context.native(config)
    if model != "custom" and _projector(config, engine, model) is None:
        error = "No matching vision projector listed for this preset."
    if code:
        status = "unavailable"
    elif error:
        code, reason, status = "local_format", error, "incompatible"
    elif unsupported:
        code, reason, status = "invalid_settings", unsupported, "incompatible"
    elif native and config.context > native:
        code, status = "local_context", "incompatible"
        reason = f"Requested {config.context} tokens exceed the model's native limit of {native} per sequence."
    elif limit and not (limit == "local_memory" and config.memory_override):
        code, reason, status = limit, warning, "unavailable"
    elif state == "incomplete":
        status, code = "repair_required", "local_build"
        reason = "The installation is incomplete. Repair is required before use."
    elif state == "outdated":
        status, code = "update_required", "local_build"
        reason = f"Update required. This selection needs {floor} or newer."
    elif reuse:
        reason = "Using the selected installation. Version, model and accelerator will be checked at startup."
    elif installed:
        reason = "Engine installed. Model and accelerator still need startup verification."
    else:
        reason = "Can install on this host. Model support must be verified at startup."
    eligible = status not in ("incompatible", "unavailable") and not excluded
    if excluded and not code:
        code, reason = "local_accelerator", excluded
    if eligible and limit == "local_memory":
        reason += " Memory override: " + warning
        code = code or limit
    row = {"engine": engine, "accelerator": accelerator, "installed": installed, "installable": available and not reuse,
           "compatible": available and status != "incompatible", "recommended": False, "eligible": eligible,
           "allocation": allocation, "memory_override": eligible and limit == "local_memory",
           "status": status, "reason": reason, "code": code, "minimum": floor, "repo": repo,
           "estimated_gb": total, "weights_gb": detail["weights_gb"],
           "available_gb": budget.available(engine, accelerator),
           "format": _FORMAT[engine]}
    if reuse:
        row["runtime_id"] = config.runtime_id
    if config.weights_id:
        row["weights_id"] = config.weights_id
    if eligible and state == "installed" and hw.get("benchmarks"):
        _measurement(config, hw, row)
    return row, detail


def _measurement(config: Config, hw: dict, row: dict) -> None:
    engine, accelerator = row["engine"], row["accelerator"]
    runtime = selected_runtime(config, hw)
    version = runtime["version"] if runtime else hw.get("installed_engines", hw.get("installed_versions", {})).get(engine)
    quant = config.llama_quant if engine == "llama" else ""
    actual = replace(config, engine=engine, accelerator=accelerator)
    resolved = (results._runtime(actual), asdict(actual))
    settings = (*resolved, results._runtime(config), asdict(config))
    objective = config.profile if config.profile in ("throughput", "context", "power", "quality") else "generation"
    metric = results._OBJECTIVES[objective]
    parallel = config.concurrency if objective == "throughput" else 1
    for sample in hw["benchmarks"]:
        if (not isinstance(sample, dict) or sample.get("stale") is not False
                or sample.get("validated", True) is not True
                or sample.get("engine") != engine or sample.get("accelerator") != accelerator
                or sample.get("quant") != quant
                or version and sample.get("version") != version
                or not version and not (runtime and meets(engine, sample.get("version"), row["minimum"]))
                or sample.get("context") != config.context or sample.get("settings") not in settings
                or config.revision and sample.get("revision") != config.revision
                or sample.get("repo", row["repo"]) != row["repo"] or not isinstance(sample.get("metrics"), dict)):
            continue
        metrics = sample["metrics"]
        if sample.get("objective") == "optimize":
            # Optimization proves retention at these settings but isn't a comparable ranking workload.
            if (sample.get("workload") == results._OPTIMIZATION and sample.get("validated") is True
                    and sample.get("model_index") == 1 and sample.get("extended") is True
                    and sample["settings"] in resolved and sample.get("repo") == row["repo"]
                    and sample.get("hardware") == results.hardware_key(hw) and results.score(sample) is not None
                    and results.calibrated(config, {**metrics, "prompt_tokens": metrics.get("context_prompt_tokens")})):
                row["verified_context"] = max(metrics["verified_context"], row.get("verified_context", 0))
            continue
        if sample.get("workload", results._WORKLOAD) != results._WORKLOAD or metrics.get("retained") is False:
            continue
        verified = metrics.get("verified_context")
        if metrics.get("retained") is True:
            if (sample.get("objective", "context") != "context" or type(verified) is not int
                    or not 0 < verified <= config.context):
                continue
            row["verified_context"] = max(verified, row.get("verified_context", 0))
        if ((objective == "context") != (metrics.get("retained") is True)
                or sample.get("objective", objective) != objective or metrics.get("parallel", parallel) != parallel):
            continue
        score = metrics.get(metric)
        if "benchmark" not in row and type(score) in (int, float) and 0 < score < 1e15:
            row["benchmark"] = {"metric": metric, "score": score, "id": sample.get("id")}


def _rank(config: Config, row: dict) -> tuple:
    engine, accelerator = row["engine"], row["accelerator"]
    if row["eligible"]:
        # Leave extra VRAM headroom for single-stream use; concurrent requests
        # can benefit from vLLM's batching even on a tighter fit.
        size, room = row["estimated_gb"], row["available_gb"]
        unknown = size is None or room is None
        tight = engine == "vllm" and (unknown or config.concurrency == 1 and size > 0.90 * room)
        score = row.get("benchmark", {}).get("score", 0)
        return (0, row["memory_override"], -score, tight)
    # With no fit, the first reason reaches the user. Prefer the requested
    # target and a concrete setup problem over an unrelated missing GPU.
    return (1, config.engine not in ("auto", engine), config.accelerator not in ("auto", accelerator),
            bool(_selection(config, engine, accelerator)), not row["installable"], not row["compatible"],
            row["code"] == "local_architecture", row["code"] == "local_accelerator")


def _settings(config: Config) -> dict:
    return {"context": config.context, "quant": config.quant, "concurrency": config.concurrency,
            "tuning": dict(config.tuning)}


def _profile(config: Config, hw: dict, row: dict, safe: int | None) -> dict:
    current = _settings(config)
    if config.profile == "custom" or row["memory_override"] or row.get("benchmark"):
        return current
    engine, accelerator = row["engine"], row["accelerator"]
    schema = options.schema(engine, accelerator, model_key(config))
    tuning = dict(config.tuning)
    defaults = {
        "auto": {},
        "balanced": {"batch": 1024, "ubatch": 256},
        "speed": {"flash_attention": "on", "prompt_cache": "on", "prefix_cache": "on"},
        "quality": {"kv_k": "f16", "kv_v": "f16", "kv_dtype": "auto"},
        "context": {"batch": 512, "ubatch": 128},
        "throughput": {"continuous_batching": "on", "batch": 4096, "prefix_cache": "on"},
        "power": {"batch": 512, "ubatch": 128},
    }[config.profile]
    cores = hw.get("physical_cores")
    if type(cores) is int and cores > 0 and config.profile != "quality":
        defaults["threads"] = max(1, min(512, cores // 2 if config.profile == "power" else cores))
    for key, value in defaults.items():
        if key in schema and not (key == "prefix_cache" and "kv_bits" in tuning):
            tuning.setdefault(key, value)
    trial = replace(config, tuning=tuning)
    if config.profile == "context" and safe and safe > config.context:
        trial = replace(trial, context=safe)
    if config.profile == "throughput" and config.concurrency == 1 and safe:
        trial = replace(trial, concurrency=2)
    try:
        options.check(trial, engine, accelerator)
    except ProviderError:
        return current
    budget = _Budget.for_backend(hw, accelerator, trial)
    _, total, _, error = _estimate(trial, engine, accelerator, model_key(config), budget)
    return _settings(trial) if total is not None and not error else current


def _smaller(config: Config, hw: dict, model: str, row: dict, safe: int | None) -> Config | None:
    engine, accelerator = row["engine"], row["accelerator"]
    budget = _Budget.for_backend(hw, accelerator, config)
    install = not config.runtime_id and _installation(hw, engine, row["minimum"])[1] != "installed"
    cached = hw.get("weights_cached", {}).get(engine) is True
    lower = min(config.context, max(512, config.max_tokens + 512))
    sizes = _GGUF.get(model, {}) if engine == "llama" else {}
    smaller = [q for q in sorted(sizes, key=sizes.get, reverse=True)
               if q != "NVFP4" and sizes[q] < sizes.get(config.llama_quant, 0)]
    for quant in [config.quant, *smaller]:
        trial = replace(config, concurrency=1, quant=quant)
        length = safe if trial == config else None
        if length is None:
            length = _safe(trial, engine, accelerator, model, budget)
        if not length or length < lower:
            continue
        trial = replace(trial, context=min(length, config.context))
        if _assess(trial, engine, accelerator, model, budget, install, cached and quant == config.quant)[3]:
            continue
        return trial
    return None


def _suggest(config: Config, hw: dict, model: str, choices: list[tuple[dict, dict]],
             warnings: list[str], safe: int | None) -> dict:
    first = choices[0][0]
    if first["eligible"]:
        return _profile(config, hw, first, safe)
    if (config.profile != "auto" or not first["compatible"] or config.model_file or config.weights_id
            or first["code"] not in ("local_memory", "local_disk")):
        return _settings(config)
    trial = _smaller(config, hw, model, first, safe)
    # The displayed safe limit belongs to the first candidate, not to a different repository.
    if trial is None and first["engine"] != "llama" and not config.revision:
        fallback = next((row for row, _ in choices if row["engine"] == "llama" and row["compatible"]
                         and not _selection(config, "llama", row["accelerator"])), None)
        if fallback:
            trial = _smaller(config, hw, model, fallback, None)
            if trial:
                warnings.append(f"Optional switch from {first['engine'].upper()} to llama.cpp with GGUF "
                                f"{trial.llama_quant}. Different weights require confirmation before download.")
    if trial is None:
        warnings.append("No estimated fit found with smaller settings. Try another model or free resources.")
        return _settings(config)
    if trial.quant != config.quant:
        warnings.append(f"{trial.quant} uses about {_GGUF[model][trial.quant]:.1f} GiB of weights. Changing quantization "
                        "can reduce quality and requires approval for another download.")
    if trial.context != config.context or trial.concurrency != config.concurrency:
        warnings.append(f"Optional smaller selection: {trial.context} tokens and one request at a time. "
                        "Requires confirmation; the requested limits have not changed.")
    return _settings(trial)


def plan(config: Config, hardware_dict: dict[str, Any]) -> dict[str, Any]:
    """Rank a snapshot only. The service handles consent, launch, and verification."""
    hw = hardware_dict
    limits = {"configured": config.context, "native": None, "engine": None, "effective": None,
              "safe": None, "verified": None, "used": None, "remaining": None}
    if config.mode != "managed":
        return {"candidates": [], "warnings": [], "breakdown": {}, "profile": config.profile,
                "context": limits, "tuning_schema": {}, "suggested": _settings(config)}
    model = model_key(config)
    pinned = bool(config.runtime_id or config.weights_id)
    if pinned:
        config._validate()
    choices = [_candidate(config, hw, engine, accelerator, model) for engine, accelerator in _OPTIONS
               if not pinned or config.engine == engine]
    choices.sort(key=lambda pair: _rank(config, pair[0]))
    first, detail = choices[0]
    first["recommended"] = first["eligible"]
    layout = context.layout(config)
    for row, _ in choices:
        row["architecture"] = layout.summary() if layout else None
    warnings = ["Memory and disk figures are estimates in GiB, not a verified load. "
                "Disk includes weights unless the selected files are known to be cached."]
    if first["code"]:
        warnings.append(first["reason"])
    if first.get("benchmark"):
        warnings.append(f"Ranking includes matching local measurements ({first['benchmark']['metric']}).")
    if config.memory_override and not first["memory_override"]:
        warnings.append("Memory override enabled. Memory checks are advisory; native context limits still apply.")
    if layout:
        warnings.append("Cache layout, layer placement, compute and image buffers are estimates. "
                        "Backend padding, prefix caching and temporary allocations can change peak use.")
    if config.profile == "power" and not first.get("benchmark"):
        warnings.append("Power savings are not measured. Thread and batch suggestions only target lower load.")
    if first["estimated_gb"] is None:
        warnings.append("Unknown checkpoint size or architecture. Check format, memory and disk before setup.")
    elif config.model_file or config.revision:
        warnings.append("Preset estimates may differ from the selected file or revision. Confirm sizes before setup.")
    if hw.get("ram_available_gb") is None or first["available_gb"] is None:
        warnings.append("Available memory is unknown or incomplete. Check free memory before loading.")
    if hw.get("disk_free_gb") is None:
        warnings.append("Free disk space is unknown. Check both the installation and model cache drives.")
    accelerator = first["accelerator"]
    budget = _Budget.for_backend(hw, accelerator, config)
    engine = first["engine"]
    if engine == "mlx" and layout and layout.window and "kv_bits" in config.tuning:
        warnings.append("MLX quantizes only the full attention cache. Sliding windows keep native precision.")
    limits.update(native=context.native(config), verified=first.get("verified_context"))
    supported = first["compatible"] if config.runtime_id else first["installable"]
    if first["allocation"] and supported:
        limits["safe"] = _safe(config, engine, accelerator, model, budget)
    if budget.shared and supported:
        warnings.append("The GPU shares system RAM; unified memory is counted once.")
    elif accelerator != "cpu" and supported:
        if _device(hw, accelerator).get("vram_available_gb") is None:
            warnings.append("Free VRAM is unknown. Other GPU workloads may reduce capacity.")
        if first["engine"] == "llama" and (budget.vram or 0) < (first["estimated_gb"] or 0):
            warnings.append("Weights may exceed VRAM. Partial CPU offload can slow inference and needs free RAM.")
    if any(row["eligible"] and row["repo"] != first["repo"] for row, _ in choices):
        warnings.append("A fallback using different weights requires confirmation before another download.")
    suggested = _suggest(config, hw, model, choices, warnings, limits["safe"])
    schema = options.schema(engine, accelerator, model)
    suggested["tuning"] = {k: v for k, v in suggested["tuning"].items() if k in schema}
    result = {"candidates": [row for row, _ in choices], "suggested": suggested, "warnings": warnings,
              "breakdown": detail, "context": limits, "profile": config.profile, "tuning_schema": schema}
    if engine == "llama" and accelerator == "vulkan" and optimizer.strix_halo(hw):
        result["tuning_target"] = "strix_halo_395"
    return result
