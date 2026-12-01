"""The broker's PEEK op: a passive look at the screen for a viewer.

FakeSession-based, like test_scheduler: no simulator, GUI or display.
"""
import base64
import io
import threading
import time

import pytest
from PIL import Image

from ciqkit import hold
from ciqkit.sim import broker as broker_mod
from ciqkit.sim import protocol as proto
from ciqkit.sim.broker import Broker
from ciqkit.sim.protocol import Chunk, ChunkKind, Job, JobState, Op, Priority
from test_scheduler import FakeSession, _wait_done, _wait_for

broker_mod.leaselib = None  # no real 'sim' lease in unit tests


class PeekSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.last_frame = None
        self.peeks = []             # (thread, during_chunk) of every peek()
        self.peek_s = 0.0
        self.window = True
        self.in_chunk = False
        self.device_art = True

    def peek_raw(self):
        with self.lock:
            self.peeks.append((threading.current_thread(), self.in_chunk))
        time.sleep(self.peek_s)
        if not self.window:
            return None, "the simulator is not running"
        return Image.new("RGB", (8, 8), (0, 200, 0)), ""

    def peek_view(self, img, crop="display"):
        # The watch crop is told apart by its size: it keeps the raw colour.
        if crop == "watch" and self.device_art:
            return img.resize((12, 12)), "watch"
        return img, "display"

    def act(self, *a, **k):
        self.in_chunk = True
        try:
            # The chunk's own capture, as SimSession._capture records it.
            self.last_frame = (Image.new("RGB", (8, 8), (200, 0, 0)), time.time())
            return super().act(*a, **k)
        finally:
            self.in_chunk = False


@pytest.fixture
def start():
    started = []

    def go(fake=None):
        fake = fake or PeekSession()
        b = Broker(session=fake)
        threading.Thread(target=b.scheduler, daemon=True).start()
        started.append(b)
        return b, fake
    yield go
    hold.clear()
    for b in started:
        b.handle({"op": Op.SHUTDOWN})


def _peek(b, crop=None):
    return b.handle({"op": Op.PEEK, **({"crop": crop} if crop else {})})


def _size(r):
    return Image.open(io.BytesIO(base64.b64decode(r["png_b64"]))).size


def _pixel(r):
    return Image.open(io.BytesIO(base64.b64decode(r["png_b64"]))).getpixel((0, 0))


def test_an_idle_peek_grabs_on_the_scheduler_worker_then_serves_the_cache(start):
    b, fake = start()
    r = _peek(b)
    assert r["ok"] and r["source"] == "live" and not r["stale"], r
    assert r["running_job"] is None and r["hold"] is None
    assert _pixel(r) == (0, 200, 0)
    assert fake.peeks[0][0] is not threading.current_thread()
    # Inside PEEK_FRESH_S: no second grab.
    r2 = _peek(b)
    assert r2["ok"] and r2["source"] == "cache" and r2["captured_at"] == r["captured_at"]
    assert len(fake.peeks) == 1


def test_the_watch_and_the_display_are_cut_from_one_grab(start):
    b, fake = start()
    d = _peek(b)
    w = _peek(b, "watch")
    assert d["ok"] and d["crop"] == "display" and _size(d) == (8, 8), d
    assert w["ok"] and w["crop"] == "watch" and _size(w) == (12, 12), w
    assert w["source"] == "cache" and w["captured_at"] == d["captured_at"]
    assert len(fake.peeks) == 1


def test_a_watch_peek_without_device_art_says_it_drew_the_display(start):
    fake = PeekSession()
    fake.device_art = False
    b, _ = start(fake)
    r = _peek(b, "watch")
    assert r["ok"] and r["crop"] == "display" and _size(r) == (8, 8), r


def test_an_unknown_crop_is_a_bad_request(start):
    b, fake = start()
    r = _peek(b, "band")
    assert r["ok"] is False and r["code"] == proto.E_BAD_REQUEST, r
    assert fake.peeks == []


def test_a_peek_during_a_chunk_cuts_the_watch_from_the_jobs_frame(start):
    fake = PeekSession()
    fake.act_s = 0.6
    b, _ = start(fake)
    job = Job(app="appA", label="A", priority=Priority.NORMAL,
              chunks=[Chunk(ChunkKind.ACT, {}, expected_s=0.5, max_s=5)])
    assert b.handle({"op": Op.SUBMIT, "job": job.to_dict()})["ok"]
    _wait_for(lambda: b._chunk_running and fake.last_frame is not None, what="chunk")
    r = _peek(b, "watch")
    assert r["ok"] and r["source"] == "job" and r["crop"] == "watch", r
    assert _pixel(r) == (200, 0, 0) and _size(r) == (12, 12)
    assert _wait_done(b, job.id).state == JobState.DONE


def test_a_stale_cache_triggers_a_new_grab(start, monkeypatch):
    monkeypatch.setattr(broker_mod, "PEEK_FRESH_S", 0.05)
    b, fake = start()
    assert _peek(b)["source"] == "live"
    time.sleep(0.1)
    assert _peek(b)["source"] == "live"
    assert len(fake.peeks) == 2


def test_concurrent_peeks_share_one_grab(start):
    fake = PeekSession()
    fake.peek_s = 0.3
    b, _ = start(fake)
    out = []
    ts = [threading.Thread(target=lambda: out.append(_peek(b))) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert len(out) == 5 and all(r["ok"] for r in out), out
    assert len(fake.peeks) == 1
    assert len({r["captured_at"] for r in out}) == 1


def test_a_peek_during_a_chunk_never_grabs_and_shows_the_jobs_frame(start):
    fake = PeekSession()
    fake.act_s = 0.6
    b, _ = start(fake)
    job = Job(app="appA", label="A", priority=Priority.NORMAL,
              chunks=[Chunk(ChunkKind.ACT, {}, expected_s=0.5, max_s=5)])
    assert b.handle({"op": Op.SUBMIT, "job": job.to_dict()})["ok"]
    _wait_for(lambda: b._chunk_running and fake.last_frame is not None, what="chunk")
    r = _peek(b)
    assert r["ok"] and r["source"] == "job", r
    assert _pixel(r) == (200, 0, 0)
    assert r["running_job"]["id"] == job.id and r["running_job"]["label"] == "A"
    assert r["running_job"]["started"] is not None
    # Nothing grabbed while the chunk was in flight, on any thread.
    assert not any(during for _t, during in fake.peeks)
    assert _wait_done(b, job.id).state == JobState.DONE


def test_a_peek_during_a_chunk_with_no_frame_at_all_is_no_frame(start):
    fake = PeekSession()
    fake.act_s = 0.6
    b, _ = start(fake)

    def act(*a, **k):      # a chunk whose own work captured nothing
        fake.in_chunk = True
        try:
            return FakeSession.act(fake, *a, **k)
        finally:
            fake.in_chunk = False
    fake.act = act
    job = Job(app="appA", label="A", chunks=[Chunk(ChunkKind.ACT, {}, max_s=5)])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    _wait_for(lambda: b._chunk_running, what="chunk")
    r = _peek(b)
    assert r["ok"] is False and r["code"] == proto.E_NO_FRAME, r
    assert fake.peeks == []
    _wait_done(b, job.id)


def test_a_peek_is_answered_during_a_user_hold(start):
    b, fake = start()
    hold.set_hold(indefinite=True)
    r = _peek(b)
    assert r["ok"] and r["source"] == "live", r
    assert r["hold"] and r["hold"]["mode"] != "stop"


def test_no_simulator_window_is_no_simulator(start):
    fake = PeekSession()
    fake.window = False
    b, _ = start(fake)
    r = _peek(b)
    assert r["ok"] is False and r["code"] == proto.E_NO_SIMULATOR, r
    assert "not running" in r["reason"]
    assert proto.E_NO_SIMULATOR in proto.ERROR_CODES


def test_a_peek_does_not_count_as_broker_activity(start):
    b, fake = start()
    before = b._last_activity
    time.sleep(0.02)
    assert _peek(b)["ok"]
    assert b._last_activity == before


def test_status_carries_job_timing_and_uptime(start):
    fake = PeekSession()
    b, _ = start(fake)
    job = Job(app="appA", label="A", chunks=[Chunk(ChunkKind.ACT, {}, max_s=5)])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    _wait_done(b, job.id)
    st = b.handle({"op": Op.STATUS})
    assert st["broker_uptime_s"] >= 0
    j = st["jobs"][0]
    assert j["created"] <= j["started"]
    assert j["running_s"] is not None and j["running_s"] >= 0


def test_a_queued_job_has_no_running_time():
    b = Broker(session=PeekSession())     # no scheduler: it stays queued
    job = Job(app="appA", label="A", chunks=[Chunk(ChunkKind.ACT, {}, max_s=5)])
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()})
    j = b.handle({"op": Op.STATUS})["jobs"][0]
    assert j["started"] is None and j["running_s"] is None and j["created"] > 0
