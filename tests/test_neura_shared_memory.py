"""Windows adapter-wide GPU shared bytes. No real device, process or PDH queries."""

import ctypes as ct
import threading

import pytest

from qwen_proxy.local import hardware, telemetry
from qwen_proxy.local.service import LocalService
from test_local_telemetry import Windows, host  # noqa: F401
from test_neura_device_telemetry import Pdh


class MemoryPdh:
    name = "luid_0x0000_0x1_phys_0"
    usage = 9728 << 20
    status = 1
    count = 1
    size = 512
    offset = 24
    failure = None
    opened = closed = 0

    def PdhOpenQueryW(self, source, data, query):
        assert source is None
        if self.failure == "open":
            return 1
        self.opened += 1
        query._obj.value = 0x100000001
        return 0

    def PdhAddEnglishCounterW(self, query, path, data, counter):
        assert query.value == 0x100000001 and path == r"\GPU Adapter Memory(*)\Shared Usage"
        counter._obj.value = 0x100000002
        return self.failure == "add"

    def PdhCollectQueryData(self, query):
        assert query.value == 0x100000001
        if self.failure == "exception":
            raise OSError
        return self.failure == "collect"

    def PdhGetFormattedCounterArrayW(self, counter, flags, size, count, buffer):
        assert counter.value == 0x100000002 and flags == 0x9400
        if buffer is None:
            assert size._obj.value == 0
            size._obj.value = self.size
            return 1 if self.failure == "size" else ct.c_int32(0x800007D2).value
        assert size._obj.value == len(buffer) == 512
        count._obj.value = self.count
        # x64 PDH_FMT_COUNTERVALUE_ITEM_W with an appended wide string.
        name = ct.create_unicode_buffer(self.name)
        assert ct.sizeof(name) <= len(buffer) - 24
        ct.memmove(ct.addressof(buffer) + 24, name, ct.sizeof(name))
        ct.c_void_p.from_buffer(buffer).value = ct.addressof(buffer) + self.offset
        ct.c_uint32.from_buffer(buffer, 8).value = self.status
        ct.c_int64.from_buffer(buffer, 16).value = self.usage
        if self.failure == "truncated":
            size._obj.value = 24 + ct.sizeof(name) - ct.sizeof(ct.c_wchar)
        return self.failure == "read"

    def PdhCloseQuery(self, query):
        assert query.value == 0x100000001
        self.closed += 1
        return 0


@pytest.fixture
def pdh_memory(host, monkeypatch):
    outputs = {}
    host("Windows", outputs=outputs, shared=True)
    hardware.platform.machine = lambda: "AMD64"
    monkeypatch.setattr(telemetry, "_kernel", Windows)
    monkeypatch.setattr(telemetry, "_pagefile", lambda: None)
    gpu = telemetry._WindowsGpu()
    monkeypatch.setattr(telemetry, "_windows_gpu", gpu)
    engine, api = Pdh(), MemoryPdh()
    engine.rows = [(1, 1, 0, 0, 25, 0), (2, 1, 0, 0, 42, 1)]

    def load(name, winmode):
        assert name == "pdh.dll" and winmode == 0x800
        return api if gpu.query else engine

    monkeypatch.setattr(ct, "WinDLL", load, raising=False)
    yield api, engine, outputs
    assert api.opened == api.closed


async def test_snapshot_first_read_and_fresh_adapter_gauge(pdh_memory, monkeypatch):
    api, engine, _ = pdh_memory
    monkeypatch.setattr(hardware, "detect", lambda: {"platform": "Windows", "gpu_vendor": "amd", "unified": True})
    service = LocalService()
    try:
        first = (await service.snapshot())["telemetry"]
        assert first["gpu_shared_used_gb"] == 9.5 and first["gpu_percent"] is None
        assert first["ram_used_gb"] == 24 and first["ram_available_gb"] == 8
        assert first["vram_used_gb"] is first["vram_available_gb"] is None
        api.usage, api.status = 0, 0
        second = (await service.snapshot())["telemetry"]
        assert second["gpu_shared_used_gb"] == 0 and second["gpu_percent"] == 67
        assert api.closed == engine.collects == 2
    finally:
        await service.close()


@pytest.mark.parametrize("field,value", [
    ("usage", -1), ("usage", 2**63 - 1), ("status", 2), ("status", 0x800007D1),
    ("count", 0), ("count", 2), ("count", 0xffffffff), ("size", 1), ("size", 65537),
    ("offset", 0), ("offset", 25), ("offset", 512), ("name", "_Total"),
    ("name", "pid_1_luid_0x0000_0x1_phys_0"), ("name", "luid_0x0000_0x1_phys_0#1"),
])
def test_invalid_or_ambiguous_counter_is_unknown(pdh_memory, field, value):
    api, _, _ = pdh_memory
    setattr(api, field, value)
    row = telemetry.sample()
    assert row["gpu_shared_used_gb"] is None and row["ram_used_gb"] == 24
    assert api.closed == 1


@pytest.mark.parametrize("failure", ["open", "add", "collect", "size", "read", "truncated", "exception"])
def test_missing_data_never_reuses_last_reading(pdh_memory, failure):
    api, _, _ = pdh_memory
    assert telemetry.sample()["gpu_shared_used_gb"] == 9.5
    api.failure = failure
    row = telemetry.sample()
    assert row["gpu_shared_used_gb"] is None and row["gpu_percent"] == 67
    assert api.closed == (1 if failure == "open" else 2)


def test_no_cross_adapter_or_partial_nvidia_attribution(pdh_memory):
    api, engine, outputs = pdh_memory
    outputs["nvidia-smi"] = "0, 4000, 8192, 45, 60"
    row = telemetry.sample()
    assert row["gpu_shared_used_gb"] is None and row["vram_used_gb"] == 8
    outputs["nvidia-smi"] = "N/A, 4000, 8192, N/A, N/A"
    assert telemetry.sample()["gpu_shared_used_gb"] is None and api.opened == 0
    outputs.clear()
    for luid, phys in [(2, 0), (1, 1)]:
        api.name = f"luid_0x0000_0x{luid}_phys_{phys}"
        assert telemetry.sample()["gpu_shared_used_gb"] is None
    api.name = "luid_0x0000_0x1_phys_0"
    engine.rows.append((3, 2, 0, 0, 82, 0))
    row = telemetry.sample()
    assert row["gpu_shared_used_gb"] is None and row["gpu_percent"] == 82


def test_stalled_memory_does_not_queue_or_disable_utilization(pdh_memory, monkeypatch):
    api, _, _ = pdh_memory
    started, release = threading.Event(), threading.Event()

    def stall(query):
        started.set()
        release.wait(10)
        return 0

    monkeypatch.setattr(api, "PdhCollectQueryData", stall)
    try:
        assert telemetry.sample()["gpu_shared_used_gb"] is None and started.is_set()
        row = telemetry.sample()
        assert row["gpu_shared_used_gb"] is None and row["gpu_percent"] == 67
        assert api.opened == 1 and api.closed == 0
    finally:
        release.set()
        lock = telemetry._windows_gpu.memory_lock
        assert lock.acquire(timeout=5)
        lock.release()
    assert api.closed == 1
