"""A Windows and a Mac with a firewall, for the tests of ``ports``. Nothing of the real system is read or changed.

``Windows.runas`` is the administrator: it does what the packet of our elevated script says, to the registry of the fake alone.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
from pathlib import PureWindowsPath
from types import SimpleNamespace

from qwen_proxy import tunnel, windows_firewall as fw
from qwen_proxy.ports import changes, doors, mac, neura, windows
from qwen_proxy.server import firewall_api

PROGRAM = r"C:\Program Files\Python\pythonw.exe"
ME, OTHER = "S-1-5-21-1111111111-2222222222-3333333333-1002", "S-1-5-21-1111111111-2222222222-3333333333-1005"
TUNNEL_ID, LAN_ID = "{01234567-1234-5678-90AB-AABBCCDDEEFF}", "{11234567-1234-5678-90AB-AABBCCDDEEFF}"
ADDRESS = "10.77.0.5/24"
ALLOW, BLOCK = "v2.33|Action=Allow|Active=TRUE|Dir=In|", "v2.33|Action=Block|Active=TRUE|Dir=In|"
PYTHON = ALLOW.replace("2.33", "2.10") + r"Protocol=6|Profile=Public|App=C:\tools\node.exe|Name=Node|Desc=Node|Defer=User|"


def packet(command: list[str]) -> dict:
    return json.loads(base64.b64decode(command[6], validate=True))


def platform(monkeypatch, name: str) -> None:
    import qwen_proxy.ports as ports

    for module in (ports, changes, doors, mac, neura, windows, fw, firewall_api):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform=name))


class Windows:
    def __init__(self, monkeypatch, port: int = 8090) -> None:
        platform(monkeypatch, "win32")
        self.port, self.pid = port, os.getpid()
        self.rules: dict[str, dict[str, str]] = {"local": {}, "group": {}, "mdm": {}}
        self.profile = {"local": {"EnableFirewall": 1}, "mdm": {}, "group": {}}
        self.adapters = [windows.Adapter(TUNNEL_ID, "Office 1", "WireGuard Tunnel", 53, False, (("10.77.0.5", 32),)),
                         windows.Adapter(LAN_ID, "Ethernet", "Ethernet", 6, True, (("192.168.1.20", 24),))]
        self.categories = {TUNNEL_ID.casefold(): "Public", LAN_ID.casefold(): "Private"}
        self.sockets = [windows.Socket("127.0.0.1", port, self.pid), windows.Socket("10.77.0.5", port, self.pid)]
        self.paths = {self.pid: PROGRAM, 4: "System", 5120: r"C:\tools\node.exe"}
        self.services: dict[int, frozenset[str]] = {}
        self.running, self.started, self.connected = True, 638281728050000000, False
        self.asked: list[dict] = []
        self.scripts: list[str] = []
        self.answer = 0          # the exit code of the administrator's script; 1223: the person said no
        self.meanwhile = None    # what happens while Windows asks
        self.twist = None        # what Windows makes of a rule besides what was asked
        fake = self

        class Programs:
            def __init__(self) -> None:
                self.names = {pid: PureWindowsPath(path).name for pid, path in fake.paths.items() if path}
                self.services = fake.services
                self.titles = {pid: sorted(names) for pid, names in fake.services.items()}

            path = staticmethod(lambda pid: fake.paths.get(pid))
            started = staticmethod(lambda pid: fake.started)

        for name, value in {
            "adapters": lambda: list(fake.adapters), "sockets": lambda: list(fake.sockets), "categories": lambda: dict(fake.categories),
            "raw_rules": lambda: {store: dict(found) for store, found in fake.rules.items()},
            "_values": lambda path: dict(next((fake.rules[store] for store, one in windows.STORES.items() if one == path), {})),
            "profile": lambda name: json.loads(json.dumps(fake.profile)), "service_running": lambda: fake.running,
            "sids": lambda pid: frozenset((ME, "S-1-5-32-545")) if pid not in fake.services else None,
            "connected": lambda port: fake.connected, "Programs": Programs, "title": lambda text: text,
        }.items():
            monkeypatch.setattr(windows, name, value)
        monkeypatch.setattr(tunnel, "has_address", lambda address: any(address in dict(one.addresses) for one in fake.adapters))
        monkeypatch.setattr(fw, "_system32", lambda: PureWindowsPath(r"C:\Windows\System32"))
        monkeypatch.setattr(fw, "_runas", self.runas)
        monkeypatch.setattr(fw, "subprocess", SimpleNamespace(run=self.read, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
                                                              list2cmdline=subprocess.list2cmdline))
        self.reads = 0

    # Windows PowerShell

    def snapshot(self, request: dict) -> bytes:
        mine = [s for s in self.sockets if (s.address, s.port, s.pid) == (request["ip"], request["port"], request["pid"])]
        adapter = next((a for a in self.adapters if request["ip"] in dict(a.addresses)), None)
        if not mine or adapter is None:
            return b'{"waiting":true}'
        return json.dumps({
            "endpoint": {"ip": request["ip"], "port": request["port"], "owner": request["pid"], "started": self.started, "adapter": adapter.guid,
                         "alias": adapter.name, "kind": adapter.kind, "profile": self.categories.get(adapter.guid.casefold(), "Public")},
            "running": self.running, "policy": self.profile, "rules": self.rules}).encode()

    def read(self, command: list[str], **options) -> SimpleNamespace:
        assert command[5] == fw._READ and options["timeout"] > 0
        self.reads += 1
        return SimpleNamespace(stdout=self.snapshot(packet(command)) + b"\r\n")

    def runas(self, command: list[str]) -> int:
        assert command[:5] == [r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
        request = packet(command)
        self.asked.append(request)
        self.scripts.append(command[5])
        if self.meanwhile:
            self.meanwhile()
        if self.answer:
            return self.answer
        local = self.rules["local"]
        if command[5] == fw._CREATE:
            if base64.b64encode(hashlib.sha256(self.snapshot(request)).digest()).decode() != request["digest"]:
                return 10
            guid = next(a.guid for a in self.adapters if a.name == request["alias"])
            address, _, prefix = request["remote"].partition("/")
            assert prefix == "24"
            local[request["name"]] = self._made(ALLOW + f"Protocol=6|Profile={request['profile']}|LPort={request['port']}|LA4={request['ip']}|"
                                                f"RA4={address}/255.255.255.0|IF={guid}|App={request['program']}|Name={request['name']}|")
            return 0
        assert command[5] == changes._CHANGE
        name, raw = request["rule"], local.get(request["rule"])
        if request["do"] == "block":
            if raw is not None:
                return 10
            local[name] = self._made(BLOCK + f"Protocol=6|LPort={request['port']}|App={request['program']}|Name={name}|")
            return 0
        if raw is None or base64.b64encode(hashlib.sha256(raw.encode()).digest()).decode() != request["digest"]:
            return 10
        if request["do"] == "remove":
            del local[name]
            return 0
        raw = "v2.33|" + raw.partition("|")[2]
        if request["do"] in ("on", "off"):
            raw = raw.replace("Active=TRUE", "Active=*").replace("Active=FALSE", "Active=*").replace("*", "TRUE" if request["do"] == "on" else "FALSE")
        else:
            kept = [part for part in raw.split("|") if not part.startswith(("RA4=", "RA6="))]
            new = []
            for one in request["remote"]:
                if one == "LocalSubnet":
                    new += ["RA4=LocalSubnet", "RA6=LocalSubnet"]
                elif one != "Any":
                    address, _, prefix = one.partition("/")
                    new.append(("RA6=" if ":" in one else "RA4=") + (f"{address}/255.255.255.0" if prefix == "24" else one))
            raw = "|".join(kept[:4] + new + kept[4:])
        local[name] = self._made(raw)
        return 0

    def _made(self, raw: str) -> str:
        return self.twist(raw) if self.twist else raw


class Mac:
    """socketfilterfw, lsof and the prompt of macOS."""

    def __init__(self, monkeypatch, port: int = 8090) -> None:
        platform(monkeypatch, "darwin")
        self.port, self.on, self.block_all = port, True, False
        self.python = "/opt/Python.app/Contents/MacOS/Python"
        self.apps: dict[str, bool] = {}
        self.listeners = [(os.getpid(), "Python", "127.0.0.1", port), (os.getpid(), "Python", "10.77.0.5", port), (700, "node", "*", 3000)]
        self.paths = {os.getpid(): self.python, 700: "/usr/local/bin/node"}
        self.says_no, self.asked = False, []
        self.meanwhile = None
        monkeypatch.setattr(mac, "_run", self.run)
        monkeypatch.setattr(mac, "path_of", self.paths.get)
        monkeypatch.setattr(tunnel, "has_address", lambda address: address == "10.77.0.5")

    def run(self, args: list[str], *, seconds: float = 10) -> SimpleNamespace:
        out, code, err = "", 0, ""
        if args[0] == mac._TOOL:
            out = {"--getglobalstate": "Firewall is enabled. (State = 1)" if self.on else "Firewall is disabled. (State = 0)",
                   "--getblockall": "Firewall is blocking all non-essential incoming connections." if self.block_all else
                   "Firewall has block all state set to disabled.",
                   "--getstealthmode": "Firewall stealth mode is off",
                   "--getallowsigned": "Automatically allow built-in signed software ENABLED.\nAutomatically allow downloaded signed software ENABLED.",
                   "--listapps": self._list(), "--getappblocked": self._blocked(args[-1])}[args[1]]
        elif args[0] == mac._LSOF:
            out = "".join(f"p{pid}\nc{name}\nf3\nn{address}:{port}\n" for pid, name, address, port in self.listeners)
        else:
            assert args[:3] == [mac._OSASCRIPT, "-e", mac._CHANGE]
            what, path, seen, until = args[3:]
            self.asked.append((what, path))
            assert until.isdigit() and path not in args[2]
            if self.meanwhile:
                self.meanwhile()
            if self.says_no:
                code, err = 1, "0:12: execution error: User canceled. (-128)"
            elif hashlib.sha256(self._blocked(path).encode()).hexdigest() != seen:
                code, err = 1, "0:12: execution error: The command exited with a non-zero status. (10)"
            elif what == "forget":
                self.apps.pop(path, None)
            else:
                self.apps[path] = what == "allow"
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    def _list(self) -> str:
        lines = [f"ALF: total number of apps = {len(self.apps)} \n"]
        for number, (path, allowed) in enumerate(self.apps.items(), 1):
            lines.append(f"{number} :  {path} \n \t ( {'Allow' if allowed else 'Block'} incoming connections ) \n")
        return "\n".join(lines)

    def _blocked(self, path: str) -> str:
        if path not in self.apps:
            return "The application is not part of the firewall"
        return f"Incoming connection to {path} is {'permitted' if self.apps[path] else 'blocked'}"
