"""Benchmark controls through LocalService. All host probes, workloads and workers are fake."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from qwen_proxy.local import benchmark, context, hardware, managed, results, telemetry, weights, workload
from qwen_proxy.local.config import Config
from qwen_proxy.local.service import LocalService
from qwen_proxy.providers.errors import ProviderError


class Rig:
    def __init__(self):
        self.host = {"platform": "Windows", "os_version": "11", "arch": "x86_64", "cpu": "Test CPU",
                     "ram_gb": 256, "ram_available_gb": 240, "disk_free_gb": 1, "cuda_available": True,
                     "installed_engines": {"llama": "b13810"}, "gpu_devices": [{"name": "Test GPU",
                     "driver_version": "1.2", "vendor": "nvidia", "vram_gb": 128, "vram_available_gb": 120,
                     "runtimes": ["cuda"]}]}
        self.reading = {"power_w": 50, "ram_used_gb": 16, "vram_used_gb": 8, "swap_used_gb": 1,
                        "cpu_percent": 25, "gpu_percent": 97, "temperature_c": 66, "pressure": "normal"}
        self.starts = []
        self.trials = []
        self.live = []
        self.block = self.fail_at = self.forget = None
        self.restore_fails = self.stall_restore = False
        self.waiting = asyncio.Event()
        self.cancelled = False

    def sample(self, benchmark=False):
        assert threading.current_thread() is not threading.main_thread()
        return self.reading.copy()

    def worker(self):
        class Worker:
            version = "b13810"
            revision = "a" * 40
            notice = ""
            api_key = model = url = "SECRET"
            running = verified = False

            async def start(worker, config, engine, *, progress, accelerator, update, offline=False):
                self.starts.append((config, engine, accelerator, offline, update))
                assert offline and not update and not self.live and engine == self.runtime.engine
                worker.version = self.host["installed_engines"][engine]
                if self.restore_fails and config == self.runtime:
                    raise RuntimeError("SECRET")
                if self.stall_restore and config == self.runtime:
                    self.waiting.set()
                    await asyncio.Event().wait()
                self.live.append(worker)
                worker.accelerator = accelerator
                worker.running = worker.verified = True
                progress("Ready")

            async def stop(worker):
                if worker.running:
                    self.live.remove(worker)
                worker.running = worker.verified = False

        return Worker()

    async def measure(self, worker, config, engine, *, context, parallel, progress):
        assert self.live == [worker] and engine == self.runtime.engine and config.accelerator == worker.accelerator
        self.trials.append(config)
        progress("Testing")
        if len(self.trials) == self.block:
            self.waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if len(self.trials) == self.fail_at:
            raise ProviderError("local_memory", "Out of memory.")
        rate = 55 if config.gpu_layers > 0 else 20
        retained = context != self.forget if context else None
        return {"total_ms": 500, "ttft_ms": 15, "generation_tps": rate, "prompt_tps": 200,
                "throughput_tps": rate * parallel, "completion_tokens": 10, "prompt_tokens": context - 140 if context else 42,
                "verified_context": context - 140 if context else None, "retained": retained, "cache_hit_rate": None}

    async def ready(self, accelerator="cuda", engine="llama", **changes):
        self.original = Config(mode="managed", auto_update=True).updated(changes)
        self.runtime = self.original.updated({"engine": engine, "accelerator": accelerator})
        self.original.save()
        service = self.service = LocalService()
        await service._attempt({"engine": engine, "accelerator": accelerator, "repo": self.original.resolve(engine)},
                               update=False, offline=True)
        self.starts.clear()
        return service.benchmark

    async def run(self, objective="generation", extended=False):
        await self.service.change("benchmark", settings={"objective": objective, "extended": extended}, confirm=True)
        bench = self.service.benchmark
        await asyncio.wait_for(bench._task, 60)
        assert not bench.busy
        result = bench.snapshot()
        assert "SECRET" not in json.dumps(result)
        return result


@pytest.fixture
async def rig(monkeypatch):
    rig = Rig()
    monkeypatch.setattr(hardware, "detect", lambda: rig.host)
    monkeypatch.setattr(telemetry, "sample", rig.sample)
    monkeypatch.setattr(managed, "Managed", rig.worker)
    monkeypatch.setattr(weights, "cached", lambda config, engine, root: True)
    monkeypatch.setattr(workload, "measure", rig.measure)
    yield rig
    if hasattr(rig, "service"):
        await rig.service.close()
    assert not rig.live


async def test_generation_offline_variants_restore_and_explicit_apply(rig):
    bench = await rig.ready(gpu_layers=12, tuning={"kv_k": "q8_0"}, vision=True, structured=True)
    service = rig.service
    result = await rig.run()
    assert result["state"] == "complete", result["message"]
    assert {c.gpu_layers for c in rig.trials} >= {12, -1, 0}
    assert len({c.gpu_layers for c in rig.trials if c.gpu_layers > 0}) >= 3
    assert all(c.structured and c.vision and c.tools and c.tuning == rig.original.tuning for c in rig.trials)
    assert all(offline and not update for _, _, _, offline, update in rig.starts)
    assert rig.starts[-1][0] == rig.runtime
    assert service.config == Config.load() == rig.original
    assert service.state == "ready" and rig.live == [service._worker]
    assert results.load() == bench._rows
    assert not any(r["stale"] for r in result["results"])
    assert result["verified_context"] is None
    assert result["results"][-1]["metrics"]["startup_ms"] is None
    assert all(r["metrics"]["startup_ms"] >= 0 and r["metrics"]["startup_mode"] == "cached"
               for r in result["results"][:-1])
    [best] = [r for r in result["results"] if r["id"] == result["best_id"]]
    assert best["metrics"]["peak_gpu_percent"] == 97 and best["metrics"]["peak_ram_gb"] == 16
    assert best["metrics"]["tokens_per_watt"] is None and best["metrics"]["peak_temperature_c"] == 66
    choice = bench.recommendation(best["id"])
    assert choice.gpu_layers > 0 and choice in rig.trials
    assert benchmark.Benchmark(service).recommendation(best["id"]) == choice
    await service.change("apply", settings={"id": best["id"]}, confirm=True)
    await asyncio.wait_for(service._starting, 60)
    assert Config.load() == service.config == choice and service.state == "ready"


async def test_busy_cancel_drains_trial_then_restores(rig):
    bench = await rig.ready()
    service = rig.service
    rig.block = 2
    await bench.start("generation", False)
    assert bench.busy and not service.cards()
    await asyncio.wait_for(rig.waiting.wait(), 60)
    assert bench.snapshot()["progress"]["index"] == 2
    with pytest.raises(ProviderError):
        await service.change("save", settings={"mode": "off"})
    with pytest.raises(ProviderError):
        await bench.start("prompt", False)
    await asyncio.gather(service.change("cancel"), bench.cancel())
    assert rig.cancelled and not bench.busy and bench.snapshot()["state"] == "cancelled"
    assert service.state == "ready" and rig.live == [service._worker] and len(rig.trials) == 2
    assert rig.starts[-1][0] == rig.runtime and Config.load() == rig.original


async def test_immediate_cancel_and_shutdown_during_a_trial(rig):
    bench = await rig.ready()
    await bench.start("generation", False)
    await bench.cancel()
    assert not bench.busy and not rig.trials and bench.snapshot()["state"] == "cancelled"
    rig.block = 2
    await bench.start("generation", False)
    await asyncio.wait_for(rig.waiting.wait(), 60)
    await rig.service.close()
    assert not bench.busy and not rig.live and rig.cancelled and len(rig.starts) == 1


async def test_shutdown_during_rollback_does_not_wait_for_engine_timeout(monkeypatch, rig):
    bench = await rig.ready()
    monkeypatch.setattr(benchmark, "_POLL", 0.01)
    rig.stall_restore = True
    await bench.start("generation", False)
    await asyncio.wait_for(rig.waiting.wait(), 60)
    assert bench.busy and rig.starts[-1][0] == rig.runtime
    await asyncio.wait_for(rig.service.close(), 60)
    assert not bench.busy and not rig.live and rig.service.state == "stopped"


@pytest.mark.parametrize("restore_fails", [True, False])
async def test_oom_stops_trials_and_rollback_failure_is_visible(rig, restore_fails):
    await rig.ready()
    rig.fail_at = 2
    rig.restore_fails = restore_fails
    result = await rig.run()
    assert result["state"] == "error" and len(rig.trials) == 2 and len(result["results"]) == 1
    if restore_fails:
        assert "restore" in result["message"] and not rig.live and rig.service.state == "error"
        assert result["best_id"] is None and result["results"][0]["stale"]
    else:
        assert rig.service.state == "ready" and rig.live == [rig.service._worker]
        assert "memory" in result["message"]
    assert rig.original == Config.load() == rig.service.config


@pytest.mark.parametrize("danger", [{"thermal": "critical"}, {"pressure": "critical"}, {"swap_used_gb": 2},
                                    {"temperature_c": 97}])
async def test_watchdog_interrupts_pending_inference(monkeypatch, rig, danger):
    bench = await rig.ready()
    monkeypatch.setattr(benchmark, "_POLL", 0.01)
    rig.block = 1
    await bench.start("generation", False)
    await asyncio.wait_for(rig.waiting.wait(), 60)
    rig.reading.update(danger)
    await asyncio.wait_for(bench._task, 60)
    assert rig.cancelled and not rig.starts and bench.snapshot()["state"] == "error"
    assert not bench.snapshot()["results"] and rig.service.state == "ready"


async def test_missing_cache_does_not_stop_verified_worker(monkeypatch, rig):
    await rig.ready()
    worker = rig.service._worker
    monkeypatch.setattr(weights, "cached", lambda config, engine, root: False)
    result = await rig.run()
    assert result["state"] == "error" and "cached weights" in result["message"]
    assert not rig.starts and not rig.trials and rig.live == [worker]


async def test_power_only_during_gpu_work(monkeypatch, rig):
    await rig.ready(tuning={"gpu_reserve_mb": 512})
    monkeypatch.setattr(benchmark, "_POLL", 0.01)
    sampled = asyncio.Event()
    loop = asyncio.get_running_loop()

    def sample(benchmark=False):
        if rig.trials and rig.reading["power_w"] == 100:
            loop.call_soon_threadsafe(sampled.set)
        return rig.sample()

    async def measure(*args, **kwargs):
        result = await rig.measure(*args, **kwargs)
        rig.reading["power_w"] = 100
        await asyncio.wait_for(sampled.wait(), 60)
        # Allow one more complete poll before returning.
        sampled.clear()
        await asyncio.wait_for(sampled.wait(), 60)
        rig.reading["power_w"] = 25
        return result

    monkeypatch.setattr(telemetry, "sample", sample)
    monkeypatch.setattr(workload, "measure", measure)
    result = await rig.run("power")
    [row] = result["results"]
    assert row["metrics"]["tokens_per_watt"] == 20 / 100 and row["metrics"]["mean_power_w"] == 100
    assert row["metrics"]["peak_power_w"] == 100 and result["best_id"] == row["id"]


async def test_missing_power_and_failed_telemetry(monkeypatch, rig):
    await rig.ready("cpu")
    rig.reading["power_w"] = None
    result = await rig.run("power")
    assert not result["best_id"] and result["results"][0]["metrics"]["tokens_per_watt"] is None
    assert "unavailable" in result["message"]

    def failed(benchmark=False):
        raise OSError("SECRET")

    monkeypatch.setattr(telemetry, "sample", failed)
    result = await rig.run()
    assert result["state"] == "error" and "telemetry" in result["message"] and len(rig.trials) == 1


async def test_mlx_uses_workload_context_verifier_and_only_native_lengths(monkeypatch, rig):
    rig.host.update(platform="Darwin", arch="arm64", gpu_devices=[], metal_available=True,
                    installed_engines={"mlx": "0.8.6"})
    await rig.ready("metal", engine="mlx")
    monkeypatch.setattr(context, "native", lambda config: 50000)
    result = await rig.run("context", True)
    assert result["state"] == "complete" and result["verified_context"] == 32768 - 140
    assert [c.context for c in rig.trials] == [8192, 32768] and all(c.engine == "mlx" for c in rig.trials)
    assert rig.service.state == "ready" and rig.service.engine == "mlx"


async def test_context_ladder_reports_only_verified_retention(monkeypatch, rig):
    bench = await rig.ready()
    result = await rig.run("context")
    assert len(rig.trials) == 1 and result["verified_context"] == 8192 - 140
    rig.trials.clear()
    monkeypatch.setattr(context, "native", lambda config: 65536)
    rig.forget = 65536
    result = await rig.run("context", True)
    assert [c.context for c in rig.trials] == [8192, 32768, 65536]
    assert result["verified_context"] == 32768 - 140 and rig.service.config.context == 8192
    assert not result["results"][0]["validated"] and result["results"][0]["metrics"]["verified_context"] is None
    with pytest.raises(ProviderError):
        bench.recommendation(result["results"][0]["id"])
    assert bench.recommendation(result["best_id"]).context == 32768
    rig.forget = None
    rig.trials.clear()
    result = await rig.run("context", True)
    assert result["verified_context"] == 65536 - 140 and len(rig.trials) == 3


@pytest.mark.parametrize("change", ["driver", "os", "engine", "installed", "revision", "context", "quant", "tuning", "model"])
async def test_stale_identity_rechecked_on_apply(rig, change):
    bench = await rig.ready("cpu")
    result = await rig.run("prompt")
    service = rig.service
    best = result["best_id"]
    assert best
    rig.host.update(ram_available_gb=80, disk_free_gb=50)
    rig.host["gpu_devices"][0].update(vram_available_gb=8, gpu_budget_gb=2)
    assert bench.recommendation(best).accelerator == "cpu"
    if change == "driver":
        rig.host["gpu_devices"][0].update(driver_version="1.3")
    elif change == "os":
        rig.host.update(os_version="12")
    elif change == "engine":
        service._worker.version = "b14000"
    elif change == "installed":
        rig.host["installed_engines"]["llama"] = "b14000"
    elif change == "revision":
        service._worker.revision = "b" * 40
    else:
        options = {"context": 16384, "quant": "Q8_0", "tuning": {"threads": 8}, "model": "other/weights"}
        service.config = service.config.updated({change: options[change]})
    with pytest.raises(ProviderError) as stale:
        await service.change("apply", settings={"id": best}, confirm=True)
    assert stale.value.code == "local_stale" and not rig.starts
    assert not bench.snapshot()["best_id"] and bench.snapshot()["results"][0]["stale"]


async def test_runtime_budgets_are_not_hardware_identity(rig):
    bench = await rig.ready("cpu")
    gpu = rig.host["gpu_devices"][0]
    limits = {"vulkan": {"gpu_budget_gb": 10, "max_allocation_gb": 4}, "rocm": {"gpu_budget_gb": 11}}
    gpu.update(runtime_limits=limits, gpu_budget_source="vulkan")
    best = (await rig.run("prompt"))["best_id"]
    limits["vulkan"]["gpu_budget_gb"] = 9.99
    assert not bench.snapshot()["results"][0]["stale"]
    limits["rocm"]["gpu_budget_gb"] = 9
    gpu.update(gpu_budget_source="rocm")
    assert bench.recommendation(best) == rig.runtime
    assert limits["vulkan"]["gpu_budget_gb"] == 9.99
    limits["vulkan"]["max_allocation_gb"] = 2
    assert bench.snapshot()["results"][0]["stale"]


@pytest.mark.parametrize("available", [0.25, 240, None])
async def test_apply_rechecks_exact_trial_after_releasing_worker(monkeypatch, rig, available):
    bench = await rig.ready("cpu")
    best = (await rig.run("throughput"))["best_id"]
    trial = bench.recommendation(best)
    assert trial.concurrency == 4 and trial != rig.runtime
    rig.starts.clear()
    probes = []

    def detect():
        probes.append(bool(rig.live))
        if not rig.live and available is None:
            raise OSError("SECRET")
        return dict(rig.host, ram_available_gb=0.25 if rig.live else available)

    monkeypatch.setattr(hardware, "detect", detect)
    service = rig.service
    await service.change("apply", settings={"id": best}, confirm=True)
    await asyncio.wait_for(service._starting, 60)
    assert [start[0] for start in rig.starts] == [trial if available == 240 else rig.runtime]
    assert probes == [True, False] and service.state == "ready" and rig.live == [service._worker]
    assert service.config == Config.load() == (trial if available == 240 else rig.original)
    if available != 240:
        assert "Restored" in service._message and "SECRET" not in str(service._failures)
        if available is not None:
            assert service._failures[0]["code"] == "local_memory"


async def test_apply_rechecks_measured_gpu_not_another_eligible_backend(rig):
    bench = await rig.ready()
    limits = {"gpu_budget_gb": 100}
    rig.host["gpu_devices"][0]["runtime_limits"] = {"cuda": limits}
    best = (await rig.run())["best_id"]
    trial = bench.recommendation(best)
    assert trial.accelerator == "cuda" and trial.gpu_layers > 0
    rig.starts.clear()
    limits["gpu_budget_gb"] = 0
    await rig.service.change("apply", settings={"id": best}, confirm=True)
    await asyncio.wait_for(rig.service._starting, 60)
    assert [start[0] for start in rig.starts] == [rig.runtime]
    assert rig.service._failures[0]["code"] == "local_memory" and rig.service.state == "ready"
    assert Config.load() == rig.original


async def test_no_consent_unverified_or_conflicting_work(rig):
    bench = await rig.ready()
    for key in ("active", "queued", "_checking"):
        setattr(rig.service, key, 1)
        with pytest.raises(ProviderError):
            await bench.start("generation", False)
        setattr(rig.service, key, 0)
    with pytest.raises(ProviderError):
        await rig.service.change("benchmark", settings={"objective": "generation", "extended": False})
    for objective, extended in (("sustained", False), ("bad", True), ("context", 1)):
        with pytest.raises(ProviderError):
            await bench.start(objective, extended)
    rig.service._worker.verified = False
    with pytest.raises(ProviderError):
        await bench.start("generation", False)
    assert not rig.trials and not rig.starts


async def test_throughput_sustained_and_weight_evidence_are_distinct(rig):
    bench = await rig.ready("cpu")
    result = await rig.run("throughput")
    assert bench.recommendation(result["best_id"]).concurrency == 4
    assert {r["metrics"]["parallel"] for r in result["results"]} == {1, 2, 4}
    result = await rig.run("sustained", True)
    assert result["results"][0]["metrics"]["repetitions"] == 3
    assert result["results"][0]["metrics"]["sustained_tps"] == 20
    for objective in ("quality", "model"):
        result = await rig.run(objective)
        row = result["results"][0]
        assert row["id"] == result["best_id"] and row["metrics"]["weight_bits"] == 4
        assert row["metrics"]["weights_gb"] > 0 and "quality" not in row["metrics"]
        assert "not quality scores" in result["message"]


async def test_history_is_bounded_and_disk_failure_keeps_last_file(monkeypatch, rig):
    bench = await rig.ready("cpu")
    monkeypatch.setattr(results, "_LIMIT", 2)
    for objective in ("prompt", "generation", "power"):
        await rig.run(objective)
    assert [r["objective"] for r in results.load()] == ["power", "generation"]
    previous = results.load()

    def fail(path, text):
        raise PermissionError("SECRET")

    monkeypatch.setattr(results, "_write_atomic", fail)
    result = await rig.run("model")
    assert result["state"] == "error" and results.load() == bench._rows == previous
    previous[0]["settings"]["gpu_layers"] = 99
    results._path().write_text(json.dumps(previous), encoding="utf-8")
    assert results.load() == previous[1:]
    results._path().write_text("{", encoding="utf-8")
    assert not results.load()
