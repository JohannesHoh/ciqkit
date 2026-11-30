"""Client policy and CLI behaviour while the user holds the simulator."""
import json
import signal

import pytest

from ciqkit import build
from ciqkit.sim import client
from ciqkit.sim import protocol as proto
from ciqkit.sim.client import BrokerError, Client
from ciqkit.sim.protocol import Chunk, ChunkKind, Job, Op

TIMED = {"until": 9e9, "mode": "pause", "reason": "", "who": "user", "resume_in_s": 300}
OPEN = {"until": None, "mode": "pause", "reason": "", "who": "user", "resume_in_s": None}
STOP = {"until": None, "mode": "stop", "reason": "", "who": "user", "resume_in_s": None}
DONE = {"ok": True, "job": {"id": "j1", "state": "done", "results": []}}


def held(hold):
    return {"ok": False, "code": proto.E_HELD, "error": "simulator paused by the user",
            "job": {"id": "j1", "held": True}, "hold": hold}


def stopped():
    return {"ok": False, "code": proto.E_USER_STOPPED,
            "error": "simulator stopped by the user",
            "job": {"id": "j1", "error_code": "user_stopped"}, "hold": STOP}


def _job():
    return Job(app="a", device="venu3", chunks=[Chunk(ChunkKind.SHOT, {"name": "x"})])


class Rpc:
    """Scripted broker: WAIT replies come from a queue; every request is kept."""

    def __init__(self, waits, submit=None):
        self.waits = list(waits)
        self.submit = submit or {"ok": True, "job_id": "j1"}
        self.reqs = []

    def __call__(self, req, read_timeout=None):
        self.reqs.append(req)
        if req["op"] == Op.SUBMIT:
            return self.submit
        return self.waits.pop(0)

    def waited(self):
        return [r for r in self.reqs if r["op"] == Op.WAIT]


def _client(monkeypatch, rpc):
    c = Client(autospawn=False)
    monkeypatch.setattr(c, "_rpc", rpc)
    return c


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("CIQKIT_ON_HOLD", raising=False)


def test_auto_waits_through_a_timed_hold_on_the_same_job(monkeypatch):
    rpc = Rpc([held(TIMED), held(TIMED), DONE])
    seen = []
    r = _client(monkeypatch, rpc).submit_wait(_job(), on_held=seen.append)
    assert r["ok"] is True and len(seen) == 2
    assert {w["job_id"] for w in rpc.waited()} == {"j1"}
    assert sum(1 for q in rpc.reqs if q["op"] == Op.SUBMIT) == 1
    assert [w["on_hold"] for w in rpc.waited()] == ["return", "block", "block"]


def test_auto_returns_at_once_on_an_indefinite_hold(monkeypatch):
    rpc = Rpc([held(OPEN)])
    r = _client(monkeypatch, rpc).submit_wait(_job())
    assert r["code"] == proto.E_HELD and len(rpc.waited()) == 1


def test_a_stop_ends_every_mode(monkeypatch):
    for mode in ("auto", "wait", "fail"):
        rpc = Rpc([stopped()])
        r = _client(monkeypatch, rpc).submit_wait(_job(), on_hold=mode)
        assert r["code"] == proto.E_USER_STOPPED and len(rpc.waited()) == 1


def test_wait_mode_waits_through_an_indefinite_hold(monkeypatch):
    rpc = Rpc([held(OPEN), held(OPEN), DONE])
    r = _client(monkeypatch, rpc).submit_wait(_job(), on_hold="wait")
    assert r["ok"] is True
    assert {w["on_hold"] for w in rpc.waited()} == {"block"}


def test_fail_mode_returns_on_a_timed_hold(monkeypatch):
    rpc = Rpc([held(TIMED)])
    seen = []
    r = _client(monkeypatch, rpc).submit_wait(_job(), on_hold="fail", on_held=seen.append)
    assert r["code"] == proto.E_HELD and len(seen) == 1
    assert rpc.waited()[0]["on_hold"] == "return"


def test_env_sets_the_default_and_an_argument_beats_it(monkeypatch):
    monkeypatch.setenv("CIQKIT_ON_HOLD", "fail")
    assert _client(monkeypatch, Rpc([held(TIMED)])).submit_wait(_job())["code"] == "held"
    rpc = Rpc([held(OPEN), DONE])
    assert _client(monkeypatch, rpc).submit_wait(_job(), on_hold="wait")["ok"] is True
    monkeypatch.setenv("CIQKIT_ON_HOLD", "bogus")
    assert client.resolve_on_hold(None) == "auto"
    with pytest.raises(ValueError):
        client.resolve_on_hold("bogus")


def test_held_time_is_not_charged_to_the_budget(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(client.time, "monotonic", lambda: clock["t"])
    rpc = Rpc([held(TIMED), held(TIMED), held(TIMED), DONE])

    def advance(req, read_timeout=None):
        r = rpc(req, read_timeout)
        if req["op"] == Op.WAIT:
            # first call: answered at once; later ones sat in the hold for 30 s
            clock["t"] += 2 if len(rpc.waited()) == 1 else client.HELD_POLL_S + 2
        return r

    c = Client(autospawn=False)
    monkeypatch.setattr(c, "_rpc", advance)
    assert c.submit_wait(_job(), timeout_s=100)["ok"] is True
    sent = [w["timeout_s"] for w in rpc.waited()]
    assert sent[0] == 100
    assert sent[1] == pytest.approx(98) and sent[3] == pytest.approx(94)


def test_a_refused_submit_is_returned_not_raised(monkeypatch):
    reply = {"ok": False, "code": proto.E_USER_STOPPED, "error": "stopped", "hold": STOP}
    seen = []
    rpc = Rpc([], submit=reply)
    r = _client(monkeypatch, rpc).submit_wait(_job(), on_held=seen.append)
    assert r["ok"] is False and r["code"] == proto.E_USER_STOPPED and seen == [reply]
    assert rpc.waited() == []
    with pytest.raises(BrokerError):                  # plain submit still raises
        _client(monkeypatch, rpc).submit(_job())


def test_other_refused_submits_still_raise(monkeypatch):
    rpc = Rpc([], submit={"ok": False, "code": proto.E_INVALID, "error": "bad"})
    with pytest.raises(BrokerError):
        _client(monkeypatch, rpc).submit_wait(_job())


# --- CLI ---------------------------------------------------------------------

@pytest.fixture
def project(tmp_path, monkeypatch):
    p = tmp_path / "my-app"
    (p / "resources" / "drawables").mkdir(parents=True)
    (p / "manifest.xml").write_text("<iq:manifest/>")
    (p / "ciqkit.toml").write_bytes(
        b'[[screens]]\nname = "a"\n[[screens]]\nname = "b"\n[[screens]]\nname = "c"\n')
    monkeypatch.setattr(build, "resolve_device", lambda proj, d: d or "venu3")
    return p


def _fake_broker(monkeypatch, replies):
    """Replace the broker round trips; return the list of submitted jobs."""
    class Submitted(list):
        cancelled: list

    submitted = Submitted()
    submitted.cancelled = []
    monkeypatch.setattr(Client, "submit",
                        lambda self, job: submitted.append(job) or f"j{len(submitted)}")
    monkeypatch.setattr(Client, "cancel",
                        lambda self, jid: submitted.cancelled.append(jid) or {"ok": True})
    monkeypatch.setattr(Client, "wait", lambda self, jid, timeout_s, **kw: replies.pop(0))
    return submitted


def test_shot_exits_75_with_a_stderr_line(project, monkeypatch, capsys):
    submitted = _fake_broker(monkeypatch, [held(OPEN)])
    rc = client.main(["shot", "home", "--project", str(project)])
    cap = capsys.readouterr()
    assert rc == client.EX_TEMPFAIL == 75
    assert json.loads(cap.out)["code"] == "held"
    assert "simulator paused by the user — not waiting" in cap.err
    # The CLI gave up, so the job it submitted must not stay queued (a retry
    # on exit 75 would otherwise run beside it after the resume).
    assert submitted.cancelled == [submitted[0].id]
    assert "cancelled" in cap.err and "re-run" in cap.err


def test_ctrl_c_cancels_the_job_it_submitted(project, monkeypatch):
    submitted = _fake_broker(monkeypatch, [])

    def interrupted(self, jid, timeout_s, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(Client, "wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        client.main(["shot", "home", "--project", str(project)])
    assert submitted.cancelled == [submitted[0].id]


def test_sigterm_cancels_the_job_it_submitted_and_restores_the_handler(project, monkeypatch):
    # `timeout 600 ciqkit sim shot` or a harness killing its Bash call: Python's
    # default SIGTERM ends the process without unwinding, so the job stayed queued.
    submitted = _fake_broker(monkeypatch, [])

    def killed(self, jid, timeout_s, **kw):
        signal.raise_signal(signal.SIGTERM)
    monkeypatch.setattr(Client, "wait", killed)
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as e:
        client.main(["shot", "home", "--project", str(project)])
    assert e.value.code == 128 + signal.SIGTERM
    assert submitted.cancelled == [submitted[0].id]
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_stop_needs_no_cancel_and_wait_never_cancels(project, monkeypatch, capsys):
    submitted = _fake_broker(monkeypatch, [stopped()])
    assert client.main(["shot", "home", "--project", str(project)]) == 75
    assert submitted.cancelled == []            # the Stop already cancelled it
    cancels = []
    monkeypatch.setattr(Client, "cancel", lambda self, jid: cancels.append(jid))
    monkeypatch.setattr(Client, "wait", lambda self, jid, timeout_s, **kw: held(OPEN))
    assert client.main(["wait", "j1", "--on-hold", "fail"]) == 75
    assert cancels == []                        # re-attaching to a job it did not submit


def test_a_timed_hold_prints_waiting_and_continues(project, monkeypatch, capsys):
    _fake_broker(monkeypatch, [held(TIMED), DONE])
    rc = client.main(["shot", "home", "--project", str(project)])
    assert rc == 0
    assert "waiting, Ctrl+C to give up" in capsys.readouterr().err


def test_on_hold_fail_flag_gives_up_on_a_timed_hold(project, monkeypatch, capsys):
    _fake_broker(monkeypatch, [held(TIMED)])
    rc = client.main(["shot", "home", "--project", str(project), "--on-hold", "fail"])
    assert rc == 75 and "not waiting" in capsys.readouterr().err


def test_shots_stops_submitting_after_a_hold(project, monkeypatch, capsys):
    ok = {"ok": True, "job": {"id": "j", "results": [
        {"kind": ChunkKind.SHOT, "result": {"ok": True, "path": "/o/a.png"}}]}}
    submitted = _fake_broker(monkeypatch, [ok, held(OPEN), DONE])
    rc = client.main(["shots", "--all", "--project", str(project)])
    cap = capsys.readouterr()
    assert rc == 75 and len(submitted) == 2
    rows = [json.loads(line) for line in cap.out.splitlines()]
    assert rows[1]["code"] == "held" and rows[1]["hold"]["mode"] == "pause"
    assert rows[2]["not_run"] == ["c"]
    assert "not run: c" in cap.err


def test_wait_command_honours_the_flag(monkeypatch, capsys):
    monkeypatch.setattr(Client, "wait", lambda self, jid, timeout_s, **kw: held(OPEN))
    rc = client.main(["wait", "j1", "--on-hold", "fail"])
    assert rc == 75 and "not waiting" in capsys.readouterr().err


def test_user_stopped_exits_75_for_phone(monkeypatch, capsys):
    monkeypatch.setattr(Client, "submit_wait", lambda self, job, timeout_s=None, **kw: stopped())
    assert client.main(["phone", "connected"]) == 75


def test_status_prints_the_hold(monkeypatch, capsys):
    st = {"ok": True, "loaded": None, "current": None, "jobs": [],
          "hold": dict(OPEN, since=1.0)}
    monkeypatch.setattr(Client, "status", lambda self: st)
    assert client.main(["status"]) == 0
    assert "hold: simulator paused by the user until they resume" in capsys.readouterr().out
