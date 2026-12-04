"""The broker under a user hold (`ciqkit hold` / `ciqkit resume`).

Same pattern as test_scheduler.py: a FakeSession records what ran, the hold is
the real file in the per-test runtime dir (conftest redirects it). No simulator,
no GUI; runs on Windows too.
"""
import threading
import time

import pytest

from ciqkit import hold
from ciqkit.sim import broker as broker_mod
from ciqkit.sim import protocol as proto
from ciqkit.sim.broker import Broker
from ciqkit.sim.errors import SimError
from ciqkit.sim.protocol import Chunk, ChunkKind, Job, JobState, Op, Priority
from test_scheduler import FakeSession, _wait_done, _wait_for

broker_mod.leaselib = None  # no real 'sim' lease in unit tests


class HoldSession(FakeSession):
    """Adds quit() and an optional in-flight hold on the n-th ACT."""

    def __init__(self):
        super().__init__()
        self.quits = 0
        self.hold_on_act = None     # raise SimulatorHeld on this ACT call (1-based)
        self.acts = 0

    def act(self, *a, **k):
        with self.lock:
            self.acts += 1
            n = self.acts
        if n == self.hold_on_act:
            # The user takes the machine mid-chunk: the gesture layer raises,
            # and the session wraps it the way it wraps capture errors.
            self._rec("ACT-HELD")
            h = hold.set_hold(indefinite=True)
            try:
                raise hold.SimulatorHeld(h)
            except hold.SimulatorHeld as exc:
                raise SimError(str(exc)) from exc
        return super().act(*a, **k)

    def quit(self):
        with self.lock:
            self.quits += 1
        self.current = None
        return {"ok": True}


def _start(fake=None):
    fake = fake or HoldSession()
    b = Broker(session=fake)
    orig = b._dispatch

    def dispatch(job, chunk, *a):
        fake._label = job.label
        return orig(job, chunk, *a)
    b._dispatch = dispatch
    threading.Thread(target=b.scheduler, daemon=True).start()
    return b, fake


def _job(label, n_acts=3, prio=Priority.NORMAL, seed_dir=None):
    chunks = []
    if seed_dir is not None:
        chunks.append(Chunk(ChunkKind.SEED, {"app_dir": seed_dir,
                                             "consts": {"SEED_A": "true"}},
                            expected_s=0.1, max_s=5))
        load = {"app_dir": seed_dir, "device": "venu3"}
    else:
        load = {"prg": "x.prg", "device": "venu3"}
    chunks.append(Chunk(ChunkKind.LOAD, load, expected_s=0.1, max_s=5))
    chunks += [Chunk(ChunkKind.ACT, {}, expected_s=0.1, max_s=5) for _ in range(n_acts)]
    return Job(app="app" + label, label=label, priority=prio, chunks=chunks)


def _submit(b, job):
    r = b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    assert r["ok"], r
    return b.jobs[job.id]


def _resume(b):
    """`ciqkit resume`, plus a nudge so the test need not sit out a 2 s poll."""
    hold.clear()
    with b.cond:
        b.cond.notify_all()


def _loads(fake, label):
    return [k for lbl, k in fake.log if lbl == label and k.startswith("LOAD")]


@pytest.fixture
def broker():
    started = []

    def start(fake=None):
        b, f = _start(fake)
        started.append(b)
        return b, f
    yield start
    hold.clear()
    for b in started:
        b.handle({"op": Op.SHUTDOWN})


def test_a_hold_stops_at_the_boundary_and_the_job_resumes_with_a_reload(broker):
    b, fake = broker()
    fake.act_s = 0.15
    j = _submit(b, _job("A", n_acts=5))
    _wait_for(lambda: ("A", "ACT") in fake.log, what="the first ACT")
    hold.set_hold(indefinite=True)
    _wait_for(lambda: j.state == JobState.PAUSED, what="the job paused by the hold")
    n = len(fake.log)
    time.sleep(0.6)
    assert len(fake.log) == n, "a chunk ran under the hold"
    assert j.state == JobState.PAUSED and j.chunk_ix < len(j.chunks)
    st = b.handle({"op": Op.STATUS})
    assert st["hold"] and st["hold"]["mode"] == "pause"
    assert st["jobs"][0]["held"] is True and st["jobs"][0]["state"] == "paused"
    _resume(b)
    assert _wait_done(b, j.id).state == JobState.DONE
    # The user may have clicked around: the job re-pushed its app before going on.
    assert len(_loads(fake, "A")) == 2, fake.log
    assert b.handle({"op": Op.STATUS})["hold"] is None


def test_the_queue_keeps_its_order_and_does_not_age_under_a_hold(broker, monkeypatch):
    # Fast aging: without the freeze, the BATCH job submitted first would age
    # past both NORMAL jobs during the hold and run first.
    monkeypatch.setattr(Job, "AGING_S", 0.1)
    hold.set_hold(indefinite=True)
    b, fake = broker()
    batch = _submit(b, _job("C", n_acts=0, prio=Priority.BATCH))
    a = _submit(b, _job("A", n_acts=0))
    bb = _submit(b, _job("B", n_acts=0))
    time.sleep(0.8)
    assert not fake.log
    assert batch.waited_s() < 0.1, "a job aged while held"
    assert batch.effective_priority() == Priority.BATCH
    _resume(b)
    for j in (batch, a, bb):
        assert _wait_done(b, j.id).state == JobState.DONE
    firsts = [lbl for lbl, k in fake.log if k.startswith("LOAD")]
    assert firsts == ["A", "B", "C"], firsts
    assert not batch.aging_frozen


def test_job_aging_helpers_freeze_and_thaw():
    j = _job("X", n_acts=0)
    j.mark_waiting(now=100.0)
    j.freeze_aging(now=110.0)
    assert j.waited_s(now=1000.0) == 10.0
    j.freeze_aging(now=500.0)       # idempotent
    j.thaw_aging(now=1000.0)
    assert j.waited_s(now=1005.0) == 15.0
    r = Job(app="a", chunks=[])
    r.mark_running()
    r.freeze_aging()
    assert not r.aging_frozen       # a running job has no clock to freeze


def test_a_live_seed_is_restored_for_the_hold_and_reapplied_on_resume(broker, tmp_path):
    b, fake = broker()
    fake.act_s = 0.15
    j = _submit(b, _job("S", n_acts=4, seed_dir=str(tmp_path)))
    _wait_for(lambda: ("S", "ACT") in fake.log, what="an ACT after the seed")
    assert fake.seeded
    hold.set_hold(indefinite=True)
    # fake.seeded drops inside the session's restore; the broker clears
    # _restore_pending only after that call returns, so waiting on the fake
    # alone raced the assertion below (seen under load).
    _wait_for(lambda: not fake.seeded and not b._restore_pending,
              what="the seed restored for the hold")
    with b.lock:
        assert j.chunk_ix == 0 and j.chunks[0].kind == ChunkKind.SEED
        assert j.results == []
        assert b._seed_job_id is None and not b._restore_pending
    time.sleep(0.3)
    assert not fake.seeded, "re-seeded while held"
    _resume(b)
    assert _wait_done(b, j.id).state == JobState.DONE
    assert fake.seeds == 2
    # Every build of this job saw its own seed -- none ran on the restored tree.
    assert fake.builds and all(seeded for _, seeded in fake.builds), fake.builds
    _wait_for(lambda: not fake.seeded, what="the final restore")


def test_stop_cancels_with_user_stopped_restores_and_closes_the_simulator(broker, tmp_path):
    b, fake = broker()
    fake.act_s = 0.15
    seeded = _submit(b, _job("S", n_acts=4, seed_dir=str(tmp_path)))
    other = _submit(b, _job("O", n_acts=1, prio=Priority.BATCH))
    _wait_for(lambda: ("S", "ACT") in fake.log, what="an ACT after the seed")
    hold.set_hold(mode="stop", reason="done for today")
    r = b.handle({"op": Op.WAIT, "job_id": seeded.id, "timeout_s": 10})
    assert r["ok"] is False and r["code"] == proto.E_USER_STOPPED, r
    assert "stopped" in r["error"] and r["job"]["error_code"] == "user_stopped"
    assert seeded.state == other.state == JobState.CANCELLED
    assert other.error_code == proto.E_USER_STOPPED
    assert not fake.seeded
    _wait_for(lambda: fake.quits == 1, what="the simulator closed")
    assert fake.current is None
    assert ("O", "LOAD:appO") not in fake.log
    # A new submission under Stop is refused with the same code and the hold.
    r = b.handle({"op": Op.SUBMIT, "job": _job("N").to_dict()})
    assert r["ok"] is False and r["code"] == proto.E_USER_STOPPED
    assert r["hold"]["mode"] == "stop"
    time.sleep(0.3)
    assert fake.quits == 1, "the stop's one-off work ran twice"


def test_a_client_cannot_mark_its_job_user_stopped():
    d = _job("Z").to_dict()
    d["error_code"] = "user_stopped"
    assert "error_code" not in Job.CLIENT_FIELDS
    assert Job.from_dict(d).error_code is None


def test_submit_under_a_pause_is_queued(broker):
    hold.set_hold(seconds=600)
    b, fake = broker()
    j = _job("P", n_acts=0)
    r = b.handle({"op": Op.SUBMIT, "job": j.to_dict()})
    assert r["ok"] is True
    assert b.jobs[j.id].state == JobState.QUEUED
    time.sleep(0.3)
    assert not fake.log


def test_wait_on_hold_return_answers_at_once(broker):
    hold.set_hold(seconds=600, reason="email")
    b, _ = broker()
    j = _submit(b, _job("W", n_acts=0))
    t0 = time.monotonic()
    r = b.handle({"op": Op.WAIT, "job_id": j.id, "timeout_s": 30, "on_hold": "return"})
    assert time.monotonic() - t0 < 1.0
    assert r["ok"] is False and r["code"] == proto.E_HELD, r
    assert r["job"]["id"] == j.id and r["job"]["held"] is True
    assert r["hold"]["mode"] == "pause" and r["hold"]["reason"] == "email"
    assert 0 < r["hold"]["resume_in_s"] <= 600
    assert "paused" in r["error"]


def test_wait_block_answers_held_after_held_poll_s_and_not_wait_timeout(broker):
    hold.set_hold(indefinite=True)
    b, _ = broker()
    j = _submit(b, _job("W", n_acts=0))
    t0 = time.monotonic()
    r = b.handle({"op": Op.WAIT, "job_id": j.id, "timeout_s": 0.2, "held_poll_s": 0.6})
    took = time.monotonic() - t0
    # held_poll_s, not timeout_s: held time is not charged to the budget.
    assert r["code"] == proto.E_HELD, r
    assert 0.5 <= took < 2.5, took


def test_held_time_does_not_consume_the_wait_budget(broker):
    hold.set_hold(indefinite=True)
    b, _ = broker()
    j = _submit(b, _job("W", n_acts=1))
    out = {}
    th = threading.Thread(target=lambda: out.update(b.handle(
        {"op": Op.WAIT, "job_id": j.id, "timeout_s": 1.0, "held_poll_s": 30})))
    th.start()
    time.sleep(1.8)                 # longer than the whole timeout_s
    assert th.is_alive()
    _resume(b)
    th.join(10)
    assert out.get("ok") is True, out
    assert out["job"]["state"] == "done"


def test_wait_rejects_a_bad_on_hold():
    b = Broker(session=HoldSession())
    r = b.handle({"op": Op.WAIT, "job_id": "x", "on_hold": "maybe"})
    assert r["code"] == proto.E_BAD_REQUEST


def test_an_in_flight_simulator_held_does_not_fail_the_job(broker):
    fake = HoldSession()
    fake.hold_on_act = 2
    b, _ = broker(fake)
    j = _submit(b, _job("H", n_acts=3))
    _wait_for(lambda: ("H", "ACT-HELD") in fake.log, what="the held ACT")
    _wait_for(lambda: j.state == JobState.PAUSED, what="the job back to waiting")
    with b.lock:
        assert j.error is None and j.chunk_ix == 2     # LOAD, ACT done; ACT #2 again
        assert len(j.results) == 2
    _resume(b)
    assert _wait_done(b, j.id).state == JobState.DONE
    assert len(_loads(fake, "H")) == 2, fake.log


class _CountingLeases:
    LeaseTimeout = RuntimeError

    def __init__(self, raise_held_once=False):
        self.takes = 0
        self.releases = 0
        self.raise_held_once = raise_held_once

    def lease(self, *a, **k):
        outer = self

        class _CM:
            def __enter__(self):
                if outer.raise_held_once:
                    outer.raise_held_once = False
                    raise hold.SimulatorHeld(hold.Hold(until=None))
                outer.takes += 1

            def __exit__(self, *exc):
                outer.releases += 1
        return _CM()

    @staticmethod
    def status():
        return []


@pytest.fixture
def leases(monkeypatch):
    fake = _CountingLeases()
    monkeypatch.setattr(broker_mod, "leaselib", fake)
    return fake


def test_no_lease_is_taken_while_held_and_it_is_released_on_hold(broker, leases):
    hold.set_hold(indefinite=True)
    b, fake = broker()
    fake.act_s = 0.15
    j = _submit(b, _job("L", n_acts=4))
    time.sleep(0.5)
    assert leases.takes == 0 and not fake.log
    _resume(b)
    _wait_for(lambda: ("L", "ACT") in fake.log, what="the job running")
    assert leases.takes == 1
    hold.set_hold(indefinite=True)
    _wait_for(lambda: leases.releases == 1, what="the lease let go under the hold")
    assert b._sim_lease_cm is None
    _resume(b)
    assert _wait_done(b, j.id).state == JobState.DONE


def test_a_lease_refused_for_a_hold_does_not_fail_the_queue(broker, leases):
    leases.raise_held_once = True
    b, _ = broker()
    j = _submit(b, _job("Q", n_acts=1))
    assert _wait_done(b, j.id).state == JobState.DONE, j.error


def test_a_fresh_broker_does_not_replay_an_old_stop(broker):
    # The Stop file outlives a broker that idle-exited; the next broker (an
    # agent's auto-spawn) must not quit the simulator the user opened since.
    hold.set_hold(mode="stop")
    time.sleep(0.05)
    b, fake = broker()
    time.sleep(0.5)
    assert fake.quits == 0
    r = b.handle({"op": Op.SUBMIT, "job": _job("N").to_dict()})
    assert r["ok"] is False and r["code"] == proto.E_USER_STOPPED
    # A Stop that begins under this broker is still acted on, exactly once.
    hold.clear()
    time.sleep(0.05)
    with b.cond:
        b.cond.notify_all()
    time.sleep(0.2)
    hold.set_hold(mode="stop")
    _wait_for(lambda: fake.quits == 1, what="the new stop closing the simulator")


def test_a_hold_set_while_waiting_for_the_lease_does_not_fail_the_queue(broker, monkeypatch):
    class _Slow:
        class LeaseTimeout(RuntimeError):
            pass

        @staticmethod
        def lease(*a, **k):
            hold.set_hold(indefinite=True)      # the user holds while we wait...
            raise _Slow.LeaseTimeout("timed out")  # ...and the wait then times out

        @staticmethod
        def status():
            return []

    monkeypatch.setattr(broker_mod, "leaselib", _Slow)
    b, fake = broker()
    j = _submit(b, _job("W", n_acts=1))
    time.sleep(0.6)
    assert j.state not in (JobState.FAILED, JobState.DONE), j.error
    assert j.error is None
    monkeypatch.setattr(broker_mod, "leaselib", _CountingLeases())
    _resume(b)
    assert _wait_done(b, j.id).state == JobState.DONE


def test_a_chunk_timing_out_under_a_hold_is_kept_and_the_simulator_not_restarted(broker, monkeypatch):
    class Slow(HoldSession):
        restarts = 0

        def act(self, *a, **k):
            if self.acts == 0:
                self.acts += 1
                hold.set_hold(indefinite=True)      # the user takes it mid-chunk...
                time.sleep(0.6)                     # ...and the chunk runs out of time
                raise hold.SimulatorHeld(hold.current())
            return super().act(*a, **k)

        def restart(self, *a, **kw):
            Slow.restarts += 1
            return {"ok": True}

    fake = Slow()
    b, _ = broker(fake)
    j = _submit(b, _job("T", n_acts=2))
    j.chunks[1].max_s = 0.2
    _wait_for(lambda: j.state == JobState.PAUSED, what="the job parked, not failed")
    time.sleep(0.5)
    assert j.error is None and Slow.restarts == 0
    j.chunks[1].max_s = 5       # the rerun must not race the tiny budget on a loaded box
    _resume(b)
    assert _wait_done(b, j.id).state == JobState.DONE


def test_a_hold_clears_the_sessions_loaded_app_so_a_warm_load_cannot_trust_it(broker):
    b, fake = broker()
    fake.current = ("app", "venu3")
    hold.set_hold(indefinite=True)
    j = _submit(b, _job("C", n_acts=1))
    with b.cond:
        b.cond.notify_all()
    _wait_for(lambda: fake.current is None, what="the stale `current` dropped")
    _resume(b)
    assert _wait_done(b, j.id).state == JobState.DONE


def test_a_pause_that_begins_and_ends_while_idle_still_forces_a_reload(broker, monkeypatch):
    # An idle scheduler used to sleep in cond.wait for up to IDLE_EXIT_S, so a
    # pause that began and ended inside that sleep was never seen: `current`
    # kept vouching for an app the user had clicked around in.
    monkeypatch.setattr(broker_mod, "HOLD_POLL_S", 0.05)
    b, fake = broker()
    time.sleep(0.2)             # the scheduler is now in its idle wait
    fake.current = ("appA", "venu3")
    gen = b._load_gen
    hold.set_hold(indefinite=True)      # no notify: the file is all the broker gets
    _wait_for(lambda: b._held_key is not None, what="the idle broker seeing the hold")
    assert fake.current is None and b._load_gen > gen
    _resume(b)
    _wait_for(lambda: b._held_key is None, what="the hold lifting")


def test_a_stop_set_while_idle_closes_the_simulator_at_once_and_only_once(broker, monkeypatch):
    monkeypatch.setattr(broker_mod, "HOLD_POLL_S", 0.05)
    b, fake = broker()
    time.sleep(0.2)
    hold.set_hold(mode="stop")
    _wait_for(lambda: fake.quits == 1, what="the idle Stop closing the simulator")
    time.sleep(0.3)
    assert fake.quits == 1


def test_a_test_batch_returning_not_ok_under_a_hold_is_kept_not_failed(broker):
    class S(HoldSession):
        def run_tests(self, prg, device="venu3", timeout_s=300):
            hold.set_hold(indefinite=True)      # the user takes the machine mid-run
            return {"ok": False, "reason": "the simulator was interfered with"}
    b, fake = broker(S())
    j = _submit(b, Job(app="t", label="T", priority=Priority.NORMAL, chunks=[
        Chunk(ChunkKind.TEST_BATCH, {"prg": "x.prg"}, expected_s=0.1, max_s=5)]))
    _wait_for(lambda: j.state == JobState.PAUSED, what="the test job kept")
    with b.lock:
        assert j.error is None and j.chunk_ix == 0 and not j.results


def test_a_job_submitted_under_a_hold_that_ended_unseen_is_thawed(broker, monkeypatch):
    monkeypatch.setattr(Job, "AGING_S", 0.1)
    b, fake = broker()
    hold.set_hold(indefinite=True)
    j = _submit(b, _job("Z", n_acts=0, prio=Priority.BATCH))   # frozen at SUBMIT
    hold.clear()                                                # scheduler never entered it
    with b.cond:
        j.freeze_aging()
        b._held_key = None
        b.cond.notify_all()
    assert _wait_done(b, j.id).state == JobState.DONE
    assert not j.aging_frozen
