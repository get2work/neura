"""Watching a benchmark must not change what it records. Synthetic counters through the real telemetry code."""

import asyncio
import ctypes as ct

import pytest

from qwen_proxy.local import benchmark, hardware, service, telemetry, workload
from test_local_benchmark import rig  # noqa: F401
from test_local_telemetry import Windows, host  # noqa: F401
from test_neura_device_telemetry import Pdh

read_counters = telemetry.sample  # The rig replaces it.


class Counters(Pdh):
    """CPU ticks and a PDH rate counter that averages between two collects of the same query."""

    def __init__(self):
        self.total = self.busy = 0
        self.kernel = Windows()
        self.advance(0)
        self.last, self.loads = {}, {}

    def advance(self, load):
        self.total += 100
        self.busy += load
        self.kernel.ticks = self.total - self.busy, self.total, 0

    def PdhOpenQueryW(self, source, data, query):
        query._obj.value = len(self.last) + 1
        self.last[query._obj.value] = self.total, self.busy
        return 0

    def PdhAddEnglishCounterW(self, query, path, data, counter):
        counter._obj.value = query.value
        return 0

    def PdhCollectQueryData(self, query):
        total, busy = self.last[query.value]
        elapsed = self.total - total
        self.loads[query.value] = 100 * (self.busy - busy) / elapsed if elapsed else 0
        self.last[query.value] = self.total, self.busy
        return 0

    def PdhGetFormattedCounterArrayW(self, counter, *args):
        self.rows = [(1, 1, 0, 0, self.loads[counter.value], 0)]
        return super().PdhGetFormattedCounterArrayW(ct.c_void_p(456), *args)


@pytest.fixture
def counters(rig, host, monkeypatch):
    counters = Counters()
    host("Windows")
    hardware.platform.machine = lambda: "AMD64"
    monkeypatch.setattr(telemetry, "sample", read_counters)
    monkeypatch.setattr(telemetry, "_kernel", lambda: counters.kernel)
    monkeypatch.setattr(telemetry, "_pagefile", lambda: 1 << 30)
    for gpu in ("_windows_gpu", "_benchmark_gpu"):
        monkeypatch.setattr(telemetry, gpu, telemetry._WindowsGpu(), raising=False)
    monkeypatch.setattr(ct, "WinDLL", lambda name, winmode: counters, raising=False)
    # Not the 0.4 s and 30 s limits: a stalled test host must not lose a reading.
    monkeypatch.setattr(telemetry, "monotonic", lambda: 0)
    monkeypatch.setattr(telemetry, "_bounded", lambda lock, read, deadline: read() or True)
    monkeypatch.setattr(service, "_inventory", list)
    monkeypatch.setattr(benchmark, "_POLL", 3600)  # Only the samples taken here.
    return counters


async def record(rig, counters, monkeypatch, look):
    """One context trial whose page looks before the first sample and in the middle of each later interval."""
    bench = rig.service.benchmark
    machine = bench._machine
    begin = asyncio.Event()

    async def held():
        await begin.wait()
        return await machine()

    async def measure(*args, **kwargs):
        result = await rig.measure(*args, **kwargs)
        counters.advance(50)
        kwargs["progress"](workload.STREAMING)
        for first, second in ((100, 30), (100, 0), (40, 80)):
            counters.advance(first)
            await look()
            counters.advance(second)
            await bench._monitor.sample()
        return result

    monkeypatch.setattr(bench, "_machine", held)
    monkeypatch.setattr(workload, "measure", measure)
    await rig.service.change("benchmark", settings={"objective": "context", "extended": False}, confirm=True)
    await look()
    assert bench.busy and not bench._monitor.last
    begin.set()
    await asyncio.wait_for(bench._task, 60)
    data = bench.snapshot()
    assert data["state"] == "complete", data["message"]
    keys = [key.format(device) for device in ("cpu", "gpu")
            for key in ("context_{}_avg_percent", "context_{}_samples", "peak_{}_percent")]
    return [data["results"][0]["metrics"][key] for key in keys]


@pytest.mark.parametrize("tabs", [0, 1, 2])
async def test_watched_run_records_the_same_load(rig, counters, monkeypatch, tabs):
    await rig.ready()
    seen = []

    async def look():
        for tab in range(tabs):
            live = (await rig.service.snapshot())["telemetry"]
            if not tab:
                seen.append((live["cpu_percent"], live["gpu_percent"]))

    await look()
    counters.advance(90)
    # The first interval, 60%, still includes loading: it counts for the peak only.
    assert await record(rig, counters, monkeypatch, look) == [55, 2, 60] * 2
    counters.advance(10)
    await look()
    # The page always gets the load since its own last reading, also before the first sample and after the run.
    assert seen == ([(None, None), (90, 90), (75, 75), (65, 65), (20, 20), (45, 45)] if tabs else [])


async def test_load_between_runs_belongs_to_neither(rig, counters, monkeypatch):
    async def look():
        pass

    await rig.ready()
    first = await record(rig, counters, monkeypatch, look)
    counters.advance(100)
    assert await record(rig, counters, monkeypatch, look) == first
