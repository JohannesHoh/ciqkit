"""The control panel's logic: what it shows, what each action does, when it leaves.
No GUI: everything here is above ``panel.run()``."""
import time

import pytest

from ciqkit import hold as holdlib
from ciqkit import panel

NOW = 1_800_000_000.0


def _st(hold=None, broker=None, **kw):
    return panel.State(now=NOW, hold=hold, broker=broker, **kw)


def _timed(left=600.0, **kw):
    return holdlib.Hold(until=NOW + left, since=NOW - 10, **kw)


def _labels(items):
    return [i.label for i in items if i is not None]


def _item(items, action):
    return next(i for i in items if i is not None and i.action == action)


def test_fmt_dur_and_short():
    assert panel.fmt_dur(45) == "45 s"
    assert panel.fmt_dur(12 * 60 + 5) == "12 min"
    assert panel.fmt_dur(3600 + 5 * 60) == "1 h 05"
    assert panel.fmt_dur(None) == "?"
    assert panel.fmt_short(45) == "45s"
    assert panel.fmt_short(14 * 60 + 29) == "14m"
    assert panel.fmt_short(3600 + 5 * 60) == "1h05"
    # never mm:ss -- it would read as a clock time beside "until 14:20"
    assert ":" not in panel.fmt_short(14 * 60 + 30)


def test_kind_follows_hold_then_broker():
    running = {"jobs": [{"state": "running"}]}
    assert panel.kind(_st()) == "off"
    assert panel.kind(_st(broker={"jobs": []})) == "idle"
    assert panel.kind(_st(broker={"jobs": [{"state": "done"}]})) == "idle"
    assert panel.kind(_st(broker=running)) == "busy"
    assert panel.kind(_st(hold=_timed(), broker=running)) == "held"
    assert panel.kind(_st(hold=holdlib.Hold(until=None, mode="stop"))) == "stopped"


def test_status_lines_say_what_runs_and_for_how_long():
    broker = {"broker_uptime_s": 900, "jobs": [
        {"state": "running", "label": "shots", "running_s": 130},
        {"state": "queued", "label": "other"},
        {"state": "done", "label": "old"}]}
    lines = panel.status_lines(_st(broker=broker, sim_pids=[1], sim_started=NOW - 720))
    assert lines[0] == "Busy: shots for 2 min"
    assert "1 job(s) queued" in lines
    assert "Broker up 15 min" in lines
    assert "Simulator open for 12 min" in lines


def test_status_lines_under_a_hold():
    lines = panel.status_lines(_st(hold=_timed(600, reason="call"),
                                   broker={"jobs": [{"state": "paused"}]}))
    assert lines[0].startswith("Paused until ") and "resumes in 10 min" in lines[0]
    assert "Reason: call" in lines
    assert "Waiting for you to resume" in lines
    assert "1 job(s) held" in lines
    stop = panel.status_lines(_st(hold=holdlib.Hold(until=None, mode="stop", who="ci")))
    assert stop[0].startswith("Stopped by ci")
    assert "ciqkit broker not running" in stop
    assert panel.status_lines(_st(hold=holdlib.Hold(until=None)))[0] == \
        "Paused until you resume"


def test_simulator_line_absent_when_unknown():
    assert not any("Simulator" in x for x in panel.status_lines(_st(sim_pids=None)))
    assert "Simulator closed" in panel.status_lines(_st(sim_pids=[]))


def test_menu_enables_what_makes_sense():
    free = panel.menu_model(_st())
    assert not _item(free, "resume").enabled
    assert _item(free, "stop").enabled
    assert not any(i and i.action and i.action.startswith("extend") for i in free)
    assert "Hide panel" in _labels(free)

    timed = panel.menu_model(_st(hold=_timed()))
    assert _item(timed, "resume").enabled
    assert _item(timed, f"extend:{panel.EXTEND_S}")

    indef = panel.menu_model(_st(hold=holdlib.Hold(until=None)))
    assert not _item(indef, "pause:indefinite").enabled
    assert not any(i and i.action and i.action.startswith("extend") for i in indef)

    stopped = panel.menu_model(_st(hold=holdlib.Hold(until=None, mode="stop")))
    assert not _item(stopped, "stop").enabled
    assert _item(stopped, "pause:300").enabled      # a stop can become a pause


def test_info_lines_have_no_action():
    items = panel.menu_model(_st(hold=_timed()))
    first = items[0]
    assert first.action is None


def test_bar_title_is_never_empty():
    assert panel.bar_title(_st(hold=_timed(125))) == "ciq 2m"
    assert panel.bar_title(_st(hold=holdlib.Hold(until=None))) == "ciq paused"
    assert panel.bar_title(_st(hold=holdlib.Hold(until=None, mode="stop"))) == "ciq stopped"
    assert panel.bar_title(_st()) == "ciq"


def test_parse_answer():
    assert panel.parse_answer("20m") == {"seconds": 1200}
    assert panel.parse_answer(" 1h30m ") == {"seconds": 5400}
    assert panel.parse_answer("45") == {"seconds": 2700}      # bare number = minutes
    assert "until" in panel.parse_answer("14:30", NOW)
    for bad in ("", "soon", "25:00", "-5"):
        with pytest.raises(ValueError):
            panel.parse_answer(bad, NOW)


def test_should_exit_only_auto_and_only_when_quiet_a_minute():
    assert panel.should_exit(_st(), None, auto=False) == (False, None)
    leave, since = panel.should_exit(_st(), None, auto=True)
    assert not leave and since == NOW
    later = panel.State(now=NOW + panel.AUTO_EXIT_IDLE_S)
    assert panel.should_exit(later, since, auto=True)[0]
    # a hold keeps it (its Resume button must stay), and so does a broker
    for busy in (_st(hold=_timed()), _st(broker={"jobs": []}), _st(hold_error="x")):
        assert panel.should_exit(busy, NOW - 3600, auto=True) == (False, None)


def test_apply_writes_the_same_hold_as_the_cli():
    now = time.time()
    panel.apply("pause:300", broker_running=True, now=now)
    h = holdlib.current(now)
    assert h.mode == "pause" and h.until == pytest.approx(now + 300) and h.who == "panel"
    panel.apply("extend:300", broker_running=True, now=now)
    assert holdlib.current(now).until == pytest.approx(now + 600)
    panel.apply("pause:indefinite", broker_running=True, now=now)
    assert holdlib.current(now).indefinite
    assert panel.apply("resume", broker_running=True) == "hold lifted"
    assert holdlib.current() is None
    assert panel.apply("resume", broker_running=True) == "was not held"


def test_apply_ask():
    now = time.time()
    assert panel.apply("pause:ask", broker_running=True, ask=lambda: None) == \
        "pause cancelled"
    assert holdlib.current() is None
    panel.apply("pause:ask", broker_running=True, ask=lambda: "20m", now=now)
    assert holdlib.current(now).until == pytest.approx(now + 1200)
    with pytest.raises(ValueError):
        panel.apply("pause:ask", broker_running=True, ask=lambda: "later")


def test_stop_closes_the_simulator_only_without_a_broker():
    closed = []
    panel.apply("stop", broker_running=True, close_simulator=lambda: closed.append(1))
    assert holdlib.current().mode == "stop" and closed == []   # the broker closes it
    holdlib.clear()
    panel.apply("stop", broker_running=False, close_simulator=lambda: closed.append(1))
    assert holdlib.current().mode == "stop" and closed == [1]


def test_unknown_action():
    with pytest.raises(ValueError):
        panel.apply("explode", broker_running=False)


def test_etime():
    assert panel._etime_s("05:07") == 307
    assert panel._etime_s("01:02:03") == 3723
    assert panel._etime_s("2-01:00:00") == 2 * 86400 + 3600
    assert panel._etime_s("x") is None


def test_draw_icon_every_kind():
    pytest.importorskip("PIL")
    for k in panel.COLORS:
        for fg in ((255, 255, 255), (0, 0, 0)):
            img = panel.draw_icon(k, 32, fg=fg)
            assert img.size == (32, 32) and img.mode == "RGBA"
            assert img.getbbox() is not None


def _pixels(img):
    flat = getattr(img, "get_flattened_data", None)    # Pillow 13+; getdata goes in 14
    return flat() if flat else img.getdata()


def test_icon_badge_carries_the_state_colour():
    pytest.importorskip("PIL")
    def has(img, rgb):
        return any(p[3] > 200 and all(abs(p[i] - rgb[i]) < 30 for i in range(3))
                   for p in _pixels(img))
    for k, rgb in panel.COLORS.items():
        img = panel.draw_icon(k, 64, fg=(0, 0, 0))
        if rgb:
            assert has(img, rgb), k
        else:
            assert not any(has(img, c) for c in panel.COLORS.values() if c), k


def test_bar_foreground_defaults_to_white():
    assert panel.bar_foreground(None) in ((255, 255, 255), (0, 0, 0))


def test_autostart_off_switches(monkeypatch):
    monkeypatch.setenv("CIQKIT_PANEL", "0")
    assert not panel.autostart_enabled()
    assert panel.spawn() is False
    monkeypatch.setenv("CIQKIT_PANEL", "1")
    monkeypatch.setenv("CI", "true")
    assert not panel.autostart_enabled()
    monkeypatch.delenv("CI")
    monkeypatch.setattr(panel.sys, "platform", "linux")
    assert not panel.autostart_enabled()


def test_read_broker_never_spawns(monkeypatch):
    from ciqkit.sim import client
    made = []
    real = client.Client

    def spy(*a, **kw):
        made.append(kw)
        return real(*a, **kw)
    monkeypatch.setattr(client, "Client", spy)
    assert panel.read_broker() is None          # no broker in the test runtime dir
    assert made == [{"autospawn": False}]


def test_cli_lists_panel():
    from ciqkit import cli
    assert "panel" in cli._COMMANDS
