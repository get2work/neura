"""Pin the original data directory. Never copy a live store or move a login."""

from __future__ import annotations

import errno
import hashlib
import io
import ipaddress
import json
import os
import re
import stat
import sys
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from .errors import BindError, ConfigError

_MANIFEST = "migration.json"
_BACKUPS = "migration-backups"
_BUSY = "Data in use. Quit Neura and qwen-proxy (including the tray) and try again."
_PORT_BUSY = "Port {port} is busy or unavailable. " + _BUSY
_UNSAFE = "Unsafe migration path or permissions. Check directory ownership, links and file permissions."
_INVALID = "Invalid Neura migration record or backup. Check ~/.neura/migration.json and migration-backups."
_MAX_CONFIG = 16 << 20


def _check(path: Path, *, directory: bool = False, private: bool = False) -> bool:
    """Absent is distinct from a dangling link, a junction or an unreadable path."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ConfigError(_UNSAFE)
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ConfigError(_UNSAFE)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ConfigError(_UNSAFE)
    if os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022)):
        raise ConfigError(_UNSAFE)
    return True


def _read(path: Path, *, limit: int = _MAX_CONFIG, private: bool = False) -> bytes | None:
    if not _check(path, private=private):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        if not os.path.samestat(path.lstat(), os.fstat(source.fileno())):
            raise ConfigError(_UNSAFE)
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ConfigError("Migration file too large. Check config.env and migration.json.")
    return data


def _create(path: Path, data: bytes) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    if _read(path, private=True) != data:
        raise ConfigError("Could not verify migration file after writing.")


def _record(backup: str | None, digest: str | None) -> bytes:
    return (json.dumps({"version": 1, "source": ".qwen-proxy", "backup": backup, "sha256": digest}) + "\n").encode()


def _pinned(root: Path, *, verify: bool) -> bool:
    if not _check(root, directory=True):
        return False
    raw = _read(root / _MANIFEST, limit=512, private=True)
    if raw is None:
        return False
    try:
        doc = json.loads(raw)
        key, digest = doc["backup"], doc["sha256"]
    except (KeyError, ValueError, TypeError):
        raise ConfigError(_INVALID) from None
    if raw != _record(key, digest):
        raise ConfigError(_INVALID)
    if key is None and digest is None:
        return True
    if not (isinstance(key, str) and re.fullmatch("[a-f0-9]{32}", key)
            and isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest)):
        raise ConfigError(_INVALID)
    backups = root / _BACKUPS
    folder = backups / key
    if not (_check(backups, directory=True) and _check(folder, directory=True, private=True)
            and _check(folder / "config.env", private=True)):
        raise ConfigError(_INVALID)
    # config_dir() is a hot path. Read the private copy only on startup and explicit migration commands.
    if verify:
        data = _read(folder / "config.env", private=True)
        if data is None or hashlib.sha256(data).hexdigest() != digest:
            raise ConfigError(_INVALID)
    return True


def _source() -> Path:
    source = Path.home() / ".qwen-proxy"
    if not _check(source, directory=True):
        raise ConfigError("Missing ~/.qwen-proxy. Restore it or remove the pin with `neura migrate --undo`.")
    return source


def migrated() -> bool:
    """A missing or corrupt pinned source must not silently redirect writes to an empty home."""
    try:
        if not _pinned(Path.home() / ".neura", verify=False):
            return False
        _source()
        return True
    except OSError:
        raise ConfigError(_INVALID) from None


def _lock(stack: ExitStack, path: Path, *, create: bool = False) -> None:
    from .code.auth import _try_lock

    if not _check(path) and not create:
        return
    flags = os.O_RDWR if create else os.O_RDONLY
    fd = os.open(path, flags | (os.O_CREAT if create else 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
    stack.callback(os.close, fd)  # OS lock: process death releases it. Never unlink the file.
    if not os.path.samestat(path.lstat(), os.fstat(fd)) or not _try_lock(fd):
        raise ConfigError(_BUSY)


def _port_sources(data: bytes | None) -> Iterator[Mapping[str, str | None]]:
    from .settings import CONFIG_ENV_VAR, config_file_path, find_dotenv_file

    values = {}
    for row in parse_stream(io.StringIO((data or b"").decode("utf-8-sig"))):
        if row.error:
            raise ConfigError("Cannot parse ~/.qwen-proxy/config.env. Check its syntax.")
        if row.key in ("QWEN_HOST", "QWEN_PORT", "NEURA_HOST", "NEURA_PORT"):
            values[row.key] = row.value
    yield values
    yield os.environ

    # read_layers folds aliases, but a running legacy release may only know the old spelling.
    for key in (CONFIG_ENV_VAR, "NEURA_CONFIG"):
        if override := os.getenv(key):
            path = config_file_path({key: override})
            if raw := _read(path):
                yield dotenv_values(stream=io.StringIO(raw.decode("utf-8-sig")), interpolate=False)
    project = find_dotenv_file()
    if project is not None and (raw := _read(project)):
        yield dotenv_values(stream=io.StringIO(raw.decode("utf-8-sig")), interpolate=True)


def _port_free(host: str, port: int) -> bool:
    # Use the server's bind policy so TIME_WAIT doesn't block a restart on macOS.
    from .cli import _bound

    try:
        with _bound(host, port):
            return True
    except OSError as exc:
        # The tray retries a busy port, but asks for a different port on permission errors.
        if exc.errno == errno.EADDRINUSE or isinstance(exc, PermissionError):
            raise BindError(_PORT_BUSY.format(port=port), host=host, port=port) from exc
        return False


def _check_ports(data: bytes | None) -> None:
    hosts = {"127.0.0.1"}
    ports = {8090}
    for source in _port_sources(data):
        for key in ("QWEN_HOST", "NEURA_HOST"):
            if host := source.get(key):
                try:
                    address = ipaddress.ip_address(host.strip())
                except ValueError:
                    continue  # Never resolve a hostname from a settings file.
                if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
                    if not re.fullmatch(r"[0-9]{1,10}", address.scope_id):
                        raise ConfigError(f"Use a numeric IPv6 scope for {key}.")
                hosts.add(str(address))
        for key in ("QWEN_PORT", "NEURA_PORT"):
            raw = source.get(key)
            if not raw:
                continue
            try:
                port = int(raw)
                if not 0 <= port <= 65535:
                    raise ValueError
            except ValueError:
                raise ConfigError(f"Invalid {key}; check the config, .env and environment.") from None
            if port:
                ports.add(port)
    for port in sorted(ports):
        if any(not _port_free(host, port) for host in hosts):
            raise ConfigError(_PORT_BUSY.format(port=port))


@contextmanager
def service_guard() -> Iterator[None]:
    """Serialize Neura servers and migration. Old releases know ports but not our lock."""
    from .settings import config_dir

    with ExitStack() as stack:
        try:
            home = Path.home()
            _lock(stack, home / ".neura-service.lock", create=True)
            pinned = _pinned(home / ".neura", verify=True)
            if pinned or config_dir() == home / ".qwen-proxy" and (home / ".qwen-proxy").exists():
                _check_ports(_read(_source() / "config.env"))
        except (OSError, UnicodeError):
            raise ConfigError("Cannot lock or verify the Neura data directory.") from None
        yield


def _publish(root: Path, data: bytes | None) -> None:
    root.mkdir(mode=0o700, exist_ok=True)
    key = digest = None
    if data is not None:
        backups = root / _BACKUPS
        backups.mkdir(mode=0o700, exist_ok=True)
        key = uuid4().hex
        folder = backups / key
        folder.mkdir(mode=0o700)
        _create(folder / "config.env", data)
        digest = hashlib.sha256(data).hexdigest()
    if _read(_source() / "config.env") != data:
        raise ConfigError("Legacy settings changed during migration. No pin created; try again.")
    # Install a complete manifest without replacing a file created by someone else.
    temporary = root / f".migration-{uuid4().hex}.tmp"
    _create(temporary, _record(key, digest))
    try:
        if os.name == "nt":
            temporary.rename(root / _MANIFEST)
        else:
            os.link(temporary, root / _MANIFEST)
    finally:
        temporary.unlink(missing_ok=True)


def _run(*, dry_run: bool, undo: bool, stack: ExitStack) -> None:
    home = Path.home()
    root = home / ".neura"
    _lock(stack, home / ".neura-service.lock", create=not dry_run)
    pinned = _pinned(root, verify=True)
    if undo and not pinned:
        print("No Neura migration to undo.")
        return
    if not pinned and _check(root, directory=True):
        if any(entry.name != _BACKUPS for entry in root.iterdir()):
            raise ConfigError("Existing Neura data in ~/.neura. Refusing to merge or overwrite it.")
        _check(root / _BACKUPS, directory=True)
    source = home / ".qwen-proxy"
    if not undo or _check(source, directory=True):
        _source()
        for name in ("tray.lock", "accounts.json.lock", "chats.json.lock", "code_credentials.json.lock", "sends.db.lock"):
            _lock(stack, source / name)
        if _check(source / "accounts", directory=True):
            _lock(stack, source / "accounts/logins.lock")
    data = _read(source / "config.env")
    _check_ports(data)
    if undo:
        (root / _MANIFEST).unlink()
        print("Removed the Neura pin. Backups retained. Normal data discovery resumes; shared changes remain.")
        return
    if pinned:
        print("Already migrated. Neura uses ~/.qwen-proxy in place.")
        return
    print("Neura will use ~/.qwen-proxy in place. Settings, logins, history, engines and models stay shared.")
    print("Do not run both apps at once. Undo removes only the pin, not later changes.")
    if os.getenv("QWEN_PROXY_CONFIG") or os.getenv("NEURA_CONFIG"):
        print("Config overrides still apply. Only the default ~/.qwen-proxy/config.env is eligible for backup.")
    if data is None:
        print("No default config.env to back up.")
    else:
        print("Private config.env backup under ~/.neura/migration-backups/ (may contain secrets).")
    if dry_run:
        print("Dry run: would create ~/.neura/migration.json. Nothing written.")
        return
    _publish(root, data)
    print("Migrated. Created ~/.neura/migration.json. To undo: neura migrate --undo")


def run(*, dry_run: bool = False, undo: bool = False) -> int:
    if dry_run and undo:
        print("Choose --dry-run or --undo, not both.", file=sys.stderr)
        return 2
    try:
        with ExitStack() as stack:
            _run(dry_run=dry_run, undo=undo, stack=stack)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError):
        print("error: Cannot verify or save migration files. Check permissions and available space.", file=sys.stderr)
        return 1
    return 0
