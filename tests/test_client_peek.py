"""`ciqkit sim peek` and `ciqkit sim status --json`: no simulator, no GUI."""
import base64
import io
import json

import pytest
from PIL import Image

from ciqkit.sim import client
from ciqkit.sim import protocol as proto
from ciqkit.sim import session as session_mod


@pytest.fixture
def no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("peek must never start a broker")
    monkeypatch.setattr(client, "spawn_daemon", boom)

    def not_running(self):
        # What _connect raises with no socket and autospawn off (the real path
        # can be too long for AF_UNIX under pytest's tmp dir on macOS).
        assert not self.autospawn
        raise client.BrokerNotRunning("no broker")
    monkeypatch.setattr(client.Client, "_connect", not_running)


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_peek_without_a_broker_grabs_in_process(tmp_path, monkeypatch, capsys, no_spawn):
    calls = []

    def fake_peek_window(hwnd=None):
        calls.append(hwnd)
        return Image.new("RGB", (6, 4), (1, 2, 3)), ""
    monkeypatch.setattr(session_mod.su, "peek_window", fake_peek_window)
    monkeypatch.setattr(session_mod.SimSession, "peek_view",
                        lambda self, img, crop="display": (img, "display"))
    out = tmp_path / "x.png"
    assert client.main(["peek", "--out", str(out)]) == 0
    r = _out(capsys)
    assert r["ok"] and r["source"] == "direct" and r["path"] == str(out)
    assert r["crop"] == "display"
    assert "png_b64" not in r and r["running_job"] is None and r["hold"] is None
    assert Image.open(out).size == (6, 4)
    assert calls == [None]


def test_peek_without_a_broker_or_a_simulator_exits_1(tmp_path, monkeypatch, capsys,
                                                       no_spawn):
    monkeypatch.setattr(session_mod.su, "peek_window",
                        lambda hwnd=None: (None, "the simulator is not running"))
    out = tmp_path / "x.png"
    assert client.main(["peek", "--out", str(out)]) == 1
    r = _out(capsys)
    assert r["ok"] is False and r["code"] == proto.E_NO_SIMULATOR
    assert not out.exists()


def test_peek_through_a_broker_writes_the_png_and_drops_the_bytes(tmp_path, monkeypatch,
                                                                    capsys, no_spawn):
    buf = io.BytesIO()
    Image.new("RGB", (5, 5), (9, 9, 9)).save(buf, format="PNG")
    reply = {"ok": True, "png_b64": base64.b64encode(buf.getvalue()).decode(),
             "captured_at": 1.0, "age_s": 0.2, "stale": False, "source": "cache",
             "running_job": None, "hold": None}
    asked = []

    def peek(self, crop="display"):
        asked.append(crop)
        return dict(reply)
    monkeypatch.setattr(client.Client, "peek", peek)
    out = tmp_path / "y.png"
    assert client.main(["peek", "--out", str(out)]) == 0
    r = _out(capsys)
    assert r["source"] == "cache" and "png_b64" not in r
    assert Image.open(out).getpixel((0, 0)) == (9, 9, 9)
    assert asked == ["display"] and r["crop"] == "display"
    # --watch asks for the watch; a broker from before `crop` answers without
    # the field, and what it drew is then the display.
    assert client.main(["peek", "--out", str(out), "--watch"]) == 0
    assert asked == ["display", "watch"] and _out(capsys)["crop"] == "display"
    reply["crop"] = "watch"
    assert client.main(["peek", "--out", str(out), "--watch"]) == 0
    assert _out(capsys)["crop"] == "watch"


def test_the_client_sends_crop_only_when_it_is_not_the_default(monkeypatch):
    sent = []
    monkeypatch.setattr(client.Client, "_rpc", lambda self, req, **k: sent.append(req) or {"ok": True})
    c = client.Client(autospawn=False)
    c.peek()
    c.peek("watch")
    assert sent == [{"op": proto.Op.PEEK}, {"op": proto.Op.PEEK, "crop": "watch"}]


def test_peek_watch_without_a_broker_crops_the_watch(tmp_path, monkeypatch, capsys, no_spawn):
    monkeypatch.setattr(session_mod.su, "peek_window",
                        lambda hwnd=None: (Image.new("RGB", (6, 4), (1, 2, 3)), ""))
    seen = []

    def view(self, img, crop="display"):
        seen.append(crop)
        return img.resize((3, 3)), crop
    monkeypatch.setattr(session_mod.SimSession, "peek_view", view)
    out = tmp_path / "w.png"
    assert client.main(["peek", "--out", str(out), "--watch"]) == 0
    assert seen == ["watch"] and _out(capsys)["crop"] == "watch"
    assert Image.open(out).size == (3, 3)


def test_status_json_without_a_broker(capsys, no_spawn):
    assert client.main(["status", "--json"]) == 0
    assert _out(capsys) == {"ok": True, "running": False, "jobs": []}


def test_status_json_prints_the_reply(monkeypatch, capsys):
    st = {"ok": True, "jobs": [], "current": None, "loaded": None,
          "broker_uptime_s": 3.0, "hold": None}
    monkeypatch.setattr(client.Client, "status", lambda self: st)
    assert client.main(["status", "--json"]) == 0
    assert _out(capsys) == st


def test_trim_dark_chrome_crops_to_the_lit_part():
    from ciqkit.capture import screenshot_utils as su
    img = Image.new("RGB", (20, 10), (0, 0, 0))
    img.paste((200, 200, 200), (4, 2, 15, 9))
    out, left, top = su._trim_dark_chrome(img)
    assert (left, top, out.size) == (4, 2, (11, 7))
    blank = Image.new("RGB", (5, 5), (0, 0, 0))
    assert su._trim_dark_chrome(blank) == (blank, 0, 0)


def test_not_running_names_a_recent_crash(tmp_path, monkeypatch, capsys, no_spawn):
    from ciqkit.sim import simport
    crash = ("/x/simulator-2026-12-01-143458.ips", 1796132098.0)
    monkeypatch.setattr(simport, "recent_crash_at", lambda within_s=900: crash)
    reason = ["the simulator is not running"]
    monkeypatch.setattr(session_mod.su, "peek_window", lambda hwnd=None: (None, reason[0]))
    out = tmp_path / "x.png"
    assert client.main(["peek", "--out", str(out)]) == 1
    r = _out(capsys)
    assert r["code"] == proto.E_NO_SIMULATOR
    assert r["crashed_at"] == crash[1] and r["crash_report"] == crash[0]
    # A minimised simulator is running: an old crash report is not its story.
    reason[0] = "the simulator window is not on screen (minimised or on another Space)"
    assert client.main(["peek", "--out", str(out)]) == 1
    assert "crashed_at" not in _out(capsys)
    # No report in the window: nothing is added.
    reason[0] = "the simulator is not running"
    monkeypatch.setattr(simport, "recent_crash_at", lambda within_s=900: None)
    assert client.main(["peek", "--out", str(out)]) == 1
    assert "crashed_at" not in _out(capsys)


def test_a_broker_reply_gets_the_crash_too(tmp_path, monkeypatch, capsys, no_spawn):
    from ciqkit.sim import simport
    monkeypatch.setattr(simport, "recent_crash_at", lambda within_s=900: ("/r.ips", 5.0))
    monkeypatch.setattr(client.Client, "peek", lambda self, crop="display": proto.error_reply(
        proto.E_NO_SIMULATOR, "no simulator window to look at: the simulator is not running",
        reason="the simulator is not running", hold=None))
    assert client.main(["peek", "--out", str(tmp_path / "x.png"), "--watch"]) == 1
    assert _out(capsys)["crashed_at"] == 5.0


def _deny(hwnd=None):
    from ciqkit.capture import screenshot_utils as su
    raise su.ScreenRecordingDenied("no Screen Recording grant")


def test_a_refused_look_starts_the_broker_through_the_app(tmp_path, monkeypatch, capsys,
                                                          no_spawn):
    from ciqkit import macapp
    monkeypatch.setattr(session_mod.su, "peek_window", _deny)
    monkeypatch.setattr(macapp, "installed_for_me", lambda: True)
    monkeypatch.delenv("CIQKIT_PYTHON", raising=False)
    buf = io.BytesIO()
    Image.new("RGB", (3, 3), (7, 7, 7)).save(buf, format="PNG")
    spawned = []

    def peek(self, crop="display"):
        if not self.autospawn:
            raise client.BrokerNotRunning("no broker")
        spawned.append(crop)
        return {"ok": True, "png_b64": base64.b64encode(buf.getvalue()).decode(),
                "crop": crop, "source": "broker", "running_job": None, "hold": None}
    monkeypatch.setattr(client.Client, "peek", peek)
    out = tmp_path / "x.png"
    assert client.main(["peek", "--out", str(out), "--watch"]) == 0
    r = _out(capsys)
    assert spawned == ["watch"] and r["broker_started"] is True and r["crop"] == "watch"
    assert Image.open(out).getpixel((0, 0)) == (7, 7, 7)


def test_a_refused_look_without_the_app_starts_nothing(tmp_path, monkeypatch, capsys, no_spawn):
    from ciqkit import macapp
    monkeypatch.setattr(session_mod.su, "peek_window", _deny)
    monkeypatch.setattr(macapp, "installed_for_me", lambda: False)
    assert client.main(["peek", "--out", str(tmp_path / "x.png")]) == 1
    r = _out(capsys)
    assert r["code"] == proto.E_INTERNAL and r["screen_recording"] is False
    assert "broker_started" not in r


def test_peek_out_does_not_write_through_a_planted_temp_symlink(tmp_path):
    # The old temp name was <out>.<pid>.tmp: guessable, and open() followed a
    # symlink left there.
    import os
    from ciqkit.sim import client as c
    out = tmp_path / "peek.png"
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    try:
        os.symlink(victim, f"{out}.{os.getpid()}.tmp")
    except (OSError, NotImplementedError):      # Windows without the privilege
        pass
    c._write_atomic(str(out), b"png")
    assert out.read_bytes() == b"png" and victim.read_bytes() == b"keep"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []
