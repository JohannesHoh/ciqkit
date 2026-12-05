"""macOS front of ``ciqkit panel``: the status item and the panel under it.

Native AppKit through PyObjC (an NSPopover, like the windows screen-recording
tools open from the menu bar) rather than pystray's plain menu: there is room for
the state in large type, a live look at the watch, the job list and buttons big
enough to hit. Everything it shows comes from :func:`ciqkit.panel.view`, which is
pure and tested; this file only lays it out and forwards clicks to
:func:`ciqkit.panel.apply`.

Threads: AppKit objects are touched only on the main thread (the 1 s timer and
the button actions). Reading the broker, the process table and the preview can
block for seconds, so those run on worker threads and leave their results where
the timer picks them up.
"""
from __future__ import annotations

import dataclasses
import io
import logging
import subprocess
import threading
import time

import AppKit
import objc
from Foundation import NSObject
from PyObjCTools import AppHelper

from . import panel

log = logging.getLogger("ciqkit.panel")

WIDTH = 300.0               # content width; the panel adds its insets around it
INSET = 16.0
PREVIEW_PT = 180.0
PREVIEW_EVERY_S = 2.0
STRIP_W, STRIP_H = 400.0, 44.0


def _nsimage(pil_img, points: float):
    buf = io.BytesIO()
    pil_img.save(buf, "png")
    return _nsimage_png(buf.getvalue(), points)


def _nsimage_png(png: bytes, points: float | None = None):
    data = AppKit.NSData.dataWithBytes_length_(png, len(png))
    img = AppKit.NSImage.alloc().initWithData_(data)
    if img is not None and points:
        img.setSize_((points, points))
    return img


def _dark(view) -> bool:
    try:
        return "Dark" in str(view.effectiveAppearance().name())
    except Exception:
        return False


def _label(size: float, *, bold: bool = False, secondary: bool = False, wrap: bool = False):
    f = (AppKit.NSTextField.wrappingLabelWithString_("") if wrap
         else AppKit.NSTextField.labelWithString_(""))
    f.setFont_(AppKit.NSFont.boldSystemFontOfSize_(size) if bold
               else AppKit.NSFont.systemFontOfSize_(size))
    if secondary:
        f.setTextColor_(AppKit.NSColor.secondaryLabelColor())
    if wrap:
        f.setPreferredMaxLayoutWidth_(WIDTH)
    return f


def _stack(views, vertical: bool, spacing: float = 8.0, equal: bool = False):
    s = AppKit.NSStackView.stackViewWithViews_(views)
    s.setOrientation_(AppKit.NSUserInterfaceLayoutOrientationVertical if vertical
                      else AppKit.NSUserInterfaceLayoutOrientationHorizontal)
    s.setSpacing_(spacing)
    if vertical:
        s.setAlignment_(AppKit.NSLayoutAttributeLeading)
    if equal:
        s.setDistribution_(AppKit.NSStackViewDistributionFillEqually)
    return s


def _fix_width(view, w: float = WIDTH):
    view.widthAnchor().constraintEqualToConstant_(w).setActive_(True)


class PanelController(NSObject):
    def initWithAuto_(self, auto):
        self = objc.super(PanelController, self).init()
        if self is None:
            return None
        self.auto = bool(auto)
        self.poller = panel._Poller(auto=self.auto)
        self.poller.tick()
        self.preview = (None, "looking...")
        self.preview_shown = None
        self.quiet = None
        self.was_held = self.poller.state.hold is not None
        self.shown_bar = None
        self.buttons = {}
        self._build_status_item()
        self._build_panel()
        self._build_strip()
        self._start_workers()
        t = AppKit.NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0, self, "tick:", None, True)
        # Common modes: the countdown keeps moving while the panel is open.
        AppKit.NSRunLoop.currentRunLoop().addTimer_forMode_(t, AppKit.NSRunLoopCommonModes)
        self.tick_(None)
        return self

    # ── building ───────────────────────────────────────────────────────────
    @objc.python_method
    def _build_status_item(self):
        bar = AppKit.NSStatusBar.systemStatusBar()
        self.item = bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)
        b = self.item.button()
        b.setImagePosition_(AppKit.NSImageLeft)
        b.setTarget_(self)
        b.setAction_("toggle:")
        b.sendActionOn_(AppKit.NSEventMaskLeftMouseUp | AppKit.NSEventMaskRightMouseUp)

    @objc.python_method
    def _build_strip(self):
        """The always-visible strip: a small floating panel that stays above every
        window, the simulator included, on every Space, and takes a click without
        activating anything. The menu-bar popover is not enough while a job runs:
        each gesture brings the simulator to the front, which closes the popover,
        and each grab moves the pointer away, so its buttons are hard to reach."""
        style = (AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskFullSizeContentView
                 | AppKit.NSWindowStyleMaskNonactivatingPanel)
        w = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (STRIP_W, STRIP_H)), style, AppKit.NSBackingStoreBuffered, False)
        w.setTitlebarAppearsTransparent_(True)
        w.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        for b in (AppKit.NSWindowCloseButton, AppKit.NSWindowMiniaturizeButton,
                  AppKit.NSWindowZoomButton):
            btn = w.standardWindowButton_(b)
            if btn is not None:     # a non-activating panel may have none
                btn.setHidden_(True)
        w.setMovableByWindowBackground_(True)
        w.setFloatingPanel_(True)
        w.setHidesOnDeactivate_(False)
        w.setBecomesKeyOnlyIfNeeded_(True)
        # Above the simulator and ordinary floating windows; the status-bar level
        # is what the menu bar itself uses.
        w.setLevel_(AppKit.NSStatusWindowLevel)
        w.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                 | AppKit.NSWindowCollectionBehaviorStationary
                                 | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                                 | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
        fx = AppKit.NSVisualEffectView.alloc().init()
        fx.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
        fx.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        fx.setState_(AppKit.NSVisualEffectStateActive)
        w.setContentView_(fx)

        self.s_dot = AppKit.NSImageView.alloc().init()
        for anchor in (self.s_dot.widthAnchor(), self.s_dot.heightAnchor()):
            anchor.constraintEqualToConstant_(22).setActive_(True)
        self.s_text = _label(13, bold=True)
        self.s_text.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
        self.s_text.setContentCompressionResistancePriority_forOrientation_(
            250, AppKit.NSLayoutConstraintOrientationHorizontal)
        self.s_main = AppKit.NSButton.buttonWithTitle_target_action_("", self, "act:")
        self.s_main.setControlSize_(AppKit.NSControlSizeLarge)
        self.s_main.setContentHuggingPriority_forOrientation_(
            750, AppKit.NSLayoutConstraintOrientationHorizontal)
        more = AppKit.NSButton.buttonWithTitle_target_action_("\u22ef", self, "toggle:")
        more.setBordered_(False)
        more.setFont_(AppKit.NSFont.systemFontOfSize_(18))
        more.setToolTip_("Everything: jobs, the watch, every pause and Stop")
        row = _stack([self.s_dot, self.s_text, self.s_main, more], False, 8)
        row.setAlignment_(AppKit.NSLayoutAttributeCenterY)
        row.setEdgeInsets_((6, 10, 6, 6))
        row.setTranslatesAutoresizingMaskIntoConstraints_(False)
        fx.addSubview_(row)
        for a, b in ((row.leadingAnchor(), fx.leadingAnchor()),
                     (row.trailingAnchor(), fx.trailingAnchor()),
                     (row.topAnchor(), fx.topAnchor()),
                     (row.bottomAnchor(), fx.bottomAnchor())):
            a.constraintEqualToAnchor_(b).setActive_(True)
        self.strip_win = w
        self.shown_strip = None
        # Remembered where the person drags it; first time, top right under the
        # menu bar, beside the icon.
        if not w.setFrameUsingName_("ciqkit.strip"):
            vis = AppKit.NSScreen.mainScreen().visibleFrame()
            w.setFrameOrigin_((vis.origin.x + vis.size.width - STRIP_W - 12,
                               vis.origin.y + vis.size.height - STRIP_H - 8))
        w.setContentSize_((STRIP_W, STRIP_H))     # a saved frame keeps an older size
        w.setFrameAutosaveName_("ciqkit.strip")
        w.orderFrontRegardless()

    @objc.python_method
    def _update_strip(self, st):
        s = panel.strip(st)
        fg = (255, 255, 255) if _dark(self.strip_win.contentView()) else (0, 0, 0)
        if (s.kind, fg) != self.shown_strip:
            self.s_dot.setImage_(_nsimage(panel.draw_icon(s.kind, 44, fg=fg), 22))
            self.shown_strip = (s.kind, fg)
        if self.s_text.stringValue() != s.text:
            self.s_text.setStringValue_(s.text)
        # Same button, new title: replacing it would swallow a click on its way.
        if self.s_main.identifier() != s.action:
            self.s_main.setTitle_(s.button)
            self.s_main.setIdentifier_(s.action)
            self.s_main.setBezelColor_(AppKit.NSColor.controlAccentColor()
                                       if s.action == "resume" else None)
        if not self.strip_win.isVisible():
            self.strip_win.orderFrontRegardless()

    @objc.python_method
    def _button(self, action: str, title: str):
        b = AppKit.NSButton.buttonWithTitle_target_action_(title, self, "act:")
        b.setIdentifier_(action)
        b.setControlSize_(AppKit.NSControlSizeLarge)
        self.buttons[action] = b
        return b

    @objc.python_method
    def _build_panel(self):
        self.badge = AppKit.NSImageView.alloc().init()
        self.badge.widthAnchor().constraintEqualToConstant_(40).setActive_(True)
        self.badge.heightAnchor().constraintEqualToConstant_(40).setActive_(True)
        self.headline = _label(20, bold=True)
        self.detail = _label(13, secondary=True, wrap=True)
        self.detail.setPreferredMaxLayoutWidth_(WIDTH - 52)
        head = _stack([self.badge, _stack([self.headline, self.detail], True, 2)], False, 12)
        head.setAlignment_(AppKit.NSLayoutAttributeCenterY)

        self.shot = AppKit.NSImageView.alloc().init()
        self.shot.setImageScaling_(AppKit.NSImageScaleProportionallyUpOrDown)
        self.shot.widthAnchor().constraintEqualToConstant_(PREVIEW_PT).setActive_(True)
        self.shot.heightAnchor().constraintEqualToConstant_(PREVIEW_PT).setActive_(True)
        self.shot_note = _label(12, secondary=True, wrap=True)
        self.shot_note.setAlignment_(AppKit.NSTextAlignmentCenter)
        shot_box = _stack([self.shot, self.shot_note], True, 4)
        shot_box.setAlignment_(AppKit.NSLayoutAttributeCenterX)
        _fix_width(shot_box)

        self.jobs = _stack([], True, 6)
        _fix_width(self.jobs)
        self.rows_shown = None
        self.row_texts = []
        # "In parallel": read-only lane rows, drawn like the job rows.
        self.par_head = _label(11, secondary=True)
        self.par_head.setStringValue_("In parallel")
        self.par = _stack([], True, 6)
        _fix_width(self.par)
        self.par_shown = None
        self.par_texts = []
        self.par_totals = _label(11, secondary=True, wrap=True)
        self.facts = _label(11, secondary=True, wrap=True)

        sep = AppKit.NSBox.alloc().init()
        sep.setBoxType_(AppKit.NSBoxSeparator)
        _fix_width(sep)

        resume = self._button("resume", "Resume")
        resume.setKeyEquivalent_("\r")
        resume.setBezelColor_(AppKit.NSColor.controlAccentColor())
        self.row_resume = _stack([resume, self._button(f"extend:{panel.EXTEND_S}",
                                                       f"+{panel.EXTEND_S // 60} min")],
                                 False, 8, equal=True)
        pause_cap = _label(11, bold=True, secondary=True)
        pause_cap.setStringValue_("PAUSE")
        row_a = _stack([self._button("pause:300", "5 min"), self._button("pause:900", "15 min"),
                        self._button("pause:3600", "1 hour")], False, 8, equal=True)
        row_b = _stack([self._button("pause:indefinite", "Until I resume"),
                        self._button("pause:ask", "For or until…")], False, 8, equal=True)
        stop = self._button("stop", "Stop simulator")
        stop.setBezelColor_(AppKit.NSColor.systemRedColor())
        # contentTintColor does not reach a bezel-coloured button's title
        stop.setAttributedTitle_(AppKit.NSAttributedString.alloc().initWithString_attributes_(
            "Stop simulator", {AppKit.NSForegroundColorAttributeName: AppKit.NSColor.whiteColor(),
                               AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_(13)}))
        try:
            stop.setHasDestructiveAction_(True)
        except Exception as exc:   # macOS before 11: the red text alone says it
            log.debug("no destructive style: %s", exc)
        row_c = _stack([stop], False, 8, equal=True)
        for r in (self.row_resume, row_a, row_b, row_c):
            _fix_width(r)

        hide = AppKit.NSButton.buttonWithTitle_target_action_("Hide panel", self, "act:")
        hide.setIdentifier_("hide")
        hide.setBordered_(False)
        hide.setFont_(AppKit.NSFont.systemFontOfSize_(11))
        hide.setContentTintColor_(AppKit.NSColor.secondaryLabelColor())
        brand = _label(11, secondary=True)
        brand.setStringValue_("ciqkit")
        spacer = AppKit.NSView.alloc().init()
        foot = _stack([brand, spacer, hide], False, 8)
        _fix_width(foot)

        self.root = _stack([head, shot_box, self.jobs, self.par_head, self.par, self.par_totals,
                            self.facts, sep, self.row_resume,
                            pause_cap, row_a, row_b, row_c, foot], True, 10)
        self.root.setEdgeInsets_((INSET, INSET, 10, INSET))
        self.root.setCustomSpacing_afterView_(16, self.facts)

        vc = AppKit.NSViewController.alloc().init()
        vc.setView_(self.root)
        self.pop = AppKit.NSPopover.alloc().init()
        self.pop.setBehavior_(AppKit.NSPopoverBehaviorTransient)   # closes on a click outside
        self.pop.setAnimates_(True)
        self.pop.setContentViewController_(vc)

    # ── workers ────────────────────────────────────────────────────────────
    @objc.python_method
    def _start_workers(self):
        def world():
            while True:
                try:
                    self.poller.tick()
                except Exception:
                    log.exception("reading the state failed")
                time.sleep(panel.TICK_S)

        def preview():
            while True:
                if self.pop.isShown():
                    try:
                        self.preview = panel.read_preview()
                    except Exception as exc:
                        self.preview = (None, str(exc)[:80])
                    time.sleep(PREVIEW_EVERY_S)
                else:
                    time.sleep(0.3)

        for fn in (world, preview):
            threading.Thread(target=fn, daemon=True).start()

    # ── updating (main thread) ─────────────────────────────────────────────
    def tick_(self, _timer):
        st = dataclasses.replace(self.poller.state, now=time.time())
        self._update_bar(st)
        self._update_strip(st)
        if self.pop.isShown():
            self._update_panel(st)
        held = st.hold is not None
        if self.was_held and not held:
            _notify("Simulator use resumes.")
        self.was_held = held
        leave, self.quiet = panel.should_exit(st, self.quiet, self.auto)
        if leave:
            log.info("no broker and no hold for %.0f s; leaving", panel.AUTO_EXIT_IDLE_S)
            AppKit.NSApp.terminate_(None)

    @objc.python_method
    def _update_bar(self, st):
        b = self.item.button()
        k = panel.kind(st)
        fg = (255, 255, 255) if _dark(b) else (0, 0, 0)
        if (k, fg) != self.shown_bar:
            b.setImage_(_nsimage(panel.draw_icon(k, 36, fg=fg), 18))
            self.shown_bar = (k, fg)
        title = panel.bar_title(st)
        if b.title() != title:
            b.setTitle_(title)
        b.setToolTip_(panel.tooltip(st))

    @objc.python_method
    def _update_panel(self, st):
        v = panel.view(st)
        fg = (255, 255, 255) if _dark(self.root) else (0, 0, 0)
        self.badge.setImage_(_nsimage(panel.draw_icon(v.kind, 80, fg=fg), 40))
        self.headline.setStringValue_(v.headline)
        self.detail.setStringValue_(v.detail)
        # The row text ticks every second ("held 37 s"); only a change in who or
        # in the buttons rebuilds the rows, the rest is set in place.
        shape = tuple((r.who, r.link) for r in v.jobs)
        if shape != self.rows_shown:
            self._fill_jobs(v.jobs)
            self.rows_shown = shape
        else:
            for label, r in zip(self.row_texts, v.jobs, strict=True):
                if label.stringValue() != r.text:
                    label.setStringValue_(r.text)
        self.jobs.setHidden_(not v.jobs)
        pshape = tuple((r.who, r.link) for r in v.parallel)
        if pshape != self.par_shown:
            self._fill_jobs(v.parallel, self.par, "par_texts")
            self.par_shown = pshape
        else:
            for label, r in zip(self.par_texts, v.parallel, strict=True):
                if label.stringValue() != r.text:
                    label.setStringValue_(r.text)
        self.par_head.setHidden_(not v.has_parallel)
        self.par.setHidden_(not v.parallel)
        self.par_totals.setStringValue_(v.parallel_totals)
        self.par_totals.setHidden_(not v.parallel_totals)
        self.facts.setStringValue_("   ".join(v.facts))
        png, why = self.preview
        if png is not self.preview_shown:
            self.shot.setImage_(_nsimage_png(png) if png else None)
            self.preview_shown = png
        self.shot.setHidden_(png is None)
        self.shot_note.setStringValue_("" if png else (why or "no preview"))
        self.shot_note.setHidden_(png is not None)
        for it in v.buttons:
            btn = self.buttons.get(it.action)
            if btn is not None:
                btn.setEnabled_(it.enabled)
        timed = self.buttons[f"extend:{panel.EXTEND_S}"]
        timed.setHidden_(not next(i.enabled for i in v.buttons if i.action.startswith("extend")))
        self.row_resume.setHidden_(v.primary != "resume")
        self.pop.setContentSize_(self.root.fittingSize())

    @objc.python_method
    def _fill_jobs(self, rows, stack=None, texts_attr="row_texts"):
        # Rebuilt only when the rows' shape changes: replacing a button under the
        # pointer swallows the click that was on its way to it.
        stack = self.jobs if stack is None else stack
        texts = []
        setattr(self, texts_attr, texts)
        for old in list(stack.arrangedSubviews()):
            stack.removeArrangedSubview_(old)
            old.removeFromSuperview()
        for r in rows:
            text = _label(13)
            text.setStringValue_(r.text)
            text.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
            texts.append(text)
            lines = [text]
            if r.who:
                who = _label(11, secondary=True)
                who.setStringValue_(r.who)
                who.setLineBreakMode_(AppKit.NSLineBreakByTruncatingMiddle)
                lines.append(who)
            col = _stack(lines, True, 1)
            col.setContentCompressionResistancePriority_forOrientation_(
                250, AppKit.NSLayoutConstraintOrientationHorizontal)
            parts = [col]
            if r.link:
                label, action = r.link
                b = AppKit.NSButton.buttonWithTitle_target_action_(label, self, "act:")
                b.setIdentifier_(action)
                b.setControlSize_(AppKit.NSControlSizeSmall)
                b.setFont_(AppKit.NSFont.systemFontOfSize_(11))
                b.setContentHuggingPriority_forOrientation_(
                    750, AppKit.NSLayoutConstraintOrientationHorizontal)
                parts += [AppKit.NSView.alloc().init(), b]
            row = _stack(parts, False, 8)
            row.setAlignment_(AppKit.NSLayoutAttributeCenterY)
            _fix_width(row)
            stack.addArrangedSubview_(row)

    # ── actions ────────────────────────────────────────────────────────────
    def toggle_(self, sender):
        if self.pop.isShown():
            self.pop.performClose_(sender)
            return
        self.preview = (None, "looking...")
        self.preview_shown = None
        self._update_panel(self.poller.state)
        b = self.item.button()
        from_strip = sender is not None and sender is not b
        # From the strip it stays open until ⋯ or Esc: the simulator taking the
        # front mid-job must not close it, which a transient popover does.
        self.pop.setBehavior_(AppKit.NSPopoverBehaviorApplicationDefined if from_strip
                              else AppKit.NSPopoverBehaviorTransient)
        if not from_strip:
            AppKit.NSApp.activateIgnoringOtherApps_(True)
        anchor = sender if from_strip else b
        self.pop.showRelativeToRect_ofView_preferredEdge_(anchor.bounds(), anchor,
                                                           AppKit.NSMinYEdge)

    def act_(self, sender):
        action = str(sender.identifier())
        if action == "hide":
            AppKit.NSApp.terminate_(None)
            return
        if action.startswith("open:"):
            o = self.poller.state.origins.get(int(action[5:]))
            self.pop.performClose_(sender)
            if o is not None:
                log.info("%s -> %s", action, o.url or f"app pid {o.app_pid}")
                # On the main thread: activating another app is an AppKit call.
                if not panel.open_origin(o):
                    log.warning("%s: nothing opened", action)
            return
        answer = None
        if action == "pause:ask":
            self.pop.performClose_(sender)
            answer = self._ask()
            if answer is None:
                return
        broker_running = self.poller.state.broker is not None

        def work():
            try:
                line = panel.apply(action, broker_running=broker_running,
                                   ask=lambda: answer,
                                   close_simulator=panel._close_simulator)
                log.info("%s -> %s", action, line)
            except ValueError as exc:
                AppHelper.callAfter(self._error, str(exc))
            except Exception:
                log.exception("%s failed", action)
            self.poller.tick()
            AppHelper.callAfter(self.tick_, None)
        threading.Thread(target=work, daemon=True).start()

    @objc.python_method
    def _ask(self):
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_("Pause the simulator")
        alert.setInformativeText_("For how long, or until when?\n"
                                  "20m, 1h30m, 45 (minutes) or a time like 14:30.")
        alert.addButtonWithTitle_("Pause")
        alert.addButtonWithTitle_("Cancel")
        field = AppKit.NSTextField.alloc().initWithFrame_(((0, 0), (220, 24)))
        field.setStringValue_("30m")
        alert.setAccessoryView_(field)
        alert.window().setInitialFirstResponder_(field)
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        if alert.runModal() != AppKit.NSAlertFirstButtonReturn:
            return None
        return str(field.stringValue())

    @objc.python_method
    def _error(self, message):
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_("Not paused")
        alert.setInformativeText_(message)
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        alert.runModal()


def _notify(message: str) -> None:
    def go():
        try:
            subprocess.run(["osascript", "-e", "on run argv\ndisplay notification (item 1 "
                            "of argv) with title \"ciqkit\"\nend run", "--", message],
                           capture_output=True, timeout=10)
        except Exception as exc:
            log.debug("notification not shown: %s", exc)
    threading.Thread(target=go, daemon=True).start()


def run(auto: bool) -> int:
    app = AppKit.NSApplication.sharedApplication()
    # A menu-bar item, not an app: no Dock icon, no app menu.
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    ctl = PanelController.alloc().initWithAuto_(auto)   # noqa: F841 -- kept alive by the loop
    AppHelper.runEventLoop(installInterrupt=True)
    return 0
