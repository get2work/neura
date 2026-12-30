"""Private local engines. Caller holds the engine lease through setup, launch and use."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..settings_store import _write_atomic
from . import compatibility
from .config import Config

_WEEK = 7 * 24 * 3600
_WHEEL_LIMIT = 12 * 1024**3
_PACKAGES = {"mlx": "mlx-vlm", "vllm": "vllm"}
_VERSION = r"[0-9]+(?:\.[0-9]+){1,3}(?:\.post[0-9]+)?"
_PREVIEW = "Using an official llama.cpp prerelease; no compatible stable build was available."
_OWNER = "qwen-proxy local engine v1: "
_UNSAFE = "The managed runtime folder is unsafe or belongs to another installation."


class InstallError(RuntimeError):
    """Safe to display, unlike the installer output and network errors."""

    def __init__(self, message: str, code: str = "local_install") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Installed:
    executable: Path
    version: str
    previous: Installed | None = None
    notice: str = ""
    _candidate: Path | None = field(default=None, repr=False)
    _backend: str = field(default="", repr=False)

    def commit(self) -> None:
        """Switch only once the server has actually answered; never move a venv."""
        if self._candidate is not None:
            try:
                _write_atomic(self._candidate.parent / "current", self._candidate.name)
            except OSError:
                raise InstallError("Could not activate the managed runtime.", "local_disk") from None
            self._candidate = None


def _check(path: Path, *, directory: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or (not directory and info.st_nlink != 1)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise InstallError(_UNSAFE)
    return True


def _read(path: Path) -> str:
    if not _check(path):
        return ""
    with path.open("r", encoding="ascii") as f:
        return f.read(128)


def _owned(slot: Path, engine: str) -> bool:
    if not _check(slot, directory=True):
        return False
    if (_read(slot / ".managed") != _OWNER + engine
            or Path(sys.prefix).resolve().is_relative_to(slot.resolve())):
        raise InstallError(_UNSAFE)
    return True


def _remove(stop: threading.Event, slot: Path, engine: str) -> None:
    if _owned(slot, engine):
        shutil.rmtree(slot)


def _inventory(slot: Path) -> str:
    # Check the whole extracted set, including dynamically loaded backend libraries.
    rows = []
    for path in slot.iterdir():
        if _check(path) and not path.name.startswith("."):
            rows.append(f"{path.name}:{path.stat().st_size}\n")
    return "".join(sorted(rows))


def _installed(slot: Path, engine: str) -> Installed | None:
    # An incomplete active slot needn't block staging elsewhere. Never delete an unmarked slot.
    if not _check(slot, directory=True) or not _check(slot / ".managed") or not _owned(slot, engine):
        return None
    version = _read(slot / ".version")
    notice = ""
    if engine == "llama":
        executable = slot / ("llama-server.exe" if sys.platform == "win32" else "llama-server")
        if not re.fullmatch(r"b[0-9]{4,9}", version):
            return None
        inventory = slot / ".files"
        if not _check(inventory):
            return None
        with inventory.open("r", encoding="ascii") as manifest:
            if manifest.read(256 * 1024) != _inventory(slot):
                return None
        if _read(slot / ".preview"):
            notice = _PREVIEW
    else:
        if (not re.fullmatch(_VERSION, version) or len(version) > 40 or not _check(slot / "pyvenv.cfg")
                or not _check(slot / "bin", directory=True)):
            return None
        executable = slot / "bin/python"
        package = _PACKAGES[engine].replace("-", "_")
        sites = slot.glob("lib/python*/site-packages")
        if not any(_check(site / f"{package}-{version}.dist-info", directory=True)
                   and _check(site / package / "__init__.py") for site in sites):
            return None
    if not _check(executable) or not executable.stat().st_size or not os.access(executable, os.X_OK):
        return None
    backend = _read(slot / ".backend")
    if not backend:
        return None
    return Installed(executable, version, notice=notice, _backend=backend)


def installed_versions(root: Path) -> dict[str, str]:
    """Active versions only, from the local-inference directory. Never create or probe engines."""
    result = {}
    root = root.absolute()
    for engine in ("llama", "mlx", "vllm"):
        with suppress(OSError, ValueError, InstallError):
            for path in (*reversed(root.parents), root, root / engine):
                _check(path, directory=True)
            current = _read(root / engine / "current")
            if current in ("a", "b"):
                active = _installed(root / engine / current, engine)
                if active:
                    result[engine] = active.version
    return result


async def _blocking(work, *args):
    # Don't release the caller's lease while a thread or its child can still write.
    stop = threading.Event()
    task = asyncio.get_running_loop().run_in_executor(None, work, stop, *args)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        with suppress(Exception):
            task.result()
        raise


def _check_wheels(slot: Path) -> None:
    # During pip download a wheel may be present in both TMPDIR and the wheelhouse.
    sizes = {}
    for path in slot.rglob("*.whl"):
        with suppress(FileNotFoundError):
            sizes[path.name] = max(sizes.get(path.name, 0), path.lstat().st_size)
    if sum(sizes.values()) > _WHEEL_LIMIT:
        raise InstallError("The Python runtime download is too large.", "local_download")


def _run(stop: threading.Event, slot: Path, command: list[str], failure: str,
         code: str = "local_install") -> None:
    if stop.is_set():
        return
    with tempfile.TemporaryDirectory(dir=slot) as tmp:
        env = dict(PATH=os.defpath, HOME=tmp, TMPDIR=tmp, PIP_CONFIG_FILE=os.devnull)
        with subprocess.Popen(command, cwd=slot, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                while proc.poll() is None:
                    if stop.wait(0.25):
                        raise InstallError(failure, code)
                    if code == "local_download":
                        _check_wheels(slot)
                if code == "local_download":
                    _check_wheels(slot)
                if proc.returncode:
                    raise InstallError(failure, code)
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        # venv starts ensurepip in a grandchild. Both engines are POSIX only.
                        os.killpg(proc.pid, signal.SIGKILL)


async def _python(slot: Path, engine: str, progress: Callable[[str], None], minimum: str,
                  timeout: int, download_timeout: int) -> str:
    package = _PACKAGES[engine]
    major, minor = sys.version_info[:2]
    if engine == "vllm" and (major, minor) < (3, 11):
        raise InstallError("Current vLLM requires Python 3.11 or newer.")
    progress("Creating a private Python environment")
    create = [sys.executable, "-I", "-m", "venv", "--copies", str(slot)]
    failure = "Could not create a private environment. Check Python venv and ensurepip support."
    started = time.monotonic()
    await asyncio.wait_for(_blocking(_run, slot, create, failure), timeout)
    remaining = timeout - (time.monotonic() - started)
    python = slot / "bin/python"
    if not _check(slot / "bin", directory=True) or not _check(python) or not _check(slot / "pyvenv.cfg"):
        raise InstallError(_UNSAFE)
    pip = [str(python), "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir",
           "--no-input", "--require-virtualenv"]
    wheels = slot / ".wheels"
    requirement = f"{package}>={minimum}"
    progress(f"Downloading {package} wheels from PyPI")
    get = pip + ["download", "--dest", str(wheels), "--index-url", "https://pypi.org/simple",
                 "--only-binary=:all:", "--retries", "2", "--timeout", "60", requirement]
    failure = f"Could not download {package}. Check PyPI access, disk space and wheel support for Python {major}.{minor}."
    try:
        await asyncio.wait_for(_blocking(_run, slot, get, failure, "local_download"), download_timeout)
    except asyncio.TimeoutError:
        raise InstallError("PyPI download timed out. Increase the download timeout and retry.", "local_download") from None
    progress(f"Installing {package} wheels")
    put = pip + ["install", "--no-index", "--find-links", str(wheels), "--only-binary=:all:", requirement]
    await asyncio.wait_for(_blocking(_run, slot, put, f"Could not install {package}. Check disk space."), remaining)
    await _blocking(lambda stop: shutil.rmtree(wheels))
    # Read the wheel version without importing the new packages in either interpreter.
    prefix = package.replace("-", "_") + "-"
    dist, = slot.glob(f"lib/python*/site-packages/{prefix}*.dist-info")
    return dist.name.removeprefix(prefix).removesuffix(".dist-info")


def _platform(engine: str) -> None:
    machine = platform.machine().lower()
    x64 = machine in ("amd64", "x86_64") and sys.maxsize > 2**32
    apple = sys.platform == "darwin" and machine == "arm64"
    if engine == "mlx":
        if not apple:
            raise InstallError("MLX requires Apple Silicon macOS.", "local_accelerator")
    elif engine == "vllm":
        if not (sys.platform == "linux" and x64):
            raise InstallError("vLLM requires Linux x64 with an NVIDIA GPU and driver.", "local_accelerator")
    elif engine != "llama" or not (apple or (x64 and sys.platform in ("win32", "linux"))):
        raise InstallError("No managed runtime is available on this platform.", "local_build")


def _backend(engine: str, accelerator: str) -> str:
    if engine in _PACKAGES:
        expected = "metal" if engine == "mlx" else "cuda"
        if accelerator not in ("auto", expected):
            raise InstallError("The selected engine cannot use this accelerator.", "local_accelerator")
        return expected
    from .llama_install import backend

    return backend(accelerator)


def offline(engine: str, root: Path, accelerator: str) -> Installed:
    """Only the last activated slot. A benchmark must never stage or check for updates."""
    _platform(engine)
    root = root.absolute()
    for path in (*reversed(root.parents), root):
        _check(path, directory=True)
    current = _read(root / "current")
    active = _installed(root / current, engine) if current in ("a", "b") else None
    if not active:
        raise InstallError("Start the managed engine first to install and verify it.")
    if engine == "llama" and accelerator in ("cpu", "auto"):
        # GPU builds also support --device none for an offline CPU comparison.
        accelerator = active._backend.partition(":")[2]
    if active._backend != _backend(engine, accelerator):
        raise InstallError("The active runtime does not match this accelerator.", "local_accelerator")
    return active


def _minimum(engine: str, config: Config | None) -> str:
    version = compatibility.minimum(engine, config, tools=bool(config and config.tools),
                                    structured=bool(config and config.structured))
    if not re.fullmatch(r"b[0-9]{4,9}" if engine == "llama" else _VERSION, version):
        raise InstallError("No supported runtime version for this model.", "local_build")
    return version


async def _stage(engine: str, slot: Path, progress: Callable[[str], None], active: Installed | None,
                 backend: str, minimum: str, config: Config | None) -> Installed:
    await _blocking(_remove, slot, engine)
    slot.mkdir(mode=0o700)
    with (slot / ".managed").open("x", encoding="ascii") as marker:
        marker.write(_OWNER + engine)
    try:
        timeout = config.install_timeout if config else 1800
        download_timeout = config.download_timeout if config else 21600
        if engine == "llama":
            from .llama_install import install

            version, preview = await install(slot, progress, backend, int(minimum[1:]), timeout, download_timeout)
            (slot / ".files").write_text(_inventory(slot), encoding="ascii")
            if preview:
                (slot / ".preview").write_text(minimum, encoding="ascii")
        else:
            version = await _python(slot, engine, progress, minimum, timeout, download_timeout)
        (slot / ".backend").write_text(backend, encoding="ascii")
        with (slot / ".version").open("x", encoding="ascii") as marker:
            marker.write(version)
        candidate = _installed(slot, engine)
        if candidate is None:
            raise InstallError("The new managed runtime is incomplete.")
        if not compatibility.meets(engine, candidate.version, minimum):
            raise InstallError("The runtime is too old for this model.", "local_build")
        candidate.previous = active
        candidate._candidate = slot
        return candidate
    except BaseException:
        with suppress(OSError, InstallError):
            await _blocking(_remove, slot, engine)
        raise


async def provision(engine: str, root: Path, *, update: bool, auto_update: bool,
                    progress: Callable[[str], None], config: Config | None = None,
                    accelerator: str = "auto") -> Installed:
    """Called only for an authorized start. Failed update attempts count toward the weekly interval."""
    active = None
    try:
        _platform(engine)
        if accelerator == "auto" and config:
            accelerator = "cpu" if config.gpu_layers == 0 else config.accelerator
        if accelerator == "auto":
            from .hardware import detect

            # Service starts already carry a probed choice. Direct callers need the same evidence.
            host = await asyncio.to_thread(detect)
            accelerator = host.get("recommended_accelerator") or "cpu"
        backend = _backend(engine, accelerator)
        minimum = _minimum(engine, config)
        root = root.absolute()
        for path in (*reversed(root.parents), root):
            _check(path, directory=True)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        current = _read(root / "current")
        if current not in ("", "a", "b"):
            raise InstallError(_UNSAFE)
        if current:
            prior = None
            with suppress(UnicodeError):
                prior = _installed(root / current, engine)
            if prior and prior._backend == backend and compatibility.meets(engine, prior.version, minimum):
                active = prior
                # Prefer a compatible stable build over a newer preview, never downgrade stable.
                if not active.notice:
                    minimum = active.version
        checked = root / "checked"
        # A less demanding model may be supported by stable even when the last one wasn't.
        recheck = active and active.notice and _read(root / current / ".preview") != minimum
        if active and not update and not recheck:
            if not auto_update or (_check(checked) and 0 <= time.time() - checked.stat().st_mtime < _WEEK):
                return active
        _check(checked)
        _write_atomic(checked, "")
        slot = root / ("b" if current == "a" else "a")
        return await _stage(engine, slot, progress, active, backend, minimum, config)
    except Exception as exc:
        if isinstance(exc, InstallError):
            failure = exc
        elif isinstance(exc, asyncio.TimeoutError):
            failure = InstallError("Runtime installation timed out. Increase the install timeout and retry.")
        elif isinstance(exc, OSError):
            failure = InstallError("Check available disk space and permissions for local inference.", "local_disk")
        else:
            failure = InstallError("Could not install the managed runtime.")
        if active is None:
            raise failure from None
        active.notice = (f"Update failed; using the previous runtime. {failure} " + active.notice).strip()
        return active
