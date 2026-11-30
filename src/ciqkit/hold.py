"""The user hold: "I have the computer; nothing may drive the simulator".

One small JSON file, ``sim.hold``, in the private runtime dir. Anything that
would move the simulator's window or send it input (broker, leases, capture)
asks :func:`current` first. Stdlib-only and outside ``sim/`` so ``leases.py``
and ``capture/`` can import it without breaking the one-direction layering.

Only a person lifts a hold (``ciqkit resume``); it is deliberately not an MCP
tool. Never writes to stdout and never exits: callers decide what to do.
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass

from . import paths

VERSION = 1

# Windows: open() does not set FILE_SHARE_DELETE, so replacing or deleting the
# file while another process has it open (the broker polls it, every gesture and
# lease acquire reads it) raises PermissionError, and a reader racing a delete
# sees one too. Neither is a verdict about the hold: retry for a moment.
_PERM_TRIES = 20
_PERM_SLEEP_S = 0.025


def _retry_perm(fn):
    """Call ``fn()``, retrying briefly while it raises PermissionError."""
    for i in range(_PERM_TRIES):
        try:
            return fn()
        except PermissionError:
            if i == _PERM_TRIES - 1:
                raise
            time.sleep(_PERM_SLEEP_S)
MODES = ("pause", "stop")


@dataclass(frozen=True)
class Hold:
    until: float | None          # epoch seconds; None = until the user resumes
    mode: str = "pause"          # "pause" keeps the queue, "stop" cancels it
    reason: str = ""
    who: str = "user"
    since: float = 0.0

    @property
    def indefinite(self) -> bool:
        return self.until is None

    def resume_in_s(self, now: float | None = None) -> float | None:
        if self.until is None:
            return None
        return max(0.0, self.until - (time.time() if now is None else now))

    def to_dict(self, now: float | None = None) -> dict:
        d = {"since": self.since, "until": self.until, "mode": self.mode,
             "reason": self.reason, "who": self.who, "version": VERSION,
             "until_local": (time.strftime("%H:%M", time.localtime(self.until))
                             if self.until is not None else None),
             "resume_in_s": self.resume_in_s(now)}
        return d


_vetted: set[str] = set()


def path() -> str:
    """Where the hold file is. Cheap: the runtime dir is ownership-checked once
    per process (per resolved base dir), not on every call -- check() runs per
    gesture, and on Windows runtime_dir() rewrites the dir's DACL each time.
    Writers go through :func:`_write_path`, which re-checks in full."""
    base = paths._base_dir()
    if base not in _vetted:
        paths.runtime_dir()
        _vetted.add(base)
    return os.path.join(base, "sim.hold")


def _write_path() -> str:
    """The hold file's path with the full private-dir check (writes are rare)."""
    return os.path.join(paths.runtime_dir(), "sim.hold")


def _from_dict(d: dict) -> Hold:
    mode = d.get("mode", "pause")
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    until = d.get("until")
    if mode == "stop" or until is None:
        until = None
    else:
        until = float(until)
        if not math.isfinite(until):
            # NaN fails every comparison (it would read as expired and be
            # deleted); inf cannot be formatted. Both are a corrupt file, and a
            # corrupt file is held (the caller's ValueError -> _unreadable).
            raise ValueError(f"until must be finite, not {until!r}")
    return Hold(until=until, mode=mode, reason=str(d.get("reason") or ""),
                who=str(d.get("who") or "user"), since=float(d.get("since") or 0.0))


def _read(p: str) -> Hold | None:
    def _slurp() -> bytes:
        with open(p, "rb") as f:
            return f.read()
    try:
        # A transient sharing violation / delete-pending state is retried, so a
        # `ciqkit resume` racing a reader is not read as an unreadable (hence
        # indefinite) hold. Still failing after the retries is unreadable.
        raw = _retry_perm(_slurp)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return _unreadable(p, exc)
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        return _from_dict(data)
    except (ValueError, TypeError) as exc:
        return _unreadable(p, exc)


def _unreadable(p: str, exc: Exception) -> Hold:
    # Fail safe for the person at the keyboard: a hold file we cannot parse
    # means somebody asked for the machine, so keep everything off the
    # simulator rather than guess "not held" and steal their mouse. It stays
    # held until `ciqkit resume` removes the file.
    return Hold(until=None, mode="pause", who="unknown", since=0.0,
                reason=f"unreadable hold file {p}: {exc}")


def current(now: float | None = None) -> Hold | None:
    """The active hold, or None. An expired timed hold reads as None."""
    now = time.time() if now is None else now
    p = path()
    h = _read(p)
    if h is None or h.until is None or h.until > now:
        return h
    # Expired: tidy up best-effort. Never `unlink(p)` after a re-read: a hold
    # set between the read and the unlink would be deleted. Move the file aside
    # (atomic), judge what was really moved, and put it back if it is live.
    tomb = f"{p}.expired.{os.getpid()}.{time.monotonic_ns()}"
    try:
        os.rename(p, tomb)
    except OSError:
        # Gone already (someone else tidied), or locked (Windows): expired either way.
        return None
    moved = _read(tomb)
    if moved is not None and (moved.until is None or moved.until > now):
        # Not the expired one after all: a new hold landed before the rename.
        try:
            os.link(tomb, p)            # no-clobber: an even newer hold at p wins
        except FileExistsError:
            moved = _read(p) or moved
        except OSError:
            try:
                os.replace(tomb, p)     # no hard links on this filesystem
            except OSError:
                pass  # tombstone is dropped below; the hold's owner rewrites it
        try:
            os.unlink(tomb)
        except OSError:
            pass  # already moved back by the replace
        return moved
    try:
        os.unlink(tomb)
    except OSError:
        pass  # tombstone already gone
    return None


def _write(h: Hold) -> None:
    p = _write_path()
    body = json.dumps(h.to_dict(), sort_keys=True).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".sim.hold.", dir=os.path.dirname(p))
    try:
        with os.fdopen(fd, "wb") as f:   # binary: no text-mode \r\n on Windows
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        _retry_perm(lambda: os.replace(tmp, p))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass  # temp already gone
        raise


def set_hold(*, seconds: float | None = None, until: float | None = None,
             indefinite: bool = False, mode: str = "pause", reason: str = "",
             who: str = "user", now: float | None = None) -> Hold:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, not {mode!r}")
    now = time.time() if now is None else now
    given = sum(x for x in (seconds is not None, until is not None, indefinite))
    if mode == "stop":
        end = None                      # stop is indefinite by definition
    elif given != 1:
        raise ValueError("give exactly one of seconds, until, indefinite")
    elif indefinite:
        end = None
    elif seconds is not None:
        if seconds <= 0:
            raise ValueError("duration must be positive")
        end = now + seconds
    else:
        end = float(until)
    if end is not None and not math.isfinite(end):
        raise ValueError("the hold's end must be a finite time")
    h = Hold(until=end, mode=mode, reason=reason, who=who, since=now)
    _write(h)
    return h


def clear() -> bool:
    """Remove the hold. True if one was there (even an unreadable file)."""
    try:
        _retry_perm(lambda: os.unlink(path()))
    except FileNotFoundError:
        return False
    return True


def extend(seconds: float, now: float | None = None) -> Hold:
    """Push a timed pause out by `seconds` (from its end, or from now if lapsed)."""
    now = time.time() if now is None else now
    h = current(now)
    if h is None:
        raise ValueError("no hold to extend")
    if h.indefinite:
        raise ValueError("the hold is already indefinite")
    if seconds <= 0:
        raise ValueError("duration must be positive")
    new = Hold(until=h.until + seconds, mode=h.mode, reason=h.reason,
               who=h.who, since=h.since)
    _write(new)
    return new


_DUR = re.compile(r"(\d+(?:\.\d+)?)([hms])")


def parse_duration(text: str) -> float:
    """'90s', '5m', '1h30m', '2h' -> seconds. ValueError on anything else."""
    s = (text or "").strip().lower().replace(" ", "")
    if not s:
        raise ValueError("empty duration")
    pos, total = 0, 0.0
    for m in _DUR.finditer(s):
        if m.start() != pos:
            break
        total += float(m.group(1)) * {"h": 3600, "m": 60, "s": 1}[m.group(2)]
        pos = m.end()
    if pos != len(s) or total <= 0:
        raise ValueError(f"bad duration {text!r} (try 90s, 10m, 1h30m)")
    return total


def parse_clock(text: str, now: float | None = None) -> float:
    """'14:30' -> epoch of its next occurrence in local time."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"bad time {text!r} (use HH:MM, 24-hour)")
    now = time.time() if now is None else now
    lt = time.localtime(now)
    target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, int(m.group(1)),
                          int(m.group(2)), 0, 0, 0, -1))
    if target <= now:
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, int(m.group(1)),
                              int(m.group(2)), 0, 0, 0, -1))
    return target


def describe(h: Hold, now: float | None = None) -> str:
    who = "the user" if h.who == "user" else h.who
    tail = f" ({h.reason})" if h.reason else ""
    if h.mode == "stop":
        return f"simulator stopped by {who}{tail}"
    if h.until is None:
        return f"simulator paused by {who} until they resume{tail}"
    left = h.resume_in_s(now) or 0.0
    mins = max(1, int(round(left / 60))) if left > 0 else 0
    clock = time.strftime("%H:%M", time.localtime(h.until))
    return f"simulator paused by {who} until {clock} ({mins} min left){tail}"


class SimulatorHeld(RuntimeError):
    """Raised when the user holds the simulator and something tried to drive it.

    A RuntimeError rather than a SimError/LeaseTimeout so this module stays at the
    bottom of the layering; the broker and leases map it onto their own errors.
    """

    def __init__(self, h: Hold):
        super().__init__(describe(h))
        self.hold = h


def check() -> None:
    """Raise :class:`SimulatorHeld` if a hold is active; cheap (one stat when not held)."""
    if not os.path.exists(path()):
        return
    h = current()
    if h is not None:
        raise SimulatorHeld(h)
