"""No installations, network calls, hardware probes or server processes."""

import json
import subprocess
from dataclasses import FrozenInstanceError, asdict
from types import SimpleNamespace

import pytest

from qwen_proxy.local import config, hardware, results
from qwen_proxy.local.config import Config, presets
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import Settings, config_dir, set_settings


def test_defaults_and_roundtrip():
    path = config_dir() / "local_inference.json"
    initial = Config.load()
    assert initial == Config() and initial.mode == "off"
    assert not initial.autostart and not initial.auto_update and not path.exists()
    with pytest.raises(FrozenInstanceError):
        initial.mode = "managed"
    with pytest.raises(ProviderError):
        initial.resolve("llama")
    changed = initial.updated({"mode": "managed", "engine": "llama", "autostart": True, "auto_update": True,
                               "concurrency": 2, "gpu_layers": 0, "vision": True, "temperature": 0, "top_p": 1})
    assert initial.mode == "off" and changed.model_id == "local/muse-glimmer-1.5-30b"
    changed.save()
    assert json.loads(path.read_text(encoding="utf-8")) == asdict(changed)
    assert Config.load() == changed
    changed.updated({"mode": "off"}).save()
    assert Config.load().mode == "off"


@pytest.mark.parametrize("raw", [
    b"\xff", b"{", b"[]", b"true", b"null", b'{"mode":"managed","autostart":1}',
    b'{"mode":"managed","autostart":true,"unknown":"SECRET"}',
    b'{"mode":"managed","autostart":true,"temperature":NaN}',
    b'{"mode":"external","model":"id","url":"http://SECRET@localhost"}',
    b'{"mode":"managed","model":"../SECRET"}', b"[" * 1200 + b"]" * 1200,
])
def test_bad_file_disables_inference_without_overwriting_it(raw, caplog):
    path = config_dir() / "local_inference.json"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    assert Config.load() == Config()
    assert path.read_bytes() == raw and "SECRET" not in caplog.text


@pytest.mark.parametrize("accelerator", ["auto", "cuda", "vulkan", "rocm", "metal", "cpu"])
def test_timeout_defaults_and_accelerator_roundtrip(accelerator):
    conf = Config.load()
    assert conf.accelerator == "auto" and not conf.memory_override and conf.tools and not conf.structured
    assert (conf.download_timeout, conf.install_timeout, conf.startup_timeout,
            conf.load_timeout, conf.upgrade_timeout, conf.timeout) == (21600, 1800, 120, 900, 1800, 14400)
    updated = conf.updated({"accelerator": accelerator, "memory_override": True, "startup_timeout": 30,
                            "tools": False, "structured": True,
                            "install_timeout": 120, "download_timeout": 900, "load_timeout": 200,
                            "upgrade_timeout": 600, "timeout": 5})
    updated.save()
    assert Config.load() == updated


def test_save_errors_are_safe_and_keep_previous_file(monkeypatch):
    Config().save()

    def fail(path, text):
        raise PermissionError("SECRET")

    monkeypatch.setattr(config, "_write_atomic", fail)
    with pytest.raises(ProviderError) as error:
        Config(mode="managed").save()
    assert error.value.http_status == 503 and "SECRET" not in str(error.value)
    with pytest.raises(ProviderError):
        Config(mode="managed", autostart="false").save()
    assert Config.load() == Config()


@pytest.mark.parametrize("changes", [
    None, [], {"SECRET": 0}, {"__dict__": 1}, {"mode": "SECRET"}, {"engine": "gpu"}, {"preset": []},
    {"preset": "SECRET"}, {"auto_update": "false"}, {"autostart": 1}, {"vision": 0}, {"vision": None},
    {"temperature": True}, {"temperature": -0.01}, {"temperature": 2.001}, {"temperature": float("nan")},
    {"top_p": float("inf")}, {"top_p": 0}, {"top_p": 1.01}, {"top_p": "1"}, {"max_tokens": 8193},
    {"mode": "external"}, {"mode": "managed", "preset": "custom"}, {"alias": ""}, {"alias": "My Model"},
    {"alias": "../x"}, {"alias": "a" * 65}, {"alias": "qwen@project"}, {"alias": "-bad"}, {"alias": "bad-"},
    {"preset": "custom", "alias": "qwen4-35b-a3b"}, {"model": 123}, {"model": "https://SECRET"},
    {"model": "a\nSECRET"}, {"quant": "--SECRET"}, {"quant": "Q4/SECRET"}, {"quant": "Q4:SECRET"},
    {"quant": "Q4_K_M --other"}, {"quant": "Q" * 33}, {"quant": []}, {"alias": []},
    {"memory_override": 1}, {"memory_override": "true"}, {"accelerator": "SECRET"}, {"accelerator": []},
    {"tools": 1}, {"tools": "false"}, {"structured": 0}, {"structured": "true"},
])
def test_strict_settings(changes):
    with pytest.raises(ProviderError) as error:
        Config().updated(changes)
    assert error.value.http_status == 400 and "SECRET" not in str(error.value)


@pytest.mark.parametrize("key,low,high", [
    ("context", 512, 16777216), ("max_tokens", 1, 1048576), ("timeout", 1, 604800),
    ("concurrency", 1, 16), ("gpu_layers", -1, 999), ("download_timeout", 60, 86400),
    ("install_timeout", 60, 14400), ("startup_timeout", 5, 1800), ("load_timeout", 30, 21600),
    ("upgrade_timeout", 30, 21600),
])
def test_integer_ranges(key, low, high):
    conf = Config(context=16777216, max_tokens=1)
    for value in (low, high):
        assert getattr(conf.updated({key: value}), key) == value
    for value in (low - 1, high + 1, float(low), str(high), None, True):
        with pytest.raises(ProviderError):
            conf.updated({key: value})


@pytest.mark.parametrize("url", [
    "http://localhost:1234", "HTTP://127.0.0.1:01234/v1/", "https://[::1]/v1/chat/completions",
])
def test_external_roundtrip_and_custom_alias(url):
    conf = Config().updated({"mode": "external", "url": url, "model": "owner/model:latest",
                             "preset": "custom", "alias": "my-model-2"})
    conf.save()
    saved = Config.load()
    assert saved == conf and saved.model_id == "local/my-model-2"
    assert hardware.choose(saved, {}) == "external"
    assert saved.resolve("external") == "owner/model:latest"


@pytest.mark.parametrize("url", [
    None, "", "https://example.org", "http://0.0.0.0", "http://127.0.0.2", "http://localhost:0",
    "http://SECRET@localhost", "http://localhost/?key=SECRET", "http://localhost/v1#SECRET",
    "http://localhost:8090", "https://[::1]:08090/v1", "http://127.0.0.1:8090/v1/chat/completions",
])
def test_invalid_or_recursive_address(url):
    set_settings(Settings(port=8090))
    with pytest.raises(ProviderError) as error:
        Config().updated({"mode": "external", "url": url, "model": "local"})
    assert "SECRET" not in str(error.value)


@pytest.mark.parametrize("url,port", [("http://localhost", 80), ("https://[::1]/v1", 443), ("http://127.0.0.1:9000", 9000)])
def test_changed_proxy_port_disables_saved_recursion(url, port):
    conf = Config(mode="external", model="id", url=url)
    conf.save()
    set_settings(Settings(port=port))
    assert Config.load() == Config()
    with pytest.raises(ProviderError):
        conf.resolve("external")


@pytest.mark.parametrize("repo", [
    "model", "--flag/model", "owner/-flag", "a/b:Q4", "file:///x", "owner/repo.git", "owner/.git",
    "a\\b", "owner/.", "../owner/model", "a/b/c", "a/b#main", "a.b./m", "a/b..c", "a/b--flag", "a/b;SECRET",
    "a/b --SECRET", "a/b\x00", "C:/model", "/root/model", "a/" + "b" * 97,
])
def test_managed_is_only_an_owner_and_repo(repo):
    with pytest.raises(ProviderError) as error:
        Config().updated({"mode": "managed", "model": repo})
    assert "SECRET" not in str(error.value)


def test_custom_and_override():
    conf = Config().updated({"mode": "managed", "preset": "custom", "model": "my-Org/Small_1.5-GGUF"})
    assert conf.llama_quant == "Q4_K_M" and conf.model_id == "local/custom"
    assert conf.resolve("llama") == "my-Org/Small_1.5-GGUF"
    assert conf.updated({"quant": "Q8_0"}).llama_quant == "Q8_0"
    with pytest.raises(ProviderError):
        conf.resolve("mlx")
    override = conf.updated({"preset": "qwen4-35b-uncensored", "model": "example/my-mlx", "engine": "mlx"})
    assert override.resolve("mlx") == "example/my-mlx"
    with pytest.raises(ProviderError):
        override.updated({"model": ""})


def test_custom_does_not_select_a_draft_from_a_known_repository():
    repo = "unsloth/Muse-Glimmer-1.5-30B-GGUF"
    conf = Config(mode="managed", preset="custom", model=repo)
    with pytest.raises(ProviderError, match="quantization"):
        conf.updated({})
    explicit = conf.updated({"quant": "UD-Q4_K_XL"})
    assert explicit.resolve("llama") == repo and explicit.memory_gb("llama") == 24
    with pytest.raises(ProviderError):
        explicit.updated({"engine": "mlx"})
    with pytest.raises(ProviderError):
        Config(mode="managed", model="Qwen/Qwen4-35B-A3B").resolve("llama")


def test_catalog_resolves_exact_variants_without_mutating_defaults():
    rows = presets()
    assert [(row["name"], row["quant"], row["size_gb"]) for row in rows] == [
        ("Muse Glimmer 1.5 30B", "UD-Q4_K_XL", 15.69), ("Qwen4 35B-A3B", "UD-Q4_K_M", 35.18),
        ("Qwen4 35B Uncensored", "AD-Q4_K_M", 38.58), ("NemoChonk Nano 95B", "UD-Q4_K_XL", 53.38),
        ("Custom", "Q4_K_M", None),
    ]
    assert rows[0]["vision"] and "Meta" in rows[0]["description"]
    assert rows[0]["projector_gb"] == round(3852786720 / 10**9, 2)
    assert rows[2]["vision"] and rows[2]["models"] == {"llama": "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF"}
    assert not rows[-1]["models"]
    for row in rows[:-1]:
        conf = Config().updated({"mode": "managed", "preset": row["id"]})
        assert conf.model_id == "local/" + row["id"]
        assert conf.llama_quant == row["quant"] and conf.llama_quant in row["quants"]
        assert row["memory_gb"].keys() == row["models"].keys()
        for engine, repo in row["models"].items():
            assert conf.resolve(engine) == repo
        for quant in row["quants"]:
            assert conf.updated({"quant": quant}).llama_quant == quant
        with pytest.raises(ProviderError):
            conf.updated({"quant": "Q4_K_M"})
    rows[0]["models"].clear()
    assert Config(mode="managed").resolve("llama") == "unsloth/Muse-Glimmer-1.5-30B-GGUF"


@pytest.fixture
def probes(monkeypatch):
    def fake(system, arch, *, ram=64, smi="", cpu="", gpu=None, devices=None, model="", cores=None, memory=None):
        monkeypatch.setenv("ProgramFiles", "program-root")
        monkeypatch.setenv("ProgramData", "data-root")
        monkeypatch.setattr(hardware, "platform", SimpleNamespace(system=lambda: system, machine=lambda: arch,
                            release=lambda: "6.11", version=lambda: "10.0.26000", mac_ver=lambda: ("27.3",)))
        monkeypatch.setattr(hardware.shutil, "disk_usage", lambda path: SimpleNamespace(free=500 << 30))
        if system == "Linux":
            files = {"/proc/meminfo": f"MemTotal: {ram << 20} kB\nMemAvailable: {(ram-4) << 20} kB",
                     "/proc/cpuinfo": f"model name : {cpu or 'Linux CPU'}\n"}
            files["/sys/class/dmi/id/product_name"] = model
            if cores:
                files["/proc/cpuinfo"] = "".join(
                    f"processor : {i}\nmodel name : {cpu}\nphysical id : 0\ncore id : {i % cores[0]}\n\n"
                    for i in range(cores[1]))
            monkeypatch.setattr(hardware, "_read", lambda path: files.get(path, ""))

        def run(command, **options):
            assert options["timeout"] <= 5 and options["stdin"] == subprocess.DEVNULL and not options.get("shell")
            if command[0].endswith(("nvidia-smi", "nvidia-smi.exe")):
                assert "memory.free" in command[1]
                if system == "Windows" and hardware.os.name == "nt":
                    assert options["env"]["ProgramFiles"] == "program-root"
                    assert options["env"]["ProgramData"] == "data-root"
                result = smi
            elif command[0] == hardware.sys.executable:
                assert command[1:4] == ("-I", "-S", "-B")
                assert command[4].endswith("hardware.py") and "PYTHONPATH" not in options["env"]
                if system == "Windows":
                    assert command[5] not in ("metal", "rocm")
                result = json.dumps((devices or {}).get(command[5], []))
            elif command[0].endswith("powershell.exe"):
                assert "-NoProfile" in command and command[-1].count("Win32_PhysicalMemory") == 1
                assert "-Property Capacity,ConfiguredClockSpeed,Speed" in command[-1]
                assert "SerialNumber" not in command[-1]
                assert "NumberOfCores" in command[-1] and "NumberOfLogicalProcessors" in command[-1]
                result = json.dumps({"ram": ram << 30, "free": (ram-4) << 30, "cpu": cpu, "gpu": gpu,
                                     "model": model, "memory": memory, "physical": cores[0] if cores else None,
                                     "logical": cores[1] if cores else None, "hostname": "SECRET"})
            elif command[0] == "/usr/bin/vm_stat":
                result = "page size of 16384 bytes\nPages free: 3276800.\nPages inactive: 655360."
            else:
                assert command[0] == "/usr/sbin/sysctl"
                values = {"hw.memsize": str(ram << 30), "machdep.cpu.brand_string": cpu,
                          "hw.model": model, "hw.physicalcpu": str(cores[0]) if cores else "",
                          "hw.logicalcpu": str(cores[1]) if cores else ""}
                result = "\n".join(f"{key}: {values[key]}" for key in command[1:])
            return SimpleNamespace(stdout=result.encode())

        monkeypatch.setattr(hardware.subprocess, "run", run)
        return hardware.detect()

    return fake


def test_m5_pro_prefers_mlx_or_metal_for_gguf(probes):
    hw = probes("Darwin", "arm64", cpu="Apple M5 Pro", devices={"metal": [{"vendor": "apple", "unified": True}]})
    assert hw["metal_available"] and hw["gpu_vendor"] == "apple" and hw["os_version"] == "27.3"
    assert hw["ram_available_gb"] == 60 and hw["disk_free_gb"] == 500
    assert hw["gpu"] == "Apple M5 Pro" and hw["unified"] and hw["ram_gb"] == 64 and hw["vram_gb"] is None
    assert hw["recommended"] == "mlx" and "shares" in hw["caution"]
    conf = Config(mode="managed")
    assert hardware.choose(conf, hw) == "mlx"
    assert hardware.choose(conf.updated({"preset": "qwen4-35b-uncensored"}), hw) == "llama"
    assert hardware.choose(conf.updated({"model": "org/other-GGUF", "memory_override": True}), hw) == "llama"
    assert hardware.choose(conf.updated({"gpu_layers": 0}), hw) == "llama"
    assert hardware.choose(conf.updated({"quant": "UD-IQ4_XS"}), hw) == "llama"
    with pytest.raises(ProviderError):
        hardware.choose(conf.updated({"engine": "vllm"}), hw)


def test_flow_z13_installed_memory_not_adapter_ram(probes):
    cpu = "AMD RYZEN AI MAX+ 395 w/ Radeon 8060S"
    hw = probes("Windows", "AMD64", ram=128, cpu=cpu, cores=(16, 32), model="ROG Flow Z13 GZ302EA",
                memory=[{"configured": 8000, "speed": 8533}, {"configured": 8000.0, "speed": 8000}],
                gpu=["Microsoft Basic Display Adapter", "AMD Radeon(TM) 8060S Graphics"],
                devices={"vulkan": [{"vendor": "amd", "name": "AMD Radeon(TM) 8060S Graphics", "total": 96 << 30}]})
    assert hw["cpu"] == cpu and (hw["physical_cores"], hw["logical_cores"]) == (16, 32)
    assert hw["memory_speed_mts"] == 8000 and type(hw["memory_speed_mts"]) is int
    assert hw["gpu_vendor"] == "amd" and hw["recommended_accelerator"] == "vulkan" and not hw["rocm_available"]
    assert hw["ram_available_gb"] == 124 and hw["vram_available_gb"] is None
    assert hw["platform"] == "Windows" and hw["arch"] == "x86_64"
    assert hw["unified"] and hw["ram_gb"] == 128 and hw["vram_gb"] is None
    assert "8060S" in hw["gpu"] and "shares" in hw["caution"]
    assert hw["recommended"] == "llama" and hw["available"] == ["llama"]
    conf = Config(mode="managed", preset="nemochonk-nano-95b")
    assert hardware.choose(conf, hw) == "llama"
    with pytest.raises(ProviderError):
        hardware.choose(conf, dict(hw, ram_gb=32, vram_gb=32))


@pytest.mark.parametrize("memory,expected", [
    ([{"configured": 0, "speed": 6400}, {"speed": 6400}], 6400),
    ([{"configured": 8000}, {"configured": None, "speed": 8000}], 8000),
    ([{"configured": 4000, "speed": 8000}], 4000),
    ([{"configured": 6400, "speed": 8000}, {"configured": 8000, "speed": 8000}], None),
    ([{"configured": 8000}, {"speed": 0}], None),
    ([{"configured": 8000}, None], None),
    ([{"configured": False, "speed": 8000}], None),
    ([{"configured": 8000.5}], None), ([{"configured": -1}], None), ([{"configured": 1}], None),
    ([{"configured": 65535, "speed": 8000}], None), ([{"speed": 2**32 - 1}], None),
    ([{"configured": "8000"}], None), ([{"speed": "SECRET"}], None), ([], None), (None, None),
])
def test_windows_reported_memory_speed(probes, memory, expected):
    hw = probes("Windows", "AMD64", ram=128, cpu="AMD Ryzen AI MAX+ 395", memory=memory)
    assert hw["memory_speed_mts"] == expected and hw["ram_gb"] == 128
    assert "memory" not in hw and "SECRET" not in json.dumps(hw)


def test_optimization_requires_same_reported_memory_speed(probes):
    hw = probes("Windows", "AMD64", memory=[{"configured": 8000}])
    conf = Config(mode="managed", engine="llama", accelerator="vulkan", context=4096)
    worker = SimpleNamespace(version="b13810", revision="a" * 40)
    current = results.identity(conf, hw, "llama", worker)
    metrics = dict(retained=True, verified_context=3968, context_prompt_tokens=3968)
    run = dict(model_index=1, target_context=4096, find_fit=False, baseline=True, run_id="abc", reason="")
    row = results.record(current, conf, "vulkan", conf, "optimize", True, metrics, True, optimization=run)
    assert results.candidate(row, conf, "vulkan", current) == conf
    for speed in (7500, None):
        other = results.identity(conf, dict(hw, memory_speed_mts=speed), "llama", worker)
        assert results.candidate(row, conf, "vulkan", other) is None


@pytest.mark.parametrize("system,arch", [("Windows", "AMD64"), ("Linux", "x86_64"), ("Darwin", "arm64")])
def test_unknown_speed_preserves_hardware_identity(probes, system, arch):
    hw = probes(system, arch)
    assert hw["memory_speed_mts"] is None
    legacy = {key: value for key, value in hw.items() if key != "memory_speed_mts"}
    assert results.hardware_key(hw) == results.hardware_key(legacy)


def test_amd_unified_cpu_name_is_not_runtime_evidence(probes):
    hw = probes("Windows", "AMD64", ram=128, cpu="AMD Ryzen AI MAX+ 395")
    assert hw["unified"] and hw["ram_gb"] == 128 and not hw["vulkan_available"]
    assert hw["recommended_accelerator"] == "cpu"


def test_amd_unified_when_only_graphics_name_available(probes):
    hw = probes("Windows", "AMD64", ram=128, gpu=["AMD Radeon(TM) 8060S Graphics"])
    assert hw["unified"] and hw["ram_gb"] == 128 and hw["vram_gb"] is None


def test_rtx_4070_ti_partial_offload_and_cpu_mode(probes):
    gpu = {"name": "NVIDIA GeForce RTX 4070 Ti", "vendor": "nvidia", "compute_capability": 8.9}
    hw = probes("Windows", "x86_64", ram=32, gpu=["Intel Graphics"], smi="NVIDIA GeForce RTX 4070 Ti, 12282, 10240",
                devices={"cuda": [gpu], "vulkan": [gpu]})
    assert hw["vram_available_gb"] == 10 and hw["cuda_available"] and hw["vulkan_available"]
    assert hw["gpu_devices"][0]["runtimes"] == ["cuda", "vulkan"] and hw["recommended_accelerator"] == "cuda"
    assert hw["gpu"] == "NVIDIA GeForce RTX 4070 Ti" and hw["vram_gb"] == 12 and not hw["unified"]
    assert hw["recommended"] == "llama" and "VRAM" in hw["caution"]
    conf = Config(mode="managed", preset="qwen4-35b-a3b")
    assert hardware.choose(conf, hw) == "llama"
    with pytest.raises(ProviderError):
        hardware.choose(conf.updated({"gpu_layers": 0}), hw)
    assert hardware.choose(conf.updated({"gpu_layers": 0, "memory_override": True}), hw) == "llama"


@pytest.mark.parametrize("smi,cap,available,recommended", [
    ("", None, ["llama"], "llama"), ("invalid", None, ["llama"], "llama"),
    ("Tesla P100, 16384, 15000", 6.0, ["llama"], "llama"),
    ("NVIDIA H100, 81920, 80000", None, ["llama"], "llama"),
    ("NVIDIA RTX 4090, 24576, 22000", 8.9, ["llama", "vllm"], "llama"),
    ("NVIDIA H100, 81920, 80000\nNVIDIA H100, 81920, 80000", 9.0, ["llama", "vllm"], "vllm"),
])
def test_linux_single_device_choice_by_repository_and_capacity(probes, smi, cap, available, recommended):
    devices = [{"name": line.split(",")[0], "vendor": "nvidia", "compute_capability": cap} for line in smi.splitlines()]
    hw = probes("Linux", "x86_64", smi=smi, devices={"cuda": devices if cap else []})
    assert hw["cuda_available"] == bool(cap)
    assert hw["cpu"] == "Linux CPU" and hw["ram_available_gb"] == 60
    assert hw["available"] == available and hw["recommended"] == recommended
    assert hw["ram_gb"] == 64
    conf = Config(mode="managed")
    assert hardware.choose(conf, hw) == recommended
    assert hardware.choose(conf.updated({"preset": "qwen4-35b-a3b"}), hw) == "llama"
    assert hardware.choose(conf.updated({"preset": "qwen4-35b-uncensored"}), hw) == "llama"
    if recommended == "vllm":
        assert hw["vram_gb"] == 80 and len(hw["gpu_devices"]) == 2
        assert conf.resolve(recommended) == "meta-models/Muse-Glimmer-1.5-30B"


@pytest.mark.parametrize("system,arch", [("Darwin", "x86_64"), ("Windows", "arm64"), ("Linux", "i686"), ("Other", "x86_64")])
def test_unsupported_platform_only_external(probes, system, arch):
    hw = probes(system, arch)
    assert not hw["available"] and hw["recommended"] is None
    with pytest.raises(ProviderError):
        hardware.choose(Config(mode="managed"), hw)
    assert hardware.choose(Config(mode="external", model="id"), hw) == "external"


@pytest.mark.parametrize("exception", [OSError("SECRET"), subprocess.TimeoutExpired("SECRET", 4)])
def test_failed_probes_return_unknown_without_leaking_output(monkeypatch, exception):
    def fail(*args, **kwargs):
        raise exception

    monkeypatch.setattr(hardware.platform, "system", lambda: "Windows")
    monkeypatch.setattr(hardware.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(hardware.subprocess, "run", fail)
    hw = hardware.detect()
    assert hw["ram_gb"] is None and hw["vram_gb"] is None and hw["gpu"] is None
    assert "SECRET" not in json.dumps(hw)
    assert hw["available"] == ["llama"]


@pytest.mark.parametrize("system,gpu,runtimes,expected", [
    ("Windows", "Intel Arc A770", ["vulkan"], "vulkan"),
    ("Windows", "AMD Radeon RX 7900", [], "cpu"),
    ("Windows", "NVIDIA GeForce RTX 4070 Ti", ["vulkan"], "vulkan"),
    ("Linux", "AMD Radeon RX 7900", ["rocm", "vulkan"], "rocm"),
    ("Linux", "AMD Radeon RX 7900", ["vulkan"], "vulkan"),
    ("Linux", "", [], "cpu"),
])
def test_runtime_priority(probes, system, gpu, runtimes, expected):
    devices = {runtime: [{"name": gpu, "total": 16 << 30, "free": 14 << 30}] for runtime in runtimes}
    hw = probes(system, "x86_64", gpu=[gpu], devices=devices)
    assert hw["recommended_accelerator"] == expected and not hw["metal_available"]
    assert hw["rocm_available"] == ("rocm" in runtimes)
    assert hw["vulkan_available"] == ("vulkan" in runtimes)
    if runtimes:
        assert hw["vram_gb"] == 16 and hw["vram_available_gb"] == 14
    assert hw["available"] == ["llama"] and not hw["installed_engines"]
    assert hw["engine_status"]["llama"] == "not_installed"


def test_failed_metal_init_does_not_advertise_mlx(probes):
    hw = probes("Darwin", "arm64", cpu="Apple M5 Pro")
    assert not hw["metal_available"] and hw["available"] == ["llama"]
    assert hw["recommended_accelerator"] == "cpu" and hw["unified"]


def test_installed_engine_state_is_not_an_inference_check(probes, monkeypatch):
    folder = config_dir() / "local-inference"
    (folder / "llama").mkdir(parents=True)
    (folder / "llama" / "current").write_text("a", encoding="ascii")
    hw = probes("Windows", "AMD64")
    assert hw["engine_status"]["llama"] == "incomplete" and not hw["installed_engines"]
    versions = {"llama": "b13200", "mlx": "0.8.6", "vllm": "0.35.0"}

    def installed(root):
        assert root == folder
        return versions

    monkeypatch.setattr(hardware.install, "installed_versions", installed)
    hw = probes("Darwin", "arm64", devices={"metal": [{"vendor": "apple", "unified": True}]})
    assert hw["installed_engines"] == versions
    assert hw["engine_status"] == {"llama": "outdated", "mlx": "installed", "vllm": "incompatible"}
    assert "verified" not in hw


@pytest.mark.parametrize("runtime", ["cuda", "rocm"])
def test_driver_with_no_devices_is_not_a_runtime(monkeypatch, runtime):
    def count(address):
        address._obj.value = 0
        return 0

    api = SimpleNamespace(cuInit=lambda flags: 0, cuDeviceGetCount=count, hipInit=lambda flags: 0,
                          hipGetDeviceCount=count, cuDeviceGetName=None, hipDeviceGetName=None,
                          cuDeviceTotalMem_v2=None, hipDeviceTotalMem=None)
    monkeypatch.setattr(hardware, "_library", lambda name: api)
    assert hardware._compute(runtime) == []


@pytest.mark.parametrize("modern", [False, True])
def test_vulkan_physical_device_not_software(monkeypatch, modern):
    class Vulkan:
        closed = False

        def vkEnumerateInstanceVersion(self, version):
            version._obj.value = (1 << 22) | (int(modern) << 12)
            return 0

        def vkCreateInstance(self, info, allocator, output):
            output._obj.value = 1
            return 0

        def vkEnumeratePhysicalDevices(self, instance, count, devices):
            count._obj.value = 2
            if devices is not None:
                devices[0], devices[1] = 11, 12
            return 0

        def vkGetPhysicalDeviceProperties(self, handle, output):
            output._obj.kind = 4 if handle.value == 11 else 1
            output._obj.name = b"AMD Radeon 8060S"
            output._obj.vendor = 0x1002
            output._obj.api = (1 << 22) | (int(modern) << 12)
            if modern:
                output._obj.driver = (25 << 22) | (2 << 12)

        def vkGetPhysicalDeviceMemoryProperties(self, handle, output):
            assert handle.value == 12
            output._obj.heap_count = 2
            heap = output._obj.heaps[0]
            heap.size, heap.flags = 48 << 30, 1
            output._obj.heaps[1].size = 80 << 30

        def vkEnumerateDeviceExtensionProperties(self, handle, layer, count, extensions):
            assert modern and handle.value == 12
            count._obj.value = 1
            if extensions is not None:
                extensions[0].name = b"VK_EXT_memory_budget"
            return 0

        def vkGetPhysicalDeviceMemoryProperties2(self, handle, output):
            assert output._obj.type == 1000059006
            budget = output._obj.next.contents
            assert budget.type == 1000237000
            budget.budgets[0], budget.budgets[1] = 42 << 30, 70 << 30

        def vkGetPhysicalDeviceProperties2(self, handle, output):
            assert output._obj.type == 1000059001
            maintenance = output._obj.next.contents
            assert maintenance.type == 1000168000
            maintenance.maximum = 24 << 30

        def vkDestroyInstance(self, instance, allocator):
            self.closed = True

    api = Vulkan()
    monkeypatch.setattr(hardware, "_library", lambda name: api)
    expected = {"name": "AMD Radeon 8060S", "vendor": "amd", "unified": True, "total": 48 << 30}
    if modern:
        expected.update(budget=42 << 30, max_allocation=24 << 30, driver_version="25.2.0")
    assert hardware._vulkan() == [expected]
    assert api.closed


def test_workstation_identity_and_driver_not_cuda_api_version(probes):
    card = "NVIDIA GeForce RTX 4070 Ti"
    hw = probes("Windows", "AMD64", cpu="AMD Ryzen 9 9950X3D2 16-Core Processor", cores=(16, 32),
                model="System Product Name", smi=f"{card}, 12282, 10240, 580.88",
                devices={"cuda": [{"name": card, "vendor": "nvidia", "compute_capability": 8.9}]})
    assert (hw["physical_cores"], hw["logical_cores"]) == (16, 32)
    assert hw["driver_version"] == "580.88" and hw["vram_gb"] == 12 and hw["vram_available_gb"] == 10
    assert hw["device_name"] is None and "SECRET" not in json.dumps(hw)
    assert hw["max_allocation_gb"] is hw["metal_working_set_gb"] is None


@pytest.mark.parametrize("system", ["Windows", "Linux"])
def test_flow_budget_and_allocation_are_not_dedicated_memory_or_firmware(probes, system):
    gpu = {"vendor": "amd", "name": "AMD Radeon(TM) 8060S Graphics", "unified": True}
    devices = {"vulkan": [dict(gpu, total=96 << 30, budget=78 << 30, max_allocation=32 << 30,
                               driver_version="25.2.0")]}
    if system == "Linux":
        devices["vulkan"][0]["name"] += " (RADV STRIX_HALO)"
        devices["rocm"] = [dict(gpu, total=80 << 30, free=75 << 30)]
    hw = probes(system, "x86_64", cpu="AMD Ryzen AI MAX+ 395", cores=(16, 32), ram=128,
                devices=devices, model="ROG Flow Z13 GZ302EA")
    assert hw["device_name"] == "ROG Flow Z13 GZ302EA" and hw["gpu"] == gpu["name"]
    assert (hw["physical_cores"], hw["logical_cores"]) == (16, 32)
    assert hw["vram_gb"] is hw["vram_available_gb"] is hw["firmware_reserved_gb"] is None
    assert hw["ram_gb"] == 128 and hw["unified"] and hw["driver_version"] == "25.2.0"
    assert hw["gpu_budget_gb"] == (75 if system == "Linux" else 78) and hw["max_allocation_gb"] == 32
    assert len(hw["gpu_devices"]) == 1 and hw["vulkan_available"]
    assert hw["rocm_available"] == (system == "Linux")
    limits = hw["gpu_devices"][0]["runtime_limits"]
    assert limits["vulkan"]["gpu_budget_gb"] == 78 and limits["vulkan"]["gpu_addressable_gb"] == 96
    if system == "Linux":
        assert limits["rocm"]["max_allocation_gb"] is None and limits["rocm"]["gpu_budget_gb"] == 75


def test_unified_rocm_only_no_invented_maximum(probes):
    device = {"vendor": "amd", "name": "AMD Radeon Graphics", "total": 48 << 30, "free": 40 << 30}
    hw = probes("Linux", "x86_64", cpu="AMD Ryzen AI MAX+ 395", ram=128, devices={"rocm": [device]})
    assert hw["gpu_budget_gb"] == 40 and hw["gpu_addressable_gb"] == 48
    assert hw["max_allocation_gb"] is hw["driver_version"] is None and hw["unified"]


def test_metal_limits_and_model_not_host_name(probes):
    hw = probes("Darwin", "arm64", cpu="Apple M5 Pro", model="Mac17,6", cores=(18, 18), devices={
        "metal": [{"vendor": "apple", "unified": True, "working_set": 48 << 30, "max_allocation": 32 << 30}]})
    assert hw["physical_cores"] == hw["logical_cores"] == 18 and hw["device_name"] == "Mac17,6"
    assert hw["metal_working_set_gb"] == 48 and hw["max_allocation_gb"] == 32
    assert hw["ram_gb"] == 64 and hw["vram_gb"] is None and hw["driver_version"] is None


def test_absent_or_malformed_optional_readings(probes):
    hw = probes("Windows", "AMD64", model="owner@example.com", cores=(True, -1), devices={
        "vulkan": [{"name": "AMD Radeon", "driver_version": "SECRET", "budget": -1, "max_allocation": 2**64 - 1}]})
    for key in ("physical_cores", "logical_cores", "device_name", "driver_version", "gpu_budget_gb",
                "max_allocation_gb", "metal_working_set_gb", "firmware_reserved_gb"):
        assert hw[key] is None
    assert "SECRET" not in json.dumps(hw)


def test_metal_driver_uses_recommended_set_and_max_buffer(monkeypatch):
    api = SimpleNamespace(MTLCreateSystemDefaultDevice=lambda: 11)
    monkeypatch.setattr(hardware.ct, "CDLL", lambda name: api)
    limits = {"recommendedMaxWorkingSetSize": 48 << 30, "maxBufferLength": 32 << 30}
    monkeypatch.setattr(hardware, "_objc_value", lambda device, selector: limits[selector] if device == 11 else None)
    assert hardware._metal() == [{"vendor": "apple", "unified": True,
                                  "working_set": 48 << 30, "max_allocation": 32 << 30}]


def test_windows_display_driver_and_external_card_on_apu(probes):
    hw = probes("Windows", "AMD64", ram=128, cpu="AMD Ryzen AI MAX+ 395", gpu=[
        {"name": "AMD Radeon(TM) 8060S Graphics", "driver_version": "32.0.21001.9024"},
        {"name": "AMD Radeon RX 7900 XT", "driver_version": "32.0.21001.9025"}])
    assert hw["unified"] and hw["driver_version"] == "32.0.21001.9024"
    assert not hw["gpu_devices"][1]["unified"] and not hw["vulkan_available"]
    assert hw["gpu_budget_gb"] is None and hw["max_allocation_gb"] is None
