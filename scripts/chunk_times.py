#!/usr/bin/env python3
"""Summarise where a simulator session's time went, from brokerd.log.

Reads the INFO lines the broker writes:

  chunk done job=<id> ix=<n> kind=<kind> ok=<bool> secs=<x.x> [build_s|prebuild_s=<x> load_s=<x>]
  job done job=<id> state=<s> total_s=<x> run_s=<x> wait_s=<x> rewinds=<n> chunks=<n>
  simulator restart reason=<slug> job=<id|-> detail=...
  simulator restart done secs=<x.x>

A LOAD's build is `build_s` when it built in the lane, `prebuild_s` when the
off-lane pool built it first; both count as build time. A rewound LOAD that
re-pushes its prebuilt copy logs no prebuild_s, so each build counts once.

Restarts are counted as events: a `reason=` line opens one (the broker logs it
before anything else), and the capture layer's "restarting the Connect IQ
simulator" kill line and "restart done" line belong to the event open before
them. A kill or done line with no reason before it is a restart from a broker
that predates the reason line: counted, as `unlogged`. The kill line alone
cannot be the count: it is skipped when the restart found no simulator to kill.

Usage: python3 scripts/chunk_times.py [brokerd.log]   (default: runtime dir's brokerd.log)
Stdlib only.
"""
from __future__ import annotations

import os
import re
import sys
from collections import defaultdict

_KV = re.compile(r"(\w+)=(\S+)")


def _fields(line: str) -> dict:
    return dict(_KV.findall(line))


def _num(d: dict, k: str) -> float:
    try:
        return float(d.get(k, 0))
    except ValueError:
        return 0.0


def summarise(lines) -> dict:
    kinds = defaultdict(lambda: {"n": 0, "failed": 0, "secs": 0.0})
    out = {"kinds": kinds, "build_s": 0.0, "load_s": 0.0, "builds": 0, "loads": 0,
           "restarts": 0, "restart_s": 0.0, "jobs": 0, "total_s": 0.0,
           "run_s": 0.0, "wait_s": 0.0, "rewinds": 0,
           "restart_reasons": defaultdict(int)}
    reasons = out["restart_reasons"]
    # The restart event in progress: None, "reason" (reason line seen), or
    # "kill" (its kill line seen too, or an unlogged one's). A done line closes it.
    event = None
    for line in lines:
        if "chunk done " in line:
            f = _fields(line)
            k = kinds[f.get("kind", "?")]
            k["n"] += 1
            k["secs"] += _num(f, "secs")
            k["failed"] += f.get("ok") != "true"
            if "build_s" in f or "prebuild_s" in f:
                out["builds"] += 1
                out["build_s"] += _num(f, "build_s") + _num(f, "prebuild_s")
            if "load_s" in f:
                out["loads"] += 1
                out["load_s"] += _num(f, "load_s")
        elif "job done " in line:
            f = _fields(line)
            out["jobs"] += 1
            out["total_s"] += _num(f, "total_s")
            out["run_s"] += _num(f, "run_s")
            out["wait_s"] += _num(f, "wait_s")
            out["rewinds"] += int(_num(f, "rewinds"))
        elif "simulator restart reason=" in line:
            # Always a new restart: one that failed logs no done line.
            out["restarts"] += 1
            reasons[_fields(line).get("reason", "?")] += 1
            event = "reason"
        elif "restarting the Connect IQ simulator" in line:
            if event != "reason":
                # No reason line before it: an older broker's restart (or a
                # second kill with no done between: a failed restart, then
                # another).
                out["restarts"] += 1
                reasons["unlogged"] += 1
            event = "kill"
        elif "simulator restart done " in line:
            if event is None:
                # A done with nothing open: an old broker's restart that found
                # no simulator to kill, or a log cut mid-restart.
                out["restarts"] += 1
                reasons["unlogged"] += 1
            event = None
            out["restart_s"] += _num(_fields(line), "secs")
    return out


def render(s: dict) -> str:
    rows = [f"{'kind':<12}{'chunks':>8}{'failed':>8}{'secs':>10}{'avg':>8}"]
    for kind, k in sorted(s["kinds"].items(), key=lambda kv: -kv[1]["secs"]):
        rows.append(f"{kind:<12}{k['n']:>8}{k['failed']:>8}{k['secs']:>10.1f}"
                    f"{k['secs'] / k['n']:>8.1f}")
    rows += [
        "",
        f"LOAD split: build {s['build_s']:.1f}s over {s['builds']} builds, "
        f"push+verify {s['load_s']:.1f}s over {s['loads']} loads",
        f"simulator restarts: {s['restarts']} taking {s['restart_s']:.1f}s"
        + (" (" + ", ".join(f"{r} {n}" for r, n in sorted(
            s["restart_reasons"].items(), key=lambda kv: (-kv[1], kv[0]))) + ")"
           if s["restart_reasons"] else ""),
        f"jobs: {s['jobs']}, total {s['total_s']:.1f}s = running {s['run_s']:.1f}s "
        f"+ waiting {s['wait_s']:.1f}s; rewinds: {s['rewinds']}",
    ]
    return "\n".join(rows)


def main(argv: list) -> int:
    if len(argv) > 1:
        path = argv[1]
    else:
        from ciqkit import paths
        path = os.path.join(paths.runtime_dir(), "brokerd.log")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            print(render(summarise(fh)))
    except OSError as exc:
        print(f"chunk_times: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
