"""Withdrawn Windows controls. Only synthetic tray children, firewall reports and notifications."""

from __future__ import annotations

import subprocess
import sys
import threading
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import qwen_proxy
from qwen_proxy import tray, tray_firewall, tray_process
from test_tray_menu import Icon, Item, Menu, pump
from test_windows_window import _RUNNING, _window_icons, collect_tk, enabled, ui

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
_YES = "Yes, update port access"


@dataclass(frozen=True)
class Report:
    state: str
    message: str
    proposal: str = ""


_MISSING = Report("missing", "A firewall rule is missing.", "TCP port 8134 on 10.77.0.5\n" + "Scope and risks. " * 180)
_OK = Report("ok", "Rule found.")


@pytest.fixture
def check(monkeypatch, ui):
    api = SimpleNamespace(inspect=Mock(return_value=_MISSING), apply=Mock(return_value=_OK))
    monkeypatch.setattr(qwen_proxy, "windows_firewall", api, raising=False)
    monkeypatch.setitem(sys.modules, "qwen_proxy.windows_firewall", api)
    app = ui.controller
    app.process = tray_process.ProxyProcess()
    app.process._status = app.view.snapshot
    app.process._proc = Mock(spec=subprocess.Popen, pid=22669)
    app.process._proc.poll.return_value = None
    app.icon = Mock()
    return api


def settle(ui):
    pump(ui.pump, lambda: not ui.firewall.pending and ui.firewall.report is not None)


def controls(ui):
    assert ui.dialog and ui.dialog["background"] == "#12121c"
    return {str(item["text"]): item for item in ui.dialog.winfo_children() if isinstance(item, ui.ttk.Button)}


def visible(ui, monkeypatch):
    # The root is still withdrawn, and Toplevel.deiconify and grab_set are stubs.
    monkeypatch.setattr(ui.root, "winfo_viewable", lambda: True)
    monkeypatch.setattr(ui.root, "state", lambda: "normal")


@pytest.mark.parametrize("ui", ["normal", "compact"], indirect=True)
def test_once_per_issue_then_review_and_apply(ui, check, monkeypatch):
    app = ui.controller
    settle(ui)
    check.inspect.assert_called_once_with("10.77.0.5/24", 8134, 22669)
    assert ui.firewall_row.grid_info() and not ui.dialog and not ui.remote.get()
    assert "missing" in ui.firewall_status["text"] and ui.review["text"] == "Review…"
    app.icon.notify.assert_called_once()
    assert not any(token in str(app.icon.notify.call_args) for token in ("8134", "22669", "10.77", "Scope"))
    ui.root.focus_force.assert_not_called()
    ui.root.deiconify.assert_not_called()
    visible(ui, monkeypatch)
    ui.pump()
    buttons = controls(ui)
    assert str(buttons["No"]["default"]) == "active" and ui.dialog.bind("<Escape>")
    _window_icons(ui.dialog)
    assert ui.dialog.winfo_reqheight() <= ui.root.winfo_screenheight() - ui.px(80)
    assert ui.dialog.winfo_reqwidth() <= ui.px(580)
    text = next(child for item in ui.dialog.winfo_children() for child in item.winfo_children()
                if isinstance(child, ui.tk.Text))
    assert text.get("1.0", "end-1c") == _MISSING.proposal and text["state"] == "disabled"
    assert text.bind("<Tab>") and text.bind("<Shift-Tab>")
    buttons["No"].invoke()
    ui.recheck.invoke()
    settle(ui)
    assert check.inspect.call_count == 2 and not ui.dialog and app.icon.notify.call_count == 1
    ui.network.winfo_children()[1].invoke()
    if ui.compact:
        assert ui.root.winfo_reqheight() <= ui.px(520)
    assert ui.wireguard.grid_info() and ui.root.winfo_reqwidth() <= ui.px(620)
    ui.review.invoke()
    ui.dialog.tk.call(ui.dialog.protocol("WM_DELETE_WINDOW"))
    assert not ui.dialog and not check.apply.called
    ui.review.invoke()
    controls(ui)[_YES].invoke()
    settle(ui)
    check.apply.assert_called_once_with(_MISSING, confirm=True, live=ui.firewall.target.live)
    assert check.apply.call_args.args[0] is _MISSING and ui.firewall.report is _OK and not ui.dialog
    ui.recheck.invoke()
    settle(ui)
    assert ui.dialog and app.icon.notify.call_count == 2


@pytest.mark.parametrize("state", ["blocked", "waiting", "unknown", "off", "ok"])
def test_no_override(ui, check, state, monkeypatch):
    visible(ui, monkeypatch)
    check.inspect.return_value = Report(state, "Read-only details", "must not be actionable")
    ui.controller.icon.notify.side_effect = RuntimeError("notification disabled")
    ui.network.winfo_children()[1].invoke()
    settle(ui)
    assert not ui.dialog and ui.review["text"] == "Details…" and "missing" not in ui.firewall_status["text"]
    assert ui.controller.icon.notify.call_count == int(state == "blocked")
    ui.review.invoke()
    assert set(controls(ui)) == {"Close"}
    controls(ui)["Close"].invoke()
    assert not check.apply.called


def test_the_row_says_why_and_details_open_the_manager(ui, check, monkeypatch):
    visible(ui, monkeypatch)
    report = tray_firewall.Firewall()
    assert report.words()[0] == "Checking the firewall…"
    check.inspect.return_value = SimpleNamespace(state="unknown", message="The rule “Office” may block this port.", proposal="", next="Look at it.")
    settle(ui)
    assert ui.firewall_row.grid_info() and "could not be checked" in ui.firewall_status["text"]
    assert ui.firewall_reason["text"] == "The rule “Office” may block this port. Look at it." and ui.firewall_reason.grid_info()
    ui.review.invoke()
    assert "may block" in " ".join(str(child["text"]) for child in ui.dialog.winfo_children() if "text" in child.keys())
    controls(ui)["Close"].invoke()
    ui.controller.view = replace(ui.controller.view, ports=True)
    ui.controller.process._status = ui.controller.view.snapshot
    ui.refresh()
    ui.review.invoke()
    assert not ui.dialog and ui.controller.submit.call_args.args == ("open:Ports",)
    assert ui.controller.view.browser_url("open:Ports") == "http://127.0.0.1:8134/ui#ports/wireguard"
    # A missing rule is still answered here, with the manager on or off.
    check.inspect.return_value = _MISSING
    ui.recheck.invoke()
    settle(ui)
    ui.pump()
    assert ui.dialog and _YES in controls(ui)


def test_the_switch_waits_for_the_worker(ui, check):
    box = ui.buttons["ports"]
    assert str(box["text"]) == "Ports and firewall manager" and box.instate(["disabled", "!selected"])
    ui.controller.view = replace(ui.controller.view, ports=False)
    ui.refresh()
    assert box.instate(["!disabled", "!selected"])
    box.invoke()
    assert box.instate(["!selected"]) and ui.controller.submit.call_args.args == ("ports",)
    ui.controller.view = replace(ui.controller.view, ports=True)
    ui.refresh()
    assert box.instate(["selected"])


def test_skip_non_owned_non_local_or_disabled(ui, check):
    app = ui.controller
    view, owner = app.view, app.process
    for changes in ({"wireguard": ""}, {"wireguard": "garbage"}, {"state": "external"}, {"state": "stopped"},
                    {"url": None}, {"url": "http://10.77.0.5:8134/ui"}, {"origin": "http://127.0.0.1:80"}):
        snapshot = owner._status = replace(_RUNNING, **changes)
        app.view = replace(view, snapshot=snapshot, links=(("Dashboard", snapshot.url),))
        ui.pump()
        assert not ui.firewall.target and not ui.firewall.pending
    owner._status = view.snapshot
    app.view = replace(view, links=())
    ui.pump()
    assert not ui.firewall.target
    app.view = view
    for name, value in (("_closed", True), ("_external", object()), ("_command", ["other"]), ("_proc", None),
                        ("_status", replace(view.snapshot))):
        old = getattr(owner, name)
        setattr(owner, name, value)
        ui.pump()
        assert not ui.firewall.target
        setattr(owner, name, old)
    app.process = SimpleNamespace(owned_child=Mock(return_value=owner._proc))
    ui.pump()
    assert not ui.firewall.target and not check.inspect.called


@pytest.mark.parametrize("change", ["crash", "child", "snapshot", "restart", "quit", "minimized", "hidden"])
def test_yes_revalidates_even_before_next_poll(ui, check, change, monkeypatch):
    visible(ui, monkeypatch)
    settle(ui)
    app = ui.controller
    if change == "minimized":
        monkeypatch.setattr(ui.root, "state", lambda: "iconic")
    elif change == "hidden":
        monkeypatch.setattr(ui.root, "winfo_viewable", lambda: False)
    elif change == "crash":
        app.process._proc.poll.return_value = 1
    elif change == "child":
        app.process._proc = Mock(spec=subprocess.Popen, pid=22669)
        app.process._proc.poll.return_value = None
    elif change == "snapshot":
        app.view = replace(app.view, snapshot=replace(app.view.snapshot))
    else:
        app.busy = change
    controls(ui)[_YES].invoke()
    assert not ui.firewall.pending and not ui.dialog and not check.apply.called


def test_late_check_and_shutdown(ui, check):
    entered, release = threading.Event(), threading.Event()

    def slow(*args):
        entered.set()
        release.wait(3)
        return _MISSING

    check.inspect.side_effect = slow
    ui.pump()
    try:
        assert entered.wait(1) and ui.firewall.pending and enabled(ui.buttons["stop"])
        ui._recheck()
        ui.controller.busy = "restart"
        ui.refresh()
        assert not ui.firewall.target
        ui.controller.busy = ""
        ui.controller.view = replace(ui.controller.view, snapshot=replace(_RUNNING))
        ui.controller.process._status = ui.controller.view.snapshot
        ui.pump()
        check.inspect.assert_called_once()
        check.inspect.side_effect = None
        check.inspect.return_value = _OK
    finally:
        release.set()
    settle(ui)
    assert ui.firewall.report is _OK and not ui.controller.icon.notify.called
    assert check.inspect.call_count == 2
    ui.destroy()
    ui.pump()
    assert ui.firewall.target is None


@pytest.mark.parametrize("restart", [True, False])
def test_apply_is_async_and_its_result_belongs_to_one_child(ui, check, monkeypatch, restart):
    entered, release = threading.Event(), threading.Event()
    declined = Report("unknown", "Administrator approval cancelled. No firewall change made.")

    def slow(report, *, confirm, live):
        if threading.current_thread() is not threading.main_thread() and confirm and report is _MISSING and live():
            entered.set()
        release.wait(3)
        return declined

    visible(ui, monkeypatch)
    settle(ui)
    target = ui.firewall.target
    check.apply.side_effect = slow
    controls(ui)[_YES].invoke()
    try:
        assert entered.wait(1) and ui.firewall.pending and not ui.dialog
        assert enabled(ui.buttons["stop"]) and not enabled(ui.recheck)
        if restart:
            app = ui.controller
            app.view = replace(app.view, snapshot=replace(_RUNNING))
            app.process._status = app.view.snapshot
            app.process._proc = Mock(spec=subprocess.Popen, pid=52345)
            app.process._proc.poll.return_value = None
            check.inspect.return_value = _OK
        ui.pump()
        assert check.inspect.call_count == 1
    finally:
        release.set()
    settle(ui)
    check.apply.assert_called_once_with(_MISSING, confirm=True, live=target.live)
    assert target.live() is not restart
    if restart:
        assert ui.firewall.report is _OK and "cancelled" not in ui.firewall_status["text"]
    else:
        assert ui.firewall_status["text"] == declined.message and not ui.dialog


def test_tick_failure_periodic_retry_and_visible_prompt(ui, check, monkeypatch):
    app = tray._Tray(SimpleNamespace(Icon=Icon, Menu=Menu, MenuItem=Item))
    app.view, app.process = ui.controller.view, ui.controller.process
    app.busy, app.window, ui.controller = "", ui, app
    app.icon.visible = True
    app.icon.notify = Mock()
    app.ready.set()
    app.worker = Mock(is_alive=lambda: True)
    now = 1.0
    monkeypatch.setattr(tray_firewall, "time", SimpleNamespace(monotonic=lambda: now))
    check.inspect.side_effect = [OSError("PRIVATE"), _MISSING]
    pump(app.tick, lambda: not ui.firewall.pending)
    assert not app.failure and not app.icon.notify.called and "could not be checked" in ui.firewall_status["text"]
    assert "PRIVATE" not in ui.firewall_status["text"]
    now += 60
    app.tick()
    check.inspect.assert_called_once()
    now += tray_firewall._INTERVAL
    visible(ui, monkeypatch)
    pump(app.tick, lambda: ui.dialog is not None)
    app.icon.notify.assert_called_once()
    app.submit("restart")
    assert not ui.dialog and not app.failure and not check.apply.called
