"""Work that runs beside the simulator without going through the broker.

Headless unit-test runs (scripts/unit_tests_headless.sh) register here so the
broker's STATUS can list them next to the simulator and build lanes. One small
JSON file per run under ``<runtime dir>/lanes/``. Stdlib-only and outside
``sim/`` (like hold.py), so the shell script's ``python3 -m ciqkit.lanes`` and
the broker both import it without breaking the layering.

A live entry whose pid is gone is dropped (the run was killed); a finished one
is kept for :data:`KEEP_S` so totals can count passes and fails, then pruned.
Best-effort throughout: a registry that cannot be written must never stop a
test run. Library functions never write to stdout; only the ``__main__`` CLI
prints (the path, on ``register``).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import uuid

from . import paths
from ._compat import pid_alive

KEEP_S = 900.0     # finished entries stay this long (15 min)
MAX_LIVE_S = 6 * 3600.0   # a run with no usable pid is dropped after this


def _dir() -> str:
    return paths.state_dir("lanes")


def _write(path: str, data: dict) -> None:
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".lane-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass    # S110: tmp already gone
        raise


def register(kind: str, where: str, label: str = "", project: str | None = None,
             device: str | None = None, pid: int | None = None,
             client_pid: int | None = None) -> str:
    """Record a run that starts now; returns the entry's path."""
    path = os.path.join(_dir(), f"{kind}-{uuid.uuid4().hex[:12]}.json")
    _write(path, {"kind": kind, "where": where, "label": label,
                  "project": os.path.basename(project.rstrip("/\\")) if project else None,
                  "device": device, "pid": os.getpid() if pid is None else pid,
                  "client_pid": client_pid, "started": time.time(),
                  "finished": None, "ok": None})
    return path


def finish(path: str, ok: bool) -> None:
    """Mark the entry at ``path`` finished. A missing entry is ignored."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data["finished"] = time.time()
        data["ok"] = bool(ok)
        _write(path, data)
    except (OSError, ValueError):
        pass    # S110: pruned or never written -- nothing to finish


def _entries(now: float, prune: bool = True) -> list[dict]:
    try:
        d = _dir()
        names = os.listdir(d)
    except OSError:
        return []
    out = []
    for name in names:
        if not name.endswith(".json"):
            continue
        p = os.path.join(d, name)
        try:
            with open(p, encoding="utf-8") as f:
                e = json.load(f)
            if not isinstance(e, dict):
                raise ValueError("not an object")
        except OSError:
            continue
        except ValueError:
            if prune:
                _rm(p)
            continue
        fin = e.get("finished")
        pid = e.get("pid")
        stale = ((fin is not None and now - fin > KEEP_S)
                 or (fin is None and isinstance(pid, int) and pid > 0
                     and not pid_alive(pid))
                 or (fin is None and now - (e.get("started") or now) > MAX_LIVE_S))
        if stale:
            if prune:
                _rm(p)
            continue
        out.append(e)
    return out


def _rm(p: str) -> None:
    try:
        os.unlink(p)
    except OSError:
        pass    # S110: another process pruned it first


def list_live(now: float | None = None) -> list[dict]:
    """Runs still going, oldest first. Prunes dead and expired entries."""
    now = time.time() if now is None else now
    return sorted((e for e in _entries(now) if e.get("finished") is None),
                  key=lambda e: e.get("started") or 0)


def list_recent(now: float | None = None) -> list[dict]:
    """Finished runs kept for totals (``ok`` says pass or fail)."""
    now = time.time() if now is None else now
    return sorted((e for e in _entries(now) if e.get("finished") is not None),
                  key=lambda e: e["finished"])


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python3 -m ciqkit.lanes")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("register")
    r.add_argument("kind")
    r.add_argument("--where", default="local")
    r.add_argument("--label", default="")
    r.add_argument("--project")
    r.add_argument("--device")
    r.add_argument("--pid", type=int)
    r.add_argument("--client-pid", type=int)
    f = sub.add_parser("finish")
    f.add_argument("path")
    f.add_argument("ok", choices=("ok", "fail"))
    a = ap.parse_args(argv)
    try:
        if a.cmd == "register":
            # No --pid: unknown (Git Bash's $$ is not a Windows pid), so it is
            # never judged dead -- only MAX_LIVE_S ends it.
            print(register(a.kind, a.where, a.label, a.project, a.device,
                           a.pid or 0, a.client_pid))
        else:
            finish(a.path, a.ok == "ok")
    except OSError as e:
        print(f"lanes: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
