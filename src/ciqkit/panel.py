"""``ciqkit panel`` -- the control panel: a menu-bar (macOS) / tray (Windows) icon.

It shows what ciqkit is doing with the simulator (busy with which job and for how
long, idle, paused, stopped) and lets the person take the computer back without a
terminal: pause for 5 / 15 / 60 minutes or a time they type, pause until resumed,
stop the simulator, resume. It is a front-end to the same hold file as
``ciqkit hold`` (see :mod:`ciqkit.hold`), so the panel, the CLI and any other
viewer always agree: nothing here talks to jobs, it only writes the hold, and the
broker, the leases and the gesture layer honour it as they do for the CLI.

The broker starts it when it starts (``CIQKIT_PANEL=0`` turns that off). Started
that way (``--auto``) it leaves by itself once no broker has run and no hold has
been set for a minute -- but never while a hold is on, so a paused simulator always
has its Resume button. Started by hand it stays until "Hide panel".

Needs the ``panel`` extra (pystray + Pillow). Everything above ``run()`` is pure
and tested without a GUI.
"""
from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

from . import hold as holdlib
from . import paths

log = logging.getLogger("ciqkit.panel")

AUTO_EXIT_IDLE_S = 60.0     # --auto: gone this long after the broker and any hold are
TICK_S = 1.0                # the menu-bar countdown moves once a second
BROKER_POLL_S = 2.0
SIM_POLL_S = 5.0
PRESETS = ((5 * 60, "Pause 5 minutes"), (15 * 60, "Pause 15 minutes"),
           (60 * 60, "Pause 1 hour"))
EXTEND_S = 5 * 60
_ENV_OFF = ("0", "off", "false", "no")


# ── state (pure) ──────────────────────────────────────────────────────────────
@dataclass
class State:
    now: float
    hold: holdlib.Hold | None = None
    broker: dict | None = None          # STATUS reply; None = no broker running
    sim_pids: list | None = None        # None = could not tell
    sim_started: float | None = None    # epoch, oldest simulator process
    hold_error: str | None = None


@dataclass(frozen=True)
class Item:
    label: str
    action: str | None = None           # None: an information line
    enabled: bool = True


def fmt_dur(s: float | None) -> str:
    """Seconds as a person reads them: 45 s, 12 min, 1 h 05."""
    if s is None:
        return "?"
    s = max(0, int(s))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60:02d}"


def fmt_short(s: float) -> str:
    """Countdown for the menu bar: 45s, 14m, 1h05. Never mm:ss -- beside a
    pause "until 14:20" a countdown of 14:30 reads as a clock time."""
    s = max(0, int(round(s)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{s % 3600 // 60:02d}"


def _live_jobs(broker: dict) -> list[dict]:
    return [j for j in broker.get("jobs") or []
            if j.get("state") not in ("done", "failed", "cancelled")]


def kind(st: State) -> str:
    """The icon: stopped, held, busy, idle (broker up, nothing to do) or off."""
    if st.hold is not None:
        return "stopped" if st.hold.mode == "stop" else "held"
    if st.broker is None:
        return "off"
    return "busy" if any(j.get("state") == "running" for j in _live_jobs(st.broker)) \
        else "idle"


def _job_name(j: dict) -> str:
    name = j.get("label") or j.get("app") or j.get("id") or "a job"
    return str(name)[:40]


def status_lines(st: State) -> list[str]:
    """The information lines at the top of the menu, most important first."""
    lines = []
    h = st.hold
    if h is not None:
        who = "" if h.who in ("user", "panel") else f" by {h.who}"
        if h.mode == "stop":
            lines.append(f"Stopped{who} - the simulator stays off until you resume")
        elif h.indefinite:
            lines.append(f"Paused{who} until you resume")
        else:
            lines.append(f"Paused{who} until {time.strftime('%H:%M', time.localtime(h.until))}"
                         f" (resumes in {fmt_dur(h.resume_in_s(st.now))})")
        if h.reason:
            lines.append(f"Reason: {h.reason[:60]}")
    if st.hold_error:
        lines.append(f"Hold file: {st.hold_error[:60]}")
    if st.broker is None:
        lines.append("ciqkit broker not running")
    else:
        live = _live_jobs(st.broker)
        running = [j for j in live if j.get("state") == "running"]
        waiting = len(live) - len(running)
        if running:
            j = running[0]
            took = j.get("running_s")
            lines.append(f"Busy: {_job_name(j)}"
                         + (f" for {fmt_dur(took)}" if took is not None else ""))
        elif live and h is not None:
            lines.append("Waiting for you to resume")
        else:
            lines.append("Idle")
        if waiting:
            lines.append(f"{waiting} job(s) {'held' if h is not None else 'queued'}")
        up = st.broker.get("broker_uptime_s")
        if up is not None:
            lines.append(f"Broker up {fmt_dur(up)}")
    if st.sim_pids is not None:
        if st.sim_pids:
            since = ("" if st.sim_started is None
                     else f" for {fmt_dur(st.now - st.sim_started)}")
            lines.append(f"Simulator open{since}")
        else:
            lines.append("Simulator closed")
    return lines


def menu_model(st: State) -> list[Item | None]:
    """Status lines, then the actions. None is a separator."""
    items: list[Item | None] = [Item(t) for t in status_lines(st)]
    items.append(None)
    h = st.hold
    for secs, label in PRESETS:
        items.append(Item(label, f"pause:{secs}"))
    items.append(Item("Pause for or until...", "pause:ask"))
    items.append(Item("Pause until I resume", "pause:indefinite",
                      enabled=not (h is not None and h.mode == "pause" and h.indefinite)))
    if h is not None and h.mode == "pause" and not h.indefinite:
        items.append(Item(f"Add {EXTEND_S // 60} minutes", f"extend:{EXTEND_S}"))
    items.append(Item("Stop simulator", "stop",
                      enabled=not (h is not None and h.mode == "stop")))
    items.append(Item("Resume", "resume", enabled=h is not None))
    items.append(None)
    items.append(Item("Hide panel", "hide"))
    return items


def bar_title(st: State) -> str:
    """Text beside the macOS menu-bar icon. Never empty: a bare 18 px icon among a
    dozen others is easy to miss. A timed pause shows its countdown."""
    h = st.hold
    if h is not None:
        if h.mode == "stop":
            return "ciq stopped"
        if h.indefinite:
            return "ciq paused"
        return "ciq " + fmt_short(h.resume_in_s(st.now) or 0.0)
    return "ciq"


def tooltip(st: State) -> str:
    return "ciqkit - " + "; ".join(status_lines(st)[:2])


def parse_answer(text: str, now: float | None = None) -> dict:
    """What the person typed into "Pause for or until..." -> set_hold kwargs.
    '20m', '1h30m', '90s', a bare number of minutes, or a clock time '14:30'."""
    t = (text or "").strip()
    if not t:
        raise ValueError("nothing entered")
    if ":" in t:
        return {"until": holdlib.parse_clock(t, now)}
    if t.replace(".", "", 1).isdigit():
        t += "m"
    return {"seconds": holdlib.parse_duration(t)}


def should_exit(st: State, quiet_since: float | None, auto: bool) -> tuple[bool, float | None]:
    """(exit now?, new quiet_since). Only --auto leaves by itself, and never while a
    hold is on (its Resume button must stay) or a broker runs."""
    if not auto:
        return False, None
    if st.hold is not None or st.hold_error or st.broker is not None:
        return False, None
    since = st.now if quiet_since is None else quiet_since
    return st.now - since >= AUTO_EXIT_IDLE_S, since


# ── reading the world ─────────────────────────────────────────────────────────
def read_hold(now: float) -> tuple[holdlib.Hold | None, str | None]:
    try:
        return holdlib.current(now), None
    except Exception as exc:        # an unsafe runtime dir, say: show it, keep going
        return None, str(exc)


def read_broker() -> dict | None:
    """The broker's STATUS, or None when none runs. Never starts one: a panel
    that booted a broker to look at it would keep it alive forever."""
    try:
        from .sim.client import BrokerNotRunning, Client
    except Exception:
        return None
    try:
        return Client(autospawn=False).status()
    except BrokerNotRunning:
        return None
    except Exception as exc:
        log.debug("status failed: %s", exc)
        return None


def read_simulator() -> tuple[list | None, float | None]:
    """This user's simulator processes and when the oldest started, from the
    process table (no window lookup, so no Accessibility grant is needed)."""
    try:
        if sys.platform == "win32":
            from . import _winapi
            pids = _winapi.pids_named("simulator.exe")
            born = [t for t in (_winapi.creation_time(p) for p in pids) if t]
            # FILETIME: 100 ns ticks since 1601
            return pids, (min(born) / 1e7 - 11644473600.0) if born else None
        if sys.platform == "darwin":
            r = subprocess.run(["pgrep", "-x", "-u", str(os.getuid()), "simulator"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode not in (0, 1):
                return None, None
            pids = [int(t) for t in r.stdout.split() if t.isdigit()]
            if not pids:
                return [], None
            e = subprocess.run(["ps", "-o", "etime=", "-p", ",".join(map(str, pids))],
                               capture_output=True, text=True, timeout=5)
            ages = [_etime_s(x) for x in e.stdout.split()]
            ages = [a for a in ages if a is not None]
            return pids, (time.time() - max(ages)) if ages else None
    except Exception as exc:
        log.debug("simulator lookup failed: %s", exc)
    return None, None


def _etime_s(text: str) -> float | None:
    """ps etime: [[dd-]hh:]mm:ss -> seconds."""
    try:
        days, _, rest = text.rpartition("-")
        parts = [int(p) for p in rest.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        h, m, s = parts[-3:]
        return (int(days) if days else 0) * 86400 + h * 3600 + m * 60 + s
    except ValueError:
        return None


# ── doing ─────────────────────────────────────────────────────────────────────
def apply(action: str, *, broker_running: bool, ask=None, close_simulator=None,
          now: float | None = None) -> str:
    """Carry out a menu action. Returns a line for the log. ``ask`` returns the
    typed answer (or None when cancelled); ``close_simulator`` closes it when no
    broker is there to do it. Raises ValueError on a bad answer."""
    verb, _, arg = action.partition(":")
    if verb == "pause":
        if arg == "indefinite":
            kw = {"indefinite": True}
        elif arg == "ask":
            text = ask() if ask else None
            if text is None:
                return "pause cancelled"
            kw = parse_answer(text, now)
        else:
            kw = {"seconds": float(arg)}
        h = holdlib.set_hold(who="panel", now=now, **kw)
        return holdlib.describe(h, now)
    if verb == "extend":
        return holdlib.describe(holdlib.extend(float(arg), now), now)
    if verb == "stop":
        h = holdlib.set_hold(mode="stop", who="panel", now=now)
        # A running broker sees the stop at its next chunk boundary, cancels its
        # jobs and closes the simulator itself (it is the one actor on it). With
        # none, nothing ciqkit runs is driving it: close it from here.
        if not broker_running and close_simulator:
            close_simulator()
        return holdlib.describe(h, now)
    if verb == "resume":
        return "hold lifted" if holdlib.clear() else "was not held"
    raise ValueError(f"unknown action {action!r}")


def _close_simulator() -> None:
    """`ciqkit sim quit --force` in a child: the person's own act under a stop
    hold, so it goes ahead without the lease (see client._quit_direct)."""
    subprocess.run([sys.executable, "-c",
                    "import sys; from ciqkit.cli import main; "
                    "sys.exit(main(['sim', 'quit', '--force']))"],
                   capture_output=True, timeout=120, **_no_window())


def _no_window() -> dict:
    from ._compat import hidden_console_kwargs
    return hidden_console_kwargs()


_PROMPT = ("Pause the simulator for how long?\n\n"
           "A duration (20m, 1h30m, or minutes: 45) or a time (14:30).")
_MAC_ASK = """on run argv
  try
    set r to display dialog (item 1 of argv) default answer "30m" with title "ciqkit" \
buttons {"Cancel", "Pause"} default button "Pause" cancel button "Cancel"
    return text returned of r
  on error number -128
    return "\x1b"
  end try
end run"""
_TK_ASK = """import sys, tkinter as tk
from tkinter import simpledialog
root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True)
a = simpledialog.askstring('ciqkit', sys.argv[1], initialvalue='30m', parent=root)
print('\\x1b' if a is None else a)
"""


def ask_duration() -> str | None:
    """A small native input box. None when cancelled or none could be shown."""
    try:
        if sys.platform == "darwin":
            argv = ["osascript", "-e", _MAC_ASK, "--", _PROMPT]
        else:
            argv = [sys.executable, "-c", _TK_ASK, _PROMPT]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=600,
                           **_no_window())
    except Exception as exc:
        log.warning("could not show the input box: %s", exc)
        return None
    out = (r.stdout or "").strip()
    return None if r.returncode != 0 or out in ("", "\x1b") else out


def _alert(message: str) -> None:
    """Tell the person their answer was not understood (best effort)."""
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", "on run argv\ndisplay alert \"ciqkit\" "
                            "message (item 1 of argv)\nend run", "--", message],
                           capture_output=True, timeout=120)
        elif sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, "ciqkit", 0x40030)
    except Exception as exc:
        log.debug("alert not shown: %s", exc)   # the log line still carries it


# ── the icon ──────────────────────────────────────────────────────────────────
COLORS = {"busy": (52, 199, 89), "idle": None, "held": (255, 159, 10),
          "stopped": (255, 59, 48), "off": None}


def draw_icon(k: str, size: int = 64, fg=(255, 255, 255)):
    """The menu-bar / tray icon: a watch outline in ``fg`` -- the colour of the
    icons beside it (white on a dark bar, black on a light one; see
    ``bar_foreground``) -- with a coloured state badge at its lower right:
    green dot busy, amber pause bars held, red square stopped. Idle has no
    badge; off (no broker) is the outline at half strength.

    Not a macOS template image: a template is drawn in one colour, which would
    drop the badge, and the badge is the point."""
    from PIL import Image, ImageDraw
    big = size * 4                                  # drawn large, then downsampled
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = big / 64.0
    line = fg + ((255 if k != "off" else 128),)
    # straps, then the case as a thick ring over them
    d.rounded_rectangle((22 * u, 2 * u, 42 * u, 16 * u), radius=3 * u, fill=line)
    d.rounded_rectangle((22 * u, 48 * u, 42 * u, 62 * u), radius=3 * u, fill=line)
    d.ellipse((10 * u, 10 * u, 54 * u, 54 * u), fill=line)
    d.ellipse((17 * u, 17 * u, 47 * u, 47 * u), fill=(0, 0, 0, 0))
    # crown
    d.rounded_rectangle((53 * u, 27 * u, 58 * u, 37 * u), radius=1.5 * u, fill=line)
    # hands at ten past ten, so it reads as a watch even without a badge
    cx = cy = 32 * u
    d.line((cx, cy, cx, 23 * u), fill=line, width=int(3.5 * u))
    d.line((cx, cy, 38 * u, 29 * u), fill=line, width=int(3.5 * u))
    color = COLORS.get(k)
    if color:
        bx, by, r = 46 * u, 46 * u, 15 * u
        # a clear gap around the badge so it stays legible on the outline
        d.ellipse((bx - r - 3 * u, by - r - 3 * u, bx + r + 3 * u, by + r + 3 * u),
                  fill=(0, 0, 0, 0))
        d.ellipse((bx - r, by - r, bx + r, by + r), fill=color + (255,))
        w = (255, 255, 255, 255)
        if k == "held":
            d.rectangle((bx - 6.5 * u, by - 7 * u, bx - 2 * u, by + 7 * u), fill=w)
            d.rectangle((bx + 2 * u, by - 7 * u, bx + 6.5 * u, by + 7 * u), fill=w)
        elif k == "stopped":
            d.rectangle((bx - 6 * u, by - 6 * u, bx + 6 * u, by + 6 * u), fill=w)
        elif k == "busy":
            d.ellipse((bx - 5 * u, by - 5 * u, bx + 5 * u, by + 5 * u), fill=w)
    return img.resize((size, size), Image.LANCZOS)


def bar_foreground(status_item=None) -> tuple:
    """The colour of the other icons in the bar: white on a dark menu bar or
    taskbar, black on a light one. White when it cannot tell."""
    white, black = (255, 255, 255), (0, 0, 0)
    try:
        if sys.platform == "darwin" and status_item is not None:
            name = str(status_item.button().effectiveAppearance().name())
            return white if "Dark" in name else black
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows"
                                r"\CurrentVersion\Themes\Personalize") as k:
                light, _ = winreg.QueryValueEx(k, "SystemUsesLightTheme")
            return black if light else white
    except Exception as exc:
        log.debug("bar colour unknown: %s", exc)
    return white


# ── running it ────────────────────────────────────────────────────────────────
def _lock_path() -> str:
    return os.path.join(paths.runtime_dir(), "panel.lock")


def _take_singleton():
    """The panel's own OS file lock: one panel per user, released by the kernel
    if it dies. None when another panel holds it."""
    from ._compat import open_lock_file, try_lock
    fd = open_lock_file(_lock_path())
    if try_lock(fd):
        return fd
    os.close(fd)
    return None


@dataclass
class _Poller:
    """Reads the world on its own thread so the UI never waits on a socket."""
    auto: bool
    state: State = field(default_factory=lambda: State(now=time.time()))
    _broker_at: float = 0.0
    _sim_at: float = 0.0

    def tick(self) -> State:
        now = time.time()
        h, err = read_hold(now)
        broker, pids, started = self.state.broker, self.state.sim_pids, self.state.sim_started
        if now - self._broker_at >= BROKER_POLL_S:
            broker, self._broker_at = read_broker(), now
        if now - self._sim_at >= SIM_POLL_S:
            (pids, started), self._sim_at = read_simulator(), now
        self.state = State(now=now, hold=h, broker=broker, sim_pids=pids,
                           sim_started=started, hold_error=err)
        return self.state


def run(auto: bool) -> int:
    import pystray

    lock = _take_singleton()
    if lock is None:
        log.info("a panel is already running")
        return 0
    poller = _Poller(auto=auto)
    st = poller.tick()
    on_mac = sys.platform == "darwin"
    shown: dict = {"menu": None, "kind": None, "title": None, "tip": None}
    stop = threading.Event()

    def on_main(fn):
        # AppKit objects belong to the main thread; pystray's darwin backend
        # rebuilds its NSMenu wherever it is called from.
        if on_mac:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(fn)
        else:
            fn()

    def act(action: str):
        def work():
            try:
                if action == "hide":
                    stop.set()
                    on_main(icon.stop)
                    return
                line = apply(action, broker_running=poller.state.broker is not None,
                             ask=ask_duration, close_simulator=_close_simulator)
                log.info("%s -> %s", action, line)
            except ValueError as exc:
                log.warning("%s: %s", action, exc)
                _alert(str(exc))
            except Exception:
                log.exception("%s failed", action)
            refresh(poller.tick())
        # Off the UI thread: dialogs and closing the simulator take a while.
        threading.Thread(target=work, daemon=True).start()

    def build_menu(model):
        out = []
        for it in model:
            if it is None:
                out.append(pystray.Menu.SEPARATOR)
            elif it.action is None:
                out.append(pystray.MenuItem(it.label, None, enabled=False))
            else:
                out.append(pystray.MenuItem(
                    it.label, (lambda a: lambda _i, _m: act(a))(it.action),
                    enabled=it.enabled))
        return pystray.Menu(*out)

    def refresh(st: State):
        model = menu_model(st)
        k, title, tip = kind(st), bar_title(st), tooltip(st)

        def apply_ui():
            # Only what changed: replacing the menu while it is open closes it.
            if model != shown["menu"]:
                icon.menu = build_menu(model)
                icon.update_menu()
                shown["menu"] = model
            # The bar turns light or dark with the wallpaper and the system
            # appearance, so the outline colour is part of what is drawn.
            fg = bar_foreground(getattr(icon, "_status_item", None))
            if (k, fg) != shown["kind"]:
                icon.icon = draw_icon(k, fg=fg)
                shown["kind"] = (k, fg)
            if tip != shown["tip"]:
                icon.title = tip
                shown["tip"] = tip
            if on_mac and title != shown["title"]:
                try:
                    icon._status_item.button().setTitle_(title)   # pystray has no API
                except Exception as exc:
                    log.debug("menu-bar title not set: %s", exc)
                shown["title"] = title
        on_main(apply_ui)

    def loop(_icon):
        _icon.visible = True
        if on_mac:
            try:
                import AppKit
                # A menu-bar item, not an app: no Dock icon, no app menu.
                AppKit.NSApplication.sharedApplication().setActivationPolicy_(
                    AppKit.NSApplicationActivationPolicyAccessory)
            except Exception as exc:
                log.debug("activation policy not set: %s", exc)
        quiet, was_held = None, poller.state.hold is not None
        refresh(poller.state)
        while not stop.wait(TICK_S):
            cur = poller.tick()
            refresh(cur)
            held = cur.hold is not None
            if was_held and not held:
                try:
                    _icon.notify("Simulator use resumes.", "ciqkit")
                except Exception as exc:
                    log.debug("notification not shown: %s", exc)
            was_held = held
            leave, quiet = should_exit(cur, quiet, auto)
            if leave:
                log.info("no broker and no hold for %.0f s; leaving", AUTO_EXIT_IDLE_S)
                on_main(_icon.stop)
                return

    icon = pystray.Icon("ciqkit", draw_icon(kind(st)), tooltip(st), build_menu(menu_model(st)))
    shown.update(menu=menu_model(st), tip=tooltip(st))
    try:
        icon.run(setup=lambda i: threading.Thread(target=loop, args=(i,), daemon=True).start())
    finally:
        stop.set()
        from ._compat import unlock
        try:
            unlock(lock)
            os.close(lock)
        except OSError:
            pass
    return 0


def autostart_enabled() -> bool:
    if os.environ.get("CIQKIT_PANEL", "").strip().lower() in _ENV_OFF:
        return False
    if os.environ.get("CI"):
        return False
    if sys.platform not in ("darwin", "win32"):
        return False
    import importlib.util
    return importlib.util.find_spec("pystray") is not None


def spawn(auto: bool = True, log_path: str | None = None) -> bool:
    """Start a detached panel. Returns False when it is off or cannot run here.
    A second panel exits on its own singleton lock, so calling this when one
    already runs is harmless."""
    if not autostart_enabled():
        return False
    from ._compat import detached_popen
    log_path = log_path or os.path.join(paths.runtime_dir(), "panel.log")
    # -I like the broker that runs this, when it does: the same interpreter
    # with the same isolation from PYTHON* variables.
    argv = ([sys.executable] + (["-I"] if sys.flags.isolated else [])
            + ["-m", "ciqkit.panel"] + (["--auto"] if auto else []))
    env = dict(os.environ)
    env.pop("CIQKIT_LEASES_HELD", None)
    with open(log_path, "a") as logf:
        detached_popen(argv, env=env, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL)
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="ciqkit panel",
        description="The control panel: a menu-bar (macOS) or tray (Windows) icon "
                    "showing what ciqkit does with the simulator, with Pause, Stop "
                    "and Resume. The broker starts it by itself (CIQKIT_PANEL=0 "
                    "turns that off).")
    ap.add_argument("--foreground", action="store_true",
                    help="run in this terminal instead of in the background")
    ap.add_argument("--auto", action="store_true",
                    help="leave once no broker and no hold has been there for a minute "
                         "(how the broker starts it)")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    if sys.platform not in ("darwin", "win32"):
        print("error: the panel needs macOS or Windows; use `ciqkit hold` / "
              "`ciqkit resume`", file=sys.stderr)
        return 1
    import importlib.util
    if importlib.util.find_spec("pystray") is None:
        print('error: the panel needs the panel extra:  pip install "ciqkit[panel]"',
              file=sys.stderr)
        return 1
    if not args.foreground:
        from ._compat import detached_popen
        logp = os.path.join(paths.runtime_dir(), "panel.log")
        with open(logp, "a") as logf:
            detached_popen([sys.executable, "-m", "ciqkit.panel", "--foreground"]
                           + (["--auto"] if args.auto else []),
                           stdout=logf, stderr=logf, stdin=subprocess.DEVNULL)
        print("ciqkit panel started (menu bar / tray). `Hide panel` closes it.",
              file=sys.stderr)
        return 0
    logging.basicConfig(level=os.environ.get("CIQKIT_LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s panel %(levelname)s %(message)s")
    return run(auto=args.auto)


if __name__ == "__main__":
    # `python -m ciqkit.panel` is what spawn() runs: it is already detached.
    a = sys.argv[1:]
    sys.exit(main(a if "--foreground" in a else ["--foreground", *a]))
