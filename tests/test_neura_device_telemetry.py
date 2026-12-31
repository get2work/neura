"""Simulated GPU counters only; no native PDH calls or real ioreg."""

import ctypes as ct
import subprocess

import pytest

from qwen_proxy.local import benchmark, hardware, telemetry
from test_local_telemetry import Windows, host  # noqa: F401


@pytest.mark.parametrize("stats,expected", [
    ('"Other"=4,"Device Utilization %"=64,"Renderer Utilization %"=95', 64),
    ('"Device Utilization %"=0', 0), ('"Device Utilization %"=101', None),
    ('"Device Utilization %"=3junk', None), ('"Renderer Utilization %"=50', None),
])
def test_apple_gpu(host, monkeypatch, stats, expected):
    outputs = {"ioreg": '  "PerformanceStatistics" = {' + stats + '}'}
    host("Darwin", outputs=outputs)
    hardware.platform.machine = lambda: "arm64"
    run = subprocess.run
    calls = []

    def record(command, **options):
        if command[0] == "/usr/sbin/ioreg":
            assert "IOAccelerator" in command and options["timeout"] <= 0.4
            calls.append(command)
        return run(command, **options)

    monkeypatch.setattr(subprocess, "run", record)
    row = telemetry.sample()
    assert row["gpu_percent"] == expected and row["vram_used_gb"] is None
    hardware.platform.machine = lambda: "x86_64"
    assert telemetry.sample()["gpu_percent"] is None and len(calls) == 1
    hardware.platform.machine = lambda: "arm64"
    outputs.clear()
    assert telemetry.sample()["gpu_percent"] is None


class Pdh:
    collects = 0
    closed = False
    failure = False
    size = 4096
    rows = [(1, 1, 0, 0, 20, 0), (2, 1, 0, 0, 35, 1), (3, 1, 0, 1, 52, 0),
            (4, 2, 0, 0, 15, 0), (5, 1, 1, 0, 14, 0)]

    def PdhOpenQueryW(self, source, data, query):
        query._obj.value = 123
        return 0

    def PdhAddEnglishCounterW(self, query, path, data, counter):
        assert query.value == 123 and path == r"\GPU Engine(*)\Utilization Percentage"
        counter._obj.value = 456
        return 0

    def PdhCollectQueryData(self, query):
        self.collects += 1
        return self.failure

    def PdhCloseQuery(self, query):
        self.closed = True

    def PdhGetFormattedCounterArrayW(self, counter, flags, size, count, buffer):
        assert counter.value == 456 and flags == 0x8200
        if buffer is None:
            size._obj.value = self.size
            return ct.c_int32(0x800007D2).value
        assert len(buffer) == 4096
        count._obj.value = len(self.rows)
        self.names = []
        for i, (pid, luid, phys, eng, value, status) in enumerate(self.rows):
            name = ct.create_unicode_buffer(f"pid_{pid}_luid_0x0000_0x{luid}_phys_{phys}_eng_{eng}_engtype_3D")
            self.names.append(name)
            ct.c_void_p.from_buffer(buffer, i * 24).value = ct.addressof(name)
            ct.c_uint32.from_buffer(buffer, i * 24 + 8).value = status
            ct.c_double.from_buffer(buffer, i * 24 + 16).value = value
        return 0


@pytest.fixture
def pdh(host, monkeypatch):
    outputs = {}
    host("Windows", outputs=outputs)
    hardware.platform.machine = lambda: "AMD64"
    monkeypatch.setattr(telemetry, "_kernel", Windows)
    monkeypatch.setattr(telemetry, "_pagefile", lambda: None)
    for gpu in ("_windows_gpu", "_benchmark_gpu"):
        monkeypatch.setattr(telemetry, gpu, telemetry._WindowsGpu())
    api = Pdh()

    def load(name, winmode):
        assert name == "pdh.dll" and winmode == 0x800
        return api

    monkeypatch.setattr(ct, "WinDLL", load, raising=False)
    return api, outputs


def test_busiest_engine_across_processes_and_nvidia_priority(pdh):
    api, outputs = pdh
    assert telemetry.sample()["gpu_percent"] is None
    row = telemetry.sample()
    assert row["gpu_percent"] == 55 and row["vram_used_gb"] is None
    outputs["nvidia-smi"] = "0, 2000, 500, 80, 45"
    assert telemetry.sample()["gpu_percent"] == 0 and api.collects == 2
    outputs.clear()
    api.failure = True
    assert telemetry.sample()["gpu_percent"] is None and api.closed
    api.failure = False
    assert telemetry.sample()["gpu_percent"] is None


async def test_context_load_needs_separate_nvidia_and_pdh_baselines(pdh):
    api, outputs = pdh
    monitor = benchmark._Monitor(None)
    await monitor.sample()  # PDH starts before loading.
    monitor.context_active = monitor.measuring = True
    outputs["nvidia-smi"] = "0, 2000, 500, 30, 45"
    await monitor.sample()
    outputs.clear()
    api.rows = [(1, 1, 0, 0, 80, 0)]  # First PDH delta still includes loading.
    await monitor.sample()
    assert not monitor.context_load()
    api.rows = [(1, 1, 0, 0, 0, 0)]
    await monitor.sample()
    assert monitor.context_load() == dict(context_gpu_avg_percent=0, context_gpu_samples=1)
    outputs["nvidia-smi"] = "0, 2000, 500, 50, 45"
    await monitor.sample()
    metrics = {}
    monitor.finish(metrics)
    assert metrics["context_gpu_avg_percent"] == 0 and metrics["context_gpu_samples"] == 2
    assert metrics["peak_gpu_percent"] == 80 and metrics["mean_power_w"] == 40
    assert api.collects == 3


def test_unreliable_gpu_keeps_host_memory(pdh):
    api, _ = pdh
    telemetry.sample()
    for value, status in [(float("nan"), 0), (-1, 0), (101, 1), (0, 2)]:
        api.rows = [(1, 1, 0, 0, value, status)]
        row = telemetry.sample()
        assert row["gpu_percent"] is None and row["ram_used_gb"] == 24
    api.size = 3 << 20
    assert telemetry.sample()["gpu_percent"] is None


def test_stalled_provider_does_not_queue_more_reads(pdh, monkeypatch):
    import threading

    api, _ = pdh
    started, release = threading.Event(), threading.Event()

    def stall(query):
        api.collects += 1
        started.set()
        release.wait(10)
        return 0

    monkeypatch.setattr(api, "PdhCollectQueryData", stall)
    try:
        assert telemetry.sample()["gpu_percent"] is None and started.is_set()
        assert telemetry.sample()["gpu_percent"] is None and api.collects == 1
    finally:
        release.set()
        assert telemetry._windows_gpu.lock.acquire(timeout=5)
        telemetry._windows_gpu.lock.release()
