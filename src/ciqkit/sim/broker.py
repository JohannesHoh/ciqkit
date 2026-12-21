"""The broker daemon.

Single machine-wide owner of one SimSession. A background scheduler thread runs
queued and paused jobs one CHUNK at a time; because it re-selects the best job
at every chunk boundary, a higher-priority job that arrives mid-chunk preempts
the running one as soon as that chunk finishes. The displaced job flips to
PAUSED and resumes later; if an intervening job pushed another app, it rewinds
to its own LOAD and replays from there (see Broker._rewind_locked).

Threading:
  * one scheduler thread drives the SimSession (the single-actor invariant);
  * a threaded unix-socket server accepts client ops and mutates the job table
    under a single lock and condition variable;
  * a small pool builds jobs' apps off the lane (sim/prebuild.py): builds are
    subprocesses that never touch the session (see Broker._plan_prebuild_locked).

Against the outside world: while the queue is non-empty the daemon holds the
machine-wide `sim` lease (:mod:`ciqkit.leases`) and releases it when idle, so
scripts that drive the simulator without going through the broker still
serialise against it.

The control socket is a command channel -- see SECURITY.md and
:func:`_bind_private`.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import functools
import hashlib
import io
import errno
import logging
import math
import os
import queue
import socket
import sys
import threading
import time
import traceback

from . import builder as _builder
from . import preflight
from . import prebuild as pb
from . import protocol as proto
from . import seedjournal
from . import storage
from . import transport
from .. import _compat
from .._compat import open_lock_file, try_lock
from .protocol import Job, Chunk, ChunkKind, JobState, Op
from .session import SimSession, SimError
from .. import hold as holdlib
from .. import lanes as lanes_mod
from .. import leases as leaselib
from .envcfg import env_float, env_int

# 30 min. Was 10: the daemon restarted 68 times in 5 days, and every fresh
# daemon's first load is cold -- it can cost a simulator restart (docs/sim.md).
IDLE_EXIT_S = env_float("CIQSIM_IDLE_EXIT_S", 1800.0)
SIM_LEASE_TIMEOUT_S = env_float("CIQSIM_SIM_LEASE_TIMEOUT_S", 180.0)
# How long to wait for a timed-out chunk's worker thread to actually stop before
# giving up on it and running the next job anyway. See Broker._reap_zombie.
ZOMBIE_GRACE_S = env_float("CIQSIM_ZOMBIE_GRACE_S", 60.0)
# How long a finished job stays visible in `sim status` / answerable by WAIT.
# Comfortably longer than any client wait timeout, so re-attaching to a job that
# just finished still works; without it the in-memory table only ever grows.
JOB_RETENTION_S = env_float("CIQSIM_JOB_RETENTION_S", 900.0)
# How long a SHUTDOWN waits for the chunk in flight to reach its boundary before
# the process exits anyway (killing it mid-chunk). Under Client.shutdown's own
# 30 s wait, so `ciqkit sim shutdown` still sees the broker go.
SHUTDOWN_GRACE_S = env_float("CIQSIM_SHUTDOWN_GRACE_S", 20.0)
# How long restores may keep failing before the jobs the stuck seed gates are
# failed with the restore error instead of queueing behind it for ever. Time,
# not a count of attempts: the first retry runs on the very next loop round, so
# "three attempts" was over within a few seconds -- too short for the transient
# causes (an editor or indexer holding the file, a sync client) it should ride
# out. Retries back off from RESTORE_RETRY_MIN_S up to RESTORE_RETRY_MAX_S and
# go on after the give-up; only the waiting jobs are released.
RESTORE_GIVE_UP_S = 30.0
RESTORE_RETRY_MIN_S = 1.0
RESTORE_RETRY_MAX_S = 10.0
TERMINAL = {JobState.DONE, JobState.FAILED, JobState.CANCELLED}
# Chunks that read or drive the screen, so need this job's app (and the screen
# its earlier chunks navigated to) up when they start.
SCREEN_KINDS = (ChunkKind.ACT, ChunkKind.SHOT, ChunkKind.REACH, ChunkKind.RECORD)
# Concurrent client connections. Each gets a thread that lives as long as the
# client holds the socket open, so this is a ceiling on threads, not on
# throughput -- every op is fast and the queue is what actually serialises work.
# At least 1: a zero-slot semaphore turned every connection away.
MAX_CONNS = env_int("CIQSIM_MAX_CONNS", 64, minimum=1)
_CONN_SLOTS = threading.BoundedSemaphore(MAX_CONNS)
# Longest request line a connection may send. Real requests are a few KiB; a
# peer that never sends a newline would otherwise grow the handler's buffer
# without bound for the whole hour the socket may stay open.
MAX_LINE = 1024 * 1024
# What a build (and, in TEST_BATCH, the test run after it) is given LESS than
# the chunk's max_s. _run_chunk joins the worker for exactly max_s, so a call
# handed the full max_s always loses that race: the job then fails as "chunk
# exceeded max_s" and the simulator is restarted to free a worker that was only
# waiting on monkeyc. With the margin the call's own timeout fires first and
# the job fails cleanly as "build timed out".
#
# Both calls go through _compat.run_killing_tree, which on a timeout kills the
# whole process tree, then gives the output and the reap kill_grace_s (2 s)
# each, so a call overruns its own timeout by a few seconds at worst. (Plain subprocess.run killed
# only the Git Bash / cmd.exe wrapper and, on Windows, then waited unbounded
# on pipes monkeyc's java still held -- which no margin could bound; this was
# 30 s there.) Windows keeps a little more than POSIX: process teardown and
# the Toolhelp tree walk are slower there, and that has not been measured on a
# real build yet.
BUDGET_MARGIN_S = 10.0 if sys.platform == "win32" else 5.0
# How long a stopping broker waits for builds running off the lane before it
# goes anyway (see Broker._stop_prebuilds).
PREBUILD_JOIN_S = 2.0
# How often the scheduler re-reads the user hold while held. The CLI that writes
# or removes the hold file sends the broker no notification, so a resume is
# seen within this; a timed hold's own end is waited for exactly.
HOLD_POLL_S = 2.0
# WAIT's on_hold="block": the longest one WAIT sits through a continuous hold
# before answering E_HELD anyway, so a client can show progress and keep its own
# socket read timeout bounded. It re-issues WAIT on the same job id.
HELD_POLL_DEFAULT_S = 30.0
HELD_POLL_MIN_S = 0.2
HELD_POLL_MAX_S = 600.0
# PEEK (a viewer's look at the watch screen). A frame younger than this is
# served from the cache without a grab, so a phone refreshing every 2 s, or
# several viewers at once, cost at most one passive grab per interval.
PEEK_FRESH_S = 1.5
# One passive grab's budget on the worker. Overrunning it is a wedged session
# call like any other (see _serve_peek).
PEEK_MAX_S = 10.0
# How long a PEEK waits for the scheduler to reach a boundary and grab before
# it answers with the latest frame it has, marked stale.
PEEK_WAIT_S = 4.0
# PEEK_HISTORY: the screens a job's own captures produced, kept in memory so a
# viewer that samples PEEK every few seconds can still go back to the ones in
# between. Oldest out past either cap; never written to disk (the broker
# idle-exits, and a viewer keeps its own copy).
# Every capture of a job goes in (owner, 2026-12-05: keep every frame): at a
# recording's ~4.6 per second, 400 frames are about 90 s, so a viewer that
# collects every ~10 s misses none.
HISTORY_MAX_FRAMES = 400
HISTORY_MAX_BYTES = 150 * 1024 * 1024
# Captures waiting for the encoder. Past this the newest is skipped rather
# than the capture thread waiting (a job never slows down for a viewer).
HISTORY_QUEUE_MAX = 64
# Most frames one PEEK_HISTORY reply carries (a caller pages with `since`).
HISTORY_MAX_REPLY = 30
HISTORY_LABEL_MAX = 80


# QUIT: how long a caller waits for the scheduler to reach a chunk boundary
# (a chunk in flight under a hold just set, or one a forced quit waits out).
# Past it nothing is closed and the answer is `in_use`: a chunk is never cut.
QUIT_WAIT_S = 30.0
# What a job a forced QUIT cancelled says about it.
QUIT_FORCED = "cancelled: the simulator was closed by `ciqkit sim quit --force`"


class _QuitRequest:
    """One pending QUIT; a QUIT arriving before it is served shares it (and a
    forced one makes it forced), so the simulator is closed once."""

    def __init__(self, force: bool):
        self.force = force
        self.taken = False
        self.done = threading.Event()
        self.result = None


def _device_name(img):
    """The watch model the frame was grabbed from (screenshot_utils.tag_device), or None."""
    info = getattr(img, "info", None)
    return info.get("ciq_device_name") if isinstance(info, dict) else None


class _PeekRequest:
    """One pending passive grab; every PEEK arriving before it is done shares it."""

    def __init__(self):
        self.created = time.time()
        self.taken = False
        self.done = threading.Event()
        self.result = None      # cache entry dict, or an error reply
# Connections that failed the TCP token check and are being answered. A refusal
# lingers up to ~0.5 s (see _refuse), after the connection has left the
# listener's pre-auth pool, so without its own bound a flood of bad
# connections keeps one thread and one fd each: EMFILE, or no threads left.
# Past this, a failed connection is closed without an answer.
_REFUSE_SLOTS = threading.BoundedSemaphore(8)
# accept() errors that mean "out of a resource right now", not "the listening
# socket is broken": wait and keep serving.
_ACCEPT_RETRY = frozenset(getattr(errno, n) for n in (
    "EMFILE", "ENFILE", "ENOBUFS", "ENOMEM", "ECONNABORTED", "EPROTO", "EINTR",
    "EAGAIN", "WSAEMFILE", "WSAECONNRESET", "WSAENOBUFS") if hasattr(errno, n))

log = logging.getLogger("ciqkit.sim.broker")


def _bad(what: str) -> dict:
    return proto.error_reply(proto.E_BAD_REQUEST, f"bad request: {what}")


class Broker:
    def __init__(self, session=None):
        self.jobs: dict[str, Job] = {}
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        # Injectable so tests hand in a fake instead of patching it in after.
        self.session = session if session is not None else SimSession()
        self._stop = False
        self._last_activity = time.time()
        self._sim_lease_cm = None       # held while busy
        self._last_job_id = None        # for preempt bookkeeping
        self._zombie = None             # worker thread of a timed-out chunk
        self._zombie_why = ("chunk-timeout", "-", "")   # (reason, job, detail)
        # One TreeHandle per chunk in flight, handed to its in-lane build (a
        # seeded/unprebuilt LOAD, a TEST_BATCH). Killing it never touches the
        # session: it only kills the build's process tree, which
        # run_killing_tree started in its own session / job object and so
        # nothing else would take down -- see _stop_prebuilds and _run_chunk.
        self._lane_builds: set = set()
        self._seed_job_id = None        # job whose SEED patch is currently applied
        self._seed_app_dir = None       # realpath of the tree that patch is in
        # Bumped by every chunk that replaces the app running in the simulator
        # (LOAD, TEST_BATCH, reloads). A job remembers the value right after its
        # own LOAD; any other value means somebody pushed since. See
        # _reload_chunk for why "is the same checkout loaded" is not enough.
        self._load_gen = 0
        self._job_load_gen: dict[str, int] = {}
        self._requests_in_flight = 0    # socket ops between read and reply
        self._restore_pending = False   # a cancel asked for a restore
        self._restore_failures = 0      # consecutive failed restores
        self._restore_error = ""        # the last one's message
        self._restore_failing_since = None  # monotonic time of the first of them
        self._restore_next_at = 0.0     # monotonic; no retry before this (backoff)
        # A restore worker that outlived ZOMBIE_GRACE_S. Teardown must not
        # start a second restore beside it; the seed journal recovers the file.
        self._restore_wedged = None
        # Set when the broker stops with a seed patch it could not restore:
        # WAIT then answers ok=False naming the patch, instead of waiting on a
        # restore that will never run here.
        self._restore_abandoned = ""
        # (since, mode) of the user hold whose one-off work (restore, forced
        # reload, Stop's cancel + quit) has been done; None when not held.
        self._held_key = None
        # When this broker came up. A Stop that began BEFORE that was acted on by
        # an earlier broker (or never needed acting on: nothing was running);
        # the file outlives a broker that idle-exited, and the simulator now up
        # is one the user opened since.
        self._born = time.time()
        # PEEK: the latest display frame {png, captured_at, source}, the grab
        # the scheduler thread owes (or is making), and whether a chunk is in
        # flight (then nothing grabs: the session is the chunk's).
        self._peek_cache = None
        self._peek_req = None
        # PEEK_HISTORY ring (see _history_add): entries {png (raw window grab,
        # PNG), views {crop: (png, used)}, captured_at, job, label, device,
        # hash, size}. Its own lock: the encoder thread must never wait on
        # the scheduler's, nor a viewer's crop hold the scheduler.
        self._history: list = []
        self._history_lock = threading.Lock()
        self._history_last_offer = 0.0     # captured_at of the last frame let in
        self._history_q = None             # frames waiting for the encoder thread
        try:
            self.session.on_frame = self._history_offer
        except Exception:
            pass    # S110: a session without the hook keeps no history
        self._chunk_running = False
        self._timing_job: str | None = None   # job whose chunk is in flight
        self._timing: dict = {}         # this chunk's build_s/load_s (_timed_chunk)
        self._quit_req = None           # a QUIT the scheduler thread owes
        # Builds off the lane (sim/prebuild.py): job id -> its prebuild, one
        # lock per resolved project tree (every build of a tree writes the same
        # bin/), and the tree the lane's chunk in flight builds or seeds.
        self._prebuilds: dict[str, pb.Prebuild] = {}
        self._tree_locks: dict[str, threading.Lock] = {}
        self._lane_tree: str | None = None
        # The directory a given .prg the lane is pushing lies in: no prebuild
        # of a tree containing it may start meanwhile (_tree_busy_locked).
        self._lane_prg_dir: str | None = None
        self._pool = (pb.Pool(pb.WORKERS, self._pick_prebuild, self._prebuild_run)
                      if pb.WORKERS else None)
        self._prebuild_parent_dir: str | None = None
        self._prebuild_parent_lock = threading.Lock()
        # What STATUS reports as "lanes"/"totals" (read-only; see _tick_lanes_locked).
        self._lane_job: str | None = None     # job whose chunk the simulator runs
        self._builds_active = 0               # prebuilds really building now
        self._lane_tick = time.time()
        self._tot = {"jobs_done": 0, "jobs_failed": 0, "jobs_cancelled": 0,
                     "chunks_done": 0, "sim_busy_s": 0.0,
                     "build_s_off_lane": 0.0, "overlap_s": 0.0}

    # ── job selection ─────────────────────────────────────────────────────────
    def _runnable(self):
        """Best job to run next: min effective priority among non-terminal jobs
        that still have chunks left. Ties -> the job whose app is the one up
        (`_app_is_up`), then earliest created.

        The affinity only ever breaks a tie of whole aging tiers, so it moves
        nothing past a more urgent job, and a job it keeps waiting keeps aging
        and wins outright one tier (AGING_S) later. Not at AGING_FLOOR: every
        job aged that far ties there, and among those it stays first come,
        first served, so a long job holding the simulator cannot sit on the
        floor ahead of jobs that have waited longer. Nor at URGENT: urgent
        jobs never age, so there is no tier after which a waiting older urgent
        job would win outright -- it would sit out the whole younger one.
        Without it a paused job
        whose app was still loaded lost an equal-tier tie to an older job,
        which pushed its own app -- and the paused one then rewound to its
        LOAD and replayed every gesture (20 rewinds in a week's log)."""
        now = time.time()
        best = None
        best_key = None
        for j in self.jobs.values():
            if j.state in TERMINAL:
                continue
            if j.chunk_ix >= len(j.chunks):
                continue
            if self._blocked_by_seed(j):
                continue
            if self._waits_on_build(j):
                # Not a lane wait: the job is simply not runnable yet, so
                # everything else proceeds while its build finishes.
                continue
            eff = j.effective_priority(now)
            warm = (proto.Priority.URGENT < eff != Job.AGING_FLOOR
                    and self._app_is_up(j))
            key = (eff, not warm, j.created)
            if best is None or key < best_key:
                best, best_key = j, key
        return best

    def _app_is_up(self, j: Job) -> bool:
        """Is ``j``'s own push the app on the simulator now -- nothing pushed
        since its LOAD (`_load_gen`), and the session not restarted since? Then
        running it next costs no rewind. Caller holds the lock."""
        return (self._job_load_gen.get(j.id) == self._load_gen
                and self.session.current is not None)

    def _blocked_by_seed(self, j: Job) -> bool:
        """Must ``j`` wait because ANOTHER job's seed is patched into the tree?

        A seed is not chunk-local: it stays in the user's source from its SEED
        chunk to its RESTORE, across chunk boundaries -- i.e. across
        preemptions. A job that builds that tree in between compiles the other
        job's SEED_* values into its own app and reports the screenshot as
        verified; a job that seeds in between fails outright, because only one
        seed can be active. So while a seed is live, those jobs sit out until
        its owner restores. Everything else -- a different project, a pre-built
        .prg, a gesture -- still preempts as usual, so the urgent path only
        waits when it would otherwise have produced a wrong answer.
        """
        if self._seed_job_id is not None and self._seed_job_id == j.id:
            return False
        if not self._seed_live():
            return False
        # The chunk it will really run: a job about to SHOT whose app was
        # pushed over rewinds to its LOAD and builds. Gating only on the
        # literal next chunk let a bumped job rebuild the seeded tree.
        ix = self._rewind_ix(j)
        nxt = j.chunks[ix]
        if nxt.kind == ChunkKind.SEED:
            return True
        if nxt.kind in (ChunkKind.LOAD, ChunkKind.TEST_BATCH):
            a = nxt.args or {}
            if not a.get("prg") and a.get("app_dir"):
                rec = self._prebuild_for(j, ix)
                if rec is not None and rec.state in pb.DONE:
                    # It pushes its own private copy, built before the seed
                    # went in (a prebuild never runs on a seeded tree); it
                    # builds nothing now.
                    return False
                return (self._seed_app_dir is None
                        or _realdir(a["app_dir"]) == self._seed_app_dir)
        return False

    def _seed_live(self) -> bool:
        """Is a seed patch (owned or not) in some tree right now? Caller
        holds the lock. The tree is ``_seed_app_dir``; None means unknown."""
        # A terminal owner releases the gate only once its patch is really out
        # of the tree. A CANCEL (or a timed-out chunk) merely raises
        # _restore_pending and the scheduler restores later; a restore that
        # raised leaves it raised. Until then the seed is live whatever the
        # owner's state -- or whether it has been reaped from the table.
        #
        # That includes a patch with NO owner: a SEED chunk cancelled or timed
        # out in flight may have patched the tree without ever being recorded
        # as owner (see _run_chunk). While its restore is pending -- or keeps
        # failing -- the gate stays up on the tree it named (_seed_app_dir),
        # or on every built tree if even that is unknown.
        if not self._restore_pending:
            if self._seed_job_id is None:
                return False
            owner = self.jobs.get(self._seed_job_id)
            if owner is None or owner.state in TERMINAL:
                return False
        return True

    def _non_terminal(self):
        return [j for j in self.jobs.values() if j.state not in TERMINAL]

    # ── lane accounting for STATUS ────────────────────────────────────────────
    def _tick_lanes_locked(self) -> None:
        """Charge the time since the last event to what was running in it.

        Called at every event that changes what runs (a chunk starts or ends, a
        build starts or ends), so overlap_s is exact: build-seconds that ran
        while the simulator lane was busy. build_s_off_lane is charged the same
        way (not once at a build's end), so a build still running counts and
        overlap_s can never exceed it."""
        now = time.time()
        dt = max(0.0, now - self._lane_tick)
        self._lane_tick = now
        self._tot["build_s_off_lane"] += dt * self._builds_active
        if self._lane_job is not None:
            self._tot["sim_busy_s"] += dt
            self._tot["overlap_s"] += dt * self._builds_active

    def _count_terminal_locked(self, state: str) -> None:
        key = {JobState.DONE: "jobs_done", JobState.FAILED: "jobs_failed",
               JobState.CANCELLED: "jobs_cancelled"}.get(state)
        if key:
            self._tot[key] += 1

    # ── builds off the lane (sim/prebuild.py) ─────────────────────────────────
    # A build is a subprocess -- no window, no input, no capture -- so it needs
    # no SimSession and may run on a pool thread without breaking the
    # one-actor invariant: it calls sim/builder.py directly, never the session.
    # The lane only ever waits on it at a chunk boundary, by not selecting the
    # job (_waits_on_build), so other jobs run on the simulator meanwhile.
    #
    # What is prebuilt: a job's FIRST LOAD that builds (app_dir, no prg), when
    # no SEED comes before it in the job. A seeded LOAD must build the tree
    # with this job's own patch in it, i.e. after its SEED chunk ran in the
    # lane, so it still builds there; so do TEST_BATCH and later LOADs.
    def _plan_prebuild_locked(self, job: Job) -> None:
        if self._pool is None:
            return
        ix = proto.prebuild_load_ix(job)
        if ix is None:
            return
        a = job.chunks[ix].args or {}
        self._prebuilds[job.id] = pb.Prebuild(
            job_id=job.id, load_ix=ix, app_dir=a["app_dir"],
            tree=_realdir(a["app_dir"]), device=a.get("device", job.device),
            # The LOAD's own budget, less the margin an in-lane build gets too
            # (BUDGET_MARGIN_S); the push then has all of max_s. The same
            # number front-ends add to their wait (protocol.prebuild_budget_s).
            timeout_s=max(1.0, proto.prebuild_budget_s(job) - BUDGET_MARGIN_S))

    def _prebuild_for(self, j: Job, ix: int):
        """``j``'s prebuild if it is for chunk ``ix``, else None."""
        rec = self._prebuilds.get(j.id)
        return rec if rec is not None and rec.load_ix == ix else None

    def _chunk_tree(self, j: Job, ix: int) -> str | None:
        """The tree chunk ``ix`` of ``j`` builds or seeds IN THE LANE, or
        pushes a given .prg out of, if any."""
        c = j.chunks[ix]
        a = c.args or {}
        if c.kind == ChunkKind.SEED:
            return _realdir(a.get("app_dir"))
        if c.kind in (ChunkKind.LOAD, ChunkKind.TEST_BATCH):
            if a.get("prg"):
                return self._prg_tree_locked(a["prg"])
            if not a.get("app_dir"):
                return None
            if c.kind == ChunkKind.LOAD and self._prebuild_for(j, ix) is not None:
                return None
            return _realdir(a["app_dir"])
        return None

    def _prg_tree_locked(self, prg: str) -> str | None:
        """The prebuilt tree a given .prg lies in, if any. A ``--prg
        <tree>/bin/NAME.prg`` is the very file a prebuild of that tree
        rewrites, so pushing it is gated like a build of the tree: it waits
        while one runs, and none starts while it is pushed (_lane_tree).
        Only trees with a prebuild are candidates: any other tree is written
        by the lane alone, which is busy pushing. Innermost tree wins."""
        trees = {r.tree for r in self._prebuilds.values()}
        if not trees:
            return None
        d = _prg_dir(prg)
        hits = [t for t in trees if _under(d, t)]
        return max(hits, key=len) if hits else None

    def _waits_on_build(self, j: Job) -> bool:
        """Is ``j``'s next chunk waiting on a build off the lane? Its own
        prebuild not finished yet; or it builds or seeds a tree a prebuild is
        building right now (the tree lock would hold the lane up for the
        whole build -- and a SEED must never patch a tree mid-build), or
        pushes a .prg out of that tree's output (_prg_tree_locked)."""
        ix = self._rewind_ix(j)
        rec = self._prebuild_for(j, ix)
        if rec is not None and rec.state not in pb.DONE:
            return True
        tree = self._chunk_tree(j, ix)
        return tree is not None and any(
            r.state == pb.RUNNING and r.tree == tree for r in self._prebuilds.values())

    def _tree_busy_locked(self, tree: str | None) -> bool:
        """May not be prebuilt now: the lane's chunk in flight builds or seeds
        it, or a seed is live in it (or in a tree nobody knows)."""
        if tree is not None and tree == self._lane_tree:
            return True
        if (tree is not None and self._lane_prg_dir is not None
                and _under(self._lane_prg_dir, tree)):
            return True     # the lane is pushing a .prg out of this tree
        return self._seed_live() and (self._seed_app_dir is None
                                      or self._seed_app_dir == tree)

    def _tree_lock(self, tree: str | None) -> threading.Lock:
        # One per tree for the broker's life: a handful of projects at most.
        with self.lock:
            return self._tree_locks.setdefault(tree or "", threading.Lock())

    @contextlib.contextmanager
    def _tree_locked(self, app_dir: str, timeout_s: float):
        """Hold ``app_dir``'s tree lock for an in-lane build or seed. Free by
        construction (_waits_on_build); bounded anyway, in case a timed-out
        worker still holds it."""
        lock = self._tree_lock(_realdir(app_dir))
        if not lock.acquire(timeout=timeout_s):
            raise SimError(f"another build of {app_dir} did not finish within "
                           f"{timeout_s:.0f}s")
        try:
            yield
        finally:
            lock.release()

    def _start_prebuilds_locked(self) -> None:
        """Wake the pool if a build waits. Caller holds the lock; called on
        SUBMIT and every unheld scheduler round, so one held back by a seed
        starts once the restore has run, and one held back for the lease once
        the broker has it. Which build, and whether now, is _pick_prebuild's
        call."""
        if self._pool is None or self._stop:
            return
        if any(r.state == pb.WANT and not r.discarded for r in self._prebuilds.values()):
            self._pool.kick()

    def _builds_allowed_locked(self) -> bool:
        """May a NEW build start now? Only while the broker holds the
        machine-wide `sim` lease (or there is no lease to hold). A build
        rewrites the checkout's bin/, which before builds left the lane it
        only ever did under that lease: someone else holding it (a script on
        the simulator, the user) is someone who may be using that output.
        The user hold is _pick_prebuild's check (file I/O, outside the lock).
        A build already running when the lease goes finishes."""
        return not self._stop and (leaselib is None or self._sim_lease_cm is not None)

    def _builds_waiting_locked(self) -> bool:
        """Does a live job wait on a build not finished yet? Then the scheduler
        takes the lease even with nothing runnable -- the lease is what lets
        the build start (_builds_allowed_locked), and without it a job whose
        only next step is its build would wait for ever."""
        for rec in self._prebuilds.values():
            if rec.state in pb.DONE or rec.discarded:
                continue
            j = self.jobs.get(rec.job_id)
            if j is not None and j.state not in TERMINAL:
                return True
        return False

    def _pick_prebuild(self):
        """The build a free pool worker runs next, already marked RUNNING; or None.

        By the job's own priority (aging included) then age -- the order the
        lane would have chosen it in -- among builds whose tree may be built
        now. Nothing is handed to a worker that cannot take its tree: a hot
        tree must not occupy the whole pool while builds of other trees wait.
        A build also gives way, on its tree, to a job whose lane chunk builds
        or seeds that same tree and outranks it: that chunk cannot start while
        any build of the tree is RUNNING (_waits_on_build), so a new batch
        build starting as the last one ends would hold an urgent job out
        build after build.

        Nothing starts under a user hold or without the `sim` lease
        (_builds_allowed_locked)."""
        if self._current_hold() is not None:
            return None
        with self.cond:
            if not self._builds_allowed_locked():
                return None
            now = time.time()
            mono = time.monotonic()
            best = best_key = None
            for rec in self._prebuilds.values():
                if rec.state != pb.WANT or rec.discarded or rec.retry_after > mono:
                    continue
                j = self.jobs.get(rec.job_id)
                if j is None or j.state in TERMINAL or self._tree_busy_locked(rec.tree):
                    continue
                if any(r.state == pb.RUNNING and r.tree == rec.tree
                       for r in self._prebuilds.values()):
                    continue
                key = (j.effective_priority(now), j.created)
                if best_key is not None and key >= best_key:
                    continue
                if self._lane_outranks_locked(rec.tree, j, key, now):
                    continue
                best, best_key = rec, key
            if best is not None:
                best.state = pb.RUNNING
            return best

    def _lane_outranks_locked(self, tree: str, owner: Job, key, now: float) -> bool:
        """Does another job's lane chunk build or seed ``tree`` and outrank ``key``?"""
        for j2 in self.jobs.values():
            if j2 is owner or j2.state in TERMINAL or j2.chunk_ix >= len(j2.chunks):
                continue
            if (j2.effective_priority(now), j2.created) >= key:
                continue
            if self._chunk_tree(j2, self._rewind_ix(j2)) == tree:
                return True
        return False

    def _prebuild_parent(self) -> str:
        with self._prebuild_parent_lock:
            if self._prebuild_parent_dir is None:
                d = pb.root()
                pb.sweep_stale(d)       # what a crashed broker left behind
                self._prebuild_parent_dir = d
            return self._prebuild_parent_dir

    def _prebuild_run(self, rec: pb.Prebuild) -> None:
        """One prebuild, on a pool thread. Never touches the session."""
        lock = self._tree_lock(rec.tree)
        # Same tree, same bin/: builds of one tree run one at a time, and the
        # copy out of bin/ happens before the next may start. _pick_prebuild
        # chose this one only because nothing builds the tree, so the lock is
        # free unless a timed-out in-lane worker still holds it: then hand the
        # build back (and look at it again in a second) rather than park a pool
        # thread on a lock.
        if not lock.acquire(blocking=False):
            with self.cond:
                if self._stop or rec.discarded:
                    self._drop_prebuild_locked(rec)
                else:
                    rec.state = pb.WANT
                    rec.retry_after = time.monotonic() + 1.0
            return
        t0 = time.monotonic()
        d = prg = err = git = None
        counted = False
        try:
            # Checked under the tree lock AND the broker lock: the scheduler
            # marks the lane's SEED / in-lane build (_lane_tree) under the
            # broker lock before it starts, and only runs it when no prebuild
            # of that tree is RUNNING. So a seed can never land mid-build.
            with self.cond:
                if self._stop or rec.discarded:
                    self._drop_prebuild_locked(rec)
                    return
                if self._tree_busy_locked(rec.tree) or not self._builds_allowed_locked():
                    rec.state = pb.WANT     # picked again once the tree is free
                    self.cond.notify_all()
                    return
                self._tick_lanes_locked()
                self._builds_active += 1
                counted = True
                rec.started_wall = time.time()
            try:
                built = _builder.build(rec.app_dir, rec.device, rec.timeout_s,
                                       None, False, tree_handle=rec.handle)
                d, prg = pb.private_copy(built, self._prebuild_parent())
                # Still under the tree lock, so no seed is in the tree and the
                # checkout is as built: the journal's provenance for this copy.
                git = storage.git_info(built)
            except BaseException as e:  # noqa: BLE001 -- becomes the job's error
                err = e
        finally:
            lock.release()
        secs = time.monotonic() - t0
        with self.cond:
            if counted:
                self._tick_lanes_locked()
                self._builds_active -= 1
            if rec.state == pb.RUNNING:
                rec.dir, rec.secs = d, secs
                if err is None:
                    rec.prg, rec.origin, rec.state = prg, built, pb.OK
                    rec.origin_git = git
                else:
                    rec.error, rec.state = err, pb.FAILED
                if rec.discarded:
                    self._drop_prebuild_locked(rec)
                self.cond.notify_all()
                if self._pool is not None:
                    self._pool.kick()   # the tree is free: the next build may start
        if rec.state in pb.DONE:
            log.info("prebuild done job=%s secs=%.1f ok=%s%s", rec.job_id, secs,
                     str(err is None).lower(), f" error={err}" if err else "")

    def _drop_prebuild_locked(self, rec: pb.Prebuild) -> None:
        rec.discarded = True
        pb.remove(rec.dir)
        if self._prebuilds.get(rec.job_id) is rec:
            del self._prebuilds[rec.job_id]

    def _sweep_prebuilds_locked(self) -> None:
        """Remove the private copies of jobs that are finished or gone.

        At a chunk boundary, after _reap_zombie: no chunk is pushing one of
        them now. One still building is only marked; its pool thread removes
        the copy when the build returns. (A copy is a .prg and a sibling or
        two, so removing it under the lock is cheap.)"""
        for rec in list(self._prebuilds.values()):
            j = self.jobs.get(rec.job_id)
            if j is not None and j.state not in TERMINAL:
                continue
            if rec.state == pb.RUNNING:
                rec.discarded = True
            else:
                self._drop_prebuild_locked(rec)

    # ── scheduler loop ────────────────────────────────────────────────────────
    def scheduler(self):
        """Drive the queue until stopped.

        The loop body is wrapped in a catch-all because this thread IS the
        broker: if it dies, the accept loop keeps taking jobs that will never
        run, WAIT times out on jobs stuck QUEUED, idle-exit never fires, and
        the machine-wide `sim` lease is never released. A daemon that is up but
        does nothing is worse than one that is down -- so an unexpected error
        fails whatever job is current, and a truly unrecoverable one takes the
        process down where the client can see it.

        BaseException, not Exception, for the same reason the chunk worker uses
        it: the capture layer historically raised SystemExit, which an
        `except Exception` guard lets straight through.
        """
        try:
            self._scheduler_loop()
            # A stop (SHUTDOWN, idle-exit, a wedged worker) leaves the loop at a
            # chunk boundary. Anything still live will never run in this
            # process; say so, rather than let its WAIT end in a dropped socket.
            self._fail_live("the broker shut down before this job finished; "
                            "re-submit it")
        except BaseException:   # noqa: BLE001 -- see docstring
            # log.exception already writes the full traceback to brokerd.log,
            # the documented diagnostic channel; re-raising would only print a
            # duplicate through the threading excepthook.
            log.exception("the scheduler thread died; shutting the broker down "
                          "rather than leaving a daemon that accepts jobs it "
                          "will never run")
            self._crash()
        finally:
            self._teardown()

    def _crash(self):
        """Fail every live job and stop, so clients get an error, not a hang."""
        self._fail_live("the broker's scheduler thread died; the job never ran "
                        "to completion. Re-submit it.")

    def _fail_live(self, reason: str, *, keep_running: bool = False):
        """Stop, failing every non-terminal job with ``reason``.

        Sets the state directly rather than through _finish: this can run on a
        server thread or while a worker is still inside the session, and
        _finish may restore a seed -- a session call. The restore is left to
        _teardown on the scheduler thread. ``keep_running`` spares the job
        whose chunk is in flight; the scheduler fails it at the boundary.
        """
        try:
            with self.cond:
                self._stop = True
                for j in self._non_terminal():
                    if keep_running and j.state == JobState.RUNNING:
                        continue
                    j.state = JobState.FAILED
                    j.error = reason
                    j.finished = time.time()
                    self._count_terminal_locked(JobState.FAILED)
                self.cond.notify_all()
        except Exception:
            log.exception("failing live jobs on stop failed")

    def _scheduler_loop(self):
        while not self._stop:
            # Both of these run on the scheduler thread, before anything else
            # touches the session: reaping keeps the single-actor invariant, and
            # restore-on-cancel must not happen on a server thread.
            self._reap_zombie()
            if self._stop:
                # Reaping gave up and stopped the broker: not one more session
                # call, and not the idle path either -- that releases the lease.
                break
            self._restore_if_pending()
            if self._stop:
                # A restore that could not be stopped: same as a wedged worker.
                break
            # Before the hold check: a peek is read-only and is answered during
            # a user hold too. This is a boundary, so nothing else is in the
            # session.
            self._serve_peek()
            if self._stop:
                break
            # Also at a boundary and also under a hold: closing the simulator
            # is the person's own act, not automation driving it.
            self._serve_quit()
            if self._stop:
                break
            # The user hold, read at every chunk boundary -- the only point at
            # which this thread may stop driving -- and before the lease below,
            # so a held broker never even asks for the simulator. Read OUTSIDE
            # the lock: it is file I/O, and every op handler needs the lock.
            h = self._current_hold()
            if h is not None:
                self._while_held(h)
                continue
            if self._held_key is not None:
                self._end_hold()
            with self.cond:
                # SUBMIT freezes a job's aging from its own read of the hold
                # file; if the hold ended before this thread ever entered it,
                # _end_hold never runs and nothing else would thaw that job.
                for j in self._non_terminal():
                    if j.aging_frozen:
                        j.thaw_aging()
                self._reap_old_jobs_locked()
                self._fail_seed_gated_locked()
                self._sweep_prebuilds_locked()
                self._start_prebuilds_locked()
                job = self._runnable()
                # Nothing runnable, but a job waits on its build: hold the lease
                # rather than go idle, or the build -- which may only start
                # under the lease -- never would.
                for_builds = job is None and self._builds_waiting_locked()
                if job is None and not for_builds:
                    # idle: maybe release the sim lease + consider idle-exit
                    self._go_idle_locked()
                    if not self._non_terminal():
                        idle_for = time.time() - self._last_activity
                        # Capped at HOLD_POLL_S: nothing wakes an idle broker
                        # when `ciqkit hold` writes its file, and a pause that
                        # began and ended inside one long idle wait was never
                        # seen -- no forced reload after it, and a Stop never
                        # closed the simulator (or did, minutes later, on an
                        # unrelated wake-up). One stat per poll.
                        wait = min(HOLD_POLL_S, max(1.0, IDLE_EXIT_S - idle_for))
                        self.cond.wait(timeout=self._capped_by_restore(wait))
                        if (not self._non_terminal()
                                and time.time() - self._last_activity >= IDLE_EXIT_S):
                            self._stop = True
                    else:
                        self.cond.wait(timeout=self._capped_by_restore(min(5.0, HOLD_POLL_S)))
                    continue
                # leaselib is None where fcntl is missing: there is no lease to
                # take, and without this guard the loop below spun forever.
                need_lease = self._sim_lease_cm is None and leaselib is not None
                if for_builds and not need_lease:
                    # Lease held: the pool may build. Wait for a build to end
                    # (it notifies) or for new work; nothing to drive.
                    self._start_prebuilds_locked()
                    self.cond.wait(timeout=self._capped_by_restore(min(5.0, HOLD_POLL_S)))
                    continue
            if need_lease:
                # Taken OUTSIDE the lock: the acquire blocks for up to
                # SIM_LEASE_TIMEOUT_S while someone else holds the simulator,
                # and every op handler needs this lock -- so status, cancel and
                # bump all hung for minutes at exactly the moment a user wanted
                # to see who was blocking them, or give up.
                lease_error = self._go_busy()
                with self.cond:
                    # A hold is not a lease failure (_go_busy answers None for
                    # it): the loop top sees the hold and parks the queue.
                    if lease_error:
                        # Every live job, not just this one: the broker was idle
                        # (that is when it lets go of the lease), so none of
                        # them has run, and each would otherwise sit through its
                        # own full timeout against the same holder -- ten
                        # queued screens, half an hour of serial failures.
                        for j in self._non_terminal():
                            self._fail(j, lease_error)
                    self.cond.notify_all()
                # Re-select from scratch: the queue may have changed while we
                # waited (this job cancelled, something more urgent arrived).
                continue
            with self.cond:
                if self._stop or self._runnable() is not job:
                    continue
                # Preemption bookkeeping: if we're switching away from a
                # different still-active job, mark it PAUSED.
                if (self._last_job_id and self._last_job_id != job.id
                        and self._last_job_id in self.jobs):
                    prev = self.jobs[self._last_job_id]
                    if prev.state not in TERMINAL and prev.chunk_ix < len(prev.chunks):
                        prev.state = JobState.PAUSED
                        # It is back in the queue, so its aging clock restarts
                        # from now -- being preempted is what aging exists to
                        # compensate for.
                        prev.mark_waiting()
                job.state = JobState.RUNNING
                # Stop the aging clock while it holds the simulator: run time
                # is not queueing delay, and counting it let a long batch job
                # promote itself past the interactive work it was blocking.
                job.mark_running()
                if job.started is None:
                    job.started = time.time()
                    # Once per job: the level cannot change what a job sees
                    # mid-run, and it must stay cheap and never throw.
                    try:
                        v = preflight.pressure_verdict(preflight.memory_pressure())
                    except Exception:
                        v = None
                    if v and v[0] == "fail":
                        self._fail(job, v[1])
                        self.cond.notify_all()
                        continue
                    if v:
                        job.warnings.append(v[1])
                self._last_job_id = job.id
                self._rewind_locked(job)
                chunk = job.chunks[job.chunk_ix]
                self._chunk_running = True
                # Marked under the same lock _prebuild_run checks it under,
                # and only now that no prebuild of the tree is RUNNING
                # (_waits_on_build): from here until this chunk is settled --
                # a SEED's owner recorded, or its restore scheduled -- no
                # prebuild of this tree may start.
                self._lane_tree = self._chunk_tree(job, job.chunk_ix)
                ca = chunk.args or {}
                self._lane_prg_dir = (
                    _prg_dir(ca["prg"])
                    if chunk.kind in (ChunkKind.LOAD, ChunkKind.TEST_BATCH)
                    and ca.get("prg") else None)
            # Execute the chunk OUTSIDE the lock (may take seconds).
            try:
                self._timed_chunk(job, chunk)
            finally:
                with self.cond:
                    self._chunk_running = False
                    self._lane_tree = None
                    self._lane_prg_dir = None

    # ── the user hold ─────────────────────────────────────────────────────────
    def _current_hold(self):
        """The active user hold, or None. Never raises, never under the lock.

        One stat when there is no hold file. A hold that cannot be read at all
        comes back from holdlib as an indefinite pause (fail safe for the person
        at the keyboard); only an error outside the file itself lands here.
        """
        try:
            if not os.path.exists(holdlib.path()):
                return None
            return holdlib.current()
        except Exception:
            log.exception("reading the user hold failed; treating it as not held")
            return None

    def _while_held(self, h) -> None:
        """One scheduler round under a user hold: run nothing, keep the queue.

        The lease is let go so the user (or their own script) can take the
        simulator; jobs keep their place and their chunk_ix. The wait is
        capped at HOLD_POLL_S because nothing tells us about a `ciqkit resume`,
        and at the hold's own end so a timed pause lifts on time.
        """
        key = (h.since, h.mode)
        if key != self._held_key:
            self._enter_hold(h, key)
            if self._stop:
                return
        with self.cond:
            self._reap_old_jobs_locked()
            self._fail_seed_gated_locked()
            # No new build starts under a hold (_pick_prebuild): a build
            # rewrites the checkout's bin/, which the person may be using now.
            # One already running finishes.
            self._sweep_prebuilds_locked()
            # Every round, not only the first: a job submitted during the hold
            # starts its clock at SUBMIT and must not age behind the hold either.
            for j in self._non_terminal():
                j.freeze_aging()
            self._go_idle_locked()
            # The existing idle rule: no exit while any job is still live, and a
            # live queue is exactly what a pause is keeping for later.
            if (not self._non_terminal()
                    and time.time() - self._last_activity >= IDLE_EXIT_S):
                self._stop = True
                return
            wait = HOLD_POLL_S
            left = h.resume_in_s()
            if left is not None:
                wait = min(wait, max(0.05, left))
            self.cond.wait(timeout=self._capped_by_restore(wait))

    def _enter_hold(self, h, key) -> None:
        """The one-off work at the first boundary of a hold (keyed on since+mode,
        so extending a timed pause does not redo it). Scheduler thread only,
        nothing in flight: this is a chunk boundary."""
        stop = h.mode == "stop"
        reason = holdlib.describe(h)
        log.info("user hold: %s", reason)
        with self.cond:
            self._held_key = key
            # Treat the hold as a foreign push: the user may click around in the
            # simulator, load their own app, or quit it, so no job may trust
            # that the app it loaded is still up. Every resumed job with a
            # screen chunk rewinds to its own LOAD through the normal path.
            self._load_gen += 1
            # ... and the session no longer vouches for any app either: a job
            # that has not loaded yet (queued, or submitted during the hold)
            # with an unforced LOAD would otherwise take the warm path on the
            # stale `current` and run its gestures on whatever the user left.
            self.session.current = None
            for j in self._non_terminal():
                if stop:
                    j.error = reason
                    j.error_code = proto.E_USER_STOPPED
                    # _finish schedules the seed owner's restore, as a CANCEL does.
                    self._finish(j, JobState.CANCELLED)
                elif j.state == JobState.RUNNING:
                    # Not running any more: it waits for the resume like the rest.
                    j.state = JobState.PAUSED
                    j.mark_waiting()
            if not stop:
                self._unseed_for_hold_locked()
            restore = self._restore_pending
            self.cond.notify_all()
        if restore:
            # Now, not after the usual backoff: the user is about to work in that
            # tree. A failure keeps the flag (and the gate) raised and is retried
            # by _restore_if_pending at the top of the following rounds.
            self._restore_now()
            if self._stop:
                return
        if stop and h.since >= self._born:
            # Only a Stop this broker saw begin: a fresh broker meeting a Stop
            # hours old must not kill the simulator the user is working in.
            self._quit_for_stop()

    def _unseed_for_hold_locked(self) -> None:
        """Take a live seed out of the user's source for the length of a pause.

        A job held between SEED and RESTORE would leave SEED_* patched in while
        the user works, possibly in that very tree. So its patch is restored,
        and the job rewinds to its own SEED chunk to apply it afresh on resume
        -- never continuing past the SEED with an unpatched tree, which would
        build the plain app and report it as the seeded one.

        The owner is DISOWNED here, not merely rewound: until the restore has
        really run, the patch is an unowned one (_seed_job_id None, the tree in
        _seed_app_dir, _restore_pending up), and _blocked_by_seed holds back
        every SEED and every build of that tree -- the former owner's re-SEED
        included, which would otherwise try to seed over its own live patch if
        the restore failed. _restore_now's _clear_seed_locked drops the gate
        once the source is clean. Caller holds the lock.
        """
        sid = self._seed_job_id
        if sid is None:
            return
        owner = self.jobs.get(sid)
        if owner is None or owner.state in TERMINAL:
            return      # its _finish already scheduled the restore
        seed_ix = next((i for i in range(min(owner.chunk_ix, len(owner.chunks)) - 1, -1, -1)
                        if owner.chunks[i].kind == ChunkKind.SEED), None)
        if seed_ix is not None:
            log.info("job %s: restoring its seed for the user hold; it re-seeds "
                     "from chunk %d on resume", owner.id, seed_ix)
            owner.chunk_ix = seed_ix
            del owner.results[seed_ix:]     # the rewound chunks report again
        self._job_load_gen.pop(owner.id, None)
        self._seed_job_id = None
        self._restore_pending = True
        self._restore_next_at = 0.0

    def _quit_for_stop(self) -> None:
        """Stop mode closes the simulator (owner decision 2026-11-30: "I'm done
        for today"). A failure is only logged: the jobs are cancelled and the
        seed is out, so a window left open is cosmetic, and the user is at the
        keyboard to close it."""
        self._quit_session("for the user's stop")

    def _quit_session(self, why: str) -> dict:
        """Close the simulator on the bounded worker: the session's reply, or an
        error reply. Scheduler thread, at a boundary. A quit that will not
        return is a worker stuck in the session, so the broker stops rather
        than run anything beside it."""
        box, t = self._in_worker(self.session.quit, ZOMBIE_GRACE_S)
        if t.is_alive():
            log.error("closing the simulator %s is still running after %.0fs; "
                      "stopping the broker", why, ZOMBIE_GRACE_S)
            self._fail_live(f"closing the simulator {why} did not finish, so the "
                            f"broker stopped")
            return proto.error_reply(
                proto.E_INTERNAL, f"closing the simulator did not finish within "
                f"{ZOMBIE_GRACE_S:.0f}s, so the broker stopped")
        if "e" in box:
            e = box["e"]
            if not isinstance(e, Exception):
                raise e     # SystemExit & co. stay fatal on this thread
            log.warning("closing the simulator %s failed: %s", why, e)
            return proto.error_reply(proto.E_INTERNAL, str(e))
        return box["r"]

    # ── QUIT: close the simulator app ─────────────────────────────────────────
    def _in_use_locked(self, live, hd) -> dict:
        """The E_IN_USE refusal, naming who is using the simulator."""
        running = self._running_brief_locked()
        waiting = [j for j in live if running is None or j.id != running["id"]]
        if running is not None:
            who = [f"job {running['id']}", running["label"] or running["app"]]
            if running["owner"]:
                who.append(f"owner {running['owner']}")
            if running["client_pid"]:
                who.append(f"pid {running['client_pid']}")
            msg = f"the simulator is in use by {', '.join(who)}"
            if waiting:
                msg += f", and {len(waiting)} more job(s) are waiting for it"
        else:
            msg = (f"{len(waiting)} job(s) are waiting for the simulator, which "
                   f"would start again for them")
        return proto.error_reply(
            proto.E_IN_USE, msg + "; nothing was closed (--force cancels them)",
            running_job=running, jobs=[self._job_brief(j) for j in live], hold=hd)

    def _quit(self, force: bool) -> dict:
        """QUIT: close the simulator, at the next chunk boundary.

        Outside a user hold, a live job (running, or queued to run) refuses it
        with E_IN_USE -- the next job would only start the simulator again --
        unless ``force``, which cancels every live job (E_SIM_QUIT). Under a
        hold it is not refused: the hold has parked the queue, and the person
        closing the simulator is the hold's own point. A pause keeps its jobs;
        they reload their app on resume, as after any hold. A QUIT never sets
        or lifts a hold, and never launches anything.
        """
        h = self._current_hold()    # outside the lock: file I/O
        hd = h.to_dict() if h is not None else None
        with self.cond:
            if self._stop:
                return proto.error_reply(proto.E_SHUTTING_DOWN, proto.ERR_SHUTTING_DOWN)
            live = self._non_terminal()
            if h is None and live and not force:
                return self._in_use_locked(live, hd)    # at once, not at a boundary
            req = self._quit_req
            if req is None:
                req = self._quit_req = _QuitRequest(force)
            elif not req.taken:
                req.force = req.force or force
            self.cond.notify_all()
        deadline = time.time() + QUIT_WAIT_S
        while not req.done.wait(0.25):
            with self.cond:
                now = time.time()
                if req.taken:
                    # Being served; the close itself is bounded by ZOMBIE_GRACE_S.
                    if now < deadline + ZOMBIE_GRACE_S + 5.0:
                        continue
                    break
                if not self._stop and now < deadline:
                    continue
                # Not served: the broker is stopping (idle exit included), or a
                # chunk is still running. Never cut a chunk: withdraw, and say
                # who still holds the simulator.
                if self._quit_req is req:
                    self._quit_req = None
                if self._stop:
                    return proto.error_reply(proto.E_SHUTTING_DOWN, proto.ERR_SHUTTING_DOWN)
                r = self._in_use_locked(self._non_terminal(), hd)
                r["error"] = (f"a chunk was still running after {QUIT_WAIT_S:.0f}s; "
                              + r["error"])
                return r
        return req.result or proto.error_reply(
            proto.E_INTERNAL, "closing the simulator did not report back")

    def _serve_quit(self) -> None:
        """Make the close a QUIT asked for. Scheduler thread, at a boundary, so
        nothing is in the session and no job can start in between: the check
        and the close are one step. The verdict is re-taken here, since jobs
        may have been submitted (or a hold set) since the QUIT arrived."""
        with self.cond:
            req = self._quit_req
            if req is None or req.taken:
                return
            req.taken = True
        h = self._current_hold()    # outside the lock: file I/O
        hd = h.to_dict() if h is not None else None
        result = None
        with self.cond:
            live = self._non_terminal()
            cancelled = []
            if h is None and live:
                if not req.force:
                    result = self._in_use_locked(live, hd)
                else:
                    for j in live:
                        j.error = QUIT_FORCED
                        j.error_code = proto.E_SIM_QUIT
                        # _finish schedules the seed owner's restore, as a CANCEL does.
                        self._finish(j, JobState.CANCELLED)
                        cancelled.append(j.id)
                    log.info("sim quit --force cancelled %s", ", ".join(cancelled))
            if result is None:
                # The app is gone: no job may take the warm path on it (a paused
                # one reloads on resume, as after any hold).
                self._load_gen += 1
                self.session.current = None
            self.cond.notify_all()
        if result is None:
            r = self._quit_session("for `ciqkit sim quit`")
            if proto.error_code(r) is None and r.get("ok") is False:
                r = proto.error_reply(proto.E_INTERNAL,
                                      "the simulator is still running after the kill", **r)
            result = {**r, "cancelled": cancelled, "hold": hd}
        with self.cond:
            req.result = result
            if self._quit_req is req:
                self._quit_req = None
        req.done.set()

    def _end_hold(self) -> None:
        """The hold has lifted (resumed, or a timed pause ran out)."""
        log.info("user hold lifted; resuming the queue")
        with self.cond:
            self._held_key = None
            now = time.time()
            for j in self._non_terminal():
                j.thaw_aging(now)
            self._last_activity = now
            self.cond.notify_all()

    def _in_worker(self, fn, max_s: float):
        """Run one session call on a worker thread, bounded by ``max_s``.

        Returns ``(box, thread)``; ``box`` carries "r" on success or "e"/"tb"
        on failure, and a still-alive thread means the budget was blown. The
        caller decides what a timeout means -- every session call the scheduler
        makes goes through here so that no path can block it forever.

        BaseException, not Exception: the capture layer historically raised
        SystemExit, which must become a job failure, never a silently-dead
        thread mis-read as success.
        """
        box = {}

        def worker():
            try:
                box["r"] = fn()
            except BaseException as e:  # noqa: BLE001 -- see docstring
                box["e"] = e
                box["tb"] = traceback.format_exc()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(max_s)
        return box, t

    # ── PEEK: a passive look at the screen ─────────────────────────────────────
    def _serve_peek(self) -> None:
        """Make the passive grab a PEEK asked for. Scheduler thread, at a
        boundary only: the grab is a session call, so it runs on the bounded
        worker like every other, and never beside a chunk.

        Not counted as activity: a phone refreshing every 2 s must not keep an
        otherwise idle broker (and its `sim` lease logic) alive forever.
        """
        with self.cond:
            req = self._peek_req
            if req is None or req.taken:
                return
            if time.time() - req.created > PEEK_WAIT_S:
                # Every caller has already been answered from the cache.
                self._peek_req = None
                return
            req.taken = True
        box, t = self._in_worker(self._peek_grab, PEEK_MAX_S)
        with self.cond:
            if t.is_alive():
                # Still inside the session: same rule as a wedged chunk worker.
                # The loop reaps it before anything else touches the session
                # (and waits instead of restarting the simulator under a hold).
                self._zombie = t
                self._zombie_why = ("peek-timeout", "-",
                                    f"screen grab exceeded {PEEK_MAX_S:.0f}s")
                req.result = proto.error_reply(
                    proto.E_INTERNAL, f"the screen grab did not finish within {PEEK_MAX_S:.0f}s")
            elif "e" in box:
                log.warning("peek failed: %s", box["e"])
                req.result = proto.error_reply(proto.E_INTERNAL, f"peek failed: {box['e']}")
            else:
                raw, reason = box["r"]
                if raw is None:
                    req.result = proto.error_reply(
                        proto.E_NO_SIMULATOR, f"no simulator window to look at: {reason}",
                        reason=reason)
                else:
                    self._peek_cache = {"raw": raw, "views": {},
                                        "captured_at": time.time(), "source": "live"}
                    req.result = self._peek_cache
            self._peek_req = None
        req.done.set()

    def _peek_grab(self):
        """(raw window image | None, reason). On the worker thread.

        The cache keeps the raw grab, and only the latest one: each viewer's
        crop is cut from it on demand (:meth:`_view`), so a display
        viewer and a watch viewer share one grab."""
        return self.session.peek_raw()

    def _view(self, entry, crop: str):
        """``(PNG bytes, crop used)`` of a cache entry; cut and encoded once per
        crop. Pure CV on an image already in memory, run on the asking server
        thread without the lock: an entry is never changed once cached except
        for this memo, and two viewers racing for one crop only cut it twice."""
        views = entry["views"]
        if crop not in views:
            img, used = self.session.peek_view(entry["raw"], crop)
            views[crop] = (_png(img), used)
        return views[crop]

    def _job_frame_locked(self):
        """The session's own last frame, if newer than the cache, into the cache.

        Read while a chunk runs: no grab, only the frame the chunk's own capture
        left behind, kept raw; the crop is cut by the asker (:meth:`_view`)."""
        lf = getattr(self.session, "last_frame", None)
        cache = self._peek_cache
        if not lf or (cache and lf[1] <= cache["captured_at"]):
            return
        self._peek_cache = {"raw": lf[0], "views": {}, "captured_at": lf[1], "source": "job"}

    def _running_brief_locked(self):
        for j in self.jobs.values():
            if j.state == JobState.RUNNING:
                return {"id": j.id, "label": j.label, "app": j.app, "started": j.started,
                        "owner": j.owner, "client_pid": j.client_pid}
        return None

    def _peek(self, crop: str = "display") -> dict:
        """PEEK: never interrupts a chunk, never launches, focuses or clicks.

        A fresh cached frame is answered at once. Otherwise, at a boundary or
        idle (also under a user hold) the scheduler thread grabs once for every
        PEEK waiting; during a chunk the answer is the newest of the session's
        own last frame and the cache, marked ``stale`` with its age.
        """
        h = self._current_hold()    # outside the lock: file I/O
        req = None
        with self.cond:
            cache = self._peek_cache
            fresh = cache is not None and time.time() - cache["captured_at"] < PEEK_FRESH_S
            if not fresh and not (self._chunk_running or self._zombie is not None
                                  or self._stop):
                req = self._peek_req
                if req is None:
                    req = self._peek_req = _PeekRequest()
                    self.cond.notify_all()
        if req is not None:
            req.done.wait(PEEK_WAIT_S)
            r = req.result
            if r is not None and r.get("ok") is False:
                return {**r, "hold": h.to_dict() if h is not None else None}
        with self.cond:
            if req is not None and req.result is not None:
                entry, source = req.result, "live"
            else:
                if not fresh:
                    self._job_frame_locked()
                entry = self._peek_cache
                if entry is None:
                    return proto.error_reply(
                        proto.E_NO_FRAME, "a job is driving the simulator and no frame "
                        "has been captured yet; retry shortly",
                        running_job=self._running_brief_locked(),
                        hold=h.to_dict() if h is not None else None)
                source = "job" if entry["source"] == "job" else "cache"
            running = self._running_brief_locked()
        # Outside the lock: finding the watch is a detector run, and the
        # scheduler must not wait on a viewer's crop.
        try:
            png, used = self._view(entry, crop)
        except Exception as exc:
            log.exception("cropping or encoding a peek frame failed")
            return proto.error_reply(proto.E_INTERNAL, f"peek failed: {exc}",
                                     hold=h.to_dict() if h is not None else None)
        age = max(0.0, time.time() - entry["captured_at"])
        return {"ok": True, "png_b64": base64.b64encode(png).decode("ascii"),
                "crop": used,
                "captured_at": entry["captured_at"], "age_s": round(age, 2),
                "stale": age >= PEEK_FRESH_S, "source": source,
                "device_name": _device_name(entry["raw"]),
                "running_job": running, "hold": h.to_dict() if h is not None else None}

    # ── PEEK_HISTORY: the screens a job's captures produced ────────────────────
    def _history_offer(self, img, captured_at: float, force: bool = False) -> None:
        """The session's hook (``SimSession.on_frame``): a capture it just made.

        Runs on the chunk's worker thread, so it only decides and hands off;
        the hash and the PNG encode run on the encoder thread. Only frames
        of a job's chunk go in (not passive PEEK grabs, which a viewer
        records itself): every one, each at most once (``force`` is the frame
        a chunk ended on, :meth:`_timed_chunk`, which may repeat the last
        capture's time). Never raises."""
        try:
            job_id = self._timing_job
            if job_id is None or img is None:
                return
            with self._history_lock:
                last = self._history_last_offer
                if captured_at <= last:
                    return
                self._history_last_offer = captured_at
                q = self._history_q
                if q is None:
                    q = self._history_q = queue.Queue(maxsize=HISTORY_QUEUE_MAX)
                    threading.Thread(target=self._history_encoder, args=(q,),
                                     name="peek-history", daemon=True).start()
            job = self.jobs.get(job_id)
            label = (job.label or job.app) if job is not None else ""
            app = os.path.basename(str(job.app or "").rstrip("/\\")) if job is not None else ""
            q.put_nowait((img, captured_at, job_id, str(label)[:HISTORY_LABEL_MAX],
                          app[:HISTORY_LABEL_MAX]))
        except queue.Full:
            pass    # the encoder is behind: this frame is skipped, not waited for
        except Exception:
            log.debug("peek history offer failed", exc_info=True)

    def _history_encoder(self, q) -> None:
        while True:
            item = q.get()
            try:
                self._history_add(*item)
            except Exception:
                log.debug("peek history encode failed", exc_info=True)

    def _history_add(self, img, captured_at: float, job: str, label: str,
                     app: str = "") -> bool:
        """Append one frame to the ring: skipped when identical to the newest
        one (or not newer), then trimmed to HISTORY_MAX_FRAMES and
        HISTORY_MAX_BYTES, oldest out. Kept as the raw window grab in PNG,
        so each crop is cut on demand like a PEEK view. True when added."""
        digest = hashlib.blake2b(f"{img.mode}{img.size}".encode() + img.tobytes(),
                                 digest_size=16).digest()
        with self._history_lock:
            if self._history and self._history[-1]["hash"] == digest:
                return False
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        png = buf.getvalue()
        entry = {"png": png, "views": {}, "captured_at": float(captured_at), "job": job,
                 "label": label, "app": app, "device": _device_name(img), "hash": digest,
                 "size": len(png)}
        with self._history_lock:
            ring = self._history
            if ring and (ring[-1]["hash"] == digest
                         or captured_at <= ring[-1]["captured_at"]):
                return False
            ring.append(entry)
            self._history_trim_locked()
        return True

    def _history_trim_locked(self) -> None:
        ring = self._history
        total = sum(e["size"] for e in ring)
        while ring and (len(ring) > HISTORY_MAX_FRAMES or total > HISTORY_MAX_BYTES):
            total -= ring.pop(0)["size"]

    def _history_view(self, entry, crop: str):
        """``(PNG bytes, crop used)`` of a ring entry, cut once per crop."""
        with self._history_lock:
            hit = entry["views"].get(crop)
        if hit is not None:
            return hit
        from PIL import Image
        img = Image.open(io.BytesIO(entry["png"]))
        img.load()
        if entry.get("device"):
            img.info["ciq_device_name"] = entry["device"]
        view, used = self.session.peek_view(img, crop)
        hit = (_png(view), used)
        with self._history_lock:
            if crop not in entry["views"]:
                entry["views"][crop] = hit
                entry["size"] += len(hit[0])
                if any(e is entry for e in self._history):
                    self._history_trim_locked()
        return hit

    def _peek_history(self, since: float, crop: str = "display",
                      max_n: int = HISTORY_MAX_REPLY) -> dict:
        """PEEK_HISTORY: ring frames captured strictly after ``since``, oldest
        first, at most ``max_n``. Reads memory only: never focuses, clicks or
        launches, so it is answered during a user hold and during a chunk."""
        with self._history_lock:
            picked = [e for e in self._history if e["captured_at"] > since][:max_n]
        frames = []
        for e in picked:
            try:
                png, used = self._history_view(e, crop)
            except Exception:
                log.exception("cropping a peek history frame failed")
                continue
            frames.append({"png_b64": base64.b64encode(png).decode("ascii"),
                           "captured_at": e["captured_at"], "job": e["job"],
                           "label": e["label"], "app": e["app"],
                           "device_name": e["device"], "crop": used})
        return {"ok": True, "frames": frames}

    def _timed_chunk(self, job: Job, chunk: Chunk):
        """_run_chunk plus one grep-friendly INFO line of timing per chunk.

        Never raises on its own account: timing is a diagnostic. `_timing`
        is replaced per chunk, so a zombie worker that outlives its chunk
        writes into a dict nobody reads any more."""
        ix = job.chunk_ix
        tm = self._timing = {}
        self._timing_job = job.id
        # The session's restarts during this chunk (SimSession.restart): a
        # fresh list per chunk, so the chunk's result carries its own.
        restarts: list = []
        try:
            self.session.restart_job = job.id
            self.session.restart_log = restarts
        except Exception:
            pass    # S110: a session without the bookkeeping just reports none
        t0 = time.monotonic()
        with self.cond:
            self._tick_lanes_locked()
            self._lane_job = job.id
        try:
            self._run_chunk(job, chunk)
        finally:
            secs = time.monotonic() - t0
            # The screen the chunk ended on goes into the history even inside
            # the gap: it is the one a viewer most wants to go back to.
            lf = getattr(self.session, "last_frame", None)
            if lf:
                self._history_offer(lf[0], lf[1], force=True)
            try:
                with self.cond:
                    self._tick_lanes_locked()
                    self._lane_job = None
                    ok = job.chunk_ix > ix and job.state != JobState.FAILED
                    job.run_s += secs
                    extra = {k: round(v, 1) for k, v in tm.items()}
                    if ok and job.results:
                        job.results[-1]["secs"] = round(secs, 1)
                        job.results[-1].update(extra)
                        if restarts:
                            job.results[-1]["restarts"] = list(restarts)
                log.info("chunk done job=%s ix=%d kind=%s ok=%s secs=%.1f%s",
                         job.id, ix, chunk.kind, str(ok).lower(), secs,
                         "".join(f" {k}={v:.1f}" for k, v in tm.items()))
                with self.cond:
                    self._timing_job = None
                    if job.state in TERMINAL:
                        self._log_job_done(job)
            except Exception:
                log.debug("chunk timing failed", exc_info=True)

    def _run_chunk(self, job: Job, chunk: Chunk):
        handle = _compat.TreeHandle()
        with self.cond:
            self._lane_builds.add(handle)
        try:
            box, t = self._in_worker(lambda: self._dispatch(job, chunk, handle),
                                     chunk.max_s)
            # One reading of the worker's liveness for every decision, taken
            # BEFORE the kill below (which may let the worker end at once). Read
            # twice, a SEED worker finishing between the reads was both
            # recorded as the live owner and had its restore scheduled -- the
            # next loop round then restored the patch out from under the job
            # that still needs it.
            alive = t.is_alive()
            if alive:
                # Abandoned on timeout: a build still running would go on
                # writing the tree's bin/ beside whatever runs next (the
                # zombie restart only unblocks GUI calls). Kill its tree; the
                # worker's build call then returns with an error.
                handle.kill()
        finally:
            with self.cond:
                self._lane_builds.discard(handle)
        self._finish_chunk(job, chunk, box, t, alive)

    def _finish_chunk(self, job: Job, chunk: Chunk, box: dict, t, alive: bool):
        # A chunk the user's hold interrupted is not a failure. The gesture and
        # lease layers raise SimulatorHeld, possibly wrapped in a SimError; but a
        # session step may also have swallowed it and failed on what it saw
        # next (the screen did not change, the window went away). So any error
        # while a hold is active counts as the hold's doing. Read here, outside
        # the lock: it is file I/O.
        held = None
        if not alive and "e" in box:
            held = _held_cause(box["e"]) or self._current_hold()
        elif not alive and chunk.kind == ChunkKind.TEST_BATCH:
            # run_tests has no hold check of its own: a suite that came back
            # not-ok while a hold is active was the user's interference.
            r = box.get("r")
            if not isinstance(r, dict) or not r.get("ok"):
                held = self._current_hold()
        elif alive:
            # Out of time under a hold that began mid-chunk: the verify polls
            # that used to run to the end of max_s were the hold's doing.
            held = self._current_hold()
        with self.cond:
            self._last_activity = time.time()
            if chunk.kind in (ChunkKind.LOAD, ChunkKind.TEST_BATCH):
                # Whatever the outcome -- a failed or timed-out push may still
                # have replaced the running app.
                self._load_gen += 1
            if chunk.kind == ChunkKind.SEED and self._seed_job_id is None:
                # Whatever the outcome -- a SEED that timed out, was cancelled
                # in flight or raised part-way may still have patched the tree,
                # and then nobody is recorded as its owner. Remember WHICH
                # tree, so _blocked_by_seed can hold back builds of it (and only
                # it) until the restore has really run. Never overwritten while
                # another job owns a live seed: that is its tree, not ours.
                self._seed_app_dir = _realdir((chunk.args or {}).get("app_dir"))
                if alive or job.state in TERMINAL or "e" in box:
                    # It will not be recorded as the owner below, so nobody's
                    # _finish restores it: schedule the restore here, where the
                    # patch came from. (The gate kept every other SEED out
                    # while this ran, so no live owner's patch is in the way.)
                    self._restore_pending = True
            if alive:
                # Hard timeout. The worker is still inside SimSession calls, so
                # it cannot simply be abandoned: starting the next job's chunk
                # now would put two threads on the GUI at once. Hand it to the
                # scheduler loop, which restarts the sim to unblock it and waits
                # for it to die before running anything else.
                self._zombie = t
                self._zombie_why = ("chunk-timeout", job.id,
                                    f"chunk {job.chunk_ix} ({chunk.kind}) exceeded "
                                    f"max_s={chunk.max_s:.0f}")
                # Its restore, if it owns a seed, is only scheduled (_finish):
                # the loop reaps this worker before it drains the flag.
                if held is not None and job.state not in TERMINAL:
                    # Not the chunk's fault: kept, and run again after the resume.
                    log.info("job %s: chunk %d (%s) timed out under the user hold; "
                             "kept", job.id, job.chunk_ix, chunk.kind)
                    job.state = JobState.PAUSED
                    job.mark_waiting()
                    self._load_gen += 1
                    self.session.current = None
                else:
                    self._fail(job, f"chunk '{chunk.kind}' exceeded max_s={chunk.max_s}s")
                self.cond.notify_all()
                return
            if job.state in TERMINAL:
                # Cancelled while this chunk was in flight. The chunk boundary
                # is the only preemption point, so it ran to completion — but
                # its result is discarded and the job stops here, keeping the
                # state the cancel gave it.
                self._finish(job, job.state)
                self.cond.notify_all()
                return
            if held is not None:
                # Back to waiting, chunk_ix unchanged: the chunk runs again after
                # the resume. The bump makes it -- and every other job -- rewind
                # to its own LOAD first, since the user had the simulator and a
                # half-done gesture left it who knows where.
                log.info("job %s: chunk %d (%s) interrupted by the user hold",
                         job.id, job.chunk_ix, chunk.kind)
                job.state = JobState.PAUSED
                job.mark_waiting()
                self._load_gen += 1
                # What the interrupted chunk left on the simulator is not
                # anyone's app; a not-yet-loaded job's unforced LOAD must push
                # rather than take the session's warm path on a stale `current`.
                self.session.current = None
                self.cond.notify_all()
                return
            if "e" in box:
                self._fail(job, f"{chunk.kind}: {box['e']}")
                self.cond.notify_all()
                return
            # Seed ownership is recorded HERE, not in _dispatch: _dispatch runs
            # on the worker thread, and a SEED that only lands after its chunk
            # timed out would otherwise name a job that is already dead as the
            # owner -- an owner whose _finish has been and gone, so nothing
            # would ever restore the patch again. Recorded on this thread, an
            # unowned patch gets its restore scheduled above instead.
            if chunk.kind == ChunkKind.SEED:
                self._seed_job_id = job.id
                self._seed_app_dir = _realdir((chunk.args or {}).get("app_dir"))
            elif chunk.kind == ChunkKind.RESTORE:
                self._clear_seed_locked()
            elif chunk.kind == ChunkKind.LOAD:
                self._job_load_gen[job.id] = self._load_gen
            job.results.append({"kind": chunk.kind, "result": box.get("r")})
            job.chunk_ix += 1
            self._tot["chunks_done"] += 1
            if chunk.kind == ChunkKind.TEST_BATCH:
                # A test run that did not come back green is a failed job. The
                # chunk "ran", but an unreachable simulator, zero tests or a
                # failing suite reported as state=done / ok=true is a lie.
                res = box.get("r")
                if not isinstance(res, dict) or not res.get("ok"):
                    why = res.get("reason") if isinstance(res, dict) else None
                    self._fail(job, "tests did not pass: "
                               + (why or "failures or no result"))
                    self.cond.notify_all()
                    return
            if job.chunk_ix >= len(job.chunks):
                self._finish(job, JobState.DONE)
            self.cond.notify_all()

    # ── chunk dispatch ────────────────────────────────────────────────────────
    def _dispatch(self, job: Job, chunk: Chunk,
                  build_handle: _compat.TreeHandle | None = None):
        # Optional arguments are passed only when the chunk carries them, so a
        # default lives in exactly one place -- the SimSession signature -- and
        # cannot drift from a fallback copied in here. Each kind still names
        # what it forwards: a stray key from the wire is dropped, not splatted
        # into a session call. (refocus_every is deliberately local-only.)
        #
        # Runs on the worker thread, so it must not write into the job: a
        # chunk that outlives its budget would keep mutating a job the
        # scheduler has already failed and moved past.
        a = chunk.args or {}
        s = self.session
        k = chunk.kind
        # The chunk's max_s is one budget for everything this chunk calls; see
        # BUDGET_MARGIN_S for why no call may be handed all of it.
        t0 = time.monotonic()
        tm = self._timing       # this chunk's own dict; see _timed_chunk

        def left() -> float:
            return max(1.0, chunk.max_s - (time.monotonic() - t0) - BUDGET_MARGIN_S)

        if k == ChunkKind.ENSURE:
            return s.ensure(a.get("project", "."))
        if k == ChunkKind.SEED:
            # The tree lock too: no build of this tree may be between writing
            # bin/ and copying out of it while the source is patched.
            with self._tree_locked(a["app_dir"], left()):
                return s.seed(a["app_dir"], a.get("consts"), a.get("patches"),
                              **_given(a, "force"))
        if k == ChunkKind.RESTORE:
            return s.restore()
        if k == ChunkKind.LOAD:
            prg = a.get("prg")
            project = a.get("project")
            built = False
            origin = origin_git = None
            with self.cond:
                rec = self._prebuild_for(job, job.chunk_ix)
            if rec is not None and not prg and a.get("app_dir"):
                # Built off the lane (_prebuild_run) and copied into this job's
                # private dir. A rewind pushes the same copy: it is this job's
                # own build of the code as it was when the job was admitted,
                # and nobody else writes there -- unlike bin/NAME.prg.
                if rec.state == pb.FAILED:
                    raise rec.error     # as an in-lane build failure would
                if rec.state != pb.OK:  # _waits_on_build keeps this from running
                    raise SimError("internal: LOAD ran before its build finished")
                prg = rec.prg
                # Where it was built, in the checkout: the storage journal's git
                # provenance (sha, dirty) and its "prg" come from there, not
                # from the private copy, which is not in git and is gone once
                # the job is.
                origin, origin_git = rec.origin, rec.origin_git
                built = True
                if not rec.reported:
                    # Once per build: a rewind re-pushes the same copy and
                    # builds nothing, so it must not count the build again
                    # (scripts/chunk_times.py sums prebuild_s).
                    tm["prebuild_s"] = rec.secs
                    rec.reported = True
                # The copy does not live in the project, so name it: the
                # loaded-app key and the simulator's project root otherwise
                # derive from the .prg's directory.
                project = project or a["app_dir"]
            elif not prg and a.get("app_dir"):
                # Built afresh every time this chunk runs, a rewind included.
                # The output path (bin/NAME.prg) is the same for every device,
                # seed and job, so a path remembered from an earlier run names
                # whatever was built there LAST -- possibly another job's
                # device, or its seeded tree -- and pushing it reports that
                # build as this job's verified screen.
                with self._tree_locked(a["app_dir"], left()):
                    prg = s.build(a["app_dir"], a.get("device", job.device),
                                  timeout_s=left(), tree_handle=build_handle)
                built = True
                tm["build_s"] = time.monotonic() - t0
            # A freshly-built prg must be pushed even if the same app is "warm":
            # warm-skip is keyed on the checkout + device, not the build, so it
            # would otherwise show whatever build of this checkout was pushed
            # last (another job's, or another device's). A prebuilt copy is a
            # fresh build of this job's just the same.
            t1 = time.monotonic()
            try:
                return s.load(job.app, prg, a.get("device", job.device),
                              project=project,
                              anchor=a.get("anchor"),
                              # A fresh build is always pushed (see above); else
                              # the chunk's own force, else the session default.
                              **({"force": True} if built else _given(a, "force")),
                              **({"storage_start": a["storage"]} if "storage" in a
                                 else {}),
                              **({"origin": origin} if origin else {}),
                              **({"origin_git": origin_git} if origin_git is not None
                                 else {}),
                              **_given(a, "fit"))
            finally:
                tm["load_s"] = time.monotonic() - t1
        if k == ChunkKind.ACT:
            return s.act(**_given(a, "kind", "x", "y", "direction", "key", "confirm",
                                  "anchor", "retries", "hold", "path", "repeat",
                                  "gap_s"),
                         **({"swipe": sw} if a.get("kind") == "swipe"
                            and (sw := proto.swipe_spec(a)) else {}),
                         # `id` canonical, `button` alias: proto.button_id.
                         **({"button": b} if (b := proto.button_id(a)) else {}),
                         **({"state": a.get("state", a.get("value"))}
                            if a.get("kind") in ("phone", "language") else {}))
        if k == ChunkKind.SHOT:
            return s.shot(a["name"],
                          **_given(a, "crop", "frame", "anchor", "out_dir",
                                   "settle_s", "marker", "marker_timeout_s",
                                   "marker_regex"))
        if k == ChunkKind.RECORD:
            return s.record(a["name"],
                            **_given(a, "duration_s", "interval_ms", "crop",
                                     "frame", "out_dir", "settle_s",
                                     "keep_frames", "sheet_cols", "max_frames",
                                     "playback_ms"))
        if k == ChunkKind.REACH:
            return s.reach(a.get("steps", []), **_given(a, "anchor", "screen"))
        if k == ChunkKind.TEST_BATCH:
            prg = a.get("prg")
            if not prg and a.get("app_dir"):
                # In the lane, like a seeded LOAD (not prebuilt: the run that
                # follows needs the simulator anyway). tests=True selects the
                # `monkeyc -t` variant; bin/NAME-test.prg, but still this
                # tree's bin/, hence the tree lock.
                with self._tree_locked(a["app_dir"], left()):
                    prg = s.build(a["app_dir"], a.get("device", job.device),
                                  timeout_s=left(), tests=True,
                                  tree_handle=build_handle)
            # What the build left over, not max_s afresh: handing both calls
            # the whole budget let build + tests run up to twice max_s, so any
            # run needing more than max_s in total hit the zombie path and a
            # simulator restart instead of failing as a test timeout. run_tests
            # spends it as one deadline (ensure, port wait, retry included).
            return s.run_tests(prg, a.get("device", job.device),
                               timeout_s=left())
        raise SimError(f"unknown chunk kind {k}")

    # ── resume: rewind to the job's own LOAD ──────────────────────────────────
    def _reload_ix(self, job: Job) -> int | None:
        """Index of this job's last LOAD if its app is no longer up, else None.

        The "is it already loaded?" test is keyed on the LOAD chunk's own
        project path, not on ``job.app`` -- which is only the project
        directory's BASENAME, and therefore identical across two git worktrees
        of the same repo. Comparing basenames let a job decide someone else's
        checkout was its own app and skip the reload, then screenshot the
        other build and report it verified.

        Even the full path is not enough on its own: it names the checkout, not
        the BUILD. Two jobs on one project (one seeded, one not; or a pre-built
        .prg against a fresh build) share the key, so after the other one
        pushed, "the right app is loaded" was true and this job shot the other
        job's build.

        Hence the load generation, and nothing else: every push bumps it, so
        "unchanged since my own LOAD, and the simulator not restarted since"
        means the app up is the one this job pushed. No key is recomputed
        here. Comparing one against the key the session stored made the two
        derivations a contract -- and they disagreed (a chunk with ``app_dir``
        but no ``project``, a build that writes outside ``bin/``), so the job
        found its own fresh LOAD "not loaded" and rewound to it forever.
        """
        for i in range(min(job.chunk_ix, len(job.chunks)) - 1, -1, -1):
            if job.chunks[i].kind != ChunkKind.LOAD:
                continue
            if (self._job_load_gen.get(job.id) == self._load_gen
                    and self.session.current is not None):
                return None
            return i
        return None   # job never loaded an app yet; nothing to restore

    def _rewind_ix(self, job: Job) -> int:
        """Index of the chunk ``job`` will actually run next."""
        if job.chunks[job.chunk_ix].kind in SCREEN_KINDS:
            ix = self._reload_ix(job)
            if ix is not None:
                return ix
        return job.chunk_ix

    def _rewind_locked(self, job: Job) -> None:
        """Before a screen-touching chunk, rewind to the job's LOAD if another
        job pushed since -- and re-run everything from there.

        Re-pushing the app alone is not a resume. It starts on its first
        screen with fresh storage, so a job preempted between REACH and SHOT
        came back, skipped the navigation it had already "done", and saved the
        start screen under the target screen's name. Rewinding replays LOAD
        and every gesture after it as ordinary chunks: each with its own
        budget, its own preemption point and the one settlement path in
        _run_chunk -- and it is the LOAD, not a hidden pre-step, that
        _blocked_by_seed sees and holds back while another job's seed is live.

        Caller holds the lock; the scheduler thread is the only writer of
        chunk_ix, so this cannot race a chunk in flight.
        """
        ix = self._rewind_ix(job)
        if ix == job.chunk_ix:
            return
        log.info("job %s: its app was replaced while it was paused; rewinding "
                 "from chunk %d to its LOAD (chunk %d)", job.id, job.chunk_ix, ix)
        load = job.chunks[ix]
        # Forced: the session's own warm-skip keys on the same checkout path,
        # so it would decline to push over another job's build of this project
        # -- the very case that brought us here.
        job.chunks[ix] = dataclasses.replace(
            load, args={**(load.args or {}), "force": True})
        job.chunk_ix = ix
        job.rewinds += 1
        # One result per finished chunk; the rewound ones will report again.
        del job.results[ix:]

    # ── terminal transitions ──────────────────────────────────────────────────
    def _log_job_done(self, job: Job) -> None:
        total = (job.finished or time.time()) - job.created
        log.info("job done job=%s state=%s total_s=%.1f run_s=%.1f wait_s=%.1f "
                 "rewinds=%d chunks=%d", job.id, job.state, total, job.run_s,
                 max(0.0, total - job.run_s), job.rewinds, len(job.chunks))

    def _fail(self, job: Job, reason: str):
        job.error = reason
        self._finish(job, JobState.FAILED)

    def _finish(self, job: Job, state: str):
        """Caller holds the lock. Never touches the session."""
        # A job that is already terminal keeps the state it was given. Without
        # this, cancelling a job whose last chunk is in flight reports back as
        # DONE — a cancel the user watched succeed, contradicted by the result.
        if job.state not in TERMINAL:
            job.state = state
            job.finished = time.time()
            self._count_terminal_locked(state)
            # A job whose chunk is in flight is logged when that chunk's time
            # is in (_timed_chunk), so run_s covers its last chunk too.
            if self._timing_job != job.id:
                self._log_job_done(job)
        # Safety net: never leave a SEED_* patch behind. Only the job that
        # applied the patch may undo it — restoring here unconditionally would
        # rip an active seed out from under a *different* job that is merely
        # paused between chunks, and its next build would come out unseeded.
        # An unowned patch (_seed_job_id None) is not this job's either: its
        # restore was scheduled where it was applied (_run_chunk), and with
        # the owner-less gate every job it holds back is failed through here --
        # restoring per failed job ran them back to back, ignoring the backoff.
        #
        # Scheduled, never run inline: the caller holds the lock, and a
        # restore under it (up to ZOMBIE_GRACE_S) blocked every STATUS, CANCEL
        # and WAIT past the client's timeout. _restore_if_pending runs it at
        # the top of the next loop round, outside the lock, after reaping a
        # timed-out worker that may still be inside the session; meanwhile the
        # raised flag keeps the gate up.
        if self._seed_job_id is not None and self._seed_job_id == job.id:
            self._restore_pending = True
        if self._last_job_id == job.id:
            self._last_job_id = None
        self._job_load_gen.pop(job.id, None)

    def _restore_now(self):
        """Undo the active seed. Scheduler thread only, WITHOUT the lock (via
        _restore_if_pending): a restore can take up to ZOMBIE_GRACE_S, and every
        op handler needs the lock -- held across it, STATUS, CANCEL and WAIT
        outwaited the client's cheap-RPC timeout. Releasing it is safe because
        only this thread runs chunks or touches the session, and
        _restore_pending stays raised until the restore has succeeded, so the
        seed gate is up throughout. Idempotent.

        Bounded like every other session call the scheduler makes: a restore
        is file writes plus a `git diff`, but on a hung network share or a
        wedged git it would otherwise block the scheduler thread -- the broker
        then accepts jobs it never runs. A restore still running after
        ZOMBIE_GRACE_S stops the broker, as a wedged chunk worker does: the
        worker is inside the session, so nothing else may be started beside it.
        """
        if self._restore_wedged is not None:
            # One is still stuck inside the session and the broker is stopping;
            # a second restore beside it could interleave their file writes.
            return
        box, t = self._in_worker(self.session.restore, ZOMBIE_GRACE_S)
        if t.is_alive():
            log.error("restoring a seeded file is still running after %.0fs; "
                      "stopping the broker rather than run beside it",
                      ZOMBIE_GRACE_S)
            self._restore_wedged = t
            with self.cond:
                self._restore_pending = True    # the gate stays up until exit
            self._fail_live(
                f"restoring a seeded file did not finish within "
                f"{ZOMBIE_GRACE_S:.0f}s, so the broker stopped rather than run "
                f"another job beside it. Run `ciqkit sim restore` (it replays "
                f"the seed journal), then re-submit.")
            return
        if "e" in box:
            e = box["e"]
            if not isinstance(e, Exception):
                raise e     # SystemExit & co. stay fatal, as on this thread before
            # The patch is still in the tree (the session keeps its backup), so
            # the seed gate must stay up: clearing it here let the next job
            # build the seeded source and report the result as verified.
            # Re-raising the flag is also the retry -- the scheduler loop
            # drains it again, after a backoff, while the owner is terminal
            # and no _finish of the owner will come round again.
            # Full traceback once; the retries would fill brokerd.log with
            # the same one.
            first = self._restore_failures == 0
            if first:
                log.error("restoring a seeded file failed; will retry\n%s",
                          box.get("tb", ""))
            else:
                log.warning("restoring a seeded file failed again: %s", e)
            with self.cond:
                now = time.monotonic()
                if self._restore_failing_since is None:
                    self._restore_failing_since = now
                self._restore_failures += 1
                self._restore_error = f"{type(e).__name__}: {e}"
                self._restore_pending = True
                # Exponential backoff: back-to-back retries cannot outlast a
                # transient cause, they only use up the give-up window.
                delay = min(RESTORE_RETRY_MAX_S,
                            RESTORE_RETRY_MIN_S * 2 ** min(self._restore_failures - 1, 16))
                self._restore_next_at = now + delay
            return
        with self.cond:
            self._clear_seed_locked()
            self.cond.notify_all()

    def _clear_seed_locked(self):
        """The patch is out of the tree: drop the seed and everything that
        tracks its restore, together. Clearing the seed alone left
        _restore_pending raised with no tree named, which gates EVERY build --
        and a failure clock past RESTORE_GIVE_UP_S then failed those jobs as
        "could not be restored after 0 attempts". Caller holds the lock."""
        self._seed_job_id = None
        self._seed_app_dir = None
        self._restore_pending = False
        self._restore_failures = 0
        self._restore_error = ""
        self._restore_failing_since = None
        self._restore_next_at = 0.0

    def _restore_gave_up(self) -> bool:
        """Has the restore been failing for longer than RESTORE_GIVE_UP_S?"""
        return (self._restore_failing_since is not None
                and time.monotonic() - self._restore_failing_since >= RESTORE_GIVE_UP_S)

    def _fail_seed_gated_locked(self):
        """Fail the jobs a restore that keeps failing holds back.

        The gate must stay up (the patch is still in the tree), but queueing
        behind it for ever left every seeding or building job QUEUED with no
        word on why. Once restores have been failing for RESTORE_GIVE_UP_S they
        fail with the restore error; the retries go on, and a later job is
        judged afresh. Caller holds the lock.
        """
        if not self._restore_pending or not self._restore_gave_up():
            return
        failed = False
        for j in list(self.jobs.values()):
            if (j.state not in TERMINAL and j.chunk_ix < len(j.chunks)
                    and self._blocked_by_seed(j)):
                self._fail(j, f"a seeded file could not be restored after "
                              f"{self._restore_failures} attempts over "
                              f"{RESTORE_GIVE_UP_S:.0f}s "
                              f"({self._restore_error}); fix the file (the broker keeps "
                              "retrying), or run `ciqkit sim shutdown` and then "
                              "`ciqkit sim restore`, which replays the seed journal")
                failed = True
        if failed:
            self.cond.notify_all()

    def _restore_retry_in(self) -> float | None:
        """Seconds until a pending restore is due again; None if none is
        pending. Caller holds the lock. The idle wait is capped by it so a
        backed-off retry runs on time instead of at the next 5 s tick."""
        if not self._restore_pending:
            return None
        return max(0.0, self._restore_next_at - time.monotonic())

    def _capped_by_restore(self, wait: float) -> float:
        """``wait``, shortened so a backed-off restore retry is not late.
        Caller holds the lock."""
        due = self._restore_retry_in()
        return wait if due is None else min(wait, max(0.05, due))

    def _restore_if_pending(self):
        """Honour a restore a CANCEL asked for, or retry one that failed.

        The CANCEL handler runs on a server thread, which must never touch the
        session, so it only raises the flag; the actual restore happens here.
        Without it a job cancelled after its SEED chunk leaves the user's source
        patched until some *other* job happens to finish. A retry waits out its
        backoff: this returns at once until then, so the loop keeps scheduling
        work the stuck seed does not gate. The flag is left raised while the
        restore runs: _restore_now clears it with the seed on success, and a
        failure keeps it.
        """
        with self.cond:
            if not self._restore_pending:
                return
            if time.monotonic() < self._restore_next_at:
                return
        self._restore_now()

    def _reap_zombie(self):
        """Wait for a timed-out chunk's worker thread to actually stop.

        A chunk that blew through max_s left its worker running inside
        SimSession calls. Running the next chunk while it is alive breaks the
        single-actor invariant the whole design rests on -- and it happens
        exactly when the simulator is already misbehaving, which is the worst
        moment to add a second driver. Restarting the sim is what unblocks a
        worker wedged in a GUI or subprocess call, so do that, then wait for it,
        bounded.
        """
        t = self._zombie
        if t is None:
            return
        self._zombie = None
        if not t.is_alive():
            return
        if self._current_hold() is not None:
            # Killing the simulator under the person who holds it is not ours
            # to do. The worker's next gesture or capture raises SimulatorHeld;
            # wait for that, bounded below like any other zombie.
            log.warning("a chunk timed out under a user hold and its worker is "
                        "still running; waiting for it instead of restarting "
                        "the simulator")
        else:
            self._restart_for_zombie(t)
            if self._stop:
                return
        self._join_zombie(t)

    def _restart_for_zombie(self, t) -> None:
        log.warning("a chunk timed out and its worker is still running; "
                    "restarting the simulator to unblock it")
        # On a worker of its own, bounded like every other session call: a
        # restart that hangs (a simulator that will not die, a stuck relaunch)
        # used to block this thread for good -- a broker that accepts jobs and
        # never runs them. A restart still running after the grace is a second
        # wedged thread in the session, so it ends the broker like the first.
        reason, jid, detail = self._zombie_why
        rbox, rt = self._in_worker(
            lambda: self.session.restart(reason, detail=detail, job=jid),
            ZOMBIE_GRACE_S)
        if rt.is_alive():
            log.error("restarting the simulator to free a timed-out worker is "
                      "itself still running after %.0fs; stopping the broker",
                      ZOMBIE_GRACE_S)
            self._fail_live(
                f"a chunk timed out and the simulator restart meant to free it "
                f"did not finish within {ZOMBIE_GRACE_S:.0f}s, so the broker "
                f"stopped rather than drive the simulator from two threads. "
                f"Re-submit; a fresh broker starts on demand.")
            return
        if "e" in rbox:
            if not isinstance(rbox["e"], Exception):
                # SystemExit & co. stay fatal, as when this ran on this thread:
                # scheduler() turns them into "fail everything and stop".
                raise rbox["e"]
            log.error("restart while reaping a timed-out worker failed\n%s",
                      rbox.get("tb", ""))

    def _join_zombie(self, t) -> None:
        deadline = time.time() + ZOMBIE_GRACE_S
        while t.is_alive() and time.time() < deadline:
            t.join(1.0)
            with self.cond:
                # Reaping is work, not idleness -- don't let idle-exit fire.
                self._last_activity = time.time()
        if t.is_alive():
            # Nothing left to try: after a sim restart its handles are dead, so
            # the thread is stuck in something we cannot interrupt -- and Python
            # cannot kill a thread. This process can no longer promise a single
            # actor, so it must not run another chunk (nor release the `sim`
            # lease to a script while the worker may still be on the GUI).
            # Stop instead: process exit is what finally kills the worker, and
            # the next client command spawns a clean broker.
            log.error("a timed-out chunk's worker is STILL running after %.0fs; "
                      "stopping the broker rather than put a second driver on "
                      "the simulator", ZOMBIE_GRACE_S)
            self._fail_live(
                f"a timed-out chunk's worker could not be stopped within "
                f"{ZOMBIE_GRACE_S:.0f}s even after a simulator restart, so the "
                f"broker stopped rather than drive the simulator from two "
                f"threads. Re-submit; a fresh broker starts on demand.")

    def _reap_old_jobs_locked(self):
        """Drop long-finished jobs so the table does not grow without bound.

        The job table is in memory on purpose (no persistence), so a reaped job
        is simply gone -- which is fine, every command here is cheap to
        re-issue. The window is far longer than any client wait timeout, so a
        client waiting on a job cannot lose it out from under itself.
        """
        cutoff = time.time() - JOB_RETENTION_S
        stale = [jid for jid, j in self.jobs.items()
                 if j.state in TERMINAL and (j.finished or 0) < cutoff]
        for jid in stale:
            del self.jobs[jid]
            # A job cancelled while PAUSED never passes through _finish, so its
            # load generation would otherwise outlive the job forever.
            self._job_load_gen.pop(jid, None)

    # ── sim-lease busy/idle ────────────────────────────────────────────────────
    def _go_busy(self) -> str | None:
        """Take the machine-wide `sim` lease. Returns None on success, else why not.

        Scheduler thread only, and WITHOUT the broker lock held -- see the call
        site. Only the scheduler thread (and teardown) touches _sim_lease_cm.

        Failure is NOT survivable, which is a change: it used to log a warning
        and drive the simulator anyway. That quietly voided the contract the
        lease exists to provide -- "scripts that drive the simulator without
        going through the broker still serialise against it" -- at exactly the
        moment it mattered, because a timeout means someone else is holding it
        and is on the GUI right now. Two actors on one simulator is the single
        thing this design forbids, so a job that cannot take the lease fails
        and names the holder instead of racing them.

        The acquire already blocks for SIM_LEASE_TIMEOUT_S, so this is a
        bounded wait, not an instant refusal.
        """
        if self._sim_lease_cm is not None or leaselib is None:
            return None
        try:
            # Checked before the lease, though the loop top already did: the
            # acquire below may block for minutes, and a hold set just now must
            # not be answered with a lease failure.
            holdlib.check()
            # should_stop: a SHUTDOWN arriving mid-wait must not have to sit
            # out the rest of the timeout.
            cm = leaselib.lease("sim", timeout=SIM_LEASE_TIMEOUT_S,
                                meta={"who": "ciqsimd"},
                                should_stop=lambda: self._stop)
            cm.__enter__()
            self._sim_lease_cm = cm
            return None
        except Exception as e:  # noqa: BLE001 -- LeaseTimeout and friends
            self._sim_lease_cm = None
            if isinstance(e, holdlib.SimulatorHeld):
                # The user holds the simulator (leases.LeaseHeld is one too).
                # Failing the queue here is the very bug the hold exists to
                # avoid: the loop top parks it instead, keeping every job.
                log.info("not taking the 'sim' lease: %s", e)
                return None
            if self._current_hold() is not None:
                # The hold was set while the acquire waited (the user's own
                # script has the lease, and `ciqkit hold` came after we queued).
                # The timeout is then the hold's doing, not a lease failure:
                # park the queue instead of failing every job in it.
                log.info("not taking the 'sim' lease (%s): a user hold began "
                         "while waiting for it", e)
                return None
            holder = ""
            try:
                # status() is best-effort sidecar data: a list of every held
                # lease, so pick ours out of it.
                for h in leaselib.status():
                    if h.get("resource") == "sim" and h.get("alive"):
                        holder = (f" Held by pid {h.get('pid')}"
                                  f"{' (' + str(h['who']) + ')' if h.get('who') else ''}"
                                  f".")
                        break
            except Exception:
                pass
            log.warning("could not take the 'sim' lease: %s", e)
            return (f"could not take the machine-wide 'sim' lease within "
                    f"{SIM_LEASE_TIMEOUT_S:.0f}s, so something else is driving "
                    f"the simulator.{holder} Refusing to drive it at the same "
                    f"time -- wait for the other run to finish, or stop it. "
                    f"({e})")

    def _go_idle_locked(self):
        if self._sim_lease_cm is None:
            return
        try:
            self._sim_lease_cm.__exit__(None, None, None)
        except Exception:
            pass
        self._sim_lease_cm = None

    def _teardown(self):
        # Restore any active SEED_* patch before we go away, so a shutdown or a
        # SIGTERM (e.g. pkill) never leaves SEED_*=true / a stray source patch in
        # the tree. SIGKILL can't be caught — that still needs a manual revert.
        # Bounded, so a hung restore cannot keep a stopping daemon alive; and
        # skipped beside a restore already wedged in the session -- the seed
        # journal still holds the original for `ciqkit sim restore`.
        wedged = self._restore_wedged
        failed = ""
        if wedged is not None and wedged.is_alive():
            failed = "an earlier restore is still stuck"
        else:
            box, t = self._in_worker(self.session.restore, ZOMBIE_GRACE_S)
            if t.is_alive() or "e" in box:
                failed = "timed out" if t.is_alive() else f"failed: {box['e']}"
        if failed:
            log.error("restoring seeds at exit: %s; run `ciqkit sim restore` "
                      "to replay the seed journal", failed)
        with self.cond:
            if failed:
                # The patch may still be in the source: keep the seed state, so
                # a WAIT on its owner never reads ok=True, and say why.
                self._restore_abandoned = (
                    f"restoring it at broker exit {failed}; run `ciqkit sim restore`, "
                    "which replays the seed journal")
            else:
                self._clear_seed_locked()
            self._go_idle_locked()
            self.cond.notify_all()      # waiters re-judge now, not at their next poll
        self._stop_prebuilds()

    def _stop_prebuilds(self) -> None:
        """Kill every build in flight, drop every private copy; wait a bounded
        time for the pool.

        Killed, not left to its own timeout: run_killing_tree starts monkeyc
        in its own session / job object, so nothing else takes it down with
        the broker, and it would go on writing the checkout's bin/ after the
        daemon is gone (beside the next broker's build of the same tree). A
        pool thread still inside the call after PREBUILD_JOIN_S is a daemon;
        it removes its copy itself when it returns (discarded)."""
        with self.cond:
            handles = [r.handle for r in self._prebuilds.values()]
            # In-lane builds too (a teardown from a second signal can run
            # beside a chunk still building). Only the process tree is killed;
            # the session itself is never called from here.
            handles += list(self._lane_builds)
        for h in handles:
            h.kill()        # a build not started yet is killed as it starts
        if self._pool is not None:
            self._pool.stop(PREBUILD_JOIN_S)
        with self.cond:
            for rec in list(self._prebuilds.values()):
                self._drop_prebuild_locked(rec)

    # ── op handlers (called from server threads) ───────────────────────────────
    def handle(self, req: dict, client_pid: int | None = None) -> dict:
        """Answer one request. ``client_pid`` is the kernel's word for the
        process on the other end of the connection (None where the transport
        cannot tell); a SUBMIT records it on the job."""
        # Malformed requests answer "bad request: <what>" rather than the text
        # of whatever exception the missing key raised further down ("'list'
        # object has no attribute 'get'", "'job_id'"), which named no field.
        if not isinstance(req, dict):
            return _bad("the request must be a JSON object")
        op = req.get("op")
        if op in (Op.WAIT, Op.BUMP, Op.CANCEL) and not isinstance(req.get("job_id"), str):
            return _bad(f"{op} needs a string job_id")
        if op == Op.PING:
            # install/version let a client notice it is talking to a broker
            # started from another checkout (see `ciqkit doctor`).
            import ciqkit
            return {"ok": True, "pid": os.getpid(),
                    "uptime_s": time.time() - _START,
                    "version": ciqkit.__version__,
                    "install": os.path.dirname(os.path.abspath(ciqkit.__file__)),
                    "as_app": os.environ.get("CIQKIT_APP") == "1"}
        if op == Op.PEEK:
            crop = req.get("crop", "display")
            if crop not in proto.PEEK_CROPS:
                return _bad(f"peek crop must be one of {', '.join(proto.PEEK_CROPS)}")
            return self._peek(crop)
        if op == Op.PEEK_HISTORY:
            crop = req.get("crop", "display")
            if crop not in proto.PEEK_CROPS:
                return _bad(f"peek_history crop must be one of {', '.join(proto.PEEK_CROPS)}")
            since = req.get("since", 0.0)
            if isinstance(since, bool) or not isinstance(since, (int, float)) \
                    or not math.isfinite(since):
                return _bad("peek_history since must be a number (epoch seconds)")
            max_n = req.get("max", HISTORY_MAX_REPLY)
            if isinstance(max_n, bool) or not isinstance(max_n, int) \
                    or not 1 <= max_n <= HISTORY_MAX_REPLY:
                return _bad(f"peek_history max must be an integer 1..{HISTORY_MAX_REPLY}")
            return self._peek_history(float(since), crop, max_n)
        if op == Op.PREFLIGHT:
            # Answered here and not by the caller: macOS decides per responsible
            # process, and that is the broker's, not the asking terminal's.
            from . import preflight
            return preflight.report(request=req.get("request") is True)
        if op == Op.SUBMIT:
            if not isinstance(req.get("job"), dict):
                return _bad("submit needs a job object")
            job = Job.from_dict(req["job"])
            job.client_pid = client_pid
            _true_case.cache_clear()    # see _true_case: renames since are seen
            errs = proto.validate_job(job)
            if errs:
                return proto.error_reply(proto.E_INVALID,
                                         "invalid job: " + "; ".join(errs))
            h = self._current_hold()    # outside the lock: file I/O
            if h is not None and h.mode == "stop":
                # Stop means "drop it all": a job queued now would only sit
                # until the user starts again, which they did not ask for. A
                # pause, by contrast, keeps work -- new work included.
                return proto.error_reply(proto.E_USER_STOPPED, holdlib.describe(h),
                                         hold=h.to_dict())
            with self.cond:
                if self._stop:
                    # Told to stop, but the accept loop can still take
                    # connections for up to a second. A job accepted now would
                    # be dropped with the job table, and its WAIT would land on
                    # the next broker as "no such job". Refuse it so the client
                    # can resubmit there. Checked under the lock: idle-exit sets
                    # _stop under it, and a check before taking it let a submit
                    # slip into a broker that had already decided to exit.
                    return proto.error_reply(proto.E_SHUTTING_DOWN,
                                             proto.ERR_SHUTTING_DOWN)
                if job.id in self.jobs:
                    # The id is client-chosen. Accepting a duplicate replaced
                    # the live entry -- possibly a RUNNING job -- in the table.
                    return proto.error_reply(
                        proto.E_INVALID, f"a job with id {job.id} already exists")
                # The aging clock starts when WE accept the job. Job.from_dict
                # already refuses to read it from the wire; this is the second
                # half of the same rule, stated where the clock actually starts.
                job.waiting_since = None
                job.waited_total = 0.0
                job.mark_waiting()
                if h is not None:
                    job.freeze_aging()      # queued behind a pause: no aging
                self.jobs[job.id] = job
                self._last_activity = time.time()
                # Its build starts now, beside whatever the simulator runs.
                self._plan_prebuild_locked(job)
                self._start_prebuilds_locked()
                self.cond.notify_all()
            return {"ok": True, "job_id": job.id}
        if op == Op.WAIT:
            timeout_s = req.get("timeout_s", 600)
            # bool is an int subclass; True is not a timeout anyone meant.
            if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                    or not math.isfinite(timeout_s)):
                return _bad("wait timeout_s must be a finite number")
            on_hold = req.get("on_hold", "block")
            if on_hold not in ("block", "return"):
                return _bad('wait on_hold must be "block" or "return"')
            held_poll_s = req.get("held_poll_s", HELD_POLL_DEFAULT_S)
            if (isinstance(held_poll_s, bool) or not isinstance(held_poll_s, (int, float))
                    or not math.isfinite(held_poll_s)):
                return _bad("wait held_poll_s must be a finite number")
            # Clamped, not refused: a tiny value would spin the client, a huge
            # one outlast its socket read timeout -- either is the client's
            # tuning, not a malformed request.
            held_poll_s = min(HELD_POLL_MAX_S, max(HELD_POLL_MIN_S, float(held_poll_s)))
            return self._wait(req["job_id"], float(timeout_s),
                              on_hold=on_hold, held_poll_s=held_poll_s)
        if op == Op.STATUS:
            h = self._current_hold()    # outside the lock: file I/O
            headless = self._headless_registry()    # likewise: file I/O
            with self.lock:
                jobs = [self._job_brief(j, held=h is not None)
                        for j in self.jobs.values()]
                cur = self._last_job_id
                lanes, totals = self._lanes_locked(h, headless)
            # Read once: the scheduler thread reassigns session.current without
            # our lock (a restart sets it to None), so testing it and then
            # reading it again could land on None between the two and turn a
            # status call into "'NoneType' object is not iterable".
            loaded = self.session.current
            return {"ok": True, "jobs": jobs, "current": cur,
                    "loaded": list(loaded) if loaded else None,
                    "broker_uptime_s": round(time.time() - _START, 1),
                    "hold": h.to_dict() if h is not None else None,
                    "lanes": lanes, "totals": totals}
        if op == Op.BUMP:
            with self.cond:
                j = self.jobs.get(req["job_id"])
                if not j:
                    return proto.error_reply(proto.E_NO_SUCH_JOB, "no such job")
                prio = req.get("priority", int(proto.Priority.URGENT))
                if (e := proto.validate_priority(prio)) is not None:
                    return proto.error_reply(proto.E_INVALID, e)
                j.priority = prio
                self.cond.notify_all()
            return {"ok": True, "priority": j.priority}
        if op == Op.CANCEL:
            with self.cond:
                j = self.jobs.get(req["job_id"])
                if not j:
                    return proto.error_reply(proto.E_NO_SUCH_JOB, "no such job")
                if j.state not in TERMINAL:
                    j.state = JobState.CANCELLED
                    j.finished = time.time()
                    self._count_terminal_locked(JobState.CANCELLED)
                    # A chunk already in flight still runs to completion -- the
                    # chunk boundary is the only preemption point -- but no
                    # further chunk of this job will start. If it had seeded,
                    # ask the scheduler thread to put the source back; this
                    # thread must not touch the session itself.
                    if self._seed_job_id == j.id:
                        self._restore_pending = True
                self.cond.notify_all()
            return {"ok": True}
        if op == Op.QUIT:
            force = req.get("force", False)
            if not isinstance(force, bool):
                return _bad("quit force must be true or false")
            return self._quit(force)
        if op == Op.SHUTDOWN:
            # Queued and paused jobs will never run in this process: fail them
            # now, so their WAITs answer with a reason instead of a dropped
            # socket. The chunk in flight finishes (it is bounded by max_s and
            # the chunk boundary is the only safe stopping point); serve() then
            # waits for the scheduler before the process exits.
            self._fail_live(f"{proto.ERR_SHUTTING_DOWN}: the job was stopped "
                            f"before it ran to completion; re-submit it",
                            keep_running=True)
            return {"ok": True}
        return proto.error_reply(proto.E_BAD_REQUEST, f"unknown op {op}")

    def _wait(self, job_id: str, timeout_s: float, *, on_hold: str = "block",
              held_poll_s: float = HELD_POLL_DEFAULT_S) -> dict:
        """Wait for ``job_id`` to finish.

        Under a user hold the job cannot progress, so time spent held is not
        charged to ``timeout_s`` (a WAIT that timed out across a lunch-break
        pause would be a lie about the job). ``on_hold="return"`` answers E_HELD
        at once; ``"block"`` keeps waiting, but answers E_HELD after
        ``held_poll_s`` of continuous hold so the client can show progress and
        re-issue WAIT on the same id. The hold is read each round OUTSIDE the
        lock (file I/O); a round is at most 2 s, so the charge is that exact.
        """
        budget = timeout_s
        last = time.monotonic()
        prev_held = False
        held_since = None       # monotonic start of the current hold spell
        while True:
            h = self._current_hold()
            now = time.monotonic()
            if not prev_held:
                budget -= now - last
            last = now
            prev_held = h is not None
            if h is None:
                held_since = None
            elif held_since is None:
                held_since = now
            with self.cond:
                j = self.jobs.get(job_id)
                if j is None:
                    return proto.error_reply(proto.E_NO_SUCH_JOB, "no such job")
                if j.state in TERMINAL:
                    owns_patch = self._seed_job_id == j.id and self._restore_pending
                    if not (owns_patch and not self._restore_gave_up()
                            and self._restore_wedged is None
                            and not self._restore_abandoned):
                        # A seed owner's restore runs at the top of the next
                        # loop round, not in _finish (outside the lock). Its
                        # waiters are answered once the patch is out of the
                        # source -- or with ok=False and why, once restoring
                        # it has been failing past RESTORE_GIVE_UP_S: "done"
                        # with the user's source still patched is a result
                        # nobody should act on unverified.
                        reply = {"ok": j.state == JobState.DONE and not owns_patch,
                                 "job": self._job_full(j)}
                        if j.error_code == proto.E_USER_STOPPED:
                            # Cancelled by the user's Stop: a coded error, so a
                            # front-end says "stopped by you", not "failed".
                            reply["error"] = j.error
                            reply["code"] = proto.E_USER_STOPPED
                        if owns_patch:
                            reply["error"] = (
                                "this job's seed patch is still in the source: "
                                f"{self._restore_abandoned or self._restore_error or 'restore pending'}")
                        return reply
                    # A finished seed owner waiting on its restore: no hold
                    # answer for a job that is already over.
                elif h is not None:
                    spell = now - held_since
                    if on_hold == "return" or spell >= held_poll_s:
                        return proto.error_reply(proto.E_HELD, holdlib.describe(h),
                                                 job=self._job_full(j, held=True),
                                                 hold=h.to_dict())
                    self.cond.wait(timeout=max(0.01, min(2.0, held_poll_s - spell)))
                    continue
                if budget <= 0:
                    return proto.error_reply(proto.E_WAIT_TIMEOUT, "wait timeout",
                                             job=self._job_full(j))
                self.cond.wait(timeout=min(budget, 2.0))

    def _job_brief(self, j: Job, held: bool = False) -> dict:
        """``held``: a user hold is active. A held job keeps its state (queued,
        paused) and gets this flag instead of a new state, so older clients that
        switch on ``state`` do not break; only a live job is held."""
        now = time.time()
        # Timing for a viewer: epoch seconds, and how long it has run (to its
        # finish once it has one) -- None until its first chunk starts.
        running_s = (None if j.started is None
                     else round(max(0.0, (j.finished or now) - j.started), 1))
        return {"id": j.id, "app": j.app, "label": j.label, "state": j.state,
                "priority": j.priority, "eff": round(j.effective_priority(now), 1),
                "chunk": j.chunk_ix, "chunks": len(j.chunks),
                "eta_s": round(j.expected_total_s(), 1), "owner": j.owner,
                "client_pid": j.client_pid,
                "held": bool(held) and j.state not in TERMINAL,
                "progress": {"done": min(j.chunk_ix, len(j.chunks)),
                             "total": len(j.chunks)},
                "created": j.created, "started": j.started, "running_s": running_s}

    @staticmethod
    def _headless_registry() -> tuple[list[dict], list[dict]]:
        """(live, recent) headless runs from the registry files. Does file I/O,
        so STATUS calls it before taking the broker lock."""
        now = time.time()
        try:
            return lanes_mod.list_live(now), lanes_mod.list_recent(now)
        except Exception:
            log.debug("headless lane registry unreadable", exc_info=True)
            return [], []

    def _lanes_locked(self, h, headless=([], [])) -> tuple[list[dict], dict]:
        """STATUS's "lanes" and "totals" (read-only; caller holds the lock).
        ``headless`` is :meth:`_headless_registry`, read outside the lock.

        One simulator lane; one entry per build worker slot plus a summary
        entry carrying ``queued``; one per live headless run (lanes.py)."""
        now = time.time()
        self._tick_lanes_locked()

        def lane(kind, where, label, **kw):
            d = {"kind": kind, "where": where, "label": label, "job_id": None,
                 "client_pid": None, "state": "idle", "started": None,
                 "running_s": None, "progress": None, "project": None,
                 "device": None}
            d.update(kw)
            return d

        lanes = []
        j = self.jobs.get(self._lane_job) if self._lane_job else None
        if j is not None:
            lanes.append(lane("simulator", "local", "simulator", job_id=j.id,
                              client_pid=j.client_pid, state="running",
                              started=j.started,
                              running_s=(None if j.started is None
                                         else round(max(0.0, now - j.started), 1)),
                              progress={"done": min(j.chunk_ix, len(j.chunks)),
                                        "total": len(j.chunks)},
                              project=os.path.basename(str(j.app or "").rstrip("/\\"))
                              or None))
        else:
            lanes.append(lane("simulator", "local", "simulator",
                              state="held" if h is not None else "idle"))
        running = sorted((r for r in self._prebuilds.values()
                          if r.state == pb.RUNNING and r.started_wall is not None
                          and not r.discarded and r.secs == 0.0),
                         key=lambda r: r.started_wall)
        waiting = sum(1 for r in self._prebuilds.values()
                      if r.state == pb.WANT and not r.discarded)
        for i in range(pb.WORKERS):
            if i < len(running):
                r = running[i]
                bj = self.jobs.get(r.job_id)
                lanes.append(lane(
                    "build", "local", f"build {i + 1}", job_id=r.job_id,
                    client_pid=bj.client_pid if bj else None, state="running",
                    started=r.started_wall,
                    running_s=round(max(0.0, now - r.started_wall), 1),
                    project=os.path.basename(r.app_dir.rstrip("/\\")) or None,
                    device=r.device))
            else:
                lanes.append(lane("build", "local", f"build {i + 1}"))
        lanes.append(lane("build", "local", "builds waiting", queued=waiting,
                          state="queued" if waiting else "idle"))
        live, recent = headless
        for e in live:
            lanes.append(lane(
                "headless", e.get("where") or "local", e.get("label") or "",
                client_pid=e.get("client_pid"), state="running",
                started=e.get("started"),
                running_s=round(max(0.0, now - (e.get("started") or now)), 1),
                project=e.get("project"), device=e.get("device")))
        t = {k: (round(v, 1) if isinstance(v, float) else v)
             for k, v in self._tot.items()}
        t["builds_waiting"] = waiting
        t["headless_done"] = len(recent)
        t["headless_passed"] = sum(1 for e in recent if e.get("ok"))
        t["headless_failed"] = sum(1 for e in recent if not e.get("ok"))
        return lanes, t

    def _job_full(self, j: Job, held: bool = False) -> dict:
        d = self._job_brief(j, held=held)
        d.update({"results": j.results, "error": j.error, "warnings": j.warnings,
                  "started": j.started, "finished": j.finished,
                  "error_code": j.error_code,
                  "run_s": round(j.run_s, 1), "rewinds": j.rewinds})
        return d


_START = time.time()


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _held_cause(e: BaseException | None):
    """The SimulatorHeld ``e`` is, or was raised from (the session wraps errors
    in SimError ``from exc``); None if it is none of those."""
    seen = set()
    while e is not None and id(e) not in seen:
        if isinstance(e, holdlib.SimulatorHeld):
            return e
        seen.add(id(e))
        e = e.__cause__ or e.__context__
    return None


def _given(args: dict, *names: str) -> dict:
    """The subset of ``names`` actually present in a chunk's ``args``."""
    return {n: args[n] for n in names if n in args}


def _realdir(path: str | None) -> str | None:
    """The key for a project tree: one spelling per directory on disk.

    realpath resolves symlinks but keeps the case as typed on a
    case-insensitive filesystem (macOS's default), so ``~/dev/App`` and
    ``~/dev/app`` -- one checkout -- were two keys: two tree locks, and a seed
    gate or a build gate that the other spelling walked straight past. Each
    component is replaced by its on-disk spelling (_true_case); on Windows,
    which is case-insensitive throughout, normcase on top folds what is left
    (the drive letter, a path that does not exist yet)."""
    if not path:
        return None
    try:
        return os.path.normcase(_true_case(os.path.realpath(os.path.abspath(path))))
    except (ValueError, UnicodeError, OSError):
        # A path the OS cannot take (embedded NUL, unencodable surrogate).
        # validate_job refuses those, but this runs on the scheduler thread and
        # inside SUBMIT, where raising stopped the broker: key it as typed
        # instead, and let the chunk that uses it fail in its own worker.
        return _abspath(path)


def _abspath(path: str) -> str:
    """os.path.abspath that never raises (Windows' _getfullpathname does on
    a NUL); the scheduler-thread callers only need a stable key."""
    try:
        return os.path.abspath(path)
    except (ValueError, UnicodeError, OSError):
        return path


def _prg_dir(prg: str) -> str | None:
    """The _realdir key of the directory a given .prg lies in."""
    return _realdir(os.path.dirname(_abspath(prg)))


@functools.lru_cache(maxsize=512)
def _true_case(path: str) -> str:
    """``path`` with each existing component spelled as the directory lists it.

    Only where the typed name resolves but is not listed verbatim, i.e. on a
    case-insensitive filesystem: on a case-sensitive one ``App`` and ``app``
    are two directories, and a name that does not resolve is left as typed.

    One listdir per component, which _realdir pays several times per job per
    scheduler round, under the broker lock -- hence the memo, keyed on the
    resolved path (so still one key per tree). A directory's case rarely
    changes; SUBMIT clears the memo, so a rename (or a tree created since) is
    seen by the next job submitted."""
    drive, rest = os.path.splitdrive(path)
    sep = os.sep
    cur = drive + sep if rest.startswith(("/", "\\")) else drive
    for name in [p for p in rest.replace("\\", "/").split("/") if p]:
        nxt = os.path.join(cur, name)
        if os.path.lexists(nxt):
            try:
                entries = os.listdir(cur or ".")
            except OSError:
                entries = [name]
            if name not in entries:
                folded = [e for e in entries if e.casefold() == name.casefold()]
                if len(folded) == 1:
                    nxt = os.path.join(cur, folded[0])
        cur = nxt
    return cur or path


def _under(path: str, tree: str) -> bool:
    """Is ``path`` (a _realdir key) ``tree`` itself or inside it?"""
    return path == tree or path.startswith(tree.rstrip(os.sep) + os.sep)


# ── control-channel server ────────────────────────────────────────────────────
def _check_private_dir(sock_path: str) -> None:
    """Refuse a runtime directory other local users could reach."""
    parent = os.path.dirname(os.path.abspath(sock_path))
    if sys.platform == "win32":
        from .. import paths
        try:
            paths._ensure_private(parent)
        except paths.InsecureRuntimeDir as exc:
            raise RuntimeError(
                f"refusing to listen in {parent}: {exc} The control channel can "
                f"start builds, so it must not be reachable by other local "
                f"users.") from exc
        return
    st = os.stat(parent)
    if st.st_uid != os.getuid() or (st.st_mode & 0o077):
        raise RuntimeError(
            f"refusing to listen in {parent}: it must be a directory you own "
            f"with mode 0700 (it is currently {oct(st.st_mode & 0o777)}, "
            f"owned by uid {st.st_uid}). The control socket can start builds, "
            f"so it must not be reachable by other local users.")


def _bind_private(sock_path: str) -> transport.Listener:
    """Bind the control channel so only this user can use it.

    Unix socket, two layers, because neither alone is portable:
      * the socket file itself is created under a 0177 umask and then chmod'ed
        to 0600 -- macOS and most BSDs enforce unix-socket permissions on
        connect;
      * the containing directory is 0700 and ownership-checked (ciqkit.paths),
        which is what actually protects the socket on Linux, where the socket
        file's own mode is historically ignored by ``connect()``.

    Loopback TCP (Windows): the port is open to every local account, so the
    protection is the per-daemon token, readable only through the endpoint
    file in a directory restricted to this user. That directory is checked
    the same way -- if it is not private, the token is not a secret.
    """
    _check_private_dir(sock_path)
    return transport.bind(sock_path)


def _configure_logging():
    """Send the library's diagnostics to the daemon log.

    The capture code logs why it chose a face circle, when it fell back, and
    what it could not find. That is exactly what you need when a screenshot
    comes out wrong, and the daemon log is the right place for it -- it must
    never reach stdout, which carries the CLI's JSON. Set CIQKIT_LOG_LEVEL=DEBUG
    for the detector's per-frame reasoning.
    """
    level = os.environ.get("CIQKIT_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


def _acquire_singleton_lock(sock_path: str):
    """Take the daemon-singleton lock, or return None if another one holds it.

    Replaces a probe-then-unlink dance -- connect to the socket, and unlink it
    if the connect failed -- which had a real race: a daemon that had bound but
    not yet called listen() refuses connections, so a second daemon starting in
    that window concluded the socket was stale, UNLINKED A LIVE ONE, and bound
    its own. Two brokers, two SimSessions, two actors on one simulator: the one
    thing the whole design forbids.

    An OS file lock (flock / a Windows byte-range lock) has no such window and
    is released by the kernel when the holder dies, so there is nothing stale
    to reap. Holding the fd for the process lifetime IS the lock -- it is
    returned so the caller keeps it alive.
    """
    lock_path = sock_path + ".lock"
    fd = open_lock_file(lock_path)
    try:
        held = try_lock(fd)
    except OSError:
        held = False
    if not held:
        os.close(fd)
        return None
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def serve(sock_path: str | None = None):
    _configure_logging()
    # Belt-and-braces for spawn_daemon stripping it: a daemon started any other
    # way (by hand, from a script under `ciqkit lease sim`) must not inherit a
    # lease it does not hold, or `_go_busy` would never take the real one.
    if leaselib is not None:
        os.environ.pop(leaselib.ENV_KEY, None)
    sock_path = sock_path or proto.socket_path()
    # First, before anything is created, unlinked or restored in that
    # directory: _bind_private checks it again, but only after the lock file,
    # the stale-socket unlink and seed recovery had already happened in it.
    _check_private_dir(sock_path)

    lock_fd = _acquire_singleton_lock(sock_path)
    if lock_fd is None:
        print("[ciqsimd] another daemon is already listening; exiting",
              file=sys.stderr)
        return
    # We hold the singleton lock, so any socket (or endpoint) file still here
    # belongs to a daemon that is gone. Now -- and only now -- it is safe to
    # unlink.
    if os.path.exists(sock_path):
        os.unlink(sock_path)

    # A previous broker that was SIGKILLed mid-seed could not run its own
    # restore. Its journal outlived it, so put those files back before we do
    # anything else — and say so loudly, because the user's tree was modified.
    for path in seedjournal.recover():
        print(f"[ciqsimd] restored {path} — a seed from a previous run had "
              f"left it patched", file=sys.stderr)

    broker = Broker()

    # Restore any active seed on shutdown / SIGTERM / SIGINT so a `pkill ciqsim`
    # can't leave SEED_*=true in the tree. (SIGKILL is uncatchable.)
    import atexit
    import signal
    atexit.register(broker._teardown)

    def _sig(_signum, _frame):
        # First signal: the same orderly stop as SHUTDOWN. Tearing down right
        # here restored seeds from the main thread while a worker could still
        # be inside the session, and dropped every client's WAIT unanswered.
        # A second signal means "now": restore and exit on the spot.
        if not broker._stop:
            broker._fail_live(f"{proto.ERR_SHUTTING_DOWN}: the broker was "
                              f"signalled to stop; re-submit the job",
                              keep_running=True)
            return
        try:
            broker._teardown()
        finally:
            os._exit(0)
    # SIGBREAK: what Windows delivers for Ctrl-Break and a console close,
    # where a POSIX daemon would get SIGTERM/SIGHUP.
    for _s in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGBREAK", None)):
        if _s is None:
            continue
        try:
            signal.signal(_s, _sig)
        except Exception:
            pass

    sched = threading.Thread(target=broker.scheduler, daemon=True)
    sched.start()

    listener = _bind_private(sock_path)
    srv = listener.sock
    srv.settimeout(1.0)
    print(f"[ciqsimd] listening on {sock_path} (pid {os.getpid()})", file=sys.stderr)
    # The control panel (menu bar / tray), when its extra is installed: the
    # person's way to pause or stop us without a terminal. Its own singleton
    # lock makes a second one leave; failing to start it must never stop us.
    try:
        from .. import panel
        if panel.spawn(auto=True):
            log.info("started the control panel")
    except Exception as exc:
        log.warning("control panel not started: %s", exc)

    try:
        while not broker._stop:
            if not sched.is_alive():
                # Belt-and-braces: the scheduler's own handler already sets
                # _stop, but a daemon whose scheduler is gone must never keep
                # accepting jobs. Better a connection refused than a job that
                # is accepted and silently never runs.
                print("[ciqsimd] the scheduler thread is gone; stopping",
                      file=sys.stderr)
                broker._crash()
                break
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError as e:
                if e.errno not in _ACCEPT_RETRY:
                    raise
                # Out of fds (or the peer vanished): this must not stop the
                # daemon, whose jobs are still running. Back off so the
                # threads that hold the fds can finish and free them.
                log.warning("accept failed (%s); retrying", e)
                time.sleep(0.1)
                continue
            if listener.token is not None:
                # TCP: anyone local can connect, so a connection takes a
                # handler slot only once it has shown the token (see
                # _handle_conn). Until then it sits in the listener's small
                # pre-auth pool, which evicts its oldest member when full.
                listener.admit(conn)
            elif not _take_slot(conn):
                continue
            try:
                threading.Thread(target=_handle_conn, args=(broker, conn, listener),
                                 daemon=True).start()
            except RuntimeError:
                # Cannot start a thread: give back what this connection holds
                # rather than let the error end the accept loop.
                log.warning("could not start a handler thread; dropping a connection")
                listener.forget(conn)
                if listener.token is None:
                    _CONN_SLOTS.release()
                try:
                    conn.close()
                except OSError:
                    pass
                time.sleep(0.1)
    finally:
        broker._stop = True
        with broker.cond:
            broker.cond.notify_all()
        try:
            listener.close()
        except OSError:
            pass
        # The scheduler is a daemon thread: returning now would kill it mid-
        # chunk and leave atexit's _teardown restoring seeds on THIS thread
        # while a worker may still be inside the session. Let it reach its
        # chunk boundary, fail what is left and tear down on its own thread.
        sched.join(SHUTDOWN_GRACE_S)
        if sched.is_alive():
            log.warning("the chunk in flight did not finish within %.0fs of "
                        "stopping; exiting anyway", SHUTDOWN_GRACE_S)
            broker._fail_live("the broker shut down while this job's chunk was "
                              "still running; re-submit it")
        # Give WAITs that just saw their job end a moment to send the answer;
        # connection threads are daemons and die with the process.
        deadline = time.time() + 2.0
        while broker._requests_in_flight and time.time() < deadline:
            time.sleep(0.02)
        print("[ciqsimd] stopped", file=sys.stderr)


def _take_slot(conn: socket.socket) -> bool:
    """Take a handler slot for ``conn``, or answer and close it.

    Bounded: a connection thread lives as long as its client keeps the socket
    open (up to an hour), so one client in a reconnect loop could otherwise
    pile up threads until the process died. Turning the excess away with an
    error beats falling over.
    """
    if _CONN_SLOTS.acquire(blocking=False):
        return True
    log.warning("refusing a connection: all %d handler slots are busy", MAX_CONNS)
    _refuse(conn, proto.error_reply(
        proto.E_BUSY, "broker is out of connection slots; retry shortly"))
    return False


def _refuse(conn: socket.socket, resp: dict) -> None:
    """Answer and close in a way the client can actually READ.

    Closing a TCP socket that still has unread bytes from the peer sends a
    RST, not a FIN -- Windows does it every time -- and the client, which has
    already written its auth line and request, gets "connection aborted"
    instead of the reason. So: answer, half-close, and briefly drain what the
    client already sent before closing. Bounded, since this runs on the accept
    loop.
    """
    try:
        conn.sendall(proto.dumps(resp))
        conn.shutdown(socket.SHUT_WR)
        conn.settimeout(0.2)
        deadline = time.time() + 0.5
        while time.time() < deadline and conn.recv(4096):
            pass
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _handle_conn(broker: Broker, conn: socket.socket,
                 listener: transport.Listener | None = None):
    """Serve one client connection: JSON lines in, JSON lines out.

    On a unix socket the accept loop already took this connection's handler
    slot; on TCP it is taken here, after the token (see serve()).
    """
    slotted = listener is None or listener.token is None
    try:
        with conn:
            if not slotted:
                # Nothing a connection sends is looked at until it has proved
                # it may talk to us, under one absolute deadline for the whole
                # auth line (Listener.authenticate).
                if not listener.authenticate(conn):
                    # Logs how it failed: a peer that connected and sent
                    # nothing (a port probe, a client that gave up) is not
                    # the same as one holding a wrong token.
                    log.warning("refused a connection that did not authenticate (%s)",
                                "no auth line" if listener.last_auth_empty else "bad token")
                    if _REFUSE_SLOTS.acquire(blocking=False):
                        try:
                            _refuse(conn, proto.error_reply(proto.E_UNAUTHORIZED, "unauthorized"))
                        finally:
                            _REFUSE_SLOTS.release()
                    return      # `with conn` closes it, unanswered
                if not _take_slot(conn):
                    return
                slotted = True
            conn.settimeout(3600)
            f = conn.makefile("rb")
            # Once per connection: the kernel recorded it at connect().
            peer = transport.peer_pid(conn)
            while True:
                # Capped, and read no further than the cap: an unbounded
                # readline lets one connection make the daemon buffer a line
                # of any size.
                line = f.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE:
                    log.warning("refused a request line over %d bytes", MAX_LINE)
                    f.close()
                    _refuse(conn, _bad(f"request line exceeds {MAX_LINE} bytes"))
                    return
                if not line.strip():
                    continue
                with broker.cond:
                    broker._requests_in_flight += 1
                try:
                    try:
                        req = proto.loads(line)
                    except ValueError as e:     # not JSON, or not UTF-8
                        resp = proto.error_reply(proto.E_BAD_REQUEST, str(e))
                    else:
                        try:
                            resp = broker.handle(req, client_pid=peer)
                        except Exception as e:  # noqa: BLE001
                            log.exception("request handler failed")
                            resp = proto.error_reply(proto.E_INTERNAL, str(e))
                    conn.sendall(proto.dumps(resp))
                finally:
                    with broker.cond:
                        broker._requests_in_flight -= 1
    except OSError:
        # The client hung up or the socket broke. Routine, not worth a stack
        # trace -- but it used to be `except Exception: pass`, which also
        # swallowed real bugs in this function and made a daemon that answered
        # nothing look like a daemon with nothing to say.
        log.debug("client connection closed", exc_info=True)
    except Exception:
        log.exception("a connection handler failed")
    finally:
        if slotted:
            _CONN_SLOTS.release()


if __name__ == "__main__":
    serve()
