"""PEEK_HISTORY: the broker's ring of job frames and `ciqkit sim peek-history`.

FakeSession-based, like test_broker_peek: no simulator, GUI or display.
"""
import base64
import io
import json
import threading
import time

import pytest
from PIL import Image

from ciqkit import hold
from ciqkit.sim import broker as broker_mod
from ciqkit.sim import client
from ciqkit.sim import protocol as proto
from ciqkit.sim.broker import Broker
from ciqkit.sim.protocol import Chunk, ChunkKind, Job, JobState, Op, Priority
from test_broker_peek import PeekSession
from test_scheduler import _wait_done, _wait_for

broker_mod.leaselib = None  # no real 'sim' lease in unit tests


def _img(n, size=(8, 8)):
    return Image.new("RGB", size, (n % 256, (n // 256) % 256, 7))


def _hist(b, since=0.0, **kw):
    return b.handle({"op": Op.PEEK_HISTORY, "since": since, **kw})


def _pixel(f):
    return Image.open(io.BytesIO(base64.b64decode(f["png_b64"]))).getpixel((0, 0))


@pytest.fixture
def broker():
    b = Broker(session=PeekSession())
    yield b
    hold.clear()


def test_identical_neighbours_are_skipped_and_order_is_kept(broker):
    assert broker._history_add(_img(1), 10.0, "j1", "A")
    assert not broker._history_add(_img(1), 11.0, "j1", "A")     # same screen
    assert broker._history_add(_img(2), 12.0, "j1", "A")
    assert not broker._history_add(_img(3), 11.5, "j1", "A")     # not newer
    assert broker._history_add(_img(1), 13.0, "j1", "A")         # back to it: kept
    r = _hist(broker)
    assert r["ok"] and [f["captured_at"] for f in r["frames"]] == [10.0, 12.0, 13.0]
    assert [_pixel(f)[0] for f in r["frames"]] == [1, 2, 1]
    assert r["frames"][0] == {**r["frames"][0], "job": "j1", "label": "A", "crop": "display"}


def test_the_ring_caps_frames_and_bytes_oldest_out(broker, monkeypatch):
    for n in range(broker_mod.HISTORY_MAX_FRAMES + 5):
        broker._history_add(_img(n), float(n + 1), "j", "L")
    ring = broker._history
    assert len(ring) == broker_mod.HISTORY_MAX_FRAMES
    assert ring[0]["captured_at"] == 6.0
    one = ring[-1]["size"]
    monkeypatch.setattr(broker_mod, "HISTORY_MAX_BYTES", one * 3)
    broker._history_add(_img(999), 1000.0, "j", "L")
    assert len(broker._history) <= 3 and broker._history[-1]["captured_at"] == 1000.0
    assert sum(e["size"] for e in broker._history) <= one * 3 + 64


def test_since_is_strict_and_max_takes_the_oldest(broker):
    for n in range(5):
        broker._history_add(_img(n), 100.0 + n, "j", "L")
    assert [f["captured_at"] for f in _hist(broker, 102.0)["frames"]] == [103.0, 104.0]
    assert [f["captured_at"] for f in _hist(broker, 0, max=2)["frames"]] == [100.0, 101.0]
    assert _hist(broker, 104.0)["frames"] == []


def test_the_watch_crop_is_cut_per_frame(broker):
    broker._history_add(_img(1), 1.0, "j", "L")
    f = _hist(broker, crop="watch")["frames"][0]
    assert f["crop"] == "watch"
    assert Image.open(io.BytesIO(base64.b64decode(f["png_b64"]))).size == (12, 12)


@pytest.mark.parametrize("req", [{"crop": "band"}, {"since": "x"}, {"since": True},
                                 {"max": 0}, {"max": 31}, {"max": 2.5}])
def test_bad_arguments_are_bad_requests(broker, req):
    r = broker.handle({"op": Op.PEEK_HISTORY, **{"since": 0.0, **req}})
    assert r["ok"] is False and r["code"] == proto.E_BAD_REQUEST, r


def test_every_job_frame_is_offered_once_and_none_outside_a_job(broker):
    added = []
    broker._history_add = lambda *a: added.append(a)
    broker._history_offer(_img(1), 10.0)              # no chunk in flight
    broker._timing_job = "j1"
    broker._history_offer(_img(1), 10.0)
    broker._history_offer(_img(2), 10.2)              # 0.2 s later: still kept
    broker._history_offer(_img(3), 10.4)
    broker._history_offer(_img(3), 10.4, force=True)  # the chunk's end, already offered
    _wait_for(lambda: len(added) == 3, what="encoder")
    time.sleep(0.05)
    assert [a[1] for a in added] == [10.0, 10.2, 10.4]


class FrameSession(PeekSession):
    """Captures like SimSession._capture: last_frame, then the on_frame hook."""

    def __init__(self):
        super().__init__()
        self.on_frame = None
        self.n = 0

    def act(self, *a, **k):
        for _ in range(3):
            self.n += 1
            self.last_frame = (_img(self.n), time.time())
            if self.on_frame:
                self.on_frame(*self.last_frame)
            time.sleep(0.05)
        return {"ok": True}


def test_a_jobs_captures_reach_the_ring_with_its_id_and_label():
    fake = FrameSession()
    b = Broker(session=fake)
    threading.Thread(target=b.scheduler, daemon=True).start()
    try:
        job = Job(app="appA", label="nav test " + "x" * 100, priority=Priority.NORMAL,
                  chunks=[Chunk(ChunkKind.ACT, {}, expected_s=0.5, max_s=5)])
        assert b.handle({"op": Op.SUBMIT, "job": job.to_dict()})["ok"]
        assert _wait_done(b, job.id).state == JobState.DONE
        # Every capture, in order; the chunk's end repeats the last one and is not kept twice.
        _wait_for(lambda: len(b._history) == 3, what="ring")
        frames = _hist(b)["frames"]
        assert [_pixel(f)[0] for f in frames] == [1, 2, 3]
        assert {f["job"] for f in frames} == {job.id}
        assert frames[0]["label"] == job.label[:80]
        assert frames[0]["app"] == "appA"
    finally:
        b.handle({"op": Op.SHUTDOWN})


def test_peek_history_is_answered_during_a_hold(broker):
    broker._history_add(_img(1), 1.0, "j", "L")
    hold.set_hold(indefinite=True)
    assert len(_hist(broker)["frames"]) == 1


# ── client / CLI ───────────────────────────────────────────────────────────────

@pytest.fixture
def no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("peek-history must never start a broker")
    monkeypatch.setattr(client, "spawn_daemon", boom)

    def not_running(self):
        assert not self.autospawn
        raise client.BrokerNotRunning("no broker")
    monkeypatch.setattr(client.Client, "_connect", not_running)


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_no_broker_is_an_empty_list(tmp_path, capsys, no_spawn):
    assert client.main(["peek-history", "--since", "0", "--out-dir", str(tmp_path)]) == 0
    assert _out(capsys) == {"ok": True, "frames": []}
    assert list(tmp_path.iterdir()) == []


def test_a_missing_out_dir_is_refused(tmp_path, capsys, no_spawn):
    for d in (tmp_path / "nope", tmp_path / "f.txt"):
        if d.name == "f.txt":
            d.write_text("x")
        assert client.main(["peek-history", "--since", "0", "--out-dir", str(d)]) == 2
        r = _out(capsys)
        assert r["ok"] is False and "out-dir" in r["error"]


def test_a_frame_names_the_app_and_the_watch_model_it_was_taken_on(broker):
    img = _img(1)
    img.info["ciq_device_name"] = "fenix 8"
    broker._history_add(img, 1.0, "j", "L", "my-app")
    f = _hist(broker)["frames"][0]
    assert (f["app"], f["device_name"]) == ("my-app", "fenix 8")


def test_a_broker_from_before_the_op_reads_as_no_frames(monkeypatch):
    monkeypatch.setattr(client.Client, "_rpc", lambda self, req, **k: proto.error_reply(
        proto.E_BAD_REQUEST, f"unknown op {req['op']}"))
    assert client.Client(autospawn=False).peek_history(0.0) == {"ok": True, "frames": []}


def test_frames_are_written_and_listed(tmp_path, capsys, monkeypatch, no_spawn):
    b = Broker(session=PeekSession())
    b._history_add(_img(1), 5.0, "j1", "A")
    b._history_add(_img(2), 6.0, "j1", "A")
    b._history_add(_img(3), 7.0, "j2", "B")
    sent = []

    def rpc(self, req, **k):
        sent.append(req)
        return b.handle(req)
    monkeypatch.setattr(client.Client, "_rpc", rpc)
    assert client.main(["peek-history", "--since", "5", "--out-dir", str(tmp_path),
                        "--max", "5"]) == 0
    r = _out(capsys)
    assert sent == [{"op": Op.PEEK_HISTORY, "since": 5.0, "max": 5}]
    assert r["ok"] and [f["captured_at"] for f in r["frames"]] == [6.0, 7.0]
    assert r["frames"][1] == {"file": str((tmp_path / "1.png").resolve()), "captured_at": 7.0,
                              "job": "j2", "label": "B", "app": "", "device_name": None,
                              "crop": "display"}
    assert Image.open(r["frames"][0]["file"]).getpixel((0, 0))[0] == 2
