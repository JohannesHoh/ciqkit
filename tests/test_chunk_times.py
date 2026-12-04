"""scripts/chunk_times.py on a synthetic brokerd.log."""
import importlib.util
import os

_P = os.path.join(os.path.dirname(__file__), "..", "scripts", "chunk_times.py")
_spec = importlib.util.spec_from_file_location("chunk_times", _P)
ct = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ct)

LOG = """\
2026-12-04 10:00:00 INFO ciqkit.sim.broker chunk done job=a ix=0 kind=LOAD ok=true secs=30.0 build_s=20.0 load_s=10.0
2026-12-04 10:00:31 INFO ciqkit.sim.broker chunk done job=a ix=1 kind=ACT ok=true secs=2.0
2026-12-04 10:00:34 INFO ciqkit.sim.broker chunk done job=a ix=2 kind=ACT ok=false secs=1.0
2026-12-04 10:00:35 INFO ciqkit.capture simulator restart done secs=12.5
2026-12-04 10:00:37 INFO ciqkit.sim simulator restart reason=load-unverified job=b detail=attempt=1 saw=unchanged app=x
2026-12-04 10:00:38 INFO ciqkit.capture restarting the Connect IQ simulator
2026-12-04 10:00:40 INFO ciqkit.capture restarting the Connect IQ simulator
2026-12-04 10:00:45 INFO ciqkit.sim.broker chunk done job=b ix=0 kind=LOAD ok=true secs=40.0 prebuild_s=15.0 load_s=25.0
2026-12-04 10:00:36 INFO ciqkit.sim.broker job done job=a state=failed total_s=50.0 run_s=33.0 wait_s=17.0 rewinds=1 chunks=3
garbage line
"""


def test_summary_totals():
    s = ct.summarise(LOG.splitlines())
    assert s["kinds"]["ACT"] == {"n": 2, "failed": 1, "secs": 3.0}
    # a prebuilt LOAD's prebuild_s is build time too
    assert (s["build_s"], s["load_s"], s["builds"]) == (35.0, 35.0, 2)
    # a done whose start the log cut off, a reason + its kill line, and a kill
    # line with no reason (an older broker's restart)
    assert (s["restarts"], s["restart_s"]) == (3, 12.5)
    assert dict(s["restart_reasons"]) == {"load-unverified": 1, "unlogged": 2}
    assert (s["jobs"], s["run_s"], s["wait_s"], s["rewinds"]) == (1, 33.0, 17.0, 1)
    out = ct.render(s)
    assert "LOAD" in out and "restarts: 3" in out and "load-unverified 1" in out


def test_a_restart_that_found_no_simulator_to_kill_is_not_unlogged():
    """_quit_simulator logs no "restarting" line when nothing was running; the
    reason and done lines alone are one fully logged restart."""
    log = [
        "INFO ciqkit.sim simulator restart reason=wedged job=a detail=-",
        "INFO ciqkit.capture simulator restart done secs=9.0",
        "INFO ciqkit.sim simulator restart reason=load-unverified job=b detail=-",
        "INFO ciqkit.capture restarting the Connect IQ simulator",
        "INFO ciqkit.capture simulator restart done secs=11.0",
        # a restart that failed: reason, kill, no done; then another
        "INFO ciqkit.sim simulator restart reason=wedged job=c detail=-",
        "INFO ciqkit.capture restarting the Connect IQ simulator",
        "INFO ciqkit.sim simulator restart reason=wedged job=c detail=-",
        "INFO ciqkit.capture simulator restart done secs=10.0",
    ]
    s = ct.summarise(log)
    assert (s["restarts"], s["restart_s"]) == (4, 30.0)
    assert dict(s["restart_reasons"]) == {"wedged": 3, "load-unverified": 1}


def test_main_reads_a_file(tmp_path, capsys):
    p = tmp_path / "brokerd.log"
    p.write_bytes(LOG.encode())
    assert ct.main(["x", str(p)]) == 0
    assert "rewinds: 1" in capsys.readouterr().out
    assert ct.main(["x", str(tmp_path / "missing.log")]) == 1
