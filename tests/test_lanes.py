"""lanes.py: the registry of runs that happen beside the broker."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

from ciqkit import _compat, lanes


def test_register_list_finish_roundtrip():
    p = lanes.register("headless", "local", "unit tests", "/x/proj/", "venu3",
                       os.getpid(), 4242)
    (e,) = lanes.list_live()
    assert (e["kind"], e["where"], e["project"], e["device"], e["client_pid"]) == \
        ("headless", "local", "proj", "venu3", 4242)
    assert lanes.list_recent() == []
    lanes.finish(p, True)
    assert lanes.list_live() == []
    (r,) = lanes.list_recent()
    assert r["ok"] is True


def test_dead_pid_is_dropped(monkeypatch):
    p = lanes.register("headless", "local", pid=999999)
    monkeypatch.setattr(lanes, "pid_alive", lambda pid: False)
    assert lanes.list_live() == []
    assert not os.path.exists(p)


def test_unknown_pid_is_kept_until_max_live(monkeypatch):
    lanes.register("headless", "local", pid=0)
    monkeypatch.setattr(lanes, "pid_alive", lambda pid: False)
    assert len(lanes.list_live()) == 1
    assert lanes.list_live(now=lanes.time.time() + lanes.MAX_LIVE_S + 5) == []


def test_finished_entries_are_pruned_after_keep_s():
    p = lanes.register("headless", "wp-peer", pid=os.getpid())
    lanes.finish(p, False)
    assert len(lanes.list_recent()) == 1
    assert lanes.list_recent(now=lanes.time.time() + lanes.KEEP_S + 5) == []
    assert not os.path.exists(p)


def test_garbage_entry_is_pruned_and_missing_finish_is_ignored(tmp_path):
    d = lanes._dir()
    bad = os.path.join(d, "x.json")
    with open(bad, "wb") as f:
        f.write(b"{not json")
    assert lanes.list_live() == []
    assert not os.path.exists(bad)
    lanes.finish(str(tmp_path / "nope.json"), True)    # no raise


def test_pid_alive_is_the_compat_one():
    assert lanes.pid_alive is _compat.pid_alive


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"),
                    reason="runs the .sh with a fake docker; Git Bash path quirks on Windows")
def test_headless_script_registers_and_finishes(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "manifest.xml").write_text("<x/>")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text("#!/bin/sh\necho 'tests passed'\nexit 0\n")
    docker.chmod(0o755)
    env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
               PYTHONPATH=os.path.join(root, "src"))
    r = subprocess.run(["bash", os.path.join(root, "scripts", "unit_tests_headless.sh"),
                        str(proj), "venu3"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    # The script ran in a child with the same XDG_RUNTIME_DIR (conftest).
    (e,) = lanes.list_recent()
    assert e["ok"] is True and e["project"] == "proj" and e["device"] == "venu3"
    assert e["client_pid"] == os.getpid() and e["where"] == "local"
    assert json.dumps(e)
