"""The MCP surface while the user holds the simulator: it answers at once and
says what is going on; an agent is never left blocked in a tool call."""
import json
import threading

import pytest

from ciqkit.sim import client as sim_client
from ciqkit.sim import mcp_server
from ciqkit.sim.client import BrokerError

HOLD = {"since": 1.0, "until": 2.0, "mode": "pause", "reason": "email",
        "who": "user", "until_local": "14:35", "resume_in_s": 480.0}
OPEN_HOLD = dict(HOLD, until=None, until_local=None, resume_in_s=None)


def _held(jid="j1", hold=HOLD):
    return {"ok": False, "code": "held", "error": "held",
            "job": {"id": jid, "state": "queued", "held": True}, "hold": hold}


class Fake:
    """Scriptable client: ``waits`` is consumed one reply per WAIT."""
    submit_error = None
    waits: list = []
    submitted: list = []
    cancelled: list = []
    wait_kw: list = []
    status_reply: dict = {"ok": True, "jobs": [], "hold": None}

    def __init__(self, *a, **k):
        pass

    def submit(self, job):
        if Fake.submit_error:
            raise Fake.submit_error
        Fake.submitted.append(job)
        return f"j{len(Fake.submitted)}"

    def wait(self, jid, timeout_s=600.0, **kw):
        Fake.wait_kw.append((jid, timeout_s, kw))
        return Fake.waits.pop(0)

    def cancel(self, jid):
        Fake.cancelled.append(jid)
        return {"ok": True}

    def status(self):
        return dict(Fake.status_reply)


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    Fake.submit_error = None
    Fake.waits, Fake.submitted, Fake.cancelled, Fake.wait_kw = [], [], [], []
    Fake.status_reply = {"ok": True, "jobs": [], "hold": None}
    mcp_server._held_jobs.clear()
    monkeypatch.setattr(mcp_server, "Client", Fake)
    yield
    mcp_server._held_jobs.clear()


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "manifest.xml").write_text("<iq:manifest/>")
    (tmp_path / "bin").mkdir()
    return tmp_path


def _shot(proj, **kw):
    args = {"project": str(proj), "name": "home", "prg": "bin/App.prg",
            "device": "fenix7", **kw}
    return json.loads(mcp_server._call_tool("ciqsim_shot", args))


def test_held_shot_returns_a_structured_non_error_result(proj, capsys):
    Fake.waits = [_held()]
    r = _shot(proj)
    assert r["ok"] is False and r["code"] == "held"
    assert r["job_id"] == "j1" and r["still_queued"] is True
    assert r["hold"] == {"until_local": "14:35", "resume_in_s": 480.0,
                         "mode": "pause", "reason": "email"}
    for phrase in ("14:35", "Do NOT resubmit", "ciqsim_wait", "Never try to lift"):
        assert phrase in r["note"]
    assert Fake.wait_kw[0][2]["on_hold"] == "return"


def test_held_through_the_rpc_has_no_iserror(proj):
    Fake.waits = [_held()]
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "ciqsim_shot", "arguments": {
               "project": str(proj), "name": "home", "prg": "bin/App.prg",
               "device": "fenix7"}}}
    import io
    import sys
    buf = io.StringIO()
    old, sys.stdout = sys.stdout, buf
    try:
        mcp_server._handle(msg).join(30)
    finally:
        sys.stdout = old
    res = json.loads(buf.getvalue())["result"]
    assert "isError" not in res
    assert json.loads(res["content"][0]["text"])["code"] == "held"


def test_open_ended_hold_tells_the_agent_to_stop(proj):
    Fake.waits = [_held(hold=OPEN_HOLD)]
    r = _shot(proj)
    assert "until they resume" in r["note"] and "stop" in r["note"]
    assert "after None" not in r["note"]


def test_user_stopped_from_submit(proj):
    Fake.submit_error = BrokerError("user_stopped", "stopped",
                                    {"ok": False, "code": "user_stopped",
                                     "hold": dict(HOLD, mode="stop")})
    r = _shot(proj)
    assert r["ok"] is False and r["code"] == "user_stopped"
    assert "nothing was captured" in r["note"] and "not retry" in r["note"]
    assert not mcp_server._held_jobs


def test_user_stopped_from_wait(proj):
    Fake.waits = [{"ok": False, "code": "user_stopped", "error": "x",
                   "job": {"id": "j1", "state": "cancelled"}}]
    r = _shot(proj)
    assert r["code"] == "user_stopped" and r["job_id"] == "j1"


def test_held_applies_to_test_and_record_and_nav(proj):
    for tool, extra in (("ciqsim_test", {}), ("ciqsim_record", {"name": "c"}),
                        ("ciqsim_nav", {"to": "menu"})):
        Fake.waits = [_held()]
        r = json.loads(mcp_server._call_tool(
            tool, {"project": str(proj), "device": "fenix7",
                   "prg": "bin/App.prg", **extra}))
        assert r["code"] == "held", tool


def test_ciqsim_wait_returns_held_again_then_the_result(proj):
    Fake.waits = [_held(), {"ok": True, "job": {"id": "j1", "state": "done",
                                                 "results": []}}]
    mcp_server._held_jobs.add("j1")
    r = json.loads(mcp_server._call_tool("ciqsim_wait", {"job_id": "j1"}))
    assert r["code"] == "held" and "j1" in mcp_server._held_jobs
    r = json.loads(mcp_server._call_tool("ciqsim_wait", {"job_id": "j1", "max_s": 5}))
    assert r["ok"] is True and r["job_id"] == "j1"
    assert "j1" not in mcp_server._held_jobs
    assert Fake.wait_kw[0][1] == mcp_server.WAIT_DEFAULT_S
    assert Fake.wait_kw[1][1] == 5 and Fake.wait_kw[1][2]["on_hold"] == "return"


def test_ciqsim_wait_is_registered_with_a_schema():
    t = {x["name"]: x for x in mcp_server.TOOLS}["ciqsim_wait"]
    assert t["inputSchema"]["required"] == ["job_id"]
    assert set(t["inputSchema"]["properties"]) == {"job_id", "max_s"}
    assert "held" in t["description"]


def test_shots_stop_at_the_first_hold_and_name_what_did_not_run(proj):
    (proj / "ciqkit.toml").write_text(
        'device = "fenix7"\n'
        '[[screens]]\nname = "a"\n[[screens]]\nname = "b"\n[[screens]]\nname = "c"\n',
        encoding="utf-8")
    Fake.waits = [{"ok": True, "job": {"id": "j1", "state": "done", "results": []}},
                  _held(jid="j2")]
    r = json.loads(mcp_server._call_tool(
        "ciqsim_shots", {"project": str(proj), "all": True, "prg": "bin/App.prg"}))
    assert r["code"] == "held" and r["ok"] is False
    assert [x["screen"] for x in r["screens"]] == ["a", "b"]
    assert r["screens"][1]["job_id"] == "j2"
    assert r["not_run"] == ["c"] and "c" in r["note"]
    assert len(Fake.submitted) == 2
    assert mcp_server._held_jobs == {"j2"}


def test_status_shows_an_active_hold(monkeypatch):
    Fake.status_reply = {"ok": True, "jobs": [], "hold": HOLD}
    r = json.loads(mcp_server._call_tool("ciqsim_status", {}))
    assert r["hold"]["until_local"] == "14:35"
    assert "paused by the user" in r["hold_note"]
    Fake.status_reply = {"ok": True, "jobs": [], "hold": None}
    assert "hold_note" not in json.loads(mcp_server._call_tool("ciqsim_status", {}))


def test_eof_cancels_jobs_a_held_answer_left_queued(proj):
    Fake.waits = [_held(jid="j1")]
    _shot(proj)
    assert mcp_server._held_jobs == {"j1"}
    t = threading.Thread(target=mcp_server.serve, args=([],), daemon=True)
    t.start()
    t.join(30)
    assert Fake.cancelled == ["j1"]
    assert not mcp_server._held_jobs


def test_cancelling_a_job_forgets_it(monkeypatch):
    mcp_server._held_jobs.add("j9")
    mcp_server._call_tool("ciqsim_cancel", {"job_id": "j9"})
    assert not mcp_server._held_jobs


def test_agents_get_no_tool_to_start_or_lift_a_hold():
    for t in mcp_server.TOOLS:
        n = t["name"].lower()
        assert "hold" not in n and "resume" not in n, n
    assert sim_client.BrokerError  # the module the fakes mimic


def test_ciqsim_wait_gives_a_nav_job_the_nav_verdict(proj):
    # ran its steps, but the screen's expected text was contradicted: ciqsim_nav
    # says ok=false, so collecting the same job through ciqsim_wait must too.
    job = {"id": "j1", "state": "done", "label": "nav menu",
           "results": [{"kind": "reach", "result": {"ok": True, "anchor": False,
                                                     "screen": "menu"}}]}
    Fake.waits = [{"ok": True, "job": job}]
    r = json.loads(mcp_server._call_tool("ciqsim_wait", {"job_id": "j1"}))
    assert r["ok"] is False and "expected text" in r["error"]
    shot = {"id": "j2", "state": "done", "label": "shot a",
            "results": [{"kind": "shot", "result": {"ok": True}}]}
    Fake.waits = [{"ok": True, "job": shot}]
    assert json.loads(mcp_server._call_tool("ciqsim_wait", {"job_id": "j2"}))["ok"] is True


def test_ciqsim_wait_reads_the_brokers_real_job_shape(proj):
    # The broker's job dict (_job_full) carries `chunks` as an int count; the
    # verdict must not iterate it.
    from ciqkit.sim.broker import Broker
    from ciqkit.sim.protocol import Chunk, ChunkKind, Job

    j = Job(app="a", label="nav menu", chunks=[Chunk(ChunkKind.REACH)])
    j.results = [{"kind": "reach", "result": {"ok": True, "anchor": False,
                                              "screen": "menu"}}]
    job = Broker(session=object())._job_full(j)
    assert isinstance(job["chunks"], int)
    Fake.waits = [{"ok": True, "job": job}]
    r = json.loads(mcp_server._call_tool("ciqsim_wait", {"job_id": job["id"]}))
    assert "TypeError" not in json.dumps(r)
    assert r["ok"] is False and "expected text" in r["error"]


def test_a_held_answer_in_stop_mode_is_a_stop_not_a_queued_job(proj):
    Fake.waits = [_held(hold=dict(HOLD, mode="stop", until=None, until_local=None))]
    r = _shot(proj)
    assert r["code"] == "user_stopped" and "still_queued" not in r
    assert not mcp_server._held_jobs
    assert "queued" not in r["note"] or "cancelled" in r["note"]


def test_ciqsim_wait_tracks_a_job_from_an_earlier_process_when_held_again(proj):
    Fake.waits = [_held("jold")]
    r = json.loads(mcp_server._call_tool("ciqsim_wait", {"job_id": "jold"}))
    assert r["code"] == "held"
    assert mcp_server._held_jobs == {"jold"}      # so stdin EOF cancels it
