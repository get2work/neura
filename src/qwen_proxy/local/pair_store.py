"""Private, local GUI device pairings and the listener's persistent TLS identity."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import ssl
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import ParamSpec, TypeVar
from uuid import uuid4

from .. import data_migration, settings
from ..code.auth import _try_lock
from ..errors import ConfigError
from ..providers.errors import ProviderError
from ..tools import _DIRECT_DECODER
from ..wireguard import _PRIVATE

P = ParamSpec("P")
T = TypeVar("T")
_FLAGS = ("allow_inference", "allow_management", "allow_automatic")
_LIMIT = 128 * 1024
MAX_MCP_TOOLS = 256


class _Row(dict):
    def __repr__(self) -> str:
        return "<private device pairing>"


def _address(value: str) -> bool:
    if not isinstance(value, str):
        return False
    address = ipaddress.IPv4Address(value)
    return any(address in net for net in _PRIVATE)


def browser_id(value: object) -> bool:
    from .. import accounts

    return value == accounts.DEFAULT or (isinstance(value, str) and value.startswith("browser-")
                                         and accounts.is_account_id(value))


def mcp_name(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value))


def _validate_mcp(share: dict) -> None:
    if (not isinstance(share, dict) or share.keys() != {"revision", "tools"}
            or not re.fullmatch(r"[0-9a-f]{32}", share["revision"])
            or not isinstance(share["tools"], list) or len(share["tools"]) > MAX_MCP_TOOLS):
        raise ValueError
    seen = set()
    for item in share["tools"]:
        if (not isinstance(item, dict) or item.keys() != {"server", "tool", "stamp"}
                or not mcp_name(item["server"]) or not mcp_name(item["tool"])
                or not re.fullmatch(r"[0-9a-f]{64}", item["stamp"])):
            raise ValueError
        key = item["server"], item["tool"]
        if key in seen:
            raise ValueError
        seen.add(key)


def _validate(data: dict) -> None:
    if not isinstance(data, dict) or data.keys() != {"port", "address", "inbound", "outbound"}:
        raise ValueError
    port = data["port"]
    if (type(port) is not int or port != 0 and not 1024 <= port <= 65535
            or data["address"] != "" and not _address(data["address"])):
        raise ValueError
    for direction in ("inbound", "outbound"):
        rows = data[direction]
        if not isinstance(rows, list) or len(rows) > 32:
            raise ValueError
        inbound = direction == "inbound"
        extra = {"digest"} if inbound else {"token", "endpoint", "sha256"}
        for row in rows:
            fields = {"id", "name", *_FLAGS, *extra}
            if not isinstance(row, dict):
                raise ValueError
            if "mcp" in row:
                fields.add("mcp")
                _validate_mcp(row["mcp"])
            if inbound and "qwen" in row:
                fields.add("qwen")
                share = row["qwen"]
                if (not isinstance(share, dict) or share.keys() != {"account", "identity", "grant"}
                        or not browser_id(share["account"]) or not re.fullmatch(r"[0-9a-f]{64}", share["identity"])
                        or not re.fullmatch(r"[0-9a-f]{32}", share["grant"])):
                    raise ValueError
            elif inbound and "qwen_revoked" in row:
                fields.add("qwen_revoked")
                if not re.fullmatch(r"[0-9a-f]{32}", row["qwen_revoked"]):
                    raise ValueError
            if row.keys() != fields:
                raise ValueError
            name = row["name"]
            if (not re.fullmatch(r"d-[0-9a-f]{32}", row["id"]) or not isinstance(name, str)
                    or not 1 <= len(name) <= 64 or name.strip() != name or not name.isprintable()
                    or any(type(row[key]) is not bool for key in _FLAGS)
                    or row["allow_automatic"] and not row["allow_inference"]):
                raise ValueError
            if inbound:
                if not re.fullmatch(r"[0-9a-f]{64}", row["digest"]):
                    raise ValueError
            else:
                from .devices import valid_token

                match = re.fullmatch(r"https://([0-9.]+):([1-9][0-9]{3,4})", row["endpoint"])
                if (not match or not _address(match[1]) or not 1024 <= int(match[2]) <= 65535
                        or not re.fullmatch(r"[0-9a-fA-F]{64}", row["sha256"])
                        or not re.fullmatch(r"[0-9a-f]{64}", row["token"]) or not valid_token(row["token"])):
                    raise ValueError
        for key in (("id", "digest") if inbound else ("id", "endpoint", "token")):
            if len({row[key] for row in rows}) != len(rows):
                raise ValueError
    pairs = data["inbound"] + data["outbound"]
    if len({row["id"] for row in pairs}) != len(pairs):
        raise ValueError  # MCP addresses a pair by its local ID in either direction.
    names = {row["name"] for row in pairs}
    names.update(item[key] for row in pairs for item in row.get("mcp", {}).get("tools", [])
                 for key in ("server", "tool"))
    digests = {row["digest"] for row in data["inbound"]}
    if (names & digests or any(row["token"] in names for row in data["outbound"])
            or any(hashlib.sha256(name.encode()).hexdigest() in digests for name in names if len(name) == 64)):
        raise ValueError


def _safe(operation: Callable[P, T]) -> Callable[P, T]:
    @wraps(operation)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return operation(*args, **kwargs)
        except ProviderError:
            raise  # A coordinator edit can intentionally reject stale consent.
        except Exception:
            pass
        # Don't attach an exception whose text or decoder state may carry credentials.
        raise ProviderError("local_pair_store", "Cannot verify or save private device pairings.", 503) from None

    return run


def _mkdir(path: Path) -> None:
    if os.name != "nt":
        path.mkdir(mode=0o700, exist_ok=True)
        return

    # Older Python ignores 0700 on Windows. Protect the DACL at creation, never repair an existing one.
    import ctypes
    from ctypes import byref, c_int, c_ulong, c_void_p

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", c_ulong), ("descriptor", c_void_p), ("inherit", c_int)]

    api = ctypes.WinDLL("advapi32")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    descriptor = c_void_p()
    acl = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(acl, 1, byref(descriptor), None):
        raise OSError
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, 0)
        if not kernel.CreateDirectoryW(str(path), byref(attributes)) and ctypes.get_last_error() != 183:
            raise OSError  # Only ERROR_ALREADY_EXISTS can be resolved by the caller's validation.
    finally:
        kernel.LocalFree(descriptor)


def _windows_private(path: Path) -> None:
    # Windows mode bits don't reveal whether the private mkdir(0700) ACL survived.
    import ctypes
    from ctypes import byref, c_ulong, c_void_p, c_wchar_p, create_string_buffer

    api = ctypes.WinDLL("advapi32")
    descriptor, user = create_string_buffer(65536), create_string_buffer(256)
    size, owner, defaulted = c_ulong(), c_void_p(), c_ulong()
    if (not api.GetFileSecurityW(str(path), 5, descriptor, len(descriptor), byref(size))  # owner + DACL
            or not api.GetSecurityDescriptorOwner(descriptor, byref(owner), byref(defaulted))
            or not owner or not api.GetTokenInformation(c_void_p(-4), 1, user, len(user), byref(size))):  # TokenUser
        raise OSError
    current = c_void_p.from_buffer(user)
    if not api.EqualSid(owner, current) and not api.IsWellKnownSid(owner, 26):  # Administrators
        raise OSError
    sid, acl = c_wchar_p(), c_wchar_p()
    if not api.ConvertSidToStringSidW(current, byref(sid)):
        raise OSError
    try:
        if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(descriptor, 1, 4, byref(acl), None):
            raise OSError
        # A private parent can grant the current user directly instead of using OWNER RIGHTS.
        trusted = rf"(?:OW|SY|BA|{re.escape(sid.value)})"
        if not re.fullmatch(rf"D:P?(?:AI)?(?:\(A;(?:OI|CI|ID)*;FA;;;{trusted}\))+", acl.value):
            raise OSError
    finally:
        ctypes.windll.kernel32.LocalFree(acl)
        ctypes.windll.kernel32.LocalFree(sid)


def _private(path: Path, *, directory: bool = False) -> bool:
    exists = data_migration._check(path, directory=directory, private=True)
    if exists and os.name == "nt":
        _windows_private(path)
    return exists


def _folder(*, create: bool) -> Path | None:
    root = settings.config_dir()
    if not root.is_absolute() or str(root).startswith(("//", "\\\\")) or ".." in root.parts:
        raise ValueError
    if os.name == "nt":
        import ctypes

        if ctypes.windll.kernel32.GetDriveTypeW(root.anchor) not in (2, 3, 6):  # removable, fixed or RAM
            raise ValueError
    for parent in reversed(root.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if create:
                raise
            return None
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
        if os.name != "nt" and (info.st_uid not in (0, os.geteuid())
                                or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            raise ValueError
    if not data_migration._check(root, directory=True):
        if not create:
            return None
        _mkdir(root)
        if not data_migration._check(root, directory=True):
            raise ValueError
    folder = root / "local-pairing"
    if not _private(folder, directory=True):
        if not create:
            return None
        _mkdir(folder)
        if not _private(folder, directory=True):
            raise ValueError
    return folder


@contextmanager
def _locked() -> Iterator[Path]:
    folder = _folder(create=True)
    if folder is None:
        raise OSError
    path = folder / "pairs.lock"
    _private(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + 10
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise OSError
            time.sleep(0.02)
        if not _private(path) or not os.path.samestat(path.lstat(), os.fstat(fd)):
            raise OSError
        yield folder
    finally:
        os.close(fd)


def _save(path: Path, raw: bytes, *, replace: bool = False) -> None:
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            if not _private(temporary) or not os.path.samestat(temporary.lstat(), os.fstat(fd)):
                raise OSError
            output.write(raw)
            output.flush()
            os.fsync(fd)
        if replace:
            _private(path)
            os.replace(temporary, path)
        elif os.name == "nt":
            temporary.rename(path)
        else:
            os.link(temporary, path)  # Never replace an existing identity, even on first use.
    finally:
        temporary.unlink(missing_ok=True)


def _read(path: Path, limit: int) -> bytes | None:
    if not _private(path):
        return None
    return data_migration._read(path, limit=limit, private=True)


def _patiently(work: Callable[[], T]) -> T:
    """On Windows a file cannot be opened while it is replaced, nor replaced while somebody reads it, and one that was replaced since it
    was opened is refused. Not on the event loop."""
    from .. import accounts

    for pause in () if accounts._on_a_loop() else accounts.BUSY_WAITS:
        try:
            return work()
        except (PermissionError, ConfigError):
            time.sleep(pause)
    return work()


def _load(folder: Path | None) -> dict:
    raw = None if folder is None else _patiently(lambda: _read(folder / "pairs.json", _LIMIT))
    if raw is None:
        return {"port": 0, "address": "", "inbound": [], "outbound": []}
    data = _DIRECT_DECODER.decode(raw.decode("utf-8"))
    _validate(data)
    for direction in ("inbound", "outbound"):
        data[direction] = [_Row(row) for row in data[direction]]
    return data


@_safe
def read() -> dict:
    return _load(_folder(create=False))


@_safe
def mutate(edit: Callable[[dict], T]) -> T:
    with _locked() as folder:
        data = _load(folder)
        result = edit(data)
        _validate(data)
        raw = (json.dumps(data) + "\n").encode()
        if len(raw) > _LIMIT:
            raise ValueError
        _patiently(lambda: _save(folder / "pairs.json", raw, replace=True))
        return result


def _generate() -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Neura device")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    return cert.public_bytes(pem) + key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


@_safe
def identity() -> tuple[ssl.SSLContext, str]:
    """Keep an independent checksum so a missing or substituted bundle never silently rotates a pin."""
    with _locked() as folder:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes

        bundle = folder / "identity.pem"
        marker = folder / "identity.sha256"
        raw = _read(bundle, 16384)
        checksum = _read(marker, 64)
        if raw is None and checksum is None and not _load(folder)["inbound"]:
            raw = _generate()
            checksum = hashlib.sha256(raw).hexdigest().encode()
            _save(bundle, raw)
            _save(marker, checksum)
        if not raw or hashlib.sha256(raw).hexdigest().encode() != checksum:
            raise ValueError
        cert = x509.load_pem_x509_certificate(raw)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(bundle, password=b"")
        return context, cert.fingerprint(hashes.SHA256()).hex()
