"""What an ordinary user may read of Windows about its firewall and its ports. Nothing here starts a program or changes anything.

Public API: Adapter, Socket, adapters, sockets, connected, categories, Programs, sids, package_of, rules, profile, service_running, title.
"""

from __future__ import annotations

import ctypes
import ipaddress
import re
import socket
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .rules import Rule, parse

__all__ = ["Adapter", "Socket", "adapters", "sockets", "connected", "categories", "Programs", "sids", "package_of", "rules", "profile",
           "service_running", "title"]

POLICY = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy"
GROUP = r"SOFTWARE\Policies\Microsoft\WindowsFirewall"
STORES = {"local": POLICY + r"\FirewallRules", "group": GROUP + r"\FirewallRules", "mdm": POLICY + r"\Mdm\FirewallRules"}
# The registry calls the private profile "standard", and a policy may use either name.
PROFILES = {"Public": ("PublicProfile",), "Private": ("StandardProfile", "PrivateProfile"), "Domain": ("DomainProfile",)}
PROFILE_VALUES = ("EnableFirewall", "DefaultInboundAction", "DoNotAllowExceptions", "AllowLocalPolicyMerge", "DisabledInterfaces")

_TUNNEL = 53  # IF_TYPE_PROP_VIRTUAL: WireGuard's own driver, and Wintun of the other apps


@dataclass(frozen=True)
class Adapter:
    guid: str
    name: str
    description: str
    kind: int
    physical: bool
    addresses: tuple[tuple[str, int], ...]  # with the length of the prefix

    @property
    def tunnel(self) -> bool:
        return self.kind == _TUNNEL and not self.physical

    def network(self, address: str) -> str:
        return next((str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False)) for ip, prefix in self.addresses if ip == address), "")


@dataclass(frozen=True)
class Socket:
    address: str
    port: int
    pid: int


# ---------------------------------------------------------------------------
# Adapters


class _SockAddr(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("size", ctypes.c_int)]


class _Unicast(ctypes.Structure):
    pass


class _Row(ctypes.Structure):
    pass


_Unicast._fields_ = [("alignment", ctypes.c_uint64), ("next", ctypes.POINTER(_Unicast)), ("address", _SockAddr),
                     ("prefix_origin", ctypes.c_int), ("suffix_origin", ctypes.c_int), ("dad", ctypes.c_int),
                     ("valid", ctypes.c_uint32), ("preferred", ctypes.c_uint32), ("lease", ctypes.c_uint32), ("prefix", ctypes.c_uint8)]
_Row._fields_ = [("alignment", ctypes.c_uint64), ("next", ctypes.POINTER(_Row)), ("id", ctypes.c_char_p),
                 ("first", ctypes.POINTER(_Unicast)), ("anycast", ctypes.c_void_p), ("multicast", ctypes.c_void_p),
                 ("dns", ctypes.c_void_p), ("suffix", ctypes.c_void_p), ("description", ctypes.c_wchar_p), ("name", ctypes.c_wchar_p),
                 ("physical", ctypes.c_ubyte * 8), ("length", ctypes.c_uint32), ("flags", ctypes.c_uint32), ("mtu", ctypes.c_uint32),
                 ("kind", ctypes.c_uint32), ("status", ctypes.c_uint32)]


def adapters() -> list[Adapter]:
    """The ones that are up, without loopback. Raises OSError."""
    size = ctypes.c_uint32(32768)
    for _ in range(4):
        buffer = ctypes.create_string_buffer(size.value)
        error = ctypes.WinDLL("iphlpapi").GetAdaptersAddresses(socket.AF_UNSPEC, 0xE, None, buffer, ctypes.byref(size))
        if error != 111:  # ERROR_BUFFER_OVERFLOW
            break
    if error:
        raise OSError(error, "GetAdaptersAddresses")
    found, row = [], ctypes.cast(buffer, ctypes.POINTER(_Row))
    while row:
        item, row = row.contents, row.contents.next
        if item.status != 1 or item.kind == 24:  # IfOperStatusUp, IF_TYPE_SOFTWARE_LOOPBACK
            continue
        addresses, entry = [], item.first
        while entry:
            one, entry = entry.contents, entry.contents.next
            data, dad = one.address.data, one.dad
            family = ctypes.c_ushort.from_address(data).value if data else 0
            if dad == 4 and family in (socket.AF_INET, socket.AF_INET6):  # IpDadStatePreferred
                start, length = (4, 4) if family == socket.AF_INET else (8, 16)
                addresses.append((socket.inet_ntop(family, ctypes.string_at(data + start, length)), one.prefix))
        found.append(Adapter(item.id.decode("ascii", "replace"), item.name or "", item.description or "", item.kind, item.length > 0,
                             tuple(addresses)))
    return found


# ---------------------------------------------------------------------------
# Sockets


def _table(family: int, kind: int) -> list[Any]:
    """The TCP rows, each with local, port, remote, remote_port, state and pid; the ports as the network sends them."""
    dword = ctypes.c_uint32
    if family == socket.AF_INET:
        layout = [("state", dword), ("local", ctypes.c_ubyte * 4), ("port", dword), ("remote", ctypes.c_ubyte * 4), ("remote_port", dword),
                  ("pid", dword)]
    else:
        layout = [("local", ctypes.c_ubyte * 16), ("scope", dword), ("port", dword), ("remote", ctypes.c_ubyte * 16),
                  ("remote_scope", dword), ("remote_port", dword), ("state", dword), ("pid", dword)]
    row = type("Row", (ctypes.Structure,), {"_fields_": layout})
    read, size = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable, dword(16384)
    for _ in range(6):  # the table can grow between two calls
        table = ctypes.create_string_buffer(max(size.value, 4))
        error = read(table, ctypes.byref(size), False, family, kind, 0)
        if error != 122:  # ERROR_INSUFFICIENT_BUFFER
            break
    if error:
        raise OSError(error, "GetExtendedTcpTable")
    return list((row * dword.from_buffer(table).value).from_buffer(table, 4))


def sockets() -> list[Socket]:
    """Every TCP port that is listened on. Raises OSError."""
    return [Socket(socket.inet_ntop(family, bytes(row.local)), socket.ntohs(row.port & 0xFFFF), row.pid)
            for family in (socket.AF_INET, socket.AF_INET6) for row in _table(family, 3)]  # TCP_TABLE_OWNER_PID_LISTENER


def connected(port: int) -> bool:
    """Whether another device is connected to this port now."""
    with suppress(OSError):
        for family in (socket.AF_INET, socket.AF_INET6):
            for row in _table(family, 4):  # TCP_TABLE_OWNER_PID_CONNECTIONS
                if (socket.ntohs(row.port & 0xFFFF) == port and row.state == 5  # MIB_TCP_STATE_ESTAB
                        and not ipaddress.ip_address(bytes(row.remote)).is_loopback):
                    return True
    return False


# ---------------------------------------------------------------------------
# Programs


class _Entry(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("usage", ctypes.c_uint32), ("pid", ctypes.c_uint32), ("heap", ctypes.c_void_p),
                ("module", ctypes.c_uint32), ("threads", ctypes.c_uint32), ("parent", ctypes.c_uint32), ("priority", ctypes.c_int32),
                ("flags", ctypes.c_uint32), ("name", ctypes.c_wchar * 260)]


class _Service(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar_p), ("title", ctypes.c_wchar_p),
                *((field, ctypes.c_uint32) for field in ("kind", "state", "controls", "exit", "specific", "check", "wait", "pid", "flags"))]


def _kernel() -> Any:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    return kernel


def _opened(pid: int, use: Callable[[Any, Any], Any]) -> Any:
    """``use`` with a handle that may only ask what the process is; None when Windows refuses that."""
    kernel = _kernel()
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        return use(kernel, ctypes.c_void_p(handle))
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def _image(pid: int) -> str | None:
    """The file of a program that an ordinary user may not open, such as one that runs as an administrator: SystemProcessIdInformation
    tells it for every process, with the device instead of the drive letter."""

    class Query(ctypes.Structure):
        _fields_ = [("pid", ctypes.c_size_t), ("length", ctypes.c_ushort), ("size", ctypes.c_ushort), ("text", ctypes.c_void_p)]

    text = ctypes.create_unicode_buffer(32760)
    query = Query(pid, 0, 65520, ctypes.addressof(text))
    if ctypes.WinDLL("ntdll").NtQuerySystemInformation(88, ctypes.byref(query), ctypes.sizeof(query), None):
        return None
    image, kernel, device = text.value, _kernel(), ctypes.create_unicode_buffer(1024)
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZAB":
        if kernel.QueryDosDeviceW(letter + ":", device, 1024) and image.casefold().startswith(device.value.casefold() + "\\"):
            return f"{letter}:{image[len(device.value):]}"
    return None


class Programs:
    """The programs and services at one moment."""

    def __init__(self) -> None:
        self.names: dict[int, str] = {}
        self.services: dict[int, frozenset[str]] = {}
        self.titles: dict[int, list[str]] = {}
        with suppress(OSError):
            self._read_names()
        with suppress(OSError):
            self._read_services()

    def _read_names(self) -> None:
        kernel = _kernel()
        snapshot = ctypes.c_void_p(kernel.CreateToolhelp32Snapshot(2, 0))  # TH32CS_SNAPPROCESS
        if snapshot.value in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = _Entry(size=ctypes.sizeof(_Entry))
            more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                self.names[entry.pid] = entry.name
                more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            kernel.CloseHandle(snapshot)

    def _read_services(self) -> None:
        api = ctypes.WinDLL("advapi32", use_last_error=True)
        api.OpenSCManagerW.restype = ctypes.c_void_p
        manager = api.OpenSCManagerW(None, None, 4)  # SC_MANAGER_ENUMERATE_SERVICE
        if not manager:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            size, needed, count = 65536, ctypes.c_uint32(), ctypes.c_uint32()
            for _ in range(4):
                buffer = ctypes.create_string_buffer(size)
                resume = ctypes.c_uint32(0)
                # SC_ENUM_PROCESS_INFO, SERVICE_WIN32, SERVICE_ACTIVE
                if api.EnumServicesStatusExW(ctypes.c_void_p(manager), 0, 0x30, 1, buffer, size, ctypes.byref(needed),
                                             ctypes.byref(count), ctypes.byref(resume), None):
                    break
                size += needed.value + 4096
            else:
                raise ctypes.WinError(ctypes.get_last_error())
            for row in (_Service * count.value).from_buffer(buffer):
                self.services[row.pid] = self.services.get(row.pid, frozenset()) | {row.name.casefold()}
                self.titles.setdefault(row.pid, []).append(row.title or row.name)
        finally:
            api.CloseServiceHandle(ctypes.c_void_p(manager))

    @staticmethod
    def path(pid: int) -> str | None:
        """None: Windows does not tell."""
        if pid == 4:
            return "System"

        def read(kernel: Any, handle: Any) -> str | None:
            text, size = ctypes.create_unicode_buffer(32768), ctypes.c_uint32(32768)
            return text.value if kernel.QueryFullProcessImageNameW(handle, 0, text, ctypes.byref(size)) else None

        return _opened(pid, read) or _image(pid)

    @staticmethod
    def started(pid: int) -> int:
        def read(kernel: Any, handle: Any) -> int:
            times = [ctypes.c_uint64() for _ in range(4)]
            return times[0].value if kernel.GetProcessTimes(handle, *map(ctypes.byref, times)) else 0

        return _opened(pid, read) or 0


def sids(pid: int) -> frozenset[str] | None:
    """Who runs a program: the user and the groups that count. None: Windows does not tell."""
    api = ctypes.WinDLL("advapi32", use_last_error=True)

    class Group(ctypes.Structure):
        _fields_ = [("sid", ctypes.c_void_p), ("attributes", ctypes.c_uint32)]

    def text(kernel: Any, sid: int) -> str:
        out = ctypes.c_wchar_p()
        if not api.ConvertSidToStringSidW(ctypes.c_void_p(sid), ctypes.byref(out)):
            return ""
        value = out.value or ""
        kernel.LocalFree(out)
        return value

    def read(kernel: Any, handle: Any) -> frozenset[str] | None:
        token = ctypes.c_void_p()
        if not api.OpenProcessToken(handle, 8, ctypes.byref(token)):  # TOKEN_QUERY
            return None
        try:
            found = set()
            for what in (1, 2):  # TokenUser, TokenGroups
                size = ctypes.c_uint32()
                api.GetTokenInformation(token, what, None, 0, ctypes.byref(size))
                buffer = ctypes.create_string_buffer(size.value)
                if not api.GetTokenInformation(token, what, buffer, size, ctypes.byref(size)):
                    return None
                if what == 1:
                    found.add(text(kernel, Group.from_buffer(buffer).sid))
                    continue
                start = ctypes.sizeof(ctypes.c_void_p)
                for row in (Group * ctypes.c_uint32.from_buffer(buffer).value).from_buffer(buffer, start):
                    if row.attributes & 4 and not row.attributes & 0x10:  # enabled, not "deny only"
                        found.add(text(kernel, row.sid))
            return frozenset(found - {""})
        finally:
            kernel.CloseHandle(token)

    return _opened(pid, read)


def package_of(program: str) -> str:
    """The family of a Store app, from its folder: Name_1.2.3.4_x64__publisher is Name_publisher."""
    match = re.search(r"\\WindowsApps\\([^\\_]+)_[^\\]*__([a-z0-9]+)\\", program, re.I)
    return f"{match[1]}_{match[2]}" if match else ""


# ---------------------------------------------------------------------------
# Networks


class _Guid(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_ubyte * 16)]


def _guid(text: str) -> _Guid:
    import uuid

    return _Guid.from_buffer_copy(uuid.UUID(text).bytes_le)


def _call(pointer: Any, index: int, *arguments: Any) -> int:
    """A method of a COM object by its place in the table; the first seven are those of IDispatch."""
    table = ctypes.cast(ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    kinds = [type(argument) if isinstance(argument, ctypes._SimpleCData) else ctypes.c_void_p for argument in arguments]
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *kinds)(table[index])(pointer, *arguments)


def categories() -> dict[str, str]:
    """Adapter id (lower case) to Public, Private or Domain. One that is missing has no known network: Windows treats it as public."""
    import uuid

    ole, found = ctypes.WinDLL("ole32"), {}
    started = ole.CoInitializeEx(None, 0)
    if started < 0 and started != -2147417850:  # RPC_E_CHANGED_MODE: this thread has COM already
        raise OSError("CoInitializeEx")
    held = []

    def got(pointer: Any) -> Any:
        held.append(pointer)
        return pointer

    try:
        manager = ctypes.c_void_p()
        if ole.CoCreateInstance(ctypes.byref(_guid("DCB00C01-570F-4A9B-8D69-199FDBA5723B")), None, 0x17,
                                ctypes.byref(_guid("DCB00000-570F-4A9B-8D69-199FDBA5723B")), ctypes.byref(manager)) < 0:
            raise OSError("NetworkListManager")
        rows = ctypes.c_void_p()
        if _call(got(manager), 9, ctypes.byref(rows)) < 0:  # GetNetworkConnections
            raise OSError("GetNetworkConnections")
        got(rows)
        for _ in range(256):
            row, fetched = ctypes.c_void_p(), ctypes.c_uint32()
            if _call(rows, 8, ctypes.c_uint32(1), ctypes.byref(row), ctypes.byref(fetched)) != 0 or not fetched.value:  # Next
                break
            network, adapter, category = ctypes.c_void_p(), _Guid(), ctypes.c_int()
            if _call(got(row), 12, ctypes.byref(adapter)) >= 0 and _call(row, 7, ctypes.byref(network)) >= 0:  # GetAdapterId, GetNetwork
                if _call(got(network), 18, ctypes.byref(category)) >= 0:  # GetCategory
                    key = "{" + str(uuid.UUID(bytes_le=bytes(adapter.bytes))) + "}"
                    found[key] = {1: "Private", 2: "Domain"}.get(category.value, "Public")
        return found
    finally:
        for pointer in reversed(held):
            _call(pointer, 2)  # Release
        if started >= 0:
            ole.CoUninitialize()


# ---------------------------------------------------------------------------
# The firewall


def _values(path: str) -> dict[str, Any]:
    import winreg

    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path)
    except FileNotFoundError:
        return {}
    with key:
        return {name: value for name, value, _ in (winreg.EnumValue(key, i) for i in range(winreg.QueryInfoKey(key)[1]))}


def raw_rules() -> dict[str, dict[str, str]]:
    """The text of every rule by store and id. Raises OSError."""
    return {store: _values(path) for store, path in STORES.items()}


def parsed(raw: dict[str, dict[str, str]]) -> list[Rule]:
    return [rule for store, values in raw.items() for name, text in values.items() if (rule := parse(name, text, store)) is not None]


def rules() -> list[Rule]:
    return parsed(raw_rules())


def profile(name: str) -> dict[str, dict[str, Any]]:
    """What each store says about one profile; a policy wins over this computer's own."""
    found = {}
    for store, root in (("local", POLICY), ("mdm", POLICY + r"\Mdm"), ("group", GROUP)):
        found[store] = {key: value for folder in PROFILES[name] for key, value in _values(rf"{root}\{folder}").items()
                        if key in PROFILE_VALUES}
    return found


def service_running(name: str = "MpsSvc") -> bool | None:
    """Whether the firewall's own service runs; None: Windows does not tell."""
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.OpenSCManagerW.restype = api.OpenServiceW.restype = ctypes.c_void_p
    manager = api.OpenSCManagerW(None, None, 1)
    if not manager:
        return None
    service = None
    try:
        service = api.OpenServiceW(ctypes.c_void_p(manager), name, 4)  # SERVICE_QUERY_STATUS
        status = (ctypes.c_uint32 * 7)()
        if not service or not api.QueryServiceStatus(ctypes.c_void_p(service), status):
            return None
        return status[1] == 4  # SERVICE_RUNNING
    finally:
        for handle in (service, manager):
            if handle:
                api.CloseServiceHandle(ctypes.c_void_p(handle))


@lru_cache(maxsize=2048)
def title(text: str) -> str:
    """A name as Windows shows it. Its own rules only name a line of a file: @FirewallAPI.dll,-28502."""
    if sys.platform != "win32" or not text.startswith("@"):
        return text
    out = ctypes.create_unicode_buffer(1024)
    with suppress(OSError, AttributeError):
        if ctypes.WinDLL("shlwapi").SHLoadIndirectString(text, out, len(out), None) >= 0 and out.value:
            return out.value
    return text
