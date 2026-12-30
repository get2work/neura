"""Managed release floors, not a claim that a checkpoint has run on this machine."""

from __future__ import annotations

import re

from .config import Config, presets

_REPOS = {repo.lower(): row["id"] for row in presets() for repo in row["models"].values()}

# ggml-org/llama.cpp v1.2.0 (b13368) contains 74e7f446 (#33626, Qwen4Moe -> qwen4exp).
# NemoChonk (#35028) landed after v1.2.0.
_LLAMA = {
    "custom": "b13368",
    "muse-glimmer-1.5-30b": "b13368",
    "qwen4-35b-a3b": "b13368",
    "qwen4-35b-uncensored": "b13368",
    "nemochonk-nano-95b": "b13737",
}


def model_key(config: Config) -> str:
    # A repository override replaces the preset, including its architecture and sizes.
    return _REPOS.get(config.model.lower(), "custom") if config.model else config.preset


def minimum(engine: str, config: Config | None = None, *, tools: bool = False, structured: bool = False) -> str:
    """Lowest release we target, not necessarily the first upstream implementation."""
    model = model_key(config) if config else "custom"
    if engine == "llama":
        # Muse 1.5 vision #35153, parser #35283 and schema #35795 came later.
        if model == "muse-glimmer-1.5-30b" and config and (config.vision or tools or structured):
            return "b13810"
        return _LLAMA[model]
    if engine == "mlx":
        # mlx-vlm v0.8.6 ships qwen4_moe, Glimmer 1.5 images and Mistral 5.
        return "0.8.6"
    if engine == "vllm":
        # vllm-project/vllm v0.36.0 release notes: Qwen4 MoE (#71659).
        return "0.36.0" if model.startswith("qwen4-") else "0.35.0"
    raise ValueError("Unknown managed engine.")


def _version(engine: str, value: str) -> tuple[int, ...]:
    if not isinstance(value, str) or len(value) > 40:
        return ()
    if engine == "llama":
        return (int(value[1:]),) if re.fullmatch(r"b[0-9]{4,9}", value) else ()
    # Only the final and post releases accepted by the wheel installer.
    if engine not in ("mlx", "vllm") or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}(?:\.post[0-9]+)?", value):
        return ()
    release, _, post = value.partition(".post")
    parts = tuple(map(int, release.split(".")))
    return parts + (0,) * (4 - len(parts)) + (int(post or -1),)


def meets(engine: str, version: str, required: str) -> bool:
    floor = _version(engine, required)
    return bool(floor) and _version(engine, version) >= floor
