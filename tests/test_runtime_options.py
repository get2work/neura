"""Engine release interfaces, without an installed runtime or model."""

from __future__ import annotations

import io
import sys

import pytest

from qwen_proxy.local import runtime_options as runtime
from qwen_proxy.local.config import Config
from qwen_proxy.local.evidence import Evidence
from qwen_proxy.providers.errors import ProviderError

_CONFIG = Config(mode="managed", context=4097, concurrency=2)


def _arg(args, key):
    return args[args.index(key) + 1]


def test_llama_hybrid_placement_and_kv():
    tuning = dict(kv_k="q8_0", kv_v="q4_0", flash_attention="on", kv_offload="off", threads=6, threads_batch=8,
                  cpu_mask=255, batch=1024, ubatch=256, cpu_moe=12, cuda_graphs="off", continuous_batching="off",
                  speculative="ngram-simple", reasoning_budget=0, prompt_cache="on")
    config = _CONFIG.updated(dict(preset="qwen4-35b-a3b", tuning=tuning, gpu_layers=24))
    args = runtime.arguments(config, "llama", "cuda")
    assert _arg(args, "--ctx-size") == "8194" and _arg(args, "--kv-unified-per-slot") == "4097"
    assert "--no-context-shift" in args and "--no-kv-unified" in args
    assert _arg(args, "--cache-type-k") == "q8_0" and _arg(args, "--cache-type-v") == "q4_0"
    assert _arg(args, "--flash-attn") == "on" and "--no-kv-offload" in args
    assert _arg(args, "--threads") == "6" and _arg(args, "--threads-batch") == "8"
    assert _arg(args, "--batch-size") == "1024" and _arg(args, "--ubatch-size") == "256"
    assert _arg(args, "--n-cpu-moe") == "12"
    assert _arg(args, "--cpu-mask") == _arg(args, "--cpu-mask-batch") == "0xff"
    assert "--cache-prompt" in args and "--no-cont-batching" in args
    assert _arg(args, "--spec-type") == "ngram-simple" and _arg(args, "--reasoning-budget") == "0"
    assert runtime.environment(config, "llama") == {"GGML_CUDA_DISABLE_GRAPHS": "1"}
    assert runtime.environment(_CONFIG, "llama") == {}


@pytest.mark.parametrize("mmap,mlock,mode", [("on", "on", "mmap+mlock"), ("off", "on", "mlock"),
                                             ("on", "off", "mmap"), ("off", "off", "none")])
def test_llama_loading_modes(mmap, mlock, mode):
    tuning = dict(mmap=mmap, mlock=mlock, prompt_cache="off", continuous_batching="on")
    args = runtime.arguments(_CONFIG.updated(dict(tuning=tuning)), "llama", "cpu")
    assert _arg(args, "--load-mode") == mode and "--no-cache-prompt" in args and "--cont-batching" in args
    assert "--mmap" not in args and "--mlock" not in args


@pytest.mark.parametrize("device", ["vulkan", "rocm", "metal", "cuda"])
def test_llama_fit_reserve(device):
    config = _CONFIG.updated(dict(tuning=dict(gpu_reserve_mb=1024, kv_offload="on")))
    args = runtime.arguments(config, "llama", device)
    assert _arg(args, "--fit") == "on" and _arg(args, "--fit-target") == "1024" and "--kv-offload" in args
    assert runtime.environment(config, "llama") == {}
    with pytest.raises(ProviderError):
        config = _CONFIG.updated(dict(preset="qwen4-35b-a3b", tuning=dict(gpu_reserve_mb=1024, cpu_moe=2)))
        runtime.arguments(config, "llama", device)


def test_linux_numa(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    config = _CONFIG.updated(dict(tuning=dict(numa="isolate")))
    assert _arg(runtime.arguments(config, "llama", "cpu"), "--numa") == "isolate"


@pytest.mark.parametrize("engine,device,tuning", [("llama", "cpu", {"kv_offload": "on"}),
                                                  ("llama", "vulkan", {"cuda_graphs": "off"}),
                                                  ("vllm", "cuda", {"kv_bits": 4}),
                                                  ("mlx", "metal", {"kv_bits": 4, "prefix_cache": "on"}),
                                                  ("llama", "cuda", {"argv": "SECRET"}),
                                                  ("llama", "cuda", {"kv_k": "--model"})])
def test_no_inapplicable_or_unchecked_options(engine, device, tuning):
    with pytest.raises(ProviderError) as exc:
        runtime.arguments(Config(mode="managed", tuning=tuning), engine, device)
    assert "SECRET" not in str(exc.value) and "--model" not in str(exc.value)


@pytest.mark.parametrize("bits", [4, 8])
def test_mlx_uniform_kv_and_context_guard(bits):
    config = _CONFIG.updated(dict(tuning=dict(kv_bits=bits)))
    args = runtime.arguments(config, "mlx", "metal")
    assert _arg(args, "--kv-bits") == str(bits) and _arg(args, "--kv-quant-scheme") == "uniform"
    assert _arg(args, "--max-kv-size") == "4097"
    assert runtime.environment(config, "mlx") == {"APC_ENABLED": "0", "APC_DISK_ENABLED": "0"}
    health = dict(configured_context_limit=4097, effective_context_limit=4097, continuous_batching_enabled=True)
    assert runtime.mlx_limits(config, health) == {"context": 4097, "continuous_batching": "on"}
    for change in (dict(loaded_context_size=4096), dict(effective_context_limit=None), dict(continuous_batching_enabled=1)):
        with pytest.raises(ProviderError):
            runtime.mlx_limits(config, dict(health, **change))
    with pytest.raises(ProviderError):
        runtime.mlx_limits(_CONFIG.updated(dict(tuning=dict(prefix_cache="on"))), dict(health, apc_enabled=False))


@pytest.mark.parametrize("cache,flag", [("on", "--enable-prefix-caching"), ("off", "--no-enable-prefix-caching")])
def test_vllm_cache(cache, flag):
    config = _CONFIG.updated(dict(tuning=dict(prefix_cache=cache, gpu_memory_percent=87, kv_dtype="fp8")))
    args = runtime.arguments(config, "vllm", "cuda")
    assert flag in args and _arg(args, "--gpu-memory-utilization") == "0.87" and _arg(args, "--kv-cache-dtype") == "fp8"
    assert _arg(args, "--max-model-len") == "4097"


@pytest.mark.parametrize("limit", [None, False, 4097.0, 4096, 8194, "4097"])
def test_slot_limit_is_not_total_or_inferred(limit):
    props = dict(total_slots=2, default_generation_settings=dict(n_ctx=limit))
    with pytest.raises(ProviderError):
        runtime.llama_limits(_CONFIG, {}, props)
    props["default_generation_settings"]["n_ctx"] = 4097
    with pytest.raises(ProviderError):
        runtime.llama_limits(_CONFIG, {"meta": {"n_ctx": limit}}, props)
    with pytest.raises(ProviderError):
        runtime.vllm_limits(_CONFIG, {"max_model_len": limit})


@pytest.mark.parametrize("counts", ["42/41", "0/0", "0/42", "1/1234567", "1/SECRET"])
def test_invalid_or_zero_offload_clears_previous_gpu_proof(counts):
    proof = Evidence("llama")
    buffer = b"load_tensors: Vulkan0 model buffer size = 100.00 MiB\n"
    proof.drain(io.BytesIO(b"load_tensors: offloaded 41/42 layers to GPU\n" + buffer))
    assert proof.settings() == dict(gpu_layers=41, gpu_layers_total=42)
    proof.drain(io.BytesIO(f"load_tensors: offloaded {counts} layers to GPU\n".encode() + buffer))
    assert proof.accelerator == "unknown" and proof.settings() == {}
    assert "SECRET" not in str(vars(proof))


def test_only_report_bounded_runtime_evidence():
    proof = Evidence("llama")
    proof.drain(io.BytesIO(b"load_tensors: offloaded 9/40 layers to GPU\n"
                           b"load_tensors: ROCm0 model buffer size = 5345.67 MiB\n"
                           b"llama_context: n_batch = 2048\nllama_context: n_ubatch = 512\n"
                           b"llama_context: flash_attn = enabled\nllama_context: n_batch = SECRET\n"
                           b"llama_kv_cache: size = 40.00 MiB (128 cells, 1 layers, 1/1 seqs), "
                           b"K (q8_0): 20.00 MiB, V (f16): 20.00 MiB\n"))
    assert proof.accelerator == "rocm"
    assert proof.settings() == dict(gpu_layers=9, gpu_layers_total=40, batch=2048, ubatch=512,
                                    flash_attention="on", kv_k="q8_0", kv_v="f16")
    assert "SECRET" not in str(vars(proof))
    proof = Evidence("vllm")
    proof.drain(io.BytesIO(b"Initializing a V1 LLM engine with config: path=SECRET, kv_cache_dtype=fp8, "
                           b"device_config=cuda, enable_prefix_caching=False, seed=123\n"))
    assert proof.settings() == dict(kv_dtype="fp8", prefix_cache="off")
    assert proof.accelerator == "unknown" and "SECRET" not in str(vars(proof))
