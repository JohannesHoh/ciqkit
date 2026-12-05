"""Windows front of ``ciqkit panel``: the window a left click on the tray icon opens.

The tray icon and its right-click menu are pystray's (see ``panel.run``); this is
the larger panel beside them, in tkinter, which python.org's Windows installer
ships. It shows :func:`ciqkit.panel.view`, like the macOS panel, and hands clicks
back to the tray's own action handler.

Tk runs on a thread of its own and every Tk call stays on it: pystray owns the
main thread with its message loop, and Tk objects must not be touched from two
threads. Other threads ask for things through ``self._q``.

Untested on a real Windows desktop when written; any failure here leaves the
tray icon and its menu working (``open`` is best effort).
"""
from __future__ import annotations

import dataclasses
import io
import logging
import queue
import threading
import time

from . import panel

log = logging.getLogger("ciqkit.panel")

PREVIEW_PX = 180
WIDTH_PX = 320


class TkPanel:
    def __init__(self, poller, act):
        import tkinter   # noqa: F401 -- fail here, at construction, when it is missing
        self.poller = poller
        self.act = act
        self._q: queue.Queue = queue.Queue()
        self.preview = (None, "looking...")
        self._open = False
        # Set here, not on the Tk thread: a caller may look before that thread runs.
        self.win = None
        self.last_view = None       # what was drawn last; read by the tests
        threading.Thread(target=self._thread, daemon=True).start()
        threading.Thread(target=self._preview_loop, daemon=True).start()

    # called from any thread
    def open(self):
        self._q.put("open")

    # ── the Tk thread ──────────────────────────────────────────────────────
    def _thread(self):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.withdraw()
        self._photo = None
        self._poll()
        self.root.mainloop()

    def _poll(self):
        try:
            while True:
                if self._q.get_nowait() == "open":
                    self._show()
        except queue.Empty:
            pass
        if self.win is not None:
            try:
                self._fill()
            except Exception:
                log.exception("panel refresh failed")
        self.root.after(500 if self.win is None else 1000, self._poll)

    def _close(self, _e=None):
        if self.win is not None:
            self.win.destroy()
            self.win = None
        self._open = False
        self.last_view = None

    def _show(self):
        tk = self.tk
        if self.win is not None:
            self._close()
            return
        w = tk.Toplevel(self.root)
        w.overrideredirect(True)                   # a panel, not a window with a title bar
        w.attributes("-topmost", True)
        w.configure(bg="white", highlightthickness=1, highlightbackground="#c8c8cc")
        w.bind("<Escape>", self._close)
        w.bind("<FocusOut>", lambda e: self._close() if e.widget is w else None)
        self.win = w
        self._open = True
        pad = {"padx": 14}
        head = tk.Frame(w, bg="white")
        head.pack(fill="x", pady=(12, 4), **pad)
        self.badge = tk.Label(head, bg="white")
        self.badge.pack(side="left")
        txt = tk.Frame(head, bg="white")
        txt.pack(side="left", padx=10)
        self.headline = tk.Label(txt, font=("Segoe UI", 16, "bold"), bg="white", anchor="w")
        self.headline.pack(anchor="w")
        self.detail = tk.Label(txt, font=("Segoe UI", 10), fg="#666", bg="white",
                               anchor="w", justify="left", wraplength=WIDTH_PX - 70)
        self.detail.pack(anchor="w")
        self.shot = tk.Label(w, bg="white", font=("Segoe UI", 9), fg="#777")
        self.shot.pack(pady=6)
        self.jobs = tk.Label(w, font=("Segoe UI", 10), bg="white", justify="left", anchor="w")
        self.jobs.pack(fill="x", **pad)
        self.par = tk.Label(w, font=("Segoe UI", 10), bg="white", justify="left", anchor="w",
                            wraplength=WIDTH_PX - 40)
        self.par.pack(fill="x", **pad)
        self.facts = tk.Label(w, font=("Segoe UI", 9), fg="#777", bg="white", anchor="w")
        self.facts.pack(fill="x", **pad)
        tk.Frame(w, height=1, bg="#ddd").pack(fill="x", pady=8, **pad)
        self.btns = {}

        def row(items, **kw):
            f = tk.Frame(w, bg="white")
            f.pack(fill="x", pady=3, **pad)
            for i, (action, label) in enumerate(items):
                b = tk.Button(f, text=label, font=("Segoe UI", 10), relief="flat",
                              bg="#ececf0", activebackground="#dcdce2", pady=5,
                              command=lambda a=action: self._click(a), **kw)
                b.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 6, 0))
                f.grid_columnconfigure(i, weight=1, uniform="b")
                self.btns[action] = b
            return f

        self.row_resume = row([("resume", "Resume"),
                               (f"extend:{panel.EXTEND_S}", f"+{panel.EXTEND_S // 60} min")])
        self.btns["resume"].configure(bg="#2f6fed", fg="white", activebackground="#2a62d2")
        self.pause_label = tk.Label(w, text="PAUSE", font=("Segoe UI", 8, "bold"),
                                    fg="#777", bg="white", anchor="w")
        self.pause_label.pack(fill="x", pady=(6, 0), **pad)
        self.row_a = row([("pause:300", "5 min"), ("pause:900", "15 min"),
                          ("pause:3600", "1 hour")])
        row([("pause:indefinite", "Until I resume"), ("pause:ask", "For or until…")])
        row([("stop", "Stop simulator")])
        self.btns["stop"].configure(bg="#e5483d", fg="white", activebackground="#cc3b31")
        foot = tk.Frame(w, bg="white")
        foot.pack(fill="x", pady=(6, 10), **pad)
        tk.Label(foot, text="ciqkit", font=("Segoe UI", 8), fg="#888", bg="white").pack(
            side="left")
        tk.Button(foot, text="Hide panel", font=("Segoe UI", 8), fg="#888", bg="white",
                  relief="flat", command=lambda: self._click("hide")).pack(side="right")
        self._fill()
        w.update_idletasks()
        # Above the tray: the bottom-right corner, clear of a bottom taskbar.
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        ww, wh = max(WIDTH_PX, w.winfo_reqwidth()), w.winfo_reqheight()
        w.geometry(f"{ww}x{wh}+{sw - ww - 12}+{sh - wh - 60}")
        w.focus_force()

    def _click(self, action):
        # Closed first: "For or until..." opens its own input box.
        self._close()
        self.act(action)

    def _fill(self):
        st = dataclasses.replace(self.poller.state, now=time.time())
        v = panel.view(st)
        self.last_view = v
        from PIL import ImageTk
        self._badge_img = ImageTk.PhotoImage(panel.draw_icon(v.kind, 40, fg=(0, 0, 0)))
        self.badge.configure(image=self._badge_img)
        self.headline.configure(text=v.headline)
        self.detail.configure(text=v.detail)
        self.jobs.configure(text="\n".join(
            r.text + (f"\n    {r.who}" if r.who else "") for r in v.jobs))
        par = ["In parallel"] if v.has_parallel else []
        par += [r.text + (f"\n    {r.who}" if r.who else "") for r in v.parallel]
        if v.parallel_totals:
            par.append(v.parallel_totals)
        self.par.configure(text="\n".join(par))
        self.facts.configure(text="   ".join(v.facts))
        png, why = self.preview
        if png:
            from PIL import Image
            img = Image.open(io.BytesIO(png))
            img.thumbnail((PREVIEW_PX, PREVIEW_PX))
            self._photo = ImageTk.PhotoImage(img)
            self.shot.configure(image=self._photo, text="")
        else:
            self.shot.configure(image="", text=why or "no preview")
        for it in v.buttons:
            b = self.btns.get(it.action)
            if b is not None:
                b.configure(state="normal" if it.enabled else "disabled")
        held = v.primary == "resume"
        if held and not self.row_resume.winfo_manager():
            self.row_resume.pack(fill="x", pady=3, padx=14, before=self.pause_label)
        elif not held and self.row_resume.winfo_manager():
            self.row_resume.pack_forget()

    def _preview_loop(self):
        while True:
            if self._open:
                try:
                    self.preview = panel.read_preview()
                except Exception as exc:
                    self.preview = (None, str(exc)[:80])
                time.sleep(2.0)
            else:
                time.sleep(0.3)
