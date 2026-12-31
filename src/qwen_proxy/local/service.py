"""One local inference endpoint per proxy. Only a confirmed action or saved autostart launches a worker."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from ..providers.errors import ProviderError
from ..settings import config_dir, get_settings, read_layers
from . import compatibility, hardware, profiles, results
from .config import Config, presets
from .process import StopError

if TYPE_CHECKING:
    from .managed import Managed


_PROBE_SECONDS = 60
_INVENTORY_SECONDS = 20
_OFFER_SECONDS = 90
_RETRY = {"local_build", "local_accelerator", "local_accelerator_unverified", "local_architecture",
          "local_format", "local_memory"}
_RECOVERY = {
    "local_build": "Update or repair this engine, or try another build.",
    "local_accelerator": "Check GPU drivers or use a different accelerator.",
    "local_accelerator_unverified": "Update Neura and retry with the cached weights.",
    "local_architecture": "Update the engine or choose another supported runtime.",
    "local_format": "Check the model repository and weight format.",
    "local_memory": "Free memory, shorten the context or choose smaller weights.",
    "local_disk": "Check free disk space and storage permissions.",
    "local_download": "Check the connection and repository before trying again.",
    "local_install": "Check installation requirements and try Update.",
    "local_load": "Check model compatibility and memory before restarting.",
    "local_validation": "Check the model settings and restart to verify inference.",
}


def _model_progress(message: str) -> dict | None:
    # Decode only the internal progress callback, never a diagnostic or peer message.
    if message in ("Checking the public model file list on Hugging Face", "Checking cached model files and disk space",
                   "Checking model configuration and index", "Verifying cached model files offline",
                   "Checking local model files and available checksums offline", "Using verified cached model files offline"):
        return {"stage": "checking"}
    if message == "Starting the engine and loading local weights":
        return {"stage": "loading"}
    if message == "Checking inference with a short local prompt":
        return {"stage": "testing"}
    count = r"([0-9]{1,3}(?:,[0-9]{3}){0,5})"
    match = re.fullmatch(rf"(Downloading|Verifying) model: {count} of {count} bytes", message)
    if match:
        done, total = (int(s.replace(",", "")) for s in match.groups()[1:])
        if done <= total and total > 0:
            return {"stage": match[1].lower(), "done_bytes": done, "total_bytes": total}
    return None


def _proposal(row: dict[str, Any]) -> dict[str, str]:
    return {key: row[key] for key in ("engine", "accelerator", "repo")}


def _planned(config: Config, machine: dict[str, Any]) -> dict[str, Any]:
    from . import planning, weights

    if config.mode == "managed" and not config.weights_id:
        root = config_dir().absolute() / "local-inference"
        cached = {engine: True for engine in ("llama", "mlx", "vllm") if weights.cached(config, engine, root / engine)}
        machine = {**machine, "weights_cached": cached}
    return planning.plan(config, machine)


def _details(config: Config) -> dict[str, Any]:
    from . import telemetry

    saved = profiles.last_working()
    return {"profiles": profiles.saved(config), "telemetry": telemetry.sample(),
            "can_restore": saved is not None and _selection(saved) == _selection(config)}


def valid_config_stamp(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) is not None


OPTIMIZE_OPTIONS = ("target_context", "find_fit", "model_ids", "quick_context", "resume", "tune_kv")


def valid_benchmark_target(body: dict) -> bool:
    if body.get("objective") != "optimize":
        return (not any(key in body for key in OPTIMIZE_OPTIONS)
                and (body.get("objective") != "mcp" or body.get("extended") is False))
    target = body.get("target_context")
    quick = body.get("quick_context")
    ids = body.get("model_ids", [])
    return (body.get("extended") is True and type(target) is int and 512 <= target <= 1048576
            and ("quick_context" not in body or type(quick) is int and quick in (32768, 65536) and quick < target)
            and all(type(body.get(key, False)) is bool for key in ("find_fit", "resume", "tune_kv"))
            and isinstance(ids, list) and len(ids) <= 3
            and all(isinstance(item, str) and re.fullmatch("[a-f0-9]{32}", item) for item in ids)
            and len(set(ids)) == len(ids))


def _check_optimization(active: Config, trial: Config, revision: str, *, tune_kv: bool = False) -> None:
    from . import optimizer, weights

    if not optimizer.valid_change(active, trial, tune_kv=tune_kv):
        raise ProviderError("local_stale", "Only apply optimizations for the active model and engine.", 409)
    if not trial.weights_id:
        root = config_dir().absolute() / "local-inference" / trial.engine
        pinned = trial.updated({"revision": revision})
        if not weights.cached(trial, trial.engine, root) or (
            pinned != trial and not weights.cached(pinned, trial.engine, root)
        ):
            raise ProviderError("local_disk", "Check the cached weights before applying the optimization.", 409)


def _selection(config: Config) -> tuple[str, str]:
    return config.runtime_id, config.weights_id


def _detect() -> dict:
    try:
        return hardware.detect()
    except Exception:
        logging.getLogger(__name__).warning("Local hardware detection unavailable.")
        return {"runtimes": [], "reason": "Hardware detection failed. Try Detect again."}


def _inventory() -> list[dict]:
    from . import library, removal

    rows = []
    try:
        rows.extend(removal.managed_inventory(config_dir() / "local-inference"))
    except Exception:
        logging.getLogger(__name__).warning("Managed model inventory unavailable.")
    try:
        rows.extend(library.inventory())
    except Exception:
        logging.getLogger(__name__).warning("Installed model inventory unavailable.")
    return rows


def _assistant() -> dict:
    from ..mlx_support import MLX, weights

    live = MLX.snapshot()
    mode = live["mode"] if live["mode"] in ("off", "managed", "external") else "external"
    model = live["model"] if mode != "off" else None
    if model and model not in (weights("4b"), weights("9b")):
        model = "External model"
    return {"mode": mode, "state": live["state"], "version": live["version"], "model": model}


def _in_use() -> ProviderError:
    return ProviderError("local_busy", "Choose different weights or turn off local chat and the assistant first.", 409)


def _check_selection(config: Config, plan: dict) -> None:
    if config.mode == "external" or plan["id"] in _selection(config):
        raise _in_use()
    if config.mode == "managed":
        for engine in (("llama", "mlx", "vllm") if config.engine == "auto" else (config.engine,)):
            try:
                repo = config.resolve(engine)
            except ProviderError:
                continue
            if repo.lower() == plan["repo"].lower():
                raise _in_use()


def _check_assistant(mode: str, model: str, plan: dict) -> None:
    if mode == "external" or mode != "off" and model.lower() == plan["repo"].lower():
        raise _in_use()


@contextmanager
def _selection_lease():
    from . import managed

    # Apply can already hold an engine lease. Never wait on a remover holding this one.
    try:
        lease = managed._lease(config_dir().absolute() / "local-inference" / "selection")
    except (OSError, ProviderError):
        raise ProviderError("local_busy", "Cannot lock local model settings. Try again shortly.", 409) from None
    try:
        yield
    finally:
        os.close(lease)


def _save_settings(config: Config) -> None:
    from . import library

    with _selection_lease():
        if config.weights_id:
            try:
                row = library.resolve(config.weights_id).row
            except library.WeightError:
                row = {}
            if not library.matches(config, row):
                raise ProviderError("local_stale", "Refresh the inventory and select the installed model again.", 409)
        if config.mode == "managed":
            profiles.remember(config)
        # Read the outgoing selection under the lease, including pre-history installs.
        previous = Config.load()
        config.save()
        profiles.record_models(previous, config)


def _check_saved(plan: dict) -> None:
    from ..mlx_support import weights

    # A second process may have saved different startup settings since this one launched.
    try:
        raw = (config_dir() / "local_inference.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        pass
    else:
        _check_selection(Config().updated(json.loads(raw)), plan)
    layers = read_layers()
    mode, _ = layers.winner("QWEN_PROXY_MLX_MODE")
    model, _ = layers.winner("QWEN_PROXY_MLX_MODEL")
    _check_assistant((mode or "off").strip().lower(), weights((model or "auto").strip().lower()), plan)


def _removal_plan(item: str) -> dict:
    from . import removal

    plan = removal.plan(item)
    if plan["id"] != item or not plan["stamp"]:
        raise ProviderError("local_stale", "Refresh the model inventory and try again.", 409)
    _check_saved(plan)
    return plan


def _remove_weights(plan: dict, expires: float) -> None:
    from . import removal

    with _selection_lease():
        _check_saved(plan)
        if time.monotonic() >= expires:
            raise ProviderError("local_stale", "Preview the current files again before removing them.", 409)
        removal.remove(plan)


class LocalService:
    def __init__(self) -> None:
        self.config = Config.load()
        self.queued = 0
        self.active = 0  # held by the registry through the final response write
        self._samples: deque[dict[str, Any]] = deque(maxlen=120)
        self._controls = asyncio.Lock()
        self._cancelling = False
        self._closed = False
        self._checking = 0
        self._probe: asyncio.Task[dict[str, Any]] | None = None
        self._expires = 0.0
        self._scan: asyncio.Task[list[dict]] | None = None
        self._scan_expires = 0.0
        self._removal: tuple[str, str, float, dict] | None = None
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
        self._model_progress: dict | None = None
        self._committing = False
        try:
            from .benchmark import Benchmark
            self.benchmark = Benchmark(self)
        except Exception:
            logging.getLogger(__name__).warning("Local benchmarks unavailable.")
            self.benchmark = None

    def start_lifespan(self) -> None:
        self._closed = False
        if (self.config.mode == "managed" and self.config.autostart and self._state == "stopped"
                and not self._controls.locked()):
            self._launch(update=False)

    async def close(self) -> None:
        self._closed = True
        self._removal = None
        await self._finish(self._close())

    async def _close(self) -> None:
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
            self._probe = asyncio.create_task(asyncio.to_thread(_detect))
            self._expires = now + _PROBE_SECONDS
        machine = await asyncio.shield(self._probe)
        return {**machine, "scope": "proxy"}

    async def _inventory(self, *, refresh: bool = False) -> list[dict]:
        async def scan() -> list[dict]:
            rows = await asyncio.to_thread(_inventory)
            # A slow scan must not expire before its own snapshot can use it.
            if self._scan is asyncio.current_task():
                self._scan_expires = time.monotonic() + _INVENTORY_SECONDS
            return rows

        if self._scan is None or self._scan.done() and (refresh or time.monotonic() >= self._scan_expires):
            self._scan = asyncio.create_task(scan())
        return await asyncio.shield(self._scan)

    def _measurements(self) -> dict[str, Any]:
        if self.benchmark:
            return self.benchmark.snapshot()
        return {"state": "unavailable", "busy": False, "results": [], "verified_context": None}

    async def _plan(self, config: Config, machine: dict[str, Any], measurements: dict | None = None) -> dict[str, Any]:
        if config.weights_id:
            rows = await self._inventory()
            machine = {**machine, "library": [row for row in rows if row.get("id") == config.weights_id
                                              and row.get("source") in ("huggingface", "folder")]}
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
            inventory = await self._inventory(refresh=refresh)
            refresh = False
            benchmark = self._measurements()
            plan, details = await asyncio.gather(self._plan(config, machine, benchmark), asyncio.to_thread(_details, config))
            if config == self.config and self._scan and self._scan.done() and self._scan.result() is inventory:
                break
        state = self.state
        message, code = self._message, self._error_code
        if state == "error" and self._state == "ready":
            message, code = "The managed server is no longer verified. Start it again.", "local_validation"
        worker = self._worker if state == "ready" else None
        if worker:
            from . import optimizer

            # Consent describes the running worker, not what Auto might start next.
            if self._engine == "llama" and self._accelerator == "vulkan" and optimizer.strix_halo(machine):
                plan["tuning_target"] = "strix_halo_395"
            else:
                plan.pop("tuning_target", None)
        settings = asdict(config)
        if state == "starting" and self._model_progress:
            details["model_progress"] = self._model_progress.copy()
        return {**details, "settings": settings, "config_stamp": results._digest(settings),
                "presets": presets(), "hardware": machine,
                "inventory": inventory, "assistant": _assistant(), "queued": self.queued, "benchmark": benchmark,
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

    def _idle_for_removal(self) -> None:
        if (self._closed or self.active or self.queued or self._checking or self._committing
                or self._state != "stopped" or self.config.mode == "external" or self._worker is not None
                or self._starting and not self._starting.done() or self.benchmark and self.benchmark.busy):
            raise ProviderError("local_busy", "Stop local inference and wait for requests to finish first.", 409)

    async def _checked_removal(self, item: str) -> dict:
        from ..mlx_support import MLX, weights

        self._idle_for_removal()
        try:
            plan = await asyncio.to_thread(_removal_plan, item)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("local_removal", "Could not verify the local model and startup settings.", 409) from None
        self._idle_for_removal()
        _check_selection(self.config, plan)
        settings, live = get_settings(), MLX.snapshot()
        _check_assistant(settings.mlx_mode, weights(settings.mlx_model), plan)
        _check_assistant(live["mode"], live["model"], plan)
        return plan

    async def preview_removal(self, item: str, host: str) -> dict:
        async with self._controls:
            self._removal = None
            plan = await self._checked_removal(item)
            offer = secrets.token_hex(16)
            self._removal = offer, host, time.monotonic() + _OFFER_SECONDS, plan
            details = {key: plan[key] for key in ("id", "source", "repo", "bytes", "files", "scope", "revision")}
            return {**details, "offer": offer}

    async def remove(self, item: str, host: str, offer: str, *, confirm: bool) -> None:
        if confirm is not True:
            raise ProviderError("needs_confirmation", "Confirm removal after reviewing the affected files.", 409)
        await self._finish(self._remove(item, host, offer))

    async def _remove(self, item: str, host: str, offer: str) -> None:
        from ..mlx_support import MLX

        async with self._controls:
            pending, self._removal = self._removal, None
            stale = ProviderError("local_stale", "Preview the current files again before removing them.", 409)
            if (not pending or (offer, host) != pending[:2] or item != pending[3]["id"]
                    or time.monotonic() >= pending[2]):
                raise stale
            # MLX.follow uses a separate lock when applying assistant settings.
            async with MLX._serving or nullcontext():
                plan = await self._checked_removal(item)
                if plan != pending[3] or time.monotonic() >= pending[2]:
                    raise stale
                try:
                    await asyncio.to_thread(_remove_weights, plan, pending[2])
                except ProviderError:
                    raise
                except Exception:
                    raise ProviderError("local_removal", "Could not remove the model. Refresh the inventory.", 409) from None
                finally:
                    self._scan = self._probe = None
                self._message = "Model files moved to recovery. " + plan["scope"]

    async def change(self, action: str, *, settings: dict[str, Any] | None = None, confirm: bool = False,
                     fallback: dict[str, str] | None = None, remote: bool = False,
                     config_stamp: str | None = None) -> None:
        # A disconnected dashboard must not release the lock halfway through a file replace or a stop.
        await self._finish(self._change(action, settings, confirm, fallback, remote, config_stamp))

    @staticmethod
    async def _finish(operation) -> None:
        changing = asyncio.create_task(operation)
        try:
            await asyncio.shield(changing)
        except asyncio.CancelledError:
            changing.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            raise

    async def _save(self, config: Config) -> None:
        try:
            await asyncio.to_thread(_save_settings, config)
            self.config = config
        finally:
            self._scan = None

    async def _change(self, action: str, settings: dict[str, Any] | None, confirm: bool,
                      fallback: dict[str, str] | None, remote: bool, config_stamp: str | None) -> None:
        async with self._controls:
            stamped = action == "benchmark" and settings is not None and settings.get("objective") in ("optimize", "mcp")
            if (config_stamp is not None or stamped) and config_stamp != results._digest(asdict(self.config)):
                raise ProviderError("local_stale", "Local settings changed. Refresh and confirm again.", 409)
            self._removal = None
            if remote and action not in ("stop", "cancel") and any(_selection(self.config)):
                raise ProviderError("forbidden", "Control this installed selection on the host computer.", 403)
            if action == "cancel" and self.benchmark:
                self._cancelling = True
                try:
                    await self.benchmark.cancel()
                finally:
                    self._cancelling = False
                return
            if self.active or self.queued or self._checking or self._closed or self.benchmark and self.benchmark.busy:
                raise ProviderError("local_busy", "Wait for local requests to finish before changing the server.", 409)
            if action == "save" and settings is not None:
                previous = self.config
                config = previous.updated(settings)
                if remote and any(_selection(config)):
                    raise ProviderError("forbidden", "Choose installed files on the host computer.", 403)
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
            if action == "update" and self.config.runtime_id:
                raise ProviderError("local_build", "Update this external runtime separately or save another selection.", 409)
            if action == "download" and self.config.weights_id:
                raise ProviderError("local_disk", "Installed weights are offline only. Save a download selection first.", 409)
            if action == "fallback" and any(_selection(self.config)):
                raise ProviderError("local_stale", "Save a new selection before changing installed files.", 409)
            if action in ("benchmark", "apply"):
                if not self.benchmark or self.state != "ready" or not settings:
                    raise ProviderError("local_benchmark", "Start and verify a managed server before benchmarking.", 409)
                if action == "benchmark":
                    await self._benchmark(settings, remote)
                else:
                    await self._apply(settings["id"], config_stamp)
                return
            if action == "restore":
                saved = await asyncio.to_thread(profiles.last_working)
                if not saved:
                    raise ProviderError("local_restore", "No verified configuration to restore.", 409)
                if _selection(saved) != _selection(self.config):
                    raise ProviderError("local_stale", "Save the installed selection before restoring settings.", 409)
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
        if any(_selection(self.config)):
            return []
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
            if self.config.weights_id:
                await self._inventory(refresh=True)
            machine = await self._hardware(refresh=not approved)
            await self._select(machine, update, approved, download)
        except ProviderError as exc:
            self._state, self._message, self._error_code = "error", exc.message, exc.code
        except Exception:
            self._state, self._error_code = "error", "local_load"
            self._message = "Could not start the local server. Check the settings and try again."
        finally:
            self._scan = None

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
            self._model_progress = _model_progress(message)

    async def _download(self, row: dict[str, Any]) -> None:
        from . import managed, weights

        if self.config.weights_id:
            raise ProviderError("local_disk", "Installed weights are offline only.", 409)
        engine = row["engine"]
        root = config_dir().absolute() / "local-inference" / engine
        try:
            lease = managed._lease(root)
            try:
                await weights.prepare(self.config, engine, root, progress=self._progress)
            finally:
                self._model_progress = None
                os.close(lease)
        except weights.WeightError as exc:
            raise ProviderError(exc.code, str(exc), 503) from None
        except OSError:
            raise ProviderError("local_disk", _RECOVERY["local_disk"], 503) from None
        self._expires = 0.0
        self._state, self._message = "stopped", "Model weights downloaded and checked. Start to verify inference."

    async def _benchmark(self, settings: dict, remote: bool) -> None:
        if not valid_benchmark_target(settings):
            raise ProviderError("local_benchmark", "Invalid benchmark target or mode.", 400)
        if settings.get("objective") == "mcp" and self.config.tools is not True:
            raise ProviderError("local_benchmark", "Allow tool calls before testing MCP readiness.", 409)
        if settings.get("tune_kv") is True and (
                self._engine != "llama" or self.config.tuning.get("flash_attention") == "off"):
            raise ProviderError("local_benchmark", "KV tuning requires llama.cpp with flash attention available.", 400)
        options = {key: settings[key] for key in OPTIMIZE_OPTIONS if key in settings}
        if settings["objective"] == "optimize" and (remote or "model_ids" in options):
            options["remote"] = remote
        if options.get("model_ids"):
            from . import model_queue

            runtime = self.config.updated({"engine": self._engine, "accelerator": self._accelerator})
            rows = await self._inventory(refresh=True)
            await asyncio.to_thread(model_queue.resolve, runtime, rows, options["model_ids"], remote=remote)
        await self.benchmark.start(settings["objective"], settings["extended"], **options)

    async def _apply(self, result_id: str, config_stamp: str | None) -> None:
        # The selected result may come from a different run than the current dashboard objective.
        row = next((r for r in self._measurements()["results"] if r.get("id") == result_id), {})
        if row.get("objective") == "mcp":
            raise ProviderError("local_stale", "MCP readiness is diagnostic only. No settings to apply.", 409)
        optimize = row.get("objective") == "optimize"
        if optimize and config_stamp is None:
            raise ProviderError("local_stale", "Refresh local settings and confirm again.", 409)
        machine = await self._hardware(refresh=True)
        if optimize and self.config.weights_id:
            await self._inventory(refresh=True)
        config = self.benchmark.recommendation(result_id)
        if _selection(config) != _selection(self.config):
            raise ProviderError("local_stale", "Save the installed selection before applying settings.", 409)
        if optimize:
            active = self.config.updated({"engine": self._engine, "accelerator": self._accelerator})
            current = self._measurements()
            # Saved metrics alone never authorize overriding pinned cache types.
            tune_kv = (current.get("objective") == "optimize" and current.get("state") == "complete"
                       and current.get("best_id") == result_id and current.get("run_id")
                       and current["run_id"] == row.get("run_id") and current.get("tune_kv") is True)
            await asyncio.to_thread(_check_optimization, active, config, self._worker.revision, tune_kv=tune_kv is True)
        if self.state != "ready" or self._closed:
            raise ProviderError("local_stale", "Restart the managed server and confirm again.", 409)
        # Keep the saved settings intact until the trial passes the same checks as a normal start.
        previous = {"engine": self._engine, "accelerator": self._accelerator, "repo": self.config.resolve(self._engine),
                    "version": self.version, "revision": getattr(self._worker, "revision", None)}
        choice = {**previous, "accelerator": config.accelerator, "hardware": results.hardware_key(machine),
                  "optimize": optimize}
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

        if self._worker is not None:
            raise StopError("exit")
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
                if row.get("optimize"):
                    from . import fit_search

                    safe = plan["context"]["safe"]
                    if (match is not plan["candidates"][0] or not fit_search._memory_known(config, machine)
                            or type(safe) is not int or safe < config.context):
                        raise ProviderError("local_memory", "Cannot confirm available memory for this context.", 409)
            worker = self._worker = managed.Managed()
            runtime = config.updated({"engine": self._engine, "accelerator": self._accelerator})
            options = {"offline": True} if offline else {}
            try:
                await worker.start(runtime, self._engine, accelerator=self._accelerator, update=update,
                                   progress=self._progress, **options)
            finally:
                self._model_progress = None
            if not worker.running:
                raise ProviderError("local_load", "The managed server exited during startup.")
            if not worker.verified:
                raise ProviderError("local_validation", "The managed server did not verify inference.")
            if row.get("optimize"):
                from . import optimizer, runtime_options

                effective = getattr(worker, "effective", None)
                active = self.config.updated({"engine": self._engine, "accelerator": self._accelerator})
                if not runtime_options.kv_confirmed(active, runtime, effective):
                    raise ProviderError("local_validation", "The runtime did not confirm the measured KV cache types.")
                full = (runtime.accelerator == "vulkan" and runtime.gpu_layers != self.config.gpu_layers
                        and optimizer.valid_layer_total(runtime, runtime.gpu_layers))
                if full and (not effective or any(type(effective.get(k)) is not int or effective[k] != runtime.gpu_layers
                                                  for k in ("gpu_layers", "gpu_layers_total"))):
                    raise ProviderError("local_validation", "The runtime did not confirm full GPU offload.")
                if effective is not None:
                    expected = runtime_options.requested(runtime, self._engine, self._accelerator)
                    if type(effective.get("context")) is not int or any(
                        value not in (-1, "auto") and key in effective and effective[key] != value
                        for key, value in expected.items()
                    ):
                        raise ProviderError("local_validation", "The running settings do not match the measured settings.")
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
            if not isinstance(error, StopError):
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
            # Startup cancellation can itself spend the whole stop budget.
            if self._state == "error" and self._error_code == "local_stop":
                raise ProviderError("local_stop", self._message, 503)
            self._state, self._message = "stopping", "Stopping the local server."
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
            except Exception as exc:
                error = exc if isinstance(exc, StopError) else StopError("exit")
                self._state, self._message, self._error_code = "error", error.message, error.code
                raise error from None
            self._worker = None
