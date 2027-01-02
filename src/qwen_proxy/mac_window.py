"""The macOS control window shares the menu's main thread, worker and snapshots."""

from __future__ import annotations

from contextlib import suppress
from functools import lru_cache

from .tray_firewall import Firewall

_WIDTH = 520
_INSET = 20
_WG = "WireGuard "


@lru_cache(maxsize=1)
def _target_class():
    import objc
    from Foundation import NSObject

    class QwenProxyWindowTarget(NSObject):
        @objc.IBAction
        def pressed_(self, sender):
            self.callback(str(sender.identifier()))

        @objc.namedSelector(b"windowShouldClose:", b"Z@:@")
        def windowShouldClose_(self, sender):
            self.ask_close()
            return False

        # Finder can reopen the running app instead of launching a second process.
        @objc.namedSelector(b"applicationShouldHandleReopen:hasVisibleWindows:", b"Z@:@Z")
        def applicationShouldHandleReopen_hasVisibleWindows_(self, app, visible):
            self.reopen()
            return False

    return QwenProxyWindowTarget


def kit_state(kit, on):
    return kit.NSControlStateValueOn if on else kit.NSControlStateValueOff


class MacWindow:
    def __init__(self, controller):
        import AppKit as kit

        self.kit = kit
        self.controller = controller
        self.target = _target_class().alloc().init()
        self.target.callback = self._pressed
        self.target.ask_close = self._ask_close
        self.target.reopen = controller.reopen
        kit.NSApplication.sharedApplication().setDelegate_(self.target)  # not retained; pystray sets none
        self.buttons = {}
        self.rows = []
        self.links = None
        self.sheet = None
        style = kit.NSWindowStyleMaskTitled | kit.NSWindowStyleMaskClosable | kit.NSWindowStyleMaskMiniaturizable
        self.window = kit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (_WIDTH + 2 * _INSET, 1)), style, kit.NSBackingStoreBuffered, False)
        self.window.setReleasedWhenClosed_(False)
        self.window.setDelegate_(self.target)
        self.window.setTitle_("Neura")

        self.dot = self._text("●")
        self.state = self._text("")
        self.state.setFont_(kit.NSFont.boldSystemFontOfSize_(17))
        self.version = self._text("", secondary=True)
        self.message = self._wrapping_label(6)
        self.crash = self._wrapping_label()
        self.crash.setTextColor_(kit.NSColor.secondaryLabelColor())
        self.network = kit.NSSegmentedControl.segmentedControlWithLabels_trackingMode_target_action_(
            ["Local", "WireGuard"], kit.NSSegmentSwitchTrackingSelectOne, self.target, b"pressed:")
        self.network.setIdentifier_("network")
        self.network.setSelectedSegment_(0)
        self.network.setControlSize_(kit.NSControlSizeSmall)
        self.addresses = self._column([], 6)
        self.feedback = self._text("", secondary=True)
        self.firewall = Firewall()
        self.reviewing = None
        self.firewall_status = self._text("")
        self.firewall_reason = self._wrapping_label(3)
        self.firewall_reason.setTextColor_(kit.NSColor.secondaryLabelColor())
        self.review = self._button("Details…", "firewall:review")
        self.recheck = self._button("Check Again", "firewall:check")
        for button in (self.review, self.recheck):
            button.setControlSize_(kit.NSControlSizeSmall)
        self.firewall_row = self._column([
            self._row(self.firewall_status, self._space(), self.review, self.recheck), self.firewall_reason], 2)
        self.ports = kit.NSButton.checkboxWithTitle_target_action_("Ports and firewall manager", self.target, b"pressed:")
        self.ports.setIdentifier_("ports")
        self.notice = self._wrapping_label()

        for key, title in (("start", "Start"), ("stop", "Stop"), ("restart", "Restart"),
                           ("check", "Check for Updates"), ("install", "Install Update…"), ("quit", "Quit")):
            self.buttons[key] = self._button(title, key)
        buttons = self.buttons
        self.content = self._column([
            self._row(self.dot, self.state, self._space(), self.version),
            self.message,
            self.crash,
            self._row(buttons["start"], buttons["stop"], buttons["restart"], self._space()),
            self._rule(),
            self._row(self._text("Connections", bold=True), self.network, self._space(), self.feedback),
            self.firewall_row,
            self.addresses,
            self._rule(),
            self.ports,
            self.notice,
            self._row(buttons["check"], buttons["install"], self._space(), buttons["quit"]),
        ], 12)
        self.content.setTranslatesAutoresizingMaskIntoConstraints_(False)
        parent = self.window.contentView()
        parent.addSubview_(self.content)
        self.content.leadingAnchor().constraintEqualToAnchor_constant_(parent.leadingAnchor(), _INSET).setActive_(True)
        self.content.topAnchor().constraintEqualToAnchor_constant_(parent.topAnchor(), _INSET).setActive_(True)
        self.refresh()
        self.window.center()

    def _text(self, text, *, bold=False, secondary=False):
        kit = self.kit
        field = kit.NSTextField.labelWithString_(text)
        if bold:
            field.setFont_(kit.NSFont.boldSystemFontOfSize_(kit.NSFont.systemFontSize()))
        if secondary:
            field.setTextColor_(kit.NSColor.secondaryLabelColor())
        return field

    def _wrapping_label(self, lines=4):
        field = self.kit.NSTextField.wrappingLabelWithString_("")
        field.setPreferredMaxLayoutWidth_(_WIDTH)
        field.setMaximumNumberOfLines_(lines)
        field.widthAnchor().constraintEqualToConstant_(_WIDTH).setActive_(True)
        return field

    def _button(self, title, action):
        button = self.kit.NSButton.buttonWithTitle_target_action_(title, self.target, b"pressed:")
        button.setIdentifier_(action)
        return button

    def _rule(self):
        rule = self.kit.NSBox.alloc().init()
        rule.setBoxType_(self.kit.NSBoxSeparator)
        rule.widthAnchor().constraintEqualToConstant_(_WIDTH).setActive_(True)
        rule.heightAnchor().constraintEqualToConstant_(1).setActive_(True)
        return rule

    def _column(self, views, spacing):
        stack = self.kit.NSStackView.stackViewWithViews_(views)
        stack.setOrientation_(self.kit.NSUserInterfaceLayoutOrientationVertical)
        stack.setAlignment_(self.kit.NSLayoutAttributeLeading)
        stack.setSpacing_(spacing)
        return stack

    def _row(self, *views):
        row = self.kit.NSStackView.stackViewWithViews_(views)
        row.setDistribution_(self.kit.NSStackViewDistributionFill)
        row.setAlignment_(self.kit.NSLayoutAttributeCenterY)
        row.setSpacing_(8)
        row.widthAnchor().constraintEqualToConstant_(_WIDTH).setActive_(True)
        return row

    def _space(self):
        space = self.kit.NSView.alloc().init()
        space.heightAnchor().constraintEqualToConstant_(0).setActive_(True)
        return space

    def _connections(self, links):
        kit = self.kit
        for row in self.rows:
            row.removeFromSuperview()
        self.rows.clear()
        self.link_buttons = {}
        self.links = links
        if links:
            labels = [self._text(key.removeprefix(_WG)) for key, _ in links]
            width = max(label.intrinsicContentSize().width for label in labels)
            for label, (key, url) in zip(labels, links):
                label.widthAnchor().constraintEqualToConstant_(width).setActive_(True)
                address = self._text(url, secondary=True)
                address.setSelectable_(True)
                address.setToolTip_(url)
                address.setLineBreakMode_(kit.NSLineBreakByTruncatingMiddle)
                horizontal = kit.NSLayoutConstraintOrientationHorizontal
                address.setContentHuggingPriority_forOrientation_(200, horizontal)
                address.setContentCompressionResistancePriority_forOrientation_(500, horizontal)
                views = [label, address]
                for action in ("open", "copy"):
                    name = f"{action}:{key}"
                    if action == "open" and not self.controller.view.browser_url(name):
                        continue
                    button = self._button(action.capitalize(), name)
                    button.setControlSize_(kit.NSControlSizeSmall)
                    button.setToolTip_(f"{action.capitalize()} {key}: {url}")
                    self.link_buttons[name] = button
                    views.append(button)
                self.rows.append(self._row(*views))
        else:
            self.empty = self._text("", secondary=True)
            self.rows.append(self.empty)
        for row in self.rows:
            self.addresses.addArrangedSubview_(row)

    def refresh(self):
        app = self.controller
        # A menu quit or dashboard install can start while a sheet is up.
        if self.sheet is not None and not app.enabled("quit"):
            alert, self.sheet = self.sheet, None
            self.window.endSheet_returnCode_(alert.window(), self.kit.NSModalResponseCancel)
        view = app.view
        colors = self.kit.NSColor
        color = {"running": colors.systemGreenColor, "external": colors.systemBlueColor,
                 "error": colors.systemRedColor, "stop_failed": colors.systemRedColor}.get(view.state)
        self.dot.setTextColor_(colors.systemOrangeColor() if app.busy else (color or colors.secondaryLabelColor)())
        self.state.setStringValue_(view.description(app.busy))
        self.version.setStringValue_("Version " + view.version)
        message = app.message()
        self.message.setStringValue_(message)
        self.message.setToolTip_(message)
        self.message.setHidden_(not message)
        crash = getattr(view, "crash", "")
        self.crash.setStringValue_("Last app error: " + crash if crash else "")
        self.crash.setToolTip_(crash)
        self.crash.setHidden_(not crash)
        self.feedback.setStringValue_("")
        remote = any(key.startswith(_WG) for key, _ in view.links)
        self.network.setHidden_(not remote)
        self.network.setEnabled_(not app.busy)
        if not remote:
            self.network.setSelectedSegment_(0)
        wireguard = self.network.selectedSegment() == 1
        links = tuple(pair for pair in view.links if pair[0].startswith(_WG) == wireguard)
        if links != self.links:
            self._connections(links)
        if not links:
            self.empty.setStringValue_("Looking up links…" if app.busy else "No connections available.")
        self._firewall()
        self.ports.setState_(kit_state(self.kit, view.ports))
        self.ports.setEnabled_(app.enabled("ports"))
        for key, button in self.buttons.items():
            button.setEnabled_(app.enabled(key))
        for key, button in self.link_buttons.items():
            button.setEnabled_(not app.busy if key.startswith("copy:") else app.enabled(key))
        notice = app.notice() if app.busy else view.notice
        if not notice and view.target and not app.busy:
            notice = f"Update available: {view.target[:7]}"
        if view.state == "external":
            notice = (notice + "\n" if notice else "") + "Stop the external proxy before installing updates."
        notice = notice or "Check for updates to see if a newer version is available."
        self.notice.setStringValue_(notice)
        self.notice.setToolTip_(notice)
        size = self.content.fittingSize()
        frame = self.window.frame()
        self.window.setContentSize_((_WIDTH + 2 * _INSET, size.height + 2 * _INSET))
        self.window.setFrameTopLeftPoint_((frame.origin.x, frame.origin.y + frame.size.height))

    def pump(self):
        """On the menu's timer, as the window of Windows does."""
        with suppress(Exception):  # The optional check must never take down the menu.
            if self.firewall.tick(self.controller, reviewing=self.reviewing is not None):
                self.refresh()

    def _firewall(self):
        check, app = self.firewall, self.controller
        check.sync(app)
        if self.reviewing is not None and self.reviewing is not check.report:
            self.reviewing = None  # The sheet stays, but its answer no longer counts.
        self.firewall_row.setHidden_(check.target is None)
        if check.target is None:
            return
        text, good, reason = check.words()
        if check.approved and not check.pending and check.report:
            text, reason = check.report.message, ""
        colors = self.kit.NSColor
        color = {True: colors.systemGreenColor, False: colors.systemOrangeColor}.get(good, colors.secondaryLabelColor)
        self.firewall_status.setTextColor_(color())
        self.firewall_status.setStringValue_(text)
        self.firewall_reason.setStringValue_(reason)
        self.firewall_reason.setHidden_(not reason)
        self.review.setTitle_("Review…" if check.actionable else "Details…")
        self.review.setHidden_(check.report is None)
        for button in (self.review, self.recheck):
            button.setEnabled_(not app.busy and not check.pending)

    def _review(self):
        app, check = self.controller, self.firewall
        if self.sheet is not None or app.busy or check.sync(app) or not check.report or not app.ready.is_set():
            return
        change, report = check.actionable, check.report
        if not change and app.enabled("open:Ports"):
            app.submit("open:Ports")
            return
        self.reviewing = report
        alert = self.kit.NSAlert.alloc().init()
        alert.setMessageText_("Let other devices reach Neura?" if change else "WireGuard and the macOS firewall")
        alert.setInformativeText_(report.proposal if change else " ".join(filter(None, (report.message, report.next))))
        alert.addButtonWithTitle_("Cancel" if change else "Close")
        if change:
            alert.addButtonWithTitle_("Allow")

        def answer(response):
            current, self.reviewing = self.reviewing, None
            if change and response == self.kit.NSAlertSecondButtonReturn and current is report:
                check.start(app, confirmed=report)
                self.refresh()

        check.reviewed = check.issue
        self._present(alert, answer)

    def show(self):
        self.kit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        if self.window.isMiniaturized():
            self.window.deminiaturize_(None)
        self.window.makeKeyAndOrderFront_(None)

    def relaunch_failed(self):
        # The menu loop is gone. Finder launches have no visible stderr.
        alert = self.kit.NSAlert.alloc().init()
        alert.setMessageText_("Update installed, but Neura could not relaunch.")
        alert.setInformativeText_("Open Neura again to start the server.")
        alert.runModal()

    def _pressed(self, action):
        if action == "network":
            self.refresh()
        elif action.startswith("copy:"):
            key = action[5:]
            url = dict(self.links).get(key)
            if url and not self.controller.busy:
                board = self.kit.NSPasteboard.generalPasteboard()
                board.clearContents()
                ok = board.setString_forType_(url, self.kit.NSPasteboardTypeString)
                self.feedback.setStringValue_("Copied " + key if ok else "Copy failed")
        elif action == "ports":
            # A click already turned the box: it shows what config.env says, so it waits for the worker.
            self.ports.setState_(kit_state(self.kit, self.controller.view.ports))
            self.controller.submit("ports")
        elif action == "firewall:check":
            self.firewall.start(self.controller, manual=True)
            self.refresh()
        elif action == "firewall:review":
            self._review()
        elif action == "install":
            if self.sheet is None and self.controller.ready.is_set() and self.controller.enabled("install"):
                self._confirm()
        else:
            self.controller.submit(action)

    def _present(self, alert, answer):
        self.sheet = alert

        def completed(response):
            if self.sheet is not alert:
                return
            self.sheet = None
            if self.controller.ready.is_set():
                answer(response)

        alert.beginSheetModalForWindow_completionHandler_(self.window, completed)

    def _ask_close(self):
        app = self.controller
        if self.sheet is not None or not app.ready.is_set() or not app.enabled("quit"):
            return
        alert = self.kit.NSAlert.alloc().init()
        alert.setMessageText_("Quit Neura or keep it running?")
        alert.setInformativeText_(
            "Keep Running hides this window. Choose Show Window from the Neura menu bar icon to reopen it.\n\n"
            "Quitting stops only the proxy Neura started and may interrupt active requests.")
        keep = alert.addButtonWithTitle_("Keep Running")
        alert.addButtonWithTitle_("Quit")
        keep.setKeyEquivalent_("\x1b")
        alert.window().setDefaultButtonCell_(keep.cell())

        def answer(response):
            if response == self.kit.NSAlertFirstButtonReturn:
                self.window.orderOut_(None)
            elif response == self.kit.NSAlertSecondButtonReturn:
                app.submit("quit")

        self._present(alert, answer)

    def _confirm(self):
        view = self.controller.view
        alert = self.kit.NSAlert.alloc().init()
        alert.setMessageText_(f"Install Neura {view.target[:7]}?")
        alert.setInformativeText_(
            f"Revision: {view.target}\n\nInstalling stops the proxy and interrupts active requests. "
            "The app will relaunch and start the proxy, even if it is stopped now.")
        alert.addButtonWithTitle_("Cancel")
        alert.addButtonWithTitle_("Install Update")

        def answer(response):
            if response == self.kit.NSAlertSecondButtonReturn:
                self.controller.submit("install", confirmed=view)

        self._present(alert, answer)
