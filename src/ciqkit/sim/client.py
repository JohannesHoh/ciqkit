"""Client library + CLI for the simulator broker.

Connects to the broker daemon over its control channel (a unix socket, or
authenticated loopback TCP on Windows -- see :mod:`ciqkit.sim.transport`),
auto-spawning it
(ssh-agent style) if it is not running. The library API mirrors the CLI, so a
capture script or an MCP shim can call it directly.

CLI (see ``ciqkit sim --help``)::

  ciqkit sim status
  ciqkit sim shot   NAME  [--project DIR] [--prg PATH] [--anchor TEXT] [--urgent]
  ciqkit sim record NAME  [--project DIR] [--duration 8]
  ciqkit sim nav    --to SCREEN --steps '<json>' [--anchor TEXT]
  ciqkit sim shots  (--all | --screen NAME ...) [--out-dir DIR]   # [[screens]] in ciqkit.toml
  ciqkit sim test   [--prg build/MyApp-test.prg] [--priority batch]
  ciqkit sim wait   JOB_ID [--timeout 600]
  ciqkit sim bump   JOB_ID [--priority urgent]
  ciqkit sim cancel JOB_ID
  ciqkit sim restore
  ciqkit sim shutdown
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time

from . import jobs
from . import protocol as proto
from . import seedjournal
try:
    from ..leases import ENV_KEY as LEASE_ENV_KEY
except ImportError:          # nothing to strip if leases cannot load here
    LEASE_ENV_KEY = "CIQKIT_LEASES_HELD"
from . import transport
from .._compat import (IS_WIN, which_no_cwd, detached_popen, hidden_console_kwargs,
                       try_lock, unlock)
from .envcfg import env_float
from .protocol import DEFAULT_PLAYBACK_MS, Job, ChunkKind, Priority

SPAWN_WAIT_S = env_float("CIQSIM_SPAWN_WAIT_S", 20.0)


# Read timeout for ops the broker answers at once (status, ping, bump, cancel,
# submit, shutdown). A wedged broker then fails in seconds rather than the ~10
# minutes a blocking WAIT may legitimately take; only `wait` passes its own.
# Shorter than ZOMBIE_GRACE_S on purpose: the broker answers these under its
# lock, and its scheduler never holds that lock across a session call -- seed
# restores included (see Broker._restore_now) -- so no answer waits on the GUI.
CHEAP_RPC_TIMEOUT_S = 10.0


class BrokerNotRunning(OSError):
    """Nothing is listening on the control socket.

    A distinct type on purpose: "no daemon" and "the daemon died mid-reply" are
    both OSError, and reporting the second as the first sends the user looking
    for a broker that was there a moment ago.
    """


class BrokerError(RuntimeError):
    """The broker answered with an error reply.

    ``code`` is one of ``protocol.ERROR_CODES`` -- branch on it, never on the
    message, which is human text. ``reply`` is the whole answer, for a caller
    that prints it. A RuntimeError because that is what a refused SUBMIT always
    raised, and the per-screen loops of ``shots`` still catch it as one.
    """

    def __init__(self, code: str, message: str, reply: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reply = reply if reply is not None else proto.error_reply(code, message)


# `ciqkit sim` exit code when the simulator is held or stopped by the user, the
# same "not available, try later" code `ciqkit lease` uses (sysexits EX_TEMPFAIL).
EX_TEMPFAIL = 75
# How long one blocking WAIT sits in a continuous hold before it answers `held`.
HELD_POLL_S = 30.0
ON_HOLD_MODES = ("auto", "wait", "fail")


def resolve_on_hold(on_hold: str | None) -> str:
    """The explicit value, else ``CIQKIT_ON_HOLD``, else ``auto``. An unknown
    value in the environment falls back to ``auto``; an unknown argument is a bug."""
    if on_hold is None:
        env = os.environ.get("CIQKIT_ON_HOLD", "").strip().lower()
        return env if env in ON_HOLD_MODES else "auto"
    if on_hold not in ON_HOLD_MODES:
        raise ValueError(f"on_hold must be one of {', '.join(ON_HOLD_MODES)}, got {on_hold!r}")
    return on_hold


def hold_will_wait(on_hold: str, reply: dict) -> bool:
    """Whether ``on_hold`` policy keeps waiting after this held reply."""
    if proto.error_code(reply) != proto.E_HELD or on_hold == "fail":
        return False
    h = reply.get("hold") or {}
    indefinite = h.get("until") is None or h.get("mode") == "stop"
    return on_hold == "wait" or not indefinite


def _check(r: dict, *, allow=()) -> dict:
    """``r`` itself, unless it is an error reply whose code is not in ``allow``."""
    code = proto.error_code(r)
    if code is not None and code not in allow:
        raise BrokerError(code, str(r.get("error")), r)
    return r


class Client:
    def __init__(self, sock_path: str | None = None, autospawn: bool = True):
        self.sock_path = sock_path or proto.socket_path()
        self.autospawn = autospawn

    def _connect(self) -> socket.socket:
        try:
            return transport.connect(self.sock_path, timeout=5.0)
        except OSError as exc:
            if not self.autospawn:
                if isinstance(exc, (FileNotFoundError, ConnectionRefusedError)):
                    raise BrokerNotRunning(str(exc)) from None
                raise
            spawn_daemon(self.sock_path)
            # A cold daemon imports numpy and Pillow before it listens; on a
            # Windows box with real-time AV scanning every freshly opened .pyd
            # that alone has been measured at several seconds.
            deadline = time.time() + SPAWN_WAIT_S
            while time.time() < deadline:
                try:
                    return transport.connect(self.sock_path, timeout=5.0)
                except OSError:
                    time.sleep(0.1)
            tried = ", ".join(broker_python_candidates())
            raise RuntimeError(
                "the ciqkit broker did not start.\n"
                "  The usual cause is a base install: driving the simulator "
                "needs Pillow, numpy and pyautogui.\n"
                "    pip install \"ciqkit[sim]\"\n"
                "  None of these interpreters could import them: "
                f"{tried}\n"
                "  (A .venv in the current directory is never tried: that would "
                "run a checkout's own interpreter.)\n"
                "  Point CIQKIT_PYTHON at one that can, run `ciqkit doctor` "
                "for the full picture, or read the log at "
                f"{os.path.join(proto.runtime_dir(), 'brokerd.log')}") from None

    def _rpc(self, req: dict, read_timeout: float | None = None) -> dict:
        s = self._connect()
        try:
            s.settimeout(CHEAP_RPC_TIMEOUT_S if read_timeout is None else read_timeout)
            s.sendall(proto.dumps(req))
            f = s.makefile("rb")
            line = f.readline()
            if not line:
                # The broker closed the connection without answering: it died
                # or was killed mid-request.
                return proto.error_reply(proto.E_INTERNAL, "no response")
            return proto.loads(line)
        finally:
            s.close()

    # library API. Every op raises BrokerError on an error reply; the dict it
    # returns is a success -- or, from wait(), a finished job (which may have
    # failed: its verdict is jobs.verdict's) or a wait timeout, whose reply
    # carries the still-running job.
    def ping(self) -> dict:
        return _check(self._rpc({"op": proto.Op.PING}))

    def preflight(self, request: bool = False) -> dict:
        """What the BROKER may do; ``request`` has macOS list it in its settings."""
        return _check(self._rpc({"op": proto.Op.PREFLIGHT, "request": request},
                                read_timeout=100.0))

    def submit(self, job: Job) -> str:
        r = self._rpc({"op": proto.Op.SUBMIT, "job": job.to_dict()})
        if proto.error_code(r) == proto.E_SHUTTING_DOWN:
            # Reached a broker on its way out (e.g. right after `sim shutdown`).
            # Let it finish exiting, then submit again: the connect autospawns
            # a fresh one.
            self.wait_gone()
            r = self._rpc({"op": proto.Op.SUBMIT, "job": job.to_dict()})
        _check(r)
        if not r.get("ok"):
            raise BrokerError(proto.E_INTERNAL, "submit failed", r)
        return r["job_id"]

    def wait(self, job_id: str, timeout_s: float = 600.0, *, on_hold: str = "block",
             held_poll_s: float = 30.0) -> dict:
        """One WAIT round trip. A ``held`` / ``user_stopped`` reply is returned,
        not raised: like a wait timeout, the job (if any) is still in the reply.

        ``on_hold="return"`` answers at once while the user holds the simulator;
        ``"block"`` keeps waiting (held time is not charged to ``timeout_s``) but
        answers ``held`` after ``held_poll_s`` of continuous hold, which is why
        the read timeout must allow for it on top of ``timeout_s``.
        """
        req = {"op": proto.Op.WAIT, "job_id": job_id, "timeout_s": timeout_s,
               "on_hold": on_hold, "held_poll_s": held_poll_s}
        return _check(self._rpc(req, read_timeout=timeout_s + held_poll_s + 30),
                      allow=(proto.E_WAIT_TIMEOUT, proto.E_HELD, proto.E_USER_STOPPED))

    def submit_wait(self, job: Job, timeout_s: float | None = None, *,
                    on_hold: str | None = None, on_held=None) -> dict:
        """Submit and wait. ``timeout_s`` defaults to :func:`jobs.wait_budget`,
        so a caller only passes one to override it (the CLI's ``--max``).

        ``on_hold`` is what to do while the user holds the simulator
        (``"auto"`` | ``"wait"`` | ``"fail"``; ``None`` reads ``CIQKIT_ON_HOLD``,
        else ``"auto"``):

        * ``auto``: wait through a timed hold; return the ``held`` reply as soon
          as the hold is indefinite.
        * ``wait``: wait even through an indefinite hold.
        * ``fail``: return the ``held`` reply at once.

        A Stop (``user_stopped``) always ends the wait. The held / user_stopped
        reply is *returned* (``ok`` false, ``code`` set), never raised, so an
        unattended script that reads ``r["ok"]`` does not crash; that includes a
        SUBMIT refused because the user stopped the simulator. Re-waits always
        use the same job id; the job is never resubmitted. A held return leaves
        the job QUEUED in the broker (it runs after the resume): the caller
        cancels it (``cancel(job_id)``) or keeps waiting (``wait_policy``).
        The ``ciqkit sim`` CLI cancels its own on giving up.

        The budget is charged for non-held time only. The broker already excludes
        held time from each WAIT, but it restarts the budget per call, so this
        loop passes on what is left. A WAIT answered ``held`` is charged its
        elapsed time minus ``held_poll_s`` when it was a blocking wait (it sat
        that long in the hold before answering) and the full elapsed time when
        it was answered at once; this over- or under-charges by a few seconds.

        ``on_held(reply)`` is called for every held reply, including a final one.
        """
        on_hold = resolve_on_hold(on_hold)
        try:
            jid = self.submit(job)
        except BrokerError as e:
            if e.code != proto.E_USER_STOPPED:
                raise
            if on_held is not None:
                on_held(e.reply)
            return e.reply
        return self.wait_policy(jid, timeout_s or jobs.wait_budget(job),
                                on_hold=on_hold, on_held=on_held)

    def wait_policy(self, job_id: str, timeout_s: float, *, on_hold: str | None = None,
                    on_held=None) -> dict:
        """Wait for an existing job under the ``on_hold`` policy of
        :meth:`submit_wait` (which is this after a submit). Same job id on every
        re-wait."""
        on_hold = resolve_on_hold(on_hold)
        jid = job_id
        remaining = float(timeout_s)
        # "auto" asks WAIT to answer at once on a hold so an indefinite one is
        # seen immediately; once a hold is known to be timed it blocks instead.
        block = on_hold == "wait"
        while True:
            t0 = time.monotonic()
            r = self.wait(jid, max(remaining, 1.0),
                          on_hold="block" if block else "return",
                          held_poll_s=HELD_POLL_S)
            code = proto.error_code(r)
            if code == proto.E_USER_STOPPED:
                if on_held is not None:
                    on_held(r)
                return r
            if code != proto.E_HELD:
                return r
            if on_held is not None:
                on_held(r)
            if not hold_will_wait(on_hold, r):
                return r
            spent = time.monotonic() - t0
            remaining -= max(0.0, spent - HELD_POLL_S) if block else spent
            block = True

    def status(self) -> dict:
        return _check(self._rpc({"op": proto.Op.STATUS}))

    def peek(self, crop: str = "display") -> dict:
        """PEEK: the broker's latest look at the screen (see Broker._peek).
        Returned as is, error replies included: ``no_simulator`` and
        ``no_frame`` are answers for a viewer, not failures to raise.
        ``crop`` is sent only when it is not the default, so the request an
        older broker sees is unchanged."""
        req = {"op": proto.Op.PEEK}
        if crop != "display":
            req["crop"] = crop
        return self._rpc(req, read_timeout=CHEAP_RPC_TIMEOUT_S + 10.0)

    def peek_history(self, since: float, crop: str = "display",
                     max_n: int | None = None) -> dict:
        """PEEK_HISTORY: the job screens the broker kept since ``since``
        (see Broker._peek_history). A broker from before the op answers
        "unknown op": that is returned as ``{ok: True, frames: []}``, since
        such a broker keeps no history. Other error replies are returned as is."""
        req = {"op": proto.Op.PEEK_HISTORY, "since": since}
        if crop != "display":
            req["crop"] = crop
        if max_n is not None:
            req["max"] = max_n
        r = self._rpc(req, read_timeout=CHEAP_RPC_TIMEOUT_S + 10.0)
        if (proto.error_code(r) == proto.E_BAD_REQUEST
                and "unknown op" in str(r.get("error", ""))):
            return {"ok": True, "frames": []}
        return r

    def bump(self, job_id: str, priority: int = Priority.URGENT) -> dict:
        return _check(self._rpc({"op": proto.Op.BUMP, "job_id": job_id,
                                 "priority": priority}))

    def cancel(self, job_id: str) -> dict:
        return _check(self._rpc({"op": proto.Op.CANCEL, "job_id": job_id}))

    def quit(self, force: bool = False) -> dict:
        """Close the simulator app (QUIT). Raises BrokerError: ``in_use`` when
        live jobs refuse it (``force`` cancels them), ``shutting_down`` when the
        broker is on its way out. Waits for the broker's next chunk boundary
        (up to its QUIT_WAIT_S) plus the close itself (CIQSIM_ZOMBIE_GRACE_S)."""
        grace = env_float("CIQSIM_ZOMBIE_GRACE_S", 60.0)
        return _check(self._rpc({"op": proto.Op.QUIT, "force": bool(force)},
                                read_timeout=30.0 + grace + 15.0))

    def shutdown(self, wait_s: float = 30.0) -> dict:
        """Stop the broker and return once it has actually exited.

        The SHUTDOWN reply comes back while the daemon is still running: its
        accept loop polls a stop flag once a second, then it restores seeds and
        exits. Returning at the reply let the next command reach the dying
        broker -- its job vanished with it and the WAIT, sent to the freshly
        spawned one, came back "no such job". ``stopped`` says whether it
        exited within ``wait_s``.
        """
        r = _check(self._rpc({"op": proto.Op.SHUTDOWN}))
        if r.get("ok"):
            r["stopped"] = self.wait_gone(wait_s)
        return r

    def wait_gone(self, timeout_s: float = 30.0) -> bool:
        """Block until no broker holds the daemon-singleton lock beside the
        socket. That flock is released by the kernel only when the broker
        process has exited, so unlike the socket file it cannot be stale or
        early. True when it is free, False on timeout."""
        lock_path = self.sock_path + ".lock"
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
            except FileNotFoundError:
                return True               # no broker has ever run here
            try:
                if try_lock(fd):
                    unlock(fd)
                    return True
            except OSError:
                pass
            finally:
                os.close(fd)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)


# The broker needs the sim extras (Pillow, numpy, pyautogui); the process that
# *calls* the client often does not have them. An MCP shim, a build script or a
# bare `python3 -m` run can import ciqkit fine over PYTHONPATH and still be a
# base interpreter — spawning the daemon with sys.executable then fails with
# "the ciqkit broker did not start", which reads like missing deps rather than
# the wrong interpreter. So pick an interpreter that can actually run it.
_BROKER_PROBE = (
    "import PIL, numpy, pyautogui, ciqkit.sim.broker"  # noqa: F401
)


def _python_argv(python: str, *args: str) -> list[str]:
    """argv for running ciqkit code under ``python`` without the caller's cwd.

    ``-c`` and ``-m`` put the current directory first on sys.path, so a
    ``json.py`` or ``numpy.py`` in whatever checkout the user ran
    ``ciqkit sim`` from would be imported into the probe and then into the
    long-lived daemon. ``-P`` (3.11+, which ciqkit requires) drops that entry;
    the caller also runs the child from the private runtime dir, so a relative
    PYTHONPATH entry cannot reach back into the checkout either.

    Not ``-I``: it implies ``-E`` and ``-s``, which drop PYTHONPATH and the user
    site-packages -- exactly how an MCP shim or a ``pip install --user`` finds
    ciqkit and its extras. Those come from the user's own environment, not
    from the directory they happen to be in.
    """
    return [python, "-P", *args]


def _can_run_broker(python: str) -> bool:
    try:
        r = subprocess.run(_python_argv(python, "-c", _BROKER_PROBE),
                           cwd=proto.runtime_dir(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=30,
                           **hidden_console_kwargs())
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


# Where a venv keeps its interpreter: bin/python on POSIX, Scripts\python.exe
# on Windows.
_VENV_PYTHON = ("Scripts", "python.exe") if IS_WIN else ("bin", "python")

# Owners a venv directory may have besides the user: the admin-equivalents
# (SYSTEM, Administrators, TrustedInstaller; root on POSIX), who could replace
# the interpreter anyway.
_WIN_TRUSTED_OWNERS = frozenset({
    "S-1-5-18", "S-1-5-32-544",
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
})


def _owned_safely(path: str, *, check_mode: bool = True) -> bool:
    """``path`` belongs to us (or the admin) and nobody else can write it."""
    try:
        if IS_WIN:
            from .. import _winapi
            mine, owner = _winapi.owned_by_me(path)
            return mine or owner in _WIN_TRUSTED_OWNERS
        st = os.lstat(path)
    except OSError:
        return False
    if st.st_uid not in (os.getuid(), 0):
        return False
    return not (check_mode and st.st_mode & 0o022)


def _trusted_venv_python(venv: str) -> str | None:
    """The interpreter of ``venv`` if it is one only we could have put there.

    A `.venv` found by walking up the directory tree can be anyone's: on a
    shared machine ``/tmp/.venv`` (or ``C:\\.venv``, which any user may create)
    sits above everything under it, and running it -- even as a probe -- is
    running its owner's code as us. So the venv and its bin dir must be ours
    and not group/world-writable, and the interpreter entry ours (it is
    usually a symlink, whose own mode means nothing).
    """
    bindir = os.path.join(venv, _VENV_PYTHON[0])
    cand = os.path.join(bindir, _VENV_PYTHON[1])
    if not os.path.exists(cand):
        return None
    if not (_owned_safely(venv) and _owned_safely(bindir)
            and _owned_safely(cand, check_mode=False)):
        return None
    return cand


def _venvs_above(start: str):
    """Yield the trusted `.venv` interpreter for `start` and each parent."""
    d = os.path.abspath(start)
    seen = set()
    while d and d not in seen:
        seen.add(d)
        cand = _trusted_venv_python(os.path.join(d, ".venv"))
        if cand:
            yield cand
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent


def broker_python_candidates() -> list[str]:
    """Interpreters to try for the daemon, best first.

    Only interpreters the user chose or ciqkit is installed with. Not a
    `.venv` in or above the current directory: that would run the
    interpreter of whatever checkout the user is standing in (SECURITY.md
    §2). A project whose venv should run the broker sets CIQKIT_PYTHON.
    """
    out = []

    def add(p):
        if p and p not in out:
            out.append(p)

    chosen = os.environ.get("CIQKIT_PYTHON")
    # The probe and the daemon run from the runtime dir, not the caller's cwd,
    # so a relative path like `.venv/bin/python` must be anchored here, where
    # the user meant it. A bare name (`python3`) is a PATH lookup.
    if chosen and os.path.dirname(chosen):
        chosen = os.path.abspath(chosen)
    elif chosen and IS_WIN:
        # CreateProcess searches the caller's cwd before PATH for a bare name,
        # whatever cwd= says; resolve it ourselves, PATH only (not found ->
        # not a candidate, rather than a bare name CreateProcess would find
        # in the cwd).
        chosen = which_no_cwd(chosen)
    add(chosen)
    add(sys.executable)
    # The venv ciqkit itself is installed into, when this module was imported
    # from one.
    add(os.path.join(sys.prefix, *_VENV_PYTHON))
    # A .venv beside the ciqkit checkout this module was imported from -- the
    # editable-install layout, when a base interpreter reaches that checkout
    # over PYTHONPATH.
    for cand in _venvs_above(os.path.dirname(os.path.abspath(__file__))):
        add(cand)
    return out


def _cached_broker_python_path() -> str:
    return os.path.join(proto.runtime_dir(), "broker-python")


def _install_dir() -> str:
    """Where the importing ciqkit package lives: identifies which checkout/venv
    a cached interpreter was chosen for."""
    import ciqkit
    return os.path.dirname(os.path.abspath(ciqkit.__file__))


def _read_cached_python() -> str | None:
    """The cached interpreter, only if it was written for THIS ciqkit install.

    The runtime dir is per-user, so two checkouts (two venvs) share it; a cache
    from the other one made `ciqkit doctor` here spawn that checkout's broker.
    The old plain-text format carries no install, so it counts as a miss.
    """
    try:
        with open(_cached_broker_python_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("ciqkit_path") != _install_dir():
        return None
    py = data.get("python")
    return py if isinstance(py, str) and py else None


def resolve_broker_python() -> str | None:
    """First candidate that can import the broker AND the sim extras.

    An explicit CIQKIT_PYTHON always wins, and is never cached over. Otherwise
    sys.executable comes next, then the cache of an earlier search (keyed on this
    ciqkit install) so the probe (a subprocess import per candidate) runs once
    per machine-boot rather than once per spawn. The cache only saves the probe,
    it is not a trust anchor: a cached path is used only while it is still one
    of :func:`broker_python_candidates`, so it cannot carry a choice the current
    rules refuse (older releases cached a `.venv` found above the caller's cwd).
    """
    # The explicit choice is the first candidate, anchored and PATH-resolved
    # there; a broken one falls through to the others (the caller's error
    # message still names CIQKIT_PYTHON).
    cands = broker_python_candidates()
    explicit = os.environ.get("CIQKIT_PYTHON")
    if not explicit:
        # The interpreter running this client is the one that imported THIS
        # ciqkit, so it is the right broker whenever it can run one.
        if _can_run_broker(sys.executable):
            return sys.executable
        cached = _read_cached_python()
        if (cached and cached in cands and os.path.exists(cached)
                and _can_run_broker(cached)):
            return cached

    for cand in cands:
        if _can_run_broker(cand):
            if not explicit:
                try:
                    with open(_cached_broker_python_path(), "w", encoding="utf-8") as f:
                        json.dump({"python": cand, "ciqkit_path": _install_dir()}, f)
                except OSError:
                    pass
            return cand
    return None


_DAEMON_PATH_VARS = ("CIQKIT_DEV_KEY", "CIQ_HOME", "CIQKIT_BASH")


def spawn_daemon(sock_path: str | None = None):
    """Start the broker in the background. Idempotent: a second daemon sees the
    live socket and exits immediately."""
    # Absolute: the daemon does not run in the caller's cwd (see below).
    sock_path = os.path.abspath(sock_path or proto.socket_path())
    rundir = proto.runtime_dir()
    log_path = os.path.join(rundir, "brokerd.log")
    env = dict(os.environ, CIQSIM_SOCK=sock_path)
    # The daemon outlives whoever spawned it. If that caller was running under
    # `ciqkit lease sim -- ...`, the inherited "already held" marker would make
    # every one of the daemon's own `sim` lease acquisitions a no-op for its
    # whole life -- long after the real holder exited -- and an unmigrated
    # script could then drive the simulator alongside it.
    env.pop(LEASE_ENV_KEY, None)
    env.pop("CIQKIT_APP", None)
    # Path-valued settings the daemon reads itself: it runs from the runtime
    # dir, so a relative value must be anchored at the caller's cwd, where the
    # user meant it (and where `ciqkit doctor` checks it).
    for var in _DAEMON_PATH_VARS:
        val = env.get(var)
        if val and not os.path.isabs(os.path.expanduser(val)):
            env[var] = os.path.abspath(os.path.expanduser(val))
    if IS_WIN:
        # CreateProcess (and shutil.which from 3.12) otherwise look for a bare
        # "git" / "java" / "powershell" in the current directory before PATH.
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    # macOS, opt-in: through ciqkit.app the broker has its own name in the
    # privacy settings (see ciqkit.macapp). An explicit CIQKIT_PYTHON wins.
    from .. import macapp
    if not os.environ.get("CIQKIT_PYTHON") and macapp.installed_for_me():
        try:
            macapp.launch(env, log_path)
            return
        except macapp.AppError as exc:
            with open(log_path, "a") as f:
                f.write(f"[client] ciqkit.app did not start ({exc}); "
                        "starting the broker without it\n")
    python = resolve_broker_python()
    logf = open(log_path, "a")
    if python is None:
        # Nothing viable found. Still try sys.executable so the daemon log
        # carries the real ImportError for whoever reads it.
        python = sys.executable
        logf.write("[client] no interpreter with the sim extras found; "
                   f"falling back to {python}\n")
        logf.flush()
    # Detached the way each platform needs (see _compat.detached_popen): on
    # Windows that means a hidden console of its own, so the daemon survives
    # the terminal that started it and its builds and pushes do not flash
    # console windows over the simulator mid-capture.
    # cwd is the private runtime dir, never the caller's: the daemon outlives
    # the command that started it, and from the caller's checkout it would
    # import that checkout's modules (see _python_argv) and, on Windows, run a
    # git.exe / java.exe planted there.
    detached_popen(_python_argv(python, "-m", "ciqkit.sim.broker"), env=env, cwd=rundir,
                   stdout=logf, stderr=logf, stdin=subprocess.DEVNULL)


# ── CLI ───────────────────────────────────────────────────────────────────────
def _prio(args) -> int:
    return jobs.priority(getattr(args, "priority", None), getattr(args, "urgent", False))


def _project_dir(args) -> str:
    """The Connect IQ project directory this job targets.

    Defaults to the current directory, so the common case is just running the
    command from inside your project.
    """
    try:
        return jobs.project_dir(
            getattr(args, "project", None), flag="--project",
            hint=" Pass --project <dir>, or run from inside the project.")
    except jobs.JobError as e:
        raise SystemExit(f"error: {e}") from None


def _project_name(project_dir: str) -> str:
    return jobs.app_name(project_dir)


def _abs(project_dir, path):
    return jobs.abs_path(project_dir, path)


def _framing_flags(sp, what="the watch face"):
    """--framed (opt-in) and --native (the default, still accepted).

    Native is the default because a framed render pastes the face into
    Garmin's SDK device image: output a user commits or publishes without
    thinking about it must not contain Garmin's artwork. --native stays
    accepted so scripts written for the old default keep working."""
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--framed", action="store_true",
                   help=f"composite {what} onto the SDK device image (body + band) "
                        "for store listings. Contains Garmin's device artwork: "
                        "do not commit or redistribute it")
    g.add_argument("--native", action="store_true",
                   help="cropped watch face only, without the device image "
                        "(the default; accepted for older scripts)")


def _frame(args) -> bool:
    # --no-crop saves the raw window, which nothing frames.
    return bool(args.framed) and not args.no_crop


def build_parser(prog="ciqkit sim"):
    import argparse
    p = argparse.ArgumentParser(
        prog=prog,
        description="Drive the Connect IQ Simulator through the ciqkit broker.",
        epilog="exit codes: 0 ok; 1 the job or the broker failed; 2 usage error; "
               "3 an expected anchor was contradicted; 75 (EX_TEMPFAIL) the user "
               "paused or stopped the simulator and the command gave up "
               "(see --on-hold), or `quit` was refused because jobs or a lease "
               "are using the simulator: retry later.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def on_hold_opt(sp):
        sp.add_argument("--on-hold", choices=list(ON_HOLD_MODES), default=None,
                        help="when the user has paused the simulator: auto "
                             "(default, env CIQKIT_ON_HOLD) waits through a timed "
                             "pause and gives up on an open-ended one or a Stop; "
                             "wait waits even then (a Stop still ends it); fail "
                             "gives up at once. Giving up exits 75.")

    def common(sp):
        on_hold_opt(sp)
        sp.add_argument("--project", default=None, metavar="DIR",
                        help="Connect IQ project directory (default: cwd)")
        sp.add_argument("--device", default=None,
                        help="simulator device id (default: the first "
                             "manifest.xml product installed in the SDK, "
                             "else venu3)")
        sp.add_argument("--prg", default=None, metavar="PATH",
                        help="already-built .prg, relative to the project dir. "
                             "Omit to run the project's build command "
                             "(see CIQKIT_BUILD_CMD).")
        sp.add_argument("--storage", default=None, metavar="fresh|keep|DIR",
                        help="app storage the cold push starts from: fresh "
                             "(default: empty -- never another run's "
                             "leftovers), keep (inherit), or a fixture dir. "
                             "Journaled either way; see `ciqkit storage`.")
        sp.add_argument("--fit", default=None, metavar="FILE",
                        help="after the verified load, start the simulator's FIT "
                             "playback of this .fit/.gpx file (Simulation > "
                             "Activity Data) and verify it is playing. macOS only.")
        sp.add_argument("--priority", choices=list(jobs.PRIORITIES))
        sp.add_argument("--urgent", action="store_true",
                        help="shorthand for --priority urgent")
        sp.add_argument("--force", action="store_true",
                        help="re-push even if the same project is already "
                             "loaded. Use after rebuilding the same .prg: the "
                             "warm-load shortcut would otherwise re-shoot the "
                             "PREVIOUS build's screen.")
        sp.add_argument("--max", type=float, default=None, metavar="SECONDS",
                        help="hard timeout for this job")

    sp = sub.add_parser("shot", help="capture one screenshot")
    common(sp)
    sp.add_argument("name", help="output file name (without .png)")
    sp.add_argument("--anchor", action="append", metavar="TEXT",
                    help="text that must appear on screen (OCR); repeatable")
    sp.add_argument("--no-crop", action="store_true",
                    help="save the whole simulator window, uncropped")
    _framing_flags(sp)
    sp.add_argument("--out-dir", default=None,
                    help="where to write the PNG (default: a private ciqkit dir)")
    sp.add_argument("--seed", action="append", default=[], metavar="NAME=VALUE",
                    help="patch a constant in source/Constants.mc for this build "
                         "and restore it afterwards; repeatable")
    sp.add_argument("--on-marker", default=None, metavar="TEXT",
                    help="take the shot when the app's console prints TEXT (a "
                         "System.println line) instead of right after the load. "
                         "Always a cold load.")
    sp.add_argument("--marker-timeout", type=float, default=None, metavar="SECONDS",
                    help="how long to wait for the marker (default: 20)")

    sp = sub.add_parser(
        "shot-on",
        help="one load, then a shot each time the app's console prints a marker")
    common(sp)
    sp.add_argument("--marker", action="append", default=[], required=True,
                    metavar="TEXT=NAME",
                    help="shoot NAME.png when the console prints TEXT; repeat "
                         "for several, taken in the order the app prints them")
    sp.add_argument("--marker-timeout", type=float, default=None, metavar="SECONDS",
                    help="how long to wait for each marker (default: 20)")
    sp.add_argument("--no-crop", action="store_true",
                    help="save the whole simulator window, uncropped")
    _framing_flags(sp)
    sp.add_argument("--out-dir", default=None,
                    help="where to write the PNGs (default: a private ciqkit dir)")

    sp = sub.add_parser(
        "shots",
        help="capture the named [[screens]] from ciqkit.toml, one PNG each")
    common(sp)
    sp.add_argument("--all", action="store_true", help="every screen in ciqkit.toml")
    sp.add_argument("--screen", action="append", default=[], metavar="NAME",
                    help="one screen by name; repeatable")
    sp.add_argument("--no-crop", action="store_true",
                    help="save the whole simulator window, uncropped")
    _framing_flags(sp)
    sp.add_argument("--out-dir", default=None,
                    help="where to write <name>.png (default: a private ciqkit dir)")

    sp = sub.add_parser("record", help="record the screen to an animated GIF")
    common(sp)
    sp.add_argument("name")
    sp.add_argument("--duration", type=float, default=8.0, help="seconds (default: 8)")
    sp.add_argument("--interval", type=int, default=200,
                    help="target ms between frames (default: 200; the real rate "
                         "is capture-bound and floors at ~220 ms/frame)")
    sp.add_argument("--playback-ms", type=int, default=DEFAULT_PLAYBACK_MS,
                    help="median frame duration in the written GIF (default: "
                         f"{DEFAULT_PLAYBACK_MS}, ~2 fps). This is a CEILING: "
                         "the track is only ever sped UP to it, so a clip "
                         "captured at the usual ~4.6 fps plays at its real rate "
                         "and only a degraded one gets compressed. Frame-gap "
                         "ratios are preserved. 0 = raw wall-clock timing")
    _framing_flags(sp, what="every frame")
    sp.add_argument("--no-crop", action="store_true",
                    help="raw simulator window frames: no framing, no crop")
    sp.add_argument("--out-dir", default=None)
    sp.add_argument("--no-frames", action="store_true",
                    help="do not keep the raw frame PNGs")
    sp.add_argument("--seed", action="append", default=[], metavar="NAME=VALUE",
                    help="patch a constant in source/Constants.mc for this build "
                         "and restore it afterwards")

    sp = sub.add_parser("nav", help="run nav steps, then verify the target screen")
    common(sp)
    sp.add_argument("--to", required=True, metavar="SCREEN",
                    help="label for the screen you expect to reach")
    sp.add_argument("--steps", default="[]",
                    help='JSON list of gestures, e.g. \'[{"kind":"tap","x":0.5,"y":0.8}]\'')
    sp.add_argument("--anchor", action="append", metavar="TEXT")

    sp = sub.add_parser("test", help="run a Connect IQ unit-test build")
    common(sp)

    sub.add_parser(
        "restore",
        help="put back files a seed left patched when its process was killed")

    sp = sub.add_parser("status", help="show the broker queue")
    sp.add_argument("--json", action="store_true",
                    help="print the broker's status reply as JSON")
    sp = sub.add_parser(
        "peek", help="save the current watch screen without touching the "
                     "simulator (no focus, no input, allowed during a hold); "
                     "never starts a broker or a simulator")
    sp.add_argument("--out", required=True, metavar="PATH", help="PNG to write")
    sp.add_argument("--device", default=None,
                    help="device id for the display crop when no broker is "
                         f"running (default: {proto.DEFAULT_DEVICE})")
    sp.add_argument("--watch", action="store_true",
                    help="the whole watch head as the simulator draws it (bezel "
                         "and buttons) instead of the display alone; falls back "
                         "to the display when the window shows no device art. "
                         "Contains Garmin's device artwork: for a viewer, do not "
                         "commit or redistribute it")
    sp = sub.add_parser(
        "peek-history",
        help="save the watch screens a running broker kept from its jobs' own "
             "captures since a time (memory only, newest 60); never starts a "
             "broker or a simulator: with none running the list is empty")
    sp.add_argument("--since", type=float, required=True, metavar="EPOCH_S",
                    help="only frames captured strictly after this (epoch seconds; "
                         "pass the last frame's captured_at to page on)")
    sp.add_argument("--out-dir", required=True, metavar="DIR",
                    help="existing directory; frames are written as <n>.png")
    sp.add_argument("--crop", choices=list(proto.PEEK_CROPS), default="display",
                    help="display (default) or the whole watch head (Garmin's "
                         "device artwork: for a viewer, do not commit it)")
    sp.add_argument("--max", type=int, default=None, metavar="N",
                    help="at most N frames, the oldest first (1-30, default 30)")
    sp.add_argument("--device", default=None,
                    help="accepted for symmetry with `peek`; the broker's history "
                         "spans every device its jobs ran on")
    sp = sub.add_parser(
        "wait",
        help="re-attach to a running job and wait for its result")
    sp.add_argument("job_id")
    sp.add_argument("--timeout", type=float, default=600.0, metavar="SECONDS")
    on_hold_opt(sp)
    sp = sub.add_parser("bump", help="raise a queued job's priority")
    sp.add_argument("job_id")
    sp.add_argument("--priority", choices=list(jobs.PRIORITIES), default="urgent")
    sp = sub.add_parser("cancel", help="cancel a job")
    sp.add_argument("job_id")
    sp = sub.add_parser(
        "phone", help="set the simulated phone link (Settings > Connection Type "
                      "> BLE); DeviceSettings.phoneConnected follows it")
    sp.add_argument("state", choices=["connected", "disconnected"])
    on_hold_opt(sp)
    sp.add_argument("--priority", choices=list(jobs.PRIORITIES))
    sp.add_argument("--urgent", action="store_true")
    sp = sub.add_parser(
        "language", help="set the simulator language (Settings > Language; "
                         "simulator.ini Language=N is ignored). Re-push the app after")
    sp.add_argument("value", help="menu item name or CIQ code, e.g. deu, spa, eng")
    on_hold_opt(sp)
    sp.add_argument("--priority", choices=list(jobs.PRIORITIES))
    sp.add_argument("--urgent", action="store_true")
    sp = sub.add_parser(
        "close-aux", help="close the simulator's auxiliary windows (the "
                          "openWebPage web view, panels) and stray alerts")
    on_hold_opt(sp)
    sp.add_argument("--priority", choices=list(jobs.PRIORITIES))
    sp.add_argument("--urgent", action="store_true")
    sp = sub.add_parser(
        "quit", help="close the simulator app. Refused (exit 75) while jobs or "
                     "a script's `sim` lease are using it; allowed during a "
                     "hold, whose queue it keeps. Never starts a broker or a "
                     "simulator")
    sp.add_argument("--force", action="store_true",
                    help="close it anyway: cancel every live job (code sim_quit), "
                         "or ignore the lease holder")
    sub.add_parser("shutdown", help="stop the broker daemon")
    sub.add_parser("ping", help="check whether the broker is alive")
    return p


def _refuse_seed_without_build(args):
    """Exit before any work when --seed and --prg are combined (see jobs)."""
    try:
        jobs.refuse_seed_with_prg(getattr(args, "seed", None), getattr(args, "prg", None),
                                  seed_name="--seed", prg_name="--prg")
    except jobs.JobError as exc:
        raise SystemExit(f"error: {exc}") from exc


def _parse_kv(pairs, what):
    out = {}
    for kv in pairs:
        k, sep, v = kv.partition("=")
        if not sep or not k.strip():
            raise SystemExit(f"error: {what} must be NAME=VALUE, got {kv!r}")
        out[k.strip()] = v.strip()
    return out


# Commands that only look at, or wind down, an existing broker. Starting a
# daemon to answer them is worse than useless: `ping` could then never report
# "not running", and `status` would boot a broker that then idles for ten
# minutes just to tell you there was nothing to see.
_READ_ONLY = {"status", "ping", "wait", "bump", "cancel", "shutdown"}


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.cmd == "peek":
        return _peek_cmd(Client(autospawn=False), args)
    if args.cmd == "peek-history":
        return _peek_history_cmd(Client(autospawn=False), args)
    if args.cmd == "quit":
        return _quit_cmd(Client(autospawn=False), args)
    c = Client(autospawn=args.cmd not in _READ_ONLY)

    if args.cmd in _READ_ONLY:
        try:
            return _read_only(c, args)
        except BrokerNotRunning:
            return _not_running(args.cmd, json_out=getattr(args, "json", False))
        except BrokerError as e:
            return _refused(e, indent=2 if args.cmd == "wait" else None)
    if args.cmd == "restore":
        return _restore()

    if args.cmd in ("phone", "language", "close-aux"):
        try:
            return _sim_op(c, args)
        except BrokerError as e:
            return _refused(e)

    proj = _project_dir(args)
    name = _project_name(proj)
    from ..config import ConfigError, load_config
    try:
        cfg = load_config(proj)
        from ..build import resolve_device
        args.device = resolve_device(proj, args.device)
    except ConfigError as exc:
        raise SystemExit(f"error: {exc}") from exc
    _refuse_seed_without_build(args)
    try:
        if args.cmd == "shots":
            return _shots(c, args, proj, name, cfg)
        return _run_job_command(c, args, proj, name)
    except jobs.JobError as exc:     # a builder or make_job refused the job locally
        raise SystemExit(f"error: {exc}") from exc
    except BrokerError as e:          # the broker refused it, or lost it before the WAIT
        return _refused(e)


def _refused(e: BrokerError, indent: int | None = 2) -> int:
    """The broker answered with an error (``no such job``, an invalid job...).
    stdout carries its reply as JSON, as for every other answer; exit 1."""
    print(json.dumps(e.reply, indent=indent))
    return 1


def _sim_op(c: Client, args) -> int:
    """`sim phone` / `sim close-aux`: simulator-level ops, no app involved."""
    if args.cmd == "phone":
        steps = [{"kind": "phone", "state": args.state}]
    elif args.cmd == "language":
        steps = [{"kind": "language", "value": args.value}]
    else:
        steps = [{"kind": "close_aux"}]
    args.device = getattr(args, "device", None) or proto.DEFAULT_DEVICE
    job = _mkjob(args, "(simulator)", jobs.op_chunks(steps), args.cmd)
    r = _submit_wait(c, args, job)
    print(json.dumps(r, indent=2))
    return _hold_exit(r, jobs.verdict(r, jobs.OP).exit_code)


def _hold_exit(r: dict, code: int) -> int:
    """75 when the user's hold or Stop ended the command, else ``code``."""
    if proto.error_code(r) in (proto.E_HELD, proto.E_USER_STOPPED):
        return EX_TEMPFAIL
    return code


def _on_hold_note(on_hold: str):
    """The ``on_held`` callback of the CLI: one stderr line per held reply."""
    def note(r: dict):
        tail = ("waiting, Ctrl+C to give up" if hold_will_wait(on_hold, r)
                else "not waiting")
        print(f"{r.get('error')} — {tail}", file=sys.stderr, flush=True)
    return note


def _cancel_orphan(c: Client, job, why: str) -> None:
    """Cancel the job this CLI submitted and is giving up on, best-effort.

    Without it the job stays queued in the broker, runs unattended at the
    resume, and the retry loop a caller wraps around exit 75 (simulate.sh,
    local-test.sh) submits a second identical one beside it. Only for a job
    this process submitted: `sim wait <id>` re-attaches to someone else's.
    """
    try:
        c.cancel(job.id)
    except BaseException:  # noqa: BLE001
        # Gone already (finished, cancelled by a Stop) or the broker is: nothing
        # left to cancel, and the original outcome is what the caller needs.
        return
    print(f"job {job.id} cancelled ({why}); nothing is left queued, so the "
          f"command can simply be re-run", file=sys.stderr, flush=True)


@contextlib.contextmanager
def _terminate_as_exit():
    """SIGTERM/SIGHUP end the wait as an exception, so the orphan cancel runs.

    Python's default for both is to end the process without unwinding, which
    skips every ``except``: `timeout 600 ciqkit sim shot` or an agent harness
    killing its Bash call during a long hold would leave the job queued to run
    unattended after the resume. The previous handlers are put back afterwards.
    Main thread only (signal.signal raises elsewhere); SIGHUP is POSIX-only.
    """
    def _raise(signum, _frame):
        raise SystemExit(128 + signum)

    saved = []
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            saved.append((sig, signal.signal(sig, _raise)))
        except (ValueError, OSError):
            pass    # not the main thread: nothing to install, nothing to restore
    try:
        yield
    finally:
        for sig, old in saved:
            try:
                signal.signal(sig, old)
            except (ValueError, OSError):
                pass


def _submit_wait(c: Client, args, job, timeout_s=None) -> dict:
    on_hold = resolve_on_hold(getattr(args, "on_hold", None))
    # The handlers stay up through the cancel too: a second TERM while the
    # first is being cleaned up must not skip it.
    with _terminate_as_exit():
        try:
            r = c.submit_wait(job, timeout_s=timeout_s, on_hold=on_hold,
                              on_held=_on_hold_note(on_hold))
        except BaseException:
            # Ctrl+C ("waiting, Ctrl+C to give up"), a kill by signal, or a
            # wait that blew up: the job would otherwise keep its place in
            # the queue.
            _cancel_orphan(c, job, "interrupted")
            raise
        if proto.error_code(r) == proto.E_HELD:
            # A user_stopped answer needs no cancel: the Stop already cancelled it.
            _cancel_orphan(c, job, "held")
    return r


def _exit(r: dict, command: str, *, explain: bool = False) -> int:
    """Exit code from :func:`jobs.verdict`. A failed or timed-out WAIT gets the
    still-running hint; ``explain`` puts the step's own reason on stderr when
    the job ran but did not do what was asked (nav, test)."""
    v = jobs.verdict(r, command)
    if not r.get("ok"):
        _hint_if_still_running(r)
    elif v.exit_code and explain:
        print(f"error: {v.reason}", file=sys.stderr)
    return _hold_exit(r, v.exit_code)


def _run_job_command(c: Client, args, proj, name) -> int:
    if args.cmd == "shot":
        job = _mkjob_screen(args, proj, name, args.name, anchor=args.anchor,
                            seed=_parse_kv(args.seed, "--seed") if args.seed else {},
                            out_dir=args.out_dir)
        r = _submit_wait(c, args, job, args.max)
        print(json.dumps(r, indent=2))
        return _exit(r, jobs.SHOT)

    if args.cmd == "shot-on":
        shots = []
        for spec in args.marker:
            text, sep, nm = spec.rpartition("=")
            if not sep or not text or not nm:
                raise SystemExit(f"error: --marker must be TEXT=NAME, got {spec!r}")
            shots.append({"marker": text, "name": nm})
        chunks = jobs.marker_shot_chunks(
            project=proj, device=args.device, shots=shots, prg=args.prg,
            storage=getattr(args, "storage", None), out_dir=args.out_dir,
            crop=not args.no_crop, frame=_frame(args),
            fit=args.fit, timeout_s=args.marker_timeout)
        job = _mkjob(args, name, chunks, f"shot-on {len(shots)}")
        r = _submit_wait(c, args, job, args.max)
        print(json.dumps(r, indent=2))
        return _exit(r, jobs.SHOT)

    if args.cmd == "record":
        chunks = jobs.record_chunks(
            project=proj, device=args.device, name=args.name,
            duration_s=args.duration, interval_ms=args.interval,
            playback_ms=args.playback_ms, prg=args.prg,
            seed=_parse_kv(args.seed, "--seed") if args.seed else None,
            storage=getattr(args, "storage", None), out_dir=args.out_dir,
            crop=not args.no_crop, frame=_frame(args),
            keep_frames=not args.no_frames, force=getattr(args, "force", False),
            fit=args.fit)
        job = _mkjob(args, name, chunks, f"record {args.name}")
        r = _submit_wait(c, args, job, args.max)
        print(json.dumps(r, indent=2))
        return _exit(r, jobs.RECORD)

    if args.cmd == "nav":
        try:
            steps = json.loads(args.steps)
        except ValueError as exc:
            raise SystemExit(f"error: --steps is not valid JSON: {exc}") from exc
        if not isinstance(steps, list):
            raise SystemExit("error: --steps must be a JSON list of gesture objects")
        chunks = jobs.nav_chunks(
            project=proj, device=args.device, to=args.to, steps=steps,
            prg=args.prg, anchor=args.anchor, force=getattr(args, "force", False),
            storage=getattr(args, "storage", None), fit=args.fit)
        job = _mkjob(args, name, chunks, f"nav {args.to}")
        r = _submit_wait(c, args, job, args.max)
        print(json.dumps(r, indent=2))
        return _exit(r, jobs.NAV, explain=True)

    if args.cmd == "test":
        job = _mkjob(args, name,
                     jobs.test_chunks(project=proj, device=args.device, prg=args.prg,
                                      max_s=args.max),
                     f"test {name}", default_prio=Priority.BATCH)
        r = _submit_wait(c, args, job, args.max)
        print(json.dumps(r, indent=2))
        return _exit(r, jobs.TEST, explain=True)

    return 2


def _read_only(c: Client, args) -> int:
    """Commands that talk to an already-running broker. A missing daemon
    propagates as BrokerNotRunning and is reported by _not_running; every other
    socket failure is a real error and must not be disguised as one."""
    if args.cmd == "status":
        st = c.status()
        if getattr(args, "json", False):
            print(json.dumps(st))
        else:
            _print_status(st)
        return 0
    if args.cmd == "ping":
        print(json.dumps(c.ping()))
        return 0
    if args.cmd == "wait":
        on_hold = resolve_on_hold(getattr(args, "on_hold", None))
        r = c.wait_policy(args.job_id, args.timeout, on_hold=on_hold,
                          on_held=_on_hold_note(on_hold))
        print(json.dumps(r, indent=2))
        return _exit(r, jobs.SHOT)
    if args.cmd in ("bump", "cancel"):
        # Exit on what the broker actually said. `no such job` -- which
        # retention reaping now makes routine for anything older than 15
        # minutes -- must not exit 0 while the JSON on stdout says it failed:
        # it raises BrokerError, which main() prints and exits 1 on.
        r = (c.bump(args.job_id, jobs.PRIORITIES[args.priority]) if args.cmd == "bump"
             else c.cancel(args.job_id))
        print(json.dumps(r))
        return 0 if r.get("ok") else 1
    if args.cmd == "shutdown":
        r = c.shutdown()
        # Return once it has actually gone, not when it has agreed to: the
        # next command would otherwise reach the old broker mid-exit.
        deadline = time.time() + 15.0
        while r.get("ok") and time.time() < deadline:
            try:
                c.ping()
            except (BrokerNotRunning, OSError):
                break
            except BrokerError:
                pass                    # still there (e.g. out of slots): keep waiting
            time.sleep(0.2)
        print(json.dumps(r))
        return 0
    raise AssertionError(f"not a read-only command: {args.cmd}")


_NOT_RUNNING = ("no broker is running "
                "(it starts on demand when you submit a shot, record or test)")


def _not_running(cmd: str, json_out: bool = False) -> int:
    """No broker is listening. Whether that is an answer or an error depends on
    what was asked: `status` and `shutdown` got what they wanted, the rest did
    not. The JSON-speaking commands keep stdout machine-readable and put the
    sentence on stderr."""
    if cmd == "status":
        if json_out:
            print(json.dumps({"ok": True, "running": False, "jobs": []}))
        else:
            print(_NOT_RUNNING)
        return 0
    if cmd in ("shutdown", "ping"):
        print(json.dumps({"ok": cmd == "shutdown", "running": False}))
        print(_NOT_RUNNING, file=sys.stderr)
        return 0 if cmd == "shutdown" else 1
    verb = {"wait": "wait for", "cancel": "cancel", "bump": "bump"}[cmd]
    print(f"error: {_NOT_RUNNING}, so there is no job to {verb}.",
          file=sys.stderr)
    return 1


def _peek_cmd(c: Client, args) -> int:
    """`sim peek --out PATH`: write the watch screen, print the reply minus the
    image bytes. Exit 0 when a frame was written, 1 when none was available.

    A viewer refreshing every 2 s must not boot a broker just to look. With
    no broker running nothing drives the simulator through ciqkit, so the
    passive grab runs here, in-process (``source: "direct"``) -- read-only, so
    a user hold does not stop it. Only when macOS refuses this process the
    screen and ciqkit.app holds that grant is a broker started
    (:func:`_peek_through_app`).
    """
    crop = "watch" if args.watch else "display"
    try:
        r = c.peek(crop)
    except BrokerNotRunning:
        r = _peek_direct(args.device, crop)
        if r.get("screen_recording") is False:
            r = _peek_through_app(c.sock_path, crop) or r
    png_b64 = r.pop("png_b64", None)
    if r.get("ok"):
        # A broker from before `crop` ignores the ask and draws the display.
        r.setdefault("crop", "display")
    if not (r.get("ok") and png_b64):
        _note_crash(r)
        print(json.dumps(r))
        return 1
    import base64
    _write_atomic(args.out, base64.b64decode(png_b64))
    r["path"] = os.path.abspath(args.out)
    print(json.dumps(r))
    return 0


def _peek_history_cmd(c: Client, args) -> int:
    """`sim peek-history --since T --out-dir DIR`: write each kept job frame as
    ``DIR/<n>.png`` and print one JSON line ``{ok, frames: [{file, captured_at,
    job, label, app, device_name, crop}]}``. Exit 0, also with no frames; 2 for a bad argument;
    1 when the broker answered an error.

    Never starts a broker (not even through ciqkit.app, unlike `peek`) and
    never touches the simulator: no broker running means nothing was kept,
    so the list is empty."""
    out_dir = args.out_dir
    if not os.path.isdir(out_dir):
        print(json.dumps({"ok": False, "error": f"--out-dir is not an existing "
                                                f"directory: {out_dir}"}))
        return 2
    if args.max is not None and not 1 <= args.max <= 30:
        print(json.dumps({"ok": False, "error": "--max must be 1..30"}))
        return 2
    try:
        r = c.peek_history(args.since, args.crop, args.max)
    except BrokerNotRunning:
        r = {"ok": True, "frames": []}
    if not r.get("ok"):
        r.pop("frames", None)
        print(json.dumps(r))
        return 1
    import base64
    frames = []
    for n, f in enumerate(r.get("frames") or []):
        path = os.path.abspath(os.path.join(out_dir, f"{n}.png"))
        _write_atomic(path, base64.b64decode(f["png_b64"]))
        frames.append({"file": path, "captured_at": f.get("captured_at"),
                       "job": f.get("job", ""), "label": f.get("label", ""),
                       # "" / None from a broker from before they were kept
                       "app": f.get("app", ""), "device_name": f.get("device_name"),
                       "crop": f.get("crop", args.crop)})
    print(json.dumps({"ok": True, "frames": frames}))
    return 0


def _peek_through_app(sock_path: str, crop: str) -> dict | None:
    """macOS refused this process the screen, and ciqkit.app -- which holds
    Screen Recording under its own name (see ciqkit.macapp) -- is installed:
    start the broker through it and look from there. The one case a peek
    starts a broker, since nothing else could answer it. Peeks still do not
    count as activity, so it leaves after its usual idle time; a viewer never
    keeps it up. None when the app is not what would start it (a broker
    started without it is refused the same way) or it did not come up."""
    from .. import macapp
    if os.environ.get("CIQKIT_PYTHON") or not macapp.installed_for_me():
        return None
    try:
        r = Client(sock_path, autospawn=True).peek(crop)
    except Exception:
        return None
    r["broker_started"] = True
    return r


def _note_crash(r: dict) -> None:
    """A peek's "the simulator is not running" gains ``crashed_at`` (epoch s)
    and ``crash_report`` when macOS filed a simulator crash report in the last
    15 minutes: a viewer can then say it crashed, not that nobody started it.
    Read here, in the CLI, so an old broker's reply gets it too. Minimised or
    on another Space is a running simulator: no crash is named for that."""
    if r.get("code") != proto.E_NO_SIMULATOR or "not running" not in str(r.get("reason", "")):
        return
    from .simport import recent_crash_at
    hit = recent_crash_at()
    if hit:
        r["crash_report"], r["crashed_at"] = hit


def _quit_cmd(c: Client, args) -> int:
    """`sim quit [--force]`: close the simulator app. JSON on stdout, one human
    line on stderr. Exit 0 when it is closed or none was running, 75 when jobs
    or a lease holder refused it, 1 when closing failed.

    Never autospawns, and never launches anything: with a broker running the
    broker closes it at a chunk boundary (its scheduler is the one actor on the
    simulator); with none, nothing in ciqkit drives it, so it is closed here.
    """
    try:
        r = {**c.quit(force=args.force), "via": "broker"}
    except BrokerNotRunning:
        r = _quit_direct(args.force)
    except BrokerError as e:
        r = {**e.reply, "via": "broker"}
        if e.code == proto.E_SHUTTING_DOWN and c.wait_gone(30.0):
            r = _quit_direct(args.force)        # it went: nothing drives it now
        elif e.code == proto.E_BAD_REQUEST and "unknown op" in e.message:
            r = {**r, "error": f"{r.get('error')} (the running broker predates "
                                f"`sim quit`: `ciqkit sim shutdown`, then retry)"}
    print(json.dumps(r))
    print(_quit_line(r), file=sys.stderr)
    code = proto.error_code(r)
    if code is None:
        return 0
    return EX_TEMPFAIL if code == proto.E_IN_USE else 1


def _quit_line(r: dict) -> str:
    if proto.error_code(r) is not None:
        return f"not closed: {r.get('error')}"
    line = ("simulator closed" if r.get("was_running")
            else "no simulator was running; nothing to close")
    if r.get("cancelled"):
        line += f"; cancelled {len(r['cancelled'])} job(s)"
    if r.get("hold"):
        line += f"; still held: {_describe_hold(r['hold'])}"
    return line


def _quit_direct(force: bool) -> dict:
    """The no-broker QUIT: closed in this process, by the process table (no
    window lookup, so no Accessibility grant is needed here).

    Under the machine-wide `sim` lease, taken without waiting: a script holding
    it is using the simulator (refused, unless ``force``), and while we hold it
    a broker that starts meanwhile cannot begin a job on the simulator being
    closed. Under a user hold the lease refuses everyone; closing goes ahead
    without it, since it is the person's own act, not automation driving.
    """
    from .. import hold as holdlib
    from .. import leases
    try:
        h = holdlib.current()
    except Exception:
        h = None
    hd = h.to_dict() if h is not None else None

    def close() -> dict:
        try:
            from ..capture import simctl
            r = simctl.quit_simulator("closing (ciqkit sim quit)")
        except ImportError as exc:
            return proto.error_reply(proto.E_INTERNAL, f"quit needs the sim extra "
                                     f"(pip install \"ciqkit[sim]\"): {exc}", hold=hd,
                                     via="direct")
        except Exception as exc:
            return proto.error_reply(proto.E_INTERNAL, f"closing the simulator failed: "
                                     f"{exc}", hold=hd, via="direct")
        out = {"ok": True, **r, "cancelled": [], "hold": hd, "via": "direct"}
        if r["still_running"]:
            out = proto.error_reply(proto.E_INTERNAL, "the simulator is still running "
                                    "after the kill", **{**out, "ok": False})
        return out

    try:
        with leases.lease("sim", timeout=0, meta={"who": "ciqkit sim quit"},
                          log=lambda _msg: None):
            return close()
    except leases.LeaseHeld:
        return close()
    except leases.LeaseTimeout:
        holder = next((x for x in leases.status() if x.get("resource") == "sim"), None)
        if force:
            return close()
        who = (holder or {}).get("who") or "another process"
        pid = (holder or {}).get("pid")
        return proto.error_reply(
            proto.E_IN_USE, f"the `sim` lease is held by {who}"
            + (f" (pid {pid})" if pid else "")
            + "; nothing was closed (--force closes it anyway)",
            lease=holder, hold=hd, via="direct")


def _write_atomic(path: str, data: bytes) -> None:
    """A viewer polling ``path`` never reads a half-written PNG."""
    # mkstemp, not "<path>.<pid>.tmp": that name can be guessed, and open()
    # follows a symlink someone left there, writing the PNG wherever it points
    # (the output folder may be a shared one such as /tmp).
    import tempfile
    d, base = os.path.split(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=f".{base}.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if not IS_WIN:
            # mkstemp makes it 0600; a screenshot is as readable as any file
            # this command writes (the viewer may be another user's browser).
            um = os.umask(0)
            os.umask(um)
            os.chmod(tmp, 0o666 & ~um)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _peek_direct(device: str | None, crop: str = "display") -> dict:
    """The no-broker PEEK: one passive grab in this process."""
    from .. import hold as holdlib
    try:
        h = holdlib.current()
    except Exception:
        h = None
    hd = h.to_dict() if h is not None else None
    try:
        from .session import SimSession
        s = SimSession()
        # Only the crop reads this: the device whose art to measure.
        s.current = (None, device or proto.DEFAULT_DEVICE)
        img, reason = s.peek_raw()
        device_name = None
        if img is not None:
            device_name = (getattr(img, "info", None) or {}).get("ciq_device_name")
            img, used = s.peek_view(img, crop)
    except ImportError as exc:
        return proto.error_reply(proto.E_INTERNAL, f"peek needs the sim extra "
                                 f"(pip install \"ciqkit[sim]\"): {exc}", hold=hd)
    except Exception as exc:     # e.g. no Screen Recording grant on macOS
        r = proto.error_reply(proto.E_INTERNAL, f"peek failed: {exc}", hold=hd)
        from ..capture import screenshot_utils as su
        if isinstance(exc, su.ScreenRecordingDenied):
            r["screen_recording"] = False
        return r
    if img is None:
        return proto.error_reply(proto.E_NO_SIMULATOR,
                                 f"no simulator window to look at: {reason}",
                                 reason=reason, hold=hd)
    import base64
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return {"ok": True, "png_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
            "crop": used, "captured_at": time.time(),
            "age_s": 0.0, "stale": False, "source": "direct",
            "device_name": device_name, "running_job": None, "hold": hd}


def _restore() -> int:
    """Put back files a seed left patched when its process died uncatchably.

    Purely local: it reads ciqkit's own journal, so it works even when no
    broker is running. A journal whose owner is still alive belongs to a live
    job, which will restore from memory when it ends — we refuse rather than
    yank the tree out from under it.
    """
    j = seedjournal.pending()
    if not j:
        print("nothing to restore — no seed is pending")
        return 0
    if seedjournal.owner_alive():
        print(f"a seed is active and its owner (pid {j['pid']}) is still "
              f"running; it will restore when that job ends. Use "
              f"`ciqkit sim status` and `ciqkit sim cancel <id>` if it is stuck.",
              file=sys.stderr)
        return 1
    for p in seedjournal.recover():
        print(f"restored {p}")
    stale = seedjournal.stale()
    if not stale:
        return 0
    print("\nNOT restored — these files changed after ciqkit patched them, so "
          "writing the backup back would discard that change:", file=sys.stderr)
    for e in stale:
        print(f"  {e['path']}\n    original bytes kept at: {e['backup']}",
              file=sys.stderr)
    print("  Diff the two and copy across whatever you still want.", file=sys.stderr)
    return 1


def _hint_if_still_running(r: dict):
    """A wait timeout is not a cancellation: the job keeps running and will
    still write its output. Say so, and say how to collect it -- otherwise the
    printed job id is a dead end. Goes to stderr; stdout carries the JSON."""
    if proto.error_code(r) != proto.E_WAIT_TIMEOUT:
        return
    job = r.get("job") or {}
    print(f"\nnote: job {job.get('id')} is still {job.get('state')} — it keeps "
          f"running and will still produce its output.\n"
          f"  re-attach with: ciqkit sim wait {job.get('id')}", file=sys.stderr)


def _mkjob_screen(args, proj, app, name, *, anchor=None, seed=None, steps=None,
                  storage=None, out_dir=None, force=None):
    chunks = jobs.screen_chunks(
        project=proj, device=args.device, name=name, prg=args.prg, anchor=anchor,
        seed=seed, steps=steps, storage=storage or getattr(args, "storage", None),
        out_dir=out_dir, crop=not args.no_crop, frame=_frame(args),
        force=force if force is not None else getattr(args, "force", False),
        fit=getattr(args, "fit", None), marker=getattr(args, "on_marker", None),
        marker_timeout_s=getattr(args, "marker_timeout", None))
    return _mkjob(args, app, chunks, f"shot {name}")


def _shots(c: Client, args, proj, app, cfg) -> int:
    """``sim shots``: one broker job per named screen, strictly in order.

    Each screen is its own job so the broker can still preempt between them,
    and every one is force-loaded: a warm app would otherwise carry the
    previous screen's navigation, seed or storage into the next.
    """
    if bool(args.all) == bool(args.screen):
        raise SystemExit("error: pass exactly one of --all or --screen NAME")
    if not cfg.screens:
        raise SystemExit(f"error: no [[screens]] defined in "
                         f"{cfg.path or os.path.join(proj, 'ciqkit.toml')}")
    if args.all:
        picked = list(cfg.screens)
    else:
        picked = []
        for n in args.screen:
            sc = cfg.screen(n)
            if sc is None:
                raise SystemExit(f"error: no screen {n!r} in {cfg.path}; defined: "
                                 f"{', '.join(s.name for s in cfg.screens)}")
            if sc not in picked:
                picked.append(sc)
    if args.prg and any(sc.seed for sc in picked):
        jobs.refuse_seed_with_prg(True, args.prg, seed_name="--seed", prg_name="--prg")
    summary, failed, ended = [], False, None
    for i, sc in enumerate(picked):
        # --storage on the command line outranks the screen's own; a fixture
        # dir in the toml is relative to the project, not to the shell's cwd.
        st = args.storage or sc.storage
        if st and not args.storage and st not in ("fresh", "keep"):
            st = _abs(proj, os.path.expanduser(st))
        job = _mkjob_screen(args, proj, app, sc.name, anchor=sc.anchor or None,
                            seed=sc.seed, steps=sc.steps, storage=st,
                            out_dir=args.out_dir, force=True)
        try:
            r = _submit_wait(c, args, job, args.max)
        except (RuntimeError, OSError) as exc:
            r = {"ok": False, "error": str(exc)}
        row = screen_summary(sc.name, r)
        failed = failed or not row["ok"]
        summary.append(row)
        print(json.dumps(row), flush=True)
        if not r.get("ok"):
            _hint_if_still_running(r)
        if proto.error_code(r) in (proto.E_HELD, proto.E_USER_STOPPED):
            # The hold ended the run: submitting the rest would only be refused
            # or queue behind it. Say which screens never ran.
            ended = r
            skipped = [s.name for s in picked[i + 1:]]
            if skipped:
                print(json.dumps({"not_run": skipped, "code": proto.error_code(r)}),
                      flush=True)
                print(f"not run: {', '.join(skipped)}", file=sys.stderr)
            break
    if ended is not None:
        return EX_TEMPFAIL
    return 1 if failed else 0


def screen_summary(name: str, r: dict) -> dict:
    """Per-screen row from a finished shot job (shared with the MCP tool); the
    verdict itself is :func:`jobs.verdict`'s SCREEN rule."""
    job = r.get("job") or {}
    v = jobs.verdict(r, jobs.SCREEN)
    row = {"screen": name, "ok": v.ok, "path": None, "job_id": job.get("id")}
    for step in job.get("results", []):
        if step.get("kind") == ChunkKind.SHOT:
            res = step.get("result") or {}
            row["path"] = res.get("path")
            row["anchor"] = res.get("anchor")
    if not v.ok:
        row["error"] = v.reason
        code = proto.error_code(r)
        if code in (proto.E_HELD, proto.E_USER_STOPPED):
            row["code"] = code
            if r.get("hold"):
                row["hold"] = r["hold"]
    return row


def _mkjob(args, app, chunks, label, default_prio=None):
    prio = _prio(args) if (args.urgent or args.priority) else (default_prio or Priority.NORMAL)
    return jobs.make_job(app=app, device=args.device, chunks=chunks, priority=prio,
                         owner=os.environ.get("CIQKIT_SESSION_LABEL", ""), label=label)


def _describe_hold(h: dict) -> str:
    """One line for the hold dict STATUS carries."""
    try:
        from ..hold import Hold, describe
        return describe(Hold(**{k: h[k] for k in
                                ("until", "mode", "reason", "who", "since") if k in h}))
    except (TypeError, ValueError, ImportError):
        return json.dumps(h)


def _print_lanes(st):
    """The lanes (what runs in parallel, where) and totals since broker start."""
    for ln in st.get("lanes") or []:
        pr = ln.get("progress")
        bits = [ln.get("state") or "-"]
        if ln.get("queued"):
            bits.append(f"{ln['queued']} waiting")
        if ln.get("project"):
            bits.append(ln["project"] + (f"/{ln['device']}" if ln.get("device") else ""))
        if pr:
            bits.append(f"{pr['done']}/{pr['total']} chunks")
        if ln.get("running_s") is not None:
            bits.append(f"{ln['running_s']}s")
        if ln.get("job_id"):
            bits.append(f"job {ln['job_id']}")
        print(f"  lane {ln['kind']:9} {str(ln.get('where')):8} " + "  ".join(bits))
    t = st.get("totals")
    if t:
        print(f"  totals: {t.get('jobs_done', 0)} done, {t.get('jobs_failed', 0)} failed, "
              f"{t.get('jobs_cancelled', 0)} cancelled; {t.get('chunks_done', 0)} chunks; "
              f"sim busy {t.get('sim_busy_s', 0)}s; builds off-lane "
              f"{t.get('build_s_off_lane', 0)}s, {t.get('overlap_s', 0)}s of it "
              f"overlapped the simulator")


def _print_status(st):
    if not st.get("ok"):
        print(json.dumps(st))
        return
    print(f"loaded: {st.get('loaded')}   current job: {st.get('current')}")
    if st.get("hold"):
        print(f"hold: {_describe_hold(st['hold'])}")
    _print_lanes(st)
    rows = sorted(st.get("jobs", []), key=lambda j: (j["state"] != "running", j["eff"]))
    if not rows:
        print("  (no jobs)")
        return
    print(f"  {'ID':12} {'STATE':9} {'PRIO':5} {'EFF':6} {'CHUNK':7} {'ETA':6} "
          f"{'PID':7} LABEL")
    for j in rows:
        # PID: the process that submitted it ("-" where the transport cannot tell).
        print(f"  {j['id']:12} {j['state']:9} {j['priority']:<5} {j['eff']:<6} "
              f"{str(j['chunk'])+'/'+str(j['chunks']):7} {str(j['eta_s'])+'s':6} "
              f"{str(j.get('client_pid') or '-'):7} {j['label']}")


if __name__ == "__main__":
    sys.exit(main())
