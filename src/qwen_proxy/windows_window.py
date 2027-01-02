"""Windows control window. The notification icon owns the message loop and worker."""

from __future__ import annotations

import sys
import threading
from contextlib import suppress

from .tray_firewall import Firewall
from .tray_icon import image

_WG = "WireGuard "
_WG_SETTINGS = "open:WireGuard settings"
_BACKGROUND = "#09090f"
_PANEL = "#12121c"
_CONTROL = "#1b1b29"
_INK = "#f4f4f8"
_MUTED = "#b4b4c8"
_LINE = "#29293c"
_ACCENT = "#c2abff"
_ERROR = "#ff7b72"
_BODY = ("Segoe UI", 10)
_HEADING = ("Segoe UI Semibold", 11)


def _main_thread():
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("Run the control window on the main thread")


def _dpi_aware():
    if sys.platform == "win32":
        import ctypes

        # Before creating the first HWND, so Tk measures fonts in physical pixels.
        ctypes.windll.user32.SetProcessDPIAware()


def _dark_caption(hwnd, background):
    if sys.platform != "win32" or not hwnd:
        return
    import ctypes

    build = sys.getwindowsversion().build
    if build < 17763:
        return
    try:
        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute

        def set_value(attribute, value):
            data = ctypes.c_uint32(value)
            return set_attribute(ctypes.c_void_p(hwnd), attribute, ctypes.byref(data), ctypes.sizeof(data))

        # Windows 10 used 19 for immersive dark mode before build 18985.
        set_value(20 if build >= 18985 else 19, 1)
        if build >= 22000:
            # Windows 11 also accepts explicit caption and text COLORREFs, even in light mode.
            set_value(35, int.from_bytes(bytes.fromhex(background[1:]), "little"))
            set_value(36, int.from_bytes(bytes.fromhex(_INK[1:]), "little"))
    except (AttributeError, OSError):
        pass  # Composition is optional.


class WindowsWindow:
    def __init__(self, controller):
        _main_thread()
        import tkinter as tk
        from tkinter import ttk

        _dpi_aware()
        self.tk, self.ttk = tk, ttk
        self.controller = controller
        self.buttons = {}
        self.link_buttons = {}
        self.links = None
        self.dialog = None
        self.confirming = self.reviewing = None
        self.firewall = Firewall()
        self.pumping = False
        self.destroyed = False
        self.root = tk.Tk()
        self.root.withdraw()
        try:
            self._build()
            self.refresh()
            # Leave space for the links that arrive after startup.
            width, height = self.root.minsize()
            height = max(height, self.px(510 if self.compact else 635))
            x = max(0, (self.root.winfo_screenwidth() - width) // 2)
            y = max(0, (self.root.winfo_screenheight() - height - self.px(80)) // 2)
            self.root.geometry(f"+{x}+{y}")
        except Exception:
            self.destroy()
            raise

    def px(self, value):
        return round(value * self.scale)

    def _logo(self, size):
        from PIL import ImageTk

        return ImageTk.PhotoImage(image(None, size=size), master=self.root)

    def _decorate(self, window):
        # On Windows, iconphoto(default=True) only sets class icons. Asking Tk
        # for per-window icons sends WM_SETICON for both sizes and owns the handles.
        window.iconphoto(False, *self.icons)
        _dark_caption(int(window.wm_frame(), 0), window["background"])

    def _theme(self):
        px = self.px
        style = self.ttk.Style(self.root)
        # The native Windows theme ignores custom button colors.
        style.theme_use("clam")
        style.configure(".", font=_BODY, background=_PANEL, foreground=_INK)
        style.configure("Q.TButton", font=_BODY, padding=(px(7), px(1 if self.compact else 3)),
                        background=_CONTROL, foreground=_INK, bordercolor="#45455b",
                        darkcolor=_CONTROL, lightcolor=_CONTROL, relief="flat", anchor="center")
        fills = [("disabled", _PANEL), ("pressed", "#393152"), ("active", "#29293c")]
        borders = [("disabled", _LINE), ("focus", _ACCENT), ("pressed", "#8b5cf6"), ("active", "#767690")]
        style.map("Q.TButton", background=fills, darkcolor=fills, lightcolor=fills,
                  bordercolor=borders, foreground=[("disabled", "#9090aa")])
        style.configure("Q.Vertical.TScrollbar", background=_LINE, troughcolor=_CONTROL,
                        bordercolor=_CONTROL, arrowcolor=_MUTED, lightcolor=_LINE, darkcolor=_LINE)
        style.configure("Setup.Q.TButton", background="#372958", darkcolor="#372958",
                        lightcolor="#372958", bordercolor="#8b5cf6")
        style.configure("Q.TCheckbutton", background=_BACKGROUND, foreground=_INK, font=_BODY, indicatorbackground=_CONTROL,
                        indicatorforeground=_ACCENT, focuscolor=_ACCENT, padding=0)
        style.map("Q.TCheckbutton", background=[("active", _BACKGROUND)], foreground=[("disabled", "#9090aa")],
                  indicatorbackground=[("selected", "#372958"), ("disabled", _PANEL)])
        # Keep radio semantics and keyboard bindings with a compact segmented switch.
        style.layout("Q.TRadiobutton", style.layout("Q.TButton"))
        style.configure("Q.TRadiobutton", **style.configure("Q.TButton"))
        choices = [("disabled", "selected", "#262338"), ("selected", "active", "#493878"),
                   ("selected", "#372958"), *fills]
        style.map("Q.TRadiobutton", background=choices, darkcolor=choices, lightcolor=choices,
                  bordercolor=[*borders, ("selected", "#8b5cf6")],
                  foreground=[("disabled", "#9090aa"), ("selected", _INK), ("!selected", _MUTED)])

    def _build(self):
        root, px = self.root, self.px
        self.scale = root.winfo_fpixels("1i") / 96
        root.title("Neura")
        root.configure(background=_BACKGROUND, padx=px(16), pady=px(12))
        root.protocol("WM_DELETE_WINDOW", root.withdraw)
        root.bind("<Escape>", lambda _: root.withdraw())
        self.compact = root.winfo_screenheight() < px(760)
        root.resizable(True, False)
        root.columnconfigure(0, weight=1)
        self._theme()
        self.icons = tuple(self._logo(size) for size in (16, 32, 48, 64, 128))
        self._decorate(root)

        header = self.tk.Frame(root, bg=_BACKGROUND)
        header.grid(sticky="ew", pady=(0, px(12)))
        header.columnconfigure(1, weight=1)
        self.logo = self._logo(px(36))
        self.tk.Label(header, image=self.logo, bg=_BACKGROUND, bd=0).grid(row=0, column=0)
        self._text(header, "Neura", font=("Segoe UI Semibold", 16)).grid(
            row=0, column=1, sticky="w", padx=px(10))
        self.version = self._text(header, color=_MUTED)
        self.version.grid(row=0, column=2)

        server = self._panel()
        server.columnconfigure(1, weight=1)
        self.dot = self._text(server, "●", font=("Segoe UI", 12))
        self.dot.grid(row=0, column=0, padx=(0, px(7)))
        self.state = self._text(server, font=_HEADING)
        self.state.grid(row=0, column=1, sticky="w")
        for i, (action, title) in enumerate((("start", "Start"), ("stop", "Stop"), ("restart", "Restart"))):
            self.buttons[action] = self._button(server, title, lambda key=action: self.controller.submit(key))
            self.buttons[action].grid(row=0, column=i + 2, padx=(px(6), 0))
        self.message = self._text(server, color=_MUTED)
        self.message.grid(row=1, column=1, columnspan=4, sticky="w", pady=(px(4), 0))
        self.crash = self._text(server, color=_ERROR)
        self.crash.grid(row=2, column=1, columnspan=4, sticky="w", pady=(px(4), 0))

        connections = self._panel()
        connections.columnconfigure(1, weight=1)
        self._text(connections, "Connections", font=_HEADING).grid(row=0, column=0, sticky="w")
        self.feedback = self._text(connections, color=_ACCENT)
        self.feedback.grid(row=0, column=1, padx=px(8))
        self.network = self.tk.Frame(connections, bg=_PANEL)
        self.network.grid(row=0, column=2)
        self.remote = self.tk.BooleanVar(root, False)
        for value, title in ((False, "Local"), (True, "WireGuard")):
            radio = self.ttk.Radiobutton(self.network, text=title, style="Q.TRadiobutton",
                                         variable=self.remote, value=value, command=self.refresh)
            radio.pack(side="left", padx=(px(2), 0))
        self.wireguard = self.tk.Frame(connections, bg=_PANEL)
        self.wireguard.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(px(8), 0))
        self.wireguard.columnconfigure(0, weight=1)
        self.wg_state = self._text(self.wireguard, font=_HEADING)
        self.wg_state.grid(row=0, column=0, sticky="w")
        self.wg_help = self._text(self.wireguard, color=_MUTED)
        self.wg_help.grid(row=1, column=0, columnspan=2, sticky="w", pady=(px(3), 0))
        setup = self._button(self.wireguard, "Set up WireGuard", lambda: self.controller.submit(_WG_SETTINGS))
        setup.configure(style="Setup.Q.TButton")
        setup.grid(row=0, column=1, sticky="e")
        self.buttons[_WG_SETTINGS] = setup
        self.firewall_row = self.tk.Frame(connections, bg=_PANEL)
        self.firewall_row.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(px(6), 0))
        self.firewall_row.columnconfigure(0, weight=1)
        self.firewall_status = self._text(self.firewall_row)
        self.firewall_status.configure(wraplength=px(338))
        self.firewall_status.grid(row=0, column=0, sticky="w")
        self.review = self._button(self.firewall_row, "Review…", self._review)
        self.review.grid(row=0, column=1, padx=(0, px(6)))
        self.recheck = self._button(self.firewall_row, "Check again", self._recheck)
        self.recheck.grid(row=0, column=2)
        self.firewall_reason = self._text(self.firewall_row, color=_MUTED)
        self.firewall_reason.grid(row=1, column=0, columnspan=3, sticky="w", pady=(px(2), 0))
        self.addresses = self.tk.Frame(connections, bg=_PANEL)
        self.addresses.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(px(8), 0))
        self.addresses.columnconfigure(1, weight=1)

        updates = self._panel()
        updates.columnconfigure(0, weight=1)
        self._text(updates, "Updates", font=_HEADING).grid(row=0, column=0, sticky="w")
        self.buttons["check"] = self._button(updates, "Check for Updates", lambda: self.controller.submit("check"))
        self.buttons["install"] = self._button(updates, "Install Update…", self._confirm)
        self.buttons["check"].grid(row=0, column=1)
        self.buttons["install"].grid(row=0, column=2, padx=(px(6), 0))
        self.notice = self._text(updates, color=_MUTED)
        self.notice.grid(row=1, column=0, columnspan=3, sticky="w", pady=(px(4), 0))

        footer = self.tk.Frame(root, bg=_BACKGROUND)
        footer.grid(sticky="ew")
        self.ports = self.tk.BooleanVar(root, False)
        manager = self.ttk.Checkbutton(footer, text="Ports and firewall manager", style="Q.TCheckbutton", variable=self.ports,
                                       command=self._ports)
        self.buttons["ports"] = manager
        manager.grid(row=0, column=0, sticky="w")
        self._text(footer, "Close to keep Neura in the notification area.", color=_MUTED).grid(
            row=1, column=0, sticky="w")
        footer.columnconfigure(0, weight=1)
        self.buttons["quit"] = self._button(footer, "Quit", lambda: self.controller.submit("quit"))
        self.buttons["quit"].grid(row=0, column=1, rowspan=2, sticky="e")

    def _panel(self):
        px = self.px
        gap = px(5 if self.compact else 10)
        frame = self.tk.Frame(self.root, background=_PANEL, highlightbackground=_LINE,
                              highlightthickness=1, padx=px(12), pady=gap)
        frame.grid(sticky="ew", pady=(0, gap))
        return frame

    def _text(self, parent, text="", *, font=_BODY, color=_INK):
        return self.tk.Label(parent, text=text, font=font, fg=color, bg=parent["background"],
                             justify="left", wraplength=self.px(530), padx=0, pady=0, bd=0)

    def _button(self, parent, title, command, width=7):
        button = self.ttk.Button(parent, text=title, command=command, style="Q.TButton", width=-width)

        def enter(_):
            button.invoke()
            return "break"

        button.bind("<Return>", enter)
        return button

    def _connections(self, links):
        table, px = self.addresses, self.px
        for child in table.winfo_children():
            child.destroy()
        self.link_buttons.clear()
        self.links = links
        if not links:
            self.empty = self._text(table, color=_MUTED)
            self.empty.grid(row=0, column=0, sticky="w")
            return
        for row, (key, url) in enumerate(links):
            self._text(table, key.removeprefix(_WG)).grid(row=row, column=0, sticky="w", padx=(0, px(12)))
            address = self.tk.Entry(table, font=("Consolas", 10), fg=_MUTED, bg=_PANEL,
                                    readonlybackground=_PANEL, selectforeground=_INK, selectbackground="#5635ae",
                                    width=1, bd=0, highlightthickness=1, highlightbackground=_PANEL,
                                    highlightcolor=_ACCENT, exportselection=False)
            address.insert(0, url)
            address.configure(state="readonly")
            address.grid(row=row, column=1, sticky="ew")
            for column, verb in ((2, "open"), (3, "copy")):
                action = f"{verb}:{key}"
                if verb == "open" and not self.controller.view.browser_url(action):
                    continue
                button = self._button(table, verb.capitalize(), lambda name=action: self._link(name), width=5)
                button.grid(row=row, column=column, padx=(px(6), 0), pady=px(0 if self.compact else 2))
                self.link_buttons[action] = button

    def _link(self, action):
        app = self.controller
        if app.busy or action not in self.link_buttons:
            return
        key = action[5:]
        url = dict(self.links).get(key)
        if not url or dict(app.view.links).get(key) != url:
            return
        if action.startswith("open:"):
            if app.view.browser_url(action) == url and app.enabled(action):
                app.submit(action)
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
        except self.tk.TclError:
            self.feedback.configure(text="Copy failed", fg=_ERROR)
        else:
            self.feedback.configure(text="Copied " + key, fg=_ACCENT)

    def _wireguard(self, view):
        configured = view.state == "running" and bool(view.snapshot.wireguard)
        self.buttons[_WG_SETTINGS].configure(text="Manage WireGuard" if configured else "Set up WireGuard")
        if view.state == "external":
            title = "WireGuard settings unavailable"
            hint = "This server runs outside Neura. Use the external server’s dashboard."
        elif view.state != "running":
            title = "WireGuard settings unavailable"
            hint = "Start the server with the local dashboard enabled to set up WireGuard."
        else:
            if configured:
                title = "Address configured · Reachability not checked"
                hint = "Check Settings for a waiting tunnel or saved changes that need a restart."
            else:
                title = "WireGuard is off for this server"
                hint = ("Localhost works only on this computer. Pairing does not create a tunnel. "
                        "Connect both devices in WireGuard, then enter this PC’s tunnel address and prefix "
                        "in Settings. Check for saved changes that need a restart.")
            if not view.browser_url(_WG_SETTINGS):
                hint = "The local dashboard is unavailable. Enable it to manage WireGuard settings."
        self.wg_state.configure(text=title)
        self.wg_help.configure(text=hint)

    def _firewall(self, remote):
        check = self.firewall
        report = check.report
        state = report.state if report else "unknown"
        text, good, reason = check.words()
        warning = check.next_check and not check.pending and state in ("missing", "blocked", "unknown")
        if not check.target or not (remote or check.show_result or warning):
            self.firewall_row.grid_remove()
            return
        self.firewall_row.grid()
        color = {True: "#5ccf8c", False: _ERROR if state == "blocked" else "#f0b54a"}.get(good, _MUTED)
        if check.approved and not check.pending:
            text, reason = report.message if report else "Could not confirm the firewall change. Check again.", ""
        self.firewall_reason.configure(text=reason)
        if reason:
            self.firewall_reason.grid()
        else:
            self.firewall_reason.grid_remove()
        self.firewall_status.configure(text=text, fg=color)
        self.review.configure(text="Review…" if check.actionable else "Details…",
                              style="Setup.Q.TButton" if check.actionable else "Q.TButton")
        if report:
            self.review.grid()
        else:
            self.review.grid_remove()
        for button in (self.review, self.recheck):
            button.state(["disabled" if self.controller.busy or check.pending else "!disabled"])

    def _ports(self):
        # The box shows what config.env says, so it waits for the worker.
        self.ports.set(bool(self.controller.view.ports))
        self.controller.submit("ports")

    def _recheck(self):
        if not self.dialog and not self.destroyed:
            self.firewall.start(self.controller, manual=True)
            self.refresh()

    def _visible(self):
        return not self.destroyed and self.root.winfo_viewable() and self.root.state() in ("normal", "zoomed")

    def _review(self):
        app, check = self.controller, self.firewall
        if self.dialog or self.destroyed or app.busy or check.sync(app) or not check.report:
            return
        change = check.actionable
        if not change and app.enabled("open:Ports"):
            app.submit("open:Ports")  # The manager says more, and can act on it.
            return
        report = self.reviewing = check.report
        px = self.px
        dialog = self.dialog = self._dialog(transient=True)
        dialog.title("Neura · Windows Firewall")
        heading = f"Allow WireGuard access on TCP port {check.target.port}?" if change else "WireGuard and Windows Firewall"
        width = min(px(525), self.root.winfo_screenwidth() - px(80))
        title = self._text(dialog, heading, font=("Segoe UI Semibold", 14))
        title.configure(wraplength=width)
        title.pack(anchor="w")
        hint = self._text(dialog, " ".join(filter(None, (report.message, getattr(report, "next", "")))), color=_MUTED)
        hint.configure(wraplength=width)
        hint.pack(anchor="w", pady=(px(6), 0))
        if change:
            self._proposal(dialog, report.proposal, width)
            note = self._text(dialog, "Only Windows Firewall will change. Neura will keep the same port.",
                              color=_MUTED)
            note.configure(wraplength=width)
            note.pack(anchor="w", pady=(px(10), 0))

        def finish(approved=False):
            if self.dialog is not dialog:
                return
            self.dialog = self.reviewing = None
            dialog.destroy()
            if approved and change and self._visible():
                check.start(app, confirmed=report)
                self.refresh()

        dialog.protocol("WM_DELETE_WINDOW", finish)
        dialog.bind("<Escape>", lambda _: finish())
        cancel = self._button(dialog, "No" if change else "Close", finish)
        cancel.configure(default="active")
        cancel.pack(side="right", pady=(px(14), 0))
        if change:
            approve = self._button(dialog, "Yes, update port access", lambda: finish(True))
            approve.configure(style="Setup.Q.TButton")
            approve.pack(side="right", padx=px(8), pady=(px(14), 0))
        dialog.update_idletasks()
        w, h = dialog.winfo_reqwidth(), dialog.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
        x = max(0, min(x, self.root.winfo_screenwidth() - w - px(12)))
        y = max(0, min(y, self.root.winfo_screenheight() - h - px(90)))
        dialog.geometry(f"+{x}+{y}")
        dialog.deiconify()
        dialog.grab_set()
        cancel.focus_set()
        check.reviewed = check.issue

    def _proposal(self, dialog, proposal, width):
        px = self.px
        body = self.tk.Frame(dialog, bg=_CONTROL, width=width,
                             height=min(px(300), max(px(96), self.root.winfo_screenheight() - px(365))))
        body.pack(fill="x", pady=(px(12), 0))
        body.pack_propagate(False)
        text = self.tk.Text(body, wrap="word", font=_BODY, fg=_INK, background=_CONTROL,
                            selectbackground="#5635ae", selectforeground=_INK, padx=px(10), pady=px(8),
                            bd=0, takefocus=True, highlightbackground=_LINE, highlightcolor=_ACCENT)
        text.insert("1.0", proposal)
        bar = self.ttk.Scrollbar(body, command=text.yview, style="Q.Vertical.TScrollbar")
        bar.pack(side="right", fill="y")
        text.configure(state="disabled", yscrollcommand=bar.set)
        text.pack(fill="both", expand=True)
        for key, neighbor in (("<Tab>", text.tk_focusNext), ("<Shift-Tab>", text.tk_focusPrev)):
            text.bind(key, lambda _, move=neighbor: move().focus_set() or "break")

    def refresh(self):
        _main_thread()
        if self.destroyed:
            return
        app = self.controller
        view = app.view
        self.firewall.sync(app)
        if self.dialog:
            if self.reviewing:
                stale = self.reviewing is not self.firewall.report or app.busy
            else:
                stale = self.confirming is not view or not app.enabled("install")
            if stale:
                self.dialog.destroy()
                self.dialog = self.confirming = self.reviewing = None
        color = {"running": "#5ccf8c", "external": "#22d3ee", "error": _ERROR, "stop_failed": _ERROR}
        self.dot.configure(fg="#f0b54a" if app.busy else color.get(view.state, _MUTED))
        self.state.configure(text=view.description(app.busy))
        self.version.configure(text="Version " + view.version)
        message = app.message()
        if message:
            self.message.configure(text=message, fg=_ERROR if view.state in ("error", "stop_failed") else _MUTED)
            self.message.grid()
        else:
            self.message.configure(text="")
            self.message.grid_remove()
        crash = getattr(view, "crash", "")
        if crash:
            self.crash.configure(text="Last app error: " + crash)
            self.crash.grid()
        else:
            self.crash.grid_remove()
        self.feedback.configure(text="")
        for radio in self.network.winfo_children():
            radio.state(["disabled" if app.busy else "!disabled"])
        self.ports.set(bool(view.ports))
        remote = self.remote.get()
        self._firewall(remote)
        if remote:
            self._wireguard(view)
            self.wireguard.grid()
        else:
            self.wireguard.grid_remove()
        links = tuple(pair for pair in view.links if pair[0].startswith(_WG) == remote)
        if links != self.links:
            self._connections(links)
        if remote and not links:
            self.addresses.grid_remove()
        else:
            self.addresses.grid()
            if not links:
                self.empty.configure(text="Looking up links…" if app.busy else "No connections available.")
        for key, button in self.buttons.items():
            button.state(["!disabled" if app.enabled(key) else "disabled"])
        for key, button in self.link_buttons.items():
            enabled = not app.busy if key.startswith("copy:") else app.enabled(key)
            button.state(["!disabled" if enabled else "disabled"])
        notice = app.notice() if app.busy else view.notice
        if not notice and view.target and not app.busy:
            notice = f"Update available: {view.target[:7]}"
        if view.state == "external":
            notice = (notice + "\n" if notice else "") + "Stop the external proxy before installing updates."
        self.notice.configure(text=notice or "Check for updates to see if a newer version is available.")
        # A manual width change can also pin the old height when the links come back.
        self.root.update_idletasks()
        self.root.minsize(self.px(620), self.root.winfo_reqheight())

    def _dialog(self, *, transient):
        px = self.px
        dialog = self.tk.Toplevel(self.root, bg=_PANEL, padx=px(20), pady=px(18))
        dialog.withdraw()
        dialog.title("Neura")
        if transient:
            dialog.transient(self.root)
        dialog.resizable(False, False)
        self._decorate(dialog)
        return dialog

    def _confirm(self):
        app = self.controller
        if self.dialog or not app.enabled("install"):
            return
        view = self.confirming = app.view
        px = self.px
        dialog = self.dialog = self._dialog(transient=True)
        self._text(dialog, "Install this update?", font=("Segoe UI Semibold", 14)).pack(anchor="w")
        self._text(dialog, f"Revision: {view.target}", font=("Consolas", 10), color=_ACCENT).pack(
            anchor="w", pady=px(10))
        details = self._text(dialog, "Installing stops the proxy and interrupts active requests. "
                             "Neura will relaunch and start the proxy, even if it is stopped now.")
        details.configure(wraplength=px(410))
        details.pack(anchor="w")

        def finish(install=False):
            if dialog is not self.dialog:
                return
            self.dialog = self.confirming = None
            dialog.destroy()
            if install and view is app.view and app.enabled("install"):
                app.submit("install", confirmed=view)

        dialog.protocol("WM_DELETE_WINDOW", finish)
        dialog.bind("<Escape>", lambda _: finish())
        cancel = self._button(dialog, "Cancel", finish)
        cancel.configure(default="active")
        cancel.pack(side="right", pady=(px(18), 0))
        self._button(dialog, "Install Update", lambda: finish(True)).pack(
            side="right", padx=px(8), pady=(px(18), 0))
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dialog.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dialog.winfo_reqheight()) // 2
        dialog.geometry(f"+{x}+{y}")
        dialog.deiconify()
        # No wait_window: the tray must still drain changes that invalidate this offer.
        dialog.grab_set()
        cancel.focus_set()

    def show(self):
        _main_thread()
        if not self.destroyed:
            self.root.deiconify()
            # Windows can deny focus to a background process, but not a change of z-order.
            self.root.attributes("-topmost", True)
            self.root.attributes("-topmost", False)
            window = self.dialog or self.root
            window.lift()
            window.focus_force()

    def pump(self):
        _main_thread()
        if self.pumping or self.destroyed:
            return
        self.pumping = True
        try:
            with suppress(Exception):  # The optional check must never take down the notification area.
                if self.firewall.tick(self.controller, reviewing=self.reviewing is not None):
                    self.refresh()
                if self.firewall.prompt and not self.dialog and self._visible():
                    self._review()
            self.root.update()
        finally:
            self.pumping = False

    def destroy(self):
        _main_thread()
        if not self.destroyed:
            self.destroyed = True
            self.firewall.clear()
            self.root.destroy()

    def relaunch_failed(self):
        import ctypes

        _main_thread()
        title = "Update installed, but Neura could not relaunch."
        text = "Open Neura again to start the server."
        if not self.destroyed:
            try:
                # The tray loop has ended. Keep only the error visible until dismissed.
                self.root.withdraw()
                dialog = self._dialog(transient=False)
                self._text(dialog, title, font=_HEADING).pack(anchor="w")
                self._text(dialog, text, color=_MUTED).pack(anchor="w", pady=self.px(10))
                close = self._button(dialog, "OK", dialog.destroy)
                close.pack(anchor="e")
                dialog.bind("<Escape>", lambda _: dialog.destroy())
                dialog.deiconify()
                close.focus_force()
                dialog.wait_window()
                return
            except self.tk.TclError:
                pass
        ctypes.windll.user32.MessageBoxW(None, title + "\n\n" + text, "Neura", 0x10 | 0x10000)
