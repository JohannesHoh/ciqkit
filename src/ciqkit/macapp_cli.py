"""``ciqkit mac-app``: give the broker its own name in macOS' privacy settings."""
from __future__ import annotations

import argparse
import subprocess
import sys

from . import macapp

_NEXT = ("System Settings > Privacy & Security: switch on ciqkit under Accessibility "
         "and under Screen & System Audio Recording, then run `ciqkit mac-app status`.")
# The switch can be on and still not count: it belongs to an earlier build of
# the app (an ad-hoc signature, or a deleted certificate), and flipping it does
# nothing. Found 2026-11-29 after moving to a certificate; only clearing helps.
_STALE = ("Already switched on? That entry is from an earlier build of the app; "
          "run `ciqkit mac-app reset` and switch the new one on.")
_SERVICES = ("Accessibility", "ScreenCapture")


def _ask_broker(request: bool) -> dict:
    """What macOS allows the broker; {} if the running one is not the app's."""
    from .sim.client import BrokerNotRunning, Client
    try:
        if not Client(autospawn=False).ping().get("as_app"):
            print("mac-app: the running broker was started without the app. Run "
                  "`ciqkit sim shutdown` when it is idle, then this again.", file=sys.stderr)
            return {}
    except (BrokerNotRunning, OSError):
        pass
    return Client().preflight(request=request)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ciqkit mac-app", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install", help="build ~/Applications/ciqkit.app")
    p.add_argument("--python", default=None, help="interpreter that runs the broker")
    p.add_argument("--force", action="store_true",
                   help="rebuild even if unchanged (an ad-hoc signed app then loses its "
                        "permissions)")
    sub.add_parser("status", help="show the app and what macOS allows it")
    sub.add_parser("request", help="have macOS list ciqkit in its privacy settings")
    sub.add_parser("reset", help="clear ciqkit's entries in the privacy settings and "
                                 "have macOS list it afresh")
    sub.add_parser("uninstall", help="remove the app, its privacy-settings entries and "
                                     "its signing certificate")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "install":
            from .sim.client import resolve_broker_python
            python = args.python or resolve_broker_python()
            if not python:
                raise macapp.AppError("no interpreter with ciqkit[sim] found; pass --python")
            path, rebuilt = macapp.install(
                python, force=args.force,
                warn=lambda m: print(f"mac-app: {m}", file=sys.stderr))
            print(f"{'built' if rebuilt else 'already up to date'}: {path}")
            if rebuilt:
                print(_NEXT + "\nRun `ciqkit mac-app request` to have it listed there.")
            return 0
        if args.cmd == "uninstall":
            if macapp.uninstall(warn=lambda m: print(f"mac-app: {m}", file=sys.stderr)):
                # A broker the app already started keeps the permission until
                # it exits, and one running someone's job is not ours to stop.
                print("removed: the app, its entries in the privacy settings and its "
                      "signing certificate.\nA broker started through the app keeps "
                      "running until `ciqkit sim shutdown`.")
            else:
                print("not installed")
            return 0
        if not macapp.installed_for_me():
            print("ciqkit.app is not installed for this ciqkit; run `ciqkit mac-app install`")
            return 1
        if args.cmd == "reset":
            # Only ciqkit's own entries; tccutil touches nothing else.
            for service in _SERVICES:
                r = subprocess.run(["tccutil", "reset", service, macapp.BUNDLE_ID],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    raise macapp.AppError(f"tccutil reset {service} failed: "
                                          f"{(r.stderr or r.stdout).strip()}")
            # A broker started before the reset keeps its old answer, but one
            # running someone's job is not ours to stop.
            from .sim.client import BrokerNotRunning, Client
            from .sim.protocol import JobState
            try:
                c = Client(autospawn=False)
                live = [j for j in c.status().get("jobs", [])
                        if j.get("state") in (JobState.QUEUED, JobState.RUNNING,
                                              JobState.PAUSED)]
                if live:
                    print(f"mac-app: entries cleared, but the broker has {len(live)} job(s) "
                          "in hand; run `ciqkit sim shutdown` when it is idle, then "
                          "`ciqkit mac-app request`.", file=sys.stderr)
                    return 1
                c.shutdown()
            except (BrokerNotRunning, OSError):
                pass
            args.cmd = "request"
        plist = macapp.info()
        signing = plist.get("CIQKitSigning", macapp.ADHOC)
        print(f"{macapp.app_path()}\n  runs {plist['CIQKitPython']}\n  signed: "
              + ("ad-hoc (a rebuild loses the permissions; `ciqkit mac-app install` "
                 "re-signs it with ciqkit's own certificate)" if signing == macapp.ADHOC
                 else f"ciqkit certificate {signing[:12]} (survives rebuilds)"))
        r = _ask_broker(args.cmd == "request")
        if not r:
            return 1
        ok = True
        for name in ("accessibility", "screen_recording"):
            ok = ok and r.get(name) is not False
            print(f"  {name}: " + {True: "allowed", False: "NOT allowed"}.get(
                r.get(name), "unknown"))
        if not ok:
            print(_NEXT if args.cmd == "request" else f"{_NEXT}\n{_STALE}")
        return 0 if ok else 1
    except macapp.AppError as exc:
        print(f"mac-app: {exc}", file=sys.stderr)
        return 1
