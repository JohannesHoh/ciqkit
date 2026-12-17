"""Scheduler + preemption unit tests with a mock SimSession.

Proves the broker core (priority ordering, chunk-boundary preemption, resume +
app reload, bump) independently of the real simulator. No GUI, no SDK, no
Connect IQ install required -- these run in CI on a plain Linux box.

Run: pytest tests/test_scheduler.py
"""
import os
import threading
import time

import pytest

from ciqkit.sim import broker as broker_mod
from ciqkit.sim import builder as builder_mod
from ciqkit.sim import prebuild as prebuild_mod
from ciqkit.sim import protocol as proto
from ciqkit.sim.broker import Broker
from ciqkit.sim.protocol import Job, Chunk, ChunkKind, Priority, JobState, Op
from ciqkit.sim.session import app_identity

broker_mod.leaselib = None  # no real 'sim' lease in unit tests


class FakeSession:
    """Records the order chunks execute in; small sleeps make timing realistic."""
    latest = None              # the fake the fake builder below reports to

    def __init__(self):
        FakeSession.latest = self
        # Builds off the lane go to sim/builder.py, not here (see fake_builder):
        # (app_dir, device, seeded at build time), and each one's (start, end).
        self.prebuilds = []
        self.prebuild_spans = []
        self.prebuild_s = 0.0
        self.prebuild_fails = None     # an error message, to fail every build
        # A threading.Event every build waits on after it is recorded as started,
        # when set: lets a test hold builds until it has queued everything,
        # instead of racing a fixed prebuild_s against a loaded CI machine.
        self.prebuild_gate = None
        self.seed_at = []              # when each seed landed
        self.current = None
        self.log = []          # list of (job_label, kind)
        self.lock = threading.Lock()
        self.act_s = 0.12
        self.act_s_by_label = {}   # label -> seconds, overrides act_s
        self.act_fails = False
        self.busy = []         # (start, end) of every session call
        self.seed_s = 0.0      # how long a seed takes to land
        self.seeds = 0
        self.restores = 0
        self.restarts = 0
        self.seeded = False
        self.builds = []       # (job_label, seeded_at_build_time)
        self.pushes = []       # (job_label, prg) of every load()
        self.load_kw = []      # the keyword arguments of every load()
        self.reach_s = 0.0

    def _rec(self, kind):
        with self.lock:
            self.log.append((getattr(self, "_label", "?"), kind))

    def _span(self, t0):
        """Record when this call occupied the session. Two overlapping spans
        mean two threads drove the simulator at once."""
        with self.lock:
            self.busy.append((t0, time.time()))

    def ensure(self, project="."):
        return {"ok": True}

    def build(self, *a, **k):
        # Who built, and whether another job's seed was patched in at the time.
        with self.lock:
            self.builds.append((getattr(self, "_label", "?"), self.seeded))
        return "fake.prg"

    def load(self, app, prg, device="venu3", **k):
        t0 = time.time()
        # Key the loaded app the way the real session does, so the broker's
        # reload check is exercised rather than bypassed.
        self.current = (app_identity(app, project=k.get("project"), prg=prg),
                        device)
        self._rec("LOAD:" + app)
        with self.lock:
            self.pushes.append((getattr(self, "_label", "?"), prg))
            self.load_kw.append(k)
        self._span(t0)
        return {"ok": True}

    def is_loaded(self, key, device):
        return self.current == (key, device)

    def act(self, *a, **k):
        t0 = time.time()
        self._rec("ACT")
        if self.act_fails:
            self._span(t0)
            return {"ok": False, "confirmed": False, "reason": "no-change"}
        time.sleep(self.act_s_by_label.get(getattr(self, "_label", None),
                                           self.act_s))
        self._span(t0)
        return {"ok": True, "confirmed": True}

    def shot(self, name, **k):
        t0 = time.time()
        self._rec("SHOT:" + name)
        self._span(t0)
        return {"ok": True, "path": name}

    def seed(self, app_dir, consts=None, patches=None, force=False):
        self._rec("SEED")
        with self.lock:
            self.seed_at.append(time.time())
        time.sleep(self.seed_s)
        with self.lock:
            self.seeds += 1
        self.seeded = True
        return {"ok": True}

    def reach(self, steps, anchor=None, screen=None):
        t0 = time.time()
        self._rec("REACH")
        time.sleep(self.reach_s)
        self._span(t0)
        return {"ok": True, "screen": screen}

    def run_tests(self, prg, device="venu3", timeout_s=300):
        self._rec("TEST")
        time.sleep(0.3)
        return {"ok": True, "passed": 1, "failed": 0}

    def restore(self):
        with self.lock:
            self.restores += 1
        self.seeded = False
        return {"ok": True}

    def healthy(self):
        return True

    def restart(self, *a, **kw):
        with self.lock:
            self.restarts += 1
        self.current = None
        return {"ok": True}

    def _capture(self):
        return None


@pytest.fixture(autouse=True)
def fake_builder(monkeypatch, tmp_path):
    """The broker builds off the lane by calling sim/builder.py directly (never
    the session), so that is what is faked: it writes a real .prg -- the broker
    copies it into the job's private dir -- named like a real build's output."""
    n = [0]

    def build(app_dir, device, timeout_s, build_cmd, tests, tree_handle=None):
        fake = FakeSession.latest
        t0 = time.time()
        with fake.lock:
            n[0] += 1
            k = n[0]
            fake.prebuilds.append((app_dir, device, fake.seeded))
        if fake.prebuild_gate is not None:
            assert fake.prebuild_gate.wait(30), "the test never opened prebuild_gate"
        time.sleep(fake.prebuild_s)
        with fake.lock:
            fake.prebuild_spans.append((t0, time.time()))
        if fake.prebuild_fails:
            raise broker_mod.SimError(fake.prebuild_fails)
        out = tmp_path / f"build-{k}" / "bin"
        out.mkdir(parents=True)
        prg = out / (os.path.basename(app_dir.rstrip("/\\")) + ".prg")
        prg.write_bytes(f"{app_dir}|{device}|{k}".encode())
        return str(prg)
    monkeypatch.setattr(builder_mod, "build", build)


def _mk(app, label, prio, n_acts):
    chunks = [Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
                    expected_s=0.1, max_s=5)]
    for _ in range(n_acts):
        chunks.append(Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5))
    return Job(app=app, label=label, priority=prio, chunks=chunks)


def _run_broker():
    fake = FakeSession()
    b = Broker(session=fake)
    # tag the label onto the fake before each chunk via a wrapper on _dispatch
    orig = b._dispatch

    def dispatch(job, chunk, *a):
        fake._label = job.label
        return orig(job, chunk, *a)
    b._dispatch = dispatch
    th = threading.Thread(target=b.scheduler, daemon=True)
    th.start()
    return b, fake, th


def _wait_done(b, jid, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        j = b.jobs.get(jid)
        if j and j.state in (JobState.DONE, JobState.FAILED, JobState.CANCELLED):
            return j
        time.sleep(0.02)
    raise AssertionError(f"job {jid} did not finish")


def test_urgent_preempts_batch():
    b, fake, _ = _run_broker()
    batch = _mk("appB", "batch", Priority.BATCH, 6)
    b.handle({"op": Op.SUBMIT, "job": batch.to_dict()})
    time.sleep(0.25)  # let batch start
    urgent = _mk("appU", "urgent", Priority.URGENT, 2)
    b.handle({"op": Op.SUBMIT, "job": urgent.to_dict()})
    _wait_done(b, batch.id)
    _wait_done(b, urgent.id)
    b.handle({"op": Op.SHUTDOWN})

    seq = [lbl for (lbl, kind) in fake.log if kind == "ACT"]
    # Urgent's 2 acts must both complete before batch's final act.
    last_urgent = max(i for i, lbl2 in enumerate(seq) if lbl2 == "urgent")
    last_batch = max(i for i, lbl2 in enumerate(seq) if lbl2 == "batch")
    assert last_urgent < last_batch, f"urgent did not preempt: {seq}"
    # Batch must have paused (some batch acts before urgent, some after).
    b_positions = [i for i, lbl2 in enumerate(seq) if lbl2 == "batch"]
    u_positions = [i for i, lbl2 in enumerate(seq) if lbl2 == "urgent"]
    assert min(b_positions) < min(u_positions) < max(b_positions), \
        f"no interleave (batch not preempted mid-run): {seq}"
    # Resume must have re-loaded batch's app (current was appU after urgent).
    loads = [k for (_l, k) in fake.log if k.startswith("LOAD:appB")]
    assert len(loads) >= 2, f"batch app not reloaded on resume: {fake.log}"
    print("PASS test_urgent_preempts_batch:", seq)


def test_bump_reorders():
    b, fake, _ = _run_broker()
    a = _mk("appA", "A", Priority.NORMAL, 6)
    small = _mk("appS", "S", Priority.BATCH, 2)   # behind A (batch < normal)
    b.handle({"op": Op.SUBMIT, "job": a.to_dict()})
    time.sleep(0.05)
    b.handle({"op": Op.SUBMIT, "job": small.to_dict()})
    time.sleep(0.25)  # A running, S waiting
    b.handle({"op": Op.BUMP, "job_id": small.id, "priority": Priority.URGENT})
    _wait_done(b, small.id)
    _wait_done(b, a.id)
    b.handle({"op": Op.SHUTDOWN})

    seq = [lbl for (lbl, kind) in fake.log if kind == "ACT"]
    last_s = max(i for i, lbl2 in enumerate(seq) if lbl2 == "S")
    last_a = max(i for i, lbl2 in enumerate(seq) if lbl2 == "A")
    assert last_s < last_a, f"bump did not reorder: {seq}"
    print("PASS test_bump_reorders:", seq)


def test_fifo_within_tier():
    b, fake, _ = _run_broker()
    j1 = _mk("app1", "J1", Priority.NORMAL, 2)
    j2 = _mk("app2", "J2", Priority.NORMAL, 2)
    b.handle({"op": Op.SUBMIT, "job": j1.to_dict()})
    b.handle({"op": Op.SUBMIT, "job": j2.to_dict()})
    _wait_done(b, j1.id)
    _wait_done(b, j2.id)
    b.handle({"op": Op.SHUTDOWN})
    seq = [lbl for (lbl, kind) in fake.log if kind == "ACT"]
    # J1 submitted first -> its acts should all precede J2's (same tier, FIFO,
    # no preemption between equal-priority jobs).
    assert seq == ["J1", "J1", "J2", "J2"], f"not FIFO within tier: {seq}"
    print("PASS test_fifo_within_tier:", seq)



# --- cancel: a cancelled job stays cancelled, and gives the source back ------

def _wait_for(pred, timeout=10, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(f"{what} never happened")


def test_cancel_is_not_overwritten_by_the_chunk_that_was_in_flight():
    """The chunk boundary is the only preemption point, so a cancel lands while
    a chunk is still running. Reporting that job back as DONE tells the user the
    cancel failed *and* the work succeeded -- both wrong."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["C"] = 0.6
    job = _mk("appC", "C", Priority.NORMAL, 1)
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    _wait_for(lambda: any(k == "ACT" for (_l, k) in fake.log), what="the act started")
    b.handle({"op": Op.CANCEL, "job_id": job.id})
    # Deliberately not _wait_done: that returns the instant CANCELLED is set,
    # which is *before* the in-flight chunk lands. The overwrite happens when it
    # does, so wait for the chunk itself to finish.
    _wait_for(lambda: len(fake.busy) >= 2, what="the in-flight act finished")
    time.sleep(0.2)
    b.handle({"op": Op.SHUTDOWN})
    assert b.jobs[job.id].state == JobState.CANCELLED, \
        f"cancel was overwritten by {b.jobs[job.id].state}"


def test_cancel_stops_the_job_at_the_next_chunk_boundary():
    b, fake, _ = _run_broker()
    fake.act_s_by_label["C"] = 0.4
    job = _mk("appC", "C", Priority.NORMAL, 4)
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    _wait_for(lambda: any(k == "ACT" for (_l, k) in fake.log), what="the act started")
    b.handle({"op": Op.CANCEL, "job_id": job.id})
    _wait_done(b, job.id)
    time.sleep(0.6)   # long enough for another act to have slipped through
    b.handle({"op": Op.SHUTDOWN})
    acts = [k for (_l, k) in fake.log if k == "ACT"]
    assert len(acts) == 1, f"cancel did not stop the remaining chunks: {fake.log}"


def test_cancelling_a_seeded_job_puts_the_source_back():
    """Otherwise the user's Constants.mc stays patched until some unrelated job
    happens to finish -- and `ciqkit sim restore` refuses while the broker that
    owns the journal is alive, so there is no way out."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["S"] = 0.4
    job = Job(app="appS", label="S", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": "/tmp/x", "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    _wait_for(lambda: fake.seeded, what="the seed applied")
    b.handle({"op": Op.CANCEL, "job_id": job.id})
    _wait_done(b, job.id)
    _wait_for(lambda: not fake.seeded, what="the seed restored")
    b.handle({"op": Op.SHUTDOWN})


def test_a_paused_jobs_seed_survives_another_jobs_completion():
    """Only the job that applied a patch may undo it. Restoring whenever *any*
    job ends would unseed a job that is merely paused between chunks, and its
    next build would silently come out unseeded."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["seeded"] = 0.25
    seeded = Job(app="appS", label="seeded", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": "/tmp/x", "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
              expected_s=0.1, max_s=5),
    ] + [Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5) for _ in range(4)])
    b.handle({"op": Op.SUBMIT, "job": seeded.to_dict()})
    _wait_for(lambda: fake.seeded, what="the seed applied")
    urgent = _mk("appU", "urgent", Priority.URGENT, 1)
    b.handle({"op": Op.SUBMIT, "job": urgent.to_dict()})
    _wait_done(b, urgent.id)
    assert fake.seeded, "an unrelated job's completion unseeded a paused job"
    _wait_done(b, seeded.id)
    b.handle({"op": Op.SHUTDOWN})
    assert not fake.seeded, "the seeding job did not restore when it ended"


# --- a timed-out chunk must not leave a second driver on the simulator -------

def test_a_timed_out_chunk_is_reaped_before_the_next_job_runs():
    """A chunk that blows its max_s leaves its worker thread inside SimSession
    calls. Running the next job's chunk while it is alive puts two threads on
    the GUI -- the one thing this architecture exists to prevent."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["slow"] = 0.8
    slow = Job(app="appSlow", label="slow", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.05, max_s=0.05),   # will time out
    ])
    b.handle({"op": Op.SUBMIT, "job": slow.to_dict()})
    _wait_for(lambda: any(k == "ACT" for (_l, k) in fake.log), what="the slow act started")
    nxt = _mk("appN", "next", Priority.URGENT, 2)
    b.handle({"op": Op.SUBMIT, "job": nxt.to_dict()})
    j = _wait_done(b, slow.id)
    _wait_done(b, nxt.id)
    b.handle({"op": Op.SHUTDOWN})

    assert j.state == JobState.FAILED and "exceeded max_s" in (j.error or "")
    assert fake.restarts >= 1, "the sim was not restarted to unblock the worker"
    spans = sorted(fake.busy)
    for (s0, e0), (s1, _e1) in zip(spans, spans[1:]):
        assert s1 >= e0 - 0.01, \
            f"two session calls overlapped after a chunk timeout: {spans}"


# --- the job table must not grow without bound -------------------------------

def test_long_finished_jobs_are_dropped_from_the_table(monkeypatch):
    monkeypatch.setattr(broker_mod, "JOB_RETENTION_S", 0.2)
    b, _fake, _ = _run_broker()
    first = _mk("app1", "first", Priority.NORMAL, 1)
    b.handle({"op": Op.SUBMIT, "job": first.to_dict()})
    _wait_done(b, first.id)
    time.sleep(0.35)
    second = _mk("app2", "second", Priority.NORMAL, 1)   # wakes the scheduler
    b.handle({"op": Op.SUBMIT, "job": second.to_dict()})
    _wait_done(b, second.id)
    b.handle({"op": Op.SHUTDOWN})
    assert first.id not in b.jobs, "a long-finished job was never reaped"
    ids = [j["id"] for j in b.handle({"op": Op.STATUS})["jobs"]]
    assert first.id not in ids


def test_a_seed_that_lands_after_its_chunk_timed_out_is_still_restored():
    """The nasty interleaving: a SEED blows its max_s, the job fails, and only
    *then* does the patch land in the tree. If the failed job were recorded as
    the patch's owner, its _finish had already been and gone, so nothing would
    ever restore it -- and every later seeded job would fail with "a seed is
    already active". Ownership is recorded on the scheduler thread precisely so
    a late patch stays unowned, and an unowned patch has its restore scheduled
    by the chunk that applied it."""
    b, fake, _ = _run_broker()
    fake.seed_s = 0.5
    job = Job(app="appS", label="S", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": "/tmp/x", "consts": {"SEED_A": "true"}},
              expected_s=0.05, max_s=0.05),   # will time out
    ])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    j = _wait_done(b, job.id)
    assert j.state == JobState.FAILED
    # A counter, not the flag: the restore follows the late patch closely
    # enough that polling for `seeded` would miss the window.
    _wait_for(lambda: fake.seeds == 1, timeout=5, what="the late seed landed")
    _wait_for(lambda: not fake.seeded, timeout=5,
              what="the late seed was restored")
    assert b._seed_job_id is None, "a dead job was left owning the patch"
    b.handle({"op": Op.SHUTDOWN})


# --- nav: the reach step must report what actually happened ------------------

def _reach(b, fake, steps, anchor=None, ocr_result=None):
    """Drive the real SimSession.reach against the FakeSession.

    reach() lives on the session, not the broker -- it is simulator work. Bound
    to the fake, this exercises the real recipe logic with no GUI.
    """
    from ciqkit.sim import ocr as ocr_mod
    from ciqkit.sim.session import SimSession
    orig = ocr_mod.contains_any
    ocr_mod.contains_any = lambda img, anchors: ocr_result
    try:
        return SimSession.reach(fake, steps, anchor=anchor, screen="settings")
    finally:
        ocr_mod.contains_any = orig


def test_a_gesture_that_did_not_land_stops_the_recipe():
    """Step results used to be discarded, so a nav whose every tap missed still
    reported that it had arrived."""
    b, fake, _ = _run_broker()
    fake.act_fails = True
    r = _reach(b, fake, [{"kind": "tap"}, {"kind": "tap"}, {"kind": "tap"}])
    b.handle({"op": Op.SHUTDOWN})
    assert r["ok"] is False
    # 1-based with a total: "step 0" was read as "the first step".
    assert "step 1 of 3" in r["error"] and "confirm" in r["error"]
    acts = [k for (_l, k) in fake.log if k == "ACT"]
    assert len(acts) == 1, "the recipe kept going after a gesture missed"


def test_an_unavailable_ocr_backend_does_not_fail_a_nav():
    """contains_any returns None with no backend. bool(None) is False, which
    made every anchored nav fail on a machine without OCR."""
    b, fake, _ = _run_broker()
    r = _reach(b, fake, [{"kind": "tap"}], anchor=["SETTINGS"], ocr_result=None)
    b.handle({"op": Op.SHUTDOWN})
    assert r["ok"] is True and r["anchor"] is None


def test_a_contradicted_anchor_fails_the_nav():
    b, fake, _ = _run_broker()
    r = _reach(b, fake, [{"kind": "tap"}], anchor=["SETTINGS"], ocr_result=False)
    b.handle({"op": Op.SHUTDOWN})
    assert r["ok"] is False and r["anchor"] is False


def test_a_matched_anchor_passes_the_nav():
    b, fake, _ = _run_broker()
    r = _reach(b, fake, [{"kind": "tap"}], anchor=["SETTINGS"], ocr_result=True)
    b.handle({"op": Op.SHUTDOWN})
    assert r["ok"] is True and r["anchor"] is True


# ── priority aging ────────────────────────────────────────────────────────────
def test_a_long_waiting_batch_job_never_outranks_a_fresh_urgent_one():
    """Aging must not promote a job all the way to URGENT.

    It used to: aging floored at URGENT (0), so any job that had waited four
    tiers compared EQUAL to a real urgent job and `_runnable`'s created
    tie-break then handed the simulator to the older one. A regression run
    queued three minutes ago beat a screenshot submitted a second ago -- the
    exact inversion of the documented guarantee.
    """
    now = time.time()
    old_batch = Job(app="b", label="batch", priority=Priority.BATCH, chunks=[])
    old_batch.waiting_since = now - 3600           # waited an hour
    fresh_urgent = Job(app="u", label="urgent", priority=Priority.URGENT, chunks=[])
    fresh_urgent.waiting_since = now

    assert fresh_urgent.effective_priority(now) < old_batch.effective_priority(now)
    # ...and the aged batch job still overtakes an equally fresh NORMAL one,
    # which is what aging is actually for.
    fresh_normal = Job(app="n", label="normal", priority=Priority.NORMAL, chunks=[])
    fresh_normal.waiting_since = now
    assert old_batch.effective_priority(now) < fresh_normal.effective_priority(now)


def test_aging_counts_waiting_time_not_running_time():
    """A job that holds the simulator must not promote itself while it runs."""
    now = time.time()
    j = Job(app="b", label="batch", priority=Priority.BATCH, chunks=[])
    j.waiting_since = now - 90                    # waited two tiers
    j.mark_running(now)
    banked = j.effective_priority(now)
    # An hour of RUNNING later, its priority has not moved.
    assert j.effective_priority(now + 3600) == banked


def test_the_broker_ignores_a_client_supplied_aging_clock():
    """`created` arrives over the wire; the aging clock must not.

    A job dict echoed by `status` (or hand-rolled) carries a `created` far in
    the past. If that drove aging, re-submitting one would hand it permanent
    top priority.
    """
    b, _fake, _ = _run_broker()
    stale = _mk("appX", "X", Priority.BATCH, 1)
    d = stale.to_dict()
    d["created"] = time.time() - 86400
    d["waiting_since"] = time.time() - 86400
    d["waited_total"] = 86400.0
    b.handle({"op": Op.SUBMIT, "job": d})
    accepted = b.jobs[stale.id]
    assert accepted.waited_s() < 5.0, "client-supplied waiting time was trusted"
    assert accepted.effective_priority() == float(Priority.BATCH)
    b.handle({"op": Op.SHUTDOWN})


# ── the pre-chunk reload ──────────────────────────────────────────────────────
def test_a_wedged_reload_does_not_stall_the_whole_broker():
    """The reload before a screen-touching chunk must respect its own max_s.

    It used to run inline on the scheduler thread: no budget, no preemption
    point, no zombie recovery. A reload is a full build + push + verify, so a
    simulator that wedged there stalled every queued job for minutes -- and it
    fires right after a preemption, when an interactive job is already waiting.
    """
    b, fake, _ = _run_broker()
    slow = threading.Event()

    def wedged_load(app, prg, device="venu3", **k):
        fake._rec("LOAD:" + app)
        if app == "appB":
            slow.wait(30)     # never released within the test
        fake.current = (app_identity(app, project=k.get("project"), prg=prg),
                        device)
        return {"ok": True}

    batch = _mk("appB", "batch", Priority.BATCH, 4)
    for c in batch.chunks:
        c.max_s = 0.4
    urgent = _mk("appU", "urgent", Priority.URGENT, 1)

    b.handle({"op": Op.SUBMIT, "job": batch.to_dict()})
    time.sleep(0.3)                       # batch is running
    fake.load = wedged_load               # its RESUME reload will wedge
    b.handle({"op": Op.SUBMIT, "job": urgent.to_dict()})

    # The urgent job must still complete: batch's wedged reload is bounded and
    # fails its own job rather than the broker.
    _wait_done(b, urgent.id, timeout=25)
    j = _wait_done(b, batch.id, timeout=25)
    slow.set()
    b.handle({"op": Op.SHUTDOWN})
    assert j.state == JobState.FAILED
    # The reload is the job's own LOAD, rewound to and re-run under its budget.
    assert j.error == "chunk 'load' exceeded max_s=0.4s", j.error
    assert j.chunk_ix == 0, "the job did not rewind to its LOAD"


def test_a_failed_reload_wakes_waiters_immediately():
    """The reload path used to fail a job without the lock, and so without a
    `cond.notify_all()`. A client blocked in WAIT then learned nothing until
    the next 2 s poll tick -- it got the right answer by accident, late.
    """
    b, fake, _ = _run_broker()

    def boom(*a, **k):
        fake._rec("LOAD:boom")
        raise RuntimeError("push failed")

    fake.act_s = 0.3
    job = _mk("appB", "B", Priority.NORMAL, 6)
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    time.sleep(0.4)                       # let the first LOAD + ACT run
    fake.load = boom
    fake.current = None                   # force a reload before the next ACT

    t0 = time.time()
    r = b._wait(job.id, timeout_s=10)     # blocks on the condition variable
    elapsed = time.time() - t0
    b.handle({"op": Op.SHUTDOWN})

    assert r["ok"] is False
    assert r["job"]["error"] == "load: push failed", r["job"]["error"]
    assert elapsed < 1.5, \
        f"waiter was not notified; it only woke on the poll tick ({elapsed:.1f}s)"


# ── the wire is not the job table ─────────────────────────────────────────────
def test_a_client_cannot_submit_a_job_that_claims_to_be_finished():
    """`state` and `results` used to be read straight off the wire.

    `ciqkit sim status` emits exactly such a dict, and echoing one back to
    retry is the obvious thing to do -- so a job could arrive already DONE with
    a fabricated results list. The scheduler skipped it as terminal and WAIT
    returned ok=True in microseconds, quoting a screenshot path that was never
    captured. The simulator was never touched.
    """
    b, fake, _ = _run_broker()
    job = _mk("appX", "X", Priority.NORMAL, 1)
    d = job.to_dict()
    d["state"] = JobState.DONE
    d["results"] = [{"kind": "shot", "result": {"path": "/tmp/never-taken.png"}}]
    b.handle({"op": Op.SUBMIT, "job": d})

    j = _wait_done(b, job.id, timeout=15)
    b.handle({"op": Op.SHUTDOWN})
    assert j.state == JobState.DONE
    kinds = [r["kind"] for r in j.results]
    assert ChunkKind.LOAD in kinds and ChunkKind.ACT in kinds, \
        f"the job was skipped rather than run: {j.results}"
    assert not any("never-taken" in str(r) for r in j.results), \
        "a fabricated result survived submission"


def test_a_client_cannot_submit_a_job_that_skips_its_own_chunks():
    """`chunk_ix` off the wire let a job start past its SEED and LOAD."""
    b, fake, _ = _run_broker()
    job = _mk("appY", "Y", Priority.NORMAL, 1)
    d = job.to_dict()
    d["chunk_ix"] = len(job.chunks)      # "already done everything"
    b.handle({"op": Op.SUBMIT, "job": d})
    j = _wait_done(b, job.id, timeout=15)
    b.handle({"op": Op.SHUTDOWN})
    assert b.jobs[job.id].chunk_ix == len(job.chunks)
    assert [r["kind"] for r in j.results] == [ChunkKind.LOAD, ChunkKind.ACT], \
        f"chunks were skipped: {j.results}"


# ── the sim lease ─────────────────────────────────────────────────────────────
def test_a_job_fails_rather_than_driving_a_simulator_someone_else_holds():
    """The broker used to log a warning on LeaseTimeout and drive anyway.

    That voided the lease's whole contract -- "scripts that drive the simulator
    without going through the broker still serialise against it" -- at exactly
    the moment it mattered, since a timeout means someone else is on the GUI
    right now.
    """
    class _Boom(RuntimeError):
        pass

    class _FakeLeases:
        LeaseTimeout = _Boom

        @staticmethod
        def lease(*a, **k):
            raise _Boom("held by someone else")

        @staticmethod
        def status():
            return [{"resource": "sim", "pid": 4242, "who": "another-run",
                     "alive": True}]

    b, fake, _ = _run_broker()
    b._sim_lease_cm = None
    broker_mod.leaselib = _FakeLeases
    try:
        job = _mk("appL", "L", Priority.NORMAL, 1)
        b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
        j = _wait_done(b, job.id, timeout=15)
    finally:
        broker_mod.leaselib = None
        b.handle({"op": Op.SHUTDOWN})
    assert j.state == JobState.FAILED
    assert "lease" in (j.error or "") and "4242" in (j.error or ""), j.error
    assert not fake.log, f"the simulator was driven anyway: {fake.log}"


# ── scheduler-thread survival ─────────────────────────────────────────────────
def test_a_systemexit_from_the_session_does_not_silently_kill_the_scheduler():
    """The capture layer used to `sys.exit(1)` on a failed simulator launch.

    SystemExit is a BaseException, so `_reap_zombie`'s `except Exception`
    guard let it through and killed the scheduler thread. The daemon stayed up
    and kept accepting jobs it would never run. Now it must fail the queue and
    stop instead of hanging.
    """
    b, fake, th = _run_broker()

    def boom(*a, **kw):
        raise SystemExit(1)
    fake.restart = boom
    # A chunk that blows its max_s hands its worker to the reaper, which
    # restarts the simulator -- the path that used to lose the thread.
    fake.act_s = 5.0
    job = _mk("appZ", "Z", Priority.NORMAL, 1)
    job.chunks[-1].max_s = 0.2
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})

    th.join(timeout=20)
    assert not th.is_alive(), "scheduler thread is wedged"
    j = b.jobs[job.id]
    assert j.state in (JobState.FAILED, JobState.CANCELLED), \
        f"job left in {j.state}; a client would wait on it forever"
    assert b._stop, "broker did not stop after losing its scheduler"


if __name__ == "__main__":
    test_fifo_within_tier()
    test_urgent_preempts_batch()
    test_bump_reorders()
    print("\nALL SCHEDULER TESTS PASSED")


def _test_job(result):
    class S(FakeSession):
        def run_tests(self, prg, device="venu3", timeout_s=300):
            return result
    b = Broker()
    b.session = S()
    th = threading.Thread(target=b.scheduler, daemon=True)
    th.start()
    job = Job(app="a", label="t", priority=Priority.BATCH,
              chunks=[Chunk(ChunkKind.TEST_BATCH, {"prg": "x.prg"},
                            expected_s=0.1, max_s=5)])
    jid = b.handle({"op": Op.SUBMIT, "job": job.to_dict()})["job_id"]
    j = _wait_done(b, jid)
    b.handle({"op": Op.SHUTDOWN})
    return j


def test_a_green_test_chunk_finishes_the_job():
    assert _test_job({"ok": True, "passed": 1, "failed": 0}).state == JobState.DONE


def test_an_unreachable_simulator_fails_the_job_but_keeps_the_result():
    res = {"ok": False, "reason": "simulator-unreachable", "passed": 0, "failed": 0}
    j = _test_job(res)
    assert j.state == JobState.FAILED
    assert "simulator-unreachable" in j.error
    assert j.results[-1]["result"] == res


def test_failing_zero_and_malformed_test_results_fail_the_job():
    for res in ({"ok": False, "passed": 2, "failed": 1, "reason": None},
                {"ok": False, "reason": "zero-tests"},
                {"ok": False, "reason": "timeout"}, None, {}):
        assert _test_job(res).state == JobState.FAILED, res


# ── a seed is not chunk-local, and a checkout is not a build ─────────────────

def test_another_jobs_build_of_a_seeded_tree_waits_for_the_restore():
    """A seed stays patched into the source across chunk boundaries. An urgent
    job that preempted in that window built the tree with the other job's
    SEED_* values in it, and reported its screenshot as verified."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["seeded"] = 0.15
    seeded = Job(app="appP", label="seeded", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": "/tmp/projP", "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "device": "venu3"},
              expected_s=0.1, max_s=5),
    ] + [Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5) for _ in range(3)] + [
        Chunk(ChunkKind.RESTORE, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": seeded.to_dict()})
    _wait_for(lambda: fake.seeded, what="the seed applied")
    plain = Job(app="appP", label="plain", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "device": "venu3"},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "p"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": plain.to_dict()})
    assert _wait_done(b, plain.id).state == JobState.DONE
    assert _wait_done(b, seeded.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    # The plain job's build runs off the lane; it was held back until the
    # restore, so it never saw the seed.
    assert fake.prebuilds == [("/tmp/projP", "venu3", False)], \
        f"the unseeded job built the other job's seeded tree: {fake.prebuilds}"
    assert all(label == "seeded" for (label, _s) in fake.builds), fake.builds


def test_a_seeded_tree_does_not_hold_up_unrelated_work():
    """The seed window blocks only what it would corrupt: a pre-built .prg on
    another project still preempts as usual."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["seeded"] = 0.25
    seeded = Job(app="appP", label="seeded", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": "/tmp/projP", "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "device": "venu3"},
              expected_s=0.1, max_s=5),
    ] + [Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5) for _ in range(4)] + [
        Chunk(ChunkKind.RESTORE, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": seeded.to_dict()})
    _wait_for(lambda: fake.seeded, what="the seed applied")
    urgent = _mk("appU", "urgent", Priority.URGENT, 1)
    b.handle({"op": Op.SUBMIT, "job": urgent.to_dict()})
    _wait_done(b, urgent.id)
    assert b.jobs[seeded.id].state not in (JobState.DONE, JobState.FAILED), \
        "the urgent job waited for the whole seeded job instead of preempting it"
    _wait_done(b, seeded.id)
    b.handle({"op": Op.SHUTDOWN})


def test_a_resumed_job_reloads_after_another_build_of_the_same_checkout():
    """Two jobs on one project share the loaded-app key, so "my app is loaded"
    was true after the other job pushed ITS build -- and the resumed job shot
    that build. Any push since a job's own LOAD forces a reload."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["first"] = 0.2
    first = Job(app="appP", label="first", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.LOAD, {"prg": "/tmp/projP/bin/a.prg", "project": "/tmp/projP",
                               "device": "venu3"}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "a"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": first.to_dict()})
    _wait_for(lambda: ("first", "ACT") in fake.log, what="the first job's act")
    second = Job(app="appP", label="second", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.LOAD, {"prg": "/tmp/projP/bin/b.prg", "project": "/tmp/projP",
                               "device": "venu3", "force": True},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "b"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": second.to_dict()})
    _wait_done(b, second.id)
    _wait_done(b, first.id)
    b.handle({"op": Op.SHUTDOWN})
    assert fake.pushes[-1] == ("first", "/tmp/projP/bin/a.prg"), \
        f"the first job resumed on the second job's build: {fake.pushes}"
    shot_ix = fake.log.index(("first", "SHOT:a"))
    assert ("first", "LOAD:appP") in fake.log[fake.log.index(("second", "SHOT:b")):shot_ix]


def test_a_resumed_job_replays_its_navigation_before_the_shot():
    """Re-pushing the app is not a resume: it boots on its first screen. A job
    preempted between REACH and SHOT used to reload and then shoot the start
    screen under the target screen's name. It rewinds to its LOAD instead."""
    b, fake, _ = _run_broker()
    fake.reach_s = 0.3
    nav = Job(app="appA", label="nav", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.LOAD, {"prg": "/tmp/projA/bin/a.prg", "project": "/tmp/projA",
                               "device": "venu3"}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.REACH, {"screen": "target", "steps": [{"kind": "tap"}]},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "target"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": nav.to_dict()})
    _wait_for(lambda: ("nav", "REACH") in fake.log, what="the nav job's reach")
    b.handle({"op": Op.SUBMIT, "job": _mk("appU", "urgent", Priority.URGENT, 0).to_dict()})
    j = _wait_done(b, nav.id)
    b.handle({"op": Op.SHUTDOWN})
    assert j.state == JobState.DONE, j.error
    after = fake.log[fake.log.index(("urgent", "LOAD:appU")):]
    assert after.index(("nav", "LOAD:appA")) < after.index(("nav", "REACH")) \
        < after.index(("nav", "SHOT:target")), \
        f"the shot did not follow a fresh load + navigation: {fake.log}"
    assert [r["kind"] for r in j.results] == ["load", "reach", "shot"], j.results


def test_a_rewind_pushes_the_jobs_own_build_not_the_shared_output_path():
    """bin/NAME.prg is the same path for every device and every job. Caching it
    on the LOAD meant a resumed job pushed whatever was built there LAST -- here
    another job's fr965 build into a venu3 session. Each job's build is copied
    into its own private dir, and a rewind re-pushes that copy: no rebuild."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["venu"] = 0.3
    venu = Job(app="appP", label="venu", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "project": "/tmp/projP",
                               "device": "venu3"}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "v"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": venu.to_dict()})
    _wait_for(lambda: ("venu", "ACT") in fake.log, what="the venu job's act")
    fr = Job(app="appP", label="fr", priority=Priority.URGENT, device="fr965", chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "project": "/tmp/projP",
                               "device": "fr965"}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "f"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": fr.to_dict()})
    _wait_done(b, fr.id)
    j = _wait_done(b, venu.id)
    assert j.state == JobState.DONE, j.error
    assert j.rewinds == 1
    b.handle({"op": Op.SHUTDOWN})
    venu_pushes = [prg for (label, prg) in fake.pushes if label == "venu"]
    assert len(venu_pushes) == 2 and venu_pushes[0] == venu_pushes[1], fake.pushes
    assert [d for (_a, d, _s) in fake.prebuilds] == ["venu3", "fr965"], \
        f"the rewind rebuilt instead of re-pushing its own build: {fake.prebuilds}"
    assert fake.builds == [], f"a build ran in the lane: {fake.builds}"
    fr_push = next(prg for (label, prg) in fake.pushes if label == "fr")
    assert fr_push != venu_pushes[0]
    assert os.path.basename(venu_pushes[0]) == "projP.prg", \
        "the copy must keep the build's name: storage is keyed on it"


def test_a_bumped_job_whose_reload_would_build_a_seeded_tree_waits():
    """The seed gate looked only at the literal next chunk. A job paused before
    an ACT, bumped while another job's seed was live, rebuilt that tree on its
    reload and shot the seeded app as its own."""
    b, fake, _ = _run_broker()
    fake.act_s_by_label["plain"] = 0.3
    fake.act_s_by_label["seeded"] = 0.15
    plain = Job(app="appP", label="plain", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "project": "/tmp/projP",
                               "device": "venu3"}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "p"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": plain.to_dict()})
    _wait_for(lambda: ("plain", "ACT") in fake.log, what="the plain job's act")
    seeded = Job(app="appP", label="seeded", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": "/tmp/projP", "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "project": "/tmp/projP",
                               "device": "venu3"}, expected_s=0.1, max_s=5),
    ] + [Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5) for _ in range(3)] + [
        Chunk(ChunkKind.RESTORE, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": seeded.to_dict()})
    _wait_for(lambda: ("seeded", "LOAD:appP") in fake.log, what="the seeded load")
    # Same tier, created earlier: without the gate it wins the next boundary.
    b.handle({"op": Op.BUMP, "job_id": plain.id, "priority": Priority.URGENT})
    assert _wait_done(b, plain.id).state == JobState.DONE
    assert _wait_done(b, seeded.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    # Its rewind re-pushed its own prebuilt copy, made before the seed went
    # in -- it built nothing while the seed was live.
    assert ("plain", True) not in fake.builds and ("plain", False) not in fake.builds, \
        f"the bumped job rebuilt the tree in the lane: {fake.builds}"
    assert fake.prebuilds == [("/tmp/projP", "venu3", False)], fake.prebuilds


def test_a_job_does_not_rewind_to_a_load_it_just_ran():
    """The session keys the loaded app by project or the .prg's directory; a
    LOAD with only app_dir used to be re-derived differently here, so the job
    found its own fresh push "not loaded" -- a rebuild before every gesture
    then, and with rewinding, a loop that never reached the next chunk."""
    b, fake, _ = _run_broker()
    job = Job(app="appP", label="solo", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projP", "device": "venu3"},
              expected_s=0.1, max_s=5),
    ] + [Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5) for _ in range(3)])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    assert _wait_done(b, job.id, timeout=5).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    assert [k for (_l, k) in fake.log] == ["LOAD:appP"] + ["ACT"] * 3, fake.log


# ── stopping: never a second driver, never a silent drop ─────────────────────

def test_a_worker_that_cannot_be_stopped_stops_the_broker(monkeypatch):
    """After the grace period the broker used to "continue anyway" with the
    stuck worker still on the GUI -- running the next job beside it and, when
    idle, handing the `sim` lease to whoever wanted it."""
    monkeypatch.setattr(broker_mod, "ZOMBIE_GRACE_S", 0.3)
    b, fake, th = _run_broker()
    fake.act_s_by_label["stuck"] = 2.0          # restart() does not unblock it
    stuck = Job(app="appS", label="stuck", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.05, max_s=0.05),
    ])
    b.handle({"op": Op.SUBMIT, "job": stuck.to_dict()})
    _wait_for(lambda: ("stuck", "ACT") in fake.log, what="the stuck act started")
    nxt = _mk("appN", "next", Priority.URGENT, 1)
    b.handle({"op": Op.SUBMIT, "job": nxt.to_dict()})
    j = _wait_done(b, nxt.id)
    th.join(5)
    assert j.state == JobState.FAILED and "two threads" in (j.error or ""), j.error
    assert not th.is_alive() and b._stop, "the broker kept going"
    assert not any(lbl == "next" for (lbl, _k) in fake.log), \
        f"a chunk ran beside the stuck worker: {fake.log}"


def test_shutdown_fails_queued_jobs_and_ends_the_running_one_at_its_boundary():
    """SHUTDOWN only raised a flag: queued jobs were never told, and the process
    exited under the scheduler, so every WAIT ended in a dropped socket."""
    b, fake, th = _run_broker()
    fake.act_s_by_label["running"] = 0.4
    running = _mk("appR", "running", Priority.URGENT, 3)
    queued = _mk("appQ", "queued", Priority.BATCH, 1)
    b.handle({"op": Op.SUBMIT, "job": running.to_dict()})
    b.handle({"op": Op.SUBMIT, "job": queued.to_dict()})
    _wait_for(lambda: ("running", "ACT") in fake.log, what="the first act started")
    b.handle({"op": Op.SHUTDOWN})
    q = b.jobs[queued.id]
    assert q.state == JobState.FAILED and "shutting down" in (q.error or ""), q.error
    assert b.jobs[running.id].state == JobState.RUNNING, \
        "the job in flight was failed under its own running chunk"
    th.join(5)
    assert not th.is_alive()
    r = b.jobs[running.id]
    assert r.state == JobState.FAILED and "shut down" in (r.error or ""), r.error
    assert sum(1 for (lbl, k) in fake.log if lbl == "running" and k == "ACT") == 1, \
        "the scheduler started another chunk after SHUTDOWN"


def test_one_lease_timeout_fails_every_queued_job_at_once():
    """Each queued job used to pay the full lease timeout in turn against the
    same holder: ten screens, ten serial timeouts."""
    calls = []

    class _Boom(RuntimeError):
        pass

    class _FakeLeases:
        LeaseTimeout = _Boom

        @staticmethod
        def lease(*a, **k):
            calls.append(1)
            time.sleep(0.3)
            raise _Boom("held by someone else")

        @staticmethod
        def status():
            return []

    b, fake, _ = _run_broker()
    broker_mod.leaselib = _FakeLeases
    try:
        jobs = [_mk(f"app{i}", f"j{i}", Priority.NORMAL, 1) for i in range(3)]
        for job in jobs:
            b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
        done = [_wait_done(b, job.id, timeout=10) for job in jobs]
    finally:
        broker_mod.leaselib = None
        b.handle({"op": Op.SHUTDOWN})
    assert all(j.state == JobState.FAILED and "lease" in (j.error or "") for j in done)
    assert len(calls) == 1, f"the lease was waited on {len(calls)} times"
    assert not fake.log


# --- request path: STATUS, the load-gen table, the seed gate, budgets --------

class _FlippingCurrent(FakeSession):
    """`current` changes under the reader: the scheduler thread reassigns it
    without the broker lock (a restart sets it to None)."""
    _reads = 0

    @property
    def current(self):
        self._reads += 1
        return ("app", "venu3") if self._reads % 2 else None

    @current.setter
    def current(self, v):
        pass


def test_status_survives_the_loaded_app_vanishing_between_two_reads():
    b = Broker(session=_FlippingCurrent())
    r = b.handle({"op": Op.STATUS})
    assert r["ok"] is True, r
    assert r["loaded"] == ["app", "venu3"]


def test_a_cancelled_paused_jobs_load_generation_is_reaped_with_it(monkeypatch):
    """CANCEL of a job that is not running never passes through _finish, so
    only the table reaper can drop its _job_load_gen entry."""
    monkeypatch.setattr(broker_mod, "JOB_RETENTION_S", 0.2)
    b, fake, _ = _run_broker()
    fake.act_s_by_label["urgent"] = 0.4
    batch = _mk("appA", "batch", Priority.BATCH, 4)
    b.handle({"op": Op.SUBMIT, "job": batch.to_dict()})
    _wait_for(lambda: batch.id in b._job_load_gen, what="the batch job loaded")
    urgent = _mk("appB", "urgent", Priority.URGENT, 1)
    b.handle({"op": Op.SUBMIT, "job": urgent.to_dict()})
    _wait_for(lambda: b.jobs[batch.id].state == JobState.PAUSED,
              what="the batch job was preempted")
    b.handle({"op": Op.CANCEL, "job_id": batch.id})
    _wait_done(b, urgent.id)
    time.sleep(0.35)
    waker = _mk("appC", "waker", Priority.NORMAL, 0)   # runs the reaper again
    b.handle({"op": Op.SUBMIT, "job": waker.to_dict()})
    _wait_done(b, waker.id)
    b.handle({"op": Op.SHUTDOWN})
    assert batch.id not in b.jobs
    assert b._job_load_gen == {}, b._job_load_gen


def _seeded_then_cancelled(fake, app_dir):
    """A broker whose seed owner has been cancelled, its restore not yet run,
    and a second job queued to build the same tree. No scheduler thread: the
    test plays the scheduler's steps itself, so the window between CANCEL and
    the restore -- narrow in the live loop -- is held open."""
    b = Broker(session=fake)
    # Prebuilding off (CIQSIM_BUILD_WORKERS=0): these tests play the
    # scheduler's steps by hand, and a build in the pool is not one of them.
    b._pool = None
    owner = Job(app="appP", label="owner", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": app_dir, "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": owner.to_dict()})
    b._run_chunk(b.jobs[owner.id], b.jobs[owner.id].chunks[0])
    assert b._seed_job_id == owner.id and fake.seeded
    b.handle({"op": Op.CANCEL, "job_id": owner.id})
    plain = Job(app="appP", label="plain", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": app_dir, "device": "venu3"},
              expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": plain.to_dict()})
    return b, plain


def test_a_cancelled_seed_owner_gates_builds_until_its_restore_ran(tmp_path):
    fake = FakeSession()
    b, plain = _seeded_then_cancelled(fake, str(tmp_path))
    with b.cond:
        assert b._runnable() is None, \
            "a build of the seeded tree was runnable before the restore"
    b._restore_if_pending()
    assert fake.restores == 1 and not fake.seeded
    with b.cond:
        assert b._runnable() is b.jobs[plain.id]


def test_a_restore_that_raises_keeps_the_gate_and_is_retried(tmp_path):
    class FlakyRestore(FakeSession):
        fail = True

        def restore(self):
            if self.fail:
                raise OSError("disk full")
            return super().restore()

    fake = FlakyRestore()
    b, plain = _seeded_then_cancelled(fake, str(tmp_path))
    b._restore_if_pending()
    with b.cond:
        assert b._runnable() is None, "a failed restore dropped the seed gate"
        assert b._seed_job_id is not None and b._restore_pending
    fake.fail = False
    b._restore_if_pending()          # next round, inside the backoff: no retry
    assert fake.restores == 0, "a retry ran back to back with the failure"
    with b.cond:
        assert b._runnable() is None
    b._restore_next_at = 0.0         # the backoff has run out
    b._restore_if_pending()
    assert fake.restores == 1
    with b.cond:
        assert b._seed_job_id is None
        assert b._runnable() is b.jobs[plain.id]


def test_a_restore_that_keeps_failing_fails_the_jobs_it_gates(tmp_path):
    class BrokenRestore(FakeSession):
        def restore(self):
            raise OSError("No such file or directory")

    b, plain = _seeded_then_cancelled(BrokenRestore(), str(tmp_path))
    for _ in range(5):               # many attempts, all inside the window
        b._restore_next_at = 0.0
        b._restore_if_pending()
        with b.cond:
            b._fail_seed_gated_locked()
        assert b.jobs[plain.id].state not in (JobState.FAILED, JobState.DONE), \
            "gated job failed before restores had been failing for the window"
    # The limit is time, not attempts: once the first failure is older than
    # RESTORE_GIVE_UP_S, the next round gives up on the gated jobs.
    b._restore_failing_since -= broker_mod.RESTORE_GIVE_UP_S
    with b.cond:
        b._fail_seed_gated_locked()
        assert b._seed_job_id is not None, "the gate must stay up: the patch is in the tree"
    j = b.jobs[plain.id]
    assert j.state == JobState.FAILED
    assert "could not be restored" in j.error and "No such file" in j.error


class _FailingRestore(FakeSession):
    """restore() raises while ``fail`` is set, as a locked or vanished file does."""
    fail = True

    def restore(self):
        with self.lock:
            self.restores += 1
            self.__dict__.setdefault("restore_starts", []).append(time.monotonic())
        if self.fail:
            raise OSError("file is locked")
        self.seeded = False
        return {"ok": True}



@pytest.mark.parametrize("how", ["timed-out", "cancelled"])
def test_an_unowned_seed_whose_restore_fails_still_gates_its_tree(tmp_path, how):
    """A SEED that times out or is cancelled in flight is never recorded as the
    owner, yet may have patched the tree. With no owner the gate used to drop at
    once -- and when the restore failed, the next job built the seeded source."""
    seeded_dir, other_dir = str(tmp_path / "seeded"), str(tmp_path / "other")
    for d in (seeded_dir, other_dir):
        (tmp_path / os.path.basename(d)).mkdir()

    class S(_FailingRestore):
        def seed(self, *a, **k):
            if how == "cancelled":
                b.handle({"op": Op.CANCEL, "job_id": owner.id})
            return super().seed(*a, **k)

    fake = S()
    fake.seed_s = 0.3 if how == "timed-out" else 0.0
    b = Broker(session=fake)
    owner = Job(app="appO", label="owner", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": seeded_dir, "consts": {"SEED_A": "true"}},
              expected_s=0.01, max_s=0.05 if how == "timed-out" else 5),
    ])
    b.handle({"op": Op.SUBMIT, "job": owner.to_dict()})
    o = b.jobs[owner.id]
    b._run_chunk(o, o.chunks[0])
    if how == "timed-out":
        b._zombie.join(5)        # what _reap_zombie waits for
        b._zombie = None
    assert fake.restores == 0, "a restore ran inline, under the broker lock"
    b._restore_if_pending()      # the next loop round
    assert fake.seeded and fake.restores == 1
    assert b._seed_job_id is None and b._restore_pending, \
        "precondition: an unowned patch whose restore failed"

    def load(label, **args):
        j = Job(app="app" + label, label=label, priority=Priority.URGENT, chunks=[
            Chunk(ChunkKind.LOAD, {"device": "venu3", **args},
                  expected_s=0.1, max_s=5)])
        b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
        return b.jobs[j.id]
    same = load("same", app_dir=seeded_dir)
    other = load("other", app_dir=other_dir)
    prg = load("prg", prg="x.prg")
    with b.cond:
        assert b._blocked_by_seed(same), "a build of the seeded tree was let through"
        assert not b._blocked_by_seed(other) and not b._blocked_by_seed(prg), \
            "the gate must hold back only the seeded tree"

    fake.fail = False
    b._restore_next_at = 0.0
    b._restore_if_pending()
    with b.cond:
        assert not fake.seeded and not b._restore_pending
        assert not b._blocked_by_seed(same)


def test_restore_retries_back_off_and_do_not_block_other_work(monkeypatch, tmp_path):
    """The first retry ran on the very next loop round, so a three-attempt limit
    was spent within seconds. Retries now back off -- without sleeping on the
    scheduler thread: a job the stuck seed does not gate still runs meanwhile."""
    monkeypatch.setattr(broker_mod, "RESTORE_RETRY_MIN_S", 0.2)
    monkeypatch.setattr(broker_mod, "RESTORE_RETRY_MAX_S", 0.4)
    fake = _FailingRestore()
    b = Broker(session=fake)
    th = threading.Thread(target=b.scheduler, daemon=True)
    th.start()
    try:
        seeder = Job(app="appS", label="seeder", priority=Priority.NORMAL, chunks=[
            Chunk(ChunkKind.SEED, {"app_dir": str(tmp_path), "consts": {"SEED_A": "1"}},
                  expected_s=0.01, max_s=5),
            Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
                  expected_s=0.1, max_s=5),
        ])
        b.handle({"op": Op.SUBMIT, "job": seeder.to_dict()})
        assert _wait_done(b, seeder.id, timeout=5).state == JobState.DONE
        _wait_for(lambda: fake.restores >= 1, what="the first restore")
        free = _mk("appF", "free", Priority.NORMAL, 2)   # a prg: not gated
        b.handle({"op": Op.SUBMIT, "job": free.to_dict()})
        assert _wait_done(b, free.id, timeout=5).state == JobState.DONE, \
            "a job the seed does not gate waited on the restore backoff"
        # Judged on when each attempt started, not on how many fit a wall-clock
        # window (which a loaded machine stretched: too few, a flaky failure).
        # Idle, there were none after the first: waiting for four proves the
        # retries come by themselves.
        _wait_for(lambda: b._restore_failures >= 4, what="four restore attempts")
        with b.cond:
            assert b._restore_pending
            starts = list(fake.restore_starts[:4])
        # Each retry is due only a backoff after the previous attempt FAILED,
        # i.e. after it started: 0.2, 0.4, then capped at 0.4. Back to back it
        # was one per loop round -- milliseconds apart.
        gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
        for gap, due in zip(gaps, (0.2, 0.4, 0.4)):
            assert gap >= due - 0.02, f"retried after {gap:.3f}s, backoff {due}s: {gaps}"
    finally:
        fake.fail = False
        b.handle({"op": Op.SHUTDOWN})
        th.join(5)


def _unowned_failing_seed(tmp_path, n_gated):
    """An unowned patch (its SEED cancelled in flight) whose first restore
    failed, plus ``n_gated`` jobs queued to build the seeded tree. No
    scheduler thread: the test plays its steps."""
    class S(_FailingRestore):
        def seed(self, *a, **k):
            b.handle({"op": Op.CANCEL, "job_id": owner.id})
            return super().seed(*a, **k)

    fake = S()
    b = Broker(session=fake)
    b._pool = None     # prebuilding off: see _seeded_then_cancelled
    owner = Job(app="appO", label="owner", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": str(tmp_path), "consts": {"SEED_A": "true"}},
              expected_s=0.01, max_s=5)])
    b.handle({"op": Op.SUBMIT, "job": owner.to_dict()})
    b._run_chunk(b.jobs[owner.id], b.jobs[owner.id].chunks[0])
    b._restore_if_pending()
    assert b._seed_job_id is None and b._restore_pending and fake.restores == 1
    gated = []
    for i in range(n_gated):
        j = Job(app=f"app{i}", label=f"g{i}", priority=Priority.URGENT, chunks=[
            Chunk(ChunkKind.LOAD, {"app_dir": str(tmp_path), "device": "venu3"},
                  expected_s=0.1, max_s=5)])
        b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
        gated.append(b.jobs[j.id])
    return b, fake, gated


def test_failing_gated_jobs_at_the_give_up_point_runs_no_restore(tmp_path):
    """With no owner, every gated job failed at the give-up point used to run a
    restore of its own, inline, under the lock: back to back past the backoff,
    each up to ZOMBIE_GRACE_S while STATUS/CANCEL/WAIT queued on the lock."""
    b, fake, gated = _unowned_failing_seed(tmp_path, 3)
    b._restore_failing_since -= broker_mod.RESTORE_GIVE_UP_S
    with b.cond:
        b._fail_seed_gated_locked()
    assert fake.restores == 1, "failing a gated job ran a restore"
    assert all(j.state == JobState.FAILED for j in gated)
    assert b._restore_pending, "the scheduled retry must still be due"


def test_a_successful_restore_lifts_the_gate_and_fails_nobody(tmp_path):
    """Clearing the seed but not _restore_pending left a gate on EVERY build
    (no tree named), and an expired failure clock then failed those jobs with
    "could not be restored after 0 attempts" right after the tree was fixed."""
    b, fake, gated = _unowned_failing_seed(tmp_path, 3)
    b._restore_failing_since -= broker_mod.RESTORE_GIVE_UP_S
    fake.fail = False
    b._restore_now()                 # not via _restore_if_pending: no pre-clear
    assert fake.restores == 2 and not fake.seeded
    with b.cond:
        assert not b._restore_pending and b._restore_failing_since is None
        b._fail_seed_gated_locked()
        assert not any(b._blocked_by_seed(j) for j in gated), "the gate stayed up"
        assert b._runnable() in gated
    assert not any(j.state in (JobState.FAILED, JobState.DONE) for j in gated)


def test_a_slow_restore_does_not_hold_the_lock_status_needs(tmp_path):
    """The client gives STATUS/CANCEL/SUBMIT 10 s; a restore may take up to
    ZOMBIE_GRACE_S. Run under the lock, a slow one timed out every other op."""
    b, fake, th = _run_broker()
    entered, release = threading.Event(), threading.Event()
    real_restore = fake.restore

    def slow_restore():
        if fake.seeded:
            entered.set()
            release.wait(5)
        return real_restore()
    fake.restore = slow_restore
    try:
        job = Job(app="appS", label="seeder", priority=Priority.NORMAL, chunks=[
            Chunk(ChunkKind.SEED, {"app_dir": str(tmp_path), "consts": {"SEED_A": "1"}},
                  expected_s=0.01, max_s=5),
            Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
                  expected_s=0.1, max_s=5),
        ])
        b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
        assert entered.wait(5), "the owner's restore never started"
        t0 = time.monotonic()
        st = b.handle({"op": Op.STATUS})
        cancel = b.handle({"op": Op.CANCEL, "job_id": job.id})
        assert time.monotonic() - t0 < 0.5, "STATUS/CANCEL waited on the restore"
        assert st["ok"] and cancel["ok"]
        with b.cond:
            assert b._restore_pending, "the gate dropped while the restore ran"
        release.set()
        _wait_for(lambda: not fake.seeded and not b._restore_pending,
                  what="the restore finished")
    finally:
        release.set()
        b.handle({"op": Op.SHUTDOWN})
        th.join(5)


def test_a_restore_that_cannot_be_stopped_stops_the_broker(monkeypatch, tmp_path):
    """restore() ran on the scheduler thread itself, unbounded: one stuck on a
    hung file system wedged the scheduler, and the broker accepted jobs it
    never ran. Now it is bounded, and an overrun stops the broker -- without a
    second restore started beside the stuck one at teardown."""
    monkeypatch.setattr(broker_mod, "ZOMBIE_GRACE_S", 0.3)
    b, fake, th = _run_broker()
    release = threading.Event()

    def stuck_restore():
        with fake.lock:
            fake.restores += 1
        release.wait(5)
        return {"ok": True}
    fake.restore = stuck_restore
    try:
        job = Job(app="appS", label="seeder", priority=Priority.NORMAL, chunks=[
            Chunk(ChunkKind.SEED, {"app_dir": str(tmp_path), "consts": {"SEED_A": "1"}},
                  expected_s=0.01, max_s=5),
            Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
                  expected_s=0.1, max_s=5),
        ])
        queued = _mk("appQ", "queued", Priority.BATCH, 1)
        b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
        b.handle({"op": Op.SUBMIT, "job": queued.to_dict()})
        th.join(5)
        assert not th.is_alive() and b._stop, "the broker kept going"
        q = b.jobs[queued.id]
        assert q.state == JobState.FAILED and "restor" in (q.error or ""), q.error
        assert fake.restores == 1, "teardown started a second restore beside the stuck one"
    finally:
        release.set()


def test_a_restart_that_cannot_be_stopped_stops_the_broker(monkeypatch):
    """The zombie reaper's restart() ran unbounded on the scheduler thread."""
    monkeypatch.setattr(broker_mod, "ZOMBIE_GRACE_S", 0.3)
    b, fake, th = _run_broker()
    release = threading.Event()

    def stuck_restart(*a, **kw):
        release.wait(5)
        return {"ok": True}
    fake.restart = stuck_restart
    fake.act_s_by_label["slow"] = 1.0
    try:
        slow = Job(app="appS", label="slow", priority=Priority.NORMAL, chunks=[
            Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
                  expected_s=0.1, max_s=5),
            Chunk(ChunkKind.ACT, {}, expected_s=0.05, max_s=0.05),
        ])
        b.handle({"op": Op.SUBMIT, "job": slow.to_dict()})
        _wait_for(lambda: ("slow", "ACT") in fake.log, what="the slow act started")
        nxt = _mk("appN", "next", Priority.BATCH, 1)
        b.handle({"op": Op.SUBMIT, "job": nxt.to_dict()})
        th.join(5)
        assert not th.is_alive() and b._stop, "the broker kept going"
        n = b.jobs[nxt.id]
        assert n.state == JobState.FAILED and "restart" in (n.error or ""), n.error
        assert not any(lbl == "next" for (lbl, _k) in fake.log), fake.log
    finally:
        release.set()


class _BudgetSession(FakeSession):
    build_s = 0.3

    def __init__(self):
        super().__init__()
        self.timeouts = []

    def build(self, *a, **k):
        self.timeouts.append(("build", k["timeout_s"]))
        t0 = time.monotonic()
        time.sleep(self.build_s)
        # What the broker's monotonic clock saw, not the nominal sleep: on
        # Windows a 0.3 s sleep can read as 0.297 s at ~16 ms clock ticks.
        self.slept_s = time.monotonic() - t0
        return "fake.prg"

    def run_tests(self, prg, device="venu3", timeout_s=300):
        self.timeouts.append(("run_tests", timeout_s))
        return {"ok": True, "passed": 1, "failed": 0}


def test_a_build_gets_less_than_the_chunk_so_its_own_timeout_fires_first(tmp_path):
    """Handed the full max_s, the build always lost the race to the worker
    join: a slow monkeyc became a zombie worker and a simulator restart."""
    fake = _BudgetSession()
    b = Broker(session=fake)
    load = Chunk(ChunkKind.LOAD, {"app_dir": str(tmp_path), "device": "venu3"},
                 expected_s=1, max_s=30)
    b._dispatch(Job(app="a", chunks=[load]), load)
    [(kind, t)] = fake.timeouts
    assert kind == "build" and 0 < t < load.max_s


def test_a_test_batch_shares_one_budget_between_build_and_tests(tmp_path):
    fake = _BudgetSession()
    b = Broker(session=fake)
    # Above the margin, which is wider on Windows, so the build has a budget.
    tb = Chunk(ChunkKind.TEST_BATCH, {"app_dir": str(tmp_path), "device": "venu3"},
               expected_s=1, max_s=broker_mod.BUDGET_MARGIN_S + 25)
    b._dispatch(Job(app="a", chunks=[tb]), tb)
    (k1, build_t), (k2, tests_t) = fake.timeouts
    assert (k1, k2) == ("build", "run_tests")
    assert build_t < tb.max_s
    # The tests get what the build LEFT, not max_s afresh: the time the build
    # really took plus the tests' budget stays inside the chunk, with the margin
    # to spare for the worker join.
    assert fake.slept_s + tests_t <= tb.max_s - broker_mod.BUDGET_MARGIN_S + 1e-6
    assert tests_t < tb.max_s - fake.slept_s


class _KwargSession(FakeSession):
    """Records the kwargs each session call actually receives."""

    def __init__(self):
        super().__init__()
        self.kw = {}

    def seed(self, app_dir, consts=None, patches=None, **kw):
        self.kw["seed"] = kw
        return {"ok": True}

    def load(self, app, prg, device="venu3", **kw):
        self.kw["load"] = kw
        return {"ok": True}

    def act(self, **kw):
        self.kw["act"] = kw
        return {"ok": True}


def test_dispatch_forwards_only_given_session_kwargs():
    """A default lives in the SimSession signature: a chunk that does not carry
    storage/kind/force forwards none of them; one that does forwards them."""
    s = _KwargSession()
    b = Broker(session=s)

    def run(ck, **args):
        c = Chunk(kind=ck, args=args)
        b._dispatch(Job(app="a", chunks=[c]), c)

    run(ChunkKind.SEED, app_dir="d")
    run(ChunkKind.LOAD, prg="p")
    run(ChunkKind.ACT)
    assert s.kw["seed"] == {}
    assert "storage_start" not in s.kw["load"] and "force" not in s.kw["load"]
    assert s.kw["act"] == {}   # "tap" is act()'s own default

    run(ChunkKind.SEED, app_dir="d", force=True)
    run(ChunkKind.LOAD, prg="p", storage="keep", force=True)
    run(ChunkKind.ACT, kind="key")
    assert s.kw["seed"] == {"force": True}
    assert s.kw["load"]["storage_start"] == "keep" and s.kw["load"]["force"] is True
    assert s.kw["act"]["kind"] == "key"


def test_wait_on_a_seed_owner_answers_only_once_its_patch_is_out(tmp_path):
    """The owner's restore runs at the top of the next loop round, not in
    _finish. A WAIT answered at DONE meant ok=True while the user's source was
    still patched; it must answer once the restore has run."""
    b, fake, th = _run_broker()
    entered, release = threading.Event(), threading.Event()
    real_restore = fake.restore

    def slow_restore():
        if fake.seeded:
            entered.set()
            release.wait(5)
        return real_restore()
    fake.restore = slow_restore
    try:
        # SEED + LOAD and no RESTORE chunk: the restore is the broker's own.
        job = Job(app="appS", label="seeder", priority=Priority.NORMAL, chunks=[
            Chunk(ChunkKind.SEED, {"app_dir": str(tmp_path), "consts": {"SEED_A": "1"}},
                  expected_s=0.01, max_s=5),
            Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
                  expected_s=0.1, max_s=5),
        ])
        b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
        assert entered.wait(5), "the owner's restore never started"
        early = b.handle({"op": Op.WAIT, "job_id": job.id, "timeout_s": 0.3})
        assert early.get("code") == proto.E_WAIT_TIMEOUT, \
            "WAIT answered while the seed patch was still in the source"
        release.set()
        done = b.handle({"op": Op.WAIT, "job_id": job.id, "timeout_s": 5})
        assert done["ok"] and not fake.seeded
    finally:
        release.set()
        b.handle({"op": Op.SHUTDOWN})
        th.join(5)


def _seed_load_job(tmp_path):
    return Job(app="appS", label="seeder", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": str(tmp_path), "consts": {"SEED_A": "1"}},
              expected_s=0.01, max_s=5),
        Chunk(ChunkKind.LOAD, {"prg": "x.prg", "device": "venu3"},
              expected_s=0.1, max_s=5)])


def test_shutdown_with_an_unrestorable_seed_answers_wait_not_ok(tmp_path):
    """_teardown cleared the seed even when its restore failed, so a WAIT on
    the owner read ok=True with the source still patched."""
    b, fake, th = _run_broker()

    def bad():
        raise OSError("read-only")
    fake.restore = bad
    job = _seed_load_job(tmp_path)
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    out = {}
    w = threading.Thread(target=lambda: out.update(b.handle(
        {"op": Op.WAIT, "job_id": job.id, "timeout_s": 20})))
    w.start()
    _wait_for(lambda: b._restore_failures >= 1, what="a failed restore")
    b.handle({"op": Op.SHUTDOWN})
    th.join(5)
    w.join(10)
    assert fake.seeded and out["ok"] is False
    assert "still in the source" in out["error"]


def test_a_wedged_restore_answers_wait_not_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(broker_mod, "ZOMBIE_GRACE_S", 0.5)
    b, fake, th = _run_broker()
    release = threading.Event()
    fake.restore = lambda: release.wait(30)
    job = _seed_load_job(tmp_path)
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    out = {}
    w = threading.Thread(target=lambda: out.update(b.handle(
        {"op": Op.WAIT, "job_id": job.id, "timeout_s": 20})))
    w.start()
    try:
        th.join(10)
        w.join(10)
        assert fake.seeded and out["ok"] is False
    finally:
        release.set()


# ── timing: one log line per chunk, durations in the job's status ────────────

def test_every_chunk_logs_its_time_and_the_job_reports_it(caplog):
    import logging
    caplog.set_level(logging.INFO, logger="ciqkit.sim.broker")
    b, fake, _ = _run_broker()
    job = Job(app="appT", label="timed", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": "/tmp/projT", "device": "venu3"},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    assert _wait_done(b, job.id, timeout=5).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    msgs = [r.getMessage() for r in caplog.records]
    load = next(m for m in msgs if m.startswith("chunk done") and "kind=load" in m)
    assert f"job={job.id} ix=0" in load and "ok=true" in load
    # Built off the lane (prebuild_s); the push itself is load_s.
    assert "prebuild_s=" in load and "load_s=" in load
    assert any(m.startswith("chunk done") and "ix=1" in m and "kind=act" in m
               for m in msgs)
    done = next(m for m in msgs if m.startswith("job done"))
    assert f"job={job.id}" in done and "rewinds=0" in done and "wait_s=" in done
    j = b.handle({"op": Op.WAIT, "job_id": job.id, "timeout_s": 1})["job"]
    assert j["run_s"] > 0 and j["rewinds"] == 0
    assert "secs" in j["results"][0] and "prebuild_s" in j["results"][0]
    import json
    json.dumps(j)
    # server-owned: a client cannot set them
    back = Job.from_dict({**job.to_dict(), "run_s": 99, "rewinds": 9})
    assert back.run_s == 0 and back.rewinds == 0


# ── builds off the lane (sim/prebuild.py) ─────────────────────────────────────

def _built_job(label, prio, app_dir, n_acts=1, device="venu3"):
    return Job(app="appB", label=label, priority=prio, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": app_dir, "device": device},
              expected_s=0.1, max_s=5),
    ] + [Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5) for _ in range(n_acts)])


def test_a_second_jobs_build_runs_while_the_first_job_has_the_simulator(tmp_path):
    b, fake, _ = _run_broker()
    fake.prebuild_s = 0.5
    first = _mk("appA", "first", Priority.URGENT, 6)
    b.handle({"op": Op.SUBMIT, "job": first.to_dict()})
    _wait_for(lambda: ("first", "ACT") in fake.log, what="the first job's act")
    second = _built_job("second", Priority.BATCH, str(tmp_path / "projB"))
    b.handle({"op": Op.SUBMIT, "job": second.to_dict()})
    assert _wait_done(b, first.id).state == JobState.DONE
    assert _wait_done(b, second.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    (t0, t1), = fake.prebuild_spans
    assert any(s < t1 and e > t0 for (s, e) in fake.busy), \
        "the build did not overlap any of the first job's session calls"
    assert fake.builds == []


def test_a_job_whose_build_is_pending_does_not_block_a_runnable_one(tmp_path):
    b, fake, _ = _run_broker()
    fake.prebuild_s = 1.0
    building = _built_job("building", Priority.URGENT, str(tmp_path / "projB"))
    b.handle({"op": Op.SUBMIT, "job": building.to_dict()})
    ready = _mk("appR", "ready", Priority.BATCH, 2)
    b.handle({"op": Op.SUBMIT, "job": ready.to_dict()})
    assert _wait_done(b, ready.id).state == JobState.DONE
    assert b.jobs[building.id].state not in (JobState.DONE, JobState.FAILED), \
        "the lane waited for the urgent job's build instead of running other work"
    assert _wait_done(b, building.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    labels = [label for (label, k) in fake.log if k.startswith("LOAD")]
    assert labels == ["ready", "building"], fake.log


def test_a_seeded_load_still_builds_in_the_lane(tmp_path):
    b, fake, _ = _run_broker()
    app_dir = str(tmp_path / "projS")
    job = Job(app="appS", label="seeded", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": app_dir, "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.LOAD, {"app_dir": app_dir, "device": "venu3"},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.RESTORE, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    assert _wait_done(b, job.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    assert fake.builds == [("seeded", True)], fake.builds
    assert fake.prebuilds == [] and job.id not in b._prebuilds


def test_a_seed_waits_for_a_build_of_its_tree_in_flight(tmp_path):
    """A seed patched in mid-build would be compiled into the other job's app.
    The SEED job is not runnable while that build runs; other work still is."""
    b, fake, _ = _run_broker()
    fake.prebuild_s = 0.6
    app_dir = str(tmp_path / "projP")
    plain = _built_job("plain", Priority.BATCH, app_dir)
    b.handle({"op": Op.SUBMIT, "job": plain.to_dict()})
    _wait_for(lambda: fake.prebuilds, what="the build started")
    seeder = Job(app="appP", label="seeder", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": app_dir, "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.LOAD, {"app_dir": app_dir, "device": "venu3"},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.RESTORE, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": seeder.to_dict()})
    other = _mk("appO", "other", Priority.BATCH, 1)
    b.handle({"op": Op.SUBMIT, "job": other.to_dict()})
    for j in (plain, seeder, other):
        assert _wait_done(b, j.id).state == JobState.DONE, b.jobs[j.id].error
    b.handle({"op": Op.SHUTDOWN})
    (_t0, t1), = fake.prebuild_spans
    assert fake.seed_at and fake.seed_at[0] >= t1, \
        "the seed landed while another job's build of the tree was running"
    assert fake.prebuilds == [(app_dir, "venu3", False)]
    loads = [label for (label, k) in fake.log if k.startswith("LOAD")]
    assert loads.index("other") < loads.index("seeder"), \
        "the waiting seed held the lane up for unrelated work"


def test_a_seed_in_flight_holds_back_a_new_build_of_its_tree(tmp_path):
    """A job admitted while another job's SEED chunk is running must not build
    the tree until that seed is restored."""
    b, fake, _ = _run_broker()
    fake.seed_s = 0.4
    fake.act_s_by_label["seeder"] = 0.2
    app_dir = str(tmp_path / "projP")
    seeder = Job(app="appP", label="seeder", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.SEED, {"app_dir": app_dir, "consts": {"SEED_A": "true"}},
              expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.RESTORE, {}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": seeder.to_dict()})
    _wait_for(lambda: ("seeder", "SEED") in fake.log, what="the seed started")
    plain = _built_job("plain", Priority.BATCH, app_dir)
    b.handle({"op": Op.SUBMIT, "job": plain.to_dict()})
    for j in (seeder, plain):
        assert _wait_done(b, j.id).state == JobState.DONE, b.jobs[j.id].error
    b.handle({"op": Op.SHUTDOWN})
    assert fake.prebuilds == [(app_dir, "venu3", False)], \
        f"a build ran on the seeded tree: {fake.prebuilds}"


def test_a_failed_build_fails_the_job_like_an_in_lane_one(tmp_path):
    b, fake, _ = _run_broker()
    fake.prebuild_fails = "build failed: boom"
    job = _built_job("bad", Priority.NORMAL, str(tmp_path / "projF"))
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    j = _wait_done(b, job.id)
    b.handle({"op": Op.SHUTDOWN})
    assert j.state == JobState.FAILED
    assert j.error == "load: build failed: boom", j.error
    assert fake.pushes == []


def test_the_private_copies_are_removed_with_their_jobs(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="ciqkit.sim.broker")
    b, fake, th = _run_broker()
    root = prebuild_mod.root()
    done = _built_job("done", Priority.NORMAL, str(tmp_path / "projA"))
    b.handle({"op": Op.SUBMIT, "job": done.to_dict()})
    assert _wait_done(b, done.id).state == JobState.DONE
    pushed = fake.pushes[0][1]
    assert os.path.dirname(os.path.dirname(pushed)) == root
    # Cancelled while queued behind a hold-like long job: never runs its LOAD.
    fake.act_s_by_label["long"] = 0.5
    long = _mk("appL", "long", Priority.URGENT, 2)
    b.handle({"op": Op.SUBMIT, "job": long.to_dict()})
    gone = _built_job("gone", Priority.BATCH, str(tmp_path / "projB"))
    b.handle({"op": Op.SUBMIT, "job": gone.to_dict()})
    _wait_for(lambda: b._prebuilds.get(gone.id) is not None
              and b._prebuilds[gone.id].state == prebuild_mod.OK, what="its build")
    b.handle({"op": Op.CANCEL, "job_id": gone.id})
    _wait_done(b, long.id)
    _wait_for(lambda: not os.listdir(root), what="every private copy removed")
    assert not b._prebuilds
    b.handle({"op": Op.SHUTDOWN})
    th.join(10)
    assert not os.listdir(root)
    assert any(r.getMessage().startswith(f"prebuild done job={done.id} ")
               and "ok=true" in r.getMessage() for r in caplog.records)


def test_shutdown_does_not_wait_out_a_build(tmp_path, monkeypatch):
    monkeypatch.setattr(broker_mod, "PREBUILD_JOIN_S", 0.2)
    b, fake, th = _run_broker()
    fake.prebuild_s = 3.0
    job = _built_job("slow", Priority.NORMAL, str(tmp_path / "projS"))
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    _wait_for(lambda: fake.prebuilds, what="the build started")
    t0 = time.time()
    b.handle({"op": Op.SHUTDOWN})
    th.join(10)
    assert not th.is_alive() and time.time() - t0 < 2.5
    assert b.jobs[job.id].state == JobState.FAILED


def test_a_stale_brokers_copies_are_swept_and_siblings_copied(tmp_path):
    import subprocess
    import sys
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / f"{dead.pid}-old").mkdir()
    (parent / f"{os.getpid()}-mine").mkdir()
    prebuild_mod.sweep_stale(str(parent))
    assert sorted(os.listdir(parent)) == [f"{os.getpid()}-mine"]
    out = tmp_path / "bin"
    out.mkdir()
    (out / "app.prg").write_bytes(b"prg")
    (out / "app-settings.json").write_bytes(b"{}")
    (out / "other.prg").write_bytes(b"x")
    d, prg = prebuild_mod.private_copy(str(out / "app.prg"), str(parent))
    assert os.path.basename(prg) == "app.prg"
    assert sorted(os.listdir(d)) == ["app-settings.json", "app.prg"]


# ── build pool order ──────────────────────────────────────────────────────────

def test_an_urgent_jobs_build_goes_ahead_of_queued_batch_builds_of_its_tree(tmp_path):
    """The pool chooses by job priority, not submission order: an urgent job's
    build must not wait behind every earlier batch build of the same app."""
    b, fake, _ = _run_broker()
    # Held open until all four are queued: with a fixed 0.4 s build, a loaded
    # machine let b1 finish before the urgent job was even submitted.
    fake.prebuild_gate = threading.Event()
    app_dir = str(tmp_path / "projP")
    first = _built_job("b1", Priority.BATCH, app_dir, device="d1")
    b.handle({"op": Op.SUBMIT, "job": first.to_dict()})
    _wait_for(lambda: fake.prebuilds, what="the first build started")
    others = [_built_job(f"b{i}", Priority.BATCH, app_dir, device=f"d{i}") for i in (2, 3)]
    urgent = _built_job("urgent", Priority.URGENT, app_dir, device="urg")
    for j in others + [urgent]:
        b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
    fake.prebuild_gate.set()
    for j in [first, urgent] + others:
        assert _wait_done(b, j.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    assert [d for (_a, d, _s) in fake.prebuilds] == ["d1", "urg", "d2", "d3"], fake.prebuilds


def test_a_busy_tree_does_not_hold_pool_workers_from_other_trees(tmp_path):
    """Builds of one tree run one at a time; a worker must not park on that
    tree's lock while a build of another tree waits behind it."""
    b, fake, _ = _run_broker()
    # a1 is held open, not timed: with a fixed 0.5 s build, a loaded machine let
    # it finish before "other" was submitted, and a2 then went second.
    fake.prebuild_gate = threading.Event()
    a = str(tmp_path / "projA")
    first = _built_job("a1", Priority.BATCH, a, device="a1")
    b.handle({"op": Op.SUBMIT, "job": first.to_dict()})
    _wait_for(lambda: fake.prebuilds, what="the first build started")
    rest = [_built_job("a2", Priority.BATCH, a, device="a2"),
            _built_job("a3", Priority.BATCH, a, device="a3"),
            _built_job("other", Priority.BATCH, str(tmp_path / "projB"), device="bb")]
    for j in rest:
        b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
    try:
        # The free worker takes the other tree while a1 still holds projA.
        _wait_for(lambda: len(fake.prebuilds) >= 2, what="a second build started")
    finally:
        fake.prebuild_gate.set()
    for j in [first] + rest:
        assert _wait_done(b, j.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    starts = [d for (_a, d, _s) in fake.prebuilds]
    assert starts[1] == "bb", starts


def test_a_lane_build_of_an_outranking_job_holds_back_queued_builds_of_its_tree(tmp_path):
    """An urgent job whose LOAD builds in the lane (a later LOAD, a TEST_BATCH)
    cannot start while any build of the tree is RUNNING, so a lower-priority
    build must not start the moment the last one ends."""
    fake = FakeSession()
    b = Broker(session=fake)
    b._pool.kick = lambda: None         # the test picks by hand
    app_dir = str(tmp_path / "projP")
    batch = _built_job("batch", Priority.BATCH, app_dir)
    urgent = Job(app="appP", label="urgent", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.TEST_BATCH, {"app_dir": app_dir, "device": "venu3"},
              expected_s=0.1, max_s=5)])
    b.handle({"op": Op.SUBMIT, "job": batch.to_dict()})
    rec = b._prebuilds[batch.id]
    b.handle({"op": Op.SUBMIT, "job": urgent.to_dict()})
    assert b._pick_prebuild() is None, "a batch build started ahead of the urgent lane build"
    b.handle({"op": Op.CANCEL, "job_id": urgent.id})
    assert b._pick_prebuild() is rec


# ── loaded-app affinity: a tie goes to the job whose app is up ──────────────
def _affinity_broker():
    """Two NORMAL jobs, no scheduler thread: ``old`` (created first, never
    loaded) and ``warm`` (paused after its LOAD, its push the one up)."""
    fake = FakeSession()
    b = Broker(session=fake)
    b._pool = None
    now = time.time()
    old = _mk("appO", "old", Priority.NORMAL, 2)
    warm = _mk("appW", "warm", Priority.NORMAL, 2)
    old.created, warm.created = now - 10, now - 5
    for j in (old, warm):
        j.state = JobState.QUEUED
        j.mark_waiting(now)
        b.jobs[j.id] = j
    warm.state, warm.chunk_ix = JobState.PAUSED, 1
    b._load_gen += 1
    b._job_load_gen[warm.id] = b._load_gen
    fake.current = ("appW-key", "venu3")
    return b, fake, old, warm


def test_affinity_picks_the_loaded_job_on_a_tie():
    b, _fake, old, warm = _affinity_broker()
    with b.cond:
        assert b._runnable() is warm, "a tie went to a job that must push first"
        # ...and running it costs no rewind
        assert b._rewind_ix(warm) == warm.chunk_ix
        # Something pushed since its LOAD: no affinity, FIFO again.
        b._load_gen += 1
        assert b._runnable() is old


def test_affinity_lost_after_a_simulator_restart():
    b, fake, old, _warm = _affinity_broker()
    fake.restart(reason="load-unverified")      # session.current -> None
    with b.cond:
        assert b._runnable() is old


def test_urgent_still_beats_the_loaded_job():
    b, _fake, _old, warm = _affinity_broker()
    urgent = _mk("appU", "urgent", Priority.URGENT, 1)
    urgent.state = JobState.QUEUED
    urgent.mark_waiting()
    b.jobs[urgent.id] = urgent
    with b.cond:
        assert b._runnable() is urgent
    assert warm.state == JobState.PAUSED


def test_an_aged_job_still_wins_over_the_loaded_one():
    b, _fake, old, warm = _affinity_broker()
    now = time.time()
    # One tier (AGING_S) more waiting than the loaded job: no longer a tie.
    old.waiting_since = now - Job.AGING_S - 1
    warm.waiting_since = now
    with b.cond:
        assert old.effective_priority(now) < warm.effective_priority(now)
        assert b._runnable() is old


def test_no_affinity_at_the_aging_floor():
    """Every job aged to the floor ties there; it stays first come, first
    served, so a long job holding the simulator cannot sit on it."""
    b, _fake, old, warm = _affinity_broker()
    now = time.time()
    old.waiting_since = warm.waiting_since = now - 20 * Job.AGING_S
    with b.cond:
        assert old.effective_priority(now) == warm.effective_priority(now) \
            == Job.AGING_FLOOR
        assert b._runnable() is old


def test_no_affinity_between_urgent_jobs():
    """Urgent jobs never age, so affinity would let a younger urgent job whose
    app is up keep an older urgent one waiting for all of its chunks."""
    b, _fake, old, warm = _affinity_broker()
    old.priority = warm.priority = Priority.URGENT
    with b.cond:
        assert b._runnable() is old


def test_a_chunk_result_carries_its_restarts():
    """SimSession.restart appends {reason, secs} to the restart_log the broker
    hands each chunk; the chunk's result carries it."""
    fake = FakeSession()

    def load(app, prg, device="venu3", **k):
        fake.restart_log.append({"reason": "load-unverified", "secs": 6.5})
        return FakeSession.load(fake, app, prg, device, **k)
    fake.load = load
    b = Broker(session=fake)
    b._pool = None
    th = threading.Thread(target=b.scheduler, daemon=True)
    th.start()
    j = _mk("appR", "r", Priority.NORMAL, 1)
    b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
    done = _wait_done(b, j.id)
    b.handle({"op": Op.SHUTDOWN})
    assert done.state == JobState.DONE
    assert fake.restart_job == j.id
    assert done.results[0]["restarts"] == [{"reason": "load-unverified", "secs": 6.5}]
    assert "restarts" not in done.results[1]


# ── review fixes for builds off the lane ──────────────────────────────────────

def test_shutdown_kills_a_build_in_flight(tmp_path, monkeypatch):
    """The build runs in its own session (run_killing_tree), so a broker that
    merely stopped waiting left monkeyc writing bin/ after it exited."""
    monkeypatch.setattr(broker_mod, "PREBUILD_JOIN_S", 5.0)
    seen = []

    def build(app_dir, device, timeout_s, build_cmd, tests, tree_handle=None):
        seen.append(tree_handle)
        end = time.time() + 10
        while not tree_handle.killed and time.time() < end:
            time.sleep(0.02)
        raise broker_mod.SimError("build failed: killed")
    monkeypatch.setattr(builder_mod, "build", build)
    b, fake, th = _run_broker()
    job = _built_job("slow", Priority.NORMAL, str(tmp_path / "projS"))
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    _wait_for(lambda: seen, what="the build started")
    t0 = time.time()
    b.handle({"op": Op.SHUTDOWN})
    th.join(10)
    assert seen[0].killed, "the build's process tree was left running"
    assert time.time() - t0 < 4, "shutdown waited for the build instead of killing it"


class _LaneBuildSession(FakeSession):
    """An in-lane build that runs until its tree handle is killed."""

    def __init__(self):
        super().__init__()
        self.handles = []

    def build(self, *a, tree_handle=None, **k):
        self.handles.append(tree_handle)
        end = time.time() + 10
        while not (tree_handle is not None and tree_handle.killed) and time.time() < end:
            time.sleep(0.02)
        raise broker_mod.SimError("build failed: killed")


def test_an_in_lane_build_is_killed_when_its_chunk_times_out(tmp_path):
    """A TEST_BATCH builds in the lane; abandoned on timeout, its monkeyc
    (own session / job object) went on writing bin/ beside the next job."""
    fake = _LaneBuildSession()
    b = Broker(session=fake)
    th = threading.Thread(target=b.scheduler, daemon=True)
    th.start()
    job = Job(app="appT", label="tb", chunks=[
        Chunk(ChunkKind.TEST_BATCH, {"app_dir": str(tmp_path / "projT"),
                                     "device": "venu3"}, expected_s=0.1, max_s=1)])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    done = _wait_done(b, job.id)
    b.handle({"op": Op.SHUTDOWN})
    th.join(10)
    assert done.state == JobState.FAILED
    assert len(fake.handles) == 1 and fake.handles[0] is not None
    assert fake.handles[0].killed, "the abandoned in-lane build was left running"
    assert not b._lane_builds


def test_teardown_kills_an_in_lane_build_without_calling_the_session(tmp_path):
    """_stop_prebuilds runs from teardown (possibly on the signal thread while a
    chunk still builds): it kills the lane build's tree, never the session."""
    fake = _LaneBuildSession()
    b = Broker(session=fake)
    job = Job(app="appT", label="tb", chunks=[
        Chunk(ChunkKind.TEST_BATCH, {"app_dir": str(tmp_path / "projT"),
                                     "device": "venu3"}, expected_s=0.1, max_s=20)])
    runner = threading.Thread(target=b._run_chunk, args=(job, job.chunks[0]), daemon=True)
    runner.start()
    _wait_for(lambda: fake.handles, what="the in-lane build started")
    calls_before = list(fake.log)
    b._stop_prebuilds()
    runner.join(10)
    assert fake.handles[0].killed
    assert fake.log == calls_before


def test_a_load_of_a_prg_in_a_tree_being_built_waits_for_the_build(tmp_path):
    """--prg <tree>/bin/NAME.prg is the file a prebuild of that tree rewrites:
    pushing it mid-build pushes half a file, or another job's build."""
    b, fake, _ = _run_broker()
    fake.prebuild_s = 0.6
    app_dir = tmp_path / "projP"
    (app_dir / "bin").mkdir(parents=True)
    building = _built_job("building", Priority.BATCH, str(app_dir))
    b.handle({"op": Op.SUBMIT, "job": building.to_dict()})
    _wait_for(lambda: fake.prebuilds, what="the build started")
    given = Job(app="appP", label="given", priority=Priority.URGENT, chunks=[
        Chunk(ChunkKind.LOAD, {"prg": str(app_dir / "bin" / "projP.prg"),
                               "device": "venu3"}, expected_s=0.1, max_s=5)])
    b.handle({"op": Op.SUBMIT, "job": given.to_dict()})
    for j in (building, given):
        assert _wait_done(b, j.id).state == JobState.DONE, b.jobs[j.id].error
    b.handle({"op": Op.SHUTDOWN})
    (_t0, t1), = fake.prebuild_spans
    t_push = next(s for (s, _e) in fake.busy)   # the first session call is its push
    assert t_push >= t1, "the given .prg was pushed while its tree was being built"


def test_no_build_of_a_tree_starts_while_the_lane_pushes_a_prg_from_it(tmp_path):
    fake = FakeSession()
    b = Broker(session=fake)
    b._pool.kick = lambda: None         # the test picks by hand
    app_dir = tmp_path / "projP"
    (app_dir / "bin").mkdir(parents=True)
    job = _built_job("batch", Priority.BATCH, str(app_dir))
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    rec = b._prebuilds[job.id]
    # What the scheduler marks as a given-.prg LOAD starts (_lane_prg_dir).
    b._lane_prg_dir = broker_mod._realdir(str(app_dir / "bin"))
    assert b._pick_prebuild() is None
    b._lane_prg_dir = None
    assert b._pick_prebuild() is rec


def test_a_prebuilt_load_names_its_checkout_build_for_the_storage_journal(tmp_path, monkeypatch):
    """The private copy is not in git and is deleted with the job: the journal's
    sha/dirty flag and its "prg" must come from the build in the checkout."""
    b, fake, _ = _run_broker()
    # The checkout's state at build time; reading it at LOAD would also see a
    # seed or a commit that came after.
    states = iter([{"sha": "at-build", "dirty": False}])
    monkeypatch.setattr(broker_mod.storage, "git_info",
                        lambda p: next(states, {"sha": "later", "dirty": True}))
    job = _built_job("j", Priority.NORMAL, str(tmp_path / "projO"))
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    assert _wait_done(b, job.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    (kw,) = fake.load_kw
    assert kw["origin_git"] == {"sha": "at-build", "dirty": False}
    pushed = fake.pushes[0][1]
    # The fake build writes under tmp_path/build-<n>/bin; the copy lives in
    # the private prebuild dir and is gone with the job.
    assert kw["origin"] != pushed
    assert kw["origin"].startswith(str(tmp_path)) and os.path.isfile(kw["origin"])
    assert os.path.basename(kw["origin"]) == os.path.basename(pushed)


def test_a_rewind_logs_its_prebuild_time_once(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="ciqkit.sim.broker")
    b, fake, _ = _run_broker()
    fake.act_s_by_label["venu"] = 0.3
    app = str(tmp_path / "projP")
    venu = Job(app="appP", label="venu", priority=Priority.BATCH, chunks=[
        Chunk(ChunkKind.LOAD, {"app_dir": app, "device": "venu3"}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5),
        Chunk(ChunkKind.SHOT, {"name": "v"}, expected_s=0.1, max_s=5),
    ])
    b.handle({"op": Op.SUBMIT, "job": venu.to_dict()})
    _wait_for(lambda: ("venu", "ACT") in fake.log, what="the venu job's act")
    other = _mk("appO", "other", Priority.URGENT, 1)
    b.handle({"op": Op.SUBMIT, "job": other.to_dict()})
    assert _wait_done(b, venu.id).rewinds == 1
    b.handle({"op": Op.SHUTDOWN})
    loads = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith(f"chunk done job={venu.id} ")
             and "kind=load" in r.getMessage()]
    assert len(loads) == 2, loads
    assert ["prebuild_s=" in m for m in loads] == [True, False], loads


class _GrantLeases:
    """A 'sim' lease that is free: taken at once, and counted."""
    taken = 0

    class _Cm:
        def __enter__(self):
            _GrantLeases.taken += 1
            return self

        def __exit__(self, *a):
            return False

    @staticmethod
    def lease(*a, **k):
        return _GrantLeases._Cm()

    @staticmethod
    def status():
        return []


def test_builds_start_only_under_the_sim_lease_and_a_job_waiting_on_one_gets_it(tmp_path):
    """A build rewrites the checkout's bin/; in the lane that only ever
    happened under the machine-wide lease. Nothing is runnable while the only
    job waits on its build, so the broker must take the lease for the build --
    or the build, which needs it, would never start."""
    b, fake, _ = _run_broker()
    broker_mod.leaselib = _GrantLeases
    _GrantLeases.taken = 0
    try:
        assert not b._builds_allowed_locked()
        job = _built_job("j", Priority.NORMAL, str(tmp_path / "projL"))
        b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
        assert _wait_done(b, job.id).state == JobState.DONE, b.jobs[job.id].error
        assert _GrantLeases.taken >= 1
    finally:
        broker_mod.leaselib = None
        b.handle({"op": Op.SHUTDOWN})


def test_no_build_starts_while_someone_else_holds_the_sim_lease(tmp_path):
    fake = FakeSession()
    b = Broker(session=fake)
    b._pool.kick = lambda: None
    job = _built_job("j", Priority.NORMAL, str(tmp_path / "projL"))
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    broker_mod.leaselib = _GrantLeases
    try:
        b._sim_lease_cm = None          # the broker does not hold it
        assert b._pick_prebuild() is None
        b._sim_lease_cm = _GrantLeases._Cm()
        assert b._pick_prebuild() is b._prebuilds[job.id]
    finally:
        broker_mod.leaselib = None


def test_no_build_starts_under_a_user_hold(tmp_path, monkeypatch):
    fake = FakeSession()
    b = Broker(session=fake)
    b._pool.kick = lambda: None
    job = _built_job("j", Priority.NORMAL, str(tmp_path / "projH"))
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    monkeypatch.setattr(Broker, "_current_hold", lambda self: object())
    assert b._pick_prebuild() is None
    monkeypatch.setattr(Broker, "_current_hold", lambda self: None)
    assert b._pick_prebuild() is b._prebuilds[job.id]


def test_two_spellings_of_one_checkout_are_one_tree(tmp_path):
    """realpath keeps the typed case on a case-insensitive filesystem (macOS,
    Windows): ~/dev/App and ~/dev/app were two tree locks for one checkout."""
    real = tmp_path / "MyProj"
    real.mkdir()
    other = str(tmp_path / "myproj")
    key = broker_mod._realdir(str(real))
    if os.path.isdir(other):            # case-insensitive filesystem
        assert broker_mod._realdir(other) == key
        assert broker_mod._realdir(os.path.join(other, "bin")) == os.path.join(key, "bin")
    else:                               # case-sensitive: two different paths
        assert broker_mod._realdir(other) != key
    assert os.path.normcase(key).endswith(os.path.normcase("MyProj"))
    assert broker_mod._under(os.path.join(key, "bin"), key)
    assert not broker_mod._under(key + "2", key)


def test_the_idle_exit_default_is_half_an_hour():
    if "CIQSIM_IDLE_EXIT_S" not in os.environ:
        assert broker_mod.IDLE_EXIT_S == 1800


def test_true_case_is_memoised_and_a_submit_clears_it(tmp_path, monkeypatch):
    """_realdir runs several times per job per scheduler round under the
    broker lock; listing every ancestor each time was the cost."""
    real = tmp_path / "MemoProj"
    real.mkdir()
    broker_mod._true_case.cache_clear()
    key = broker_mod._realdir(str(real))
    calls = []
    orig = os.listdir

    def listdir(p="."):
        calls.append(p)
        return orig(p)
    monkeypatch.setattr(broker_mod.os, "listdir", listdir)
    assert broker_mod._realdir(str(real)) == key
    assert calls == [], "the second _realdir of one tree listed directories again"
    b = Broker(session=FakeSession())
    b.handle({"op": Op.SUBMIT, "job": _mk("appM", "m", Priority.BATCH, 1).to_dict()})
    assert broker_mod._realdir(str(real)) == key
    assert calls, "a submit should clear the memo"


def _fsencode_takes_surrogates() -> bool:
    try:
        os.fsencode("proj\ud800x")
    except UnicodeError:
        return False
    return True


@pytest.mark.parametrize("bad", [
    "proj\0x",
    pytest.param("proj\ud800x", marks=pytest.mark.skipif(
        _fsencode_takes_surrogates(),
        reason="Windows encodes file names as utf-8 with surrogatepass (PEP 529): "
               "a lone surrogate is a nameable path there, so it is not refused")),
])
def test_validate_job_refuses_paths_the_os_cannot_take(bad):
    job = Job(app="a", chunks=[Chunk(ChunkKind.LOAD, {"app_dir": bad}, max_s=5)])
    errs = proto.validate_job(job)
    assert any("app_dir" in e for e in errs), errs
    job = Job(app="a", chunks=[Chunk(ChunkKind.TEST_BATCH, {"prg": bad}, max_s=5)])
    assert any("prg" in e for e in proto.validate_job(job))


@pytest.mark.parametrize("bad", ["proj\0x", "proj\ud800x"])
def test_an_unusable_path_fails_its_job_never_the_scheduler(tmp_path, monkeypatch, bad):
    """Past validation (defence in depth), _realdir on the scheduler thread and
    inside SUBMIT used to raise ValueError / UnicodeEncodeError and stop the
    broker."""
    monkeypatch.setattr(proto, "validate_job", lambda job: [])
    assert broker_mod._realdir(bad)     # never raises
    assert broker_mod._prg_dir(bad + ".prg") is not None
    b, fake, th = _run_broker()
    jobs = [Job(app="appX", label="x", chunks=[
                Chunk(ChunkKind.SEED, {"app_dir": bad}, expected_s=0.1, max_s=5),
                Chunk(ChunkKind.LOAD, {"app_dir": bad, "device": "venu3"},
                      expected_s=0.1, max_s=5)]),
            Job(app="appY", label="y", chunks=[
                Chunk(ChunkKind.LOAD, {"prg": bad + ".prg", "device": "venu3"},
                      expected_s=0.1, max_s=5)]),
            _built_job("z", Priority.NORMAL, bad)]
    for j in jobs:
        r = b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
        assert r.get("ok"), r
    for j in jobs:
        _wait_done(b, j.id)
    after = _mk("appA", "after", Priority.NORMAL, 1)
    b.handle({"op": Op.SUBMIT, "job": after.to_dict()})
    assert _wait_done(b, after.id).state == JobState.DONE
    assert th.is_alive(), "a bad path stopped the scheduler"
    b.handle({"op": Op.SHUTDOWN})


# ── STATUS lanes and totals ───────────────────────────────────────────────────

def test_status_reads_the_headless_registry_outside_the_broker_lock(monkeypatch):
    from ciqkit.sim import broker as broker_mod
    b, _fake, _ = _run_broker()
    got = []

    def free_for_others():
        # Another thread (the scheduler's stand-in) must be able to take the
        # lock while the registry is being read.
        box = []

        def take():
            box.append(b.lock.acquire(timeout=1))
            if box[0]:
                b.lock.release()     # an RLock is released by its owner thread
        t = threading.Thread(target=take)
        t.start()
        t.join()
        got.append(box[0])
        return []
    monkeypatch.setattr(broker_mod.lanes_mod, "list_live", lambda now=None: free_for_others())
    monkeypatch.setattr(broker_mod.lanes_mod, "list_recent", lambda now=None: free_for_others())
    b.handle({"op": Op.STATUS})
    b.handle({"op": Op.SHUTDOWN})
    assert got == [True, True]


def test_status_lists_the_simulator_and_build_lanes_and_totals(tmp_path):
    b, fake, _ = _run_broker()
    fake.prebuild_s = 0.8
    first = _mk("appA", "first", Priority.URGENT, 12)
    b.handle({"op": Op.SUBMIT, "job": first.to_dict()})
    _wait_for(lambda: ("first", "ACT") in fake.log, what="the first job's act")
    second = _built_job("second", Priority.BATCH, str(tmp_path / "projB"))
    b.handle({"op": Op.SUBMIT, "job": second.to_dict()})
    seen = {}

    def both():
        st = b.handle({"op": Op.STATUS})
        by = {}
        for ln in st["lanes"]:
            if ln["state"] == "running":
                by.setdefault(ln["kind"], ln)
        if "simulator" in by and "build" in by:
            seen.update(by)
            return True
        return False
    _wait_for(both, what="a build in flight beside a running chunk")
    sim, bld = seen["simulator"], seen["build"]
    assert sim["job_id"] == first.id and sim["where"] == "local"
    assert sim["progress"]["total"] == 13 and sim["progress"]["done"] >= 1
    assert bld["job_id"] == second.id and bld["project"] == "projB"
    assert bld["device"] == "venu3" and bld["running_s"] >= 0 and bld["started"]
    st = b.handle({"op": Op.STATUS})
    assert [ln["kind"] for ln in st["lanes"]].count("build") == prebuild_mod.WORKERS + 1
    assert {ln["id"]: ln["progress"]["total"] for ln in st["jobs"]}[second.id] == 2
    assert _wait_done(b, first.id).state == JobState.DONE
    assert _wait_done(b, second.id).state == JobState.DONE
    b.handle({"op": Op.SHUTDOWN})
    t = b.handle({"op": Op.STATUS})["totals"]
    assert t["jobs_done"] == 2 and t["jobs_failed"] == 0
    assert t["chunks_done"] == 15 and t["sim_busy_s"] > 0
    assert t["build_s_off_lane"] >= 0.7
    assert 0 < t["overlap_s"] <= t["build_s_off_lane"] + 0.1
    idle = [ln for ln in b.handle({"op": Op.STATUS})["lanes"] if ln["kind"] == "simulator"]
    assert idle[0]["state"] == "idle" and idle[0]["job_id"] is None


def test_overlap_counts_only_build_seconds_beside_a_busy_simulator():
    b, _fake, _ = _run_broker()
    b.handle({"op": Op.SHUTDOWN})
    with b.cond:
        b._lane_tick = time.time() - 10
        b._builds_active = 2
        b._lane_job = None
        b._tick_lanes_locked()          # 10 s, simulator idle: no overlap
        assert b._tot["overlap_s"] == 0 and b._tot["sim_busy_s"] == 0
        b._lane_tick = time.time() - 4
        b._lane_job = "j"
        b._tick_lanes_locked()          # 4 s busy, two builds: 8 build-seconds
        assert 3.9 < b._tot["sim_busy_s"] < 4.5
        assert 7.9 < b._tot["overlap_s"] < 9.0
        # A build still running is already in build_s_off_lane: never below overlap.
        assert b._tot["build_s_off_lane"] >= b._tot["overlap_s"] > 0
        b._lane_job = None


def test_status_counts_cancelled_and_failed_jobs():
    b, _fake, _ = _run_broker()
    j = _mk("appA", "x", Priority.BATCH, 30)
    b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
    b.handle({"op": Op.CANCEL, "job_id": j.id})
    b.handle({"op": Op.SHUTDOWN})
    assert b.handle({"op": Op.STATUS})["totals"]["jobs_cancelled"] == 1
