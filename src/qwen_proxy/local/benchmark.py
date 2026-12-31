"""Explicit offline trials. Never save a configuration or change the model being tested."""

from __future__ import annotations

import asyncio
import re
import secrets
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
from time import perf_counter
from typing import TYPE_CHECKING

from ..providers.errors import ProviderError
from ..settings import config_dir
from . import compatibility, context, fit_search, managed, model_queue, optimizer, planning, results
from . import runtime_options, trial_resume, weights, workload
from .benchmark_progress import Progress
from .config import Config

if TYPE_CHECKING:
    from .service import LocalService

_CONTEXTS = (8192, 32768, 65536, 131072, 262144, 524288, 1048576)
_POLL = 1.0
_CRITICAL_C = 95
_PEAKS = {"ram_used_gb": "peak_ram_gb", "vram_used_gb": "peak_vram_gb", "swap_used_gb": "peak_swap_gb",
          "temperature_c": "peak_temperature_c", "power_w": "peak_power_w", "cpu_percent": "peak_cpu_percent",
          "gpu_percent": "peak_gpu_percent", "gpu_shared_used_gb": "peak_gpu_shared_gb"}


def _error(message: str) -> ProviderError:
    return ProviderError("local_benchmark", message, 409)


def _number(value) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e15


class _Monitor:
    def __init__(self, swap: float | None, *, strict: bool = True) -> None:
        self.swap = swap
        self.strict = strict
        self.last = {}
        self.peaks = dict.fromkeys(_PEAKS.values())
        self.measuring = False
        self.power = 0.0
        self.readings = 0
        self.context_active = False
        self.context_baselines: set[str] = set()
        self.context_totals: dict[str, tuple[float, int]] = {}

    def context_load(self) -> dict:
        fields = {}
        for device, (total, count) in self.context_totals.items():
            fields[f"context_{device}_avg_percent"] = total / count
            fields[f"context_{device}_samples"] = count
        return fields

    async def sample(self) -> None:
        from . import telemetry

        active = self.measuring
        context_active = self.context_active
        try:
            sample = await asyncio.wait_for(asyncio.to_thread(telemetry.sample, benchmark=True), 15)
        except Exception:
            raise _error("Stopped because host telemetry failed.") from None
        if not isinstance(sample, dict) or not any(v is not None for v in sample.values()):
            raise _error("Stopped because host telemetry is unavailable.")
        self.last = sample
        for key, peak in _PEAKS.items():
            value = sample.get(key)
            if _number(value):
                self.peaks[peak] = max(value, self.peaks[peak] or 0)
        free = sample.get("ram_available_gb")
        if sample.get("pressure") == "critical" or sample.get("oom") or _number(free) and free < 0.5:
            raise _error("Stopped because of critical memory pressure.")
        if sample.get("thermal") == "critical" or (self.peaks["peak_temperature_c"] or 0) >= _CRITICAL_C:
            raise _error("Stopped because of critical temperature.")
        swap = sample.get("swap_used_gb")
        if _number(swap):
            self.swap = swap if self.swap is None else min(self.swap, swap)
            if swap - self.swap >= 1:
                raise _error("Stopped because swap use grew by at least 1 GiB.")
        if self.strict and (not _number(free) and sample.get("pressure") != "normal"
                            or self.swap is not None and not _number(swap)):
            raise _error("Stopped because host safety telemetry is unavailable.")
        watts = sample.get("power_w")
        if active and self.measuring and _number(watts) and watts:
            self.power += watts
            self.readings += 1
        # One context request per monitor. Ignore polls spanning either boundary.
        if context_active and self.context_active:
            for device, source in (("cpu", "cpu"), ("gpu", getattr(sample, "gpu_source", "gpu"))):
                value = sample.get(device + "_percent")
                if _number(value) and value <= 100:
                    # Each counter's first valid delta can include loading or calibration.
                    if source not in self.context_baselines:
                        self.context_baselines.add(source)
                        continue
                    total, count = self.context_totals.get(device, (0.0, 0))
                    self.context_totals[device] = total + value, count + 1

    async def recheck(self) -> None:
        # Trial temperature peaks can subside after unloading. Keep the swap baseline.
        fresh = _Monitor(self.swap)
        await fresh.sample()
        now = fresh.last
        if ((self.peaks["peak_temperature_c"] or 0) >= _CRITICAL_C and not _number(now.get("temperature_c"))
                or any(self.last.get(k) == "critical" and now.get(k) != "normal" for k in ("thermal", "pressure"))):
            raise _error("Could not confirm host safety after unloading the model.")

    def finish(self, metrics: dict) -> None:
        watts = self.power / self.readings if self.readings else None
        speed = metrics.get("throughput_tps")
        metrics.update(self.peaks, mean_power_w=watts, tokens_per_watt=speed / watts if watts and speed else None)
        metrics.update(self.context_load())


def _unchanged(config: Config, machine: dict, engine: str, worker) -> bool:
    return _installed(config, machine, engine, worker.version, worker.revision)


def _installed(config: Config, machine: dict, engine: str, version: str, revision: str) -> bool:
    if config.weights_id:
        local = planning.selected_weights(config, machine)
        if not local or local["revision"] != revision:
            return False
    if not config.runtime_id:
        return machine.get("installed_engines", {}).get(engine) == version
    runtime = planning.selected_runtime(config, machine)
    if not runtime or runtime.get("usable") is not True or engine != config.engine:
        return False
    # llama-server's build may be known only to the verified worker.
    return runtime.get("version") == version or engine == "llama" and runtime.get("version") == ""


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
        self._timing = Progress("", perf_counter)
        self._current = {}
        self._device = ""
        self._monitor = _Monitor(None)
        self._optimization: _Optimization | None = None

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
        if self._optimization and service._worker.accelerator != service._accelerator:
            return {}, ""
        if not _unchanged(service.config, machine, service.engine, service._worker):
            return {}, ""
        return results.identity(service.config, machine, service.engine, service._worker), service._accelerator

    def snapshot(self) -> dict:
        current, accelerator = self._identity()
        rows = deepcopy(self._rows)
        run = self._optimization
        for row in rows:
            historical = row["objective"] == "optimize" and (
                not run or self._state != "complete" or not run.active(row))
            row["stale"] = historical or not results.matches(row, self.service.config, accelerator, current)
        fresh = [row for row in rows if not row["stale"] and row["validated"]]
        ranked = [row for row in fresh if row["objective"] == self._objective and row["extended"] == self._extended
                  and results.score(row) is not None]
        if self._objective == "optimize":
            best = next((row for row in ranked if run and row["id"] == run.winner
                         and run.original == self.service.config), None)
            fresh = ranked
        elif self._objective == "mcp":
            best = None
        else:
            best = max(ranked, key=results.score, default=None)
        verified = max((r["metrics"]["verified_context"] for r in fresh if r["metrics"].get("verified_context")), default=None)
        progress = deepcopy(self._progress)
        if self._timing.execution_id:
            progress.update(self._timing.snapshot(progress["total"]))
        if self._state == "running" and self._monitor.context_active:
            progress.update(self._monitor.context_load())
        return {"state": self._state, "busy": self.busy, "message": self._message, "objective": self._objective,
                "run_id": run.id if run else None, "run_ids": list(run.ids) if run else [],
                "quick_context": run.quick_context if run else None, "tune_kv": run.tune_kv if run else False,
                "resume": run.resume if run else False, "reused": run.reused if run else 0,
                "baseline_id": run.baseline if run else None, "target_context": run.target if run else None,
                "find_fit": run.find_fit if run else False, "models": deepcopy(run.models) if run else [],
                "fit_context": run.fit if run else None, "estimated_safe": run.estimate if run else None,
                "extended": self._extended, "progress": progress, "results": rows,
                "best_id": best["id"] if best else None, "verified_context": verified}

    def recommendation(self, id: str) -> Config:
        current, accelerator = self._identity()
        if not self.busy:
            for row in self._rows:
                if row["id"] == id and results.score(row) is not None:
                    if "mcp" in (self._objective, row["objective"]):
                        break
                    if "optimize" in (self._objective, row["objective"]) and self.snapshot()["best_id"] != id:
                        break
                    trial = results.candidate(row, self.service.config, accelerator, current)
                    if trial:
                        return trial
        raise ProviderError("local_stale", "No current validated result. Run a new benchmark.", 409)

    async def start(self, objective: str, extended: bool, *, target_context: int | None = None,
                    find_fit: bool = False, model_ids: list[str] | None = None, remote: bool = False,
                    quick_context: int | None = None, resume: bool = False, tune_kv: bool = False) -> None:
        from . import telemetry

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
        if objective == "mcp" and (extended or not service.config.tools):
            raise _error("Enable tools on the managed model and choose the short synthetic tool check.")
        run = None
        if objective == "optimize":
            from .service import valid_benchmark_target

            ids = [] if model_ids is None else model_ids
            options = dict(objective=objective, extended=extended, target_context=target_context, find_fit=find_fit,
                           model_ids=ids, resume=resume, tune_kv=tune_kv)
            if quick_context is not None:
                options["quick_context"] = quick_context
            if not valid_benchmark_target(options):
                raise ProviderError("local_benchmark", "Confirm an extended test and choose a fixed context.", 400)
            base = service.config.updated({"engine": service.engine, "accelerator": service._accelerator})
            if (tune_kv and (base.engine != "llama" or base.tuning.get("flash_attention") == "off")
                    or quick_context is not None and quick_context < base.max_tokens):
                raise ProviderError("local_benchmark", "Invalid Quick, resume or llama.cpp cache settings.", 400)
            optimizer.target(base, target_context, find_fit=find_fit)
            run = _Optimization(self, base, target_context, find_fit, list(ids), remote, quick_context, resume, tune_kv)
        elif (target_context is not None or find_fit is not False or model_ids is not None
              or quick_context is not None or resume is not False or tune_kv is not False):
            raise ProviderError("local_benchmark", "Only optimization accepts a target, fit search or model queue.", 400)
        self._timing = Progress(run.id if run else secrets.token_hex(16), perf_counter)
        self._optimization = run
        self._objective, self._extended = objective, extended
        self._state, self._message = "running", "Checking the host."
        self._progress = {"index": 0, "total": 0, "context": None, "message": ""}
        self._current, self._device, self._monitor = {}, service._accelerator, _Monitor(None)
        telemetry.restart()
        self._task = asyncio.create_task(self._run(service.engine))

    async def cancel(self) -> None:
        if self.busy:
            if self._state == "running":
                self._state, self._message = "cancelling", "Cancelling the local benchmark."
                if self._timing.stage != "restoring":
                    self._timing.enter("cancelling")
                self._timing.pacing = False
                if self._operation:
                    self._operation.cancel()
            await asyncio.shield(self._task)

    def _check(self) -> None:
        if self._state == "cancelling" or self.service._closed:
            raise asyncio.CancelledError

    def _report(self, message: str) -> None:
        self._progress["message"] = message

    @contextmanager
    def _reporting(self, update=None):
        # A delayed callback must not move the next workload's clock or revive its telemetry.
        active = True

        def report(message: str) -> None:
            if active and self._state == "running":
                self._report(message)
                if update:
                    update(message)

        try:
            yield report
        finally:
            active = False

    async def _checks(self, suite, worker, trial: Config) -> dict:
        index = 0

        def checking(message: str) -> None:
            nonlocal index
            # Both synthetic suites report once, immediately before each check.
            index += 1
            self._timing.enter("checks", index, len(suite.CHECKS))

        self._timing.enter("checks")
        with self._reporting(checking) as progress:
            return await suite.evaluate(worker, trial, progress=progress)

    async def _workload(self, worker, trial: Config, monitor: _Monitor, length: int | None, parallel: int,
                        index: int = 1, total: int = 1) -> dict:
        def streaming(message: str) -> None:
            monitor.context_active = length is not None and message == workload.STREAMING
            if monitor.context_active:
                self._timing.enter("context")

        if length is not None:
            self._timing.enter("calibrating")
        else:
            self._timing.enter("speed", index, total)
        try:
            with self._reporting(streaming) as progress:
                return await workload.measure(worker, trial, trial.engine, context=length, parallel=parallel,
                                              progress=progress)
        finally:
            monitor.context_active = False
            if self._state == "running":
                self._timing.enter("preparing")

    async def _measure(self, worker, trial: Config, monitor: _Monitor, launch: bool) -> dict:
        startup = None
        if launch:
            self._timing.enter("loading")
            started = perf_counter()
            with self._reporting() as progress:
                if self._optimization:
                    # The cache loader can include local file names in its progress messages.
                    self._report("Starting and verifying the cached model.")
                    progress = lambda _: None
                await worker.start(trial, trial.engine, accelerator=trial.accelerator, progress=progress,
                                   update=False, offline=True)
            startup = (perf_counter() - started) * 1000
        if self._optimization:
            return await self._optimization.measure(worker, trial, monitor, startup)
        if (not worker.verified or not worker.running or worker.accelerator != trial.accelerator
                or worker.version != self._current["version"] or worker.revision != self._current["revision"]):
            raise _error("The verified engine or model changed. Restart the managed server.")
        if self._objective == "mcp":
            from . import tool_checks

            if worker is not self.service._worker or not trial.tools or self._extended:
                raise _error("Check tools on the current verified managed server only.")
            checks = await self._checks(tool_checks, worker, trial)
            if (not worker.verified or not worker.running or worker.accelerator != trial.accelerator
                    or worker.version != self._current["version"] or worker.revision != self._current["revision"]):
                raise _error("The managed model changed while checking tools.")
            return dict(checks, retained=None, verified_context=None, startup_mode="already_running", startup_ms=None)
        parallel = trial.concurrency if self._objective == "throughput" else 1
        length = trial.context if self._objective == "context" else None
        # Host power counters cover the GPU, not the CPU or the entire system.
        monitor.measuring = trial.accelerator != "cpu"
        samples = []
        repetitions = 3 if self._objective == "sustained" else 1
        for index in range(1, repetitions + 1):
            sample = await self._workload(worker, trial, monitor, length, parallel, index, repetitions)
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

    async def _sample(self, trial: Config) -> dict:
        monitor = self._monitor = _Monitor(self._monitor.swap, strict=self._optimization is not None)
        await monitor.sample()
        self._check()
        service = self.service
        launch = service._worker is None
        if launch:
            if self._objective == "mcp":
                raise _error("The current managed server is no longer running.")
            service._worker = managed.Managed()
        task = self._operation = asyncio.create_task(self._measure(service._worker, trial, monitor, launch))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=_POLL)
                if not task.done():
                    await monitor.sample()
            await monitor.sample()
            metrics = task.result()
        finally:
            self._operation = None
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._check()
        monitor.finish(metrics)
        return metrics

    async def _trial(self, trial: Config, original: Config, weights: dict) -> dict:
        metrics = await self._sample(trial)
        metrics.update(weights)
        row = results.record(self._current, original, self._device, trial, self._objective, self._extended,
                             metrics, metrics["retained"] is not False)
        return await self._save(row)

    async def _save(self, row: dict) -> dict:
        self._timing.enter("saving")
        try:
            self._rows = await asyncio.to_thread(results.save, self._rows, row)
        except OSError:
            raise _error("Could not save benchmark results. Check disk space and permissions.") from None
        return row

    async def _machine(self) -> dict:
        machine = await self.service._hardware(refresh=True)
        if self.service.config.weights_id or self._optimization and self._optimization.queue:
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
                and "gpu_reserve_mb" not in config.tuning and self._objective not in ("context", "model", "quality", "mcp"))
        if (vary or trials != [config]) and not config.weights_id:
            root = config_dir().absolute() / "local-inference" / config.engine
            if not await asyncio.to_thread(weights.cached, config, config.engine, root):
                raise _error("Cannot restart offline. Check the cached weights before benchmarking.")
        measured = pace_variants = False
        for index, trial in enumerate(trials, 1):
            self._check()
            self._progress = dict(index=index, total=len(trials), context=trial.context,
                                  settings=results._runtime(trial), message="")
            # The first worker is already loaded; later variants include a restart. Ladder windows all differ.
            self._timing.begin(index, discovering=vary and index == 1, pace=pace_variants)
            if trial != config or index > 1:
                if service._worker:
                    await self._unload()
                self._check()
                if self._objective == "context":
                    machine = await self._machine()
                    option = await asyncio.to_thread(_option, trial, machine)
                    if not option.get("eligible") or not option.get("installed") or option.get("code"):
                        raise _error("Stopped before the next context. Check available memory and engine compatibility.")
            row = await self._trial(trial, original, details)
            self._timing.done(measured=pace_variants and row["validated"])
            if not row["validated"]:
                raise _error("The context retention check failed. No longer contexts were attempted.")
            measured |= results.score(row) is not None
            if index == 1 and vary:
                self._check()
                await self._unload()
                # Free the original allocation before estimating headroom for alternatives.
                machine = await self._machine()
                trials.extend(await asyncio.to_thread(_variants, config, machine, self._objective))
                self._progress["total"] = len(trials)
                pace_variants = all(t.context == config.context for t in trials)
                self._timing.discovering = False
        if self._objective == "mcp":
            return "Synthetic tool checks complete. No real tools ran. Saved settings are unchanged."
        if not measured:
            return "Inference completed, but the selected metric was unavailable. No recommendation."
        if self._objective in ("quality", "model"):
            return "Verified the active weights only. Precision and estimated size are not quality scores."
        if self._objective == "power":
            return "Ranked by output tokens per second per sampled GPU watt, not whole-system power."
        if self._objective == "sustained":
            return "Measured three consecutive workloads per trial. Ranked by the slowest throughput."
        return "Benchmark complete. Saved settings are unchanged."

    def _check_stopped(self, error: Exception | None = None) -> None:
        service = self.service
        failed = isinstance(error, ProviderError) and error.code == "local_stop"
        if failed or service._error_code == "local_stop" or getattr(service._worker, "stop_pending", False) is True:
            message = getattr(service._worker, "stop_message", "") or (error.message if failed else service._message)
            service._state, service._error_code = "error", "local_stop"
            service._message = message or "Could not stop the managed server. Try Stop again."
            raise ProviderError("local_stop", service._message, 503)

    async def _unload(self) -> None:
        self._timing.enter("unloading")
        await self.service._stop()
        if self._state == "running":
            self._timing.enter("preparing")

    async def _restore(self, engine: str) -> None:
        service = self.service
        self._timing.pacing = False
        self._report("Checking host safety before restoring the original local server.")
        if service._worker:
            await self._unload()
        if service._closed:
            return
        self._timing.enter("restoring")
        try:
            await self._monitor.recheck()
        except ProviderError as exc:
            service._message = (exc.message + " The original server is stopped. Saved settings are unchanged."
                                " Restart it manually when memory and temperature are safe.")
            raise _error(service._message) from None
        if service._closed:
            return
        self._report("Restoring the original local server.")
        try:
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
        except Exception as exc:
            self._check_stopped(exc)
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
                if self._optimization:
                    message = await self._optimization.run(machine)
                else:
                    message = await self._run_trials(config, machine)
                self._check()
            except ProviderError as exc:
                self._check_stopped(exc)
                raise
            finally:
                # Cancellation targets only the workload, never a worker stop or rollback.
                self._check_stopped()
                if service._worker is not worker or service.state != "ready":
                    await self._restore(engine)
            self._check()
            if self._optimization:
                machine = await self._machine()
                self._check()
                if (service.state != "ready" or not _unchanged(service.config, machine, engine, service._worker)
                        or results.identity(service.config, machine, engine, service._worker) != self._current):
                    raise _error("The original engine, hardware or model changed. No recommendation.")
        except asyncio.CancelledError:
            state, message = "cancelled", "Benchmark cancelled. Saved settings are unchanged."
        except ProviderError as exc:
            state, message = "error", exc.message
        except Exception:
            state, message = "error", "The local benchmark failed. Check the managed server."
        self._state, self._message = state, message
        self._timing.finish(state)
        self._report("")


class _Optimization:
    """One in-memory consent boundary. Saved measurements alone can never authorize Apply."""

    def __init__(self, bench: Benchmark, base: Config, target: int, find_fit: bool, queue: list[str], remote: bool,
                 quick_context: int | None, resume: bool, tune_kv: bool):
        self.bench, self.base = bench, base
        self.original = bench.service.config
        self.target, self.find_fit = target, find_fit
        self.queue, self.remote = queue, remote
        self.quick_context, self.resume, self.tune_kv = quick_context, resume, tune_kv
        self.reused = 0
        self.scope = ""
        self.previous = []
        self.id = secrets.token_hex(16)
        self.ids: list[str] = []
        self.models: list[dict] = []
        self.baseline = self.winner = None
        self.already_best = False
        self.context_priority = False
        self.fit = self.estimate = None
        self.identity = {}
        self.index = 0

    def active(self, row: dict) -> bool:
        return (row["objective"] == "optimize" and row["run_id"] == self.id and row["id"] in self.ids
                and row["model_index"] == 1 and row["context"] == self.fit and not row["metrics"].get("screening")
                and row["target_context"] == self.target and row["find_fit"] is self.find_fit)

    def _verify(self, worker, trial: Config) -> None:
        self.bench._check()
        if (worker.verified is not True or worker.running is not True or worker.accelerator != trial.accelerator
                or worker.version != self.identity["version"] or worker.revision != self.identity["revision"]):
            raise _error("The verified accelerator, engine or model changed during optimization.")
        expected = runtime_options.requested(trial, trial.engine, trial.accelerator)
        effective = getattr(worker, "effective", None)
        if self.tune_kv and not runtime_options.kv_confirmed(self.base, trial, effective):
            raise ProviderError("invalid_settings", "The engine did not confirm the KV cache settings.", 409)
        if effective is not None:
            if type(effective.get("context")) is not int or effective["context"] != trial.context:
                raise _error("The engine did not confirm the requested context.")
            for key, value in expected.items():
                if key in effective and value not in (-1, "auto") and (
                        type(value) is not type(effective[key]) or effective[key] != value):
                    raise ProviderError("invalid_settings", "The engine did not confirm the tuning settings.", 409)

    async def measure(self, worker, trial: Config, monitor: _Monitor, startup: float) -> dict:
        from . import quality

        endpoint = worker.url, worker.model, worker.api_key
        full = (trial.accelerator == "vulkan" and trial.gpu_layers != self.base.gpu_layers
                and optimizer.valid_layer_total(trial, trial.gpu_layers))

        def verify():
            self._verify(worker, trial)
            if full:
                effective = getattr(worker, "effective", None) or {}
                if any(type(effective.get(k)) is not int or effective[k] != trial.gpu_layers
                       for k in ("gpu_layers", "gpu_layers_total")):
                    raise ProviderError("invalid_settings", "The runtime did not confirm full GPU offload.", 409)
            if endpoint != (worker.url, worker.model, worker.api_key):
                raise _error("The model endpoint changed during optimization.")

        async def sample(length: int | None, index: int = 1):
            data = await self.bench._workload(worker, trial, monitor, length, 1, index, 3)
            verify()
            if (not _number(data.get("total_ms")) or any(not _number(value) for key, value in data.items()
                                                         if key != "retained" and value is not None)):
                raise _error("Incomplete local measurement. No recommendation.")
            return data

        self._verify(worker, trial)
        monitor.measuring = trial.accelerator != "cpu"
        retrieval = await sample(trial.context)
        retained = retrieval.get("miss_tokens") is None and results.calibrated(trial, retrieval)
        miss = (retrieval.get("retained") is False and retrieval.get("verified_context") is None
                and results.calibrated_count(trial, retrieval, retrieval.get("miss_tokens")))
        completion = retrieval.get("completion_tokens")
        if (not (retained or miss) or type(completion) is not int
                or not 1 <= completion <= min(trial.max_tokens, 128, trial.context // 8)):
            raise ProviderError("local_context", "Could not validate the calibrated prompt.", 409)
        evidence = dict(startup_mode="cached", startup_ms=startup, parallel=1, retained=retained,
                        context_prompt_tokens=retrieval.get("prompt_tokens"),
                        verified_context=retrieval["verified_context"] if retained else None)
        # End-to-first includes request overhead; keep it distinct from engine prefill telemetry.
        ttft = retrieval.get("ttft_ms")
        if not ttft or ttft > retrieval["total_ms"]:
            ttft = None
        rate = 1000 * retrieval["verified_context"] / ttft if retained and ttft else None
        evidence.update(context_ttft_ms=ttft, context_input_tps=rate if _number(rate) else None,
                        context_prompt_tps=retrieval.get("prompt_tps") or None,
                        context_generation_tps=retrieval.get("generation_tps") or None)
        effective = getattr(worker, "effective", None) or {}
        if self.tune_kv:
            for key in ("kv_k", "kv_v", "flash_attention"):
                if key in effective and effective[key] == trial.tuning.get(key):
                    evidence["observed_" + key] = effective[key]
        layers, total = effective.get("gpu_layers"), effective.get("gpu_layers_total")
        if type(layers) is int and layers >= 0:
            evidence["observed_gpu_layers"] = layers
            if trial.accelerator == "vulkan" and optimizer.valid_layer_total(trial, total) and 0 < layers <= total:
                evidence["observed_gpu_layers_total"] = total
        if self.bench._progress["phase"] == "search" or not retained:
            return evidence
        try:
            answers = await self.bench._checks(quality, worker, trial)
        except ProviderError as exc:
            # An ungradable answer affects this trial only. Never retry a transport or safety failure here.
            if exc.code != "local_benchmark" or exc.http_status != 502:
                raise
            verify()
            return dict(evidence, generation_tps=None, quality_passed=None)
        verify()
        samples = [await sample(None, index) for index in range(1, 4)]
        monitor.measuring = False
        if not all(s.get("generation_tps") and s.get("throughput_tps") and _number(s.get("ttft_ms")) for s in samples):
            return dict(evidence, **answers, generation_tps=None, repetitions=3)
        # Keep the median-speed sample's actual token counts, throughput and time to first token together.
        median = sorted(samples, key=lambda s: s["generation_tps"])[1]
        return dict(median, **evidence, **answers, repetitions=3)

    def _check_host(self, model: Config, machine: dict) -> None:
        current = self.bench._current
        if (self.bench.service.config != self.original or results.hardware_key(machine) != current["hardware"]
                or not _installed(self.base, machine, self.base.engine, current["version"], current["revision"])):
            raise _error("The host, engine installation or active weights changed. Start a new test.")
        if self.index > 1:
            key = self.queue[self.index - 2]
            selected = model_queue.resolve(self.base, machine["library"], [key], remote=self.remote)
            if selected != [model]:
                raise _error("The comparison weights changed. Refresh the model library.")
        if not model.weights_id:
            root = config_dir().absolute() / "local-inference" / model.engine
            pinned = model if model.revision else model.updated({"revision": current["revision"]})
            if not weights.cached(model, model.engine, root) or (
                    pinned != model and not weights.cached(pinned, model.engine, root)):
                raise _error("Cannot restart offline. Check the cached weights before optimizing.")
        if model.accelerator == "vulkan" and optimizer.ambiguous_vulkan(machine):
            raise _error("Cannot verify which GPU memory budget llama.cpp will use with multiple Vulkan adapters. "
                         "Optimize with just one Vulkan adapter available or select another accelerator.")
        option = _option(model, machine)
        allocation = option.get("allocation")
        if not fit_search._memory_known(model, machine) or (
                allocation and model.accelerator != "cpu" and not _number(allocation.get("gpu_budget_gb"))):
            raise _error("Cannot verify the available memory budget. No optimization recommended.")
        if (not option.get("installed") or not option.get("compatible") or option.get("code") not in ("", "local_memory")
                or not compatibility.meets(model.engine, current["version"], option["minimum"])):
            raise _error("The selected runtime, accelerator or weights cannot be used offline.")

    async def _release(self) -> None:
        service = self.bench.service
        if service._worker:
            await self.bench._unload()
            # Don't share a dashboard probe that started with the previous model still allocated.
            service._probe = service._scan = None
        self.bench._check()

    async def _fresh(self, model: Config) -> dict:
        await self._release()
        machine = await self.bench._machine()
        await asyncio.to_thread(self._check_host, model, machine)
        self.bench._check()
        return machine

    def _progress(self, trial: Config, phase: str, index: int, total: int) -> None:
        self.bench._timing.begin(index, limit=phase == "search", pace=phase != "search" and not self.previous)
        self.bench._progress = dict(model_index=self.index, model_total=1 + len(self.queue), model=self.identity["repo"],
                                    phase=phase, index=index, total=total, context=trial.context,
                                    settings=results._runtime(trial), message="Checking the offline installation and memory.")

    async def _limit(self, model: Config, trial: Config, *, screening: bool = False) -> int | None:
        valid = (optimizer.valid_change(model, trial, tune_kv=True) if self.tune_kv
                 else optimizer.valid_change(model, trial))
        if (not valid or trial.context > self.target or screening and trial.context != self.quick_context
                or not screening and not self.find_fit and trial.context != self.target):
            raise _error("The trial does not match the requested model or context.")
        machine = await self._fresh(model)
        safe = await asyncio.to_thread(fit_search._estimate, trial, machine)
        self.bench._check()
        return safe

    async def _launch(self, trial: Config) -> tuple[dict, str]:
        try:
            metrics = await self.bench._sample(trial)
        except ProviderError as exc:
            if exc.code == "invalid_settings":
                return {}, "The runtime did not support or confirm these settings."
            raise
        if not metrics["retained"]:
            return metrics, "The model did not verify retrieval at the calibrated prompt length."
        return metrics, ""

    async def _model(self, model: Config, summary: dict) -> str:
        self.identity = dict(self.bench._current, repo=summary["model"],
                             quant=model.llama_quant if model.engine == "llama" else "",
                             revision=model.revision or self.bench._current["revision"])
        try:
            target = optimizer.target(model, self.target, find_fit=self.find_fit)
        except ProviderError:
            self._progress(model, "search" if self.find_fit else "optimize", 0, 0)
            return "Not tested: the requested context isn't supported by this model."
        self._progress(target, "search" if self.find_fit else "optimize", 0, 0)
        machine = await self._fresh(model)
        strix = target.engine == "llama" and target.accelerator == "vulkan" and optimizer.strix_halo(machine)
        search_total = fitted = None
        if self.find_fit and self.previous:
            safe = await asyncio.to_thread(fit_search._estimate, target, machine)
            fitted = trial_resume.fitted(self, target, safe, strix)
            if fitted and fitted.context <= (await self._limit(model, fitted) or 0):
                target = fitted
            else:
                fitted = None
        if self.find_fit and not fitted:
            count = 0

            async def probe(trial: Config) -> bool:
                nonlocal count, search_total
                count += 1
                self._progress(trial, "search", count, fit_search.MAX_PROBES)
                limit = await self._limit(model, trial)
                if limit is None or limit < max(512, model.max_tokens):
                    self.bench._timing.done()
                    raise ProviderError("local_trial_skipped", "No usable memory estimate for this model.", 409)
                if trial.context > limit:
                    # A falling budget rules out this size, but says nothing about retrieval.
                    self.bench._timing.done()
                    return False
                metrics, reason = await self._launch(trial)
                self.bench._timing.done()
                if not metrics:
                    raise ProviderError("local_trial_skipped", reason, 409)
                if metrics["retained"]:
                    search_total = metrics.get("observed_gpu_layers_total")
                return metrics["retained"]

            target, safe = await fit_search.search(target, machine, probe)
        elif not self.find_fit:
            safe = await asyncio.to_thread(fit_search._estimate, target, machine)
        self.bench._check()
        summary["estimated_safe"] = safe
        if self.index == 1:
            self.estimate = safe
        if safe is None:
            return "Not tested: the model limits or memory budget could not be estimated."
        if target is None:
            if safe < max(512, model.max_tokens):
                return "Not tested: the estimated memory limit is below the minimum permitted context."
            return "No successful prompt retrieval in the bounded search. This is not a measured maximum."

        finalists = None
        if self.quick_context and self.quick_context < target.context:
            screen = target.updated({"context": self.quick_context})
            screened, _, search_total = await self._group(model, summary, screen, machine, strix, search_total,
                                                          screening=True)
            finalists = [trial.updated({"context": target.context}) for trial, row in screened if not row["baseline"]]
        ranked, reason, _ = await self._group(model, summary, target, machine, strix, search_total, finalists=finalists)
        if not ranked:
            return "No validated trial. " + reason
        if self.index == 1:
            _, best = ranked[0]
            self.context_priority = len(ranked) > 1 and all(r["metrics"]["context_priority"] for _, r in ranked)
            self.already_best = best["settings"] == results._runtime(self.original)
            self.winner = None if self.already_best else best["id"]
        if len(ranked) == 1:
            return "Only one setting validated. No speed comparison. Clear relevant tuning back to Auto to try more."
        return ""

    def _may_reuse(self, remaining: list[Config]) -> bool:
        # Don't forecast a full trial for a possible cache hit. Only match() can authorize reuse later.
        if not self.previous:
            return False
        settings = [results._runtime(candidate) for candidate in remaining]
        return any(row["validated"] and row["model_index"] == self.index and row["settings"] in settings
                   for row in self.previous)

    async def _group(self, model: Config, summary: dict, target: Config, machine: dict, strix: bool,
                     total: int | None, *, screening: bool = False, finalists: list[Config] | None = None) -> tuple:
        def choices() -> list[Config]:
            options = {"tune_kv": True} if self.tune_kv else {}
            trials = optimizer.variants(target, machine, gpu_layers_total=total, **options)
            if (not trials or trials[0] != target or len(trials) > optimizer.MAX_TRIALS
                    or any(t.context != target.context for t in trials)):
                raise _error("Invalid optimization choices.")
            return trials

        # A Quick final is always baseline plus at most one eligible challenger, even after a placement report.
        trials = choices() if finalists is None else [target]
        prioritize = strix and target.context >= 32768
        phase = "screen" if screening else "optimize"
        self._progress(target, phase, 0, 0)
        details = await asyncio.to_thread(_weights, target, machine)
        ranked = []
        for index, trial in enumerate(trials, 1):
            count = 2 if finalists else len(trials)
            self._progress(trial, phase, index, count)
            timing = self.bench._timing
            timing.limit = bool(finalists) and index == 1
            limit = await self._limit(model, trial, screening=screening)
            if limit is None or trial.context > limit:
                metrics, reason = {}, "Not tested: the memory estimate is missing or exceeds the available budget."
            else:
                metrics = trial_resume.match(self, trial, baseline=index == 1, screening=screening, prioritize=prioritize)
                if metrics:
                    await self.bench._monitor.sample()
                    self.bench._check()
                    reason = ""
                else:
                    timing.pacing = not self._may_reuse(trials[index:])
                    metrics, reason = await self._launch(trial)
            if metrics.get("retained"):
                if not screening:
                    summary["fit_context"] = trial.context
                    if self.index == 1:
                        self.fit = trial.context
                if metrics.get("quality_passed") is None:
                    reason = "An answer was invalid or incomplete. No quality score for this trial."
                elif not metrics.get("generation_tps"):
                    reason = "Three complete speed measurements weren't available."
                elif not metrics.get("quality_passed"):
                    reason = "No answer checks passed."
            else:
                metrics.update(retained=False, verified_context=None, generation_tps=None)
            metrics["context_priority"] = prioritize and not reason and bool(metrics.get("context_input_tps"))
            metrics["resume_scope"] = self.scope
            if self.tune_kv:
                metrics["tune_kv"] = True
            if self.quick_context:
                metrics["quick_context"] = self.quick_context
            if screening:
                metrics["screening"] = True
            metadata = dict(run_id=self.id, model_index=self.index, baseline=index == 1, reason=reason,
                            target_context=self.target, find_fit=self.find_fit)
            row = results.record(self.identity, self.original, self.base.accelerator, trial, "optimize", True,
                                 {**metrics, **details}, not reason, optimization=metadata)
            if not reason and results.score(row, screening=screening) is None:
                raise _error("Incomplete answer checks. No recommendation.")
            if reason:
                timing.pacing = False
            await self.bench._save(row)
            timing.done(measured=not reason and "reused_at" not in metrics)
            self.ids.append(row["id"])
            if "reused_at" in metrics:
                self.reused += 1
            if not screening and self.index == 1 and index == 1:
                self.baseline = row["id"]
            if not reason:
                ranked.append((trial, row))
            if index == 1:
                if strix and "observed_gpu_layers_total" in metrics:
                    total = metrics["observed_gpu_layers_total"]
                    if finalists is None:
                        trials[1:] = choices()[1:]
                if finalists:
                    menu = choices()[1:]
                    for candidate in finalists:
                        if candidate in menu and target.context <= (await self._limit(model, candidate) or 0):
                            trials.append(candidate)
                            break
                    timing.limit = False
                self.bench._progress["total"] = len(trials)
        # One missing timing switches the entire comparison back to short speed. First wins ties.
        use_input = all(r["metrics"]["context_priority"] for _, r in ranked)
        ranked.sort(key=lambda pair: (pair[1]["metrics"]["quality_passed"],
                                      pair[1]["metrics"]["context_input_tps"] if use_input else 0,
                                      pair[1]["metrics"]["generation_tps"]), reverse=True)
        return ranked, reason, total

    async def run(self, machine: dict) -> str:
        extras = await asyncio.to_thread(model_queue.resolve, self.base, machine.get("library", []), self.queue,
                                         remote=self.remote)
        self.scope = results._digest(dict(config=asdict(self.original), current=self.bench._current, models=self.queue,
                                          comparisons=[asdict(c) for c in extras], remote=self.remote, target=self.target,
                                          find_fit=self.find_fit, quick_context=self.quick_context, tune_kv=self.tune_kv))
        if self.resume:
            self.previous = await asyncio.to_thread(trial_resume.source, self)
        models = [self.base, *extras]
        for self.index, model in enumerate(models, 1):
            await asyncio.to_thread(self._check_host, model, machine)
        await self.bench._monitor.sample()
        self.bench._check()
        worker = self.bench.service._worker
        if (self.bench.service.state != "ready" or worker.accelerator != self.base.accelerator
                or worker.revision != self.bench._current["revision"] or worker.version != self.bench._current["version"]
                or self.base.revision and self.base.revision != worker.revision):
            raise _error("The original server is no longer verified. Start a new test.")
        for self.index, model in enumerate(models, 1):
            summary = dict(model=model.resolve(model.engine), fit_context=None, estimated_safe=None, reason="")
            self.models.append(summary)
            try:
                summary["reason"] = await self._model(model, summary)
            except ProviderError as exc:
                if exc.code == "local_trial_skipped":
                    summary["reason"] = exc.message
                elif exc.code == "local_context":
                    summary["fit_context"] = None
                    if self.index == 1:
                        self.fit = None
                    summary["reason"] = "Could not verify the prompt size, token usage or complete reply for this model."
                else:
                    raise
            self.bench._check()
        first = self.models[0]["reason"]
        if self.context_priority:
            first = ("Ranked by answer checks, then verified long-prompt tokens per second to first token, "
                     "then median generation speed over three short prompts.")
        if not self.winner:
            if self.already_best:
                return (first + " The saved settings already ranked first among the active model's trials.").strip()
            return first + " No recommendation for the active model. Settings are unchanged."
        note = f"Verified a smaller setting of {self.fit} tokens, not a maximum. " if self.fit < self.target else ""
        return (note + (first or "Ranked by answer checks, then median generation speed over three short prompts.")
                + " Four synthetic checks are not a general quality score. Settings are unchanged.")
