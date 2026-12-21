"""Phone-connection and FIT/GPX playback control of the Connect IQ simulator (macOS).

Moved out of ``screenshot_utils`` and re-exported there. Every collaborator
(``IS_MAC``, ``subprocess``, ``time``, other moved helpers) is read through the
``screenshot_utils`` module at call time, so tests that monkeypatch ``su.*``
still take effect here and there is no import cycle.
"""
import os
import shutil
import tempfile
import time

from .. import hold as _hold
from . import simwindows as _sw


def _su():
    from . import screenshot_utils
    return screenshot_utils


_BLE_MENU = ('tell menu 1 of menu bar item "Settings" of menu bar 1'
             ' to tell menu item "Connection Type" to tell menu 1'
             ' to tell menu item "BLE" to tell menu 1')


def read_phone_connection():
    """The checked item of Settings > Connection Type > BLE ("Connected",
    "Not Connected", "Not Initialized"), or None if unreadable / not macOS."""
    if not _su().IS_MAC:
        return None
    script = (
        'set FS to (ASCII character 31)\n'
        'tell application "System Events" to tell (first process whose name is "simulator")\n'
        f'    {_BLE_MENU}\n'
        '        set out to ""\n'
        '        repeat with mi in menu items\n'
        '            set ch to ""\n'
        '            try\n'
        '                set ch to value of attribute "AXMenuItemMarkChar" of mi\n'
        '            end try\n'
        '            if ch is missing value then set ch to ""\n'
        '            set out to out & (name of mi) & FS & ch & linefeed\n'
        '        end repeat\n'
        '        return out\n'
        '    end tell\n'
        'end tell')
    try:
        r = _su().subprocess.run(["osascript", "-e", script], capture_output=True,
                           text=True, timeout=6)
    except Exception:
        return None
    return _sw.parse_marked_item(r.stdout)


def set_phone_connection(state) -> dict:
    """Set the simulated phone link (macOS): Settings > Connection Type > BLE >
    Connected / Not Connected, then read the menu back. ``DeviceSettings.
    phoneConnected`` follows it. Returns {ok, requested, state, changed}."""
    want = _sw.phone_menu_item(state)
    if not _su().IS_MAC:
        return {"ok": False, "requested": want, "state": None,
                "error": "phone connection control is implemented for macOS only"}
    _hold.check()   # it clicks a menu: not while the user holds the machine
    before = _su().read_phone_connection()
    if before != want:
        script = (
            'tell application "System Events" to tell (first process whose name is "simulator")\n'
            f'    {_BLE_MENU}\n'
            f'        click menu item "{want}"\n'
            '    end tell\n'
            'end tell')
        try:
            _su().subprocess.run(["osascript", "-e", script], capture_output=True,
                           text=True, timeout=6)
        except Exception:  # noqa: S110
            pass   # best effort: the read-back below reports whether the click landed
        _su().time.sleep(0.5)
    after = _su().read_phone_connection()
    return {"ok": after == want, "requested": want, "state": after,
            "changed": before != after, "previous": before}


def _language_menu_script(click: bool) -> str:
    """AppleScript over Settings > Language: list every item with its tick, or
    with ``click`` first click the item named by the script's first argument.

    The name is an osascript argument (``on run argv``), never pasted into the
    script text: a name holding a ``"`` would end the literal there and run
    the rest as AppleScript, which can ``do shell script``."""
    do = '        click menu item (item 1 of argv)\n' if click else ""
    return (
        'on run argv\n'
        'set FS to (ASCII character 31)\n'
        'tell application "System Events" to tell (first process whose name is "simulator")\n'
        '    tell menu 1 of menu bar item "Settings" of menu bar 1 to tell menu item "Language" to tell menu 1\n'
        f'{do}'
        '        set out to ""\n'
        '        repeat with mi in menu items\n'
        '            set ch to ""\n'
        '            try\n'
        '                set ch to value of attribute "AXMenuItemMarkChar" of mi\n'
        '            end try\n'
        '            if ch is missing value then set ch to ""\n'
        '            set out to out & (name of mi) & FS & ch & linefeed\n'
        '        end repeat\n'
        '        return out\n'
        '    end tell\n'
        'end tell\n'
        'end run')


def read_language_menu(click: str | None = None):
    """``[(name, ticked)]`` of Settings > Language (macOS), or None if unreadable.
    With ``click`` the named item is clicked first."""
    if not _su().IS_MAC:
        return None
    if click:
        _hold.check()   # it clicks a menu: not while the user holds the machine
    try:
        r = _su().subprocess.run(["osascript", "-e", _language_menu_script(bool(click)),
                                  *(["--", click] if click else [])],
                                 capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    items = []
    for line in (r.stdout or "").splitlines():
        name, _, mark = line.partition(_sw.FS)
        if name.strip():
            items.append((name.strip(), bool(mark.strip()) and mark.strip() != "missing value"))
    return items or None


def set_simulator_language(language) -> dict:
    """Set the simulator's language through Settings > Language (macOS) and read
    the menu back. ``language`` is an item name ("German") or a three-letter
    CIQ code (eng/deu/spa/...), matched case-insensitively against the item
    names. The ``Language=N`` key in simulator.ini is NOT honoured by the
    simulator (measured 2026-12-10, SDK 9.1.0): this menu is the only switch.
    Returns {ok, requested, state, items, changed}."""
    want = str(language).strip()
    if not _su().IS_MAC:
        return {"ok": False, "requested": want, "state": None, "items": [],
                "error": "language control is implemented for macOS only"}
    items = read_language_menu()
    if not items:
        return {"ok": False, "requested": want, "state": None, "items": [],
                "error": "Settings > Language menu not readable (no simulator, or no accessibility grant)"}
    names = [n for n, _ in items]
    pick = _sw.match_language_item(want, names)
    before = next((n for n, t in items if t), None)
    if pick is None:
        return {"ok": False, "requested": want, "state": before, "items": names,
                "error": f"no Settings > Language item matches {want!r}"}
    if pick != before:
        read_language_menu(click=pick)
        _su().time.sleep(1.0)
    after = next((n for n, t in (read_language_menu() or []) if t), None)
    return {"ok": after == pick, "requested": pick, "state": after,
            "changed": before != after, "previous": before, "items": names}


#: The simulator's phone data link: it reaches a real Android phone through
#: ``adb forward tcp:7381 tcp:7381`` and nothing else.
ADB_PORT = 7381


def adb_forward_live() -> bool:
    """True when something listens on 127.0.0.1:``ADB_PORT`` (an ``adb forward``).

    Probed by binding, not connecting: a connect would open a stream through
    adb to the phone's Connect IQ app just to ask whether it is there.
    """
    import errno
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", ADB_PORT))
    except OSError as exc:
        # WSAEADDRINUSE is a separate code from EADDRINUSE on some Windows builds
        return exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", 10048))
    finally:
        s.close()
    return False


def default_phone_link():
    """After ciqkit launches the simulator: BLE "Not Connected" unless an ADB
    forward is live. Returns the set_phone_connection result, or None when it
    left the link alone.

    The simulator comes up with its saved BLE state, "Connected" out of the box.
    With no Android phone behind port 7381, every phone call an app makes
    (transmit, makeWebRequest, openWebPage) raises the "There is no data
    connection ... adb forward tcp:7381" alert. That alert is app-modal: it
    swallows taps and stalls the app (a FIT clock stuck at 0, 2026-11-30)
    until someone clicks OK, and a syncing app raises it again and again.
    "Not Connected" makes ``DeviceSettings.phoneConnected`` false instead,
    which an app has to handle anyway (a watch away from its phone).

    A live forward means someone is testing against a real phone, so the link
    is left alone then. This never switches the link *to* "Connected".
    """
    if not _su().IS_MAC or adb_forward_live():
        return None
    _hold.check()   # it clicks a menu: not while the user holds the machine
    if _su().read_phone_connection() != "Connected":
        return None
    r = _su().set_phone_connection(False)
    if r.get("ok"):
        _su().log.info("simulator phone link set to Not Connected (no adb forward on "
                       "port %d, so Connected only raises the no-data-connection alert)",
                       ADB_PORT)
    else:
        _su().log.warning("could not set the simulator phone link to Not Connected: %s", r)
    return r



def _fit_osascript(script: str, *args, timeout: float = 30) -> dict:
    r = _su().subprocess.run(["osascript", "-e", script, "--", *args], capture_output=True,
                       text=True, timeout=timeout)
    if r.returncode != 0:
        return {"error": (r.stderr or "osascript failed").strip()}
    return _sw.parse_fit_state(r.stdout)


def read_fit_playback() -> dict:
    """The Activity Data window's state ({source, file, elapsed_s, total_s}), or
    {error}. macOS only."""
    if not _su().IS_MAC:
        return {"error": "FIT playback control is implemented for macOS only"}
    return _su()._fit_osascript(_sw.FIT_STATE_SCRIPT, "state")


#: Where FIT/GPX files are copied before the file panel loads them (see stage_fit_for_panel).
FIT_STAGE_DIR = os.path.join(os.path.expanduser("~"), "Library", "Caches", "ciqkit", "fit")

#: Staged copies older than this are removed on the next call; nothing else cleans them up.
FIT_STAGE_MAX_AGE_S = 24 * 3600


def _prune_fit_stage(stage_dir: str, now: float) -> None:
    for name in os.listdir(stage_dir):
        sub = os.path.join(stage_dir, name)
        try:
            if os.path.islink(sub) or now - os.lstat(sub).st_mtime < FIT_STAGE_MAX_AGE_S:
                continue
            shutil.rmtree(sub, ignore_errors=True)
        except OSError:
            pass   # best-effort housekeeping: a stale copy must not fail a load


def stage_fit_for_panel(path: str, stage_dir: str = None) -> str:
    """The path to type into the file panel's Go-to-folder sheet for ``path``.

    The panel will not open a file under the per-user temp dir (``/var/folders/..``,
    where ``tempfile``/``os.tmpdir()`` put files, either spelling): the sheet takes
    the path but the window stays empty (2026-11-12, SDK 9.1.0; a home or ``/tmp``
    path loads). Such a file is copied to ``FIT_STAGE_DIR`` and that copy is loaded;
    any other path is returned unchanged.

    The copy keeps its basename (the playback window shows it, and the caller
    compares it) but sits in a fresh per-call subdirectory, so two files of the same
    name never overwrite each other. The stage dir is private (0700, ours, not a
    symlink -- it holds the user's activity data) and the copy is 0600; copies over
    a day old are removed here since nothing else would.
    """
    real = os.path.realpath(path)
    if not (real.startswith("/private/var/folders/") or real.startswith("/var/folders/")):
        return path
    from ..paths import _ensure_private
    stage_dir = _ensure_private(stage_dir or FIT_STAGE_DIR)
    _prune_fit_stage(stage_dir, time.time())
    sub = tempfile.mkdtemp(prefix="f-", dir=stage_dir)   # mkdtemp is created 0700
    dst = os.path.join(sub, os.path.basename(path))
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out, open(real, "rb") as src:
        shutil.copyfileobj(src, out)
    return dst


def _load_fit_file(path: str, reload: bool = False) -> dict:
    """Pick the FIT/GPX source and load ``path`` (already staged) unless the
    panel already shows it (``reload`` loads it anyway, which also resets a
    playing file); verified by the panel naming the file. Does not press play.
    Returns the panel state, or {error}."""
    st = _su()._fit_osascript(_sw.FIT_STATE_SCRIPT, "state")
    if not reload and not st.get("error") and st.get("file") == path:
        return st
    r = _su().subprocess.run(["osascript", "-e", _sw.FIT_LOAD_SCRIPT, "--", path],
                             capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or r.stdout.strip().startswith("ERR"):
        out = (r.stdout or r.stderr).strip()
        return {"error": (out[3:].strip() if out.startswith("ERR") else out) or "load script failed"}
    st = _su()._fit_osascript(_sw.FIT_STATE_SCRIPT, "state")
    if not st.get("error") and st.get("file") != path:
        return {"error": f"the playback window shows {st.get('file')!r}, not the "
                         f"requested file (the file panel did not take the path)"}
    return st


def prime_fit_source(path: str) -> dict:
    """Load ``path`` into Simulation > Activity Data WITHOUT playing it, then
    close the panel. Run before the app is pushed: with a loaded-but-stopped
    FIT the sim feeds no heart rate, so an app cannot start its session (and
    lock the panel, see simwindows.FIT_LOCKED) before playback is set up.
    The file is always reloaded: one left playing by the last run would feed
    the next app a heart rate before its playback is set up.
    Returns {ok, reason?, locked?}. macOS only; best effort."""
    path = os.path.abspath(os.path.expanduser(path))
    if not _su().IS_MAC or not os.path.isfile(path):
        return {"ok": False, "reason": "macOS only / no such file"}
    path = _su().stage_fit_for_panel(path)
    try:
        st = _load_fit_file(path, reload=True)
    except _su().subprocess.TimeoutExpired:
        return {"ok": False, "reason": "System Events did not answer"}
    if st.get("error"):
        return {"ok": False, "reason": st["error"],
                "locked": "activity timer is running" in st["error"]}
    _su()._fit_osascript(_sw.FIT_STATE_SCRIPT, "close")
    return {"ok": True}


def start_fit_playback(path: str, advance_s: float = 12.0,
                       close_window: bool = True) -> dict:
    """Simulation > Activity Data > FIT/GPX Playable File: load ``path`` and press
    play, then VERIFY it: the window must show that file, and its playback clock
    must have advanced. ``ok`` is False otherwise, with a ``reason``.

    Returns {ok, file, total_s, elapsed_s, reason?}. macOS only.
    """
    path = os.path.abspath(os.path.expanduser(path))
    res = {"ok": False, "file": path}
    if not _su().IS_MAC:
        res["reason"] = "FIT playback control is implemented for macOS only"
        return res
    if not os.path.isfile(path):
        res["reason"] = f"no such file: {path}"
        return res
    path = _su().stage_fit_for_panel(path)
    try:
        st = _load_fit_file(path)
        if st.get("error"):
            res["reason"] = st["error"]
            return res
        res["total_s"] = st.get("total_s")
        st = _su()._fit_osascript(_sw.FIT_STATE_SCRIPT, "play")
        deadline = _su().time.monotonic() + advance_s
        while not st.get("error") and not (st.get("elapsed_s") or 0) > 0:
            if _su().time.monotonic() >= deadline:
                break
            _su().time.sleep(0.7)
            st = _su()._fit_osascript(_sw.FIT_STATE_SCRIPT, "state")
        if st.get("error"):
            res["reason"] = st["error"]
            return res
        res["elapsed_s"] = st.get("elapsed_s")
        if not (st.get("elapsed_s") or 0) > 0:
            res["reason"] = (f"playback clock did not advance within {advance_s:.0f}s "
                             f"(stuck at {st.get('elapsed_s')})")
            return res
        res["ok"] = True
        if close_window:
            # the panel sits over the watch face; playback goes on without it
            _su()._fit_osascript(_sw.FIT_STATE_SCRIPT, "close")
    except _su().subprocess.TimeoutExpired:
        res["reason"] = "System Events did not answer while driving the Activity Data window"
    return res
