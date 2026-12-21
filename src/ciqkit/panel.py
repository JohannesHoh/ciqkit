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


def _is_loopback_http(url: str) -> bool:
    """True for an http URL whose HOST is this machine. Judged on the parsed
    host, not the text's start: ``http://localhost.evil.example`` and
    ``http://127.0.0.1@evil.example`` both begin like a local address, and the
    panel opens this URL in the user's browser on a click."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url)
        _ = u.port    # raises ValueError on a port that is not a number
    except ValueError:
        return False
    return (u.scheme == "http" and u.username is None and u.password is None
            and u.hostname in ("127.0.0.1", "localhost", "::1"))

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
    origins: dict = field(default_factory=dict)     # client_pid -> Origin


@dataclass(frozen=True)
class Origin:
    """Where a job came from: the session or shell of the process that submitted it."""
    pid: int
    where: str = ""                 # the submitter's directory, last part (the repo)
    via: str = ""                   # "Claude session fae518cc", "Terminal", ...
    url: str | None = None          # a page showing that session (waterplane)
    app_pid: int | None = None      # the GUI app holding that shell, to bring forward
    tmux: tuple | None = None       # (socket, pane) when the shell is in tmux

    def link(self) -> tuple[str, str] | None:
        """(button label, action) or None when there is nothing to open."""
        if self.url:
            return "Open session", f"open:{self.pid}"
        if self.app_pid:
            return "Show terminal", f"open:{self.pid}"
        return None


@dataclass(frozen=True)
class JobRow:
    """One line of the panel's job list."""
    text: str                       # "▶ shots · 2 min"
    who: str = ""                   # "ciqkit · Claude session fae518cc"
    link: tuple | None = None       # (label, action) or None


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


@dataclass(frozen=True)
class View:
    """What the big panel (the window under the icon) shows. Pure, like the menu."""
    kind: str
    headline: str               # Busy / Idle / Paused / Stopped / Broker not running
    detail: str                 # the one line under it
    jobs: tuple                 # JobRows, one per live job
    facts: tuple                # broker and simulator uptime
    buttons: tuple              # Items, in the panel's order
    primary: str | None         # the action drawn as the default button
    parallel: tuple = ()        # JobRows, one per busy lane ("In parallel"); read-only
    parallel_totals: str = ""   # the totals fact line; "" when there is nothing to say
    has_parallel: bool = False  # the broker reported lanes: show the section at all


_HEADLINES = {"busy": "Busy", "idle": "Idle", "off": "Broker not running",
              "held": "Paused", "stopped": "Stopped"}
_JOB_MARK = {"running": "\u25b6", "queued": "\u2022", "paused": "\u2016"}


def view(st: State) -> View:
    k = kind(st)
    h = st.hold
    live = _live_jobs(st.broker) if st.broker is not None else []
    running = [j for j in live if j.get("state") == "running"]
    if k == "held":
        if h.indefinite:
            detail = "until you resume"
        else:
            detail = (f"resumes in {fmt_clock(h.resume_in_s(st.now) or 0.0)} "
                      f"(at {time.strftime('%H:%M', time.localtime(h.until))})")
    elif k == "stopped":
        detail = "jobs cancelled; the simulator stays off until you resume"
    elif running:
        took = running[0].get("running_s")
        detail = _job_name(running[0]) + (f" \u00b7 {fmt_dur(took)}" if took is not None else "")
    elif k == "idle":
        detail = "nothing to do"
    else:
        detail = "a pause still works: it applies when a broker starts"
    if h is not None and h.who not in ("user", "panel"):
        detail += f" \u00b7 by {h.who}"
    if h is not None and h.reason:
        detail += f" \u00b7 {h.reason[:40]}"
    jobs = []
    for j in live[:6]:
        state = j.get("state", "?")
        word = "held" if (h is not None and state != "running") else state
        took = j.get("running_s") if state == "running" else None
        mark = _JOB_MARK.get(state, "\u2022")
        if took is None and state != "running" and j.get("created"):
            word += f" {fmt_dur(max(0.0, st.now - j['created']))}"
        text = f"{mark} {_job_name(j)} \u00b7 " + (fmt_dur(took) if took is not None else word)
        jobs.append(JobRow(text, *_who(j, st.origins)))
    if len(live) > 6:
        jobs.append(JobRow(f"and {len(live) - 6} more"))
    facts = []
    if st.hold_error:
        facts.append(f"Hold file: {st.hold_error[:60]}")
    if st.broker is not None and st.broker.get("broker_uptime_s") is not None:
        facts.append(f"Broker up {fmt_dur(st.broker['broker_uptime_s'])}")
    if st.sim_pids:
        facts.append("Simulator open" + ("" if st.sim_started is None
                                         else f" for {fmt_dur(st.now - st.sim_started)}"))
    elif st.sim_pids == []:
        facts.append("Simulator closed")
    timed = h is not None and h.mode == "pause" and not h.indefinite
    buttons = (
        Item("Resume", "resume", enabled=h is not None),
        Item(f"+{EXTEND_S // 60} min", f"extend:{EXTEND_S}", enabled=timed),
        Item("5 min", "pause:300"), Item("15 min", "pause:900"), Item("1 hour", "pause:3600"),
        Item("Until I resume", "pause:indefinite",
             enabled=not (h is not None and h.mode == "pause" and h.indefinite)),
        Item("For or until\u2026", "pause:ask"),
        Item("Stop simulator", "stop", enabled=not (h is not None and h.mode == "stop")),
    )
    lanes = st.broker.get("lanes") if st.broker is not None else None
    has_par = isinstance(lanes, list)
    prows = parallel_rows(lanes, st.origins) if has_par else []
    ptot = parallel_totals(st.broker.get("totals") or {}) if has_par else ""
    return View(kind=k, headline=_HEADLINES[k], detail=detail, jobs=tuple(jobs),
                facts=tuple(facts), buttons=buttons,
                primary="resume" if h is not None else None,
                parallel=tuple(prows), parallel_totals=ptot,
                has_parallel=has_par and bool(prows or ptot))


def _lane_what(ln: dict) -> str:
    proj = os.path.basename(str(ln.get("project") or "").rstrip("/\\"))
    return " ".join(b for b in (proj, str(ln.get("device") or "")) if b)


def parallel_rows(lanes: list, origins: dict) -> list[JobRow]:
    """One row per busy lane: what, where, how long, how far. Idle slots are
    folded into one compact line so an empty box does not look like work."""
    rows = []
    builds = [ln for ln in lanes if ln.get("kind") == "build"]
    for ln in lanes:
        k, state = ln.get("kind"), ln.get("state")
        if k == "build" or state not in ("running", "held"):
            continue
        where = ln.get("where")
        name = {"simulator": "Simulator", "headless": "Unit tests"}.get(k, str(ln.get("label") or k))
        bits = [name + (f" @ {where}" if where and where != "local" else "")]
        if state == "held":
            bits.append("held")
        what = _lane_what(ln)
        if what:
            bits.append(what)
        pr = ln.get("progress") or {}
        if pr.get("total"):
            bits.append(f"{pr.get('done', 0)}/{pr['total']}")
        if ln.get("running_s") is not None:
            bits.append(fmt_dur(ln["running_s"]))
        mark = {"simulator": "\u25b6", "headless": "\U0001f9ea"}.get(k, "\u2699")
        rows.append(JobRow(f"{mark} " + " \u00b7 ".join(bits), *_who(ln, origins)))
    for ln in builds:
        if ln.get("state") != "running":
            continue
        bits = ["Build"] + ([w] if (w := _lane_what(ln)) else [])
        if ln.get("running_s") is not None:
            bits.append(fmt_dur(ln["running_s"]))
        rows.append(JobRow("\u2699 " + " \u00b7 ".join(bits), *_who(ln, origins)))
    # The "builds waiting" summary lane carries ``queued`` (and is "idle" when
    # nothing waits): it is not a worker slot, so it never counts toward N of M.
    slots = [ln for ln in builds if "queued" not in ln
             and ln.get("state") in ("running", "idle")]
    busy = sum(1 for ln in slots if ln.get("state") == "running")
    waiting = sum(int(ln.get("queued") or 0) for ln in builds)
    if waiting or (busy and busy < len(slots)):
        bits = [f"{busy} of {len(slots)} busy"] if slots else []
        if waiting:
            bits.append(f"{waiting} waiting")
        rows.append(JobRow("\u2699 Builds \u00b7 " + ", ".join(bits)))
    return rows


def parallel_totals(t: dict) -> str:
    """The non-zero parts of the broker's running totals, as one line."""
    parts = []
    n = int(t.get("jobs_done") or 0)
    if n:
        extra = [f"{int(t[k])} {w}" for k, w in (("jobs_failed", "failed"),
                                                 ("jobs_cancelled", "cancelled"))
                 if t.get(k)]
        parts.append(f"Done: {n} job{'' if n == 1 else 's'}"
                     + (f" ({', '.join(extra)})" if extra else ""))
    if t.get("build_s_off_lane"):
        b = f"builds off the simulator {fmt_dur(t['build_s_off_lane'])}"
        if t.get("overlap_s"):
            b += f", {fmt_dur(t['overlap_s'])} of it in parallel"
        parts.append(b)
    ok, bad, n = (int(t.get(k) or 0) for k in ("headless_passed", "headless_failed",
                                                "headless_done"))
    if ok or bad:
        parts.append("unit tests " + " ".join(
            x for x in (f"{ok} \u2713" if ok else "", f"{bad} \u2717" if bad else "") if x))
    elif n:
        parts.append(f"unit tests {n}")
    return " \u00b7 ".join(parts)


def _who(j: dict, origins: dict) -> tuple[str, tuple | None]:
    """The job's submitter for the list: its repo and session, and what opens it."""
    pid = j.get("client_pid")
    o = origins.get(pid) if pid else None
    if o is None:
        bits = [str(j["owner"])] if j.get("owner") else []
        if pid:
            bits.append(f"pid {pid}")
        return " \u00b7 ".join(bits), None
    bits = [b for b in (o.where, o.via or (str(j.get("owner") or "") or f"pid {pid}")) if b]
    return " \u00b7 ".join(bits), o.link()


@dataclass(frozen=True)
class Strip:
    """The always-visible strip (macOS): one line and the one button that matters."""
    kind: str
    text: str
    button: str
    action: str


def strip(st: State) -> Strip:
    """While paused or stopped the button is Resume; otherwise it is the 5-minute
    pause, because that is the button a person needs fast: the simulator takes
    the front and the pointer while it works, and a menu has closed by then."""
    k = kind(st)
    h = st.hold
    if k == "held":
        left = "" if h.indefinite else f" \u00b7 {fmt_clock(h.resume_in_s(st.now) or 0.0)}"
        return Strip(k, f"Paused{left}", "Resume", "resume")
    if k == "stopped":
        return Strip(k, "Stopped", "Resume", "resume")
    v = view(st)
    text = f"Busy \u00b7 {v.detail}" if k == "busy" else _HEADLINES[k]
    return Strip(k, text, f"Pause {PRESETS[0][0] // 60} min", f"pause:{PRESETS[0][0]}")


def fmt_clock(s: float) -> str:
    """A countdown inside the panel, where "resumes in" says what it is: 4:07."""
    s = max(0, int(round(s)))
    h, rem = divmod(s, 3600)
    return f"{h}:{rem // 60:02d}:{rem % 60:02d}" if h else f"{rem // 60}:{rem % 60:02d}"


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


def read_preview() -> tuple[bytes | None, str]:
    """The watch as the simulator shows it now: (PNG bytes, "") or (None, why).
    Through the broker's PEEK when one runs (it may hold the Screen Recording
    grant through ciqkit.app); otherwise one passive grab here, as `sim peek`
    does. Read-only either way, so a hold does not stop it."""
    import base64
    try:
        from .sim.client import BrokerNotRunning, Client, _peek_direct
    except Exception as exc:
        return None, f"preview needs the sim extra ({exc})"
    try:
        r = Client(autospawn=False).peek("watch")
    except BrokerNotRunning:
        r = _peek_direct(None, "watch")
    except Exception as exc:
        return None, str(exc)
    b64 = r.get("png_b64")
    if r.get("ok") and b64:
        return base64.b64decode(b64), ""
    if r.get("screen_recording") is False:
        return None, "no preview: this process may not record the screen"
    code = r.get("code") or ""
    if code == "no_simulator":
        return None, "no simulator open"
    return None, str(r.get("error") or code or "no preview")[:80]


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


# Terminal and editor apps a shell runs in, by executable name (Windows), so the
# list can say "Windows Terminal" there. macOS finds any .app on the way up.
_WIN_HOSTS = {"windowsterminal.exe": "Windows Terminal", "code.exe": "VS Code",
              "conhost.exe": "Console", "pycharm64.exe": "PyCharm"}
_MAX_DEPTH = 16


def read_origin(pid: int) -> Origin:
    """Who submitted a job, from the process tree above ``client_pid``: the
    directory it ran in, a waterplane session it belongs to (and that session's
    page), else the terminal app it runs in. Best effort and read-only; a part it
    cannot tell is left empty."""
    try:
        if sys.platform == "darwin":
            return _origin_mac(pid)
        if sys.platform == "win32":
            return _origin_win(pid)
    except Exception as exc:
        log.debug("origin of %s: %s", pid, exc)
    return Origin(pid)


def _run(argv: list) -> str:
    r = subprocess.run(argv, capture_output=True, text=True, timeout=5)
    return r.stdout if r.returncode == 0 else ""


def _env_of(pid: int) -> dict:
    """A process's environment as it started (``ps -E``; own processes only)."""
    out = _run(["ps", "-wwE", "-o", "command=", "-p", str(pid)])
    return dict(t.split("=", 1) for t in out.split() if "=" in t and t[0].isupper())


def _is_gui_app(pid: int) -> bool:
    """A process macOS runs as an app with a Dock icon (Terminal, iTerm2, VS
    Code), which can be brought forward; not a helper or an interpreter."""
    try:
        import AppKit
    except ImportError:
        return True     # no PyObjC: the path test alone
    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return app is not None and \
        app.activationPolicy() == AppKit.NSApplicationActivationPolicyRegular


def _origin_mac(pid: int) -> Origin:
    chain = []              # (pid, comm) from the submitter up
    p = pid
    while p > 1 and len(chain) < _MAX_DEPTH:
        line = _run(["ps", "-o", "ppid=,comm=", "-p", str(p)]).strip()
        if not line:
            break
        ppid, _, comm = line.partition(" ")
        chain.append((p, comm.strip()))
        p = int(ppid)
    if not chain:
        return Origin(pid)
    cwd = _run(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"])
    where = next((os.path.basename(x[1:].rstrip("/")) for x in cwd.splitlines()
                  if x.startswith("n")), "")
    env: dict = {}
    for p, _comm in chain:
        for k, v in _env_of(p).items():
            env.setdefault(k, v)
        if "WATERPLANE_SESSION_ID" in env:
            break
    sid, api = env.get("WATERPLANE_SESSION_ID"), env.get("WATERPLANE_API")
    if sid and api and _is_loopback_http(api):
        # waterplane's web app opens a session from the hash (#a=<id>)
        return Origin(pid, where, f"Claude session {sid}", url=f"{api.rstrip('/')}/#a={sid}")
    # The app's own process, not a helper bundle inside it (VS Code's terminals
    # hang off "Code Helper.app", which cannot be brought forward).
    # Only a real app: python.org's and Homebrew's framework Python runs from
    # inside a Python.app too, and a script's own interpreter cannot be shown.
    apps = [(p, c) for p, c in chain if ".app/Contents/MacOS/" in c and _is_gui_app(p)]
    app = next((a for a in apps if a[1].count(".app/") == 1), apps[-1] if apps else None)
    tmux = None
    if env.get("TMUX") and env.get("TMUX_PANE"):
        sock = env["TMUX"].split(",")[0]
        tmux = (sock, env["TMUX_PANE"])
        if app is None:     # a tmux server hangs off launchd: find the app via its client
            sess = _run(["tmux", "-S", sock, "display", "-p", "-t", tmux[1],
                         "#{session_name}"]).strip()
            clients = _run(["tmux", "-S", sock, "list-clients", "-t", sess,
                            "-F", "#{client_pid}"]).split() if sess else []
            if clients:
                up = _origin_mac(int(clients[0]))
                app = (up.app_pid, up.via) if up.app_pid else None
    claude = any(os.path.basename(c) == "claude" for _p, c in chain)
    if app is not None:
        name = app[1] if not app[1].startswith("/") else \
            app[1].split(".app/")[0].rsplit("/", 1)[-1]
        via = f"Claude Code in {name}" if claude else name
        return Origin(pid, where, via, app_pid=app[0], tmux=tmux)
    return Origin(pid, where, "Claude Code" if claude else "", tmux=tmux)


def _origin_win(pid: int) -> Origin:
    from . import _winapi
    parent = {p: (pp, exe) for p, pp, exe in _winapi.processes()}
    p, via, seen = pid, "", set()
    while p in parent and p not in seen and len(seen) < _MAX_DEPTH:
        seen.add(p)
        pp, exe = parent[p]
        if exe.lower() in _WIN_HOSTS:
            via = _WIN_HOSTS[exe.lower()]
            break
        p = pp
    return Origin(pid, "", via)


def open_origin(o: Origin) -> bool:
    """Show where a job came from: its session's page, or bring its terminal
    forward (and its tmux pane to the front of its window)."""
    try:
        if o.url:
            if sys.platform == "win32":
                os.startfile(o.url)     # noqa: S606 -- a local http URL we built
            else:
                subprocess.run(["open", o.url], timeout=10, check=False)
            return True
        if o.tmux:
            sock, pane = o.tmux
            subprocess.run(["tmux", "-S", sock, "select-window", "-t", pane], timeout=5,
                           capture_output=True, check=False)
            subprocess.run(["tmux", "-S", sock, "select-pane", "-t", pane], timeout=5,
                           capture_output=True, check=False)
        if o.app_pid and sys.platform == "darwin":
            import AppKit
            app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(o.app_pid)
            url = app.bundleURL() if app is not None else None
            if url is not None:
                # Through LaunchServices, as a Dock click would. NSRunningApplication's
                # activate is cooperative since macOS 14 and was ignored when the
                # panel asked: the front stayed with the panel.
                r = subprocess.run(["open", str(url.path())], timeout=10,
                                   capture_output=True, check=False)
                return r.returncode == 0
    except Exception as exc:
        log.warning("could not open where job came from: %s", exc)
    return False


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
    _origin_cache: dict = field(default_factory=dict)

    def tick(self) -> State:
        now = time.time()
        h, err = read_hold(now)
        broker, pids, started = self.state.broker, self.state.sim_pids, self.state.sim_started
        if now - self._broker_at >= BROKER_POLL_S:
            broker, self._broker_at = read_broker(), now
        if now - self._sim_at >= SIM_POLL_S:
            (pids, started), self._sim_at = read_simulator(), now
        origins = self._origins(broker)
        self.state = State(now=now, hold=h, broker=broker, sim_pids=pids,
                           sim_started=started, hold_error=err, origins=origins)
        return self.state

    def _origins(self, broker: dict | None) -> dict:
        """Each live job's submitter, looked up once per pid (a process tree
        does not change under a running pid)."""
        pids = {j.get("client_pid") for j in _live_jobs(broker or {})}
        pids |= {ln.get("client_pid") for ln in (broker or {}).get("lanes") or []
                 if isinstance(ln, dict)}
        pids -= {None}
        for gone in set(self._origin_cache) - pids:
            del self._origin_cache[gone]
        for pid in pids - set(self._origin_cache):
            self._origin_cache[pid] = read_origin(pid)
        return dict(self._origin_cache)


def _gui_module() -> str:
    """What draws the panel here: AppKit (PyObjC) on macOS, pystray elsewhere."""
    return "AppKit" if sys.platform == "darwin" else "pystray"


def run(auto: bool) -> int:
    lock = _take_singleton()
    if lock is None:
        log.info("a panel is already running")
        return 0
    if sys.platform == "darwin":
        # The kernel drops the lock when this process ends (terminate exits).
        from . import panel_mac
        return panel_mac.run(auto)
    import pystray
    poller = _Poller(auto=auto)
    st = poller.tick()
    big = None
    try:
        from .panel_win import TkPanel
        big = TkPanel(poller, lambda a: act(a))
    except Exception as exc:     # no tkinter: the tray menu alone still does it all
        log.info("no panel window (%s); the tray menu has every action", exc)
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
        # The default item is what a left click on the tray icon runs.
        out = ([pystray.MenuItem("Open panel", lambda _i, _m: big.open(), default=True),
                pystray.Menu.SEPARATOR] if big is not None else [])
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
    return importlib.util.find_spec(_gui_module()) is not None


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
    if importlib.util.find_spec(_gui_module()) is None:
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
