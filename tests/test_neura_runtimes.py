"""Synthetic hosts and package layouts; never run the discovered binaries."""

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from qwen_proxy import mlx_managed, settings
from qwen_proxy.local import hardware, install, llama_install, runtimes

_MACH = b"\xcf\xfa\xed\xfe"
_PY = f"python{sys.version_info.major}.{sys.version_info.minor}"


def write(path, data=b"fixture"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def binary(path, magic=_MACH):
    write(path, magic + b"fixture")
    path.chmod(0o755)
    return path


def venv(root, packages=("mlx-0.32.0", "mlx_vlm-0.8.6"), magic=_MACH):
    write(root / "pyvenv.cfg", f"version = {_PY[6:]}.1\n".encode())
    binary(root / "bin/python", magic)
    site = root / "lib" / _PY / "site-packages"
    for spec in packages:
        (site / (spec + ".dist-info")).mkdir(parents=True)
        name = spec.partition("-")[0]
        if name == "mlx":
            write(site / "mlx/core.cpython-312-darwin.so")
        else:
            write(site / name / "__init__.py")
        if name == "mlx_vlm":
            write(site / name / "server.py", b"raise AssertionError('not an import probe')")
    return site


@pytest.fixture
def host(monkeypatch, isolated_home):
    home = isolated_home
    current = home / "SECRET-current"
    brew = home / "opt/homebrew"
    system = SimpleNamespace(platform="darwin", executable=str(current / "bin/python"), prefix=str(current),
                             base_prefix=str(brew), version_info=sys.version_info, maxsize=sys.maxsize)
    for mod in (runtimes, install, llama_install):
        monkeypatch.setattr(mod, "sys", system)
    monkeypatch.setattr(runtimes, "_SYSTEM", (brew,))
    monkeypatch.setattr(install, "platform", SimpleNamespace(machine=lambda: "arm64"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("executed an engine during discovery"))
    # Exercise POSIX owner and mode checks even on a Windows test host.
    monkeypatch.setattr(runtimes, "_uid", lambda: 501)
    modes, links = {}, {}
    real = Path.lstat

    def lstat(path):
        if path in links:
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=501)
        info = real(path)
        uid, mode = modes.get(path, (501, info.st_mode & ~0o022))
        return SimpleNamespace(st_mode=mode, st_uid=uid, st_nlink=info.st_nlink)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "readlink", lambda path: links[path])
    return SimpleNamespace(home=home, brew=brew, current=current, modes=modes, links=links, system=system)


def select(name):
    row, = [item for item in runtimes.discover() if item["name"] == name]
    assert re.fullmatch("[0-9a-f]{32}", row["id"])
    assert set(row) == {"id", "name", "engine", "source", "version", "usable", "reason"}
    assert "SECRET" not in json.dumps(row) and str(Path.home()) not in json.dumps(row)
    return row


def test_assistant_on_m5_pro_is_not_a_managed_install(host, monkeypatch):
    root = mlx_managed._folder()
    write(root / "current", b"a")
    write(root / "a.managed", b"")
    site = venv(root / "a")
    (site / "mlx_metal-0.32.0.dist-info").mkdir()
    venv(root / "b")
    target = binary(host.brew / "bin" / _PY)
    exe = root / "a/bin/python"
    host.links[exe] = target
    monkeypatch.setenv("NEURA_RUNTIME_DIRS", os.pathsep.join(map(str, (root / "a", root / "b"))))
    monkeypatch.setattr(hardware, "platform", SimpleNamespace(system=lambda: "Darwin", machine=lambda: "arm64",
                        release=lambda: "27.3", mac_ver=lambda: ("27.3",)))
    monkeypatch.setattr(hardware, "_host", lambda system: {"cpu": "Apple M5 Pro"})
    monkeypatch.setattr(hardware, "_runtime", lambda runtime: [{"vendor": "apple", "unified": True}])
    monkeypatch.setattr(hardware.shutil, "disk_usage", lambda path: SimpleNamespace(free=1 << 32))
    result = hardware.detect()
    row = select("MLX-VLM")
    assert row in result["runtimes"] and row["source"] == "assistant" and row["usable"]
    assert result["installed_engines"] == {} and result["engine_status"]["mlx"] == "not_installed"
    obj = runtimes.resolve(row["id"], "mlx", "metal")
    assert obj.executable == exe and runtimes.assistant_root(obj) == root
    assert obj.version == "0.8.6" and not obj.previous and not obj._candidate
    obj.commit()
    assert not (root / "lock").exists() and not (settings.config_dir() / "local-inference").exists()
    write(root / "current", b"b")
    assert not runtimes.discover()
    write(root / "b.managed", b"")
    assert select("MLX-VLM")["id"] != row["id"]
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "mlx", "auto")


def test_active_managed_slot_cannot_be_selected_as_external(host, monkeypatch):
    slot = settings.config_dir() / "local-inference/mlx/b"
    venv(slot)
    write(slot.parent / "current", b"b")
    write(slot / ".managed", (install._OWNER + "mlx").encode())
    write(slot / ".version", b"0.8.6")
    write(slot / ".backend", b"metal")
    monkeypatch.setenv("NEURA_RUNTIME_DIRS", str(slot))
    row = select("MLX-VLM")
    assert row["source"] == "managed" and row["version"] == "0.8.6"
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "mlx", "metal")


@pytest.mark.parametrize("folder", [".qwen-proxy/venv", "neura-venv", "qwen-proxy-venv", "mlx-venv", ".venvs/SECRET",
                                    ".local/share/pipx/venvs/mlx-vlm", ".local/share/uv/tools/mlx-vlm"])
def test_venvs_without_path_and_stale_server(host, folder):
    root = host.home / folder
    site = venv(root)
    write(site / "usercustomize.py", b"raise AssertionError('hook')")
    row = select("MLX-VLM")
    assert row["source"] == "venv" and row["usable"]
    assert runtimes.resolve(row["id"], "mlx", "auto").executable == root / "bin/python"
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "mlx", "cuda")
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "llama", "auto")
    (site / "mlx_vlm/server.py").unlink()
    assert not select("MLX-VLM")["usable"]
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "mlx", "auto")


def test_current_core_and_lm_are_not_the_server(host):
    venv(host.current, ("mlx-0.32.0", "mlx_lm-0.29.0"))
    assert {row["name"] for row in runtimes.discover()} == {"MLX core", "MLX-LM"}
    for row in runtimes.discover():
        assert not row["usable"] and row["source"] == "current" and "MLX-VLM" in row["reason"]
        with pytest.raises(install.InstallError):
            runtimes.resolve(row["id"], "mlx", "metal")


@pytest.mark.parametrize("packages", [("mlx_vlm-0.8.6",), ("mlx-0.32.0", "mlx_vlm-0.8.5"),
                                      ("mlx-0.32.0", "mlx_vlm-0.8.6+SECRET")])
def test_missing_core_old_or_unknown_release(host, packages):
    venv(host.current, packages)
    row = select("MLX-VLM")
    assert not row["usable"] and row["reason"]


def test_explicit_local_environment_not_path_or_dotenv(host, monkeypatch):
    root = host.home / "SECRET-special"
    venv(root)
    monkeypatch.setenv("PATH", str(root / "bin"))
    write(Path.cwd() / ".env", f"NEURA_RUNTIME_DIRS={root}".encode())
    assert not runtimes.discover()
    monkeypatch.setenv("NEURA_RUNTIME_DIRS", os.pathsep.join((".", "../", "//network/share", str(root / "bin"))))
    assert list(runtimes._extras()) == [root / "bin"]
    assert select("MLX-VLM")["usable"]


def test_vllm_entrypoint_and_version(host, monkeypatch):
    host.system.platform = "linux"
    monkeypatch.setattr(install.platform, "machine", lambda: "x86_64")
    site = venv(host.current, ("vllm-0.37.0",), b"\x7fELF")
    assert not select("vLLM")["usable"]
    write(site / "vllm/entrypoints/cli/main.py")
    row = select("vLLM")
    assert row["usable"] and row["source"] == "current"
    assert runtimes.resolve(row["id"], "vllm", "cuda").version == "0.37.0"


def test_homebrew_release_and_cli_only(host):
    folder = host.brew / "bin"
    binary(folder / "llama-cli")
    assert not select("llama-cli")["usable"]
    target = binary(host.brew / "Cellar/llama.cpp/13810_1/bin/llama-server")
    host.links[folder / "llama-server"] = Path("../Cellar/llama.cpp/13810_1/bin/llama-server")
    host.links[host.brew / "opt/llama.cpp"] = target.parent.parent
    (host.brew / "opt").mkdir()
    row = select("llama-server")
    assert row["usable"] and row["version"] == "b13810" and row["source"] == "system"
    assert runtimes.resolve(row["id"], "llama", "metal").executable == target
    write(target, _MACH + b"changed executable")
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "llama", "metal")


@pytest.mark.parametrize("kind", ["group", "world", "owner", "directory", "link", "script"])
def test_unsafe_or_replaced_binary_not_executed(host, kind):
    exe = binary(host.brew / "bin/llama-server")
    row = select("llama-server")
    if kind == "link":
        host.links[exe] = binary(host.home / "untrusted/llama-server")
    elif kind == "script":
        write(exe, b"#!/bin/sh")
    elif kind == "directory":
        host.modes[exe.parent] = 501, stat.S_IFDIR | 0o777
    else:
        perms = {"owner": 0o755, "group": 0o775, "world": 0o757}[kind]
        host.modes[exe] = 502 if kind == "owner" else 501, stat.S_IFREG | perms
    assert not any(item["usable"] for item in runtimes.discover())
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "llama", "metal")


def test_homebrew_framework_interpreter_and_shared_parent(host):
    root = host.home / "mlx-venv"
    venv(root)
    framework = host.brew / "Cellar/python@3.12/3.12.4/Frameworks/Python.framework/Versions/3.12/bin"
    binary(framework / "python3.12")
    (host.brew / "opt").mkdir()
    host.links[host.brew / "opt/python@3.12"] = Path("../Cellar/python@3.12/3.12.4")
    exe = root / "bin/python"
    host.links[exe] = Path("python3.12")
    link = "opt/python@3.12/Frameworks/Python.framework/Versions/3.12/bin/python3.12"
    host.links[exe.parent / "python3.12"] = host.brew / link
    row = select("MLX-VLM")
    assert runtimes.resolve(row["id"], "mlx", "metal").executable == exe
    host.modes[host.brew] = 501, stat.S_IFDIR | 0o775
    disabled = select("MLX-VLM")
    assert not disabled["usable"] and "trusted" in disabled["reason"]
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "mlx", "metal")
    binary(host.brew / "bin/llama-server")
    assert not select("llama-server")["usable"]


def test_windows_server_is_reported_without_assuming_acl_safety(host, monkeypatch):
    host.system.platform = "win32"
    monkeypatch.setenv("ProgramFiles", str(host.home / "Program Files"))
    binary(host.home / "Program Files/llama.cpp/llama-server.exe", b"MZ")
    row = select("llama-server")
    assert not row["usable"] and "Connect" in row["reason"]
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "llama", "cpu")


@pytest.mark.parametrize("output, expected", [(b"log\nversion: 13810 (abc)\n", "b13810"), (b"version: 13200", ""),
                                               (b"version: 1.2.3", ""), (b"SECRET", ""), (b"", "")])
def test_unknown_build_requires_approved_bounded_version_check(host, monkeypatch, output, expected):
    exe = binary(host.brew / "bin/llama-server")
    row = select("llama-server")
    assert row["version"] == "" and row["usable"]
    monkeypatch.setenv("HF_TOKEN", "SECRET")
    calls = []

    class Probe:
        def __init__(self, argv, **kw):
            calls.append(argv)
            assert kw["env"] == {"PATH": "/usr/bin:/bin", "HOME": "/var/empty", "LC_ALL": "C"}
            assert kw["cwd"] == "/" and kw["start_new_session"] and not kw.get("shell")
            assert kw["stdin"] == subprocess.DEVNULL and kw["stderr"] == subprocess.STDOUT
            read, write_fd = os.pipe()
            os.write(write_fd, output)
            os.close(write_fd)
            self.stdout = os.fdopen(read, "rb")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stdout.close()

        def wait(self, timeout):
            assert 0 <= timeout <= 4
            return 0

        def poll(self):
            return 0

    class Poll:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def register(self, pipe, events):
            pass

        def select(self, timeout):
            assert 0 <= timeout <= 4
            return True

    monkeypatch.setattr(runtimes, "selectors", SimpleNamespace(DefaultSelector=Poll, EVENT_READ=1))
    monkeypatch.setattr(subprocess, "Popen", Probe)
    if expected:
        assert runtimes.resolve(row["id"], "llama", "metal").version == expected
    else:
        with pytest.raises(install.InstallError) as error:
            runtimes.resolve(row["id"], "llama", "metal")
        assert "SECRET" not in str(error.value)
    assert calls == [[str(exe), "--version"]]


def test_user_site_not_visible_to_isolated_server(host):
    site = host.home / f"Library/Python/{_PY[6:]}/lib/python/site-packages"
    (site / "mlx_vlm-0.9.0.dist-info").mkdir(parents=True)
    row = select("MLX-VLM")
    assert row["version"] == "0.9.0" and not row["usable"] and "user-site" in row["reason"]


def test_shared_homebrew_package_tree_detected_but_not_approved(host):
    venv(host.brew)
    binary(host.brew / "bin" / _PY)
    row = select("MLX-VLM")
    assert row["source"] == "system" and row["usable"]
    host.modes[host.brew] = 501, stat.S_IFDIR | 0o775
    assert not select("MLX-VLM")["usable"]
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "mlx", "auto")


def test_package_without_dist_info_and_replaced_interpreter(host):
    site = venv(host.current)
    row = select("MLX-VLM")
    assert row["usable"]
    write(host.current / "bin/python", _MACH + b"changed")
    with pytest.raises(install.InstallError):
        runtimes.resolve(row["id"], "mlx", "auto")
    (site / "mlx_vlm-0.8.6.dist-info").rmdir()
    item = select("MLX-VLM")
    assert not item["usable"] and not item["version"]
