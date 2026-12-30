"""Probe this inference host, not the dashboard client. Call detect off the event loop."""

from __future__ import annotations

import ctypes as ct
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

if __name__ != "__main__":
    from .. import settings
    from ..providers.errors import ProviderError
    from . import install, runtimes
    from .config import Config


# Run each native query in an isolated interpreter. A driver hang or crash must not
# take the proxy down or prevent the next runtime from being checked.
def _library(name: str):
    if sys.platform == "win32":
        return ct.WinDLL(name, winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    for folder in ("/usr/lib/x86_64-linux-gnu", "/usr/lib64", "/usr/lib", "/usr/lib/wsl/lib", "/opt/rocm/lib"):
        try:
            return ct.CDLL(str(Path(folder) / name))
        except OSError:
            continue
    raise OSError("GPU library unavailable")


def _objc_value(obj: int, name: str, result=ct.c_uint64):
    objc = ct.CDLL("/usr/lib/libobjc.A.dylib")
    objc.sel_registerName.restype = ct.c_void_p
    selector = ct.c_void_p(objc.sel_registerName(name.encode()))
    responds = ct.c_void_p(objc.sel_registerName(b"respondsToSelector:"))
    send = objc.objc_msgSend
    send.argtypes = [ct.c_void_p] * 3
    send.restype = ct.c_bool
    if obj and send(ct.c_void_p(obj), responds, selector):
        send.argtypes = [ct.c_void_p] * 2
        send.restype = result
        return send(ct.c_void_p(obj), selector)
    return None


def _metal() -> list[dict]:
    metal = ct.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
    metal.MTLCreateSystemDefaultDevice.restype = ct.c_void_p
    device = metal.MTLCreateSystemDefaultDevice()
    if not device:
        return []
    return [{"vendor": "apple", "unified": True,
             "working_set": _objc_value(device, "recommendedMaxWorkingSetSize"),
             "max_allocation": _objc_value(device, "maxBufferLength")}]


def _apple_status() -> dict:
    system = ct.CDLL("/usr/lib/libSystem.B.dylib")
    ticks, count = (ct.c_uint32 * 4)(), ct.c_uint32(4)
    status = {}
    if not system.host_statistics(system.mach_host_self(), 3, ticks, ct.byref(count)) and count.value == 4:
        status.update(total=sum(ticks), idle=ticks[2])  # HOST_CPU_LOAD_INFO
    ct.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
    objc = ct.CDLL("/usr/lib/libobjc.A.dylib")
    objc.objc_getClass.restype = ct.c_void_p
    info = _objc_value(objc.objc_getClass(b"NSProcessInfo"), "processInfo", ct.c_void_p)
    status.update(thermal=_objc_value(info, "thermalState"), low_power=_objc_value(info, "isLowPowerModeEnabled", ct.c_bool))
    return status


def _compute(runtime: str) -> list[dict]:
    cuda = runtime == "cuda"
    if cuda:
        api = _library("nvcuda.dll" if sys.platform == "win32" else "libcuda.so.1")
        init, count_devices = api.cuInit, api.cuDeviceGetCount
        get_name, get_memory = api.cuDeviceGetName, api.cuDeviceTotalMem_v2
    else:
        api = _library("libamdhip64.so")
        init, count_devices = api.hipInit, api.hipGetDeviceCount
        get_name, get_memory = api.hipDeviceGetName, api.hipDeviceTotalMem
    count = ct.c_int()
    if init(0) or count_devices(ct.byref(count)):
        return []
    devices = []
    for index in range(min(count.value, 32)):
        name, size = ct.create_string_buffer(256), ct.c_size_t()
        if get_name(name, len(name), index):
            continue
        device = {"name": name.value.decode(errors="replace"), "vendor": "nvidia" if cuda else "amd"}
        if not get_memory(ct.byref(size), index):
            device["total"] = size.value
        if cuda:
            major, minor = ct.c_int(), ct.c_int()
            if not api.cuDeviceComputeCapability(ct.byref(major), ct.byref(minor), index):
                device["compute_capability"] = major.value + minor.value / 10
        else:
            free = ct.c_size_t()
            if not api.hipSetDevice(index) and not api.hipMemGetInfo(ct.byref(free), ct.byref(size)):
                device["free"] = free.value
        devices.append(device)
    return devices


def _vulkan() -> list[dict]:
    vk = _library("vulkan-1.dll" if sys.platform == "win32" else "libvulkan.so.1")
    uint, pointer = ct.c_uint32, ct.c_void_p

    class AppInfo(ct.Structure):
        _fields_ = [("type", uint), ("next", pointer), ("name", pointer), ("version", uint),
                    ("engine", pointer), ("engine_version", uint), ("api", uint)]

    class InstanceInfo(ct.Structure):
        _fields_ = [("type", uint), ("next", pointer), ("flags", uint), ("app", pointer),
                    ("layer_count", uint), ("layers", pointer), ("extension_count", uint), ("extensions", pointer)]

    class Properties(ct.Structure):
        # Only read the fixed prefix of VkPhysicalDeviceProperties.
        _fields_ = [("api", uint), ("driver", uint), ("vendor", uint), ("device", uint), ("kind", uint),
                    ("name", ct.c_char * 256), ("rest", ct.c_uint64 * 256)]

    class Heap(ct.Structure):
        _fields_ = [("size", ct.c_uint64), ("flags", uint)]

    class Memory(ct.Structure):
        _fields_ = [("count", uint), ("types", uint * 64), ("heap_count", uint), ("heaps", Heap * 16)]

    class Extension(ct.Structure):
        _fields_ = [("name", ct.c_char * 256), ("version", uint)]

    class Maintenance3(ct.Structure):
        _fields_ = [("type", uint), ("next", pointer), ("descriptors", uint), ("maximum", ct.c_uint64)]

    class Properties2(ct.Structure):
        _fields_ = [("type", uint), ("next", ct.POINTER(Maintenance3)), ("properties", Properties)]

    class Budget(ct.Structure):
        _fields_ = [("type", uint), ("next", pointer), ("budgets", ct.c_uint64 * 16), ("usage", ct.c_uint64 * 16)]

    class Memory2(ct.Structure):
        _fields_ = [("type", uint), ("next", ct.POINTER(Budget)), ("memory", Memory)]

    def has_budget(handle):
        size = uint()
        query = vk.vkEnumerateDeviceExtensionProperties
        if query(handle, None, ct.byref(size), None) or not 0 < size.value <= 1024:
            return False
        extensions = (Extension * size.value)()
        return not query(handle, None, ct.byref(size), extensions) and any(
            ext.name == b"VK_EXT_memory_budget" for ext in extensions)

    instance, count, version = pointer(), uint(), uint()
    v11 = (1 << 22) | (1 << 12)
    info = InstanceInfo(type=1)
    if (hasattr(vk, "vkEnumerateInstanceVersion") and not vk.vkEnumerateInstanceVersion(ct.byref(version))
            and version.value >= v11):
        app = AppInfo(api=v11)
        info.app = ct.addressof(app)
    if vk.vkCreateInstance(ct.byref(info), None, ct.byref(instance)):
        return []
    devices = []
    try:
        if vk.vkEnumeratePhysicalDevices(instance, ct.byref(count), None) or not 0 < count.value <= 32:
            return []
        handles = (pointer * count.value)()
        if vk.vkEnumeratePhysicalDevices(instance, ct.byref(count), handles):
            return []
        for address in handles[:count.value]:
            props, memory = Properties(), Memory()
            vk.vkGetPhysicalDeviceProperties(pointer(address), ct.byref(props))
            if props.kind not in (1, 2):  # exclude software rasterizers and virtual devices
                continue
            vk.vkGetPhysicalDeviceMemoryProperties(pointer(address), ct.byref(memory))
            # Only the largest device-local heap; never sum overlapping UMA heaps.
            total, index = max(((heap.size, i) for i, heap in enumerate(memory.heaps[:memory.heap_count])
                                if heap.flags & 1), default=(None, None))
            vendor = {0x1002: "amd", 0x10de: "nvidia", 0x8086: "intel"}.get(props.vendor, "unknown")
            device = {"name": props.name.decode(errors="replace"), "vendor": vendor,
                      "unified": props.kind == 1, "total": total}
            if props.driver and vendor == "amd":
                device["driver_version"] = f"{props.driver >> 22}.{props.driver >> 12 & 1023}.{props.driver & 4095}"
            if info.app and props.api >= v11:
                limits = Maintenance3(type=1000168000)
                extended = Properties2(type=1000059001, next=ct.pointer(limits))
                vk.vkGetPhysicalDeviceProperties2(pointer(address), ct.byref(extended))
                if 0 < limits.maximum < 2**64 - 1:
                    device["max_allocation"] = limits.maximum
                if index is not None and has_budget(pointer(address)):
                    budget = Budget(type=1000237000)
                    memory2 = Memory2(type=1000059006, next=ct.pointer(budget))
                    vk.vkGetPhysicalDeviceMemoryProperties2(pointer(address), ct.byref(memory2))
                    if 0 < budget.budgets[index] <= total:
                        device["budget"] = budget.budgets[index]
            devices.append(device)
    finally:
        vk.vkDestroyInstance(instance, None)
    return devices


if __name__ == "__main__":
    probe = sys.argv[1]
    if probe == "apple_status":
        print(json.dumps(_apple_status()))
    elif probe == "metal":
        print(json.dumps(_metal()))
    elif probe == "vulkan":
        print(json.dumps(_vulkan()))
    elif probe in ("cuda", "rocm"):
        print(json.dumps(_compute(probe)))
    sys.exit()


# AdapterRAM is a 32-bit field and is particularly misleading for shared memory.
_WINDOWS_INFO = """
$memory = @(Get-CimInstance Win32_PhysicalMemory -Property Capacity,ConfiguredClockSpeed,Speed)
$ram = ($memory | Measure-Object Capacity -Sum).Sum
$computer = Get-CimInstance Win32_ComputerSystem -Property Model,TotalPhysicalMemory
if (!$ram) { $ram = $computer.TotalPhysicalMemory }
$cpus = @(Get-CimInstance Win32_Processor -Property Name,NumberOfCores,NumberOfLogicalProcessors)
@{
    model = $computer.Model
    physical = ($cpus | Measure-Object NumberOfCores -Sum).Sum
    logical = ($cpus | Measure-Object NumberOfLogicalProcessors -Sum).Sum
    ram = $ram
    memory = @($memory | ForEach-Object {
        @{configured = $_.ConfiguredClockSpeed; speed = $_.Speed}
    })
    free = (Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory * 1024
    cpu = $cpus[0].Name
    gpu = @(Get-CimInstance Win32_VideoController -Property Name,DriverVersion | ForEach-Object {
        @{name = $_.Name; driver_version = $_.DriverVersion}
    })
} | ConvertTo-Json -Compress
"""


def _system32() -> Path:
    folder = ct.create_unicode_buffer(32768)
    if os.name == "nt" and ct.windll.kernel32.GetSystemDirectoryW(folder, len(folder)):
        return Path(folder.value)
    return Path(r"C:\Windows\System32")


def _output(*command: str, timeout: float = 4) -> str:
    env = {key: os.environ[key] for key in ("TEMP", "TMP", "TMPDIR", "LANG", "CUDA_VISIBLE_DEVICES") if key in os.environ}
    if os.name == "nt":
        system = _system32()
        if command[0] == str(system / "nvidia-smi.exe"):
            # NVML discovery on Windows fails with exit 255 without these roots.
            env.update({key: os.environ[key] for key in ("ProgramFiles", "ProgramData") if key in os.environ})
        env.update(PATH=str(system), SystemRoot=str(system.parent), WINDIR=str(system.parent),
                   NoDefaultCurrentDirectoryInExePath="1")
    else:
        env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME="/var/empty")
    try:
        result = subprocess.run(command, env=env, cwd=Path(sys.executable).parent, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout[:65536].decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _name(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9 .()_+/@:-]{1,128}", value):
        return value.strip() or None
    return None


def _gb(size: object, *, available: bool = False) -> float | None:
    if type(size) not in (int, float) or not 0 <= size <= 2**60:
        return None
    if available:
        return round(size / (1 << 30), 2)
    return round(size / (1 << 30), 1) if size else None


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            return file.read(1 << 20 if path == "/proc/cpuinfo" else 65536)
    except OSError:
        return ""


def _integer(value: object) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value):
        return int(value)
    return None


def _mac_free(vm: str) -> int | None:
    page = re.search(r"page size of (\d{1,8}) bytes", vm)
    pages = re.findall(r"Pages (?:free|inactive):\s*(\d{1,16})", vm)
    return int(page[1]) * sum(map(int, pages)) if page and len(pages) == 2 else None


def _linux_memory() -> dict[str, int]:
    return {key: int(value) * 1024 for key, value in re.findall(
        r"^(MemTotal|MemAvailable|SwapTotal|SwapFree):\s+(\d{1,16}) kB", _read("/proc/meminfo"), re.M)}


def _host(system: str) -> dict:
    if system == "Windows":
        shell = _system32() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        try:
            data = json.loads(_output(str(shell), "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_INFO))
            return data if isinstance(data, dict) else {}
        except (ValueError, RecursionError):
            return {}
    if system == "Darwin":
        output = _output("/usr/sbin/sysctl", "machdep.cpu.brand_string", "hw.memsize", "hw.model",
                         "hw.physicalcpu", "hw.logicalcpu")
        values = dict(re.findall(r"^([\w.]+): (.*)$", output, re.M))
        return {"cpu": values.get("machdep.cpu.brand_string"), "model": values.get("hw.model"),
                "ram": _integer(values.get("hw.memsize")), "free": _mac_free(_output("/usr/bin/vm_stat")),
                "physical": _integer(values.get("hw.physicalcpu")), "logical": _integer(values.get("hw.logicalcpu"))}
    info = _read("/proc/cpuinfo")
    cpu = re.search(r"^model name\s*:\s*(.+)$", info, re.M)
    memory = _linux_memory()
    host = {"cpu": cpu[1] if cpu else None, "ram": memory.get("MemTotal"), "free": memory.get("MemAvailable"),
            "model": _read("/sys/class/dmi/id/product_name").strip()}
    if len(info) < 1 << 20:
        logical = re.findall(r"^processor\s*:\s*\d+", info, re.M)
        sockets = re.findall(r"^physical id\s*:\s*(\d+)", info, re.M)
        cores = re.findall(r"^core id\s*:\s*(\d+)", info, re.M)
        host["logical"] = len(logical)
        if len(logical) == len(sockets) == len(cores):
            host["physical"] = len(set(zip(sockets, cores)))
    return host


def _runtime(runtime: str) -> list[dict]:
    if getattr(sys, "frozen", False) or not sys.executable:
        return []
    try:
        devices = json.loads(_output(sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve()), runtime))
    except (ValueError, RecursionError):
        return []
    return [row for row in devices[:32] if isinstance(row, dict)] if isinstance(devices, list) else []


def _nvidia_query(system: str, fields: str, timeout: float) -> str:
    if system == "Windows":
        exe = str(_system32() / "nvidia-smi.exe")
    else:
        exe = "/usr/lib/wsl/lib/nvidia-smi" if Path("/usr/lib/wsl/lib/nvidia-smi").is_file() else "/usr/bin/nvidia-smi"
    return _output(exe, "--query-gpu=" + fields, "--format=csv,noheader,nounits", timeout=timeout)


def _nvidia(system: str) -> list[dict]:
    output = _nvidia_query(system, "name,memory.total,memory.free,driver_version", 4)
    rows = []
    for line in output.splitlines()[:32]:
        parts = [part.strip() for part in line.split(",")]
        if len(parts) in (3, 4) and all(re.fullmatch(r"\d{1,9}", part) for part in parts[1:3]):
            rows.append({"vendor": "nvidia", "name": parts[0], "total": int(parts[1]) << 20,
                         "free": int(parts[2]) << 20, "driver_version": parts[3] if len(parts) == 4 else None})
    return rows


def _vendor(name: str) -> str:
    for vendor, pattern in (("nvidia", "nvidia|geforce|tesla"), ("amd", "amd|radeon"),
                            ("intel", "intel"), ("apple", "apple")):
        if re.search(pattern, name, re.I):
            return vendor
    return "unknown"


def _cores(value: object) -> int | None:
    if type(value) in (int, float) and 1 <= value <= 65536 and value == int(value):
        return int(value)
    return None


def _memory_speed(modules: object) -> int | None:
    """Windows-reported MT/s, not measured bandwidth. Never infer a DDR multiplier."""
    if not isinstance(modules, list):
        return None
    speed = None
    for module in modules:
        if not isinstance(module, dict):
            return None
        value = module.get("configured")
        if value is None or (type(value) in (int, float) and value == 0):
            value = module.get("speed")
        if type(value) not in (int, float) or not 400 <= value <= 16000 or value != int(value):
            return None
        if speed is not None and speed != value:
            return None
        speed = int(value)
    return speed


def _model(value: object) -> str | None:
    # OEM product model, never the OS computer name, serial, UUID or account.
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9 .(),_+/-]{1,96}", value):
        return None
    if value.strip().lower() in ("system product name", "default string", "to be filled by o.e.m.", "unknown", "none"):
        return None
    if re.fullmatch(r"[a-fA-F0-9-]{20,}", value.strip()):
        return None
    return value.strip() or None


_GPU_FIELDS = ("driver_version", "gpu_budget_gb", "gpu_budget_source", "gpu_addressable_gb", "max_allocation_gb",
               "max_allocation_source", "metal_working_set_gb", "firmware_reserved_gb")


def _limits(gpu: dict, row: dict, runtime: str | None) -> None:
    driver = row.get("driver_version")
    if not gpu["driver_version"] and isinstance(driver, str) and re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,4}", driver):
        gpu["driver_version"] = driver
    if not runtime:
        return
    size = _gb(row.get("total"))
    maximum = _gb(row.get("max_allocation"))
    working_set = _gb(row.get("working_set"))
    # Vulkan reports a process budget, HIP a free-memory snapshot. Neither is a BIOS reservation.
    raw = row.get("free" if runtime == "rocm" else "budget")
    budget = _gb(raw, available=True)
    if size is not None and budget is not None and raw > row["total"]:
        budget = None
    gpu["runtime_limits"][runtime] = {"gpu_addressable_gb": size, "gpu_budget_gb": budget,
                                      "max_allocation_gb": maximum, "metal_working_set_gb": working_set}
    # Keep the common estimate conservative when more than one API sees this card.
    if size is not None and (gpu["gpu_addressable_gb"] is None or size < gpu["gpu_addressable_gb"]):
        gpu["gpu_addressable_gb"] = size
    if budget is not None and (gpu["gpu_budget_gb"] is None or budget < gpu["gpu_budget_gb"]):
        gpu.update(gpu_budget_gb=budget, gpu_budget_source=runtime)
    if maximum and (not gpu["max_allocation_gb"] or maximum < gpu["max_allocation_gb"]):
        gpu.update(max_allocation_gb=maximum, max_allocation_source=runtime)
    if working_set:
        gpu["metal_working_set_gb"] = working_set


def _devices(system: str, host: dict, runtimes: list[str]) -> list[dict]:
    # Match the nth instance of the same card across probes, without summing cards.
    devices = {}
    cpu = _name(host.get("cpu")) or ""
    sources = [(runtime, _runtime(runtime)) for runtime in runtimes]
    if "cuda" in runtimes:
        sources.append((None, _nvidia(system)))
    if "metal" in runtimes:
        sources.append((None, [{"vendor": "apple", "unified": True}]))
    if isinstance(host.get("gpu"), list):
        sources.append((None, [item if isinstance(item, dict) else {"name": item} for item in host["gpu"][:32]]))
    if "vulkan" in runtimes and re.search(r"Ryzen AI Max", cpu, re.I) and not any(
            row.get("vendor") == "amd" or _vendor(_name(row.get("name")) or "") == "amd"
            for _, rows in sources for row in rows):
        sources.append((None, [{"vendor": "amd", "name": cpu, "unified": True}]))
    for runtime, rows in sources:
        seen = {}
        for row in rows:
            name = _name(row.get("name"))
            if not name and row.get("vendor") == "apple":
                name = cpu or "Apple Silicon"
            if not name:
                continue
            vendor = row.get("vendor") or _vendor(name)
            if vendor not in ("nvidia", "amd", "intel", "apple", "unknown"):
                continue
            key = re.sub(r" \(radv [a-z0-9_ -]+\)$", "", name.casefold())
            seen[key] = seen.get(key, 0) + 1
            gpu = devices.setdefault((key, seen[key]), {
                "name": name, "vendor": vendor, "unified": False, "vram_gb": None, "vram_available_gb": None,
                "runtimes": [], "runtime_limits": {}, **dict.fromkeys(_GPU_FIELDS),
            })
            _limits(gpu, row, runtime)
            if runtime:
                gpu["runtimes"].append(runtime)
            if runtime == "cuda" and type(row.get("compute_capability")) in (int, float):
                gpu["compute_capability"] = row["compute_capability"]
            if vendor == "amd" and (
                re.search(r"Radeon(?:\(TM\))? (?:80[56]0S|[678]80M)\b", name, re.I)
                or re.search(r"Ryzen AI Max", cpu, re.I) and not re.search(r"\b(?:RX|Pro)\b", name, re.I)
            ):
                gpu["unified"] = True
            if row.get("unified") is True or gpu["unified"]:
                gpu.update(unified=True, vram_gb=None, vram_available_gb=None)
            else:
                if gpu["vram_gb"] is None:
                    gpu["vram_gb"] = _gb(row.get("total"))
                if gpu["vram_available_gb"] is None:
                    gpu["vram_available_gb"] = _gb(row.get("free"), available=True)
    return sorted(devices.values(), key=lambda gpu: (
        min((runtimes.index(r) for r in gpu["runtimes"]), default=len(runtimes)),
        gpu["vendor"] == "unknown"))


def _partial(root: Path, engine: str) -> bool:
    folder = root / engine
    try:
        for parent in (*reversed(folder.parents), folder):
            if not install._check(parent, directory=True):
                return False
        return (install._check(folder / "current") or install._check(folder / "a", directory=True)
                or install._check(folder / "b", directory=True))
    except (OSError, install.InstallError):
        return True


def _versions(root: Path, available: list[str]) -> tuple[dict, dict]:
    from .compatibility import meets, minimum

    versions = install.installed_versions(root)
    status = {}
    for engine in ("llama", "mlx", "vllm"):
        version = versions.get(engine)
        if not version:
            status[engine] = "incomplete" if _partial(root, engine) else "not_installed"
        elif engine not in available:
            status[engine] = "incompatible"
        elif not meets(engine, version, minimum(engine)):
            status[engine] = "outdated"
        else:
            status[engine] = "installed"
    return versions, status


def detect() -> dict[str, Any]:
    """Report runtime discovery only. Inference verification belongs to the worker."""
    system = platform.system()
    machine = platform.machine().lower()
    arch = "x86_64" if machine == "amd64" else machine
    apple = system == "Darwin" and arch == "arm64"
    x64 = arch == "x86_64" and sys.maxsize > 2**32
    supported = apple or (system in ("Linux", "Windows") and x64)
    version = platform.version() if system == "Windows" else platform.release()
    if system == "Darwin":
        version = platform.mac_ver()[0]
    host = _host(system) if system in ("Darwin", "Windows", "Linux") else {}
    probes = {"Darwin": ["metal"], "Windows": ["cuda", "vulkan"], "Linux": ["cuda", "rocm", "vulkan"]}
    devices = _devices(system, host, probes[system]) if supported else []
    primary = devices[0] if devices else {}
    found = {runtime for gpu in devices for runtime in gpu["runtimes"]}
    accelerator = next(iter(primary.get("runtimes", [])), "cpu")
    compute = primary.get("compute_capability")
    available = ["llama"] if supported else []
    recommended = "llama" if supported else None
    if apple and "metal" in found:
        available.insert(0, "mlx")
        recommended = "mlx"
    elif system == "Linux" and "cuda" in found and (compute or 0) >= 7.5 and sys.version_info >= (3, 11):
        available.append("vllm")
        if (primary.get("vram_gb") or 0) >= 72:
            recommended = "vllm"
    if not supported:
        reason = "No managed engine for this system. Use a local OpenAI-compatible server."
    elif accelerator == "cpu":
        reason = "No supported GPU runtime detected. Use llama.cpp on the CPU."
    elif apple:
        reason = "Metal detected. Prefer MLX for compatible models or llama.cpp for GGUF."
    else:
        reason = f"{accelerator.upper()} detected. Engine selection also depends on model format and memory."
    if primary.get("unified"):
        caution = "The GPU shares system memory. Leave room for the OS, other apps and the context cache."
    elif primary.get("vram_gb"):
        caution = "Models larger than VRAM may need CPU offload with llama.cpp. Leave room for the context cache."
    else:
        caution = "Check available memory before downloading. Longer contexts and concurrent requests use more RAM."
    root = settings.config_dir() / "local-inference"
    versions, status = _versions(root, available)
    try:
        disk = _gb(shutil.disk_usage(next(folder for folder in (root, *root.parents) if folder.is_dir())).free,
                   available=True)
    except (StopIteration, OSError):
        disk = None
    return {
        "platform": system, "os_version": _name(version), "arch": arch, "cpu": _name(host.get("cpu")),
        "physical_cores": _cores(host.get("physical")), "logical_cores": _cores(host.get("logical")),
        "device_name": _model(host.get("model")), **{key: primary.get(key) for key in _GPU_FIELDS},
        "ram_gb": _gb(host.get("ram")), "ram_available_gb": _gb(host.get("free"), available=True),
        "memory_speed_mts": _memory_speed(host.get("memory")),
        "gpu": primary.get("name"), "gpu_vendor": primary.get("vendor", "unknown"), "gpu_devices": devices,
        "vram_gb": primary.get("vram_gb"), "vram_available_gb": primary.get("vram_available_gb"),
        "unified": primary.get("unified", False), "cuda_compute_capability": compute,
        "metal_available": "metal" in found, "cuda_available": "cuda" in found,
        "vulkan_available": "vulkan" in found, "rocm_available": "rocm" in found,
        "disk_free_gb": disk, "installed_engines": versions, "engine_status": status,
        "runtimes": runtimes.discover(versions),
        "recommended": recommended, "recommended_accelerator": accelerator if supported else None,
        "available": available, "reason": reason, "caution": caution,
    }


def choose(config: Config, hardware: dict[str, Any]) -> str:
    """Use the same eligibility and ordering as the dashboard preview and worker."""
    if config.mode != "managed":
        config.resolve("external")
        return "external"
    from .planning import plan

    rows = plan(config, hardware)["candidates"]
    for row in rows:
        if row["eligible"]:
            return row["engine"]
    if rows:
        raise ProviderError(rows[0]["code"], rows[0]["reason"], 400)
    raise ProviderError("unsupported_engine", "No supported engine for this selection on this computer.", 400)
