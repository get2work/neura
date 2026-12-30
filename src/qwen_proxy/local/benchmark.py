"""Explicit offline trials. Never save a configuration or change the model being tested."""

from __future__ import annotations

import asyncio
import re
from copy import deepcopy
from time import perf_counter
from typing import TYPE_CHECKING

from ..providers.errors import ProviderError
from ..settings import config_dir
from . import context, managed, planning, results, weights, workload
from .config import Config

if TYPE_CHECKING:
    from .service import LocalService

_CONTEXTS = (8192, 32768, 65536, 131072, 262144, 524288, 1048576)
_POLL = 1.0
_PEAKS = {"ram_used_gb": "peak_ram_gb", "vram_used_gb": "peak_vram_gb", "swap_used_gb": "peak_swap_gb",
          "temperature_c": "peak_temperature_c", "power_w": "peak_power_w", "cpu_percent": "peak_cpu_percent",
          "gpu_percent": "peak_gpu_percent"}


def _error(message: str) -> ProviderError:
    return ProviderError("local_benchmark", message, 409)


def _number(value) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e15


class _Monitor:
    def __init__(self, swap: float | None) -> None:
        self.swap = swap
        self.peaks = dict.fromkeys(_PEAKS.values())
        self.measuring = False
        self.power = 0.0
        self.readings = 0

    async def sample(self) -> None:
        from . import telemetry

        active = self.measuring
        try:
            sample = await asyncio.wait_for(asyncio.to_thread(telemetry.sample), 15)
        except Exception:
            raise _error("Stopped because host telemetry failed.") from None
        if not isinstance(sample, dict) or not any(v is not None for v in sample.values()):
            raise _error("Stopped because host telemetry is unavailable.")
        for key, peak in _PEAKS.items():
            value = sample.get(key)
            if _number(value):
                self.peaks[peak] = max(value, self.peaks[peak] or 0)
        free = sample.get("ram_available_gb")
        if sample.get("pressure") == "critical" or sample.get("oom") or _number(free) and free < 0.5:
            raise _error("Stopped because of critical memory pressure.")
        if sample.get("thermal") == "critical" or (self.peaks["peak_temperature_c"] or 0) >= 95:
            raise _error("Stopped because of critical temperature.")
        swap = sample.get("swap_used_gb")
        if _number(swap):
            self.swap = swap if self.swap is None else min(self.swap, swap)
            if swap - self.swap >= 1:
                raise _error("Stopped because swap use grew by at least 1 GiB.")
        watts = sample.get("power_w")
        if active and self.measuring and _number(watts) and watts:
            self.power += watts
            self.readings += 1

    def finish(self, metrics: dict) -> None:
        watts = self.power / self.readings if self.readings else None
        speed = metrics.get("throughput_tps")
        metrics.update(self.peaks, mean_power_w=watts, tokens_per_watt=speed / watts if watts and speed else None)


def _unchanged(config: Config, machine: dict, engine: str, worker) -> bool:
    if config.weights_id:
        local = planning.selected_weights(config, machine)
        if not local or local["revision"] != worker.revision:
            return False
    if not config.runtime_id:
        return machine.get("installed_engines", {}).get(engine) == worker.version
    runtime = planning.selected_runtime(config, machine)
    if not runtime or runtime.get("usable") is not True or engine != config.engine:
        return False
    # llama-server's build may be known only to the verified worker.
    return runtime.get("version") == worker.version or engine == "llama" and runtime.get("version") == ""


def _option(config: Config, machine: dict) -> dict:
    plan = planning.plan(config, {**machine, "weights_cached": {config.engine: True}})
    return next((row for row in plan["candidates"] if row["engine"] == config.engine
                 and row["accelerator"] == config.accelerator), {})


def _variants(config: Config, machine: dict, objective: str) -> list[Config]:
    trials = []

    def fit(**settings) -> Config | None:
        try:
            trial = config.updated(settings)
        except ProviderError:
            return None
        row = _option(trial, machine)
        if row.get("eligible") and row.get("installed") and not row.get("code"):
            return trial
        return None

    if objective == "throughput":
        trials.extend(fit(concurrency=n) for n in (1, 2, 4))
    elif config.engine == "llama" and config.accelerator != "cpu":
        layout = context.layout(config)
        if layout:
            # A partial offload may need *more* host RAM. Check both ends with the planner.
            for layers in range(len(layout.layers) + 1, 0, -1):
                full = fit(gpu_layers=layers)
                if full:
                    trials.extend([fit(gpu_layers=max(1, layers // 2)), fit(gpu_layers=-1), full])
                    break
        trials.append(fit(accelerator="cpu", gpu_layers=0))
    return [trial for i, trial in enumerate(trials) if trial and trial != config and trial not in trials[:i]]


def _weights(config: Config, machine: dict) -> dict:
    row = _option(config, machine)
    size = row.get("weights_gb")
    # A quantization label describes a format, not a measured accuracy score.
    if config.engine == "llama":
        match = re.search(r"(?:^|-)(?:I?Q|BF|F|NVFP)(\d+)", config.llama_quant, re.I)
    else:
        match = re.search(r"-(\d+)bit$", config.resolve(config.engine), re.I)
    bits = int(match[1]) if size and match else None
    return {"weights_gb": size, "weight_bits": bits}


class Benchmark:
    def __init__(self, service: LocalService) -> None:
        self.service = service
        self._rows = results.load()
        self._task: asyncio.Task | None = None
        self._operation: asyncio.Task | None = None
        self._state = "idle"
        self._message = ""
        self._objective = self._rows[0]["objective"] if self._rows else "generation"
        self._extended = self._rows[0]["extended"] if self._rows else False
        self._progress = {"index": 0, "total": 0, "context": None, "message": ""}
        self._current = {}
        self._device = ""
        self._swap: float | None = None

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def _identity(self) -> tuple[dict, str]:
        service = self.service
        if self.busy:
            return self._current, self._device
        probe = service._probe
        if (service.state != "ready" or not service._worker or not getattr(service._worker, "revision", None)
                or not probe or not probe.done() or probe.cancelled() or probe.exception()):
            return {}, ""
        machine = probe.result()
        if service.config.weights_id:
            scan = service._scan
            if not scan or not scan.done() or scan.cancelled() or scan.exception():
                return {}, ""
            machine = {**machine, "library": scan.result()}
        if not _unchanged(service.config, machine, service.engine, service._worker):
            return {}, ""
        return results.identity(service.config, machine, service.engine, service._worker), service._accelerator

    def snapshot(self) -> dict:
        current, accelerator = self._identity()
        rows = deepcopy(self._rows)
        for row in rows:
            row["stale"] = results.candidate(row, self.service.config, accelerator, current) is None
        fresh = [row for row in rows if not row["stale"] and row["validated"]]
        ranked = [row for row in fresh if row["objective"] == self._objective and row["extended"] == self._extended
                  and results.score(row) is not None]
        best = max(ranked, key=results.score, default=None)
        verified = max((r["metrics"]["verified_context"] for r in fresh if r["metrics"].get("verified_context")), default=None)
        return {"state": self._state, "busy": self.busy, "message": self._message, "objective": self._objective,
                "extended": self._extended, "progress": dict(self._progress), "results": rows,
                "best_id": best["id"] if best else None, "verified_context": verified}

    def recommendation(self, id: str) -> Config:
        current, accelerator = self._identity()
        if not self.busy:
            for row in self._rows:
                if row["id"] == id and results.score(row) is not None:
                    trial = results.candidate(row, self.service.config, accelerator, current)
                    if trial:
                        return trial
        raise ProviderError("local_stale", "No current validated result. Run a new benchmark.", 409)

    async def start(self, objective: str, extended: bool) -> None:
        service = self.service
        if not isinstance(objective, str) or objective not in results._OBJECTIVES or type(extended) is not bool:
            raise ProviderError("local_benchmark", "Choose a supported objective and benchmark mode.", 400)
        if self.busy or service._closed or service.active or service.queued or service._checking:
            raise ProviderError("local_busy", "Wait for the local server to become idle.", 409)
        if service.config.mode != "managed" or service.state != "ready" or not service._worker:
            raise _error("Start and verify a managed server before benchmarking.")
        if not getattr(service._worker, "revision", None):
            raise _error("No verified model revision. Restart the managed server before benchmarking.")
        if objective == "sustained" and not extended:
            raise _error("Confirm an extended trial to measure sustained performance.")
        if objective == "context" and extended and not context.native(service.config):
            raise _error("An extended test requires a known native context limit.")
        self._objective, self._extended = objective, extended
        self._state, self._message = "running", "Checking the host."
        self._progress = {"index": 0, "total": 0, "context": None, "message": ""}
        self._current, self._device, self._swap = {}, service._accelerator, None
        self._task = asyncio.create_task(self._run(service.engine))

    async def cancel(self) -> None:
        if self.busy:
            if self._state == "running":
                self._state, self._message = "cancelling", "Cancelling the local benchmark."
                if self._operation:
                    self._operation.cancel()
            await asyncio.shield(self._task)

    def _check(self) -> None:
        if self._state == "cancelling" or self.service._closed:
            raise asyncio.CancelledError

    def _report(self, message: str) -> None:
        self._progress["message"] = message

    async def _measure(self, worker, trial: Config, monitor: _Monitor, launch: bool) -> dict:
        startup = None
        if launch:
            started = perf_counter()
            await worker.start(trial, trial.engine, accelerator=trial.accelerator, progress=self._report,
                               update=False, offline=True)
            startup = (perf_counter() - started) * 1000
        if (not worker.verified or not worker.running or worker.accelerator != trial.accelerator
                or worker.version != self._current["version"] or worker.revision != self._current["revision"]):
            raise _error("The verified engine or model changed. Restart the managed server.")
        parallel = trial.concurrency if self._objective == "throughput" else 1
        length = trial.context if self._objective == "context" else None
        # Host power counters cover the GPU, not the CPU or the entire system.
        monitor.measuring = trial.accelerator != "cpu"
        samples = []
        for _ in range(3 if self._objective == "sustained" else 1):
            sample = await workload.measure(worker, trial, trial.engine, context=length, parallel=parallel,
                                            progress=self._report)
            if (not worker.verified or not worker.running or not _number(sample.get("total_ms"))
                    or any(not _number(v) for k, v in sample.items() if k != "retained" and v is not None)):
                raise _error("The local trial did not complete successfully.")
            if length:
                count = sample.get("verified_context")
                if sample.get("retained") is not True or type(count) is not int or not 0 < count <= length:
                    sample.update(retained=False, verified_context=None)
            else:
                sample.update(retained=None, verified_context=None)
            samples.append(sample)
        monitor.measuring = False
        # Rank sustained runs by the slowest complete repetition, not a peak or extrapolation.
        metrics = min(samples, key=lambda s: s.get("throughput_tps") or 0)
        if len(samples) > 1:
            metrics["sustained_tps"] = metrics.get("throughput_tps")
        return dict(metrics, parallel=parallel, repetitions=len(samples), startup_ms=startup,
                    startup_mode="cached" if launch else "already_running")

    async def _trial(self, trial: Config, original: Config, weights: dict) -> dict:
        monitor = _Monitor(self._swap)
        await monitor.sample()
        self._check()
        service = self.service
        launch = service._worker is None
        if launch:
            service._worker = managed.Managed()
        task = self._operation = asyncio.create_task(self._measure(service._worker, trial, monitor, launch))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=_POLL)
                if not task.done():
                    await monitor.sample()
            metrics = task.result()
            await monitor.sample()
        finally:
            self._operation = None
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._check()
        self._swap = monitor.swap
        monitor.finish(metrics)
        metrics.update(weights)
        row = results.record(self._current, original, self._device, trial, self._objective, self._extended,
                             metrics, metrics["retained"] is not False)
        try:
            self._rows = await asyncio.to_thread(results.save, self._rows, row)
        except OSError:
            raise _error("Could not save benchmark results. Check disk space and permissions.") from None
        return row

    async def _machine(self) -> dict:
        machine = await self.service._hardware(refresh=True)
        if self.service.config.weights_id:
            machine = {**machine, "library": await self.service._inventory(refresh=True)}
        return machine

    async def _run_trials(self, config: Config, machine: dict) -> str:
        service = self.service
        original = service.config
        details = await asyncio.to_thread(_weights, config, machine)
        trials = [config]
        if self._objective == "context":
            if self._extended:
                sizes = [n for n in _CONTEXTS if n <= context.native(config) and n >= config.max_tokens]
                if not sizes:
                    raise _error("No supported native context fits the configured output limit.")
            else:
                if config.context > _CONTEXTS[0]:
                    raise _error("A longer context needs an explicitly extended benchmark.")
                sizes = [config.context]
            trials = [config.updated({"context": n}) for n in sizes]
        vary = (self._objective == "throughput" or config.engine == "llama" and config.accelerator != "cpu"
                and "gpu_reserve_mb" not in config.tuning and self._objective not in ("context", "model", "quality"))
        if (vary or trials != [config]) and not config.weights_id:
            root = config_dir().absolute() / "local-inference" / config.engine
            if not await asyncio.to_thread(weights.cached, config, config.engine, root):
                raise _error("Cannot restart offline. Check the cached weights before benchmarking.")
        measured = False
        for index, trial in enumerate(trials, 1):
            self._check()
            self._progress = {"index": index, "total": len(trials), "context": trial.context, "message": ""}
            if trial != config or index > 1:
                if service._worker:
                    await service._stop()
                self._check()
                if self._objective == "context":
                    machine = await self._machine()
                    option = await asyncio.to_thread(_option, trial, machine)
                    if not option.get("eligible") or not option.get("installed") or option.get("code"):
                        raise _error("Stopped before the next context. Check available memory and engine compatibility.")
            row = await self._trial(trial, original, details)
            if not row["validated"]:
                raise _error("The context retention check failed. No longer contexts were attempted.")
            measured |= results.score(row) is not None
            if index == 1 and vary:
                self._check()
                await service._stop()
                # Free the original allocation before estimating headroom for alternatives.
                machine = await self._machine()
                trials.extend(await asyncio.to_thread(_variants, config, machine, self._objective))
        if not measured:
            return "Inference completed, but the selected metric was unavailable. No recommendation."
        if self._objective in ("quality", "model"):
            return "Verified the active weights only. Precision and estimated size are not quality scores."
        if self._objective == "power":
            return "Ranked by output tokens per second per sampled GPU watt, not whole-system power."
        if self._objective == "sustained":
            return "Measured three consecutive workloads per trial. Ranked by the slowest throughput."
        return "Benchmark complete. Saved settings are unchanged."

    async def _restore(self, engine: str) -> None:
        service = self.service
        self._report("Restoring the original local server.")
        try:
            if service._worker:
                await service._stop()
            if service._closed:
                return
            row = {"engine": engine, "accelerator": self._device, "repo": self._current["repo"],
                   "version": self._current["version"], "revision": self._current["revision"]}
            restore = asyncio.create_task(service._attempt(row, update=False, offline=True))
            # Close can be waiting on the control lock held by a dashboard cancellation.
            while not restore.done():
                await asyncio.wait({restore}, timeout=_POLL)
                if service._closed and not service._committing:
                    restore.cancel()
                    break
            await restore
        except Exception:
            service._state, service._error_code = "error", "local_benchmark"
            service._message = "Could not restore the original local server. Check the installation and restart it."
            raise _error(service._message) from None

    async def _run(self, engine: str) -> None:
        service = self.service
        worker = service._worker
        state = "complete"
        try:
            self._check()
            machine = await self._machine()
            if not _unchanged(service.config, machine, engine, worker):
                raise _error("The active engine installation or model changed. Restart the managed server.")
            self._current = results.identity(service.config, machine, engine, worker)
            config = service.config.updated({"engine": engine, "accelerator": self._device})
            self._message = "Testing the current model offline."
            try:
                message = await self._run_trials(config, machine)
                self._check()
            finally:
                # Cancellation targets only the workload, never a worker stop or rollback.
                if service._worker is not worker or service.state != "ready":
                    await self._restore(engine)
            self._check()
        except asyncio.CancelledError:
            state, message = "cancelled", "Benchmark cancelled. Saved settings are unchanged."
        except ProviderError as exc:
            state, message = "error", exc.message
        except Exception:
            state, message = "error", "The local benchmark failed. Check the managed server."
        self._state, self._message = state, message
        self._report("")
