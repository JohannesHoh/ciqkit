"""SimSession -- the single canonical driver of the Connect IQ Simulator.

Only the broker constructs one, so exactly one actor ever touches the GUI. It
wraps the screen-capture primitives in :mod:`ciqkit.capture.screenshot_utils`
and adds:

  * load verification, so we can always tell the loaded app from the device
    watchface, a blank launcher, or Connect IQ's own loading screen;
  * verified input -- taps, swipes and keys that confirm the screen actually
    changed (via a brightness signature and/or an OCR anchor) instead of firing
    blind coordinates and hoping;
  * constant seeding with a byte-exact guaranteed restore and a git-clean
    check, so an abnormal exit cannot leave a patch in your working tree;
  * a small structured test runner.

Everything here is synchronous and single-threaded; concurrency + priority live
in the broker, not here.
"""
from __future__ import annotations

import logging
import os
import subprocess
import time

from .. import _compat
from .. import build as _build
from .. import hold as _hold
from .._compat import hidden_console_kwargs
from ..capture import screenshot_utils as su
from ..capture import verify as _verify
from ..paths import default_out_dir
from . import builder as _builder
from . import console
from . import ocr
from . import preflight
from . import recording as _recording
from . import seed as _seed
from . import simport
from . import storage
from .builder import BUILD_OUTPUT_DIRS, _announced_prg, _build_argv, _prg_written_since  # noqa: F401  (re-exported)
from .errors import SimError
from .preflight import detect_sdk
from .protocol import DEFAULT_DEVICE, DEFAULT_PLAYBACK_MS as _DEFAULT_PLAYBACK_MS
from .protocol import DEFAULT_SHOT_SETTLE_S, button_id, swipe_spec


log = logging.getLogger("ciqkit.sim")

# device id -> face px read from the installed SDK profile (None = not there)
_SDK_RES_CACHE: dict = {}


def _attach_occluded(r: dict, occ: list) -> None:
    """``occluded_by`` + a readable warning on a step/shot/load result."""
    r["occluded_by"] = occ
    r.setdefault("warnings", []).append(
        "simulator window was covered by " + su._sw.describe_occluders(occ)
        + " (the capture read the window's own drawing, or was refused)")


def _with_dismissed(fn):
    """Attach what the dialog/window dismisser did during ``fn`` to its result.

    A crashed simulator process or a closed aux window is evidence, not noise:
    it is reported as ``dismissed`` on the step/shot result so a crash is never
    silent (and a crash dialog does not hide behind an ok:true).
    """
    import functools

    @functools.wraps(fn)
    def wrapper(self, *a, **kw):
        su.drain_dismissed()                 # events from before this call
        su.drain_occluders()
        try:
            r = fn(self, *a, **kw)
        finally:
            ev = su.drain_dismissed()
            occ = su.drain_occluders()
        if occ and isinstance(r, dict):
            _attach_occluded(r, occ)
        if ev and isinstance(r, dict):
            r["dismissed"] = ev
            if any(e.get("kind") == "simulator_crash_dialog" for e in ev):
                r["simulator_crashed"] = True
        return r
    return wrapper


# Upper bound on a nav step's own "retries". Steps come from the wire (MCP,
# ciqkit.toml): each retry costs a full settle window, and the REACH chunk's
# max_s is budgeted for the default of 2, so a large value would only turn a
# missed gesture into a chunk timeout.
MAX_STEP_RETRIES = 3


def _step_retries(step: dict) -> int:
    try:
        n = int(step.get("retries", 2))
    except (TypeError, ValueError):
        return 2
    return max(0, min(n, MAX_STEP_RETRIES))


# Command run by :meth:`SimSession.build` inside a project directory when the
# project has a scripts/build.sh. CIQKIT_BUILD_CMD overrides it (`{device}` is
# substituted); with neither, ciqkit.build runs monkeyc itself.
DEFAULT_BUILD_CMD = _build.PROJECT_BUILD_CMD

def app_identity(app: str, project: str | None = None,
                 app_dir: str | None = None, prg: str | None = None) -> str:
    """Stable key for "which app is currently loaded in the simulator".

    This is what the warm-load shortcut and the broker's reload check compare,
    so it must identify the CHECKOUT, not just the app name. It used to be the
    project directory's basename, which two git worktrees of the same repo
    share -- the normal layout when several agents work in parallel. Under that
    key, job B's warm-skip would decline to push and hand back job A's screen
    as a fully verified screenshot of B's build.

    The key is "<resolved project path>::<app name>": the path separates two
    checkouts that share a basename, and the name separates two apps built out
    of the same directory. Resolved via realpath so a symlinked checkout is not
    mistaken for a second one; the path half is empty when nothing but a name
    is available.
    """
    root = project or app_dir
    if not root and prg:
        # A .prg normally lives at <project>/<bin|build|gen>/<name>.prg.
        root = os.path.dirname(os.path.dirname(os.path.abspath(prg)))
    return f"{os.path.realpath(root) if root else ''}::{app}"


# Why the simulator was restarted -- the `reason=` of the
# "simulator restart reason=..." log line and of a chunk result's `restarts`:
#   load-unverified  a push did not prove a loaded app (detail: what the last
#                    look saw -- unchanged / blank / loader-stuck / no-frame /
#                    no-baseline / unstable -- see _verify_loaded)
#   fit-locked       the running app held the FIT panel's activity timer
#   chunk-timeout    a chunk's worker outlived max_s (the broker's zombie reap)
#   peek-timeout     a viewer's screen grab outlived its budget (likewise)
RESTART_REASONS = ("load-unverified", "fit-locked", "chunk-timeout", "peek-timeout")

# A first push whose every look so far is the PRE-PUSH screen, unchanged and
# not blank, stops waiting after this many seconds (plus monkeydo's probe
# time) instead of the full 42 s verify window. That screen carries no proof
# -- a push of the build already on screen re-shows it pixel for pixel on
# macOS, and Connect IQ's loader is not always caught in between -- and the
# restart it ends in is ~6.5 s (measured 2026-12-04), after which the
# watchface baseline does prove the load. Waiting the rest of the 42 s only
# delayed the same restart. A push that is merely slow shows the loader or a
# changed frame first, which ends this shortcut; and only attempt 1 takes it,
# so a simulator that really is slow still gets the full window twice.
UNCHANGED_GIVE_UP_S = 15.0


def _check_prg(prg) -> None:
    """Refuse a .prg path that is not there.

    monkeydo only prints "Prg file doesn't exist" and exits; the simulator then
    shows an empty window and the load verify burned 3 attempts and 2 simulator
    restarts before saying "did not load", which reads as a capture fault. And
    with the same app already loaded, the warm path shot the OLD app instead.
    """
    if prg and not os.path.isfile(prg):
        raise SimError(f"the .prg does not exist: {prg} -- build it first, "
                       f"or check the name (bin/<manifest name>.prg)")


class SimSession:
    def __init__(self, sdk: str | None = None, out_dir: str | None = None):
        self.sdk = sdk or detect_sdk()
        self.out_dir = out_dir or default_out_dir()
        os.makedirs(self.out_dir, exist_ok=True)
        self._hwnd = None
        self._canvas = None
        # Warm-app tracking: (app_id, device) currently loaded, or None.
        self.current = None
        self._seed_backup = None   # (path, original_bytes) while a seed is active
        self._warned_devices = set()   # unknown device ids already reported
        # Sim app storage journal for the app last pushed (see storage.py):
        # snapshot before every cold push, pinned next to the shots on a crash.
        self._storage_run: storage.StorageRun | None = None
        # The pushed app's console (monkeydo's stdout) and how far a marker wait
        # has read into it. Reset by every push.
        self._console_path = os.path.join(self.out_dir, "console.log")
        self._console_pos = 0
        # (raw window image, epoch) of the last capture this session made in its
        # own work. The broker's PEEK shows it while a chunk is running, instead
        # of putting a second grab beside the chunk. One tuple assignment, so a
        # reader on another thread never sees half of it.
        self.last_frame = None
        # Called as on_frame(img, epoch) after every own capture (the broker's
        # PEEK_HISTORY ring). On the capturing thread: it must only hand off.
        self.on_frame = None
        # Restart bookkeeping (see restart): the broker sets restart_job to the
        # running chunk's job id and gives each chunk a fresh restart_log.
        self.restart_job: str | None = None
        self.restart_log: list = []

    # ── launch ────────────────────────────────────────────────────────────────
    def ensure(self, project: str = ".") -> dict:
        """Sim is up + paintable. Runs the permission/SDK preflight once."""
        preflight.check_once()
        su.init(self.sdk, project)
        # ensure_simulator() raises SimulatorLaunchError; older builds of the
        # capture layer used sys.exit(1) instead. Trap BOTH and convert to a
        # SimError so the broker fails the job cleanly (and runs its restore)
        # rather than losing the thread to a stray SystemExit.
        try:
            self._hwnd = su.ensure_simulator()
        except su.SimulatorLaunchError as exc:
            raise SimError(str(exc)) from exc
        except SystemExit as exc:
            raise SimError(
                "simulator did not start (timeout). On a remote or SSH session "
                "it aborts with no local WindowServer -- run on the console."
            ) from exc
        if not self._hwnd:
            raise SimError("simulator did not start (see preflight / DiagnosticReports)")
        self._canvas = su.find_canvas(self._hwnd)
        return {"ok": True, "hwnd": str(self._hwnd)}

    def _rebind(self):
        self._hwnd = su.find_sim_window()
        if not self._hwnd:
            self.ensure()
        self._canvas = su.find_canvas(self._hwnd)

    def _capture(self, *, grab_settle_s: float | None = None,
                 refocus: bool = True):
        # Named grab_settle_s, not settle_s, because record() already has a
        # settle_s of its own (the one-time pre-clip settle) live in the same
        # scope as the loop that calls this.
        if not self._hwnd:
            self._rebind()
        try:
            img, _scale = su.capture_window(self._hwnd, grab_settle_s=grab_settle_s,
                                            refocus=refocus)
        except su.OccludedError as exc:
            raise SimError(str(exc)) from exc
        su.tag_device(img, self._hwnd)
        self.last_frame = frame = (img, time.time())
        cb = self.on_frame
        if cb is not None:
            try:
                cb(*frame)
            except Exception:
                pass    # S110: history is for a viewer; a capture never fails on it
        return img

    def peek_raw(self):
        """A passive grab of the simulator window, uncropped: ``(image, "")``
        or ``(None, reason)``. Never focuses, clicks or launches
        (su.peek_window), so it may run during a user hold. A viewer crops it
        with :meth:`peek_view`."""
        return su.peek_window()

    def peek(self, crop: str = "display"):
        """A passive look for a viewer: ``(image, "")`` or ``(None, reason)``,
        cropped as :meth:`peek_view` says."""
        img, reason = self.peek_raw()
        if img is None:
            return None, reason
        return self.peek_view(img, crop)[0], ""

    def peek_crop(self, img):
        """``img`` (a raw window grab) cropped to the display; pure CV."""
        return self.peek_view(img, "display")[0]

    def peek_view(self, img, crop: str = "display"):
        """``(image, crop used)`` for a raw window grab; pure CV.

        ``display`` is the round display, cropped like a native shot.
        ``watch`` is the whole watch head as the simulator draws it: bezel and
        buttons, the band cut off (:meth:`_watch_box`). It contains Garmin's
        device artwork, so it is for a viewer, never for a committed shot.
        When the capture is not device art there is no watch to show and the
        display crop stands in: the second value then says ``display``.

        Measured as the watch the picture SHOWS (:meth:`_frame_devices`), not
        the one loaded now: a viewer asks for a frame after it was taken, and
        a job may have loaded another watch since.
        """
        devices = self._frame_devices(img)
        if crop == "watch":
            for dev in devices:
                box = self._watch_box(img, dev)
                if box is not None:
                    return img.crop(box), "watch"
        return (self._crop_face(img, devices[0]) or img), "display"

    def _frame_devices(self, img):
        """The device ids to measure ``img`` as, likeliest first: those the
        window title named when it was grabbed, then the session's own. The
        session's stays in the list for a title no installed device carries,
        or one read just before the simulator changed it."""
        own = self._device_id()
        name = (getattr(img, "info", None) or {}).get("ciq_device_name")
        named = su.device_ids_named(name)
        return [own] if own in named else [*named, own]

    def _watch_box(self, img, dev=None):
        """The watch head in a device-art capture (su.device_art_watch_box):
        the body's full width with its buttons, as tall, centred on the
        display -- what a person sees of the watch in the simulator, without
        the length of band. None when the capture is not device art or the
        device ships no SDK PNG to measure the body against."""
        try:
            dev = dev or self._device_id()
            return su.device_art_watch_box(img, dev, self._device_res(dev))
        except Exception:
            return None

    # ── build (minimal; caller may pre-build instead) ──────────────────────────
    def build(self, app_dir: str, device: str = DEFAULT_DEVICE,
              timeout_s: float = 300.0, build_cmd: str | None = None,
              tests: bool = False, tree_handle=None) -> str:
        """Run the project's own build command and return the built .prg path.

        This EXECUTES a script from the project directory (by default
        ``./scripts/build.sh -d <device>``, or the built-in ``monkeyc`` build
        when there is none), so only point it at projects you
        trust -- the same trust level as running ``make`` in a checkout.
        Callers that already have a .prg should pass it instead and never reach
        this method.

        Locating the built .prg is deliberately strict. Build scripts announce
        their output in whatever format they like, so any token ending in
        ``.prg`` in the build's own output counts as a candidate; if none
        survives we fall back to scanning the usual output directories. Both
        routes accept only a file written AFTER this build started.

        That mtime floor is the whole point: without it a project whose build
        output we could not parse -- or one that merely *mentions* another .prg
        -- silently yields a stale artefact, which may be a unit-test build or
        last week's binary. It loads, the screen changes, verification passes,
        and the screenshot is of something you never built.
        """
        # tree_handle (a _compat.TreeHandle) lets the broker kill this build's
        # process tree from its shutdown / chunk-timeout path without calling
        # into the session.
        return _builder.build(app_dir, device, timeout_s, build_cmd, tests,
                              tree_handle=tree_handle)

    # ── load + verify ──────────────────────────────────────────────────────────
    @_with_dismissed
    def load(self, app: str, prg: str, device: str = DEFAULT_DEVICE,
             project: str | None = None, force: bool = False,
             max_attempts: int = 3, anchor=None,
             storage_start: str = "fresh", fit: str | None = None,
             origin: str | None = None, origin_git: dict | None = None) -> dict:
        """Push the .prg and VERIFY it loaded -- not the watchface, not blank,
        not Connect IQ's loading screen.

        The check is deliberately brightness-independent. An earlier "does this
        look like app content" heuristic false-rejected both bright screens (a
        white QR page) and dark ones (a menu), and the restart it triggered on
        every miss churned the simulator into real wedges. "Loaded" here means
        the round face is not blank, is not the loading screen, and either the
        loading screen was seen to come and go since the push, or the face
        changed from the pre-push frame.

        Recovery escalates: re-push, then kill and relaunch the simulator.

        Every cold push first journals the app's simulator storage and then
        starts it from ``storage_start``: ``"fresh"`` (default -- empty
        storage, never another run's leftovers), ``"keep"`` (inherit, still
        journaled) or a fixture directory. A warm hit touches nothing.

        ``fit`` (a .fit/.gpx path) starts the simulator's FIT playback once
        the app is verified loaded -- see :meth:`fit_playback`. A playback that
        did not start fails the load: the app is up but not fed the data the
        caller asked for, and a screenshot of that would be confidently wrong.

        ``origin``: the build in the checkout ``prg`` is a private copy of (the
        broker's off-lane builds). The storage journal takes its git
        provenance and its ``prg`` from there; the copy is not in git.
        ``origin_git`` is that checkout's sha/dirty as of the build.
        """
        self._prime_fit = fit
        self._prg_origin = origin
        self._prg_origin_git = origin_git
        try:
            res = self._load(app, prg, device, project, force, max_attempts, anchor,
                             storage_start)
        finally:
            self._prime_fit = None
            self._prg_origin = None
            self._prg_origin_git = None
        if fit:
            res["fit"] = self.fit_playback(fit)
        return res

    def _load(self, app, prg, device, project, force, max_attempts, anchor,
              storage_start) -> dict:
        _check_prg(prg)    # before the warm check: a typo must not shoot the old app
        key = app_identity(app, project=project, prg=prg)
        if not force and self.current == (key, device):
            try:
                # "Is the app still on screen?" -- retried by the caller on
                # failure, so it does not need the 1 s settle. Not blank AND
                # not Connect IQ's loader: an app that exited (BACK on its
                # main view does that) leaves the loader triangle up, which is
                # not blank, and the warm path used to call that "verified"
                # and aim the next gestures at an app that was not running.
                img = self._capture(grab_settle_s=0.0)
                if not self._is_blank(img) and not self._is_loading_screen(img):
                    return {"ok": True, "warm": True, "app": app,
                            "verified": "warm"}
            except _hold.SimulatorHeld:
                raise   # the user has the simulator: not "not warm", do not push
            except Exception:
                pass
        su.init(self.sdk, project or os.path.dirname(os.path.dirname(prg)))
        self.ensure(project or ".")
        if getattr(self, "_prime_fit", None):
            # Before the push: a stopped FIT feeds no heart rate, so the app
            # cannot start a session that locks the Activity Data panel before
            # playback is set up (fit_panel.prime_fit_source). Best effort --
            # fit_playback after the load is what verifies.
            pr = su.prime_fit_source(self._prime_fit)
            if pr.get("locked"):
                # The app still on the sim (often the last run's, with its FIT
                # still playing) holds the activity timer. A fresh simulator
                # runs no app, so the panel is free there.
                log.info("FIT panel locked by the running app; restarting the simulator")
                self.restart("fit-locked", detail=pr.get("reason") or "")
                self.ensure(project or ".")
                pr = su.prime_fit_source(self._prime_fit)
            if not pr.get("ok"):
                log.info("FIT prime before push failed: %s", pr.get("reason"))
        self._loading_device = device
        try:
            return self._cold_load(app, prg, device, key, max_attempts, anchor,
                                   storage_start)
        finally:
            self._loading_device = None

    def _cold_load(self, app, prg, device, key, max_attempts, anchor,
                   storage_start) -> dict:
        self._storage_begin(prg, app, "load", storage_start)
        before_sig = self._safe_sig()
        relearned = False
        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            if attempt > 1 and self._storage_run is not None:
                # a push that did not verify still booted the app, which may
                # have written storage: every attempt starts from the declared
                # state, not from what the previous attempt left
                _safe(self._storage_run.reapply)
            pushed_at = time.time()
            token_before = _safe(su.device_token)
            probe_s = self._push(device, prg)
            ok, confirmed, how = self._verify_loaded(
                before_sig, timeout=42.0 + probe_s, anchor=anchor,
                token_before=token_before,
                unchanged_give_up_s=(UNCHANGED_GIVE_UP_S + probe_s
                                     if attempt == 1 else None))
            if ok and not relearned and self._storage_run is not None \
                    and _safe(self._storage_run.after_push, pushed_at) is False:
                # Same app UUID already installed under another name: the
                # push booted on THAT storage. The start state has now been
                # applied to it; push once more so this run really starts
                # from it. Not counted as a failed attempt.
                # before_sig stays the pre-push baseline: the app's own screen
                # would make the re-push look like "nothing changed".
                relearned = True
                attempt -= 1
                continue
            if ok:
                self.current = (key, device)
                return {"ok": True, "warm": False, "app": app,
                        "attempts": attempt, "anchor_confirmed": confirmed,
                        "verified": how,
                        "storage": (self._storage_run.entry or {}).get("storage_name")
                        if self._storage_run else None}
            if attempt < max_attempts:
                # A hold that began mid-load makes every verify poll fail, which
                # looks exactly like a wedged simulator. Killing it then would
                # pull it out from under the person who just took it.
                _hold.check()
                # Escalate: a wedged sim won't recover from another monkeydo
                # alone, and an unchanged screen gives the retry no baseline
                # to prove a change against -- a fresh simulator does.
                self.restart("load-unverified",
                             detail=f"attempt={attempt} saw={how} app={app}")
                before_sig = self._safe_sig()
        self.current = None
        cover = su.peek_occluders()
        if cover:
            raise SimError(
                f"app {app} did not load after {max_attempts} attempts; the "
                f"simulator window was covered by {su._sw.describe_occluders(cover)}"
                f" meanwhile, which can hide the screen. Dismiss it and retry.")
        if before_sig is None:
            raise SimError(
                f"app {app} did not load after {max_attempts} attempts, and the "
                f"pre-push baseline frame could not be captured either, so the "
                f"'the screen changed' proof was unavailable. Refusing to call "
                f"the load verified -- the device watchface would satisfy every "
                f"remaining check. Check that the simulator window is visible "
                f"and unobscured (`ciqkit doctor`), or pass an --anchor.")
        raise SimError(
            f"app {app} did not load after {max_attempts} attempts: the screen "
            f"never became app content (it stayed blank, stayed on Connect IQ's "
            f"loading screen, or never changed from the watchface)")

    def _storage_begin(self, prg: str, app: str | None, kind: str, start: str):
        """Journal + reset ``prg``'s sim storage. A failure to journal never
        fails the load; a declared fixture that cannot be applied does."""
        self._storage_run = storage.StorageRun(
            prg, kind=kind, app=app, start=start, quiet=True,
            origin=getattr(self, "_prg_origin", None) if kind == "load" else None,
            origin_git=getattr(self, "_prg_origin_git", None) if kind == "load" else None,
        ).begin()

    def _storage_crash_check(self, artifacts: str | None,
                             crash_screen: bool = False) -> str | None:
        """Pin the pre-run storage + CIQ_LOG into ``artifacts`` if the app
        crashed since its push. Returns the pin dir, or None."""
        run = self._storage_run
        if run is None or run.entry is None:
            return None
        if run.result is None:
            text = storage.new_log_text(run.entry.get("ciq_log"))
            if not (crash_screen or storage.crash_entries(text, run.entry["storage_name"])):
                return None
            run.artifacts = artifacts
            if crash_screen:
                run.saw_crash_screen()
            run.finish()
        return (run.result or {}).get("pinned")

    def is_loaded(self, key: str, device: str) -> bool:
        """Is exactly this checkout+device already up? See :func:`app_identity`."""
        return self.current == (key, device)

    def _push(self, device: str, prg: str):
        """Load the .prg via monkeydo (own the orphan-cleanup + modal-dismiss that
        push_to_sim does, without its strict wait_for_app_pixels wait)."""
        _check_prg(prg)
        _hold.check()       # a push replaces the app the user may be looking at
        try:
            su._kill_orphan_monkeydo()
            su.dismiss_modal_dialogs(verbose=False)
        except _hold.SimulatorHeld:
            raise
        except Exception:
            pass
        # monkeydo's output is discarded, so its "Unable to connect to
        # simulator." never surfaces -- a push into a simulator that has shown
        # its window but not bound its port yet (every restart) just reads as
        # "did not load" 42 s later and escalates to another restart. Wait for
        # the port first, and give the verify the seconds monkeydo will spend
        # probing a foreign listener (LM Studio on 1234), unless the
        # probe-skipping shim takes that cost away -- see simport.py.
        st = simport.wait_for_port(20.0)
        if not st.reachable:
            log.warning("monkeydo will not reach the simulator: %s",
                        simport.describe(st))
        cmd, env, how = simport.monkeydo_command(self.sdk, prg, device, st=st)
        if how != "shim" and st.foreign_before:
            log.info("%s", simport.describe(st))
        # monkeydo's output used to be discarded. It carries the app's console
        # (System.println) for as long as the app runs, so it goes to a file a
        # `shot_on` marker wait can read -- and a push starts a fresh one.
        self._console_pos = 0
        try:
            out = open(self._console_path, "wb")
        except OSError:
            out = None
        try:
            subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                             stdout=out or subprocess.DEVNULL,
                             stderr=subprocess.STDOUT if out else subprocess.DEVNULL,
                             **hidden_console_kwargs())
        finally:
            if out:
                out.close()
        return 0 if how == "shim" else st.probe_penalty_s

    def _console_bytes(self) -> bytes:
        try:
            with open(self._console_path, "rb") as fh:
                return fh.read()
        except OSError:
            return b""

    def wait_marker(self, marker: str, timeout_s: float = 20.0,
                    regex: bool = False) -> dict:
        """Wait for the app's console to print ``marker`` (a substring, or a
        regex), reading on from where the last wait ended.

        The cursor starts at the push, so a marker printed BEFORE this call --
        while an earlier chunk was still running -- is found at once, and two
        waits for the same text find two prints, in order. Raises SimError with
        the console's last lines when it never appears.
        """
        t0 = time.monotonic()
        while True:
            data = self._console_bytes()
            hit = console.find_marker(data, self._console_pos, marker, regex)
            if hit:
                line, self._console_pos = hit
                return {"ok": True, "marker": marker, "line": line,
                        "waited_s": round(time.monotonic() - t0, 2)}
            if time.monotonic() - t0 >= timeout_s:
                raise SimError(
                    f"marker {marker!r} did not appear on the app's console within "
                    f"{timeout_s:.0f}s. Last lines:\n{console.tail(data)}\n"
                    f"(markers are read from the app pushed last; a warm load "
                    f"pushes nothing, so pass force)")
            time.sleep(0.1)

    def fit_playback(self, path: str) -> dict:
        """Load ``path`` (.fit/.gpx) into Simulation > Activity Data > FIT/GPX
        Playable File and press play; verified by the window showing that file
        and its clock advancing. Raises SimError otherwise (macOS only)."""
        r = su.start_fit_playback(path)
        if not r.get("ok"):
            raise SimError(f"FIT playback did not start: {r.get('reason')}")
        return r

    def _verify_loaded(self, before_sig, timeout: float, anchor=None,
                       token_before=None, unchanged_give_up_s: float | None = None):
        """Poll until the app is loaded. Three layered signals, strongest first:

          1. frame-diff GATE (cheap): the round face changed from the pre-push
             frame (app replaced the watchface), isn't blank, and isn't Connect
             IQ's own loading screen. Brightness-independent.
          2. OCR CONFIRM (when an anchor is given, ~150ms via Apple Vision): the
             expected screen text is present -> we know it's the RIGHT screen, not
             just A screen (a watchface never shows the app's own labels). A hit
             returns immediately + certain.

        If an anchor is given but a flaky watch font never OCRs it, we still accept
        once the frame is stable (confirmed=False) rather than fail — OCR
        strengthens confidence, it doesn't gate the load. Returns
        (ok, confirmed, how) where confirmed is True (anchor matched) / False
        (anchor given, unmatched) / None (no anchor), and `how` names the
        evidence that actually carried the decision -- "anchor", "loader-seen",
        "push-seen" (Windows: the device panel was re-created since the push)
        or "frame-changed" -- so a caller can tell a proven load from a merely
        plausible one. On failure ``how`` says what the last look saw instead:
        "unchanged" (the pre-push screen), "blank", "loader-stuck", "no-frame"
        (no capture), "no-baseline" (an app-like frame, but nothing to prove a
        change against) or "unstable" (app frames that never held still).

        ``unchanged_give_up_s``: fail early, as "unchanged", when every look
        that long after the start has been the pre-push screen and nothing
        else -- see UNCHANGED_GIVE_UP_S. It never accepts anything; it only
        stops waiting for a proof the attempt is not going to get."""
        started = time.time()
        deadline = started + timeout
        hard_deadline = started + timeout * 2   # cap on loading-screen patience
        good_at = None
        saw_loader = False
        # Windows: the device panel is re-created by every push (see
        # su.device_token), which proves the push landed as surely as seeing
        # the loader does -- and is what lets an unchanged rebuild verify
        # without the frame diff, instead of timing out into a restart.
        push_seen = False
        stable_need = 2.5 if anchor else 0.6   # give OCR a few polls to catch up
        saw = "no-frame"        # what the last look showed, for a failure
        only_unchanged = True   # every look so far was the pre-push screen
        while time.time() < deadline:
            try:
                su.dismiss_modal_dialogs(verbose=False)
            except _hold.SimulatorHeld:
                raise       # a hold that begins mid-load ends the verify at once
            except Exception:
                pass
            if token_before is not None and not push_seen:
                tok = _safe(su.device_token)
                push_seen = bool(tok) and tok != token_before
            img = self._poll_capture()
            if img is not None and self._is_loading_screen(img):
                # The app IS on its way -- Connect IQ only shows this while
                # loading. Restarting the simulator now would throw away a load
                # that is about to finish, so wait longer instead, up to a hard
                # cap so a genuinely stuck load still fails.
                saw_loader = True
                saw, only_unchanged = "loader-stuck", False
                deadline = min(hard_deadline, time.time() + 15.0)
                good_at = None
                time.sleep(0.5)
                continue
            if img is not None and self._is_app_frame(img, before_sig,
                                                      saw_loader or push_seen):
                saw, only_unchanged = "unstable", False
                if anchor and ocr.contains_any(img, anchor) is True:
                    return True, True, "anchor"           # certain: right screen
                if good_at is None:
                    good_at = time.time()
                elif time.time() - good_at >= stable_need:
                    how = ("loader-seen" if saw_loader else
                           "push-seen" if push_seen else "frame-changed")
                    return True, (False if anchor else None), how
            else:
                good_at = None
                saw = self._why_not_app(img, before_sig)
                if saw != "unchanged" or push_seen:
                    only_unchanged = False
                elif (only_unchanged and unchanged_give_up_s is not None
                        and time.time() - started >= unchanged_give_up_s):
                    log.info("load: still the pre-push screen after %.0fs, with no "
                             "loader seen; giving up on this push",
                             time.time() - started)
                    return False, False, "unchanged"
            time.sleep(0.5)
        return False, False, saw

    def _why_not_app(self, img, before_sig) -> str:
        """Why ``img`` (not the loader) did not pass _is_app_frame without the
        loader: the failure slugs of _verify_loaded. Diagnostic only."""
        if img is None:
            return "no-frame"
        if self._is_blank(img):
            return "blank"
        if before_sig is None:
            return "no-baseline"
        return "unchanged"

    def _is_app_frame(self, img, before_sig, saw_loader: bool = False) -> bool:
        return _verify.is_app_frame(
            img, before_sig, saw_loader, is_blank=self._is_blank,
            is_loading_screen=self._is_loading_screen, face_sig=self._face_sig,
            signatures_differ=su.signatures_differ)

    def _is_loading_screen(self, img) -> bool:
        """Is this Connect IQ's pre-load screen? See ``verify.is_loading_screen``."""
        return _verify.is_loading_screen(img, self._crop_face)

    def _is_blank(self, img) -> bool:
        """Near-uniform frame = blank / launcher / solid watchface load screen."""
        return _verify.is_blank(img)

    def _safe_capture(self, grab_settle_s: float | None = None):
        try:
            self._rebind()
            return self._capture(grab_settle_s=grab_settle_s)
        except _hold.SimulatorHeld:
            # Not a failed grab: every caller treats None as "try again", and a
            # load that keeps retrying through a hold ends in restart().
            raise
        except Exception:
            return None

    def _poll_capture(self):
        """A capture for a RETRY LOOP: raised, but with no settle.

        `capture_window`'s 1 s settle exists so a single one-shot screenshot
        cannot catch a window still coming forward. A polling loop already has
        that property for free -- it is going to look again in half a second
        either way, and a torn frame just costs it one more iteration -- so the
        settle is a second of dead time multiplied by every poll. `_verify_loaded`
        polls for up to 42 s: at ~3.0 s an iteration it managed ~14 looks, at
        ~2.0 s it gets ~21, and each look is a chance to catch the loading
        screen that proves the push landed. The raise is kept: mid-load the
        simulator throws modals around, so being sure we photograph the right
        window still earns its ~0.85 s.
        """
        return self._safe_capture(grab_settle_s=0.0)

    def _safe_sig(self, attempts: int = 3):
        """Face signature of the current frame, or None if we truly can't get one.

        Retried, unlike a plain capture: this is the BASELINE for the load's
        "the screen changed" proof, and losing it to one transient grab failure
        used to downgrade that proof to nothing at all.
        """
        for i in range(attempts):
            img = self._poll_capture()
            if img is not None:
                try:
                    return self._face_sig(img)
                except Exception:
                    pass
            if i + 1 < attempts:
                time.sleep(0.3)
        log.warning("could not capture a pre-push baseline frame after %d "
                    "attempts; this load can only be verified by the loading "
                    "screen or an OCR anchor", attempts)
        return None

    # ── verified input ─────────────────────────────────────────────────────────
    def _face_circle(self, img):
        return _verify.face_circle(
            img, self._device_res(), self._sim_display_circle(img))

    def _face_sig(self, img):
        return _verify.face_sig(img, self._face_circle(img))

    def _frame_detail(self, img):
        return _verify.frame_detail(img)

    def _input_changed(self, before, after) -> bool:
        """Did a gesture change the screen? See ``verify.input_changed``."""
        return _verify.input_changed(before, after, self._face_sig, self._frame_detail,
            signatures_differ=su.signatures_differ,
            details_differ=su.details_differ)

    def _strict_box(self, img):
        """Where the strict check compares: the device profile's declared
        display box, else the detected face box. Never the whole frame: on a
        scaled (Retina) capture sim_display_box does not qualify, and the
        whole window includes title bar, device art and anything overlapping
        it (a banner, Spotlight), none of which is "the display"."""
        try:
            box = su.sim_display_box(img, self._device_id())
        except Exception:
            box = None
        if box:
            return box
        try:
            return self._face_box(img)
        except Exception:
            return None

    def _unstable_mask(self, before):
        """A second frame, taken before any input, strict-diffed against the
        baseline. ``_wait_stable`` only used the coarse test, so a small
        element still painting (status icon, blinking colon, GPS dot) is not in
        the baseline and would otherwise read as the input's effect. None when
        it cannot be told (the strict check then runs unmasked)."""
        try:
            time.sleep(self.SETTLE_POLL_S)
            return _verify.unstable_mask(before, self._capture(),
                                         self._strict_box(before))
        except Exception as exc:
            log.warning("act: pre-input stability probe failed: %s", exc)
            return None

    def _pixels_changed(self, before, after, ignore=None) -> bool:
        """Did anything at all change? The strict check act() makes before it
        re-sends (see ``verify.pixels_changed``), over the device's display
        box -- never the brightness-detected face when the profile declares
        one (it can sit on the bezel and miss the digit). Without any box
        there is nothing trustworthy to compare, so it is not a proof of
        change."""
        box = self._strict_box(before)
        if not box:
            log.info("act: no display box; strict frame comparison skipped")
            return False
        try:
            return _verify.pixels_changed(before, after, box, ignore=ignore)
        except Exception as exc:
            # Cannot compare: no proof the input landed, so the retry's
            # original reasoning (a full settle window showed no effect) holds.
            log.warning("act: full-resolution frame comparison failed: %s", exc)
            return False

    # How long act() keeps looking for a gesture's effect before it decides the
    # gesture did not land. The simulator can take well over a second to
    # redraw after an input (a busy app, a cold JIT, a slow machine), and
    # judging "no change" too early is what turns a retry into a second input.
    SETTLE_S = 2.5
    SETTLE_POLL_S = 0.4
    # How long act() waits, before the first input, for two consecutive frames
    # to agree. Right after a cold load the app may still be drawing (and the
    # simulator not yet taking input); a gesture sent then is dropped, and a
    # baseline frame taken mid-draw makes the next frame look "changed".
    STABLE_S = 2.0

    def _wait_stable(self):
        """A baseline frame the screen has settled on (or the last one taken
        when ``STABLE_S`` runs out)."""
        frame = self._capture()
        deadline = time.monotonic() + self.STABLE_S
        while time.monotonic() < deadline:
            time.sleep(self.SETTLE_POLL_S)
            nxt = self._capture()
            if not self._input_changed(frame, nxt):
                return nxt
            frame = nxt
        return frame

    @_with_dismissed
    def act(self, kind: str = "tap", x: float = 0.5, y: float = 0.5,
            direction: str = "up", key: str = "enter", delay: float = 1.5,
            confirm: bool = True, anchor=None, retries: int = 2,
            settle_s: float | None = None, button: str | None = None,
            hold: bool | None = None, state: str | None = None,
            swipe: dict | None = None, path: str | None = None,
            repeat: int = 1, gap_s: float = 0.15) -> dict:
        """One verified gesture. kind: tap|hold|swipe|key|button, or the ops
        ``close_aux`` (close the simulator's auxiliary windows), ``phone``
        (``state``: connected|disconnected -- the simulated phone link) and
        ``fit`` (``path``: start FIT playback of that file).

        ``swipe`` ({from: (x, y), direction, dist}, see ``protocol.swipe_spec``)
        gives a swipe an explicit start point and length in display fractions;
        without it a swipe is the default centred flick.

        ``button`` (kind "button") names a physical key from the device's
        simulator.json -- enter, esc, up, down, menu, ... -- and clicks its
        spot on the device art; ``hold`` (default: the key's own ``isHold``)
        presses it for ~1.6 s.

        When ``confirm`` is true, the screen must change (see
        ``_input_changed``) or an OCR anchor appear. The baseline is a STABLE
        frame (see ``_wait_stable``), and the effect is polled for up to
        ``settle_s`` before the gesture counts as not landed.

        Only then is the input re-sent, up to ``retries`` times. That order is
        what makes a retry safe for non-idempotent input: judging from one
        frame right after the input re-sent START presses that HAD landed (a
        second game move, a restart from a result screen). After a full settle
        window with no effect the input verifiably did not land -- which does
        happen, most often to the first key after a cold load -- so re-sending
        it cannot act twice. Retries are logged.

        A simulator crash dialog dismissed during the gesture fails it at
        once (``_crashed``): the app is gone, so no re-send can land, and a
        screen that "changed" into the crash is no proof of the gesture. Only
        an anchor read from the screen outranks the crash: that gesture stays
        ok, flagged ``simulator_crashed`` (``_landed_then_crashed``), with the
        loaded app forgotten.
        """
        if settle_s is None:
            settle_s = self.SETTLE_S
        if kind == "close_aux":
            return self.close_aux()
        if kind == "phone":
            return self.set_phone(state)
        if kind == "language":
            return self.set_language(state)
        if kind == "fit":
            try:
                return {**self.fit_playback(path), "confirmed": True}
            except SimError as exc:
                return {"ok": False, "confirmed": False, "reason": str(exc)}
        su.dismiss_modal_dialogs(verbose=False)
        if kind == "button":
            self._resolve_button(button)      # unknown id: fail before any input
        last_reason = ""
        before = self._wait_stable() if confirm else None
        unstable = self._unstable_mask(before) if before is not None else None
        # Aim at the display once: it does not move between attempts. An
        # unconfirmed gesture has no baseline, so take one frame for it -- but
        # only where gestures are aimed at the display (Windows).
        if before is None and su.FRACTIONS_OF_DISPLAY:
            self._note_display(self._capture())
        else:
            self._note_display(before)
        # Crash dialogs dismissed from here on are this gesture's doing; one
        # dismissed before it (dismiss_modal_dialogs above) may be an older
        # crash the simulator has been restarted since.
        mark = su.dismissed_mark()
        for attempt in range(retries + 1):
            if attempt:
                log.info("act %s%s: no effect after %.1fs; re-sending (attempt %d of %d)",
                         kind, f" {button if kind == 'button' else key}"
                         if kind in ("key", "button") else "", settle_s,
                         attempt + 1, retries + 1)
            if kind == "button":
                self._do_input(kind, x, y, direction, button, delay, hold=hold,
                               repeat=repeat, gap_s=gap_s)
            else:
                self._do_input(kind, x, y, direction, key, delay, swipe=swipe)
            if not confirm:
                return {"ok": True, "confirmed": False}
            deadline = time.monotonic() + settle_s
            while True:
                after = self._capture()
                changed = self._input_changed(before, after)
                anchor_ok = ocr.contains_any(after, anchor) if anchor else None
                # `anchor_ok is None` covers BOTH "no anchor asked for" and "OCR
                # is unavailable or read nothing", and both mean the same thing:
                # the anchor is a skipped check, so fall back to the frame diff.
                # Keying this on `anchor is None` instead made a machine without
                # an OCR backend fail every anchored gesture outright -- an
                # anchor gating a result it was only ever meant to confirm.
                if anchor_ok is True or (anchor_ok is None and changed):
                    return self._landed_then_crashed(
                        {"ok": True, "confirmed": True, "changed": changed,
                         "anchor": anchor_ok, "attempts": attempt + 1}, mark)
                if (crash := self._crashed(mark, attempt + 1)) is not None:
                    return crash
                if time.monotonic() >= deadline:
                    break
                time.sleep(self.SETTLE_POLL_S)
            # Nothing above looks for the dialog: only a scan notes it. One
            # after the settle window, so a crash is never re-sent into.
            su.dismiss_modal_dialogs(verbose=False)
            # Before a re-send, prove the screen REALLY did not move. The test
            # above is coarse on purpose and reads a one-digit change as none;
            # re-sending a BACK that had landed took a HUD counter 0 -> 2 -> 5.
            # A change is a landed gesture: report it as small (so `confirm`
            # still says what it saw) and never send it again. With an anchor
            # that OCR contradicted, the gesture still landed -- somewhere
            # else -- so it fails without a re-send.
            small = not changed and self._pixels_changed(before, after, unstable)
            if not (changed or small) or anchor_ok is False:
                # Not confirmed: a crash fails it now, never re-sent into.
                if (crash := self._crashed(mark, attempt + 1)) is not None:
                    return crash
            if changed or small:
                log.info("act %s: %s change%s; not re-sending", kind,
                         "small" if small else "screen",
                         ", anchor not found" if anchor_ok is False else "")
                if anchor_ok is False:
                    return {"ok": False, "confirmed": False, "changed": True,
                            "change": "small" if small else "large",
                            "anchor": False, "attempts": attempt + 1,
                            "reason": "screen changed but the anchor was not "
                                      "found; not re-sent (it landed)"}
                return self._landed_then_crashed(
                    {"ok": True, "confirmed": True, "changed": True,
                     "change": "small", "anchor": anchor_ok,
                     "attempts": attempt + 1}, mark)
            last_reason = f"no-change (changed={changed}, anchor={anchor_ok})"
            # The screen did not move, so `after` is still the baseline; keep
            # comparing against the original one.
        return {"ok": False, "confirmed": False, "reason": last_reason}

    def _landed_then_crashed(self, r: dict, mark: int) -> dict:
        """A confirmed act result ``r``, unless the simulator crashed.

        Scans for (and dismisses) a crash dialog first: only
        ``dismiss_modal_dialogs`` notes one. With no crash ``r`` is returned
        as it is. After one the app is gone (nothing is loaded any more) and
        only an anchor read from the screen is evidence the gesture landed
        before it: a bare frame diff is also what the crash itself does to
        the screen (the window vanishes, a region grab shows what is behind
        it). That case fails fast like an unconfirmed gesture. An anchored one
        stays ok, flagged ``simulator_crashed``, and the caller (``reach``)
        must not run further gestures against the dead simulator."""
        su.dismiss_modal_dialogs(verbose=False)
        if su.crash_noted(mark, app_only=True) is None:
            return r
        if r.get("anchor") is not True:
            return self._crashed(mark, r["attempts"])
        self.current = None
        log.warning("act: anchor confirmed, then the simulator crashed")
        r["simulator_crashed"] = True
        # simulator_crashed alone is also set for an OLD dialog the scan at the
        # start of a gesture dismissed (_with_dismissed), so reach cannot stop
        # on it; this one is only for a crash that followed this gesture.
        r["crashed_after_landing"] = True
        return r

    def _crashed(self, mark: int, attempts: int) -> dict | None:
        """A failed act result if the simulator itself crashed (its crash
        dialog dismissed since ``mark``, su.dismissed_mark, taken before the
        first input), else None. The app is gone with it, so nothing is loaded
        any more. A helper's crash (webkit, monkeydo) leaves the app up."""
        ev = su.crash_noted(mark, app_only=True)
        if ev is None:
            return None
        self.current = None
        log.warning("act: the simulator crashed (%s); not re-sending",
                    ev.get("process") or "crash dialog")
        return {"ok": False, "confirmed": False, "attempts": attempts,
                "reason": f"the simulator crashed during the gesture "
                          f"({ev.get('process') or 'crash dialog dismissed'}); "
                          f"the app is gone, so it was not re-sent"}

    def _note_display(self, img) -> None:
        """Tell the capture layer where the watch display is in ``img``, so a
        gesture's (x, y) fractions are fractions of the SCREEN.

        Only where the capture layer asks for it (su.FRACTIONS_OF_DISPLAY,
        i.e. Windows, whose device panel always draws the watch body around
        the display). Without it y=0.85 is on the bezel. A face that cannot
        be found leaves the old whole-content behaviour, never a guess.
        """
        if not su.FRACTIONS_OF_DISPLAY or img is None:
            return
        try:
            su.set_display_box(self._hwnd, self._face_box(img))
        except Exception:
            log.debug("could not locate the display for gesture aiming",
                      exc_info=True)

    #: Keys the macOS simulator does not take from the keyboard: a Return
    #: keystroke (System Events key code 36) never reaches the app as START,
    #: and Esc likewise, though arrows do. They are pressed on the device art.
    BUTTON_ROUTED_KEYS = {"enter": "enter", "return": "enter",
                          "esc": "esc", "escape": "esc"}
    HOLD_S = 1.6

    def close_aux(self) -> dict:
        """Close every simulator window except the device window (and alert
        dialogs, which dismiss_modal_dialogs owns)."""
        su.dismiss_modal_dialogs(verbose=False)   # alerts + aux in one pass
        left = [w.name for w in su._sw.classify(su._mac_sim_windows()).aux] \
            if su.IS_MAC else []
        return {"ok": not left, "confirmed": True, "remaining": left}

    def set_phone(self, state) -> dict:
        """Set Settings > Connection Type > BLE to Connected / Not Connected and
        verify the menu shows it. ``DeviceSettings.phoneConnected`` follows."""
        try:
            r = su.set_phone_connection(state)
        except ValueError as exc:
            raise SimError(str(exc)) from exc
        r["confirmed"] = True
        r["phoneConnected"] = (r["state"] == "Connected") if r.get("state") else None
        if not r["ok"]:
            r["reason"] = (f"menu shows {r.get('state')!r}, wanted "
                           f"{r.get('requested')!r}")
        return r

    def set_language(self, language) -> dict:
        """Set Settings > Language (the simulator ignores simulator.ini's
        Language=N) and verify the menu shows it. The running app keeps the
        language it started with: push the app (load) again afterwards."""
        r = su.set_simulator_language(language)
        r["confirmed"] = True
        if not r["ok"]:
            r["reason"] = r.get("error") or (
                f"menu shows {r.get('state')!r}, wanted {r.get('requested')!r}")
        return r

    def _resolve_button(self, button):
        """The device's key entry for ``button``; SimError listing the
        available ids when there is none."""
        dev = self._device_id()
        keys = su.sim_device_keys(dev)
        if not keys:
            raise SimError(
                f"device {dev!r} lists no physical keys in its simulator.json, "
                f"so a `button` step cannot be aimed; use tap/swipe, or `key`")
        for k in keys:
            if k["id"] == button:
                return k
        raise SimError(f"device {dev!r} has no button {button!r}; available: "
                       f"{', '.join(sorted({k['id'] for k in keys}))}")

    def _press_button(self, button, hold, delay, repeat=1, gap_s=0.15):
        key = self._resolve_button(button)
        img = self._capture()
        scale = self._art_scale_hint()
        found = su.sim_button_point(img, self._device_id(), button, scale=scale)
        if found is None:
            where = self._dump_alignment(img, button, scale)
            raise SimError(f"could not align the capture with {self._device_id()}'s "
                           f"device art to aim at button {button!r} (is the "
                           f"simulator showing the device art, at its normal size?)"
                           + (f"; alignment data in {where}" if where else ""))
        x, y, _ = found
        W, H = img.size
        if not (0 <= x < W and 0 <= y < H):
            # Aligned, but the key is in the part of the art the window cuts
            # off (the Windows panel loses the strap end): a click there would
            # land outside the simulator.
            raise SimError(f"button {button!r} of {self._device_id()} is outside "
                           f"the visible simulator panel (at {x:.0f},{y:.0f} of a "
                           f"{W}x{H} capture); make the simulator window taller")
        held = key["hold"] if hold is None else bool(hold)
        su.pm_press_point(self._canvas, x, y,
                          hold_s=self.HOLD_S if held else 0.0, delay=delay,
                          repeat=1 if held else repeat, gap_s=gap_s)

    def _art_scale_hint(self):
        """Capture pixels per device-image pixel, as a hint for aiming at the
        device art's buttons.

        Not ``retina_scale`` on Windows. There the image is the DPI-unaware
        simulator's own drawing, which holds the device PNG 1:1, while
        ``retina_scale`` relates that image to PHYSICAL pixels (0.5 at
        200 %). Passing it made the aligner try only a half-size silhouette,
        which never matched ("could not align" on venu3, W2). On macOS the
        two coincide: the PNG is drawn 1:1 in points, so at the Retina scale.
        """
        if su.IS_WIN:
            return 1.0
        return getattr(self._canvas, "retina_scale", None)

    def _dump_alignment(self, img, button, scale):
        """Save what the failed button alignment looked at and log it at
        WARNING; returns the directory, or None. Best-effort: the SimError
        the caller raises matters more than the diagnostics."""
        c = self._canvas
        geom = {k: getattr(c, k, None) for k in (
            "retina_scale", "content_left", "content_top", "content_w",
            "content_h", "display_box")}
        try:
            od = os.path.join(self.out_dir, "button-align",
                              time.strftime("%Y%m%d-%H%M%S") + f"-{button}")
            info = su.explain_device_alignment(img, self._device_id(), od,
                                               scale=scale)
        except Exception:
            log.warning("button %r: alignment failed (scale hint %s, geometry %s) "
                        "and its diagnostics could not be written", button, scale,
                        geom, exc_info=True)
            return None
        try:
            import json
            with open(os.path.join(od, "geometry.json"), "w", encoding="utf-8") as fh:
                json.dump({"platform": "windows" if su.IS_WIN else
                           "mac" if su.IS_MAC else "other",
                           "button": button, **geom}, fh, indent=2, default=str)
        except (OSError, TypeError, ValueError):
            pass
        log.warning("button %r on %s: could not align the capture with the device "
                    "art. scale hint %s, geometry %s, capture %s, capture dark bbox %s, "
                    "device dark bbox %s, tried %s, best %s. Files in %s: %s",
                    button, self._device_id(), scale, geom, info.get("capture_size"),
                    info.get("capture_dark_bbox"), info.get("device_dark_bbox"),
                    info.get("tried"), info.get("best"), od, info.get("files"))
        # od is logged on its own, not only inside the files repr: on Windows a
        # repr doubles every backslash, and the reader copies this path.
        return od

    def _do_input(self, kind, x, y, direction, key, delay, hold=None, swipe=None,
                  repeat=1, gap_s=0.15):
        """Aim one gesture at the watch DISPLAY, in display fractions.

        Fractions, via pm_click_frac / pm_swipe_frac, because pixels here meant
        two different things. `x`, `y` were multiplied by the window's LOGICAL
        size, while the offsets the capture layer applied were in captured-image
        (physical) pixels -- and the two were then added. It never showed up
        because `_rebind()` below rebuilds the window handle immediately before
        every gesture, which used to reset those offsets to zero. So the sum was
        always right by accident, and always aimed at a fraction of the WHOLE
        WINDOW rather than of the display: every tap was off by the simulator's
        chrome.
        """
        self._rebind()
        su.restore_window(self._hwnd)
        time.sleep(0.2)
        self._rebind()
        c = self._canvas
        if kind == "tap":
            su.pm_click_frac(c, x, y, delay=delay)
        elif kind == "swipe" and swipe:
            fx, fy = swipe["from"]
            su.pm_swipe_from_frac(c, fx, fy, direction=swipe["direction"],
                                  dist=swipe["dist"], delay=delay)
        elif kind == "swipe":
            # ~84% of the display width: the flick has to be long enough for
            # the sim to classify it as a swipe (a short drag lands as a tap).
            # It is centred on the display, so up/down have room either way.
            su.pm_swipe_frac(c, direction=direction, span=0.84, delay=delay)
        elif kind == "button":
            self._press_button(key, hold, delay, repeat=repeat, gap_s=gap_s)
        elif kind == "key":
            routed = self.BUTTON_ROUTED_KEYS.get(str(key).lower())
            if (su.IS_MAC and routed
                    and any(k["id"] == routed
                            for k in su.sim_device_keys(self._device_id()))):
                self._press_button(routed, False, delay)
            else:
                su.phys_key(self._hwnd, key, delay=delay)
        elif kind == "hold":
            su.pm_hold_frac(c, x, y, delay=delay)
        else:
            raise SimError(f"unknown act kind: {kind}")

    def reach(self, steps: list, anchor=None, screen: str | None = None) -> dict:
        """Run a nav recipe: apply each gesture, then verify the target anchor.

        Lives here, not in the broker, because it is simulator work: it drives
        gestures and reads the screen. The broker's job is to decide WHEN this
        runs and to keep it the only thing running -- not to know what a
        navigation step is. It used to be implemented in the broker, reaching
        into ``session._capture()`` and importing the OCR module there.

        The whole recipe is ONE chunk on purpose: nav is stateful. Preempting
        between gestures would let another job load a different app, and the
        resume path reloads this one -- back at its first screen, with the
        remaining gestures landing somewhere they were never meant to.
        """
        done = []
        for i, step in enumerate(steps or []):
            kind = step.get("kind", "tap")
            if kind == "shot_on":
                r = self._shot_on_step(step)
                done.append({"ix": i, "kind": kind, "ok": bool(r.get("ok")),
                             "reason": r.get("reason"), "path": r.get("path"),
                             "line": r.get("line")})
                if not r.get("ok"):
                    return {"ok": False, "screen": screen, "anchor": None,
                            "steps": done,
                            "error": f"step {i + 1} of {len(steps)} (shot_on): "
                                     f"{r.get('reason')}"}
                continue
            r = self.act(kind, step.get("x", 0.5), step.get("y", 0.5),
                         step.get("direction", "up"), step.get("key", "enter"),
                         button=button_id(step), hold=step.get("hold"),
                         state=step.get("state", step.get("value")),
                         confirm=step.get("confirm", True),
                         anchor=step.get("anchor"),
                         retries=_step_retries(step),
                         swipe=swipe_spec(step) if kind == "swipe" else None,
                         path=step.get("path"),
                         **({"repeat": step["repeat"]} if "repeat" in step else {}),
                         **({"gap_s": step["gap_s"]} if "gap_s" in step else {}))
            # Gesture results used to be discarded, so a nav whose every tap
            # missed still reported that it had arrived. A step that could not
            # be confirmed stops the recipe: every gesture after it would be
            # aimed at a screen we know we are not on.
            done.append({"ix": i, "kind": kind, "ok": bool(r.get("ok")),
                         "reason": r.get("reason")})
            for extra in ("dismissed", "simulator_crashed", "state", "phoneConnected",
                          "change"):
                if r.get(extra) is not None:
                    done[-1][extra] = r[extra]
            if r.get("ok") and r.get("crashed_after_landing"):
                # An anchored gesture landed and the simulator then died: the
                # step is ok, but the recipe's screen is gone. Running on
                # would relaunch a bare simulator and "confirm" taps there.
                return {"ok": False, "screen": screen, "anchor": None,
                        "steps": done,
                        "error": f"step {i + 1} of {len(steps)} ({kind}) landed, "
                                 f"then the simulator crashed; the screen the "
                                 f"recipe was heading for is gone"}
            if not r.get("ok"):
                return {"ok": False, "screen": screen, "anchor": None,
                        "steps": done,
                        # 1-based, "of N": a 0-based "step 1" read as the
                        # first step and sent a diagnosis down the wrong path.
                        "error": f"step {i + 1} of {len(steps)} ({kind}) did not "
                                 f"change the screen: "
                                 f"{r.get('reason')}. Pass \"confirm\": false on "
                                 f"that step if it is not supposed to."}
        img = self._capture()
        anchor_ok = None
        if anchor:
            # NOT bool(): contains_any returns None when OCR is unavailable or
            # read nothing, and None means "skipped". Collapsing that to False
            # made every anchored nav fail on a machine with no OCR backend.
            anchor_ok = ocr.contains_any(img, anchor)
        return {"ok": anchor_ok is not False, "screen": screen,
                "anchor": anchor_ok, "steps": done}

    def _shot_on_step(self, step: dict) -> dict:
        try:
            r = self.shot(step["name"], crop=step.get("crop", True),
                          frame=step.get("frame", True), anchor=step.get("anchor"),
                          **({"out_dir": step["out_dir"]} if step.get("out_dir") else {}),
                          **({"settle_s": step["settle_s"]} if "settle_s" in step else {}),
                          marker=step["marker"],
                          marker_timeout_s=float(step.get("timeout", 20)),
                          marker_regex=bool(step.get("regex", False)))
        except SimError as exc:
            return {"ok": False, "reason": str(exc)}
        out = {"ok": True, "path": r["path"], "line": r.get("marker_line"),
               "anchor": r.get("anchor")}
        if r.get("occluded_by"):
            out["occluded_by"] = r["occluded_by"]
            out["warnings"] = r.get("warnings", [])
        return out

    # ── screenshot ─────────────────────────────────────────────────────────────
    @_with_dismissed
    def shot(self, name: str, crop: bool = True, frame: bool = False, anchor=None,
             out_dir: str | None = None,
             settle_s: float = DEFAULT_SHOT_SETTLE_S, marker: str | None = None,
             marker_timeout_s: float = 20.0, marker_regex: bool = False) -> dict:
        # Let the app settle before capturing — the launch "notification" banner
        # (an app's first-run / empty-state toast) auto-dismisses a couple of
        # seconds after boot and the real page then renders; shooting too early
        # catches the banner. dismiss_modal_dialogs clears stray sim dialogs too.
        #
        # frame=False (the DEFAULT, "native") saves the tight round-face crop.
        # frame=True composites the captured face onto Garmin's SDK device PNG —
        # the full watch body + silicone band — for store images. It is opt-in
        # because that output contains Garmin's device artwork, which a user must
        # not commit or redistribute by accident. Framing falls back to the raw
        # crop if face detection or the SDK device PNG is unavailable.
        # `marker`: take the shot when the app's console prints that text (an
        # app's own "page N is up" line) instead of after a guessed sleep.
        # `settle_s` then counts from the marker.
        hit = (self.wait_marker(marker, marker_timeout_s, marker_regex)
               if marker else None)
        su.dismiss_modal_dialogs(verbose=False)
        self._rebind()
        su.restore_window(self._hwnd)
        if settle_s > 0:
            time.sleep(settle_s)
        img = self._capture()
        od = out_dir or self.out_dir
        os.makedirs(od, exist_ok=True)
        path = os.path.join(od, f"{name}.png")
        out_img = img
        framed_ok = False
        if frame:
            f = self._framed(img)
            if f is not None:
                out_img = f
                framed_ok = True
        if not framed_ok and crop:
            out_img = self._crop_face(img) or img
        out_img.save(path)
        # OCR the screen from the tight face crop (framing shrinks + surrounds the
        # screen, which can hurt text recognition).
        anchor_ok = None
        if anchor:
            a_img = self._crop_face(img) or img
            anchor_ok = ocr.contains_any(a_img, anchor)
        res = {"ok": True, "path": path, "anchor": anchor_ok,
               "framed": framed_ok, **({"marker_line": hit["line"]} if hit else {}),
               "loaded": _safe(su._looks_like_app_loaded, img)}
        pinned = _safe(self._storage_crash_check, od)
        if pinned:
            res["crash_evidence"] = pinned
        return res

    # Logical face resolution per device (drives the face detector's scale snap).
    DEVICE_RES = {"venu3": 454, "venu3s": 390, "venu2": 416, "venu2s": 360,
                  "venu2plus": 416, "vivoactive5": 390, "fr965": 454, "fr265": 416,
                  "fr255": 260, "fenix7": 260, "fr955": 260}

    DEFAULT_DEVICE_RES = 454

    def _device_id(self):
        # During a load, the device being loaded -- `current` still names the
        # previous app's device until the load is verified.
        loading = getattr(self, "_loading_device", None)
        if loading:
            return loading
        return self.current[1] if self.current else DEFAULT_DEVICE

    def _device_res(self, device=None):
        """Logical face resolution, used to snap the detected face radius.

        The SDK knows this for every device it ships, so ask it first
        (compiler.json -> resolution.width) and keep DEVICE_RES only as an
        offline fallback. The hand-maintained table went stale the moment a
        device outside it was driven: fr265s is a 360px face, the table had no
        entry, and the 454 guess mis-snapped every crop of that run.

        A device neither the SDK nor the table knows still falls back to 454,
        which is wrong for a smaller display and shows up as an oddly cropped
        screenshot rather than an error -- so say so once instead of silently
        guessing.
        """
        dev = device or self._device_id()
        res = self._sdk_device_res(dev) or self.DEVICE_RES.get(dev)
        if res is None:
            if dev not in self._warned_devices:
                self._warned_devices.add(dev)
                log.warning(
                    "unknown device %r: assuming a %dpx face. If crops look "
                    "wrong, add it to SimSession.DEVICE_RES.",
                    dev, self.DEFAULT_DEVICE_RES)
            return self.DEFAULT_DEVICE_RES
        return res

    SDK_DEVICES_DIR = preflight.devices_root()

    def _sdk_device_res(self, dev):
        """`resolution.width` from the installed SDK's device profile, or None
        when the device is not installed / the profile is unreadable. Cached
        per process (a device profile does not change under us) because this
        is read on every capture."""
        if dev in _SDK_RES_CACHE:
            return _SDK_RES_CACHE[dev]
        res = None
        try:
            import json
            path = os.path.join(self.SDK_DEVICES_DIR, dev, "compiler.json")
            with open(path) as fh:
                width = json.load(fh).get("resolution", {}).get("width")
            if isinstance(width, int) and width > 0:
                res = width
        except Exception:
            res = None
        _SDK_RES_CACHE[dev] = res
        return res

    def _face_cxcyrad(self, img, dev=None):
        """(cx, cy, radius) of the round watch face inside the full sim window, or
        None. ``dev``: the watch ``img`` shows, when that is not the session's.

        Device art first: when the simulator drew the watch body itself, the
        glass can be MEASURED against the SDK device PNG's own body-to-screen
        ratio, without reading a screen pixel. The brightness detectors below
        are the fallback, and they are wrong by ~30 px on exactly that capture
        (outside the glass lies the bezel, not bright chrome) -- worse on a
        bright page. Passing the device's logical resolution lets
        find_watch_face_auto snap the radius correctly.
        """
        dev = dev or self._device_id()
        res = self._device_res(dev)
        try:
            geo = su.device_art_screen_circle(img, dev, res)
        except Exception:
            geo = None
        if geo:
            return geo
        geo = self._sim_display_circle(img, dev)
        if geo:
            return geo
        for kwargs in ({"device_res": res}, {}):
            try:
                r = su.find_watch_face_auto(img, **kwargs)
            except Exception:
                r = None
            if r and len(r) == 3:
                return r
        return None

    def _sim_display_circle(self, img, dev=None):
        """(cx, cy, radius) from the device profile's declared display rect
        (su.sim_display_box), or None when the capture is not that device's
        art drawn 1:1. Exact where it applies -- the Windows simulator --
        where the brightness detectors were measured ~110 px off."""
        try:
            box = su.sim_display_box(img, dev or self._device_id())
        except Exception:
            box = None
        if not box:
            return None
        x0, y0, x1, y1 = box
        return (x0 + x1) // 2, (y0 + y1) // 2, min(x1 - x0, y1 - y0) // 2

    def _face_box(self, img, dev=None):
        r = self._face_cxcyrad(img, dev)
        if not r:
            return None
        cx, cy, rad = r
        W, H = img.size
        box = (max(0, cx - rad), max(0, cy - rad),
               min(W, cx + rad), min(H, cy + rad))
        return box if box[2] > box[0] and box[3] > box[1] else None

    def _crop_face(self, img, dev=None):
        box = self._face_box(img, dev)
        return img.crop(box) if box else None

    def _framed(self, img):
        """Composite the captured face onto Garmin's SDK device PNG (watch body +
        silicone band) on a premium dark background — the store-ready render. Uses
        the same framer as the batch capture pipeline. Returns None (caller falls
        back to a raw crop) if the face can't be found.

        Implemented as detect-then-apply (:meth:`_frame_geometry` +
        :meth:`_apply_frame`) so :meth:`record` can run the detection once and
        apply the identical transform to every frame of a clip."""
        geom = self._frame_geometry(img)
        if geom is None:
            return None
        try:
            return self._apply_frame(img, geom)
        except Exception:
            return None

    def _frame_geometry(self, img):
        """Detect the store-framing transform for this capture, ONCE.

        Returns a dict describing a transform :meth:`_apply_frame` can replay
        deterministically on any number of frames, or None when no framing is
        possible (no face found). Detection is the content-dependent, per-frame
        unstable part -- the brightness-based face detector has a history of
        returning the chrome instead of the face on bright content -- which is
        exactly why it runs once per clip and never per frame.

        Two modes, probed in order:

          * ``device-art``: the SIMULATOR already drew the watch body + band
            (its device-art display mode) on a white canvas. Re-detecting the
            display and compositing onto a second SDK body double-frames it:
            a ghost ring around shrunken content, worst on bright screens.
            The geometry is the crop box of the sim's own watch.
          * ``sdk``: a bare display capture; the geometry is the face circle
            (cx, cy, rad), the device's native res, and a frozen
            autocrop_screen_box for the face crop.
        """
        try:
            box = su.detect_device_art_geometry(img)
        except Exception:
            box = None
        if box is not None:
            geom = {"mode": "device-art", "box": box, "canvas_mask": None}
            try:
                # The expensive half of framing (~0.45 s of flood fill) reduced
                # to a reusable mask -- see device_art_canvas_mask. Optional:
                # without it every frame just floods again, slowly.
                geom["canvas_mask"] = su.device_art_canvas_mask(img, box)
            except Exception:
                log.debug("device-art canvas mask failed; falling back to a "
                          "per-frame flood fill", exc_info=True)
            return geom
        r = self._face_cxcyrad(img)
        if not r:
            return None
        dev = self._device_id()
        res = self._device_res(dev)
        geom = {"mode": "sdk", "cxcyrad": r, "device": dev, "res": res,
                "autocrop_box": None}
        try:
            cropped = su.crop_face(img, r[0], r[1], r[2], native_res=res)
            geom["autocrop_box"] = su.autocrop_screen_box(cropped)
        except Exception:
            pass
        return geom

    def _apply_frame(self, img, geom):
        """Replay a detected framing transform on one frame.

        Every geometric decision (crop boxes, face circle, native res, the SDK
        composite) comes from ``geom``, so applying the same geometry to every
        frame of a clip yields pixel-stable framing with zero drift."""
        if geom["mode"] == "device-art":
            return su.apply_device_art_frame(img, geom["box"],
                                             canvas_mask=geom.get("canvas_mask"))
        cx, cy, rad = geom["cxcyrad"]
        cropped = su.crop_face(img, cx, cy, rad, native_res=geom["res"])
        if geom.get("autocrop_box"):
            cropped = cropped.crop(geom["autocrop_box"])
        framed = su.make_sdk_framed_screenshot(cropped, geom["device"],
                                               autocrop=False)
        if framed is None:
            # No SDK device PNG — legacy pixel-walk body crop, no real band.
            body = su.crop_watch_body(img, cx, cy, rad)
            framed = su.make_framed_screenshot(body)
        return framed

    # ── animation recording ──────────────────────────────────────────────────
    # SLOWEST median GIF frame duration on playback (ms), ~2 fps. A CEILING,
    # never a target: _compress_durations only ever speeds a track UP to it.
    # Capture runs at ~4.6 fps, comfortably faster, so a healthy clip passes
    # through at its true wall-clock rate and this value never engages. It is
    # the floor of watchability for a DEGRADED clip: when grabs are seconds
    # apart, consecutive frames are separate POSES rather than adjacent motion
    # frames, and each needs long enough on screen to register as a distinct
    # step (a full-scene read takes ~300-500 ms). The old 120 ms default played
    # such poses at pseudo-video rate and the eye registered none of them.
    # Canonical value lives in protocol.py so the CLI/MCP/broker defaults
    # cannot drift from this one.
    DEFAULT_PLAYBACK_MS = _DEFAULT_PLAYBACK_MS

    #: Re-raise the simulator window every Nth frame of a clip. The loop skips
    #: the raise on every other frame -- that is where the old ~0.5 fps went --
    #: so this is the guard for both ways the assumption behind that can break:
    #: something steals the foreground and the rest of the frames silently
    #: capture *it*, or the window MOVES and every later grab reads the wrong
    #: screen region. It is not free: a raise plus its short settle costs
    #: ~1.05 s against a ~0.20 s frame, so at 25 it is still ~20 % of a clip's
    #: wall-clock -- the price of not silently recording the wrong window for
    #: the other 24. Raise it to trade that back. 0 disables it entirely, which
    #: is only safe when nothing else can touch the screen. The stall itself is
    #: kept out of PLAYBACK by _flatten_overhead_gaps.
    DEFAULT_REFOCUS_EVERY = 25

    def record(self, name: str, duration_s: float = 8.0, interval_ms: int = 200,
               crop: bool = True, frame: bool = False,
               out_dir: str | None = None,
               settle_s: float = DEFAULT_SHOT_SETTLE_S, keep_frames: bool = True,
               sheet_cols: int = 6, max_frames: int = 300,
               playback_ms: int = DEFAULT_PLAYBACK_MS,
               refocus_every: int = DEFAULT_REFOCUS_EVERY) -> dict:
        """Sample the running app over time into an animated GIF.

        This is a periodic SAMPLER, not a screen recorder. Every frame is a
        separate window grab, so `interval_ms` is a floor, not a guarantee, and
        a clip steps through states rather than recording true motion.

        Measured on macOS: ~0.22 s/frame, 4.6 fps end to end. It used to be
        ~2.1 s (~0.5 fps), for two reasons that were both ours rather than the
        simulator's. :func:`capture_window` re-probed the window position,
        restored it, focused it and slept a second BEFORE every single grab
        (~1.85 s around a 0.15 s `screencapture`) -- correct for a one-shot
        screenshot, pure overhead in a loop that already raised the window
        once; the loop now raises it only on frame 0 and every `refocus_every`
        frames after. And framing each frame cost ~0.48 s, ~0.47 s of which
        was a flood fill repainting the simulator's white canvas; that region
        is outside the bezel and therefore identical all clip, so it is now
        detected once as a mask and pasted (~0.02 s).

        With ``frame=True`` (opt-in; the default is the tight face crop, as for
        :meth:`shot`, because framed output contains Garmin's device artwork)
        every frame is framed exactly like :meth:`shot`: the COMPLETE watch
        (body + band) on the dark store background, via the device-art trim or
        the SDK composite. The framing
        geometry is detected ONCE on the first frame and the identical
        transform is applied to every frame, so the clip cannot jitter --
        re-running the brightness-based detection per frame is known to wobble
        on bright content. ``frame=False`` gives the tight face-box crop
        (also detected once); add ``crop=False`` for the raw window. Outputs:

          <name>.gif          -- animated GIF, TIME-COMPRESSED for playback:
                                the real capture timestamps set the frame
                                durations' RATIOS (a stall stays visibly longer
                                than a fast frame), then the whole track is
                                scaled so the median frame lasts `playback_ms`.
                                Wall-clock durations would be honest and
                                useless at the old ~2 s/frame: replayed at
                                0.5 fps a clip reads as a still image in every
                                viewer, which is exactly the "the GIF isn't
                                moving" bug. The scale only ever speeds a clip
                                UP, so at the current ~4 fps the track is
                                already faster than `playback_ms` and passes
                                through untouched. Pass playback_ms=0 to force
                                wall-clock timing;
          <name>.sheet.png    — contact sheet (grid of every frame, sheet_cols
                                wide) for frame-by-frame review in tools that
                                can't play a GIF;
          <name>.frames/      — the raw frame PNGs (keep_frames=True).

        The grab is a screen-region capture, so the sim must stay unobscured
        and stationary for the whole clip (the broker being the single sim
        actor makes that the normal case); `refocus_every` re-raises and
        re-locates it periodically in case it does not.

        `max_frames` is a MEMORY bound as much as a runtime one: every frame is
        held as a framed 1080x1080 RGB image until the GIF is written, so the
        300-frame default is ~1 GB resident. That cap used to be unreachable --
        at ~0.5 fps it meant a 10-minute clip -- and at 4.6 fps it is a ~65 s
        one. Raise it deliberately."""
        su.dismiss_modal_dialogs(verbose=False)
        self._rebind()
        su.restore_window(self._hwnd)
        if settle_s > 0:
            time.sleep(settle_s)

        od = out_dir or self.out_dir
        os.makedirs(od, exist_ok=True)

        frames = []   # (PIL.Image transformed, t_captured)
        # Gaps that are OUR bookkeeping, not the app standing still: the one
        # after frame 0 (which also pays for building the canvas mask) and the
        # one before every re-raised frame. See recording._flatten_overhead_gaps.
        overhead_gaps = set()
        box = None
        geom = None          # framing geometry, detected once on frame 0
        geom_tried = False   # never re-probe mid-clip: mixed framing jitters
        t0 = time.time()
        n = 0
        while (time.time() - t0) < duration_s and n < max_frames:
            target = t0 + (n * interval_ms) / 1000.0
            now = time.time()
            if target > now:
                time.sleep(target - now)
            # Frame 0 pays the full raise + 1 s settle: the framing geometry
            # for the WHOLE clip is detected from it, so it must not catch a
            # half-painted window. A periodic re-raise gets a short settle, not
            # none -- focus_window returns 0.3 s after the AppleScript, and a
            # window that really was buried may not have finished coming
            # forward, so a zero-settle refocus frame can capture the occluder
            # it exists to escape. Amortized over refocus_every it is ~8 ms.
            raising = n == 0 or (refocus_every > 0 and n % refocus_every == 0)
            if n == 0:
                settle = None
            else:
                settle = 0.2 if raising else 0.0
            if raising and n > 0:
                overhead_gaps.add(n - 1)
            img = self._capture(refocus=raising, grab_settle_s=settle)
            t = time.time()
            if frame and not geom_tried:
                geom_tried = True
                overhead_gaps.add(0)   # the mask build lands in gap 0
                geom = self._frame_geometry(img)
                if geom is None:
                    log.warning("record: no framing geometry found on the "
                                "first frame; falling back to the tight face "
                                "crop for this clip")
            elif raising and geom is not None and geom.get("canvas_mask"):
                # Refresh the canvas mask on a re-raised frame -- never the
                # crop BOX, which stays frozen all clip because re-detecting it
                # is what makes a clip wobble. The mask is a different animal:
                # it records which pixels were white canvas at frame 0, and
                # anything dark sitting over the canvas THEN (a notification
                # banner is the realistic one) blocks the flood there and gets
                # baked into every later frame as an un-repainted white patch.
                # Rebuilding it here bounds that to one refocus interval, and
                # also re-tracks the few px of drift the fit check tolerates.
                # This frame already pays ~1 s for the raise, so the ~0.5 s is
                # hidden in a gap the playback flattens away anyway.
                try:
                    geom["canvas_mask"] = su.device_art_canvas_mask(
                        img, geom["box"])
                except Exception:
                    log.debug("record: canvas mask refresh failed on frame %d; "
                              "keeping the previous one", n, exc_info=True)
            if geom is not None:
                try:
                    img = self._apply_frame(img, geom)
                except Exception as exc:
                    # All frames must share one size; a transform that worked
                    # on frame 0 failing later means the window changed under
                    # us -- fail loudly rather than emit a corrupt clip.
                    raise SimError(
                        f"framing failed on frame {n} after succeeding on "
                        f"frame 0 ({exc}); did the simulator window move or "
                        f"resize mid-clip?") from exc
            elif crop:
                if box is None:
                    box = self._face_box(img)
                if box:
                    img = img.crop(box)
            frames.append((img.convert("RGB"), t))
            n += 1
        if not frames:
            raise SimError("record captured no frames")
        truncated = n >= max_frames and (time.time() - t0) < duration_s
        if truncated:
            log.warning("record hit the %d-frame cap after %.1fs of the "
                        "requested %.1fs; the clip is short. The cap bounds "
                        "resident memory (~3.5 MB a frame) as well as runtime",
                        max_frames, time.time() - t0, duration_s)

        gif_path = os.path.join(od, f"{name}.gif")
        # Frame durations from the real timestamps, then time-compressed so the
        # clip actually animates (see the docstring).
        durations, speedup = _recording.gif_durations(
            [f[1] for f in frames], overhead_gaps, interval_ms, playback_ms)
        imgs = [f[0] for f in frames]
        imgs[0].save(gif_path, save_all=True, append_images=imgs[1:],
                     duration=durations, loop=0, optimize=True)

        frames_dir = None
        if keep_frames:
            frames_dir = os.path.join(od, f"{name}.frames")
            os.makedirs(frames_dir, exist_ok=True)
            for i, (im, _t) in enumerate(frames):
                im.save(os.path.join(frames_dir, f"{i:03d}.png"))

        sheet_path = os.path.join(od, f"{name}.sheet.png")
        _recording._contact_sheet(imgs, sheet_path, cols=sheet_cols)

        elapsed = frames[-1][1] - frames[0][1]
        fps = (len(frames) - 1) / elapsed if elapsed > 0 else 0.0
        return {"ok": True, "gif": gif_path, "sheet": sheet_path,
                "frames_dir": frames_dir, "frames": len(frames),
                "framed": geom is not None,
                "fps_actual": round(fps, 2), "duration_s": round(elapsed, 2),
                "gif_duration_s": round(sum(durations) / 1000.0, 2),
                "playback_speedup": round(speedup, 1),
                "truncated": truncated}

    # ── SEED_* seeding with guaranteed restore + git-clean guard ────────────────
    def seed(self, app_dir: str, consts: dict = None, patches: list = None,
             force: bool = False) -> dict:
        """Prepare a build-time seed. Two kinds, both with a byte-exact backup of
        every file touched so restore() puts them back verbatim (safer than
        regex-reverse) and never leaves SEED_*=true committed:

          consts:  {NAME: value} -> patch `const NAME = VALUE;` in
                   source/Constants.mc (the SEED_* flags).
          patches: [{file, pattern, repl}] -> regex edits on a source file inside
                   app_dir, e.g. disabling an app's GlanceView so the sim opens
                   the main view instead of the glance.

        Two guards, because this writes into your working tree:

          * every target must resolve INSIDE ``app_dir``. A ``file`` of
            ``../../.ssh/config``, or an absolute path, is refused -- so a job
            (or an MCP client that submits one) cannot turn a seed into a write
            primitive for the rest of the filesystem.
          * a target with uncommitted git changes is refused unless ``force``.
            Restore is reliable, but a SIGKILL leaves the patch in place, and
            ``git checkout`` only rescues work that was committed.

        The originals are also written to a crash-safe on-disk journal
        (:mod:`ciqkit.sim.seedjournal`) before anything is modified, so a
        SIGKILLed broker is recoverable rather than merely detectable.

        Only one seed active at a time; every touched file is restored together.
        Edits to the same file COMPOSE, in order: consts first, then each patch
        on the text the previous edit left (two patches on one file used to be
        computed from the original each, so the last one silently dropped the
        others), and the file is backed up once, as it was before any of them.
        """
        if self._seed_backup is not None:
            raise SimError("a seed is already active; restore() first")
        self._seed_backup, result = _seed.apply(app_dir, consts, patches, force)
        return result

    def restore(self) -> dict:
        """Put every seeded file back byte-exact and assert git sees no change
        (never leave SEED_*=true or a stray source patch). Idempotent."""
        if self._seed_backup is None:
            return {"ok": True, "noop": True}
        result = _seed.restore(self._seed_backup)
        self._seed_backup = None
        return result

    # ── tests ───────────────────────────────────────────────────────────────────
    TEST_RETRY_SETTLE_S = 3.0
    # Least time worth spending on the retry (after its settle). A test run
    # pushes the prg, starts the harness and runs every case; with less than
    # this it can only end as "timeout", and that would overwrite the first
    # attempt's honest "simulator-unreachable" with a verdict that blames the
    # suite. Below it the first attempt's result is reported as it was.
    TEST_RETRY_MIN_S = 10.0
    # The port wait's own cap, as before the shared deadline: a simulator
    # that has not bound its port in this long is not about to.
    TEST_PORT_WAIT_S = 20.0

    def run_tests(self, prg: str, device: str = DEFAULT_DEVICE,
                  timeout_s: float = 300.0) -> dict:
        """monkeydo <prg> <device> -t. Parse the CIQ harness summary into a
        structured result. This is one 'test-batch' chunk (the broker may run
        several for a full suite so preemption lands between them).

        Green needs a PASSED verdict AND a non-zero test count. SDK 9.1.0
        prints ``Ran N tests`` and ``PASSED (passed=N, failed=N , errors=N)``;
        monkeydo's exit code is 1 even on a clean pass, so it proves nothing.
        A run with no verdict is never green: "Unable to connect to
        simulator." prints no FAIL token, and counting FAIL tokens once
        reported that as a pass with 0 failures.

        ``timeout_s`` is the budget for ALL of it -- ensure (a cold launch),
        the port wait, both attempts and the settle between them -- not per
        monkeydo call: the broker hands over what is left of the chunk and
        joins the worker for no longer, so anything spent past it is a zombie
        worker and a simulator restart instead of a clean "timeout"."""
        deadline = time.monotonic() + timeout_s

        def left() -> float:
            return deadline - time.monotonic()

        def timed_out(out: str = "") -> dict:
            return {"ok": False, "reason": "timeout", "out": out}

        self.ensure()
        # Test PRGs get a fresh, journaled storage too: a suite that passes only
        # on what an earlier run left behind is a suite that lies.
        self._storage_begin(prg, None, "test", "fresh")
        self.current = None   # the test run replaces whatever app was up
        res = None
        for attempt in (1, 2):
            if left() <= 0:
                return timed_out()
            st = simport.wait_for_port(min(self.TEST_PORT_WAIT_S, left()))
            if not st.reachable:
                return {"ok": False, "reason": "simulator-unreachable",
                        "detail": simport.describe(st), "passed": 0, "failed": 0}
            # A listening port is not a simulator that accepts a monkeydo
            # session: on a cold start the first connection can still be
            # refused ("Unable to connect to simulator.") a moment after the
            # port appears. The load path absorbs that by polling its verify;
            # a test run has no verify, so it retries once, after a short
            # settle, before reporting the simulator unreachable.
            cmd, env, _how = simport.monkeydo_command(self.sdk, prg, device, ["-t"], st=st)
            if left() <= 0:
                return timed_out()
            try:
                # Tree-killing: monkeydo's shell/java children hold its pipes,
                # so a plain subprocess.run timeout could outlive the chunk.
                r = _compat.run_killing_tree(cmd, env=env, capture_output=True,
                                             encoding="utf-8", errors="replace",
                                             stdin=subprocess.DEVNULL, timeout=left(),
                                             **hidden_console_kwargs())
                out = (r.stdout or "") + (r.stderr or "")
            except subprocess.TimeoutExpired as e:
                return timed_out((e.output or "")[-2000:] if isinstance(e.output, str) else "")
            res = _recording._parse_test_output(out)
            if res.get("reason") != "simulator-unreachable" or attempt == 2:
                break
            if left() - self.TEST_RETRY_SETTLE_S < self.TEST_RETRY_MIN_S:
                log.warning("monkeydo could not connect on the first test run; "
                            "%.1fs left is too little to retry", left())
                break
            log.warning("monkeydo could not connect on the first test run; retrying once")
            _safe(su._kill_orphan_monkeydo)
            time.sleep(self.TEST_RETRY_SETTLE_S)
        pinned = _safe(self._storage_crash_check, None)
        if pinned:
            res["crash_evidence"] = pinned
        return res

    # ── health / teardown ───────────────────────────────────────────────────────
    def healthy(self) -> bool:
        try:
            return su.find_sim_window() is not None
        except Exception:
            return False

    def restart(self, reason: str = "unspecified", detail: str = "",
                job: str | None = None) -> dict:
        """Kill and relaunch the simulator.

        Every failure leaves here as a SimError. This is called from the
        broker's SCHEDULER thread (zombie reaping), which is guarded by
        ``except Exception``; a SystemExit escaping from the capture layer
        would kill that thread outright and leave a daemon that accepts jobs
        it will never run.

        ``reason`` is a slug (RESTART_REASONS) logged before the kill, with the
        job it happened for (``job``, else the broker's ``restart_job``), and
        appended with its duration to ``restart_log``, which the broker hands
        out per chunk and attaches to the chunk's result. A week of logs that
        said only "restarting the Connect IQ simulator" 117 times could not
        tell a wedged simulator from a load that simply had no proof.
        """
        _hold.check()   # before anything touches the window
        log.info("simulator restart reason=%s job=%s detail=%s", reason,
                 job or getattr(self, "restart_job", None) or "-",
                 " ".join(str(detail).split()) or "-")
        t0 = time.monotonic()
        try:
            return self._restart()
        finally:
            # Recorded on failure too: a restart that failed still cost its time.
            rl = getattr(self, "restart_log", None)
            if rl is not None:
                rl.append({"reason": reason,
                           "secs": round(time.monotonic() - t0, 1)})

    def _restart(self) -> dict:
        # A relaunch can bring Settings > Connection Type > BLE back as
        # "Connected". With no ADB behind it, the app's first phone call raises
        # the "no data connection" system alert, which freezes the simulator (a
        # FIT clock stuck at 0, 2026-11-30). The relaunch itself drops the link
        # when no adb forward is live (default_phone_link); this puts back a
        # caller's "Not Connected" when one is.
        phone = _safe(su.read_phone_connection)
        try:
            su._restart_simulator()
        except su.SimulatorLaunchError as exc:
            self.current = None
            raise SimError(f"restarting the simulator failed: {exc}") from exc
        except SystemExit as exc:
            self.current = None
            raise SimError("restarting the simulator failed (timeout)") from exc
        self.current = None
        self._rebind()
        if phone == "Not Connected":
            _safe(su.set_phone_connection, False)
        return {"ok": True}

    def quit(self) -> dict:
        """Close the simulator and leave it closed (the user hold's Stop mode,
        `ciqkit sim quit`).

        Killed the way ``restart`` kills it, minus the relaunch, and then
        confirmed gone: ``{"ok", "was_running", "still_running"}``, ``ok``
        false when a process outlived the kill. Not gated on the user hold:
        closing is what a person taking the computer back asks for, never
        automation driving it. ``current`` is cleared whatever happens: an app
        we may or may not have killed is not one any job can trust as its own,
        and a None here makes every later screen chunk rewind to its LOAD.
        Every failure leaves as a SimError, for the same scheduler-thread
        reason as ``restart``.
        """
        from ..capture import simctl     # not re-exported by screenshot_utils
        try:
            r = simctl.quit_simulator()
        except Exception as exc:
            self.current = None
            raise SimError(f"closing the simulator failed: {exc}") from exc
        except SystemExit as exc:
            self.current = None
            raise SimError("closing the simulator failed") from exc
        self.current = None
        return {"ok": r["still_running"] is not True, **r}


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None
