"""One local inference endpoint per proxy. Only a confirmed action or saved autostart launches a worker."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from ..providers.errors import ProviderError
from ..settings import config_dir
from . import compatibility, hardware, profiles, results
from .config import Config, presets

if TYPE_CHECKING:
    from .managed import Managed


_PROBE_SECONDS = 60
_RETRY = {"local_build", "local_accelerator", "local_architecture", "local_format", "local_memory"}
_RECOVERY = {
    "local_build": "Update or repair this engine, or try another build.",
    "local_accelerator": "Check GPU drivers or use a different accelerator.",
    "local_architecture": "Update the engine or choose another supported runtime.",
    "local_format": "Check the model repository and weight format.",
    "local_memory": "Free memory, shorten the context or choose smaller weights.",
    "local_disk": "Check free disk space and storage permissions.",
    "local_download": "Check the connection and repository before trying again.",
    "local_install": "Check installation requirements and try Update.",
    "local_load": "Check model compatibility and memory before restarting.",
    "local_validation": "Check the model settings and restart to verify inference.",
}


def _proposal(row: dict[str, Any]) -> dict[str, str]:
    return {key: row[key] for key in ("engine", "accelerator", "repo")}


def _planned(config: Config, machine: dict[str, Any]) -> dict[str, Any]:
    from . import planning, weights

    if config.mode == "managed":
        root = config_dir().absolute() / "local-inference"
        cached = {engine: True for engine in ("llama", "mlx", "vllm") if weights.cached(config, engine, root / engine)}
        machine = {**machine, "weights_cached": cached}
    return planning.plan(config, machine)


def _details(config: Config) -> dict[str, Any]:
    from . import telemetry, weights

    sample = telemetry.sample()
    inventory = weights.inventory(config_dir() / "local-inference")
    return {"profiles": profiles.saved(config), "can_restore": profiles.last_working() is not None,
            "inventory": inventory, "telemetry": sample}


class LocalService:
    def __init__(self) -> None:
        self.config = Config.load()
        self.queued = 0
        self.active = 0  # held by the registry through the final response write
        self._samples: deque[dict[str, Any]] = deque(maxlen=120)
        self._controls = asyncio.Lock()
        self._closed = False
        self._checking = 0
        self._probe: asyncio.Task[dict[str, Any]] | None = None
        self._expires = 0.0
        self._worker: Managed | None = None
        self._fallback: dict[str, str] | None = None
        self._offered_format = ""
        self._failures: list[dict[str, str]] = []
        self._accelerator = ""
        self._error_code = ""
        self._starting: asyncio.Task[None] | None = None
        self._state = "stopped"
        self._engine = self.config.engine if self.config.mode == "managed" else self.config.mode
        self._message = ""
        self._committing = False
        try:
            from .benchmark import Benchmark
            self.benchmark = Benchmark(self)
        except Exception:
            logging.getLogger(__name__).warning("Local benchmarks unavailable.")
            self.benchmark = None

    def start_lifespan(self) -> None:
        self._closed = False
        if self.config.mode == "managed" and self.config.autostart and self._state == "stopped":
            self._launch(update=False)

    async def close(self) -> None:
        self._closed = True
        async with self._controls:
            try:
                if self.benchmark:
                    await self.benchmark.cancel()
            finally:
                await self._stop()

    @property
    def state(self) -> str:
        if self.config.mode != "managed":
            return self.config.mode
        if self._state == "ready" and not (self._worker and self._worker.running and self._worker.verified):
            return "error"
        return self._state

    @property
    def engine(self) -> str:
        return self._engine if self.state == "ready" else self.config.mode

    @property
    def version(self) -> str:
        return self._worker.version if self.state == "ready" and self._worker else ""

    @property
    def effective_context(self) -> int | None:
        effective = getattr(self._worker, "effective", None) if self.state == "ready" else None
        value = effective.get("context") if effective else None
        return value if type(value) is int and value > 0 else None

    @property
    def api_key(self) -> str:
        return getattr(self._worker, "api_key", "") if self.state == "ready" else ""

    def target(self) -> tuple[Config, str, str]:
        if self._closed or self._controls.locked() or self.benchmark and self.benchmark.busy:
            raise ProviderError("local_busy", "The local server is changing. Try again shortly.", 409)
        config = self.config
        if config.mode == "external" and config.url and config.model:
            return config, config.url, config.model
        if self.state == "ready" and self._worker:
            return config, self._worker.url, self._worker.model
        raise ProviderError("local_unavailable", "The local model is not running. Check Local in the dashboard.", 503)

    def cards(self) -> list[dict[str, Any]]:
        try:
            config, _, _ = self.target()
        except ProviderError:
            return []
        return [{"id": config.model_id, "object": "model", "owned_by": "local", "created": int(time.time()),
                 "context_length": min(config.context, self.effective_context or config.context),
                 "max_output_tokens": config.max_tokens,
                 "capabilities": {"chat": True, "stream": True, "tools": config.tools,
                                  "vision": config.vision, "structured": config.structured}}]

    def record(self, *, model: str, duration_ms: int, first_ms: int | None, prompt: int | None,
               completion: int | None, ok: bool) -> None:
        self._samples.append({"at": int(time.time()), "model": model, "duration_ms": duration_ms,
                              "first_ms": first_ms, "prompt": prompt, "completion": completion, "ok": ok})

    async def _hardware(self, *, refresh: bool = False) -> dict[str, Any]:
        # Share an in-flight probe even when a dashboard request disconnects.
        now = time.monotonic()
        if self._probe is None or self._probe.done() and (refresh or now >= self._expires):
            self._probe = asyncio.create_task(asyncio.to_thread(hardware.detect))
            self._expires = now + _PROBE_SECONDS
        machine = await asyncio.shield(self._probe)
        return {**machine, "scope": "proxy"}

    def _measurements(self) -> dict[str, Any]:
        if self.benchmark:
            return self.benchmark.snapshot()
        return {"state": "unavailable", "busy": False, "results": [], "verified_context": None}

    async def _plan(self, config: Config, machine: dict[str, Any], measurements: dict | None = None) -> dict[str, Any]:
        if config == self.config and config.mode == "managed":
            data = measurements or self._measurements()
            rows = [row for row in data["results"] if row.get("stale") is False and row.get("validated") is True]
            machine = {**machine, "benchmarks": rows, "verified_context": data.get("verified_context")}
        result = await asyncio.to_thread(_planned, config, machine)
        if config == self.config and self.state == "ready" and (
            config.engine not in ("auto", self._engine) or config.accelerator not in ("auto", self._accelerator)
        ):
            # An approved exception is a runtime choice, not a change to the next startup plan.
            runtime = config.updated({"engine": self._engine, "accelerator": self._accelerator})
            actual = await asyncio.to_thread(_planned, runtime, machine)
            for row in result["candidates"]:
                if (row["engine"], row["accelerator"]) == (runtime.engine, runtime.accelerator):
                    match = next((other for other in actual["candidates"] if _proposal(other) == _proposal(row)), None)
                    if match:
                        row.update(match, eligible=False, recommended=False)
        return result

    def _evidence(self, config: Config, result: dict[str, Any]) -> dict[str, Any]:
        running = config == self.config and bool(self._worker and self._worker.running)
        for row in result["candidates"]:
            row["running"] = running and (row["engine"], row["accelerator"]) == (self._engine, self._accelerator)
            row["verified"] = (row["running"] and self.state == "ready" and row["compatible"]
                               and row["repo"] == config.resolve(self._engine))
            if row["verified"]:
                row.update(installed=True, status="ready", code="", reason="Verified inference on the running server.")
                if "context" in result:
                    result["context"].update(effective=self.effective_context, verified=row.get("verified_context"))
            elif config == self.config:
                for failure in self._failures:
                    if (row["engine"], row["accelerator"]) == (failure["engine"], failure["accelerator"]):
                        row["code"], row["reason"] = failure["code"], failure["message"]
                        row["recovery"] = _RECOVERY.get(failure["code"], "Review the settings and try again.")
        return result

    async def preview(self, settings: dict[str, Any]) -> dict[str, Any]:
        config = self.config.updated(settings)
        machine = await self._hardware()
        plan = await self._plan(config, machine)
        return {"hardware": machine, "plan": self._evidence(config, plan)}

    async def snapshot(self, *, models: list[str] | None = None, refresh: bool = False) -> dict[str, Any]:
        if refresh and self.benchmark and self.benchmark.busy:
            raise ProviderError("local_busy", "Wait for the benchmark to finish before detecting hardware.", 409)
        machine = await self._hardware(refresh=refresh)
        while True:
            config = self.config
            benchmark = self._measurements()
            plan, details = await asyncio.gather(self._plan(config, machine, benchmark), asyncio.to_thread(_details, config))
            if config == self.config:
                break
        state = self.state
        message, code = self._message, self._error_code
        if state == "error" and self._state == "ready":
            message, code = "The managed server is no longer verified. Start it again.", "local_validation"
        worker = self._worker if state == "ready" else None
        return {**details, "settings": asdict(config), "presets": presets(), "hardware": machine,
                "queued": getattr(self, "queued", 0), "benchmark": benchmark,
                "effective": getattr(worker, "effective", {}), "requested": getattr(worker, "requested", {}),
                "revision": getattr(worker, "revision", None),
                "plan": self._evidence(config, plan), "verified": state == "ready", "error_code": code,
                "accelerator": self._accelerator, "fallback": self._fallback.copy() if self._fallback else None,
                "state": state, "engine": self._engine, "model_id": self.config.model_id,
                "version": self.version or None, "failures": list(self._failures),
                "message": message, "active": self.active, "samples": list(self._samples), "models": models or []}

    async def check(self, url: str | None = None) -> list[str]:
        from .transport import models

        if self._closed or self._controls.locked() or self.benchmark and self.benchmark.busy:
            raise ProviderError("local_busy", "The local server is changing. Try again shortly.", 409)
        self._checking += 1
        try:
            if url is not None:  # An address from the form must never receive a managed server's key.
                return await models(url)
            config, endpoint, _ = self.target()
            names = await models(endpoint, api_key=self.api_key)
            # Managed IDs can be absolute paths to cached weights.
            return [config.model_id] if config.mode == "managed" else names
        finally:
            self._checking -= 1

    async def change(self, action: str, *, settings: dict[str, Any] | None = None, confirm: bool = False,
                     fallback: dict[str, str] | None = None) -> None:
        # A disconnected dashboard must not release the lock halfway through a file replace or a stop.
        changing = asyncio.create_task(self._change(action, settings, confirm, fallback))
        try:
            await asyncio.shield(changing)
        except asyncio.CancelledError:
            changing.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            raise

    async def _save(self, config: Config) -> None:
        if config.mode == "managed":
            await asyncio.to_thread(profiles.remember, config)
        await asyncio.to_thread(config.save)
        self.config = config

    async def _change(self, action: str, settings: dict[str, Any] | None, confirm: bool,
                      fallback: dict[str, str] | None) -> None:
        async with self._controls:
            if action == "cancel" and self.benchmark:
                await self.benchmark.cancel()
                return
            if self.active or self.queued or self._checking or self._closed or self.benchmark and self.benchmark.busy:
                raise ProviderError("local_busy", "Wait for local requests to finish before changing the server.", 409)
            if action == "save" and settings is not None:
                previous = self.config
                config = previous.updated(settings)
                if confirm is not True and (config.mode == "managed" or config.autostart and not previous.autostart
                                            or config.auto_update and not previous.auto_update
                                            or config.memory_override and not previous.memory_override):
                    raise ProviderError("needs_confirmation", "Confirm managed setup, including any automatic starts or updates.", 409)
                if config != previous:
                    await self._stop()
                await self._save(config)
                if config != previous:
                    self._engine = config.engine if config.mode == "managed" else config.mode
                return
            if self.config.mode != "managed" and action != "restore":
                raise ProviderError("local_mode", "Save managed settings first.", 409)
            if action == "stop":
                await self._stop()
                return
            if action not in ("start", "update", "fallback", "restart", "restore", "download", "benchmark", "apply"):
                raise ProviderError("local_action", "Unknown local action.", 400)
            if confirm is not True:
                raise ProviderError("needs_confirmation", "Confirm installation and model download before starting.", 409)
            if self.state == "starting":
                raise ProviderError("local_busy", "The local server is already starting.", 409)
            if action in ("benchmark", "apply"):
                if not self.benchmark or self.state != "ready" or not settings:
                    raise ProviderError("local_benchmark", "Start and verify a managed server before benchmarking.", 409)
                if action == "benchmark":
                    await self.benchmark.start(settings["objective"], settings["extended"])
                else:
                    machine = await self._hardware(refresh=True)
                    config = self.benchmark.recommendation(settings["id"])
                    await self._apply(config, machine)
                return
            if action == "restore":
                saved = await asyncio.to_thread(profiles.last_working)
                if not saved:
                    raise ProviderError("local_restore", "No verified configuration to restore.", 409)
                config = saved.updated({"autostart": False, "auto_update": False, "memory_override": False})
                await self._stop()
                await self._save(config)
                self._launch(update=False)
                return
            approved = None
            if action == "fallback":
                stale = ProviderError("local_stale", "This fallback is no longer offered. Check the current plan.", 409)
                if not self._fallback or fallback != self._fallback:
                    raise stale
                machine = await self._hardware(refresh=True)
                approved = await self._alternatives(machine)
                if (not approved or self._closed or _proposal(approved[0]) != _proposal(fallback)
                        or approved[0]["format"] != self._offered_format):
                    self._offer(approved)
                    raise stale
            if action == "start" and self.state == "ready":
                return
            await self._stop(keep_failures=approved is not None)
            self._launch(update=action == "update", approved=approved, download=action == "download")

    def _tried(self, row: dict[str, Any]) -> bool:
        return any(f["engine"] == row["engine"] and f["accelerator"] == row["accelerator"] for f in self._failures)

    async def _alternatives(self, machine: dict[str, Any]) -> list[dict[str, Any]]:
        auto = self.config.updated({"engine": "auto", "accelerator": "auto"})
        plan = await self._plan(auto, machine)
        return [row for row in plan["candidates"] if row["eligible"] and row["compatible"] and not self._tried(row)]

    def _offer(self, rows: list[dict[str, Any]]) -> None:
        self._offered_format = rows[0]["format"] if rows else ""
        self._fallback = {**_proposal(rows[0]), "offer": secrets.token_hex(16)} if rows else None

    def _launch(self, *, update: bool, approved: list[dict[str, Any]] | None = None, download: bool = False) -> None:
        self._state = "starting"
        self._message = "Preparing model weights." if download else "Preparing the local server."
        job = self._start(False, None, download=True) if download else self._start(update, approved)
        self._starting = asyncio.create_task(job)

    async def _start(self, update: bool, approved: list[dict[str, Any]] | None, *, download: bool = False) -> None:
        try:
            machine = await self._hardware(refresh=not approved)
            await self._select(machine, update, approved, download)
        except ProviderError as exc:
            self._state, self._message, self._error_code = "error", exc.message, exc.code
        except Exception:
            self._state, self._error_code = "error", "local_load"
            self._message = "Could not start the local server. Check the settings and try again."

    async def _select(self, machine: dict[str, Any], update: bool, approved: list[dict[str, Any]] | None,
                      download: bool) -> None:
        selected = approved
        if not selected:
            plan = await self._plan(self.config, machine)
            selected = [row for row in plan["candidates"] if self.config.engine in ("auto", row["engine"])
                        and self.config.accelerator in ("auto", row["accelerator"])]
        choices = [row for row in selected if row["eligible"] and row["compatible"]]
        error = ProviderError("local_accelerator", "No supported accelerator for this selection.", 503)
        if selected and not choices:
            first = selected[0]
            error = ProviderError(first["code"] or error.code, first["reason"] or error.message, 503)
        if download:
            if not choices:
                raise error
            await self._download(choices[0])
            return
        for row in choices:
            # Changing engines can fetch another runtime; changing repository or format can fetch new weights.
            if self._tried(row) or row is not choices[0] and (self.config.accelerator != "auto" or any(
                row[key] != choices[0][key] for key in ("engine", "repo", "format")
            )):
                continue
            try:
                await self._attempt(row, update)
                return
            except ProviderError as exc:
                if exc.code not in _RETRY:
                    raise
                error = exc
        if error.code in _RETRY:
            self._offer(await self._alternatives(machine))
        raise error

    def _progress(self, message: str) -> None:
        if self._state == "starting":
            self._message = message

    async def _download(self, row: dict[str, Any]) -> None:
        from . import managed, weights

        engine = row["engine"]
        root = config_dir().absolute() / "local-inference" / engine
        try:
            lease = managed._lease(root)
            try:
                await weights.prepare(self.config, engine, root, progress=self._progress)
            finally:
                os.close(lease)
        except weights.WeightError as exc:
            raise ProviderError(exc.code, str(exc), 503) from None
        except OSError:
            raise ProviderError("local_disk", _RECOVERY["local_disk"], 503) from None
        self._expires = 0.0
        self._state, self._message = "stopped", "Model weights downloaded and checked. Start to verify inference."

    async def _apply(self, config: Config, machine: dict) -> None:
        # Keep the saved settings intact until the trial passes the same checks as a normal start.
        previous = {"engine": self._engine, "accelerator": self._accelerator, "repo": self.config.resolve(self._engine),
                    "version": self.version, "revision": getattr(self._worker, "revision", None)}
        choice = {**previous, "accelerator": config.accelerator, "hardware": results.hardware_key(machine)}
        await self._stop()
        self._probe = None  # A concurrent dashboard probe may include the original allocation.
        self._state, self._message = "starting", "Applying the measured settings."
        self._starting = asyncio.create_task(self._activate(config, choice, previous))

    async def _activate(self, config: Config, choice: dict, previous: dict) -> None:
        try:
            await self._attempt(choice, update=False, offline=True, apply=config)
        except ProviderError as error:
            if error.code != "local_stop":
                try:
                    await self._attempt(previous, update=False, offline=True)
                    self._message = "The measured settings failed. Restored the previous server."
                    return
                except ProviderError as recovery:
                    error = recovery
            self._state, self._message, self._error_code = "error", error.message, error.code

    async def _attempt(self, row: dict[str, Any], update: bool, *, offline: bool = False, apply: Config | None = None) -> None:
        from . import managed

        config = apply or self.config
        self._engine, self._accelerator = row["engine"], row["accelerator"]
        if config.resolve(self._engine) != row["repo"]:
            raise ProviderError("local_format", "The selected model does not match the planned repository.", 503)
        try:
            if apply:
                machine = await self._hardware(refresh=True)
                plan = await self._plan(config, machine)
                match = next((r for r in plan["candidates"] if _proposal(r) == _proposal(row)), None)
                if not match or results.hardware_key(machine) != row["hardware"]:
                    raise ProviderError("local_stale", "The measured hardware or model changed.", 409)
                if not match["eligible"] or not match["compatible"]:
                    raise ProviderError(match["code"] or "local_stale", match["reason"], 409)
                if not match["installed"] or match["code"] == "local_build":
                    raise ProviderError("local_build", "The measured engine is no longer installed or compatible.", 409)
            worker = self._worker = managed.Managed()
            runtime = config.updated({"engine": self._engine, "accelerator": self._accelerator})
            options = {"offline": True} if offline else {}
            await worker.start(runtime, self._engine, accelerator=self._accelerator, update=update,
                               progress=self._progress, **options)
            if not worker.running:
                raise ProviderError("local_load", "The managed server exited during startup.")
            if not worker.verified:
                raise ProviderError("local_validation", "The managed server did not verify inference.")
            if config.revision and getattr(worker, "revision", None) != config.revision:
                raise ProviderError("local_format", "The running model does not match the requested revision.")
            if worker.accelerator != self._accelerator:
                raise ProviderError("local_accelerator", "The running accelerator does not match the selection.")
            floor = compatibility.minimum(self._engine, config, tools=config.tools, structured=config.structured)
            if not all(compatibility.meets(self._engine, worker.version, v) for v in (floor, row.get("minimum", floor))):
                raise ProviderError("local_build", "The running version is too old for this configuration.")
            if offline and "version" in row and (worker.version != row["version"]
                                                  or getattr(worker, "revision", None) != row["revision"]):
                raise ProviderError("local_stale", "The measured engine version or model revision changed.", 409)
            self._committing = True
            try:
                if apply:
                    await self._save(config)
                notice = worker.notice or ""
                try:
                    await asyncio.to_thread(profiles.record_working, runtime)
                except ProviderError:
                    notice = (notice + " Could not save the restore settings.").strip()
            finally:
                self._committing = False
            self._state, self._message = "ready", notice
            self._expires = 0.0  # Installation can change the plan.
        except Exception as exc:
            error = exc if isinstance(exc, ProviderError) else ProviderError("local_load", "Could not start the local server.")
            self._failures.append({"engine": self._engine, "accelerator": self._accelerator,
                                   "code": error.code, "message": error.message})
            await self._release()
            raise error from None

    async def _stop(self, *, keep_failures: bool = False) -> None:
        self._offer([])
        self._state, self._message = "stopping", "Stopping the local server."
        if self._starting is not None:
            if not self._committing:
                self._starting.cancel()
            await asyncio.gather(self._starting, return_exceptions=True)
            self._starting = None
        await self._release()
        if not keep_failures:
            self._failures.clear()
        self._engine = self.config.engine if self.config.mode == "managed" else self.config.mode
        self._accelerator = self._error_code = ""
        self._state, self._message = "stopped", ""

    async def _release(self) -> None:
        if self._worker is not None:
            try:
                await self._worker.stop()
            except Exception:
                self._state, self._message = "error", "Could not stop the managed server. Try Stop again."
                self._error_code = "local_stop"
                raise ProviderError("local_stop", self._message, 503) from None
            self._worker = None
