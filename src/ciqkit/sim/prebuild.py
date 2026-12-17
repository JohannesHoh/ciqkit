"""Builds off the simulator's lane: the pool, and each job's private copy.

A build is monkeyc (or the project's build script) in a subprocess -- no
window, no gesture, no capture -- so it does not need the simulator, and
running it on the scheduler thread kept the one simulator idle for the whole
compile. The broker (``Broker._prebuild_*``) starts a job's build here when it
is admitted and only decides *when* it may run; this module holds what needs
no broker state: the pool threads, where the private copies live, and copying
a build out of the project's shared ``bin/``.

Why a private copy at all: every build of a tree writes the SAME output path
(``bin/NAME.prg``) whatever the device, seed or job, so a path into ``bin/``
names whatever was built there last. Copied out under the per-tree lock, a
job's build stays its own until the job is gone -- which is what lets a rewind
re-push it instead of building again.

Nothing here touches the SimSession; nothing here writes to stdout.
"""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field

from .. import paths
from .._compat import TreeHandle, pid_alive
from .envcfg import env_int

log = logging.getLogger("ciqkit.sim.broker")

# Builds that may run beside the lane at once. 0 turns prebuilding off: every
# build runs in the lane, as before.
# Negative clamps to 0 (build in the lane), as it always did.
WORKERS = max(0, env_int("CIQSIM_BUILD_WORKERS", 2, minimum=-(2**31)))

# What a push reads beside the .prg. monkeydo pushes ``NAME-settings.json``
# from next to the .prg when it is there (the app's settings defaults); the
# debug XML is what turns a crash's PC into a source line. Copied when present
# so the private copy behaves like the build in bin/.
SIBLING_SUFFIXES = ("-settings.json", ".prg.debug.xml", "-fit_contributions.json")

# State of one job's prebuild. WANT: waiting for a pool worker to choose it (the
# broker picks by job priority among those whose tree may be built now, see
# Broker._pick_prebuild); RUNNING: chosen -- it holds the tree lock and builds;
# then OK or FAILED.
WANT, RUNNING, OK, FAILED = "want", "running", "ok", "failed"
DONE = (OK, FAILED)


@dataclass
class Prebuild:
    job_id: str
    load_ix: int            # the LOAD chunk this build is for
    app_dir: str
    tree: str               # broker._realdir(app_dir): the per-tree lock's key
    device: str
    timeout_s: float
    state: str = WANT
    prg: str | None = None  # the private copy, once OK
    origin: str | None = None  # what it was copied from: the build in the checkout
    origin_git: dict | None = None  # the checkout's sha/dirty when it was built
    dir: str | None = None  # its directory (removed with the job)
    error: BaseException | None = None
    secs: float = 0.0       # how long the build + copy took
    discarded: bool = False  # the job is gone; drop the copy, build nothing
    retry_after: float = 0.0  # time.monotonic(): not before this (tree lock was held)
    # Kills the build's process tree from another thread: a stopping broker
    # does, rather than leave monkeyc (its own session) building after exit.
    handle: TreeHandle = field(default_factory=TreeHandle)
    reported: bool = False  # its secs went into a chunk's prebuild_s already
    started_wall: float | None = None  # epoch: when the build really began (STATUS)


def root() -> str:
    """Private parent of every per-job copy (0700 / protected ACL: paths.py)."""
    return paths.state_dir("prebuild")


def sweep_stale(parent: str) -> None:
    """Remove copies left by a broker that died without cleaning up.

    Each copy's directory starts with the pid of the broker that made it, so
    one broker never removes a live one's (two can share a runtime dir under
    different CIQSIM_SOCK paths)."""
    try:
        names = os.listdir(parent)
    except OSError:
        return
    for name in names:
        pid = name.split("-", 1)[0]
        if pid.isdigit() and int(pid) != os.getpid() and not pid_alive(int(pid)):
            shutil.rmtree(os.path.join(parent, name), ignore_errors=True)


def private_copy(prg: str, parent: str) -> tuple[str, str]:
    """Copy ``prg`` and its siblings into a fresh private directory.

    Returns ``(dir, copied prg)``. The basename is kept: monkeydo names the
    app's simulator storage after it (storage.storage_name), so a renamed copy
    would start from someone else's storage."""
    d = tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=parent)
    try:
        dst = os.path.join(d, os.path.basename(prg))
        shutil.copy2(prg, dst)
        stem = prg[:-4] if prg.lower().endswith(".prg") else prg
        for suffix in SIBLING_SUFFIXES:
            src = stem + suffix
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(d, os.path.basename(src)))
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return d, dst


def remove(d: str | None) -> None:
    if d:
        shutil.rmtree(d, ignore_errors=True)


class Pool:
    """``WORKERS`` daemon threads that ask the broker what to build next.

    The pool holds no queue of its own: a FIFO queue ignored job priority (an
    urgent job's build sat behind every earlier batch build of its tree) and
    handed a worker a build whose tree lock it then spun on. Instead a worker
    calls ``pick`` -- which chooses by priority among builds whose tree is free
    and marks the one it returns RUNNING -- and ``work`` on what it got. ``kick``
    says something that may change the choice happened (a job arrived or ended,
    a tree came free).

    Not concurrent.futures: its threads are joined at interpreter exit, so a
    build in flight would hold a stopping broker up for as long as monkeyc
    takes. These are daemons, and ``stop`` joins them for a bounded time; a
    build still running then is bounded by its own timeout
    (_compat.run_killing_tree kills its process tree)."""

    # A worker also re-picks this often without a kick: priorities age and
    # retry_after expires with no event to announce them.
    POLL_S = 1.0

    def __init__(self, workers: int, pick, work):
        self._n = workers
        self._pick = pick
        self._work = work
        self._threads: list[threading.Thread] = []
        self._cv = threading.Condition()
        self._gen = 0
        self._stopping = False

    def kick(self) -> None:
        with self._cv:
            if self._stopping:
                return
            if not self._threads:
                for i in range(self._n):
                    t = threading.Thread(target=self._run, daemon=True,
                                         name=f"ciqsim-build-{i}")
                    t.start()
                    self._threads.append(t)
            self._gen += 1
            self._cv.notify_all()

    def _run(self) -> None:
        while True:
            with self._cv:
                if self._stopping:
                    return
                gen = self._gen      # read before picking: a kick after it is not lost
            try:
                item = self._pick()
            except BaseException:   # noqa: BLE001 -- a pool thread must survive
                log.exception("prebuild pick error")
                item = None
            if item is None:
                with self._cv:
                    if not self._stopping and self._gen == gen:
                        self._cv.wait(self.POLL_S)
                continue
            try:
                self._work(item)
            except BaseException:   # noqa: BLE001 -- a pool thread must survive
                log.exception("prebuild worker error")

    def stop(self, join_s: float) -> None:
        with self._cv:
            self._stopping = True
            self._cv.notify_all()
            threads = list(self._threads)
        end = time.monotonic() + join_s
        for t in threads:
            t.join(max(0.0, end - time.monotonic()))
