"""Dashboard server's current RSS, independent of host and worker memory."""

import ctypes as ct
import os
import subprocess

import pytest

from qwen_proxy.local import hardware, telemetry
from qwen_proxy.local.service import LocalService
from test_local_telemetry import Windows, host  # noqa: F401


async def test_mac_dashboard_separates_host_and_server_without_worker(host, monkeypatch):
    outputs = {"sysctl": f"hw.memsize: {64 << 30}",
               "vm_stat": "page size of 16384 bytes\nPages free: 2621440.\nPages inactive: 331776.",
               "ps": "  98816\n"}
    host("Darwin", outputs=outputs)
    monkeypatch.setattr(hardware, "detect", lambda: {"platform": "Darwin", "ram_gb": 64})
    run = subprocess.run
    calls = []

    def record(command, **options):
        if command[0] == "/bin/ps":
            calls.append(command)
        return run(command, **options)

    monkeypatch.setattr(subprocess, "run", record)
    service = LocalService()
    try:
        row = (await service.snapshot())["telemetry"]
        assert calls == [("/bin/ps", "-o", "rss=", "-p", str(os.getpid()))]
        assert row["ram_used_gb"] == 18.94 and row["ram_available_gb"] == 45.06
        assert row["neura_rss_mb"] == 96.5 and not any("pid" in key for key in row)
        outputs["ps"] = "65536"
        assert (await service.snapshot())["telemetry"]["neura_rss_mb"] == 64
    finally:
        await service.close()


@pytest.mark.parametrize("ps", [None, "", "0", "-1", "4096\n512", "SECRET", "9" * 30])
def test_mac_failed_or_invalid_ps_preserves_host_memory(host, ps):
    host("Darwin", outputs={"ps": ps, "sysctl": f"hw.memsize: {8 << 30}",
                            "vm_stat": "page size of 4096 bytes\nPages free: 262144.\nPages inactive: 0."})
    row = telemetry.sample()
    assert row["neura_rss_mb"] is None and row["ram_used_gb"] == 7


def test_linux_current_self_rss_not_peak_or_virtual(host):
    files = {"/proc/self/status": "VmSize:\t999999 kB\nVmHWM:\t131072 kB\nVmRSS:\t   65792 kB\n"}
    host("Linux", files=files)
    assert telemetry.sample()["neura_rss_mb"] == 64.25
    files["/proc/self/status"] = "VmHWM:\t131072 kB\nVmRSS:\t   65792 MB\n"
    assert telemetry.sample()["neura_rss_mb"] is None


def test_windows_current_working_set_not_peak(host, monkeypatch):
    class Kernel(Windows):
        success = True

        def GetCurrentProcess(self):
            return -1

        def K32GetProcessMemoryInfo(self, process, output, size):
            assert process.value == ct.c_void_p(-1).value
            assert size == 8 + 8 * ct.sizeof(ct.c_size_t)
            # Write the OS layout independently of the sampler's field names.
            sizes = (ct.c_size_t * 8).from_buffer(output._obj, 8)
            sizes[0], sizes[1] = 512 << 20, 97 << 20
            return self.success

    host("Windows")
    kernel = Kernel()
    monkeypatch.setattr(telemetry, "_kernel", lambda: kernel)
    monkeypatch.setattr(telemetry, "_pagefile", lambda: None)
    assert telemetry.sample()["neura_rss_mb"] == 97
    kernel.success = False
    row = telemetry.sample()
    assert row["neura_rss_mb"] is None and row["ram_used_gb"] == 24
