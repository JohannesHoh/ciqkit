import json
import os
import time

import pytest

from ciqkit import cli, doctor, hold


def test_set_read_clear():
    assert hold.current() is None
    h = hold.set_hold(seconds=600, reason="email")
    got = hold.current()
    assert got == h and got.reason == "email" and not got.indefinite
    assert hold.clear() is True
    assert hold.current() is None
    assert hold.clear() is False


def test_expiry_with_injected_now():
    h = hold.set_hold(seconds=60)
    assert hold.current(now=h.until - 1) is not None
    assert hold.current(now=h.until + 1) is None
    assert not os.path.exists(hold.path())


def test_corrupt_file_reads_as_held():
    with open(hold.path(), "wb") as f:
        f.write(b"{not json")
    h = hold.current()
    assert h is not None and h.indefinite
    assert "unreadable hold file" in h.reason
    assert hold.clear() is True
    assert hold.current() is None


def test_stop_is_indefinite():
    h = hold.set_hold(seconds=30, mode="stop")
    assert h.indefinite and hold.current().mode == "stop"
    assert "stopped" in hold.describe(h)


def test_set_hold_needs_exactly_one_end():
    with pytest.raises(ValueError):
        hold.set_hold()
    with pytest.raises(ValueError):
        hold.set_hold(seconds=5, indefinite=True)


def test_parse_duration():
    assert hold.parse_duration("90s") == 90
    assert hold.parse_duration("5m") == 300
    assert hold.parse_duration("1h30m") == 5400
    assert hold.parse_duration("2h") == 7200
    for bad in ("", "abc", "5", "5x", "0m", "1h junk"):
        with pytest.raises(ValueError):
            hold.parse_duration(bad)


def test_parse_clock_is_the_next_occurrence():
    now = time.time()
    t = hold.parse_clock("14:30", now)
    assert now < t <= now + 24 * 3600 + 3600
    assert time.strftime("%H:%M", time.localtime(t)) == "14:30"
    for bad in ("25:00", "9", "12:60", "x"):
        with pytest.raises(ValueError):
            hold.parse_clock(bad)


def test_extend():
    h = hold.set_hold(seconds=60)
    assert hold.extend(900).until == h.until + 900
    assert hold.current().until == h.until + 900
    hold.set_hold(indefinite=True)
    with pytest.raises(ValueError):
        hold.extend(60)
    hold.clear()
    with pytest.raises(ValueError):
        hold.extend(60)


def test_describe():
    now = 1_000_000.0
    h = hold.Hold(until=now + 480, since=now)
    assert "paused by the user until" in hold.describe(h, now)
    assert "(8 min left)" in hold.describe(h, now)
    assert "until they resume" in hold.describe(hold.Hold(until=None))


def _run(capsys, *argv):
    code = cli.main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def test_cli_hold_status_resume(capsys):
    code, out, err = _run(capsys, "hold", "status")
    assert code == 0 and json.loads(out) == {"ok": True, "hold": None}
    code, out, err = _run(capsys, "hold", "10m", "--reason", "mail")
    d = json.loads(out)
    assert code == 0 and d["ok"] and d["hold"]["reason"] == "mail"
    assert d["hold"]["until_local"] and "paused" in err
    code, out, _ = _run(capsys, "hold", "--extend", "15m")
    assert code == 0 and json.loads(out)["hold"]["resume_in_s"] > 1400
    code, out, _ = _run(capsys, "hold", "status")
    assert json.loads(out)["hold"] is not None
    code, out, _ = _run(capsys, "resume")
    assert code == 0 and json.loads(out)["was_held"] is True
    code, out, _ = _run(capsys, "resume")
    assert code == 0 and json.loads(out)["was_held"] is False


def test_cli_modes(capsys):
    code, out, _ = _run(capsys, "hold", "--indefinite")
    assert json.loads(out)["hold"]["until"] is None
    code, out, _ = _run(capsys, "hold", "--stop")
    assert json.loads(out)["hold"]["mode"] == "stop"
    code, out, _ = _run(capsys, "hold", "--until", "23:59")
    assert code == 0 and json.loads(out)["hold"]["until_local"] == "23:59"


@pytest.mark.parametrize("argv", [["hold"], ["hold", "junk"], ["hold", "--until", "99:99"],
                                  ["hold", "5m", "--stop"], ["hold", "--extend", "5m"]])
def test_cli_bad_args_exit_2(capsys, argv):
    code = None
    try:
        code = cli.main(argv)
    except SystemExit as e:
        code = e.code
    assert code == 2
    assert "error:" in capsys.readouterr().err


def test_doctor_row():
    row = doctor._hold_check()
    assert row["status"] == "ok"
    hold.set_hold(indefinite=True)
    row = doctor._hold_check()
    assert row["status"] == "warn" and "ciqkit resume" in " ".join(row["notes"])
    assert any(c["name"] == "hold" for c in doctor.run()["checks"])


def test_windows_sharing_violation_is_retried_not_held_forever(monkeypatch):
    # A reader racing `ciqkit resume` (or the replace/unlink racing a reader)
    # sees PermissionError for an instant on Windows; that must neither crash
    # the CLI nor read as an unreadable, indefinite hold.
    monkeypatch.setattr(hold, "_PERM_SLEEP_S", 0)
    hold.set_hold(seconds=600)
    real_replace, real_unlink, real_open = os.replace, os.unlink, open
    fails = {"replace": 2, "unlink": 2, "open": 2}

    def flaky_replace(a, b):
        if fails["replace"]:
            fails["replace"] -= 1
            raise PermissionError(5, "sharing violation")
        return real_replace(a, b)

    def flaky_unlink(p):
        if fails["unlink"]:
            fails["unlink"] -= 1
            raise PermissionError(5, "sharing violation")
        return real_unlink(p)

    def flaky_open(p, *a, **k):
        if str(p) == hold.path() and fails["open"]:
            fails["open"] -= 1
            raise PermissionError(5, "sharing violation")
        return real_open(p, *a, **k)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(os, "unlink", flaky_unlink)
    monkeypatch.setattr("builtins.open", flaky_open)
    h = hold.current()
    assert h is not None and h.who == "user"          # not the "unknown" fail-safe
    hold.set_hold(seconds=900)                         # replace retried
    assert fails["replace"] == 0
    assert hold.clear() is True                        # unlink retried
    assert fails["unlink"] == 0
    assert hold.current() is None


def test_a_hold_is_not_swallowed_into_a_restart(monkeypatch):
    # A load in flight when the hold starts: every verify poll raises
    # SimulatorHeld. It used to be swallowed (-> None frames -> "not loaded" ->
    # kill and relaunch the user's simulator).
    from ciqkit.capture import simctl
    from ciqkit.sim.session import SimSession
    s = SimSession.__new__(SimSession)
    s._rebind = lambda: None

    def held(**k):
        raise hold.SimulatorHeld(hold.Hold(until=None))
    s._capture = held
    with pytest.raises(hold.SimulatorHeld):
        s._safe_capture()
    s._capture = lambda **k: (_ for _ in ()).throw(RuntimeError("grab failed"))
    assert s._safe_capture() is None            # an ordinary failure still is

    killed = []
    monkeypatch.setattr(simctl, "_quit_simulator", lambda why="": killed.append(why))
    hold.set_hold(indefinite=True)
    with pytest.raises(hold.SimulatorHeld):
        simctl._restart_simulator()
    with pytest.raises(hold.SimulatorHeld):
        s.restart()
    su = simctl._su()
    monkeypatch.setattr(su, "find_sim_window", lambda: None)
    with pytest.raises(hold.SimulatorHeld):
        simctl.ensure_simulator()                  # the simulator is not reopened
    monkeypatch.setattr(su, "find_sim_window", lambda: 42)
    assert simctl.ensure_simulator() == 42         # an open one is left alone
    assert killed == []


def test_sim_smoke_stops_on_a_hold_without_writing_rows(monkeypatch, tmp_path):
    import importlib.util

    from ciqkit.sim import protocol as proto
    spec = importlib.util.spec_from_file_location(
        "sim_smoke", os.path.join(os.path.dirname(__file__), "..", "scripts", "sim_smoke.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "LOG", str(tmp_path / "smoke.jsonl"))
    monkeypatch.setattr(m, "skip_reason", lambda op, plat: None)
    monkeypatch.setattr(m, "_sdk_version", lambda: "x")
    cancelled = []

    class C:
        def submit_wait(self, job):
            return {"ok": False, "code": proto.E_HELD, "error": "paused", "job": {}}

        def cancel(self, jid):
            cancelled.append(jid)

    class S:
        def __init__(self, device):
            self.c = C()
            self.device, self.app, self.prg = device, "a", "a.prg"

        run = m.Smoke.run
    monkeypatch.setattr(m, "Smoke", S)
    ran = []
    monkeypatch.setattr(m, "op_load", lambda s: ran.append("load") or s.run("load", [proto.Chunk(proto.ChunkKind.ACT, {})]))
    assert m.main(["--only", "load,shot,test"]) == 75
    assert ran == ["load"] and len(cancelled) == 1
    assert not os.path.exists(m.LOG)


def test_gui_side_effects_refuse_a_held_simulator(monkeypatch):
    # Clicking "Allow" on another app's prompt, closing the user's simulator
    # windows, warping their pointer and pushing over their app all drive the
    # machine; none may run while it is held, whichever platform branch is taken.
    import subprocess

    from ciqkit.capture import screenshot_utils as su
    from ciqkit.sim.session import SimSession

    ran = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(su, "_kill_orphan_monkeydo", lambda: ran.append("kill"))
    monkeypatch.setattr(su, "IS_MAC", True)
    hold.set_hold(indefinite=True)
    for fn in (su.dismiss_modal_dialogs, su._dismiss_system_alerts,
               su.close_aux_windows, lambda: su._park_pointer((0, 0, 10, 10))):
        with pytest.raises(hold.SimulatorHeld):
            fn()
    s = SimSession.__new__(SimSession)
    monkeypatch.setattr("ciqkit.sim.session._check_prg", lambda prg: None)
    with pytest.raises(hold.SimulatorHeld):
        s._push("venu3", "x.prg")
    assert ran == []


def test_non_finite_until_reads_as_held_not_expired():
    for lit in ("NaN", "Infinity", "-Infinity"):
        with open(hold.path(), "wb") as f:
            f.write((f'{{"mode": "pause", "until": {lit}, "since": 1}}').encode())
        h = hold.current()
        assert h is not None and h.indefinite, lit
        assert "unreadable hold file" in h.reason
        assert os.path.exists(hold.path()), "a corrupt hold must not be deleted"
        hold.describe(h)
    with pytest.raises(ValueError):
        hold.set_hold(until=float("inf"))


def test_expiry_cleanup_never_deletes_a_hold_set_in_between(monkeypatch):
    h = hold.set_hold(seconds=60)
    real_read = hold._read
    calls = []

    def racing_read(p):
        r = real_read(p)
        if not calls:                       # the first read sees the expired hold...
            calls.append(1)
            hold.set_hold(indefinite=True, reason="new")   # ...then the user sets another
        return r
    monkeypatch.setattr(hold, "_read", racing_read)
    got = hold.current(now=h.until + 1)
    assert got is not None and got.reason == "new"
    monkeypatch.setattr(hold, "_read", real_read)
    assert hold.current().reason == "new"
    assert [n for n in os.listdir(os.path.dirname(hold.path())) if ".expired." in n] == []


def test_check_does_not_recheck_the_runtime_dir_each_call(monkeypatch):
    hold.path()                             # vets this process's dir once
    from ciqkit import paths
    monkeypatch.setattr(paths, "runtime_dir",
                        lambda: pytest.fail("runtime_dir() called per check"))
    for _ in range(3):
        hold.check()


def test_simport_start_refuses_a_held_simulator(monkeypatch, capsys):
    from ciqkit.sim import simport
    hold.set_hold(indefinite=True)
    monkeypatch.setattr(simport, "status", lambda: simport.Status())
    monkeypatch.setattr("ciqkit.sim.preflight.detect_sdk", lambda: "/sdk")
    monkeypatch.setattr(simport.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("launched under a hold"))
    monkeypatch.setattr("ciqkit._compat.detached_popen",
                        lambda *a, **k: pytest.fail("launched under a hold"))
    assert simport.main(["--start"]) == 75
    assert "not launching" in capsys.readouterr().out
