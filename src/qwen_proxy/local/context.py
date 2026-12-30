"""Text decoder geometry from public Hub configs. No model or runtime access."""

from __future__ import annotations

from dataclasses import dataclass

from .compatibility import model_key
from .config import Config


@dataclass(frozen=True)
class Cache:
    # Bytes per layer, including all sequences. Sparse selection limits reads, not retention.
    full: int
    sliding: int
    index: int
    recurrent: int
    largest_tensor: int

    def size(self, layers: str) -> int:
        return (layers.count("F") * (self.full + self.index) + layers.count("S") * self.sliding
                + layers.count("R") * self.recurrent)


def _row(width: int, precision: str) -> int:
    # GGML blocks of 32 include an fp16 scale. MLX affine groups also have a bias.
    return {"f16": 2 * width, "fp8": width, "q8_0": 34 * ((width + 31) // 32), "q4_0": 18 * ((width + 31) // 32),
            "mlx8": 68 * ((width + 63) // 64), "mlx4": 36 * ((width + 63) // 64)}[precision]


@dataclass(frozen=True)
class Layout:
    native: int
    layers: str  # full, sliding window, recurrent
    heads: int
    kv_heads: int
    head_dim: int
    hidden: int
    window: int = 0
    index_dim: int = 0
    recurrent_bytes: int = 0
    experts: int = 0
    active_experts: int = 0
    expert_dim: int = 0
    streams: int = 1
    moe_layers: tuple[int, ...] = ()

    @property
    def attention(self) -> str:
        if self.kv_heads == self.heads:
            return "MHA"
        return "MQA" if self.kv_heads == 1 else "GQA"

    def summary(self) -> dict:
        return {"attention": self.attention, "heads": self.heads, "kv_heads": self.kv_heads,
                "head_dim": self.head_dim, "full_layers": self.layers.count("F"),
                "sliding_layers": self.layers.count("S"), "sliding_window": self.window,
                "linear_layers": self.layers.count("R"), "index_dim": self.index_dim,
                "experts": self.experts, "active_experts": self.active_experts, "moe_layers": len(self.moe_layers)}

    def cache(self, tokens: int, slots: int, tuning: dict, engine: str) -> Cache:
        k, v = tuning.get("kv_k", "f16"), tuning.get("kv_v", "f16")
        if engine == "vllm" and tuning.get("kv_dtype") == "fp8":
            k = v = "fp8"
        if engine == "mlx" and tuning.get("kv_bits"):
            k = v = f"mlx{tuning['kv_bits']}"
        width = self.kv_heads * self.head_dim
        key, value = _row(width, k), _row(width, v)
        window = self.window
        if engine == "llama":
            # llama_kv_cache_iswa reserves prefill space beyond the sliding window.
            tokens = (tokens + 255) // 256 * 256
            window = (window + tuning.get("ubatch", 512) + 255) // 256 * 256
        count = tokens * slots
        index = _row(self.index_dim, k if engine == "llama" else "f16")
        # MLX rotating caches stay at native precision even with quantized full attention.
        sliding = min(tokens, window) * slots * (4 * width if engine == "mlx" else key + value)
        largest = max(count * max(key, value, index), sliding // 2)
        return Cache(count * (key + value), sliding, count * index, slots * self.recurrent_bytes, largest)

    def compute(self, engine: str, slots: int, tuning: dict) -> float:
        """GiB allowance, not a measured peak. Routed weights all stay resident."""
        batch = tuning.get("batch", 2048)
        micro = min(batch, tuning.get("ubatch", 512))
        working = batch * self.hidden + micro * (self.hidden * self.streams * 8 + self.active_experts * self.expert_dim)
        return {"llama": 2, "mlx": 3, "vllm": 5}[engine] + 0.25 * slots + 4 * working / 2**30


# text_config.max_position_embeddings and layer_types, December 2026:
# meta-models/Muse-Glimmer-1.5-30B and Qwen/Qwen4-35B-A3B. AtomicChat's GGUF
# names the latter as base; its Uncensored-MLX-AD-4bit config confirms the limit.
_MUSE = Layout(1048576, "SSSF" * 13, 32, 2, 128, 6656, window=2048)
# llama.cpp qwen4exp keeps raw and pooled index keys. FP32 delta state + convolution history.
_QWEN = Layout(1048576, "RRRF" * 10, 16, 2, 256, 2048, index_dim=128 * 2,
               recurrent_bytes=4 * (32 * 128 * 128 + 3 * (2 * 16 * 128 + 32 * 128)),
               experts=256, active_experts=8, expert_dim=512, streams=4, moe_layers=tuple(range(40)))
# mistralai/NemoChonk-Nano-95B-A7B-Preview params.json counts 72 sublayers;
# mlx-community's oQ4e-mtp config pairs FFNs with 40 mixers (8 DSA, 32 GDP).
# Budget llama-hparams.cpp's padded Householder state and three K/V histories.
_NEMO = Layout(1048576, "RRRFRRRF" + "RRRRF" * 5 + "RRRFRRR", 16, 1, 256, 3072, index_dim=128,
               recurrent_bytes=4 * (24 * 128 * 128 + 3 * (24 * 128 + 3 * 24 * (128 + 64))),
               experts=512, active_experts=10, expert_dim=4096, streams=3,
               moe_layers=tuple(i for i in range(40) if i not in (0, 1, 2, 6, 11, 16, 21, 26, 31, 35, 38, 39)))
_LAYOUTS = {"muse-glimmer-1.5-30b": _MUSE, "qwen4-35b-a3b": _QWEN,
            "qwen4-35b-uncensored": _QWEN, "nemochonk-nano-95b": _NEMO}


def layout(config: Config) -> Layout | None:
    return _LAYOUTS.get(model_key(config))


def native(config: Config) -> int | None:
    model = layout(config)
    return model.native if model else None
