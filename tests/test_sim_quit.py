"""Who submitted a job (`client_pid`) and `ciqkit sim quit`.

FakeSession-based like test_scheduler: no simulator, GUI or display. The
process-table helpers run against a faked `pgrep`, the lease is the real file
lock in the per-test runtime dir.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from ciqkit import _compat, hold, leases
from ciqkit.capture import simctl
from ciqkit.sim import broker as broker_mod
from ciqkit.sim import client, transport
from ciqkit.sim import protocol as proto
from ciqkit.sim.broker import Broker
from ciqkit.sim.protocol import Chunk, ChunkKind, Job, JobState, Op
from test_broker_hold import HoldSession, _job, _loads, _resume, _start, _submit
from test_scheduler import FakeSession, _wait_done, _wait_for

broker_mod.leaselib = None  # no real 'sim' lease in unit tests

UNIX_PEERS = hasattr(socket, "AF_UNIX") and sys.platform in ("darwin", "linux")


# ── client_pid: who submitted the job ────────────────────────────────────────

def test_the_wire_cannot_name_a_client_pid():
    j = Job(app="a", chunks=[Chunk(ChunkKind.ACT, {})], owner="o", label="l")
    j.client_pid = 4242
    back = Job.from_dict(j.to_dict())
    assert back.client_pid is None and back.owner == "o" and back.label == "l"


@pytest.mark.skipif(not UNIX_PEERS, reason="peer pid needs a unix socket on macOS/Linux")
def test_peer_pid_is_the_process_that_connected(short_runtime_dir):
    path = os.path.join(short_runtime_dir, "p.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    srv.settimeout(20)
    child = subprocess.Popen([sys.executable, "-c",
                              "import socket, sys\n"
                              "s = socket.socket(socket.AF_UNIX)\n"
                              "s.connect(sys.argv[1])\n"
                              "s.recv(1)\n", path])
    conn = None
    try:
        conn, _ = srv.accept()
        assert transport.peer_pid(conn) == child.pid != os.getpid()
    finally:
        if conn is not None:
            conn.sendall(b"x")
            conn.close()
        child.wait(20)
        srv.close()


def test_a_tcp_peer_has_no_pid():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    c = socket.create_connection(srv.getsockname(), timeout=5)
    conn, _ = srv.accept()
    try:
        assert transport.peer_pid(conn) is None
    finally:
        for s in (conn, c, srv):
            s.close()


def _over_a_connection(b, reqs):
    """Run `_handle_conn` on one end of a socketpair; the replies, in order."""
    a, z = socket.socketpair()
    th = threading.Thread(target=broker_mod._handle_conn, args=(b, z), daemon=True)
    broker_mod._CONN_SLOTS.acquire()        # _handle_conn gives it back
    th.start()
    out = []
    try:
        f = a.makefile("rb")
        for r in reqs:
            a.sendall(proto.dumps(r))
            out.append(proto.loads(f.readline()))
    finally:
        a.close()
        th.join(timeout=5)
    return out


def test_submit_records_the_kernel_reported_pid_and_status_shows_it():
    b = Broker(session=FakeSession())        # no scheduler: the job stays queued
    job = Job(app="a", chunks=[Chunk(ChunkKind.ACT, {})], label="L")
    sent = {**job.to_dict(), "client_pid": 1}    # a lie the broker must not take
    sub, st = _over_a_connection(b, [{"op": Op.SUBMIT, "job": sent}, {"op": Op.STATUS}])
    assert sub["ok"], sub
    want = os.getpid() if UNIX_PEERS else None   # socketpair is TCP on Windows
    assert b.jobs[job.id].client_pid == want
    assert [j["client_pid"] for j in st["jobs"]] == [want]


def test_human_status_has_a_pid_column(capsys):
    row = {"id": "abc", "state": "running", "priority": 50, "eff": 50.0, "chunk": 1,
           "chunks": 3, "eta_s": 2.0, "label": "shot x", "client_pid": 31337}
    client._print_status({"ok": True, "jobs": [row, {**row, "id": "def",
                                                     "state": "queued", "client_pid": None}]})
    out = capsys.readouterr().out
    assert "PID" in out and "31337" in out
    assert [ln.split()[6] for ln in out.splitlines()[-2:]] == ["31337", "-"]


# ── QUIT in the broker ───────────────────────────────────────────────────────

class QuitSession(HoldSession):
    """Records when and on which thread the simulator was closed."""

    def __init__(self):
        super().__init__()
        self.quit_at = []           # (thread, t0, t1)
        self.quit_reply = None

    def quit(self):
        t0 = time.time()
        r = super().quit()
        with self.lock:
            self.quit_at.append((threading.current_thread(), t0, time.time()))
        return self.quit_reply or {**r, "was_running": True, "still_running": False}


@pytest.fixture
def broker():
    started = []

    def start():
        b, f = _start(QuitSession())
        started.append(b)
        return b, f
    yield start
    hold.clear()
    for b in started:
        b.handle({"op": Op.SHUTDOWN})


def _quit(b, force=False):
    return b.handle({"op": Op.QUIT, "force": force})


def test_an_idle_quit_closes_the_simulator_on_the_scheduler_side(broker):
    b, fake = broker()
    r = _quit(b)
    assert r["ok"] is True and r["was_running"] is True and r["cancelled"] == []
    assert r["hold"] is None
    assert len(fake.quit_at) == 1 and fake.quit_at[0][0] is not threading.current_thread()


def test_a_running_job_refuses_a_quit_at_once_and_is_named(broker):
    b, fake = broker()
    job = _job("A", n_acts=12)
    job.owner = "agent-7"
    b.handle({"op": Op.SUBMIT, "job": job.to_dict()}, client_pid=777)
    _wait_for(lambda: b.jobs[job.id].state == JobState.RUNNING, what="A running")
    t0 = time.time()
    r = _quit(b)
    assert time.time() - t0 < 1.0, "a refusal must not wait for a boundary"
    assert r["ok"] is False and r["code"] == proto.E_IN_USE
    assert r["running_job"]["id"] == job.id
    assert r["running_job"]["client_pid"] == 777 and r["running_job"]["owner"] == "agent-7"
    assert "pid 777" in r["error"] and "agent-7" in r["error"] and "A" in r["error"]
    assert _wait_done(b, job.id).state == JobState.DONE
    assert fake.quits == 0


def test_force_cancels_the_jobs_at_a_boundary_then_closes(broker):
    b, fake = broker()
    a = _submit(b, _job("A", n_acts=12))
    w = _submit(b, _job("W", n_acts=2))
    _wait_for(lambda: a.state == JobState.RUNNING, what="A running")
    r = _quit(b, force=True)
    assert r["ok"] is True and sorted(r["cancelled"]) == sorted([a.id, w.id])
    for j in (a, w):
        assert j.state == JobState.CANCELLED and j.error_code == proto.E_SIM_QUIT
    assert fake.quits == 1
    (_, q0, q1), = fake.quit_at
    assert all(e <= q0 or s >= q1 for s, e in fake.busy), "closed beside a chunk"
    assert b.session.current is None


def test_a_quit_during_a_pause_keeps_the_queue_and_resume_reloads(broker):
    b, fake = broker()
    a = _submit(b, _job("A", n_acts=4))
    _wait_for(lambda: a.state == JobState.RUNNING and fake.acts >= 1, what="A running")
    hold.set_hold(indefinite=True)
    r = _quit(b)                           # no --force needed under a hold
    assert r["ok"] is True and r["cancelled"] == [] and r["hold"]["mode"] == "pause"
    assert fake.quits == 1 and a.state not in broker_mod.TERMINAL
    _resume(b)
    assert _wait_done(b, a.id).state == JobState.DONE
    assert len(_loads(fake, "A")) == 2, "the resumed job did not reload its app"


def test_a_quit_that_leaves_the_simulator_up_is_a_failure(broker):
    b, fake = broker()
    fake.quit_reply = {"ok": False, "was_running": True, "still_running": True}
    r = _quit(b)
    assert r["ok"] is False and r["code"] == proto.E_INTERNAL
    assert r["still_running"] is True


def test_quit_force_must_be_a_bool():
    r = Broker(session=FakeSession()).handle({"op": Op.QUIT, "force": "yes"})
    assert r["code"] == proto.E_BAD_REQUEST


def test_a_stop_hold_still_closes_the_simulator_through_the_shared_path(broker):
    b, fake = broker()
    a = _submit(b, _job("A", n_acts=12))
    _wait_for(lambda: a.state == JobState.RUNNING, what="A running")
    hold.set_hold(indefinite=True, mode="stop")
    with b.cond:
        b.cond.notify_all()
    _wait_for(lambda: fake.quits == 1, what="the Stop closing the simulator")
    assert _wait_done(b, a.id).error_code == proto.E_USER_STOPPED


# ── the process table ────────────────────────────────────────────────────────

@pytest.fixture
def mac(monkeypatch):
    su = simctl._su()
    seen = []
    state = {"pids": "123\n"}

    def fake_run(argv, **kw):
        seen.append((argv, kw))
        if argv[0] == "pgrep":
            out = state["pids"]
            return subprocess.CompletedProcess(argv, 0 if out else 1, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(su.subprocess, "run", fake_run)
    monkeypatch.setattr(su, "IS_MAC", True)
    monkeypatch.setattr(su, "IS_WIN", False)
    monkeypatch.setattr(su.time, "sleep", lambda *_: None)
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)

    def no_window(*a, **k):
        raise AssertionError("a process-table quit must not ask for windows")
    monkeypatch.setattr(su, "find_sim_window", no_window)
    return seen, state


def test_simulator_pids_reads_pgrep_scoped_to_our_uid(mac):
    seen, state = mac
    assert simctl.simulator_pids() == [123]
    argv, kw = seen[-1]
    assert argv == ["pgrep", "-x", "-u", "501", "simulator"] and kw.get("timeout")
    state["pids"] = ""
    assert simctl.simulator_pids() == []


def test_a_windowless_simulator_is_still_closed(mac, monkeypatch):
    seen, state = mac

    def pkill_then_gone(argv, **kw):
        seen.append((argv, kw))
        if argv[0] == "pkill":
            state["pids"] = ""
        out = state["pids"] if argv[0] == "pgrep" else ""
        return subprocess.CompletedProcess(argv, 0 if out or argv[0] != "pgrep" else 1,
                                           out, "")
    monkeypatch.setattr(simctl._su().subprocess, "run", pkill_then_gone)
    assert simctl.quit_simulator() == {"was_running": True, "still_running": False}
    assert [a for a, _ in seen if a[0] == "pkill"] == [
        ["pkill", "-x", "-u", "501", "simulator"]]


def test_no_simulator_means_no_kill(mac):
    seen, state = mac
    state["pids"] = ""
    assert simctl.quit_simulator() == {"was_running": False, "still_running": False}
    assert not [a for a, _ in seen if a[0] == "pkill"]


def test_a_simulator_that_survives_the_kill_is_reported(mac, monkeypatch):
    monkeypatch.setattr(simctl, "QUIT_GONE_WAIT_S", 0.0)
    assert simctl.quit_simulator() == {"was_running": True, "still_running": True}


def test_quit_off_mac_and_windows_does_not_guess(monkeypatch):
    su = simctl._su()
    monkeypatch.setattr(su, "IS_MAC", False)
    monkeypatch.setattr(su, "IS_WIN", False)
    with pytest.raises(RuntimeError, match="macOS and Windows only"):
        simctl.quit_simulator()


# ── `ciqkit sim quit` ────────────────────────────────────────────────────────

@pytest.fixture
def no_broker(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("quit must never start a broker")
    monkeypatch.setattr(client, "spawn_daemon", boom)

    def not_running(self):
        assert not self.autospawn
        raise client.BrokerNotRunning("no broker")
    monkeypatch.setattr(client.Client, "_connect", not_running)
    closes = []

    def fake_quit(why=""):
        closes.append(why)
        return {"was_running": bool(fake_quit.running), "still_running": False}
    fake_quit.running = True
    monkeypatch.setattr(simctl, "quit_simulator", fake_quit)
    return closes, fake_quit


def _run(capsys, *argv):
    code = client.main(["quit", *argv])
    cap = capsys.readouterr()
    return code, json.loads(cap.out.strip().splitlines()[-1]), cap.err


def test_quit_without_a_broker_closes_it_here(no_broker, capsys):
    closes, _ = no_broker
    code, r, err = _run(capsys)
    assert code == 0 and r["ok"] and r["was_running"] and r["via"] == "direct"
    assert len(closes) == 1 and "simulator closed" in err


def test_quit_with_nothing_running_says_so_and_exits_0(no_broker, capsys):
    _, fake_quit = no_broker
    fake_quit.running = False
    code, r, err = _run(capsys)
    assert code == 0 and r["ok"] and r["was_running"] is False
    assert "no simulator was running" in err


def _hold_sim_lease_elsewhere():
    """The `sim` lease as another process holds it: a separate lock fd (flock
    is per open file), and no reentrancy env var in this process."""
    lock_path, holder_path = leases._paths("sim")
    fd = _compat.open_lock_file(lock_path)
    assert _compat.try_lock(fd)
    with open(holder_path, "w", encoding="utf-8") as fh:
        json.dump({"resource": "sim", "pid": 4242, "who": "my-script",
                   "since": "2026-12-01T10:00:00"}, fh)
    return fd


def test_a_script_holding_the_lease_refuses_quit_with_75(no_broker, capsys):
    closes, _ = no_broker
    fd = _hold_sim_lease_elsewhere()
    try:
        code, r, err = _run(capsys)
        assert code == client.EX_TEMPFAIL and r["code"] == proto.E_IN_USE
        assert r["lease"]["who"] == "my-script" and "pid 4242" in r["error"]
        assert closes == [] and "not closed" in err
        code, r, _ = _run(capsys, "--force")
        assert code == 0 and r["ok"] and len(closes) == 1
    finally:
        os.close(fd)


def test_quit_under_a_hold_goes_ahead_without_the_lease(no_broker, capsys):
    closes, _ = no_broker
    hold.set_hold(indefinite=True)
    try:
        code, r, err = _run(capsys)
    finally:
        hold.clear()
    assert code == 0 and r["ok"] and r["hold"]["mode"] == "pause" and len(closes) == 1
    assert "still held" in err


def test_quit_where_it_cannot_close_exits_1(no_broker, capsys, monkeypatch):
    def unsupported(why=""):
        raise RuntimeError("closing the simulator is supported on macOS and Windows only")
    monkeypatch.setattr(simctl, "quit_simulator", unsupported)
    code, r, _ = _run(capsys)
    assert code == 1 and r["code"] == proto.E_INTERNAL and "macOS and Windows" in r["error"]


def test_quit_through_a_broker_maps_in_use_to_75(monkeypatch, capsys):
    reply = proto.error_reply(proto.E_IN_USE, "the simulator is in use by job x",
                              running_job={"id": "x", "client_pid": 9}, jobs=[])

    def refused(self, force=False):
        assert force is False
        raise client.BrokerError(proto.E_IN_USE, reply["error"], reply)
    monkeypatch.setattr(client.Client, "quit", refused)
    code, r, _ = _run(capsys)
    assert code == client.EX_TEMPFAIL and r["running_job"]["client_pid"] == 9


def test_quit_through_a_broker_passes_force_and_reports(monkeypatch, capsys):
    seen = []

    def ok(self, force=False):
        seen.append(force)
        return {"ok": True, "was_running": True, "still_running": False,
                "cancelled": ["a", "b"], "hold": None}
    monkeypatch.setattr(client.Client, "quit", ok)
    code, r, err = _run(capsys, "--force")
    assert code == 0 and seen == [True] and r["via"] == "broker"
    assert "cancelled 2 job(s)" in err
