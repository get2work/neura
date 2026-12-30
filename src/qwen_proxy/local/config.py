"""Local inference choices. Loading a file never probes hardware or downloads a model."""

from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any
from urllib.parse import urlsplit

from ..mlx_endpoint import completion_url
from ..providers.errors import ProviderError
from ..settings import config_dir, get_settings
from ..settings_store import _write_atomic
from . import options

# Hugging Face metadata, December 2026. size_gb is the default GGUF weights alone;
# memory_gb is a rough budget with headroom, not the amount free on this machine.
_PRESETS: dict[str, dict[str, Any]] = {
    "muse-glimmer-1.5-30b": {
        "name": "Muse Glimmer 1.5 30B", "description": "Meta · reads pictures", "vision": True,
        "models": {
            "llama": "unsloth/Muse-Glimmer-1.5-30B-GGUF",
            "mlx": "mlx-community/Muse-Glimmer-1.5-30B-MLX-4bit",
            "vllm": "meta-models/Muse-Glimmer-1.5-30B",
        },
        "quant": "UD-Q4_K_XL", "size_gb": 15.69, "projector_gb": 3.85,
        "memory_gb": {"llama": 24, "mlx": 24, "vllm": 72},
        # Plain Q4_K_M here belongs to a draft model or a vision projector.
        "quants": ("UD-IQ2_XXS UD-IQ2_XS UD-IQ2_M UD-Q2_K_XL UD-IQ3_XXS UD-IQ3_M UD-Q3_K_XL "
                   "UD-IQ4_XS UD-Q4_K_XL UD-Q5_K_M UD-Q5_K_L UD-Q5_K_XL UD-Q6_K_XL Q8_0 NVFP4 BF16").split(),
    },
    "qwen4-35b-a3b": {
        "name": "Qwen4 35B-A3B", "description": "Qwen", "vision": True,
        "models": {
            "llama": "unsloth/Qwen4-35B-A3B-GGUF",
            "mlx": "mlx-community/Qwen4-35B-A3B-4bit",
            "vllm": "Qwen/Qwen4-35B-A3B",
        },
        "quant": "UD-Q4_K_M", "size_gb": 35.18,
        "memory_gb": {"llama": 40, "mlx": 40, "vllm": 128},
        "quants": ("UD-IQ1_S UD-IQ1_M UD-IQ2_XXS UD-IQ2_XS UD-IQ2_S UD-IQ2_M UD-Q2_K_XL "
                   "UD-IQ3_XXS UD-IQ3_S UD-Q3_K_XL UD-IQ4_XS UD-IQ4_NL UD-Q4_K_S UD-Q4_K_M UD-Q4_K_XL "
                   "UD-Q5_K_S UD-Q5_K_M UD-Q5_K_XL UD-Q6_K UD-Q6_K_XL Q8_0 UD-Q8_K_XL BF16").split(),
    },
    "qwen4-35b-uncensored": {
        "name": "Qwen4 35B Uncensored", "description": "AtomicChat · community", "vision": True,
        "models": {"llama": "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF"},
        "quant": "AD-Q4_K_M", "size_gb": 38.58, "projector_gb": 0.90,
        "memory_gb": {"llama": 44},
        "quants": "AD-IQ2_XXS AD-IQ2_XS AD-IQ3_S AD-IQ4_XS AD-Q4_K_M AD-Q5_K_M AD-Q6_K Q8_0".split(),
    },
    "nemochonk-nano-95b": {
        "name": "NemoChonk Nano 95B", "description": "Mistral/NVIDIA · preview", "vision": True,
        "models": {
            "llama": "unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF",
            "mlx": "mlx-community/NemoChonk-Nano-95B-A7B-Preview-oQ4e-mtp",
            "vllm": "mistralai/NemoChonk-Nano-95B-A7B-Preview",
        },
        "quant": "UD-Q4_K_XL", "size_gb": 53.38,
        "memory_gb": {"llama": 64, "mlx": 72, "vllm": 80},
        "quants": "UD-IQ2_XXS UD-Q2_K_XL UD-IQ3_XXS UD-Q3_K_XL UD-Q4_K_XL UD-Q8_K_XL".split(),
    },
    "custom": {
        "name": "Custom", "description": "Use your own model", "vision": False,
        "models": {}, "quant": "Q4_K_M", "quants": [], "size_gb": None, "memory_gb": {},
    },
}


def presets() -> list[dict[str, Any]]:
    return [dict(id=key, **deepcopy(value)) for key, value in _PRESETS.items()]


_REPOSITORIES = {repo.lower(): (engine, row) for row in _PRESETS.values() for engine, repo in row["models"].items()}
_INTEGER_LIMITS = {
    "context": (512, 16777216), "max_tokens": (1, 1048576), "timeout": (1, 604800),
    "queue_timeout": (0, 3600), "prompt_timeout": (1, 604800),
    "first_token_timeout": (1, 604800), "idle_timeout": (1, 604800),
    "concurrency": (1, 16), "gpu_layers": (-1, 999),
    "download_timeout": (60, 86400), "install_timeout": (60, 14400),
    "startup_timeout": (5, 1800), "load_timeout": (30, 21600), "upgrade_timeout": (30, 21600),
}
_ENGINES = ("mlx", "llama", "vllm")
PROFILES = ("auto", "balanced", "speed", "quality", "context", "throughput", "power", "custom")
_PROJECTORS = ("auto", "bf16", "f16", "f32", "q8_0", "q5_k_m", "q4_k_m")
_PART = r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]{0,94}[a-zA-Z0-9_])?"
_REPO = re.compile(rf"{_PART}/{_PART}")
_MODEL = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9._:/+-]{0,255}")
_ALIAS = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_QUANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")


def _invalid(message: str) -> ProviderError:
    return ProviderError("invalid_settings", message, 400)


def _gguf_path(value: str) -> bool:
    return (len(value) <= 512 and value.lower().endswith(".gguf")
            and all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+-]{0,179}", part)
                    and not part.endswith(".") and ".." not in part
                    and not re.fullmatch(r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", part)
                    for part in value.split("/")))


class _Tuning(dict):
    # Keep asdict and JSON compatibility while freezing the nested settings too.
    def _readonly(self, *args, **kwargs):
        raise TypeError("Use Config.updated to change tuning.")

    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = _readonly

    def __deepcopy__(self, memo):
        return self


@dataclass(frozen=True)
class Config:
    mode: str = "off"
    engine: str = "auto"
    url: str = "http://127.0.0.1:1234/v1"
    preset: str = "muse-glimmer-1.5-30b"
    model: str = ""
    alias: str = "custom"
    quant: str = ""
    context: int = 8192
    max_tokens: int = 1024
    temperature: float = 0.7
    top_p: float = 0.95
    timeout: int = 14400
    concurrency: int = 1
    auto_update: bool = False
    autostart: bool = False
    gpu_layers: int = -1
    vision: bool = False
    accelerator: str = "auto"
    memory_override: bool = False
    tools: bool = True
    structured: bool = False
    download_timeout: int = 21600
    install_timeout: int = 1800
    startup_timeout: int = 120
    load_timeout: int = 900
    upgrade_timeout: int = 1800
    queue_timeout: int = 0
    prompt_timeout: int = 3600
    first_token_timeout: int = 3600
    idle_timeout: int = 300
    profile: str = "auto"
    projector: str = "auto"
    revision: str = ""
    model_file: str = ""
    tuning: dict[str, int | str] = field(default_factory=dict, hash=False)
    runtime_id: str = ""
    weights_id: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.tuning, dict):
            object.__setattr__(self, "tuning", _Tuning(self.tuning))

    @property
    def model_id(self) -> str:
        return "local/" + (self.alias if self.preset == "custom" else self.preset)

    @property
    def llama_quant(self) -> str:
        return self.quant or _PRESETS[self.preset]["quant"]

    def updated(self, changes: dict[str, Any]) -> Config:
        if not isinstance(changes, dict) or changes.keys() - {field.name for field in fields(self)}:
            raise _invalid("Unknown local inference setting.")
        if self.mode != "external" and changes.get("mode") == "external":
            changes = {"tuning": {}, "projector": "auto", "revision": "", "model_file": "", **changes}
        if self.mode == "managed" and changes.get("mode") in ("external", "off"):
            changes = {"runtime_id": "", "weights_id": "", **changes}
        config = replace(self, **changes)
        config._validate()
        return config

    def _validate(self) -> None:
        if self.mode not in ("off", "managed", "external") or self.engine not in ("auto", *_ENGINES):
            raise _invalid("Choose a local inference mode and a supported engine.")
        for key in ("runtime_id", "weights_id"):
            value = getattr(self, key)
            if not isinstance(value, str) or value and not re.fullmatch("[0-9a-f]{32}", value):
                raise _invalid(f"Choose a detected {key} or leave it blank.")
        if (self.runtime_id or self.weights_id) and (self.mode != "managed" or self.engine == "auto"):
            raise _invalid("Select a specific managed engine to reuse a runtime or local weights.")
        if self.runtime_id and self.auto_update:
            raise _invalid("Turn off automatic updates to use an existing runtime.")
        if self.accelerator not in ("auto", "cuda", "vulkan", "rocm", "metal", "cpu"):
            raise _invalid("Choose a supported local accelerator.")
        if not isinstance(self.preset, str) or self.preset not in _PRESETS:
            raise _invalid("Choose a local model preset or Custom.")
        if self.profile not in PROFILES:
            raise _invalid("Choose a supported local profile.")
        if self.projector not in _PROJECTORS:
            raise _invalid("Choose a supported vision projector.")
        if not isinstance(self.revision, str) or self.revision and not re.fullmatch("[0-9a-f]{40}", self.revision):
            raise _invalid("Use a full lowercase Hugging Face commit ID or leave the revision blank.")
        if not isinstance(self.model_file, str) or self.model_file and not _gguf_path(self.model_file):
            raise _invalid("Use a GGUF file path relative to the model repository.")
        for key, (low, high) in _INTEGER_LIMITS.items():
            value = getattr(self, key)
            if type(value) is not int or not low <= value <= high:
                raise _invalid(f"{key} must be an integer from {low} to {high}.")
        if self.max_tokens > self.context:
            raise _invalid("max_tokens cannot exceed context.")
        if type(self.temperature) not in (float, int) or not 0 <= self.temperature <= 2:
            raise _invalid("temperature must be from 0 to 2.")
        if type(self.top_p) not in (float, int) or not 0 < self.top_p <= 1:
            raise _invalid("top_p must be greater than 0 and at most 1.")
        for key in ("auto_update", "autostart", "vision", "memory_override", "tools", "structured"):
            if type(getattr(self, key)) is not bool:
                raise _invalid(f"{key} must be true or false.")
        if not isinstance(self.alias, str) or len(self.alias) > 64 or not _ALIAS.fullmatch(self.alias):
            raise _invalid("Use 1–64 lowercase letters, digits or separating hyphens for the model alias.")
        if self.preset == "custom" and self.alias in _PRESETS and self.alias != "custom":
            raise _invalid("Choose an alias other than a built-in model ID.")
        if not isinstance(self.quant, str) or self.quant and not _QUANT.fullmatch(self.quant):
            raise _invalid("Use a quantization name such as Q4_K_M, or leave it blank.")
        try:
            url = urlsplit(completion_url(self.url))
        except ValueError:
            raise _invalid("Use a loopback server URL such as http://127.0.0.1:1234/v1.") from None
        if self.mode == "external" and (url.port or (443 if url.scheme == "https" else 80)) == get_settings().port:
            raise _invalid("The local model server cannot use the proxy's own port.")
        if not isinstance(self.model, str) or self.model and (
            not _MODEL.fullmatch(self.model) or "//" in self.model or ".." in self.model
        ):
            raise _invalid("Enter a model ID, not a path or URL.")
        if self.mode == "external" and not self.model:
            raise _invalid("Enter the exact model ID from the external server.")
        if self.projector != "auto" and not self.vision:
            raise _invalid("Enable vision before choosing a projector.")
        gguf = self.model_file or self.projector != "auto"
        if gguf and self.engine not in ("auto", "llama"):
            raise _invalid("GGUF files and vision projectors require llama.cpp.")
        if self.mode == "external" and (gguf or self.revision):
            raise _invalid("Model downloads require a managed engine.")
        options.validate(self)
        if self.mode == "managed":
            if self.model or self.preset == "custom":
                if not _REPO.fullmatch(self.model) or "--" in self.model or self.model.lower().endswith(".git"):
                    raise _invalid("Enter a Hugging Face repository in owner/model form.")
            if self.engine != "auto":
                self._repository(self.engine)
            elif gguf or self.quant or self.gpu_layers == 0:
                self._repository("llama")
            elif self.model.lower() in _REPOSITORIES:
                self._repository(_REPOSITORIES[self.model.lower()][0])

    def _repository(self, engine: str) -> str:
        preset = _PRESETS[self.preset]
        if engine not in _ENGINES:
            raise _invalid("Choose a managed engine first.")
        if engine != "llama" and (self.model_file or self.projector != "auto"):
            raise _invalid("GGUF files and vision projectors require llama.cpp.")
        if self.model:
            name = self.model.lower()
            if name not in _REPOSITORIES:
                parts = re.split(r"[./_-]", name)
                if "gguf" in parts and engine != "llama":
                    raise _invalid("Use llama.cpp for GGUF repositories.")
                if "mlx" in parts and "gguf" not in parts and engine != "mlx":
                    raise _invalid("Use MLX for MLX repositories.")
                return self.model
            expected, preset = _REPOSITORIES[name]
            if engine != expected:
                raise _invalid("Choose an engine compatible with the specified repository.")
        if engine not in preset["models"]:
            raise _invalid("No verified repository for this engine. Choose another engine or enter a repository.")
        if engine == "llama" and self.llama_quant not in preset["quants"]:
            raise _invalid("Choose a quantization listed for this preset or leave it blank.")
        return self.model or preset["models"][engine]

    def memory_gb(self, engine: str) -> int | None:
        """Rough budget for the selected weights, if known."""
        variant = _REPOSITORIES.get(self.resolve(engine).lower())
        if not variant:
            return None
        _, row = variant
        if engine == "llama" and self.llama_quant != row["quant"]:
            return None
        return row["memory_gb"][engine]

    def resolve(self, engine: str) -> str:
        self._validate()
        if self.mode == "external":
            return self.model
        if self.mode == "off":
            raise _invalid("Local inference is off.")
        if (self.runtime_id or self.weights_id) and engine != self.engine:
            raise _invalid("The selected installation requires the configured engine.")
        return self._repository(engine)

    @classmethod
    def load(cls) -> Config:
        try:
            saved = json.loads((config_dir() / "local_inference.json").read_text(encoding="utf-8"))
            return cls().updated(saved)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError, ProviderError):
            logging.getLogger(__name__).warning("Cannot read local inference settings; local inference is off.")
        return cls()

    def save(self) -> None:
        self._validate()
        try:
            _write_atomic(config_dir() / "local_inference.json", json.dumps(asdict(self), indent=2) + "\n")
        except OSError:
            raise ProviderError("settings_unavailable", "Could not save local inference settings.", 503) from None
