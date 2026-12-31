"""Windows window's single outstanding firewall operation. Never hold up the tray worker."""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .tray_process import ProxyProcess, ProxyStatus
from .wireguard import interface

_INTERVAL = 300.0


@dataclass(frozen=True)
class _Target:
    owner: ProxyProcess
    snapshot: ProxyStatus
    child: subprocess.Popen
    pid: int
    port: int
    cancelled: threading.Event = field(default_factory=threading.Event)

    def live(self):
        return (self.child.pid == self.pid and self.owner.owned_child(self.snapshot) is self.child
                and not self.cancelled.is_set())


def _target(app):
    view = app.view
    if (sys.platform != "win32" or app.closing or app.busy in ("start", "stop", "restart", "quit", "install")
            or view.state != "running" or not view.snapshot.wireguard):
        return None
    owner = getattr(app, "process", None)
    if not isinstance(owner, ProxyProcess) or not view.browser_url("open:WireGuard settings"):
        return None
    child = owner.owned_child(view.snapshot)
    if child is None or type(child.pid) is not int or child.pid <= 0 or interface(view.snapshot.wireguard) is None:
        return None
    return _Target(owner, view.snapshot, child, child.pid, urlsplit(view.url).port)


def _run(target, confirmed, results):
    report = None
    try:
        from . import windows_firewall

        if target.live():
            if confirmed is None:
                report = windows_firewall.inspect(target.snapshot.wireguard, target.port, target.pid)
            else:
                report = windows_firewall.apply(confirmed, confirm=True, live=target.live)
    except Exception:
        pass  # Never surface exception text, paths or tool output.
    results.put((target, report))


class Firewall:
    def __init__(self):
        self.target = self.report = self.issue = self.reviewed = None
        self.pending = self.approved = self.show_result = False
        self.next_check = 0.0
        self.results = queue.SimpleQueue()

    def clear(self):
        if self.target:
            self.target.cancelled.set()
        self.target = self.report = None
        self.approved = self.show_result = False
        self.next_check = 0.0

    def sync(self, app):
        old = self.target
        try:
            if (old and app.view.snapshot is old.snapshot and app.process is old.owner
                    and not app.closing and app.busy not in ("start", "stop", "restart", "quit", "install")
                    and app.view.browser_url("open:WireGuard settings") and old.live()):
                return False
            self.clear()
            self.target = _target(app)
        except Exception:
            self.clear()
        return self.target is not old

    @property
    def actionable(self):
        return bool(self.report and self.report.state == "missing" and self.report.proposal.strip())

    @property
    def prompt(self):
        return self.actionable and self.issue != self.reviewed

    def start(self, app, *, confirmed=None, manual=False):
        if self.sync(app) or not self.target or self.pending or app.busy:
            return
        if confirmed is not None and (confirmed is not self.report or not self.actionable):
            return
        self.approved = confirmed is not None
        self.show_result = self.approved or manual
        self.report = None
        self.pending = True
        try:
            threading.Thread(target=_run, args=(self.target, confirmed, self.results),
                             name="tray-firewall", daemon=True).start()
        except Exception:
            self.results.put((self.target, None))

    def tick(self, app, *, reviewing=False):
        changed = self.sync(app)
        if self.pending and not self.results.empty():
            target, report = self.results.get_nowait()
            self.pending = False
            changed = True
            if target is self.target:
                self.next_check = time.monotonic() + _INTERVAL
                self.report = report
                if report:
                    self._notify(app)
        if (self.target and not self.pending and not app.busy and not reviewing
                and time.monotonic() >= self.next_check):
            self.start(app)
            changed = True
        return changed

    def _notify(self, app):
        state = self.report.state
        if state == "ok":
            self.issue = self.reviewed = None
        if not self.actionable and state != "blocked":
            return
        issue = self.target.snapshot.wireguard, self.target.port, state, self.report.proposal
        if issue == self.issue:
            return
        self.issue = issue
        self.reviewed = None
        message = ("Windows Firewall may prevent WireGuard access. Open Neura to review a proposed rule."
                   if self.prompt else "Windows Firewall restricts WireGuard access. Open Neura for details.")
        with suppress(Exception):  # Notifications can be disabled or unavailable.
            app.icon.notify(message, "Neura")
