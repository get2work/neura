"""Host samples with recorded OS shapes; no real device or shell probes."""

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from qwen_proxy.local import hardware, telemetry


_FIELDS = {"cpu_percent", "gpu_percent", "ram_available_gb", "ram_used_gb", "vram_available_gb", "vram_used_gb",
           "swap_used_gb", "pressure", "power_w", "temperature_c", "battery_percent", "on_battery", "thermal",
           "power_mode", "neura_rss_mb", "gpu_shared_used_gb"}


@pytest.fixture
def host(monkeypatch):
    def fake(system, files=None, outputs=None, *, shared=False):
        monkeypatch.setattr(hardware, "platform", SimpleNamespace(system=lambda: system))
        monkeypatch.setattr(hardware, "_read", lambda name: (files or {}).get(name, ""))
        monkeypatch.setattr(telemetry, "_previous", {})
        if not shared:
            monkeypatch.setattr(telemetry, "_shared_usage", lambda adapters: None)

        def run(command, **options):
            assert 0 < options["timeout"] <= 1 and options["stdin"] == subprocess.DEVNULL and not options.get("shell")
            key = command[0].replace("\\", "/").split("/")[-1].removesuffix(".exe")
            if command[0] == hardware.sys.executable:
                assert command[1:4] == ("-I", "-S", "-B") and command[-1] == "apple_status"
                key = "apple_status"
            if key == "nvidia-smi":
                assert "utilization.gpu" in command[1] and "memory.used" in command[1]
            value = (outputs or {}).get(key)
            if value is None:
                raise subprocess.TimeoutExpired("SECRET", 1)
            return SimpleNamespace(stdout=value.encode())

        monkeypatch.setattr(hardware.subprocess, "run", run)

    return fake


class Windows:
    ticks = (100, 200, 100)
    battery = (1, 128, 255, 0)
    memory_signal = 1

    def CreateMemoryResourceNotification(self, kind):
        return kind + 10

    def WaitForSingleObject(self, handle, timeout):
        assert timeout == 0
        return 0 if handle.value - 10 == self.memory_signal else 258

    def CloseHandle(self, handle):
        self.closed = handle.value

    def GetSystemTimes(self, idle, kernel, user):
        idle._obj.value, kernel._obj.value, user._obj.value = self.ticks
        return 1

    def GlobalMemoryStatusEx(self, output):
        assert output._obj.length == 64
        output._obj.total, output._obj.free = 32 << 30, 8 << 30
        return 1

    def GetSystemPowerStatus(self, output):
        output._obj.ac, output._obj.flags, output._obj.percent, output._obj.saver = self.battery
        return 1


async def test_windows_workstation_cpu_deltas_and_first_gpu(monkeypatch, host):
    host("Windows", outputs={"nvidia-smi": "54, 10240, 1800, 174.5, 62\n82, 2048, 8000, 310, 72"})
    kernel = Windows()
    monkeypatch.setattr(telemetry, "_kernel", lambda: kernel)
    monkeypatch.setattr(telemetry, "_pagefile", lambda: 1 << 29)
    first = await asyncio.to_thread(telemetry.sample)
    assert first.keys() == _FIELDS and first["cpu_percent"] is None
    kernel.ticks = (125, 240, 160)
    row = await asyncio.to_thread(telemetry.sample)
    assert row["cpu_percent"] == 75 and row["gpu_percent"] == 54
    assert row["pressure"] == "normal" and kernel.closed == 11
    assert row["ram_available_gb"] == 8 and row["ram_used_gb"] == 24 and row["swap_used_gb"] == 0.5
    assert row["vram_available_gb"] == 10 and row["vram_used_gb"] == 1.76
    assert row["power_w"] == 174.5 and row["temperature_c"] == 62
    assert row["battery_percent"] is None and row["on_battery"] is False
    assert telemetry.sample()["cpu_percent"] is None


def test_windows_battery_and_missing_gpu(monkeypatch, host):
    host("Windows")
    kernel = Windows()
    kernel.battery = (0, 2, 12, 1)
    kernel.memory_signal = 0
    monkeypatch.setattr(telemetry, "_kernel", lambda: kernel)
    monkeypatch.setattr(telemetry, "_pagefile", lambda: None)
    row = telemetry.sample()
    assert row["on_battery"] is True and row["battery_percent"] == 12 and row["power_mode"] == "battery_saver"
    assert row["gpu_percent"] is row["vram_available_gb"] is row["swap_used_gb"] is None
    assert row["pressure"] == "warning" and kernel.closed == 10
    kernel.memory_signal = None
    assert telemetry.sample()["pressure"] is None


def test_linux_amd_shared_memory_is_not_vram(host, monkeypatch):
    monkeypatch.setattr(telemetry, "_hwmon", lambda folder: "/sensor/")
    files = {"/proc/meminfo": "MemTotal: 100663296 kB\nMemAvailable: 33554432 kB\nSwapTotal: 4194304 kB\nSwapFree: 1048576 kB",
             "/proc/stat": "cpu  20 0 10 50 10 5 0 5 2 0\ncpu0 20 0 10 50 10 5 0 5 2 0",
             "/sys/class/drm/card1/device/vendor": "0x1002\n", "/sys/class/drm/card1/device/gpu_busy_percent": "37\n",
             "/sys/class/drm/card1/device/mem_info_vram_total": str(32 << 30),
             "/sys/class/power_supply/BAT0/capacity": "67\n", "/sys/class/power_supply/BAT0/status": "Discharging\n",
             "/sensor/temp1_input": "55120", "/sensor/power1_average": "13700000",
             "/sys/firmware/acpi/platform_profile": "balanced\n"}
    host("Linux", files)
    assert telemetry.sample()["cpu_percent"] is None
    files["/proc/stat"] = "cpu  50 0 20 100 20 5 0 5 6 0"
    row = telemetry.sample()
    assert row["cpu_percent"] == 40 and row["gpu_percent"] == 37
    assert row["ram_available_gb"] == 32 and row["ram_used_gb"] == 64 and row["swap_used_gb"] == 3
    assert row["battery_percent"] == 67 and row["on_battery"] is True and row["power_mode"] == "balanced"
    assert row["pressure"] is row["thermal"] is row["vram_available_gb"] is None
    assert row["power_w"] == 13.7 and row["temperature_c"] == 55.1


@pytest.mark.parametrize("level,expected", [(1, "normal"), (2, "warning"), (4, "critical"), (3, None)])
def test_apple_silicon_memory_swap_and_pressure(host, level, expected):
    outputs = {"sysctl": f"kern.memorystatus_vm_pressure_level: {level}\nhw.memsize: {64 << 30}\n"
                         "vm.swapusage: total = 4096.00M  used = 1536.00M  free = 2560.00M  (encrypted)",
               "vm_stat": "page size of 16384 bytes\nPages free: 655360.\nPages inactive: 131072.",
               "pmset": "Now drawing from 'AC Power'\n -InternalBattery-0 (id=SECRET)\t71%; charging;",
               "apple_status": json.dumps({"total": 100, "idle": 50, "thermal": 2, "low_power": True})}
    host("Darwin", outputs=outputs)
    assert telemetry.sample()["cpu_percent"] is None
    outputs["apple_status"] = json.dumps({"total": 200, "idle": 60, "thermal": 2, "low_power": True})
    row = telemetry.sample()
    assert row["pressure"] == expected and row["thermal"] == "warning" and row["power_mode"] == "low_power"
    assert row["ram_available_gb"] == 12 and row["ram_used_gb"] == 52 and row["swap_used_gb"] == 1.5
    assert row["cpu_percent"] == 90 and row["vram_used_gb"] is None
    assert row["battery_percent"] == 71 and row["on_battery"] is False and "SECRET" not in json.dumps(row)


@pytest.mark.parametrize("system", ["Other", "Darwin", "Linux"])
def test_unavailable_counters_never_invent_zero(host, system):
    host(system, outputs={"nvidia-smi": "123, N/A, -1, nan, SECRET", "apple_status": "SECRET"})
    assert telemetry.sample() == dict.fromkeys(_FIELDS)
