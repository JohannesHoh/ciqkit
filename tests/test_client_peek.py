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
    monkeypatch.setattr(session_mod.SimSession, "peek_crop", lambda self, img: img)
    out = tmp_path / "x.png"
    assert client.main(["peek", "--out", str(out)]) == 0
    r = _out(capsys)
    assert r["ok"] and r["source"] == "direct" and r["path"] == str(out)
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
    monkeypatch.setattr(client.Client, "peek", lambda self: dict(reply))
    out = tmp_path / "y.png"
    assert client.main(["peek", "--out", str(out)]) == 0
    r = _out(capsys)
    assert r["source"] == "cache" and "png_b64" not in r
    assert Image.open(out).getpixel((0, 0)) == (9, 9, 9)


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
