"""``ciqkit hold`` / ``ciqkit resume`` -- tell ciqkit you are using the computer.

Usage::

    ciqkit hold 10m [--reason R]      pause for a duration (90s, 10m, 1h30m)
    ciqkit hold --until 14:30         pause until a clock time (next occurrence)
    ciqkit hold --indefinite          pause until you run `ciqkit resume`
    ciqkit hold --stop                cancel every job and keep the simulator off
    ciqkit hold --extend 15m          push a timed pause out
    ciqkit hold status
    ciqkit resume

The broker applies a hold at its next chunk boundary, so a running chunk
finishes first. JSON goes to stdout, a human line to stderr. Exit 2 on bad args.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import hold as holdlib


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        print(f"error: {message}", file=sys.stderr)
        raise SystemExit(2)


def _emit(payload: dict, line: str) -> None:
    print(json.dumps(payload, sort_keys=True))
    print(line, file=sys.stderr)


def _status() -> int:
    h = holdlib.current()
    _emit({"ok": True, "hold": h.to_dict() if h else None},
          holdlib.describe(h) if h else "simulator not held")
    return 0


def _resume() -> int:
    was = holdlib.clear()
    _emit({"ok": True, "was_held": was, "hold": None},
          "hold lifted" if was else "simulator was not held")
    return 0


def main(argv=None) -> int:
    ap = _Parser(prog="ciqkit hold",
                 description="Pause or stop all simulator driving while you use the "
                             "computer. The broker applies it at its next chunk "
                             "boundary. `ciqkit resume` lifts it.")
    ap.add_argument("what", nargs="?", metavar="DURATION|status|resume",
                    help="e.g. 10m, 1h30m, 90s; or `status`; or `resume`")
    ap.add_argument("--until", metavar="HH:MM", help="pause until this local time")
    ap.add_argument("--indefinite", action="store_true",
                    help="pause until `ciqkit resume`")
    ap.add_argument("--stop", action="store_true",
                    help="cancel every live job and keep the simulator off")
    ap.add_argument("--extend", metavar="DURATION", help="extend a timed pause")
    ap.add_argument("--reason", default="", help="shown to waiting callers")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)

    try:
        if args.what == "status" and not (args.until or args.indefinite
                                          or args.stop or args.extend):
            return _status()
        if args.what == "resume":
            return _resume()
        modes = [bool(args.what), bool(args.until), args.indefinite, args.stop,
                 bool(args.extend)]
        if sum(modes) != 1:
            ap.error("give exactly one of DURATION, --until, --indefinite, "
                     "--stop, --extend (or `status`)")
        if args.extend:
            h = holdlib.extend(holdlib.parse_duration(args.extend))
        elif args.stop:
            h = holdlib.set_hold(mode="stop", reason=args.reason)
        elif args.indefinite:
            h = holdlib.set_hold(indefinite=True, reason=args.reason)
        elif args.until:
            h = holdlib.set_hold(until=holdlib.parse_clock(args.until),
                                 reason=args.reason)
        else:
            h = holdlib.set_hold(seconds=holdlib.parse_duration(args.what),
                                 reason=args.reason)
    except ValueError as exc:
        ap.error(str(exc))
    _emit({"ok": True, "hold": h.to_dict()}, holdlib.describe(h))
    return 0


if __name__ == "__main__":
    sys.exit(main())
