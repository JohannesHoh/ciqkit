"""Wire protocol -- the shared vocabulary between the client and the broker.

JSON lines over a local stream socket (a unix socket, or authenticated
loopback TCP on Windows -- see :mod:`ciqkit.sim.transport`): each request and
response is one UTF-8 JSON object terminated by '\n'. Stdlib-only and fully JSON-serialisable, so the wire
format stays inspectable and the package stays dependency-free.

A JOB is an ordered list of CHUNKS plus scheduling metadata (priority, budgets,
owner). Chunks are the preemption unit: the scheduler may only switch jobs at a
chunk boundary, so every chunk must be individually short and restartable.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from enum import IntEnum


# ── Priorities ───────────────────────────────────────────────────────────────
# Lower value = more urgent (like `nice` inverted). A user "I want this now"
# maps to URGENT; normal agent screenshots to NORMAL; long regression runs to
# BATCH so anything interactive preempts them.
class Priority(IntEnum):
    URGENT = 0     # user-prioritized; preempts everything preemptible
    HIGH = 10      # interactive agent screenshot / nav
    NORMAL = 20    # default
    BATCH = 40     # long regression tests, bulk capture — yields to all above


# ── Chunk kinds ──────────────────────────────────────────────────────────────
# Each maps to one bounded SimSession operation. Kept coarse enough to be useful
# but fine enough that preemption between them is responsive.
class ChunkKind:
    ENSURE = "ensure"        # sim is up + paintable (launch if needed)
    SEED = "seed"            # patch source constants for a build-time profile
    LOAD = "load"            # build (if needed) + push + verify app is loaded
    ACT = "act"              # one verified tap/swipe/key (confirm transition)
    REACH = "reach"          # declarative nav recipe to a named screen
    SHOT = "shot"            # capture (+crop +optional OCR-anchor verify)
    RECORD = "record"        # burst-capture N seconds -> animated GIF + contact sheet
    TEST_BATCH = "test"      # run monkeydo -t for a filter; parse results
    RESTORE = "restore"      # undo seed / SEED_* (idempotent, always safe)


# SLOWEST median GIF frame duration for RECORD, in ms (~2 fps). A CEILING, not
# a target: the timing track is only ever sped UP to it. Capture normally puts
# frames ~220 ms apart, shorter than this, so a healthy clip passes through at
# its real wall-clock rate and this value never engages. It is the floor of watchability
# for a DEGRADED clip -- when grabs are slow, consecutive frames are distinct
# POSES rather than adjacent motion, and each needs ~a half second on screen to
# register as a step (the old 120 ms blurred them past the eye). Defined here,
# the dependency-free module both sides import, so the CLI, the MCP schema, the
# broker fallback and SimSession.record cannot drift apart.
DEFAULT_PLAYBACK_MS = 500
# Settle before a capture (shot, and the one-time pre-clip settle of a record).
# Here for the same reason: SimSession's defaults and the job builders in
# jobs.py both read it, so the CLI and MCP paths cannot disagree with it.
DEFAULT_SHOT_SETTLE_S = 0.35

# Default (expected_s, max_s) per chunk kind -- the one copy. jobs.py builders
# and Chunk.from_dict both read it, so a chunk that arrives without budgets
# (a hand-written job over the wire) gets the same ones a builder would give.
# TEST_BATCH is the build case; jobs.py lowers max_s for a prebuilt --prg.
# Kinds with computed budgets (act, reach, record, seed) fall to the fallback.
FALLBACK_BUDGET: tuple[float, float] = (15.0, 120.0)
CHUNK_BUDGETS: dict[str, tuple[float, float]] = {
    ChunkKind.ENSURE: (5.0, 60.0),
    ChunkKind.LOAD: (40.0, 300.0),
    ChunkKind.SHOT: (15.0, 120.0),
    ChunkKind.RESTORE: (1.0, 30.0),
    ChunkKind.TEST_BATCH: (120.0, 900.0),
}
DEFAULT_DEVICE = "venu3"
# What a PEEK may be cropped to: the round display (like a native shot), or
# the whole watch head as the simulator draws it (bezel and buttons).
PEEK_CROPS = ("display", "watch")


@dataclass
class Chunk:
    kind: str
    args: dict = field(default_factory=dict)
    # Per-chunk soft/hard budgets (seconds). expected drives ETA; hard kills.
    expected_s: float = 15.0
    max_s: float = 120.0

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> Chunk:
        kind = d["kind"]
        # An unhashable kind (a list from a hostile client) must not raise here:
        # validate_job is what reports it, and it needs the Chunk to exist.
        exp, mx = (CHUNK_BUDGETS.get(kind, FALLBACK_BUDGET)
                   if isinstance(kind, str) else FALLBACK_BUDGET)
        return Chunk(
            kind=kind,
            args=d.get("args", {}) or {},
            expected_s=float(d.get("expected_s", exp)),
            max_s=float(d.get("max_s", mx)),
        )


class JobState:
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"          # preempted at a chunk boundary; will resume
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class Job:
    app: str                          # app id (folderName) the job targets
    chunks: list                      # list[Chunk]
    priority: int = Priority.NORMAL
    device: str = DEFAULT_DEVICE
    owner: str = ""                   # session id -- who submitted (visibility)
    label: str = ""                   # human tag for status output
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    # Runtime (server-side) fields — not required from the client.
    state: str = JobState.QUEUED
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    chunk_ix: int = 0                 # next chunk to run (resume point on preempt)
    results: list = field(default_factory=list)   # per-chunk result dicts
    error: str | None = None
    warnings: list = field(default_factory=list)   # daemon notes (memory pressure)
    # Timing the broker keeps for itself (not wire-readable): seconds spent
    # inside chunks, and how many times the job rewound to its own LOAD.
    run_s: float = 0.0
    rewinds: int = 0
    # Aging clock. `waiting_since` is when the current waiting spell began, or
    # None while the job holds the simulator; `waited_total` is the seconds
    # accumulated over previous spells. Aging is measured from these rather
    # than from `created`, so time spent RUNNING never promotes a job past the
    # work it is making wait.
    waiting_since: float | None = None
    waited_total: float = 0.0
    # The clock is stopped because the user holds the simulator (see
    # freeze_aging), not because the job is running: thaw_aging restarts it.
    aging_frozen: bool = False
    # Machine-readable reason next to `error`, set only where a front-end must
    # branch on it (E_USER_STOPPED). Server-owned like `error`: never read from
    # the wire, so a client cannot pass its own job off as stopped by the user.
    error_code: str | None = None
    # The OS pid of the process that submitted the job, as the kernel reports
    # the peer of the broker's unix socket (LOCAL_PEERPID / SO_PEERCRED). None
    # where the transport cannot tell (loopback TCP: Windows, or
    # CIQSIM_TRANSPORT=tcp) and for a job not submitted over a socket.
    # Server-owned like `error_code`: a field a client sent would name whoever
    # it liked, so "who holds the simulator" would be its word, not the OS's.
    client_pid: int | None = None

    # Effective priority: ages toward more-urgent the longer a job WAITS, so a
    # flood of urgent work cannot starve a batch job forever. One tier per
    # AGING_S seconds waited.
    AGING_S = 45.0
    # Aging must never reach URGENT itself. Flooring at URGENT (0) made every
    # job older than 4 x AGING_S compare equal, so `_runnable`'s tie-break fell
    # to `created` and the OLDEST job won -- i.e. after three minutes a batch
    # regression run outranked a freshly submitted urgent screenshot and the
    # headline "urgent preempts everything preemptible" silently stopped
    # holding. AGING_FLOOR keeps an aged job strictly below a real URGENT while
    # still letting it overtake HIGH and NORMAL, which is all anti-starvation
    # needs.
    AGING_FLOOR = float(Priority.URGENT) + 1.0

    def effective_priority(self, now: float | None = None) -> float:
        """Priority adjusted for how long this job has been waiting to run.

        Ages from `waiting_since`, not `created`: the clock is about queueing
        delay, and a job that is running is not being starved. Counting run
        time too let a long batch job promote ITSELF while it held the
        simulator, which is the opposite of what aging is for.
        """
        if self.priority <= Priority.URGENT:
            return float(self.priority)     # already at the top; nothing to age
        now = now if now is not None else time.time()
        # Whole tiers only. A continuous ramp meant a job that had waited a
        # single second outranked the one currently holding the simulator, so
        # equal-priority jobs ping-ponged at every chunk boundary -- and each
        # switch costs an app reload. Stepping makes "one tier per AGING_S"
        # literally true and keeps same-tier jobs exactly equal until one has
        # genuinely waited a tier's worth, so `_runnable`'s created tie-break
        # still gives FIFO within a tier.
        tiers = int(self.waited_s(now) // self.AGING_S)
        aged = self.priority - tiers * 10.0
        return max(self.AGING_FLOOR, aged)

    def waited_s(self, now: float | None = None) -> float:
        """Seconds this job has spent QUEUED or PAUSED, never RUNNING."""
        total = self.waited_total
        if self.waiting_since is not None:
            now = now if now is not None else time.time()
            total += max(0.0, now - self.waiting_since)
        return total

    def mark_running(self, now: float | None = None) -> None:
        """Called by the scheduler when this job takes the simulator.

        Banks the current waiting spell and stops the clock: time spent
        RUNNING is not time spent waiting.
        """
        if self.waiting_since is not None:
            now = now if now is not None else time.time()
            self.waited_total += max(0.0, now - self.waiting_since)
            self.waiting_since = None

    def mark_waiting(self, now: float | None = None) -> None:
        """Called when the job is queued or preempted back into the queue."""
        if self.waiting_since is None:
            self.waiting_since = now if now is not None else time.time()

    def freeze_aging(self, now: float | None = None) -> None:
        """Bank the current waiting spell and stop the clock for a user hold.

        Waiting behind a hold is nobody's queueing delay: counting it let every
        BATCH job of a long pause age to the top and overtake the interactive
        work submitted after it. Idempotent; a RUNNING job (no clock) is left
        alone.
        """
        if self.waiting_since is not None:
            self.mark_running(now)
            self.aging_frozen = True

    def thaw_aging(self, now: float | None = None) -> None:
        """Restart a clock :meth:`freeze_aging` stopped (the hold has lifted)."""
        if self.aging_frozen:
            self.aging_frozen = False
            self.mark_waiting(now)

    def expected_total_s(self) -> float:
        return sum(c.expected_s for c in self.chunks[self.chunk_ix:])

    def to_dict(self) -> dict:
        d = asdict(self)
        d["chunks"] = [c.to_dict() if isinstance(c, Chunk) else c for c in self.chunks]
        return d

    # Fields a CLIENT may set. Everything else on this dataclass is the
    # daemon's own bookkeeping and is deliberately not readable from the wire
    # -- see :meth:`from_dict`.
    CLIENT_FIELDS = frozenset({"app", "chunks", "priority", "device", "owner",
                               "label", "id"})

    @staticmethod
    def from_dict(d: dict) -> Job:
        """Build a submittable Job from a client's request.

        ONLY the client-owned fields are read. `state`, `chunk_ix`, `results`,
        `created`, `started`, `finished` and `error` are the broker's own
        bookkeeping and are ignored, however the caller spells them.

        They used to be carried through "if present (daemon status echoes)",
        which made a status dict look like a valid submission -- and echoing
        one back is the obvious way to retry a job. The consequences were not
        subtle:

          * `state: "done"` plus a fabricated `results` list produced a job the
            scheduler skipped as already-terminal, so WAIT returned ok=True
            with a screenshot path that was never captured. The simulator was
            never touched.
          * `chunk_ix: 2` skipped the job's own SEED and LOAD chunks, so a
            recording of the UNSEEDED app came back reported as seeded.

        A confidently wrong answer is the one failure mode this project exists
        to prevent, so the wire simply cannot express these.
        """
        chunks = [Chunk.from_dict(c) for c in d.get("chunks", [])]
        return Job(
            app=d["app"],
            chunks=chunks,
            priority=int(d.get("priority", Priority.NORMAL)),
            device=d.get("device", DEFAULT_DEVICE),
            owner=d.get("owner", ""),
            label=d.get("label", ""),
            id=d.get("id") or uuid.uuid4().hex[:12],
        )


# ── Submit-time validation ───────────────────────────────────────────────────
# What each chunk kind cannot run without. Checked when the broker ACCEPTS a
# job, not when the chunk runs: a SHOT missing its name used to surface as a
# KeyError only after the job's LOAD had spent minutes building and holding the
# simulator. A tuple entry means "at least one of these".
CHUNK_REQUIRED: dict[str, tuple] = {
    ChunkKind.ENSURE: (),
    ChunkKind.SEED: ("app_dir",),
    ChunkKind.RESTORE: (),
    ChunkKind.LOAD: (("prg", "app_dir"),),
    ChunkKind.ACT: (),
    ChunkKind.REACH: (),
    ChunkKind.SHOT: ("name",),
    ChunkKind.RECORD: ("name",),
    ChunkKind.TEST_BATCH: (("prg", "app_dir"),),
}
# Ceiling on any one chunk's budget. A chunk is the preemption unit, so one
# that may legitimately run for over an hour is a design error, not a budget.
MAX_CHUNK_S = 3600.0


# ── Wire-field limits ────────────────────────────────────────────────────────
# Everything below is checked here, at the one validation point, so a hostile
# or mistaken client is refused before any chunk runs.
# Generous on purpose: the longest real recipe (a `shots --all` job or a nav
# recipe) is a few dozen entries.
MAX_CHUNKS = 64
MAX_STEPS = 64
MAX_STR_LEN = 4096          # any string that reaches the filesystem or a command
MAX_NAME_LEN = 128
MAX_DEVICE_LEN = 64
# Keys a nav step may press. Names mirror the keycode map in
# capture/screenshot_utils.phys_key (the owner); any other key is one printable
# ASCII character that is not a quote or backslash (it is spliced into AppleScript).
KEY_NAMES = ("up", "down", "left", "right", "return", "enter", "escape", "esc",
             "space", "tab", "delete")
MODIFIER_NAMES = ("command", "cmd", "shift", "option", "alt", "control", "ctrl")


def out_dir_error(where: str, v) -> str | None:
    """Why ``v`` is not an acceptable output directory, or None (unset is fine).

    Any directory is allowed (the CLI takes the user's), but it must be
    absolute: the broker's cwd is not the caller's. Front-ends resolve it
    (jobs.abs_out_dir) before sending.
    """
    if v is None or v == "":
        return None
    if not isinstance(v, str) or "\0" in v or len(v) > MAX_STR_LEN or not os.path.isabs(v):
        return f"{where}: out_dir must be an absolute path string"
    return None


def wait_timeout_error(v) -> str | None:
    """Why a wire ``timeout_s`` is unusable, or None. NaN made WAIT spin forever."""
    if (isinstance(v, bool) or not isinstance(v, (int, float))
            or not math.isfinite(v) or v < 0):
        return f"timeout_s={v!r} must be a finite number >= 0"
    return None


def _strings_error(where: str, d: dict) -> str | None:
    """Over-long or NUL-carrying strings (also inside lists) in an args dict."""
    for k, v in d.items():
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, str) and (len(x) > MAX_STR_LEN or "\0" in x):
                return f"{where}: {k} is too long or contains NUL"
    return None


def _budget_error(where: str, name: str, v: float) -> str | None:
    # json.loads accepts NaN and 1e400. A NaN max_s reached Thread.join() on
    # the scheduler thread, raised there, and took the whole broker -- and
    # every queued job -- down with it.
    if not math.isfinite(v) or not 0 < v <= MAX_CHUNK_S:
        return f"{where}: {name}={v!r} must be a finite number in (0, {MAX_CHUNK_S:.0f}]"
    return None


def validate_priority(p) -> str | None:
    """Why ``p`` is not a usable priority, or None."""
    if isinstance(p, bool) or not isinstance(p, int) or not (
            Priority.URGENT <= p <= Priority.BATCH):
        return (f"priority={p!r} must be an integer from {int(Priority.URGENT)} "
                f"(urgent) to {int(Priority.BATCH)} (batch)")
    return None


# ── Step schema ──────────────────────────────────────────────────────────────
# One vocabulary for a gesture/op whether it arrives as a nav-recipe step
# (REACH) or as an ACT chunk's args. ``button`` names a physical key: ``id`` is
# canonical (what nav steps and the device's simulator.json call it), ``button``
# is an accepted alias.
STEP_KINDS = ("tap", "hold", "swipe", "key", "button", "close_aux", "phone",
              "language", "fit", "shot_on")
PHONE_VALUES = ("connected", "disconnected")


def button_id(step: dict) -> str | None:
    """The physical-key id of a step, from ``id`` or the ``button`` alias."""
    v = step.get("id")
    return v if v not in (None, "") else (step.get("button") or None)


SWIPE_DIRECTIONS = ("up", "down", "left", "right")
#: Where an ``edge`` swipe starts (display fractions) and which way it pulls.
#: ``edge: "right"`` is a swipe in from the right edge, i.e. toward the left.
EDGE_SWIPES = {"left": ((0.03, 0.5), "right"), "right": ((0.97, 0.5), "left"),
               "top": ((0.5, 0.03), "down"), "bottom": ((0.5, 0.97), "up")}
EDGE_DIST = 0.4


def swipe_spec(step: dict) -> dict | None:
    """The explicit-geometry form of a swipe step, or None for the default swipe.

    ``from: [x, y]`` (display fractions) starts the drag there and ``dist`` is
    its length as a fraction of the display width (default 0.4 with ``from``).
    ``edge: left|right|top|bottom`` is the convenience form: start at that
    edge, pull inward. Any of them selects this form; a bare ``{"kind":
    "swipe", "direction": ...}`` keeps the default centred flick (``None``).
    Returns ``{"from": (x, y), "direction": d, "dist": f}``. Assumes the step
    passed :func:`step_errors`.
    """
    edge, frm, dist = step.get("edge"), step.get("from"), step.get("dist")
    if edge is None and frm is None and dist is None:
        return None
    direction = step.get("direction")
    if edge is not None:
        e_from, e_dir = EDGE_SWIPES[edge]
        frm = frm if frm is not None else e_from
        direction = direction or e_dir
    return {"from": (float(frm[0]), float(frm[1])) if frm is not None else (0.5, 0.5),
            "direction": direction or "up",
            "dist": float(dist) if dist is not None else EDGE_DIST}


def _swipe_errors(step, where) -> list[str]:
    errs = []
    d = step.get("direction")
    if d is not None and d not in SWIPE_DIRECTIONS:
        errs.append(f"{where}: swipe direction {d!r} must be one of "
                    f"{', '.join(SWIPE_DIRECTIONS)}")
    e = step.get("edge")
    # isinstance first: EDGE_SWIPES is a dict, and `[] in dict` raises
    # TypeError out of the validator instead of reporting (found by fuzz/).
    if e is not None and not (isinstance(e, str) and e in EDGE_SWIPES):
        errs.append(f"{where}: swipe edge {e!r} must be one of "
                    f"{', '.join(EDGE_SWIPES)}")
    f = step.get("from")
    if f is not None:
        ok = (isinstance(f, (list, tuple)) and len(f) == 2
              and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                      and math.isfinite(v) and 0.0 <= v <= 1.0 for v in f))
        if not ok:
            errs.append(f"{where}: swipe from must be [x, y] display fractions "
                        f"in 0..1, got {f!r}")
    dist = step.get("dist")
    if dist is not None and (isinstance(dist, bool) or not isinstance(dist, (int, float))
                             or not math.isfinite(dist) or not 0.0 < dist <= 1.5):
        errs.append(f"{where}: swipe dist must be a number in (0, 1.5] (fraction "
                    f"of the display width), got {dist!r}")
    return errs


def step_errors(step, where: str = "step") -> list[str]:
    """Everything wrong with one gesture/op, empty when it is runnable.

    The single validator for REACH steps and ACT args, so the two paths cannot
    disagree about the schema again (ACT used to take only ``button``, nav only
    ``id``).
    """
    if not isinstance(step, dict):
        return [f"{where}: must be an object"]
    kind = step.get("kind", "tap")
    errs = []
    if kind not in STEP_KINDS:
        errs.append(f"{where}: unknown kind {kind!r}; expected one of "
                    f"{', '.join(STEP_KINDS)}")
    a, b = step.get("id"), step.get("button")
    if a not in (None, "") and b not in (None, "") and a != b:
        errs.append(f"{where}: id={a!r} and button={b!r} disagree; pass one "
                    f"(id is canonical)")
    if kind == "button" and not button_id(step):
        errs.append(f"{where}: kind 'button' needs an id (a key from the device's "
                    f"simulator.json: enter, esc, up, down, menu, ...)")
    if "repeat" in step or "gap_s" in step:
        rp, gp = step.get("repeat", 1), step.get("gap_s", 0.15)
        if kind != "button":
            errs.append(f"{where}: repeat/gap_s only apply to kind 'button'")
        if isinstance(rp, bool) or not isinstance(rp, int) or not 1 <= rp <= 5:
            errs.append(f"{where}: repeat must be an integer 1..5")
        if isinstance(gp, bool) or not isinstance(gp, (int, float)) or not 0.05 <= gp <= 2:
            errs.append(f"{where}: gap_s must be a number in [0.05, 2] seconds")
    if kind == "swipe":
        errs.extend(_swipe_errors(step, where))
    if (e := _strings_error(where, step)) is not None:
        errs.append(e)
    if kind == "key" and step.get("key") is not None:
        k = step["key"]
        if not (isinstance(k, str) and (k.lower() in KEY_NAMES or (
                len(k) == 1 and k.isascii() and k.isprintable() and k not in "\"'\\"))):
            errs.append(f"{where}: key {str(k)[:20]!r} must be one printable character "
                        f"(no quotes or backslash) or one of {', '.join(KEY_NAMES)}")
    if kind == "key" and step.get("modifiers") is not None:
        mods = step["modifiers"]
        if not (isinstance(mods, list) and all(
                isinstance(m, str) and m in MODIFIER_NAMES for m in mods)):
            errs.append(f"{where}: modifiers must be a list of "
                        f"{', '.join(MODIFIER_NAMES)}")
    if kind == "fit" and not (isinstance(step.get("path"), str) and step.get("path")):
        errs.append(f"{where}: kind 'fit' needs a path (the .fit/.gpx file to play back)")
    if kind == "shot_on":
        if not (isinstance(step.get("marker"), str) and step.get("marker")):
            errs.append(f"{where}: kind 'shot_on' needs a marker (console text to wait for)")
        if not (isinstance(step.get("name"), str) and step.get("name")):
            errs.append(f"{where}: kind 'shot_on' needs a name (the PNG's file name)")
        elif (e := name_error(step["name"])) is not None:
            errs.append(f"{where}: name {e}")
        if (e := out_dir_error(where, step.get("out_dir"))) is not None:
            errs.append(e)
        t = step.get("timeout", 20)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 600:
            errs.append(f"{where}: shot_on timeout must be a number in (0, 600] seconds")
    if kind == "language":
        if not (isinstance(step.get("value"), str) and step.get("value").strip()):
            errs.append(f"{where}: kind 'language' needs a value (a menu item name or "
                        f"a CIQ code such as deu)")
    if kind == "phone":
        v = step.get("state", step.get("value"))
        if str(v).lower() not in PHONE_VALUES:
            errs.append(f"{where}: kind 'phone' needs state "
                        f"{' or '.join(PHONE_VALUES)}, got {v!r}")
    return errs


def prebuild_load_ix(job: Job) -> int | None:
    """Index of the LOAD whose build runs off the simulator's lane, if any.

    The rule, in one place for the broker (which starts the build) and the
    front-ends (which budget a wait for it): the job's FIRST LOAD, when it
    builds (``app_dir``, no ``prg``) and no SEED comes before it. A seeded LOAD
    must build with its own patch in the tree, so it builds in the lane."""
    for i, c in enumerate(job.chunks):
        if c.kind == ChunkKind.SEED:
            return None
        if c.kind == ChunkKind.LOAD:
            a = c.args or {}
            return i if a.get("app_dir") and not a.get("prg") else None
    return None


def prebuild_budget_s(job: Job) -> float:
    """Seconds the off-lane build of ``job`` may take: its LOAD's ``max_s``.

    That time is outside every chunk's own budget (the LOAD chunk then gets its
    whole ``max_s`` again for the push), so a client waiting for the job adds
    it (jobs.wait_budget). 0 when the job has no off-lane build."""
    ix = prebuild_load_ix(job)
    return job.chunks[ix].max_s if ix is not None else 0.0


# Chunk args the broker treats as filesystem paths (it resolves some of them
# itself, on the scheduler thread). See path_error.
PATH_ARGS = ("prg", "app_dir", "project", "fit", "out_dir")


def path_error(p: str) -> str | None:
    """Why ``p`` can never name a file on this OS, or None."""
    if "\0" in p:
        return "must not contain a NUL character"
    try:
        os.fsencode(p)
    except UnicodeError:
        return "is not encodable as a file name (a lone surrogate?)"
    return None


# A Connect IQ device id (venu3, fenix7xpro, approachs7042mm): the name of a
# directory under the SDK's Devices folder. It is joined into a path
# (Devices/<device>/simulator.json) and substituted into the build command
# template before shlex.split, so `../x`, an absolute path or a space must not
# get through: they read another directory's files or add build-script args.
_DEVICE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")   # used with fullmatch


def _record_errors(args: dict, where: str) -> list[str]:
    """RECORD's numbers, each only when present (absent ones take the session
    default). duration_s 0 captured no frame and then failed writing the GIF
    with an IndexError, after the LOAD had already run; a string failed inside
    the session with a TypeError."""
    def num(v):
        return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)

    def integer(v):
        return not isinstance(v, bool) and isinstance(v, int)

    errs = []
    a = args
    if "duration_s" in a and not (num(a["duration_s"]) and 0 < a["duration_s"] <= 600):
        errs.append(f"{where}: duration_s must be a number of seconds in (0, 600]")
    if "interval_ms" in a and not (integer(a["interval_ms"]) and 1 <= a["interval_ms"] <= 60_000):
        errs.append(f"{where}: interval_ms must be an integer in [1, 60000]")
    if "playback_ms" in a and not (integer(a["playback_ms"]) and 0 <= a["playback_ms"] <= 60_000):
        errs.append(f"{where}: playback_ms must be an integer in [0, 60000] (0: wall clock)")
    if "max_frames" in a and not (integer(a["max_frames"]) and a["max_frames"] >= 1):
        errs.append(f"{where}: max_frames must be a positive integer")
    return errs


def device_error(d) -> str | None:
    """Why ``d`` is not a device id, or None. Also asked of a chunk's own
    ``device`` argument, which the broker prefers over the job's."""
    if not isinstance(d, str):
        return f"must be a string, got {type(d).__name__}"
    if not _DEVICE_RE.fullmatch(d) or ".." in d or len(d) > MAX_DEVICE_LEN:
        return ("must be a device id (letters, digits, '_', '.', '-', at most "
                f"{MAX_DEVICE_LEN} characters), got {d[:80]!r}")
    return None


def name_error(n: str) -> str | None:
    """Why ``n`` cannot be an output file name (``<out_dir>/<n>.png``), or None.

    A plain file name only: a separator or ``..`` wrote the PNG/GIF outside
    out_dir, over whatever was there. Both separators on every OS, so a job
    that is valid on one platform is valid on all of them."""
    if any(c in n for c in "/\\:\0") or n in (".", "..") or len(n) > MAX_NAME_LEN:
        return ("must be a plain file name (no path separators, drive, NUL or '..', "
                f"at most {MAX_NAME_LEN} characters), got {n[:80]!r}")
    if (e := path_error(n)) is not None:
        return e
    return None


def validate_job(job: Job) -> list[str]:
    """Everything wrong with a submitted job, empty when it can be queued.

    Stdlib-only and side-effect free so the CLI could call it too; the broker
    calls it before the job ever reaches the table. A job that fails here is
    refused with every reason at once, rather than accepted and then failed
    one chunk at a time.
    """
    errs = []
    # JSON can put any type in any field. These went through unchecked until
    # fuzz/ tried it: `id: 7` was accepted and then unreachable by WAIT (which
    # names jobs by string), and `app: {...}` reached the session as a path.
    for name in ("app", "device", "owner", "label", "id"):
        v = getattr(job, name)
        if not isinstance(v, str):
            errs.append(f"{name} must be a string, got {type(v).__name__}")
    if isinstance(job.device, str) and (e := device_error(job.device)):
        errs.append(f"device {e}")
    if len(job.chunks) > MAX_CHUNKS:
        errs.append(f"job has {len(job.chunks)} chunks; at most {MAX_CHUNKS}")
    if not job.chunks:
        # Zero chunks is never runnable and never terminal: its WAIT hung to
        # the timeout and it kept the broker from ever idling out.
        errs.append("job has no chunks")
    if (e := validate_priority(job.priority)) is not None:
        errs.append(e)
    for i, c in enumerate(job.chunks):
        where = f"chunk {i} ({c.kind!r})"
        # Before the CHUNK_REQUIRED lookup: a list kind is unhashable, and the
        # refusal read "cannot use 'list' as a dict key" instead of this.
        req = CHUNK_REQUIRED.get(c.kind) if isinstance(c.kind, str) else None
        if req is None:
            errs.append(f"{where}: unknown chunk kind; expected one of "
                        f"{', '.join(sorted(CHUNK_REQUIRED))}")
            continue
        if not isinstance(c.args, dict):
            errs.append(f"{where}: args must be an object")
            continue
        if (e := _strings_error(where, c.args)) is not None:
            errs.append(e)
        # The broker prefers args["device"] over job.device (load/test chunks
        # carry one), and it reaches the build command's argv.
        if "device" in c.args and (e := device_error(c.args["device"])) is not None:
            errs.append(f"{where}: device {e}")
        if c.kind in (ChunkKind.SHOT, ChunkKind.RECORD):
            # <out_dir>/<name>.png|gif: both halves decide where a file lands
            # (the name is checked below, with the other path arguments).
            if (e := out_dir_error(where, c.args.get("out_dir"))) is not None:
                errs.append(e)
        for key in req:
            alts = key if isinstance(key, tuple) else (key,)
            # A non-empty STRING: every required arg is a path or a file name,
            # and `name: ["x"]` used to pass as merely truthy.
            if not any(isinstance(v := c.args.get(a), str) and v for a in alts):
                errs.append(f"{where}: missing {' or '.join(alts)} (a non-empty string)")
            # An alternative that is present must be a string too: `prg: 7`
            # beside a valid app_dir passed the check above, and the broker's
            # scheduler thread (not a chunk worker) calls os.path.abspath on it.
            for a in alts:
                if (v := c.args.get(a)) is not None and not isinstance(v, str):
                    errs.append(f"{where}: {a} must be a string, got {type(v).__name__}")
        # A path the OS cannot take: an embedded NUL (ValueError) or a lone
        # surrogate JSON can carry but os.fsencode cannot encode
        # (UnicodeEncodeError). The broker resolves these paths on its
        # scheduler thread, where either exception used to stop the daemon.
        for a in PATH_ARGS:
            if isinstance(v := c.args.get(a), str) and (e := path_error(v)):
                errs.append(f"{where}: {a} {e}")
        if c.kind in (ChunkKind.SHOT, ChunkKind.RECORD) and isinstance(
                v := c.args.get("name"), str) and v and (e := name_error(v)):
            errs.append(f"{where}: name {e}")
        if c.kind == ChunkKind.ACT:
            errs.extend(step_errors(c.args, where))
        elif c.kind == ChunkKind.LOAD and c.args.get("fit") is not None:
            if not (isinstance(c.args["fit"], str) and c.args["fit"]):
                errs.append(f"{where}: fit must be the path of a .fit/.gpx file")
        elif c.kind == ChunkKind.SHOT and c.args.get("marker") is not None:
            if not (isinstance(c.args["marker"], str) and c.args["marker"]):
                errs.append(f"{where}: marker must be a non-empty string")
            t = c.args.get("marker_timeout_s", 20)
            if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 600:
                errs.append(f"{where}: marker_timeout_s must be a number in (0, 600]")
        elif c.kind == ChunkKind.RECORD:
            errs.extend(_record_errors(c.args, where))
        elif c.kind == ChunkKind.REACH:
            steps = c.args.get("steps") or []
            if not isinstance(steps, list):
                errs.append(f"{where}: steps must be a list")
            elif len(steps) > MAX_STEPS:
                errs.append(f"{where}: {len(steps)} steps; at most {MAX_STEPS}")
            else:
                for j, st in enumerate(steps):
                    errs.extend(step_errors(st, f"{where} step {j + 1}"))
        for name in ("expected_s", "max_s"):
            if (e := _budget_error(where, name, getattr(c, name))) is not None:
                errs.append(e)
    return errs


# ── Request / response envelopes ─────────────────────────────────────────────
# Verbs the client sends. One JSON object per line.
class Op:
    SUBMIT = "submit"      # {op, job}                       -> {ok, job_id}
    WAIT = "wait"          # {op, job_id, timeout_s, on_hold?, held_poll_s?} -> {ok, job}
    STATUS = "status"      # {op}                     -> {ok, jobs:[...], current, hold}
    BUMP = "bump"          # {op, job_id, priority}          -> {ok}
    CANCEL = "cancel"      # {op, job_id}                    -> {ok}
    PING = "ping"          # {op} -> {ok, pid, uptime_s, version, install, as_app}
    PREFLIGHT = "preflight"  # {op, request?} -> {ok, passed, as_app, error?, ...}
    SHUTDOWN = "shutdown"  # {op}                            -> {ok}  (admin/tests)
    # Close the simulator app (`ciqkit sim quit`). Served by the scheduler thread
    # at a chunk boundary, like every session call. {op, force?} ->
    # {ok, was_running, still_running, cancelled: [job ids], hold}. Refused
    # with E_IN_USE while jobs are live outside a user hold, unless `force`,
    # which cancels them (error_code E_SIM_QUIT). See Broker._quit.
    QUIT = "quit"
    # A passive look at the watch screen for a viewer (never focuses, clicks or
    # launches anything; answered during a user hold too). {op, crop?} ->
    # {ok, png_b64, crop, captured_at, age_s, stale, source: live|cache|job,
    #  running_job, hold}. `crop` is one of PEEK_CROPS (default "display"); the
    # reply's `crop` is the one drawn ("watch" falls back to "display" when the
    # capture is not device art; a broker from before it omits the field).
    # See Broker._peek.
    PEEK = "peek"
    # The screens a job's own captures produced since `since`, from an
    # in-memory ring on the broker (60 frames / 30 MB, oldest out; at most one
    # per second plus the frame each chunk ends on; identical neighbours
    # skipped; passive PEEK grabs are not in it). Memory only: never focuses,
    # clicks or launches, answered during a user hold and during a chunk.
    # {op, since: epoch s, crop?: one of PEEK_CROPS, max?: 1..30} ->
    # {ok, frames: [{png_b64, captured_at, job, label, app, device_name, crop}]}, oldest first,
    # strictly after `since`; page by passing the last captured_at back. A
    # broker from before it answers "unknown op": read that as no frames.
    # See Broker._peek_history.
    PEEK_HISTORY = "peek_history"


# What a broker that has been told to stop answers a SUBMIT with. A client that
# sees it waits for that broker to exit and submits to a fresh one.
ERR_SHUTTING_DOWN = "broker is shutting down"

# Every error reply is {"ok": false, "error": <human text>, "code": <one of
# these>}. Front-ends branch on the code; the text is for people and may change.
# Matching the text instead is how a reworded message silently turned a retry
# into a failure.
E_SHUTTING_DOWN = "shutting_down"   # told to stop: wait for it to exit, resubmit
E_NO_SUCH_JOB = "no_such_job"       # unknown id (never submitted, or reaped)
E_INVALID = "invalid"               # well-formed request, unacceptable job/value
E_BAD_REQUEST = "bad_request"       # malformed request: not JSON, wrong types, op
E_WAIT_TIMEOUT = "wait_timeout"     # WAIT gave up; the job is still live (reply has it)
E_UNAUTHORIZED = "unauthorized"     # the TCP transport's token check failed
E_BUSY = "busy"                     # out of connection slots; retry shortly
E_INTERNAL = "internal"             # the broker failed answering, or no `code` at all
# The user holds the simulator (`ciqkit hold`). The job is still queued and runs
# by itself after the resume: not a failure, and NOT a reason to resubmit or
# retry. The reply carries `job` (as wait_timeout does) and `hold` (Hold.to_dict:
# until, resume_in_s, mode, reason).
E_HELD = "held"
# The user's Stop hold cancelled this job (or refused its SUBMIT). Final: it will
# not run by itself; the user decides when to start again.
E_USER_STOPPED = "user_stopped"
# PEEK: there is no simulator window to look at (not running, minimised, or on
# another Space). The reply's `reason` says which. Never fixed by launching one.
E_NO_SIMULATOR = "no_simulator"
# PEEK: a job is driving the simulator and no frame has been seen yet. Retry.
E_NO_FRAME = "no_frame"
# QUIT refused: jobs are using the simulator (or, with no broker, a script holds
# the `sim` lease). The reply names them: `running_job`, `jobs` (or `lease`).
# Nothing was closed; retry later, or pass `force`.
E_IN_USE = "in_use"
# A forced QUIT cancelled this job: someone closed the simulator under it. Final,
# like E_USER_STOPPED, but no hold is left behind: a new job may start it again.
E_SIM_QUIT = "sim_quit"
ERROR_CODES = frozenset({E_SHUTTING_DOWN, E_NO_SUCH_JOB, E_INVALID, E_BAD_REQUEST,
                         E_WAIT_TIMEOUT, E_UNAUTHORIZED, E_BUSY, E_INTERNAL,
                         E_HELD, E_USER_STOPPED, E_NO_SIMULATOR, E_NO_FRAME,
                         E_IN_USE, E_SIM_QUIT})

# A broker from before codes answers with text alone. Its exact messages, and
# the prefixes of the ones it built, so a newer client still tells them apart.
_LEGACY_EXACT = {ERR_SHUTTING_DOWN: E_SHUTTING_DOWN, "no such job": E_NO_SUCH_JOB,
                 "wait timeout": E_WAIT_TIMEOUT, "unauthorized": E_UNAUTHORIZED}
_LEGACY_PREFIX = (("bad request: ", E_BAD_REQUEST), ("unknown op ", E_BAD_REQUEST),
                  ("invalid job: ", E_INVALID),
                  ("broker is out of connection slots", E_BUSY))


def error_reply(code: str, message: str, **extra) -> dict:
    """The one shape of an error answer: ``ok`` false, human ``error``, ``code``."""
    return {"ok": False, "error": message, "code": code, **extra}


def error_code(reply: dict) -> str | None:
    """The code of an error reply; None when ``reply`` carries no error.

    A reply without ``code`` comes from an older broker: its text is matched
    against the messages that broker sent, and anything else is ``internal``.
    """
    if not isinstance(reply, dict) or not reply.get("error") or reply.get("ok"):
        return None
    code = reply.get("code")
    if isinstance(code, str) and code:
        return code
    text = str(reply["error"])
    if text in _LEGACY_EXACT:
        return _LEGACY_EXACT[text]
    for prefix, c in _LEGACY_PREFIX:
        if text.startswith(prefix):
            return c
    return E_INTERNAL


def dumps(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


def loads(line: bytes) -> dict:
    return json.loads(line.decode("utf-8"))


# Default socket + runtime dir.
#
# The socket is a COMMAND CHANNEL: a job can build a project and patch its
# source files. It therefore lives in a private, per-user, 0700 directory (see
# ciqkit.paths) so no other local account can submit jobs to it.
def runtime_dir() -> str:
    from ciqkit.paths import runtime_dir as _rt
    return _rt()


def socket_path() -> str:
    """The broker's endpoint: a unix socket, or on Windows the private file
    naming its loopback port and token (see :mod:`ciqkit.sim.transport`)."""
    import os
    override = os.environ.get("CIQSIM_SOCK")
    if override:
        return override
    from .transport import default_endpoint_name
    return os.path.join(runtime_dir(), default_endpoint_name())
