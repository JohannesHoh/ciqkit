"""Numeric CIQSIM_* settings: a typo must not stop every command at import."""
import logging
import os
import subprocess
import sys

import pytest

from ciqkit.sim import envcfg


@pytest.mark.parametrize("raw", ["abc", "30m", "nan", "inf", "-1", ""])
def test_a_bad_float_falls_back_to_the_default(monkeypatch, raw, caplog):
    monkeypatch.setenv("CIQSIM_X", raw)
    with caplog.at_level(logging.WARNING):
        assert envcfg.env_float("CIQSIM_X", 7.0) == 7.0
    assert ("CIQSIM_X" in caplog.text) == bool(raw)


def test_good_values_are_used(monkeypatch):
    monkeypatch.setenv("CIQSIM_X", " 2.5 ")
    assert envcfg.env_float("CIQSIM_X", 7.0) == 2.5
    monkeypatch.setenv("CIQSIM_X", "0")
    assert envcfg.env_float("CIQSIM_X", 7.0) == 0.0
    monkeypatch.setenv("CIQSIM_N", "3")
    assert envcfg.env_int("CIQSIM_N", 64, minimum=1) == 3


@pytest.mark.parametrize("raw", ["0", "-4", "1.5", "lots"])
def test_max_conns_below_one_or_malformed_takes_the_default(monkeypatch, raw):
    # Zero slots turned every connection away, including the CLI's own.
    monkeypatch.setenv("CIQSIM_N", raw)
    assert envcfg.env_int("CIQSIM_N", 64, minimum=1) == 64


def test_a_malformed_env_var_no_longer_breaks_import(monkeypatch):
    env = {"CIQSIM_SPAWN_WAIT_S": "abc", "CIQSIM_IDLE_EXIT_S": "30m",
           "CIQSIM_MAX_CONNS": "0", "CIQSIM_BUILD_WORKERS": "x"}
    code = ("import ciqkit.sim.client as c, ciqkit.sim.broker as b, ciqkit.sim.prebuild as p;"
            "print(c.SPAWN_WAIT_S, b.IDLE_EXIT_S, b.MAX_CONNS, p.WORKERS)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env={**os.environ, **env}, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["20.0", "1800.0", "64", "2"]


def test_build_workers_negative_still_means_zero():
    r = subprocess.run([sys.executable, "-c", "import ciqkit.sim.prebuild as p; print(p.WORKERS)"],
                       capture_output=True, text=True, timeout=60,
                       env={**os.environ, "CIQSIM_BUILD_WORKERS": "-1"})
    assert r.returncode == 0 and r.stdout.strip() == "0", r.stderr
