"""Read-only local inventory. Only an approved start may run a version check."""

from __future__ import annotations

import hashlib
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from .. import mlx_managed, settings
from . import compatibility, install

_NAMES = {"mlx": "MLX-VLM", "llama": "llama-server", "vllm": "vLLM"}
_UNSAFE = "Cannot verify the executable or its location. Use a private, trusted installation."
_OLD = "This version is too old. Update it separately or use a managed installation."
_MISSING = "The selected runtime is no longer available. Refresh runtime detection."
_SYSTEM = (Path("/opt/homebrew"), Path("/usr/local"), Path("/usr"))
_PYTHON = re.compile(r"python(?:3(?:\.[0-9]{1,2})?)?")
_DIST = re.compile(r"(mlx[_-]vlm|mlx[_-]lm|mlx|vllm)-([0-9].*)\.dist-info", re.I)
_IO = (OSError, ValueError, RuntimeError)
_uid = getattr(os, "geteuid", lambda: None)


def _local(path: Path) -> bool:
    return (path.is_absolute() and not str(path).startswith(("//", "\\\\"))
            and ".." not in path.parts and len(path.parts) <= 48 and len(str(path)) <= 4096)


def _trusted(info: os.stat_result) -> bool:
    # POSIX mode bits say nothing about a Windows ACL. Don't approve foreign executables there.
    if _uid() is None or info.st_uid not in (0, _uid()):
        return False
    mode = info.st_mode
    if stat.S_ISLNK(mode) or not mode & 0o022:
        return True
    # A root-owned sticky ancestor (e.g. /tmp) protects entries owned by this user.
    return bool(stat.S_ISDIR(mode) and mode & stat.S_ISVTX and not info.st_uid)


def _checked(path: Path, *, links: bool = False, trusted: bool = True) -> Path:
    """Check both sides of every redirect, including intermediate link directories."""
    for _ in range(12):
        if not _local(path):
            break
        current = Path(path.anchor)
        for index, part in enumerate(path.parts[1:], 2):
            current /= part
            info = current.lstat()
            if (trusted and not _trusted(info)) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError
            if stat.S_ISLNK(info.st_mode):
                if not links:
                    raise OSError
                link = current.readlink()
                # Only leading .. steps can be collapsed without following another link.
                if any(a != ".." and b == ".." for a, b in zip(link.parts, link.parts[1:])):
                    raise OSError
                target = current.parent / link
                path = Path(os.path.normpath(target)).joinpath(*path.parts[index:])
                break
        else:
            return path
    raise OSError


def _children(path: Path, limit: int) -> list[str]:
    with suppress(*_IO):
        with os.scandir(_checked(path, trusted=False)) as entries:
            return sorted(entry.name for entry in islice(entries, limit))
    return []


def _file(path: Path, *, trusted: bool = True) -> bool:
    with suppress(*_IO):
        return stat.S_ISREG(_checked(path, trusted=trusted).lstat().st_mode)
    return False


def _stamp(path: Path) -> tuple:
    info = path.stat()
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _native(path: Path) -> bool:
    if not _file(path) or not os.access(path, os.X_OK) or path.stat().st_mode & (stat.S_ISUID | stat.S_ISGID):
        return False
    with path.open("rb") as binary:
        magic = binary.read(4)
    if sys.platform == "darwin":
        return magic in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
    return sys.platform == "linux" and magic == b"\x7fELF"


@dataclass(frozen=True)
class _Runtime:
    row: dict
    executable: Path | None


def _runtime(engine: str, source: str, version: str, location: Path, executable: Path | None = None,
             *, name: str = "", reason: str = "", evidence: tuple = ()) -> _Runtime:
    name = name or _NAMES[engine]
    if not reason:
        try:
            install._platform(engine)
        except install.InstallError as exc:
            reason = str(exc)
        if not reason and version and not compatibility.meets(engine, version, compatibility.minimum(engine)):
            reason = _OLD
    key = (engine, name, source, str(location), version, str(executable), evidence)
    ident = hashlib.sha256(repr(key).encode("utf-8", "surrogatepass")).hexdigest()[:32]
    note = "Build number will be checked at start." if engine == "llama" and not version else ""
    row = dict(id=ident, engine=engine, name=name, source=source, version=version,
               usable=not reason, reason=reason or note)
    return _Runtime(row, executable)


def _helpers() -> tuple[Path, ...]:
    home = Path.home()
    return tuple(dict.fromkeys((mlx_managed._folder(), home / ".qwen-proxy/mlx-vlm", home / ".neura/mlx-vlm")))


def assistant_root(installed: install.Installed) -> Path | None:
    """The worker must hold this helper's lock and resolve again before launching."""
    slot = installed.executable.parent.parent
    if slot.name in ("a", "b") and slot.parent in _helpers():
        return slot.parent
    return None


def _environments() -> Iterator[tuple[Path, str]]:
    home = Path.home()
    helpers = _helpers()
    for root in helpers:
        with suppress(*_IO):
            slot = install._read(_checked(root / "current"))
            if slot in ("a", "b") and _file(root / f"{slot}.managed"):
                yield root / slot, "assistant"
    if not getattr(sys, "frozen", False) and sys.executable:
        yield Path(sys.prefix), "current"
    for name in ("neura-venv", "qwen-proxy-venv", "mlx-venv", "mlx-vlm-venv", "vllm-venv", "mlx", ".venv"):
        yield home / name, "venv"
    for folder in (home / ".neura", home / ".qwen-proxy"):
        for name in ("", ".venv", "venv", "mlx-venv", "mlx-vlm-venv"):
            yield folder / name, "venv"
    for folder in (".venvs", ".local/share/pipx/venvs", ".local/pipx/venvs", ".local/share/uv/tools"):
        for name in _children(home / folder, 24):
            yield home / folder / name, "venv"
    for prefix in _SYSTEM:
        yield prefix, "system"
        for name in ("mlx-vlm", "mlx-lm", "vllm"):
            with suppress(*_IO):
                root = _checked(prefix / "opt" / name / "libexec", links=True, trusted=False)
                if root.is_relative_to(prefix / "Cellar" / name):
                    yield root, "system"


def _extras() -> Iterator[Path]:
    # Only the host process environment, never a dashboard field, project .env or PATH.
    value = os.environ.get("NEURA_RUNTIME_DIRS", "")
    if len(value) <= 16384:
        for entry in value.split(os.pathsep, 16)[:16]:
            path = Path(entry)
            if _local(path):
                yield path


def _python(executable: Path, root: Path) -> tuple:
    target = _checked(executable, links=True)
    home = Path.home()
    allowed = (root, Path(sys.base_prefix), *_SYSTEM, Path("/Library/Frameworks/Python.framework"),
               home / ".local/share/uv/python", home / ".pyenv/versions")
    if not (_PYTHON.fullmatch(target.name) and any(target.is_relative_to(p) for p in allowed) and _native(target)):
        raise OSError
    return _stamp(target)


def _packages(site: Path) -> dict[str, str]:
    versions = {}
    entries = _children(site, 4096)
    for entry in entries:
        match = _DIST.fullmatch(entry)
        if match and _checked(site / entry, trusted=False).is_dir():
            name = match[1].lower().replace("-", "_")
            version = match[2]
            with suppress(*_IO):
                _checked(site / entry)
                if name not in versions and len(version) <= 40 and re.fullmatch(install._VERSION, version):
                    versions[name] = version
                    continue
            versions[name] = ""
    for name in ("mlx", "mlx_lm", "mlx_vlm", "vllm"):
        if name in entries and name not in versions and _checked(site / name, trusted=False).is_dir():
            versions[name] = ""
    return versions


def _site_rows(site: Path, source: str, exe: Path | None, python: tuple = ()) -> Iterator[_Runtime]:
    packages = _packages(site)
    unsafe = _UNSAFE if exe else "An isolated server cannot load user-site packages. Use a private environment."
    if "mlx_vlm" in packages:
        package = site / "mlx_vlm"
        server = package / "server.py"
        if not _file(server):
            server = package / "server/__init__.py"
        core = next((site / "mlx" / name for name in _children(site / "mlx", 128)
                     if re.fullmatch(r"core(?:\.[A-Za-z0-9_-]+)?\.so", name) and _file(site / "mlx" / name)), None)
        reason = ""
        evidence = python
        if not python:
            reason = unsafe
        elif not packages["mlx_vlm"] or not _file(package / "__init__.py") or not _file(server) or not server.stat().st_size:
            reason = "Missing or incomplete MLX-VLM server package."
        elif not core or not packages.get("mlx") or not core.stat().st_size:
            reason = "MLX-VLM needs MLX core in the same Python environment."
        else:
            evidence += (_stamp(server), _stamp(core), packages["mlx"])
        yield _runtime("mlx", source, packages["mlx_vlm"], site, exe, reason=reason, evidence=evidence)
    if "mlx" in packages:
        yield _runtime("mlx", source, packages["mlx"], site, name="MLX core",
                       reason="MLX core is a library, not the MLX-VLM server.")
    if "mlx_lm" in packages:
        yield _runtime("mlx", source, packages["mlx_lm"], site, name="MLX-LM",
                       reason="MLX-LM is not the MLX-VLM server.")
    if source != "assistant" and "vllm" in packages:
        release = packages["vllm"]
        cli = compatibility.meets("vllm", release, "0.37.0")
        server = site / "vllm/entrypoints" / ("cli/main.py" if cli else "openai/api_server.py")
        reason = ""
        evidence = python
        if not python:
            reason = unsafe
        elif not release or not _file(site / "vllm/__init__.py") or not _file(server) or not server.stat().st_size:
            reason = "Missing or incomplete vLLM server package."
        else:
            evidence += (_stamp(server),)
        yield _runtime("vllm", source, release, site, exe, reason=reason, evidence=evidence)


def _python_rows(root: Path, source: str) -> Iterator[_Runtime]:
    current = source == "current"
    system = source == "system" and root in _SYSTEM
    config = root / "pyvenv.cfg"
    if not (current or system or _file(config, trusted=False)):
        return
    if sys.platform == "win32":
        yield from _site_rows(root / "Lib/site-packages", source, root / "Scripts/python.exe")
        return
    if current:
        versions = [f"python{sys.version_info.major}.{sys.version_info.minor}"]
    else:
        versions = [name for name in _children(root / "lib", 64) if re.fullmatch(r"python3\.[0-9]{1,2}", name)][:8]
    if not (current or system) and _file(config):
        with config.open("rb") as file:
            version = re.search(rb"(?m)^version(?:_info)?\s*=\s*(3\.[0-9]{1,2})\b", file.read(4096))
        if version:
            versions = ["python" + version[1].decode()]
        elif len(versions) > 1:
            return
    for version in versions:
        location = root / "lib" / version / "site-packages"
        try:
            site = _checked(location, links=system, trusted=False)
        except OSError:
            continue
        if not site.is_relative_to(root):
            continue
        exe = Path(sys.executable) if current else root / "bin" / (version if system else "python")
        evidence = ()
        with suppress(*_IO):
            if not (current or system):
                _checked(config)
            if _checked(location, links=system) == site:
                evidence = (_python(exe, root),)
        yield from _site_rows(site, source, exe, evidence)


def _llama(directories: list[Path]) -> Iterator[_Runtime]:
    seen = set()
    suffix = ".exe" if sys.platform == "win32" else ""
    for directory in directories:
        with suppress(*_IO):
            path = directory / ("llama-server" + suffix)
            try:
                target = _checked(path, links=True, trusted=False)
            except FileNotFoundError:
                if _file(directory / ("llama-cli" + suffix), trusted=False):
                    yield _runtime("llama", "system", "", directory, name="llama-cli",
                                   reason="Only the command-line client was found. Install llama-server.")
                continue
            if target in seen or target.name != path.name:
                continue
            version = ""
            if target.parent != directory:
                for prefix in _SYSTEM:
                    cellar = prefix / "Cellar/llama.cpp"
                    if directory in (prefix / "bin", prefix / "opt/llama.cpp/bin") and target.parent.parent.parent == cellar:
                        break
                else:
                    continue
            if target.parent.name == "bin" and target.parent.parent.parent in [p / "Cellar/llama.cpp" for p in _SYSTEM]:
                release = re.fullmatch(r"b?([0-9]{4,9})(?:_[0-9]+)?", target.parent.parent.name)
                if release:
                    version = "b" + release[1]
            if not _file(target, trusted=False):
                continue
            seen.add(target)
            with suppress(*_IO):
                if _checked(path, links=True) == target and _native(target):
                    yield _runtime("llama", "system", version, target, target, evidence=_stamp(target))
                    continue
            yield _runtime("llama", "system", version, target,
                           reason=_UNSAFE + " Or start it yourself and use Connect.")


def _external() -> Iterator[_Runtime]:
    extras = list(_extras())
    managed = settings.config_dir().absolute() / "local-inference"
    reserved = (managed, *_helpers())
    seen = set()
    environments = ((p.parent if p.name == "bin" else p, "venv") for p in extras)
    for root, source in (*_environments(), *environments):
        if root in seen or not _local(root):
            continue
        if source != "assistant" and any(root.is_relative_to(p) for p in reserved):
            continue
        seen.add(root)
        with suppress(*_IO):
            yield from _python_rows(root, source)
    # -I omits the user site even if the proxy itself can see it.
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    for folder in (f"Library/Python/{version}/lib/python/site-packages", f".local/lib/python{version}/site-packages"):
        with suppress(*_IO):
            yield from _site_rows(Path.home() / folder, "current", None)
    directories = [p / name for p in _SYSTEM for name in ("bin", "opt/llama.cpp/bin")]
    directories.append(Path.home() / ".local/bin")
    if sys.platform == "win32":
        for key in ("ProgramFiles", "LOCALAPPDATA"):
            parent = Path(os.environ.get(key, ""))
            directories.extend(parent / name for name in ("llama.cpp", "Programs/llama.cpp", "llama.cpp/bin"))
        directories.append(Path.home() / "scoop/apps/llama.cpp/current")
    for root in extras:
        if not any(root.is_relative_to(p) for p in reserved):
            directories.extend((root, root / "bin"))
    yield from _llama(directories)


def discover(versions: dict[str, str] | None = None) -> list[dict]:
    """Static evidence, not proof that a model can load. No PATH or Python import hooks."""
    root = settings.config_dir() / "local-inference"
    if versions is None:
        versions = install.installed_versions(root)
    rows = [_runtime(engine, "managed", version, root / engine).row for engine, version in versions.items()]
    rows.extend(candidate.row for candidate in _external())
    return rows


def _build(executable: Path) -> str:
    # No inherited credentials, shell, input, working directory or unbounded pipe buffers.
    env = {"PATH": "/usr/bin:/bin", "HOME": "/var/empty", "LC_ALL": "C"}
    deadline = time.monotonic() + 4
    output = bytearray()
    with suppress(OSError, subprocess.SubprocessError):
        with subprocess.Popen([str(executable), "--version"], env=env, cwd="/", start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
            try:
                with selectors.DefaultSelector() as poll:
                    poll.register(proc.stdout, selectors.EVENT_READ)
                    while len(output) < 65536 and time.monotonic() < deadline:
                        if not poll.select(max(0, deadline - time.monotonic())):
                            return ""
                        data = os.read(proc.stdout.fileno(), 4096)
                        if not data:
                            break
                        output.extend(data)
                    else:
                        return ""
                if proc.wait(timeout=max(0, deadline - time.monotonic())):
                    return ""
            finally:
                if proc.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
        match = re.search(rb"(?m)^version:[ \t]+b?([0-9]{4,9})(?=[ \t\r\n]|$)", output)
        if match:
            return "b" + match[1].decode("ascii")
    return ""


def _selection(id: str, engine: str, accelerator: str) -> install.Installed:
    if not isinstance(id, str) or not re.fullmatch(r"[a-f0-9]{32}", id):
        raise install.InstallError(_MISSING, "local_build")
    for candidate in _external():
        row, exe = candidate.row, candidate.executable
        if row["id"] == id and row["engine"] == engine and row["usable"] and exe is not None:
            return install.Installed(exe, row["version"], _backend=install._backend(engine, accelerator))
    raise install.InstallError(_MISSING, "local_build")


def resolve(id: str, engine: str, accelerator: str) -> install.Installed:
    """Re-check an external selection for an authorized start; never install or update."""
    installed = _selection(id, engine, accelerator)
    if engine == "llama" and not installed.version:
        installed.version = _build(installed.executable)
        if not installed.version:
            raise install.InstallError("Cannot confirm the llama-server build number.", "local_build")
        if not compatibility.meets(engine, installed.version, compatibility.minimum(engine)):
            raise install.InstallError(_OLD, "local_build")
    return installed


def revalidate(id: str, engine: str, accelerator: str, approved: install.Installed) -> None:
    """Match the original inventory fingerprint without executing another version probe."""
    current = _selection(id, engine, accelerator)
    if engine == "llama" and not current.version:
        current.version = approved.version
    if current != approved:
        raise install.InstallError(_MISSING, "local_build")
