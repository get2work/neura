"""Bounded offline context trials on one resolved engine and accelerator."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from ..providers.errors import ProviderError
from . import context, optimizer, planning
from .config import Config

MAX_PROBES = 6


def _memory_known(config: Config, machine: dict) -> bool:
    def valid(value) -> bool:
        return type(value) in (int, float) and 0 < value <= 2**30

    # The planner can recommend from totals alone. Don't grow a live workload on that basis.
    ram, available = machine.get("ram_gb"), machine.get("ram_available_gb")
    if not valid(ram) or not valid(available) or available > ram:
        return False
    backend = config.accelerator
    if backend == "cpu":
        return True
    devices = machine.get("gpu_devices", [])
    if not isinstance(devices, list) or any(not isinstance(d, dict) or not isinstance(d.get("runtimes"), list)
                                            for d in devices):
        return False
    gpu = planning._device(machine, backend)
    if devices and gpu is machine:
        return False
    runtimes = gpu.get("runtime_limits", {})
    if not isinstance(runtimes, dict) or type(gpu.get("unified", False)) is not bool:
        return False
    # Match the planner's caps without borrowing a different backend's budget as free memory.
    limits = runtimes.get(backend)
    if backend not in runtimes:
        limits = {**machine, **gpu} if devices and gpu is devices[0] else gpu
    if not isinstance(limits, dict):
        return False
    size, free = gpu.get("vram_gb"), gpu.get("vram_available_gb")
    budget, addressable = limits.get("gpu_budget_gb"), limits.get("gpu_addressable_gb")
    for value in (size, free, budget, addressable, limits.get("metal_working_set_gb"), limits.get("max_allocation_gb")):
        if value is not None and not valid(value):
            return False
    if free is not None and size is not None and free > size:
        return False
    if budget is not None and addressable is not None and budget > addressable:
        return False
    if backend == "metal" or gpu.get("unified") is True or free is not None:
        return True
    # A fresh Vulkan process budget or HIP free reading can stand in for dedicated free VRAM.
    return backend in ("vulkan", "rocm") and backend in runtimes and budget is not None


def _estimate(config: Config, machine: dict) -> int | None:
    native = context.native(config)
    if type(native) is not int or native < config.context or not _memory_known(config, machine):
        return None
    plan = planning.plan(config, {**machine, "weights_cached": {config.engine: True}})
    # The safe limit belongs to the first candidate only, never to a fallback or suggested profile.
    rows = plan["candidates"]
    if not rows:
        return None
    row = rows[0]
    safe = plan["context"]["safe"]
    if (row["engine"] != config.engine or row["accelerator"] != config.accelerator
            or row["installed"] is not True or type(safe) is not int or safe != 0 and not 512 <= safe <= native):
        return None
    if row["code"] == "local_memory" and safe < config.context:
        return safe
    return safe if row["eligible"] is True and not row["code"] else None


async def search(config: Config, machine: dict,
                 probe: Callable[[Config], Awaitable[bool]]) -> tuple[Config | None, int | None]:
    """Return the largest passing trial and the separate planner estimate, not a measured maximum."""
    config = optimizer.target(config, config.context, find_fit=True)
    safe = await asyncio.to_thread(_estimate, config, machine)
    floor = max(512, config.max_tokens)
    if safe is None or safe < floor:
        return None, safe
    size = high = min(config.context, safe)
    best = None
    for remaining in range(MAX_PROBES, 0, -1):
        trial = config.updated({"context": size})
        if trial != config:
            limit = await asyncio.to_thread(_estimate, trial, machine)
            if limit is None or size > limit:
                break
        passed = await probe(trial)
        if type(passed) is not bool:
            raise ProviderError("local_benchmark", "Invalid context trial result.", 409)
        if passed:
            best = trial
            floor = size + 1
        else:
            high = size - 1
        if floor > high:
            break
        if best is not None:
            size = (floor + high) // 2
        else:
            # Before the first pass, reserve the final attempt for the smallest permitted trial.
            size = floor if remaining == 2 else max(floor, size // 2)
    return best, safe
