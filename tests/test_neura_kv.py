"""Opt-in llama.cpp precision trials, startup evidence and saved recommendations."""

import io
from dataclasses import replace
from types import SimpleNamespace

import pytest

from qwen_proxy.local import benchmark, fit_search, optimizer, quality, results, runtime_options
from qwen_proxy.local.evidence import Evidence
from qwen_proxy.providers.errors import ProviderError
from test_neura_optimizer import _FLOW, _HOST, _LLAMA, _LONG, _MLX, _VLLM

_PAIRS = [("f16", "f16"), ("q8_0", "q8_0"), ("q8_0", "q4_0"), ("q4_0", "q4_0")]
_BASE = replace(_LONG, context=131072, max_tokens=1024)
_TRIAL = replace(_BASE, tuning=dict(kv_k="q8_0", kv_v="q4_0", flash_attention="on"))
_CURRENT = results.identity(_BASE, _FLOW, "llama", SimpleNamespace(version="b13810", revision="a" * 40))


@pytest.mark.parametrize("base,host", [(_LONG, _FLOW), (_LLAMA, _HOST), (_TRIAL, _FLOW)])
def test_only_opt_in_changes_precision_and_keeps_the_normal_tail(base, host):
    normal = optimizer.variants(base, host, gpu_layers_total=41)
    assert optimizer.variants(base, host, gpu_layers_total=41, tune_kv=False) == normal
    assert all(base.tuning.items() <= trial.tuning.items() for trial in normal)
    trials = optimizer.variants(base, host, gpu_layers_total=41, tune_kv=True)
    assert trials[0] == base and len(trials) == len(set(trials)) == optimizer.MAX_TRIALS
    changed = [trial for trial in trials if trial not in normal]
    assert trials == [base, *changed, *normal[1:len(trials) - len(changed)]]
    assert [(t.tuning["kv_k"], t.tuning["kv_v"]) for t in changed] == [
        p for p in _PAIRS if p != (base.tuning.get("kv_k"), base.tuning.get("kv_v"))]
    for trial in trials:
        assert optimizer.valid_change(base, trial, tune_kv=True)
        assert optimizer.valid_change(base, trial) == (trial in normal)
        assert fit_search._estimate(trial, host) >= trial.context
    for trial in changed:
        args = runtime_options.arguments(trial, trial.engine, trial.accelerator)
        assert args[args.index("--cache-type-k") + 1] == trial.tuning["kv_k"]
        assert args[args.index("--cache-type-v") + 1] == trial.tuning["kv_v"]
        if trial.tuning["kv_v"] != "f16":
            assert args[args.index("--flash-attn") + 1] == "on"
        assert trial == replace(base, tuning=trial.tuning)


@pytest.mark.parametrize("value", [1, 0, "true", None, {}, []])
def test_no_coercion_of_kv_consent(value):
    with pytest.raises(ProviderError):
        optimizer.variants(_BASE, _FLOW, tune_kv=value)
    assert not optimizer.valid_change(_BASE, _TRIAL, tune_kv=value)
    assert not optimizer.valid_change(_BASE, _BASE, tune_kv=value)


@pytest.mark.parametrize("base", [_MLX, _VLLM, replace(_LLAMA, tuning={"flash_attention": "off"})])
def test_comparison_refused_not_silently_skipped(base):
    with pytest.raises(ProviderError) as exc:
        optimizer.variants(base, _HOST, tune_kv=True)
    assert exc.value.http_status == 400
    assert not optimizer.valid_change(base, base, tune_kv=True)
    assert optimizer.valid_change(base, base)


def test_consent_does_not_allow_other_precision_pairs_or_combining_changes():
    base = replace(_BASE, tuning=dict(_BASE.tuning, threads=4, batch=512, kv_offload="off"))
    trial = replace(base, tuning=dict(base.tuning, **_TRIAL.tuning))
    assert trial in optimizer.variants(base, _FLOW, tune_kv=True)
    assert optimizer.valid_change(base, trial, tune_kv=True)
    for extra in (dict(threads=8), dict(batch=1024), dict(kv_offload="on"), dict(kv_v="f16"),
                  dict(kv_k="q4_0", kv_v="q8_0"), dict(kv_v=True), dict(flash_attention="off")):
        assert not optimizer.valid_change(base, replace(trial, tuning=dict(trial.tuning, **extra)), tune_kv=True)
    assert not optimizer.valid_change(base, replace(trial, gpu_layers=41), tune_kv=True)
    assert not optimizer.valid_change(base, replace(trial, tuning={"kv_k": "q8_0", "kv_v": "q4_0"}), tune_kv=True)


_FLASH = b"llama_context: flash_attn            = enabled\n"
_MAIN = (b"llama_kv_cache: size = 1040.00 MiB (131072 cells,  10 layers,  1/1 seqs), "
         b"K (q8_0):  680.00 MiB, V (q4_0):  360.00 MiB\n")
_INDEX = (b"llama_kv_cache: size =  340.00 MiB (131072 cells,  10 layers,  1/1 seqs), "
          b"K (q8_0):  340.00 MiB, V (q4_0):    0.00 MiB\n")


def _evidence(log):
    proof = Evidence("llama")
    proof.drain(io.BytesIO(log))
    return proof.settings()


def test_b13368_hybrid_requires_real_k_and_v_and_confirmed_flash():
    effective = _evidence(_FLASH + _MAIN + _INDEX)
    assert effective == _TRIAL.tuning and runtime_options.kv_confirmed(_BASE, _TRIAL, effective)
    assert runtime_options.kv_confirmed(_TRIAL, _BASE, _BASE.tuning)
    assert runtime_options.kv_confirmed(_BASE, _BASE, None)
    assert not runtime_options.kv_confirmed(_BASE, _TRIAL, None)
    assert not runtime_options.kv_confirmed(_TRIAL, _BASE, {})
    assert "kv_v" not in _evidence(_INDEX)
    for log in (_MAIN, _FLASH + _INDEX, _FLASH.replace(b"enabled", b"auto") + _MAIN,
                _FLASH + _MAIN.replace(b"q4_0", b"f16"), _FLASH + _MAIN + _MAIN.replace(b"q8_0", b"bf16"),
                _FLASH + _MAIN + _INDEX.replace(b"q8_0", b"f16"),
                _FLASH + _MAIN + b"llama_context: constructing llama_context\n"):
        assert not runtime_options.kv_confirmed(_BASE, _TRIAL, _evidence(log))


def _row(**changes):
    count = _TRIAL.context - 128
    metrics = dict(retained=True, parallel=1, repetitions=3, generation_tps=42, verified_context=count,
                   context_prompt_tokens=count, quality_checks=dict.fromkeys(quality.CHECKS, True),
                   quality_version=quality.VERSION, quality_passed=len(quality.CHECKS), quality_total=len(quality.CHECKS),
                   observed_kv_k="q8_0", observed_kv_v="q4_0", observed_flash_attention="on")
    run = dict(run_id="test", baseline=False, reason="", model_index=1, target_context=_TRIAL.context, find_fit=False)
    return results.record(_CURRENT, _BASE, "vulkan", _TRIAL, "optimize", True, dict(metrics, **changes), True,
                          optimization=run)


def test_revalidate_consent_evidence_and_measurement_after_reload(monkeypatch, tmp_path):
    monkeypatch.setattr(results, "_path", lambda: tmp_path / "history.json")
    row = _row(tune_kv=True, quick_context=65536, reused_at=12345)
    results.save([], row)
    saved, = results.load()
    assert saved == row and results.score(saved) == 42
    assert results.candidate(saved, _BASE, "vulkan", _CURRENT) == _TRIAL
    assert results.matches(saved, _BASE, "vulkan", _CURRENT)
    for change in ({}, dict(tune_kv=False), dict(tune_kv=1), dict(tune_kv="yes"),
                   dict(tune_kv=True, observed_kv_k=None), dict(tune_kv=True, observed_kv_v="f16"),
                   dict(tune_kv=True, observed_flash_attention="off")):
        assert results.candidate(_row(**change), _BASE, "vulkan", _CURRENT) is None


@pytest.mark.parametrize("change", [dict(screening=True), dict(screening=0), dict(quick_context=32768.0),
                                    dict(quick_context=4096), dict(reused_at=True), dict(reused_at=None),
                                    dict(reused_at=10**15)])
def test_screening_or_invalid_metadata_never_eligible(change):
    row = _row(tune_kv=True, **change)
    assert results.score(row) is None
    assert results.candidate(row, _BASE, "vulkan", _CURRENT) is None


def test_screening_compares_only_with_explicit_screen_scoring():
    row = _row(tune_kv=True, screening=True, quick_context=32768)
    assert results.score(row, screening=True) is None
    screen = dict(row, context=32768)
    assert results.score(screen, screening=True) == 42
    assert results.score(screen, screening=1) is None
    assert results.score(screen) is None
    assert results.score(_row(tune_kv=True, quick_context=32768), screening=True) is None


def test_tool_checks_are_current_but_never_recommended(monkeypatch, tmp_path):
    monkeypatch.setattr(results, "_path", lambda: tmp_path / "history.json")
    metrics = dict(mcp_checks={"Arguments": True}, mcp_passed=1, mcp_total=1, mcp_version=1)
    row = results.record(_CURRENT, _BASE, "vulkan", _BASE, "mcp", False, metrics, True)
    results.save([], row)
    assert results._OBJECTIVES["mcp"] == "mcp_passed"
    assert results.score(row) is None and results.candidate(row, _BASE, "vulkan", _CURRENT) is None
    assert not results.matches(row, _BASE, "vulkan", dict(_CURRENT, version="b13368"))
    assert not results.matches(row, _TRIAL, "vulkan", _CURRENT)
    assert not results.matches(dict(row, metrics=None), _BASE, "vulkan", _CURRENT)
    for change in (dict(mcp_passed=True), dict(mcp_total=1.0), dict(mcp_version="1"), dict(mcp_checks={"A": 1}),
                   dict(mcp_passed=2), dict(verified_context=131072)):
        invalid = results.record(_CURRENT, _BASE, "vulkan", _BASE, "mcp", False, dict(metrics, **change), True)
        assert not results.matches(invalid, _BASE, "vulkan", _CURRENT)
    bench = benchmark.Benchmark(SimpleNamespace(config=_BASE))
    monkeypatch.setattr(bench, "_identity", lambda: (_CURRENT, "vulkan"))
    view = bench.snapshot()
    assert view["results"] == [dict(row, stale=False)] and view["best_id"] is None
    with pytest.raises(ProviderError):
        bench.recommendation(row["id"])
