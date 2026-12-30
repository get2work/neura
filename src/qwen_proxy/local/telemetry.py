"""Cheap host counters. Call sample with asyncio.to_thread, never on the event loop."""

from __future__ import annotations

import ctypes as ct
import json
import mmap
import os
import re
import sys
import threading
from pathlib import Path

from . import hardware

_FIELDS = ("cpu_percent", "gpu_percent", "ram_available_gb", "ram_used_gb", "vram_available_gb", "vram_used_gb",
           "swap_used_gb", "pressure", "power_w", "temperature_c", "battery_percent", "on_battery", "thermal",
           "power_mode", "neura_rss_mb")
_previous = {}
_lock = threading.Lock()


def _cpu(system: str, total: int, idle: int) -> float | None:
    # No sleep on the first reading, and no lifetime average in its place.
    if type(total) is not int or type(idle) is not int or not 0 <= idle <= total:
        return None
    with _lock:
        old_total, old_idle = _previous.get(system, (total, idle))
        _previous[system] = total, idle
    elapsed, unused = total - old_total, idle - old_idle
    if elapsed > 0 and 0 <= unused <= elapsed:
        return round(100 * (elapsed - unused) / elapsed, 1)
    return None


def _gb(size: int | None) -> float | None:
    return hardware._gb(size, available=True)


def _ram(row: dict, total: int | None, free: int | None) -> None:
    if free is not None and (total is None or free <= total):
        row["ram_available_gb"] = _gb(free)
        if total:
            row["ram_used_gb"] = _gb(total - free)


def _number(text: str, maximum: float) -> float | None:
    if re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,8})?", text) and float(text) <= maximum:
        return float(text)
    return None


def _nvidia(row: dict, system: str) -> None:
    fields = "utilization.gpu,memory.free,memory.used,power.draw,temperature.gpu"
    output = hardware._nvidia_query(system, fields, 0.8)
    parts = [part.strip() for part in output.partition("\n")[0].split(",")]
    if len(parts) != 5:
        return
    row["gpu_percent"] = _number(parts[0], 100)
    for key, value in zip(("vram_available_gb", "vram_used_gb"), parts[1:3]):
        mib = hardware._integer(value)
        if mib is not None:
            row[key] = _gb(mib << 20)
    row["power_w"] = _number(parts[3], 10000)
    row["temperature_c"] = _number(parts[4], 200)


def _kernel():
    api = ct.WinDLL("kernel32.dll", winmode=0x800)
    api.CreateMemoryResourceNotification.restype = ct.c_void_p
    api.GetCurrentProcess.restype = ct.c_void_p
    return api


def _neura_rss(system: str) -> float | None:
    """Current resident MiB of this server only, not separate inference workers."""
    if system == "Windows":
        class Counters(ct.Structure):
            _fields_ = [("size", ct.c_uint32), ("faults", ct.c_uint32), ("peak", ct.c_size_t),
                        ("working_set", ct.c_size_t), ("other", ct.c_size_t * 6)]

        api = _kernel()
        counters = Counters(size=ct.sizeof(Counters))
        process = ct.c_void_p(api.GetCurrentProcess())
        if not api.K32GetProcessMemoryInfo(process, ct.byref(counters), counters.size):
            return None
        size = counters.working_set
    elif system == "Linux":
        rss = re.search(r"^VmRSS:[ \t]+([0-9]{1,16}) kB$", hardware._read("/proc/self/status"), re.M)
        if not rss:
            return None
        size = int(rss[1]) << 10
    elif system == "Darwin":
        rss = hardware._output("/bin/ps", "-o", "rss=", "-p", str(os.getpid()), timeout=0.4)
        size = (hardware._integer(rss) or 0) << 10
    else:
        return None
    return round(size / (1 << 20), 2) if 0 < size <= 2**60 else None


def _pagefile() -> int | None:
    # MEMORYSTATUSEX.ullTotalPageFile is commit limit, not actual pagefile usage.
    class Info(ct.Structure):
        _fields_ = [("size", ct.c_uint32), ("reserved", ct.c_uint32), ("total", ct.c_size_t),
                    ("used", ct.c_size_t), ("peak", ct.c_size_t)]

    pages = 0

    @ct.WINFUNCTYPE(ct.c_int, ct.c_void_p, ct.POINTER(Info), ct.c_void_p)
    def count(context, info, name):
        nonlocal pages
        pages += info.contents.used
        return 1

    psapi = ct.WinDLL("psapi.dll", winmode=0x800)
    return pages * mmap.PAGESIZE if psapi.EnumPageFilesW(count, None) else None


def _windows(row: dict) -> None:
    class Memory(ct.Structure):
        _fields_ = [("length", ct.c_uint32), ("load", ct.c_uint32), ("total", ct.c_uint64),
                    ("free", ct.c_uint64), ("other", ct.c_uint64 * 5)]

    class Power(ct.Structure):
        _fields_ = [("ac", ct.c_ubyte), ("flags", ct.c_ubyte), ("percent", ct.c_ubyte),
                    ("saver", ct.c_ubyte), ("times", ct.c_uint32 * 2)]

    api = _kernel()
    idle, kernel, user = ct.c_uint64(), ct.c_uint64(), ct.c_uint64()
    if api.GetSystemTimes(ct.byref(idle), ct.byref(kernel), ct.byref(user)):
        row["cpu_percent"] = _cpu("Windows", kernel.value + user.value, idle.value)
    memory = Memory(length=ct.sizeof(Memory))
    if api.GlobalMemoryStatusEx(ct.byref(memory)):
        _ram(row, memory.total, memory.free)
    power = Power()
    if api.GetSystemPowerStatus(ct.byref(power)):
        if power.ac in (0, 1):
            row["on_battery"] = power.ac == 0
        if not power.flags & 128 and power.percent <= 100:
            row["battery_percent"] = power.percent
        if power.saver == 1:
            row["power_mode"] = "battery_saver"
    # Windows can signal neither low nor high. Never wait for a state change.
    for kind, level in enumerate(("warning", "normal")):
        handle = ct.c_void_p(api.CreateMemoryResourceNotification(kind))
        if handle:
            try:
                if api.WaitForSingleObject(handle, 0) == 0:
                    row["pressure"] = level
                    break
            finally:
                api.CloseHandle(handle)
    row["swap_used_gb"] = _gb(_pagefile())


def _linux(row: dict) -> None:
    memory = hardware._linux_memory()
    _ram(row, memory.get("MemTotal"), memory.get("MemAvailable"))
    if "SwapTotal" in memory and "SwapFree" in memory:
        row["swap_used_gb"] = _gb(memory["SwapTotal"] - memory["SwapFree"])
    ticks = hardware._read("/proc/stat").partition("\n")[0].split()
    if ticks and ticks[0] == "cpu" and len(ticks) >= 6 and all(re.fullmatch(r"\d{1,19}", n) for n in ticks[1:9]):
        values = list(map(int, ticks[1:9]))  # guest time already counted in user time
        row["cpu_percent"] = _cpu("Linux", sum(values), values[3] + values[4])
    mode = hardware._read("/sys/firmware/acpi/platform_profile").strip()
    if mode in ("low-power", "cool", "quiet", "balanced", "balanced-performance", "performance", "custom"):
        row["power_mode"] = mode
    for index in range(2):
        battery = f"/sys/class/power_supply/BAT{index}/"
        status = hardware._read(battery + "status").strip()
        if status:
            row["battery_percent"] = _number(hardware._read(battery + "capacity").strip(), 100)
            if status in ("Charging", "Discharging", "Full"):
                row["on_battery"] = status == "Discharging"
            break


def _hwmon(folder: str) -> str | None:
    sensor = next(Path(folder, "hwmon").glob("hwmon[0-9]*"), None)
    return str(sensor) + "/" if sensor else None


def _amd(row: dict) -> None:
    for index in range(8):
        folder = f"/sys/class/drm/card{index}/device/"
        if hardware._read(folder + "vendor").strip() != "0x1002":
            continue
        if hardware._read(folder + "power/runtime_status").strip() == "suspended":
            continue
        row["gpu_percent"] = _number(hardware._read(folder + "gpu_busy_percent").strip(), 100)
        # amdgpu's VRAM counters can refer to shared system memory on APUs.
        if sensor := _hwmon(folder):
            power = hardware._read(sensor + "power1_average") or hardware._read(sensor + "power1_input")
            watts = _number(power.strip(), 10**10)
            temp = _number(hardware._read(sensor + "temp1_input").strip(), 200000)
            if watts is not None:
                row["power_w"] = round(watts / 10**6, 2)
            if temp is not None:
                row["temperature_c"] = round(temp / 1000, 1)
        break


def _mac(row: dict) -> None:
    output = hardware._output("/usr/sbin/sysctl", "-i", "hw.memsize", "vm.swapusage",
                              "kern.memorystatus_vm_pressure_level", timeout=0.4)
    values = dict(re.findall(r"^([\w.]+): (.*)$", output, re.M))
    level = values.get("kern.memorystatus_vm_pressure_level")
    row["pressure"] = {"1": "normal", "2": "warning", "4": "critical"}.get(level)
    swap = re.search(r"\bused\s*=\s*([0-9]{1,9}(?:\.[0-9]{1,6})?)M\b", values.get("vm.swapusage", ""))
    if swap:
        row["swap_used_gb"] = round(float(swap[1]) / 1024, 2)
    vm = hardware._output("/usr/bin/vm_stat", timeout=0.4)
    _ram(row, hardware._integer(values.get("hw.memsize")), hardware._mac_free(vm))
    power = hardware._output("/usr/bin/pmset", "-g", "batt", timeout=0.4)
    if source := re.search(r"drawing from '(AC|Battery) Power'", power):
        row["on_battery"] = source[1] == "Battery"
    if battery := re.search(r"InternalBattery[^\n]*?\s(\d{1,3})%;", power):
        row["battery_percent"] = _number(battery[1], 100)
    if not getattr(sys, "frozen", False) and sys.executable:
        result = hardware._output(sys.executable, "-I", "-S", "-B", str(Path(hardware.__file__).resolve()),
                                  "apple_status", timeout=0.6)
        status = json.loads(result)
        if isinstance(status, dict):
            row["cpu_percent"] = _cpu("Darwin", status.get("total"), status.get("idle"))
            if type(status.get("thermal")) is int:
                row["thermal"] = {0: "normal", 1: "warning", 2: "warning", 3: "critical"}.get(status["thermal"])
            if status.get("low_power") is True:
                row["power_mode"] = "low_power"


def sample() -> dict:
    """First CPU reading and unsupported or failed counters are always unknown."""
    row = dict.fromkeys(_FIELDS)
    system = hardware.platform.system()
    try:
        row["neura_rss_mb"] = _neura_rss(system)
    except (OSError, AttributeError, ValueError, ct.ArgumentError):
        pass
    try:
        if system == "Windows":
            _windows(row)
        elif system == "Linux":
            _linux(row)
        elif system == "Darwin":
            _mac(row)
    except (OSError, AttributeError, ValueError, RecursionError):
        pass
    if system in ("Windows", "Linux"):
        try:
            _nvidia(row, system)
            if system == "Linux" and all(row[k] is None for k in (
                "gpu_percent", "vram_used_gb", "vram_available_gb", "power_w", "temperature_c"
            )):
                _amd(row)
        except OSError:
            pass
    return row
