"""No probes, engine installations or inference. Sizes and device discovery are snapshots."""

from copy import deepcopy
from dataclasses import replace

import pytest

from qwen_proxy.local import hardware
from qwen_proxy.local.compatibility import meets, minimum
from qwen_proxy.local.config import Config, presets
from qwen_proxy.local.planning import plan
from qwen_proxy.providers.errors import ProviderError

_MUSE = Config(mode="managed")
_QWEN = replace(_MUSE, preset="qwen4-35b-a3b")
_NEMO = replace(_MUSE, preset="nemochonk-nano-95b")
_CPU = dict(platform="Linux", arch="x86_64", ram_gb=64, ram_available_gb=60, disk_free_gb=250)
_MAC = dict(_CPU, platform="Darwin", arch="arm64", gpu="Apple M5 Pro", unified=True,
            gpu_vendor="apple", metal_available=True)
_RTX = dict(_CPU, platform="Windows", ram_gb=32, ram_available_gb=28, gpu="NVIDIA GeForce RTX 4070 Ti",
            gpu_vendor="nvidia", vram_gb=12, vram_available_gb=10, cuda_available=True, vulkan_available=True)
_H100 = dict(_CPU, gpu_vendor="nvidia", vram_gb=80, vram_available_gb=78, cuda_available=True)


def _rows(config, machine):
    return plan(config, machine)["candidates"]


def _eligible(config, machine):
    rows = _rows(config, machine)
    assert rows[0]["recommended"] == rows[0]["eligible"] and not any(r["recommended"] for r in rows[1:])
    assert rows == sorted(rows, key=lambda r: not r["eligible"])
    return [(r["engine"], r["accelerator"]) for r in rows if r["eligible"]]


def test_muse_features_are_independent_and_do_not_raise_other_floors():
    assert minimum("llama") == minimum("llama", _MUSE) == "b13368"
    for key in ("vision", "tools", "structured"):
        enabled = replace(_MUSE, **{"tools": False, key: True})
        assert _rows(enabled, _CPU)[0]["minimum"] == "b13810"
    assert _rows(replace(_MUSE, tools=False), _CPU)[0]["minimum"] == "b13368"
    # Upstream #33626 (74e7f446, included in b13368) registers Qwen4Moe as qwen4exp.
    for preset in ("qwen4-35b-a3b", "qwen4-35b-uncensored"):
        assert minimum("llama", replace(_QWEN, preset=preset), tools=True, structured=True) == "b13368"
    assert minimum("llama", _NEMO) == "b13737"
    assert minimum("mlx", _QWEN) == "0.8.6"
    assert minimum("vllm", _QWEN) == "0.36.0"
    assert minimum("vllm", _MUSE) == "0.35.0"
    assert minimum("llama", replace(_MUSE, model="org/model.v1-GGUF"), tools=True) == "b13368"
    custom = Config(mode="managed", preset="custom", model=_MUSE.resolve("llama").lower(), quant=_MUSE.llama_quant)
    assert minimum("llama", custom, structured=True) == "b13810"
    assert _rows(custom, _CPU)[0]["weights_gb"] == _rows(_MUSE, _CPU)[0]["weights_gb"]


@pytest.mark.parametrize("engine,version,floor,expected", [
    ("llama", "b9999", "b13368", False), ("llama", "b10000", "b9999", True),
    ("llama", "b13810", "b13810", True), ("llama", "13810", "b13810", False),
    ("mlx", "0.8.6.post1", "0.8.6", True), ("mlx", "0.8.6", "0.8.6.post0", False),
    ("mlx", "0.10.0", "0.8.6", True), ("mlx", "0.8.6rc1", "0.8.6", False),
    ("vllm", "0.36", "0.36.0", True), ("vllm", "0.9.9", "0.36.0", False),
    ("vllm", "0.36.0", "", False), ("mlx", "", "", False),
])
def test_numeric_release_ordering(engine, version, floor, expected):
    assert meets(engine, version, floor) is expected


def test_m5_plan_is_pure_and_only_verification_can_make_it_ready():
    hw = dict(_MAC, installed_engines={"mlx": "0.8.6"}, engine_status={"mlx": "installed"})
    original = deepcopy(hw)
    result = plan(_QWEN, hw)
    assert result == plan(_QWEN, hw) and hw == original
    assert set(result) == {"candidates", "breakdown", "warnings", "suggested", "context", "profile", "tuning_schema"}
    assert _eligible(_QWEN, hw) == [("mlx", "metal"), ("llama", "metal"), ("llama", "cpu")]
    first, second = result["candidates"][:2]
    assert first["installed"] and first["compatible"] and first["status"] == "installable"
    assert not second["installed"] and second["installable"] and first["repo"] != second["repo"]
    assert all(r["status"] != "ready" and r["reason"] for r in result["candidates"])
    assert first["format"] == "MLX" and 29 < first["weights_gb"] < 31
    assert second["format"] == "GGUF" and 32 < second["weights_gb"] < 34
    assert any("confirmation" in note for note in result["warnings"])
    assert hardware.choose(_QWEN, hw) == "mlx"
    assert _eligible(_NEMO, hw)[0] == ("llama", "metal")
    assert _eligible(_QWEN, dict(hw, metal_available=False)) == [("llama", "cpu")]
    assert _eligible(replace(_QWEN, preset="qwen4-35b-uncensored"), hw)[0] == ("llama", "metal")


@pytest.mark.parametrize("config,hw,expected", [
    (_QWEN, dict(_MAC, installed_engines={"mlx": "0.8.5"}), "update_required"),
    (_MUSE, dict(_CPU, installed_versions={"llama": "b13368"}, engine_status={"llama": "installed"}), "update_required"),
    (_MUSE, dict(_CPU, engine_status={"llama": "incomplete"}), "repair_required"),
    (_MUSE, dict(_CPU, installed_engines={"llama": "b9999"}, engine_status={"llama": "outdated"}), "update_required"),
])
def test_reinstallable_engine_is_not_ready_or_incompatible(config, hw, expected):
    result = plan(config, hw)
    row = result["candidates"][0]
    assert row["eligible"] and row["compatible"] and row["installable"]
    assert row["status"] == expected and row["code"] == "local_build"
    assert row["installed"] == (expected == "update_required")
    assert row["reason"] in result["warnings"]


def test_flow_z13_shared_gpu_memory_is_not_added_to_ram():
    hw = dict(_CPU, platform="Windows", cpu="Ryzen AI MAX+ 395", gpu_vendor="amd", gpu="Radeon 8060S",
              ram_gb=128, ram_available_gb=124, vram_gb=96, unified=True, vulkan_available=True, rocm_available=True)
    assert _eligible(_NEMO, hw) == [("llama", "vulkan"), ("llama", "cpu")]
    gpu, cpu = _rows(_NEMO, hw)[:2]
    assert gpu["available_gb"] == cpu["available_gb"] < 128
    assert not _eligible(_NEMO, dict(hw, ram_available_gb=32))
    assert _eligible(_MUSE, dict(hw, gpu_vendor="intel"))[0] == ("llama", "vulkan")


def test_strix_halo_target_belongs_to_first_llama_vulkan_choice_only():
    gpu = dict(vendor="amd", unified=True, name="AMD Radeon(TM) 8060S Graphics", runtimes=["vulkan"])
    hw = dict(_CPU, platform="Windows", cpu="AMD RYZEN AI MAX+ 395 w/ Radeon 8060S", gpu_devices=[gpu],
              vulkan_available=True, physical_cores=16, logical_cores=32, ram_gb=128, ram_available_gb=105)
    result = plan(_QWEN, hw)
    first = result["candidates"][0]
    assert first["eligible"] and first["accelerator"] == "vulkan" and result["tuning_target"] == "strix_halo_395"
    assert first["allocation"]["shared"] and first["available_gb"] == first["allocation"]["ram_budget_gb"]
    assert "tuning_target" not in plan(replace(_QWEN, accelerator="cpu"), hw)
    assert "tuning_target" not in plan(_QWEN, dict(hw, platform="Linux"))
    discrete = dict(gpu, name="Radeon RX 7900", unified=False, vram_gb=24, vram_available_gb=20)
    for devices in ([dict(gpu, name="Radeon 8050S"), gpu], [gpu, discrete], [discrete, gpu], [gpu, gpu]):
        assert "tuning_target" not in plan(_QWEN, dict(hw, gpu_devices=devices))


def test_discrete_card_can_offload_but_forcing_all_layers_or_cpu_does_not_fit():
    result = plan(_QWEN, _RTX)
    assert _eligible(_QWEN, _RTX) == [("llama", "cuda"), ("llama", "vulkan")]
    assert any("CPU offload" in note for note in result["warnings"])
    row = result["candidates"][0]
    assert 32 < row["estimated_gb"] < row["available_gb"] < 38
    for layers in (0, 1, 999):
        forced = replace(_QWEN, gpu_layers=layers)
        assert not _eligible(forced, _RTX)
        with pytest.raises(ProviderError) as exc:
            hardware.choose(forced, _RTX)
        assert exc.value.code == "local_memory"
    assert _eligible(_MUSE, dict(_RTX, cuda_available=False))[0] == ("llama", "vulkan")
    assert _eligible(_MUSE, dict(_RTX, vram_available_gb=0)) == [("llama", "cpu")]
    assert not _eligible(_MUSE, dict(_H100, ram_available_gb=0))


def test_linux_uses_one_cuda_device_and_managed_model_format():
    gpu = dict(vendor="nvidia", runtimes=["cuda"], vram_gb=80, vram_available_gb=75, unified=False)
    hw = dict(_H100, gpu_devices=[gpu, gpu])
    assert _eligible(_MUSE, hw) == [("vllm", "cuda"), ("llama", "cuda"), ("llama", "cpu")]
    assert _eligible(_QWEN, hw)[0] == ("llama", "cuda")
    assert _rows(replace(_QWEN, engine="vllm"), hw)[0]["code"] == "local_memory"
    assert _eligible(_MUSE, dict(_H100, vram_available_gb=12))[0] == ("llama", "cuda")
    tight = dict(_H100, vram_available_gb=70)
    assert _eligible(_MUSE, tight)[0] == ("llama", "cuda")
    assert _eligible(replace(_MUSE, concurrency=4), tight)[0] == ("vllm", "cuda")
    nemo = replace(_NEMO, engine="vllm", memory_override=True)
    blocked = _rows(nemo, hw)[0]
    assert not _eligible(nemo, hw) and blocked["status"] == "incompatible"
    assert blocked["code"] == "local_format" and "fork" in blocked["reason"]
    assert _eligible(_NEMO, hw)[0] == ("llama", "cuda")


def test_linux_requires_runtime_evidence_and_respects_explicit_selection():
    hw = dict(_CPU, gpu_vendor="amd", gpu="Radeon RX", vram_gb=16, rocm_available=True, vulkan_available=True)
    assert _eligible(_MUSE, hw) == [("llama", "rocm"), ("llama", "vulkan"), ("llama", "cpu")]
    assert _eligible(replace(_MUSE, accelerator="vulkan"), hw) == [("llama", "vulkan")]
    assert _eligible(_MUSE, dict(hw, rocm_available=False))[0] == ("llama", "vulkan")
    assert _eligible(_MUSE, dict(_CPU, gpu_vendor="nvidia", gpu="H100")) == [("llama", "cpu")]
    assert _eligible(replace(_MUSE, accelerator="cpu"), _H100) == [("llama", "cpu")]
    assert _eligible(replace(_MUSE, engine="llama"), _H100)[0] == ("llama", "cuda")
    config = replace(_MUSE, accelerator="cuda", memory_override=True)
    assert not _eligible(config, hw) and _rows(config, hw)[0]["code"] == "local_accelerator"


@pytest.mark.parametrize("config", [Config(), Config(mode="external", model="my.id")])
def test_off_and_external_no_plan(config):
    result = plan(config, {})
    assert result["candidates"] == result["warnings"] == [] and result["breakdown"] == {}


def test_non_overridable_constraints():
    config = replace(_QWEN, memory_override=True)
    for hw, code in ((dict(_CPU, disk_free_gb=2), "local_disk"), (dict(_CPU, arch="i686"), "local_architecture"),
                     (dict(_CPU, engine_status={"llama": "incompatible"}), "local_build")):
        assert not _eligible(config, hw) and _rows(config, hw)[0]["code"] == code
    bad = replace(config, engine="mlx", model="org/my.v2.GGUF")
    assert not _eligible(bad, _MAC) and _rows(bad, _MAC)[0]["code"] == "local_format"
    missing = replace(config, preset="custom")
    assert not _eligible(missing, _CPU) and _rows(missing, _CPU)[0]["code"] == "local_format"


def test_cache_only_skips_weights_for_matching_engine_not_memory_or_runtime():
    hw = dict(_CPU, disk_free_gb=1, installed_engines={"llama": "b13810"})
    assert not _eligible(_QWEN, hw)
    cached = dict(hw, weights_cached={"llama": True})
    assert _eligible(_QWEN, cached) == [("llama", "cpu")]
    assert _rows(_QWEN, dict(cached, disk_free_gb=0))[0]["code"] == "local_disk"
    assert _rows(_QWEN, dict(cached, installed_engines={}))[0]["code"] == "local_disk"
    assert _rows(_QWEN, dict(hw, weights_cached={"mlx": True}))[0]["code"] == "local_disk"
    tight = dict(cached, ram_available_gb=32)
    assert _rows(_QWEN, tight)[0]["code"] == "local_memory"
    assert not plan(_QWEN, tight)["suggested"]["quant"]  # New weights would not fit on disk.


def test_custom_repository_and_unknowns_do_not_inherit_the_preset_budget():
    config = _MUSE.updated({"model": "example/Small.1.5-GGUF"})
    result = plan(config, dict(_MAC, ram_gb=None, ram_available_gb=None, disk_free_gb=None))
    first = result["candidates"][0]
    assert first["repo"] == config.model and first["engine"] == "llama"
    assert first["estimated_gb"] is first["weights_gb"] is first["available_gb"] is None
    assert "unknown" in " ".join(result["warnings"]).lower()
    assert _eligible(replace(config, model="org/Model.v2.MLX"), _MAC) == [("mlx", "metal")]
    assert _eligible(replace(config, model="org/Model.v2.safetensors"), _H100) == [("vllm", "cuda")]
    assert _eligible(replace(config, model=_QWEN.resolve("vllm")), dict(_H100, vram_gb=160, vram_available_gb=150)) == [
        ("vllm", "cuda")]


def test_breakdown_covers_slots_context_and_bf16_vision_projector():
    # Below the sliding window all 52 layers grow linearly.
    short = replace(_MUSE, context=1024)
    base = plan(short, _CPU)["breakdown"]
    result = plan(replace(short, vision=True, concurrency=2, context=short.context * 2), _CPU)
    large = result["breakdown"]
    assert large["kv_cache_gb"] == pytest.approx(base["kv_cache_gb"] * 4, abs=.02)
    assert large["buffers_gb"] > base["buffers_gb"] > 0 and large["os_reserve_gb"] > 0
    assert base["vision_gb"] == 0 and large["vision_gb"] >= 3.59
    assert result["candidates"][0]["estimated_gb"] == pytest.approx(sum(large.values()) - large["os_reserve_gb"])
    assert large["weights_gb"] == base["weights_gb"]


def test_memory_override_is_opt_in_and_suggestions_fit_without_it():
    high = replace(_MUSE, engine="llama", context=262144, concurrency=8)
    # With SWA, the full request fits in 56 GiB; restrict the free desktop budget.
    hw = dict(_CPU, ram_available_gb=20)
    result = plan(high, hw)
    assert result["candidates"][0]["code"] == "local_memory" and not _eligible(high, hw)
    suggestion = result["suggested"]
    assert high.max_tokens <= suggestion["context"] < high.context and suggestion["concurrency"] == 1
    assert _eligible(high.updated(suggestion), hw)
    override = replace(high, memory_override=True)
    assert _eligible(override, hw)
    assert any("override" in note for note in plan(override, hw)["warnings"])


def test_auto_reduces_qwen4_context_on_mlx_before_considering_gguf():
    hw = dict(_MAC, ram_available_gb=53)
    config = replace(_QWEN, context=1048576)
    result = plan(config, hw)
    first = result["candidates"][0]
    assert first["engine"] == "mlx" and first["code"] == "local_memory" and not first["eligible"]
    assert result["context"]["configured"] == config.context == 1048576
    safe = result["context"]["safe"]
    assert safe == 710524
    trial = config.updated(result["suggested"])
    assert trial == replace(config, context=safe)
    assert hardware.choose(trial, hw) == "mlx"
    assert not _eligible(replace(trial, context=safe + 1), hw)
    assert not any("GGUF" in note or "llama.cpp" in note for note in result["warnings"])


def test_alternate_quant_is_only_suggested_and_does_not_mask_the_original_failure():
    hw = dict(_MAC, ram_gb=32, ram_available_gb=28)
    result = plan(_QWEN, hw)
    assert not _eligible(_QWEN, hw)
    quant = result["suggested"]["quant"]
    assert quant and quant != _QWEN.llama_quant
    assert any("MLX" in note and "llama.cpp" in note and "GGUF" in note and quant in note
               for note in result["warnings"])
    assert any("quality" in note and "approval" in note for note in result["warnings"])
    assert not any("No estimated fit" in note for note in result["warnings"])
    trial = _QWEN.updated(result["suggested"])
    assert _eligible(trial, hw)[0] == ("llama", "metal")
    assert _rows(trial, hw)[0]["weights_gb"] < _rows(_QWEN, hw)[0]["weights_gb"]
    assert _QWEN.quant == ""


def test_auto_can_suggest_the_default_gguf_if_mlx_exceeds_the_metal_budget():
    hw = dict(_MAC, ram_available_gb=53, metal_working_set_gb=24)
    config = replace(_QWEN, context=1048576)
    result = plan(config, hw)
    assert result["context"]["safe"] == 0
    trial = config.updated(result["suggested"])
    assert config.max_tokens <= trial.context < config.context and trial.quant == config.quant
    assert hardware.choose(trial, hw) == "llama"
    assert any("MLX" in note and "llama.cpp" in note and trial.llama_quant in note for note in result["warnings"])


def test_no_gguf_rescue_for_explicit_mlx_pinned_revision_or_when_nothing_fits():
    pinned = replace(_QWEN, revision="a" * 40)
    for config, free in [(replace(_QWEN, engine="mlx"), 28), (pinned, 28), (_QWEN, 12)]:
        result = plan(config, dict(_MAC, ram_available_gb=free))
        assert result["context"]["safe"] == 0 and config.updated(result["suggested"]) == config
        assert any("No estimated fit" in note for note in result["warnings"])
        assert not any("GGUF" in note or "llama.cpp" in note for note in result["warnings"])


def test_every_published_gguf_quant_has_a_size_including_shards():
    for preset in presets():
        for quant in preset["quants"]:
            config = _MUSE.updated({"preset": preset["id"], "quant": quant})
            row = _rows(config, _MAC)[0]
            assert row["engine"] == "llama" and row["estimated_gb"] > row["weights_gb"] > 0


@pytest.mark.parametrize("profile,expected", [
    ("auto", {"threads": 12}), ("balanced", {"batch": 1024}), ("quality", {"kv_k": "f16", "kv_v": "f16"}),
    ("speed", {"flash_attention": "on"}), ("context", {"ubatch": 128}), ("power", {"threads": 6}),
    ("throughput", {"continuous_batching": "on"}), ("custom", {}),
])
def test_profiles_are_opt_in_and_preserve_explicit_choices(profile, expected):
    config = _MUSE.updated(dict(profile=profile, vision=True, structured=True, tuning={"mmap": "off"}))
    hw = dict(_CPU, physical_cores=12)
    result = plan(config, hw)
    assert result["profile"] == profile and "gpu_reserve_mb" not in result["tuning_schema"]
    suggestion = result["suggested"]
    assert expected.items() <= suggestion["tuning"].items()
    assert suggestion["tuning"].keys() <= result["tuning_schema"].keys()
    assert config.tuning == {"mmap": "off"} and suggestion["tuning"]["mmap"] == "off"
    trial = config.updated(suggestion)
    assert trial.tools and trial.vision and trial.structured and trial.quant == config.quant
    assert trial.context == (result["context"]["safe"] if profile == "context" else config.context)
    assert trial.concurrency == (2 if profile == "throughput" else 1)
    assert hardware.choose(trial, hw) == "llama"
    if profile == "custom":
        assert trial == config


def test_cpu_moe_and_gpu_cache_are_distinct_from_general_layer_offload():
    hw = dict(_RTX, ram_gb=64, ram_available_gb=60, physical_cores=16, gpu_budget_gb=9)
    config = replace(_QWEN, accelerator="cuda", context=65536)
    row = _rows(config, hw)[0]
    split = row["allocation"]
    assert row["eligible"] and 0 < split["gpu_layers"] < 40
    assert 0 < split["gpu_gb"] <= split["gpu_budget_gb"] == 9
    assert 0 < split["ram_gb"] <= split["ram_budget_gb"] < 64
    assert split["ram_gb"] + split["gpu_gb"] == pytest.approx(row["estimated_gb"], abs=0.001)
    reduced = config.updated({"tuning": {"gpu_reserve_mb": 2048}})
    assert _rows(reduced, hw)[0]["allocation"]["gpu_layers"] < split["gpu_layers"]
    forced = replace(config, gpu_layers=8)
    placements = [_rows(forced.updated({"tuning": t}), hw)[0]["allocation"] for t in (
        {}, {"cpu_moe": 32}, {"cpu_moe": 40}, {"cpu_moe": 40, "kv_offload": "off"})]
    assert placements[0] == placements[1]
    assert placements[1]["gpu_gb"] > placements[2]["gpu_gb"] > placements[3]["gpu_gb"]
    assert placements[1]["ram_gb"] < placements[2]["ram_gb"] < placements[3]["ram_gb"]
    assert not _eligible(replace(config, gpu_layers=40), hw)
    assert not _eligible(config, dict(hw, vram_available_gb=1))


def test_integrated_gpu_budget_does_not_reduce_whole_host_ram_or_add_another_pool():
    hw = dict(_CPU, platform="Windows", gpu_vendor="amd", gpu="Radeon 8060S", vulkan_available=True,
              ram_gb=128, ram_available_gb=124, unified=True, gpu_budget_gb=32, max_allocation_gb=4)
    row = _rows(_NEMO, hw)[0]
    split = row["allocation"]
    assert row["eligible"] and split["shared"] and split["gpu_gb"] <= 32
    assert split["ram_gb"] == pytest.approx(row["estimated_gb"], abs=.001)
    assert row["available_gb"] == split["ram_budget_gb"] < 128
    assert not _eligible(replace(_NEMO, gpu_layers=40), hw)
    mac = dict(_MAC, metal_working_set_gb=24)
    assert _eligible(_QWEN, mac)[0] == ("llama", "metal")
    assert _rows(_QWEN, mac)[0]["allocation"]["gpu_gb"] <= 24
    assert not _eligible(replace(_QWEN, engine="mlx"), mac)
    large = replace(_QWEN, engine="llama", context=262144, accelerator="metal")
    assert not _eligible(large, dict(_MAC, max_allocation_gb=.2))
    assert _eligible(replace(large, tuning={"kv_offload": "off"}), dict(_MAC, max_allocation_gb=.2))


def test_reject_unsupported_tuning_even_with_override_and_budget_actual_projector():
    unsupported = replace(_MUSE, tuning={"cpu_moe": 8}, memory_override=True)
    assert not _eligible(unsupported, _RTX)
    assert _rows(unsupported, _RTX)[0]["code"] == "invalid_settings"
    enabled = replace(_MUSE, vision=True)
    default = plan(enabled, _CPU)["breakdown"]
    packed = plan(enabled.updated({"projector": "q4_k_m"}), _CPU)["breakdown"]
    assert default["vision_gb"] > packed["vision_gb"] > 1
    assert not _eligible(replace(enabled, projector="f32", memory_override=True), _CPU)
    exact = replace(enabled, model_file="Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf")
    assert plan(exact, _CPU)["breakdown"]["weights_gb"] == default["weights_gb"]
    assert not _eligible(exact, dict(_CPU, disk_free_gb=5))
    assert plan(replace(exact, model="example/other-GGUF"), _CPU)["context"]["safe"] is None


def test_only_matching_measured_settings_outrank_static_defaults():
    from qwen_proxy.local import results

    hw = dict(_RTX, ram_gb=64, ram_available_gb=60, installed_engines={"llama": "b13810"})
    assert _eligible(_MUSE, hw)[0] == ("llama", "cuda")
    actual = replace(_MUSE, engine="llama", accelerator="vulkan")
    sample = dict(engine="llama", accelerator="vulkan", version="b13810", quant=_MUSE.llama_quant,
                  context=_MUSE.context, id="example", metrics={"generation_tps": 20}, stale=False,
                  validated=True, settings=results._runtime(actual))
    measured = dict(hw, benchmarks=[sample])
    assert _eligible(_MUSE, measured)[0] == ("llama", "vulkan")
    for change in [dict(stale=True), dict(validated=False), dict(context=1024), dict(quant="Q8_0"),
                   dict(workload=999), dict(objective="throughput"), dict(metrics={"generation_tps": 20, "parallel": 2}),
                   dict(version="b9999"), dict(metrics={"generation_tps": float("nan")}),
                   dict(settings=dict(sample["settings"], vision=True)), dict(settings={}),
                   dict(settings=dict(sample["settings"], tuning={"batch": 16}))]:
        assert _eligible(_MUSE, dict(hw, benchmarks=[dict(sample, **change)]))[0] == ("llama", "cuda")
    assert _eligible(_MUSE, dict(measured, vulkan_available=False))[0] == ("llama", "cuda")
    assert plan(_MUSE, measured)["context"]["verified"] is None
    retained = dict(sample, metrics={"verified_context": 7901, "retained": True})
    limits = plan(_MUSE, dict(hw, benchmarks=[sample, retained]))["context"]
    assert limits["verified"] == 7901 and limits["effective"] is None


def test_runtime_specific_budget_and_single_allocation_not_pooled_or_inherited():
    gpu = dict(vendor="nvidia", runtimes=["cuda", "vulkan"], vram_gb=12, vram_available_gb=10,
               gpu_budget_gb=0, runtime_limits={"cuda": {"gpu_budget_gb": 8}, "vulkan": {"gpu_budget_gb": 0}})
    hw = dict(_RTX, ram_gb=64, ram_available_gb=60, gpu_devices=[gpu])
    assert _eligible(_QWEN, hw) == [("llama", "cuda"), ("llama", "cpu")]
    assert _rows(_QWEN, hw)[0]["allocation"]["gpu_budget_gb"] == 8
    # 8 GiB of room does not guarantee one stacked projection can be allocated.
    forced = replace(_QWEN, accelerator="cuda", gpu_layers=4)
    limited = dict(_RTX, ram_gb=64, ram_available_gb=60, gpu_budget_gb=8, max_allocation_gb=.1)
    assert not _eligible(forced, limited)
    assert _eligible(replace(forced, tuning={"cpu_moe": 40}), limited)


def test_throughput_profile_ranks_matching_parallel_trials_only():
    from qwen_proxy.local import results

    config = replace(_MUSE, profile="throughput", concurrency=2)
    hw = dict(_RTX, installed_engines={"llama": "b13810"})
    current = dict(engine="llama", version="b13810", quant=config.llama_quant, repo=config.resolve("llama"))

    def sample(accelerator, parallel, score):
        trial = replace(config, engine="llama", accelerator=accelerator)
        metrics = dict(throughput_tps=score, parallel=parallel, retained=None)
        return dict(results.record(current, config, "cuda", trial, "throughput", False, metrics, True), stale=False)

    hw["benchmarks"] = [sample("cpu", 1, 1000), sample("cuda", 2, 30), sample("vulkan", 2, 40)]
    result = plan(config, hw)
    assert result["candidates"][0]["accelerator"] == "vulkan"
    assert result["candidates"][0]["benchmark"]["score"] == 40
    assert config.updated(result["suggested"]) == config


@pytest.mark.parametrize("engine", ["auto", "mlx"])
def test_qwen4_mlx_cache_bits_never_recommended_even_with_override(engine):
    for config in (_QWEN, replace(_MUSE, model=_QWEN.resolve("mlx").upper())):
        trial = replace(config, engine=engine, accelerator="metal", memory_override=True, tuning={"kv_bits": 4})
        result = plan(trial, _MAC)
        assert not _eligible(trial, _MAC)
        mlx = next(row for row in result["candidates"] if row["engine"] == "mlx")
        assert mlx["code"] == "invalid_settings" and not mlx["compatible"] and mlx["estimated_gb"] is None
        assert "kv_bits" not in result["tuning_schema"] and "kv_bits" not in result["suggested"]["tuning"]
        assert trial.tuning == {"kv_bits": 4}


def test_mlx_and_vllm_estimated_cache_precision_and_utilization_are_explicit():
    for engine, hw, setting in [("mlx", _MAC, {"kv_bits": 4}), ("vllm", _H100, {"kv_dtype": "fp8"})]:
        config = replace(_MUSE, engine=engine)
        normal = plan(config, hw)["breakdown"]
        packed = plan(config.updated({"tuning": setting}), hw)["breakdown"]
        assert packed["weights_gb"] == normal["weights_gb"]
        assert packed["kv_cache_gb"] < normal["kv_cache_gb"]
    assert not _eligible(replace(_MUSE, engine="vllm", tuning={"gpu_memory_percent": 50}), _H100)
