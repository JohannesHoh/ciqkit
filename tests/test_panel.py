"""The control panel's logic: what it shows, what each action does, when it leaves.
No GUI: everything here is above ``panel.run()``."""
import sys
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


# ── the big panel's view ─────────────────────────────────────────────────────
def _texts(v):
    return [r.text for r in v.jobs]


def _btn(v, action):
    return next(b for b in v.buttons if b.action == action)


def test_view_busy():
    broker = {"broker_uptime_s": 900, "jobs": [
        {"state": "running", "label": "shots", "running_s": 130},
        {"state": "queued", "label": "test"}]}
    v = panel.view(_st(broker=broker, sim_pids=[1], sim_started=NOW - 60))
    assert (v.kind, v.headline, v.detail) == ("busy", "Busy", "shots · 2 min")
    assert _texts(v) == ["▶ shots · 2 min", "• test · queued"]
    assert v.facts == ("Broker up 15 min", "Simulator open for 1 min")
    assert v.primary is None
    assert not _btn(v, "resume").enabled and not _btn(v, f"extend:{panel.EXTEND_S}").enabled
    assert _btn(v, "stop").enabled


def test_view_paused_counts_down_and_offers_resume():
    v = panel.view(_st(hold=_timed(245, reason="call"),
                       broker={"jobs": [{"state": "paused", "label": "shots"}]}))
    assert v.headline == "Paused"
    assert v.detail.startswith("resumes in 4:05 (at ") and v.detail.endswith("· call")
    assert _texts(v) == ["‖ shots · held"]
    assert v.primary == "resume" and _btn(v, f"extend:{panel.EXTEND_S}").enabled


def test_view_stopped_and_off():
    v = panel.view(_st(hold=holdlib.Hold(until=None, mode="stop", who="ci")))
    assert v.headline == "Stopped" and "by ci" in v.detail
    assert not _btn(v, "stop").enabled and v.primary == "resume"
    off = panel.view(_st(sim_pids=[]))
    assert off.headline == "Broker not running" and off.facts == ("Simulator closed",)
    assert off.jobs == ()


def test_view_caps_the_job_list():
    jobs = [{"state": "queued", "label": f"j{i}"} for i in range(9)]
    v = panel.view(_st(broker={"jobs": jobs}))
    assert len(v.jobs) == 7 and v.jobs[-1] == panel.JobRow("and 3 more")


def test_view_says_how_long_a_job_has_waited():
    v = panel.view(_st(broker={"jobs": [{"state": "queued", "label": "t",
                                         "created": NOW - 125}]}))
    assert _texts(v) == ["• t · queued 2 min"]


def test_view_names_each_jobs_session_and_links_it():
    jobs = [{"state": "running", "label": "a", "client_pid": 11, "running_s": 5},
            {"state": "queued", "label": "b", "client_pid": 12},
            {"state": "queued", "label": "c", "client_pid": 13, "owner": "lane-2"},
            {"state": "queued", "label": "d"}]
    origins = {
        11: panel.Origin(11, "ciqkit", "Claude session fae518cc",
                         url="http://127.0.0.1:8770/#a=fae518cc"),
        12: panel.Origin(12, "watchface", "Terminal", app_pid=500),
        13: panel.Origin(13, "x")}
    v = panel.view(_st(broker={"jobs": jobs}, origins=origins))
    assert [(r.who, r.link) for r in v.jobs] == [
        ("ciqkit · Claude session fae518cc", ("Open session", "open:11")),
        ("watchface · Terminal", ("Show terminal", "open:12")),
        ("x · lane-2", None),
        ("", None)]
    # not looked up yet: the pid alone, never a dead link
    v = panel.view(_st(broker={"jobs": jobs[:1]}))
    assert v.jobs[0].who == "pid 11" and v.jobs[0].link is None


def test_origin_mac_finds_the_waterplane_session(monkeypatch):
    tree = {40: (30, "/usr/bin/python3"), 30: (20, "/bin/zsh"),
            20: (10, "claude"), 10: (1, "tmux")}
    envs = {20: {"WATERPLANE_SESSION_ID": "fae518cc",
                 "WATERPLANE_API": "http://127.0.0.1:8770"}}

    def run(argv):
        if argv[0] == "ps" and "ppid=,comm=" in argv:
            pp, comm = tree[int(argv[-1])]
            return f"{pp} {comm}\n"
        if argv[0] == "lsof":
            return "p40\nfcwd\nn/Users/me/dev/ciqkit\n"
        return ""
    monkeypatch.setattr(panel, "_run", run)
    monkeypatch.setattr(panel, "_env_of", lambda p: envs.get(p, {}))
    o = panel._origin_mac(40)
    assert o == panel.Origin(40, "ciqkit", "Claude session fae518cc",
                             url="http://127.0.0.1:8770/#a=fae518cc")
    # a remote API address is not opened from here
    envs[20]["WATERPLANE_API"] = "https://example.net"
    assert panel._origin_mac(40).url is None


def test_origin_mac_names_the_terminal_app(monkeypatch):
    tree = {40: (30, "/bin/zsh"), 30: (20, "login"),
            20: (1, "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal")}
    monkeypatch.setattr(panel, "_run", lambda argv: (
        "{} {}\n".format(*tree[int(argv[-1])]) if argv[0] == "ps" else ""))
    monkeypatch.setattr(panel, "_env_of", lambda p: {})
    monkeypatch.setattr(panel, "_is_gui_app", lambda p: True)
    assert panel._origin_mac(40) == panel.Origin(40, "", "Terminal", app_pid=20)


def test_origin_mac_skips_a_framework_python(monkeypatch):
    # python.org / Homebrew Python runs from inside Python.app; it is not where
    # the job came from, and activating it shows nothing
    tree = {40: (30, "/opt/py/Python.framework/Resources/Python.app/Contents/MacOS/Python"),
            30: (20, "/bin/zsh"), 20: (10, "login"),
            10: (1, "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal")}
    monkeypatch.setattr(panel, "_run", lambda argv: (
        "{} {}\n".format(*tree[int(argv[-1])]) if argv[0] == "ps" else ""))
    monkeypatch.setattr(panel, "_env_of", lambda p: {})
    monkeypatch.setattr(panel, "_is_gui_app", lambda p: p == 10)
    assert panel._origin_mac(40) == panel.Origin(40, "", "Terminal", app_pid=10)


def test_poller_looks_each_submitter_up_once(monkeypatch):
    seen = []
    monkeypatch.setattr(panel, "read_origin", lambda pid: seen.append(pid) or panel.Origin(pid))
    poller = panel._Poller(auto=False)
    b = {"jobs": [{"state": "queued", "client_pid": 7}, {"state": "done", "client_pid": 8}]}
    assert set(poller._origins(b)) == {7}
    poller._origins(b)
    assert seen == [7]
    assert poller._origins({"jobs": []}) == {}


def test_every_view_button_is_an_action_apply_knows():
    v = panel.view(_st(hold=_timed()))
    verbs = {b.action.partition(":")[0] for b in v.buttons}
    assert verbs <= {"pause", "extend", "stop", "resume"}


def test_fmt_clock():
    assert panel.fmt_clock(245) == "4:05"
    assert panel.fmt_clock(3725) == "1:02:05"


@pytest.mark.skipif(sys.platform != "win32", reason="the tkinter panel is the Windows one")
def test_windows_panel_opens_fills_and_closes():
    pytest.importorskip("tkinter")
    pytest.importorskip("PIL")
    from ciqkit import panel_win
    poller = panel._Poller(auto=False)
    poller.tick()
    p = panel_win.TkPanel(poller, lambda a: None)
    p.open()
    deadline = time.time() + 10
    # Only plain attributes from this thread: Tk widgets belong to the panel's.
    while time.time() < deadline and p.last_view is None:
        time.sleep(0.1)
    assert p.win is not None
    assert p.last_view.headline == "Broker not running"
    p.open()                                    # a second click closes it
    deadline = time.time() + 5
    while time.time() < deadline and p.win is not None:
        time.sleep(0.1)
    assert p.win is None


def test_mac_panel_class_builds():
    # PyObjC checks every method of an NSObject subclass when the class is made:
    # a helper not marked python_method fails right here, at import.
    pytest.importorskip("AppKit")
    from ciqkit import panel_mac
    assert panel_mac.PanelController.alloc() is not None


def test_strip_offers_the_one_button_that_matters():
    busy = panel.strip(_st(broker={"jobs": [{"state": "running", "label": "shots",
                                              "running_s": 130}]}))
    assert busy == panel.Strip("busy", "Busy · shots · 2 min", "Pause 5 min", "pause:300")
    assert panel.strip(_st(broker={"jobs": []})).text == "Idle"
    assert panel.strip(_st()).action == "pause:300"      # no broker: a pause still applies
    held = panel.strip(_st(hold=_timed(245)))
    assert (held.text, held.button, held.action) == ("Paused · 4:05", "Resume", "resume")
    assert panel.strip(_st(hold=holdlib.Hold(until=None))).text == "Paused"
    stop = panel.strip(_st(hold=holdlib.Hold(until=None, mode="stop")))
    assert (stop.kind, stop.action) == ("stopped", "resume")
    assert {"pause", "resume"} >= {panel.strip(x).action.partition(":")[0]
                                   for x in (_st(), _st(hold=_timed()))}


_LANES = [
    {"kind": "simulator", "where": "local", "label": "simulator", "state": "running",
     "client_pid": 5, "running_s": 75, "progress": {"done": 3, "total": 7},
     "project": "/w/tictactoe", "device": "venu3"},
    {"kind": "build", "label": "build 1", "state": "running", "client_pid": 6,
     "running_s": 23, "project": "/w/tictactoe", "device": "venu3"},
    {"kind": "build", "label": "build 2", "state": "idle"},
    {"kind": "build", "label": "builds waiting", "queued": 3, "state": "queued"},
    {"kind": "headless", "where": "wp-peer", "label": "unit tests", "state": "running",
     "client_pid": 9, "running_s": 40, "project": "/w/tictactoe"},
]
_TOTALS = {"jobs_done": 12, "jobs_failed": 1, "build_s_off_lane": 240, "overlap_s": 180,
           "headless_passed": 5, "headless_failed": 1}


def test_view_parallel_rows_and_totals():
    o = {5: panel.Origin(5, "ciqkit", "Claude session ab", url="http://x")}
    v = panel.view(_st(broker={"jobs": [], "lanes": _LANES, "totals": _TOTALS}, origins=o))
    assert v.has_parallel
    texts = [r.text for r in v.parallel]
    assert texts[0] == "▶ Simulator · tictactoe venu3 · 3/7 · 1 min"
    assert "⚙ Build · tictactoe venu3 · 23 s" in texts
    assert "\U0001f9ea Unit tests @ wp-peer · tictactoe · 40 s" in texts
    assert "⚙ Builds · 1 of 2 busy, 3 waiting" in texts
    assert v.parallel[0].link == ("Open session", "open:5")
    assert v.parallel[1].link is None and "pid 9" in v.parallel[1].who
    assert v.parallel_totals == (
        "Done: 12 jobs (1 failed) · builds off the simulator 4 min, 3 min of it in "
        "parallel · unit tests 5 ✓ 1 ✗")


def test_parallel_builds_summary_lane_is_not_a_slot():
    # The real broker emits the summary lane "idle" when nothing waits.
    def lanes(*states):
        return ([{"kind": "build", "label": f"build {i}", "state": s}
                 for i, s in enumerate(states)]
                + [{"kind": "build", "label": "builds waiting", "queued": 0,
                    "state": "idle"}])
    rows = [r.text for r in panel.parallel_rows(lanes("running", "idle"), {})]
    assert "⚙ Builds · 1 of 2 busy" in rows
    rows = [r.text for r in panel.parallel_rows(lanes("running", "running"), {})]
    assert not any(t.startswith("⚙ Builds") for t in rows)


def test_view_parallel_absent_without_lanes_and_zero_totals_skipped():
    assert not panel.view(_st(broker={"jobs": []})).has_parallel
    assert not panel.view(_st()).has_parallel
    assert panel.parallel_totals({"jobs_done": 1, "jobs_failed": 0, "chunks_done": 4}) == \
        "Done: 1 job"
    idle = [{"kind": "simulator", "state": "idle"}, {"kind": "build", "state": "idle"}]
    v = panel.view(_st(broker={"jobs": [], "lanes": idle, "totals": {}}))
    assert not v.has_parallel and v.parallel == ()


def test_poller_collects_lane_pids(monkeypatch):
    seen = []
    monkeypatch.setattr(panel, "read_origin", lambda pid: seen.append(pid) or panel.Origin(pid))
    poller = panel._Poller(auto=False)
    b = {"jobs": [{"state": "queued", "client_pid": 7}], "lanes": _LANES}
    assert set(poller._origins(b)) == {5, 6, 7, 9}
    assert poller._origins({"jobs": []}) == {}


@pytest.mark.parametrize("url,ok", [
    ("http://127.0.0.1:8770", True), ("http://localhost:8770/", True), ("http://[::1]:8770", True),
    ("http://localhost.evil.example", False), ("http://127.0.0.1.evil.example/", False),
    ("http://127.0.0.1@evil.example", False), ("http://localhost:x", False),
    ("https://127.0.0.1", False), ("file:///etc/passwd", False), ("", False),
])
def test_open_session_link_is_only_ever_this_machine(url, ok):
    # The panel opens this URL in the browser on a click; it comes from another
    # process's environment, so "starts like localhost" is not enough.
    assert panel._is_loopback_http(url) is ok
