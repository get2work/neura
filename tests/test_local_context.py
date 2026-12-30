"""Decoder geometry against public model metadata, without downloads or inference."""

from dataclasses import replace

import pytest

from qwen_proxy.local import context, hardware
from qwen_proxy.local.config import Config
from qwen_proxy.local.planning import plan
from qwen_proxy.providers.errors import ProviderError

_CPU = dict(platform="Linux", arch="x86_64", ram_gb=128, ram_available_gb=122, disk_free_gb=250)
_MUSE = Config(mode="managed", engine="llama")
_QWEN = replace(_MUSE, preset="qwen4-35b-a3b")
_NEMO = replace(_MUSE, preset="nemochonk-nano-95b")


@pytest.mark.parametrize("config", [_MUSE, _QWEN, replace(_QWEN, preset="qwen4-35b-uncensored"), _NEMO])
def test_native_is_a_per_model_hard_limit_not_a_runtime_claim(config):
    full = config.updated({"context": 1048576})
    assert context.native(config) == 1048576
    assert hardware.choose(full, _CPU) == "llama"
    assert plan(full, _CPU)["context"] == {
        "native": 1048576, "configured": 1048576, "safe": 1048576, "engine": None,
        "effective": None, "used": None, "remaining": None, "verified": None,
    }
    above = replace(full, context=1048577, memory_override=True)
    result = plan(above, _CPU)
    assert result["suggested"]["context"] == result["context"]["configured"] == above.context
    assert not any(row["eligible"] for row in result["candidates"])
    with pytest.raises(ProviderError) as exc:
        hardware.choose(above, _CPU)
    assert exc.value.code == "local_context"


def test_custom_repository_replaces_geometry_even_when_a_preset_is_selected():
    custom = _MUSE.updated({"model": "example/New-GGUF", "context": 2**21})
    assert context.native(custom) is None
    result = plan(custom, _CPU)
    assert result["context"]["native"] is result["context"]["safe"] is None
    assert result["suggested"]["context"] == result["context"]["configured"] == 2**21
    assert result["candidates"][0]["eligible"] and result["candidates"][0]["architecture"] is None
    known = replace(custom, preset="custom", model=_QWEN.resolve("llama").upper(), quant=_QWEN.llama_quant)
    assert context.native(known) == 1048576
    assert plan(known, _CPU)["candidates"][0]["code"] == "local_context"


@pytest.mark.parametrize("heads,kind", [(32, "MHA"), (4, "GQA"), (1, "MQA")])
def test_attention_cache_uses_kv_not_query_heads_and_independent_precision(heads, kind):
    layout = context.Layout(2**22, "FF", 32, heads, 128, 4096)
    assert layout.attention == kind
    assert layout.cache(1024, 3, {}, "llama").size("FF") == 2 * 1024 * 3 * heads * 128 * 4
    packed = layout.cache(1024, 3, {"kv_k": "q8_0", "kv_v": "q4_0"}, "llama")
    assert packed.size("FF") == 2 * 1024 * 3 * heads * 4 * (34 + 18)


def test_muse_saturates_sliding_layers_only():
    small = plan(_MUSE, _CPU)["breakdown"]
    large = plan(replace(_MUSE, context=16384), _CPU)["breakdown"]
    assert small["kv_cache_gb"] * 2**30 == (13 * 8192 + 39 * (2048 + 512)) * 1024
    assert (large["kv_cache_gb"] - small["kv_cache_gb"]) * 2**30 == 13 * 8192 * 1024
    assert small["index_gb"] == small["recurrent_gb"] == 0


@pytest.mark.parametrize("bits,group_bytes", [(4, 36), (8, 68)])
@pytest.mark.parametrize("tokens", [1024, 8192])
def test_mlx_muse_quantizes_full_but_not_sliding_cache(bits, group_bytes, tokens):
    config = replace(_MUSE, engine="mlx", context=tokens, concurrency=2, tuning={"kv_bits": bits})
    cache = context.layout(config).cache(tokens, 2, config.tuning, "mlx")
    assert cache.full == tokens * 2 * 2 * 4 * group_bytes
    assert cache.sliding == min(tokens, 2048) * 2 * 1024
    assert cache.largest_tensor == max(cache.full, cache.sliding) // 2
    mac = dict(_CPU, platform="Darwin", arch="arm64", metal_available=True)
    result = plan(config, mac)
    assert result["breakdown"]["kv_cache_gb"] * 2**30 == 13 * cache.full + 39 * cache.sliding


@pytest.mark.parametrize("config,kind,full,linear,experts,kv,index", [
    (_QWEN, "GQA", 10, 30, 256, 20, 5), (_NEMO, "MQA", 8, 32, 512, 8, 2),
])
def test_sparse_read_budget_does_not_truncate_cache_or_multiply_recurrent_state(
        config, kind, full, linear, experts, kv, index):
    result = plan(config, _CPU)
    arch = result["candidates"][0]["architecture"]
    assert (arch["attention"], arch["full_layers"], arch["linear_layers"]) == (kind, full, linear)
    assert arch["experts"] == experts > arch["active_experts"]
    base = result["breakdown"]
    large = plan(replace(config, context=1048576), _CPU)["breakdown"]
    assert large["kv_cache_gb"] == kv and large["index_gb"] == index
    assert large["recurrent_gb"] == base["recurrent_gb"] > 0
    parallel = plan(replace(config, concurrency=2), _CPU)["breakdown"]
    for key in ("kv_cache_gb", "index_gb", "recurrent_gb"):
        assert parallel[key] == 2 * base[key]
    assert parallel["weights_gb"] == large["weights_gb"] == base["weights_gb"]


def test_safe_limit_is_an_estimated_boundary_not_a_change_to_context():
    hw = dict(_CPU, ram_available_gb=46)
    config = replace(_QWEN, context=1048576, profile="context", memory_override=True)
    result = plan(config, hw)
    safe = result["context"]["safe"]
    assert 8192 < safe < config.context == result["suggested"]["context"]
    for length, fits in [(safe, True), (safe + 1, False)]:
        trial = replace(config, context=length, memory_override=False)
        assert plan(trial, hw)["candidates"][0]["eligible"] is fits
    packed = replace(config, tuning={"kv_k": "q8_0", "kv_v": "q4_0", "flash_attention": "on"})
    assert plan(packed, hw)["context"]["safe"] > safe
    assert plan(replace(config, concurrency=2), hw)["context"]["safe"] < safe
    assert plan(config, dict(_CPU, ram_available_gb=None, ram_gb=None))["context"]["safe"] is None
