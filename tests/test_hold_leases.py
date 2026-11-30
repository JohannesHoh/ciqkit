"""The user hold at the lease and gesture layers (no GUI, no simulator)."""
import threading
import time

import pytest

from ciqkit import hold, lease_cli, leases
from ciqkit.capture import screenshot_utils as su


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(leases.ENV_KEY, raising=False)
    monkeypatch.setattr(leases, "_POLL", 0.02)
    hold.clear()
    yield
    hold.clear()


def test_held_sim_lease_fails_fast_as_lease_timeout():
    hold.set_hold(seconds=600, reason="email")
    t0 = time.time()
    with pytest.raises(leases.LeaseTimeout) as ei:
        with leases.lease("sim", timeout=30):
            pytest.fail("must not enter")
    assert time.time() - t0 < 5
    assert isinstance(ei.value, leases.LeaseHeld)
    assert isinstance(ei.value, hold.SimulatorHeld)
    assert "paused by the user" in str(ei.value)


def test_wait_held_proceeds_when_hold_lifts():
    hold.set_hold(seconds=600)
    threading.Timer(0.2, hold.clear).start()
    with leases.lease("sim", timeout=10, wait_held=True, log=lambda m: None):
        pass


def test_wait_held_times_out_as_held():
    hold.set_hold(seconds=600)
    with pytest.raises(leases.LeaseHeld):
        with leases.lease("sim", timeout=0.1, wait_held=True, log=lambda m: None):
            pass


def test_other_leases_unaffected():
    hold.set_hold(seconds=600)
    with leases.lease("build:hold-test", timeout=5):
        pass


def test_lease_cli_exits_75_when_held(capsys):
    hold.set_hold(seconds=600)
    rc = lease_cli.main(["sim", "--timeout", "5", "--", "true"])
    assert rc == 75
    assert "paused by the user" in capsys.readouterr().err


def test_lease_status_shows_hold(capsys):
    hold.set_hold(seconds=600)
    assert lease_cli.main(["status"]) == 0
    assert "HOLD:" in capsys.readouterr().out


@pytest.mark.parametrize("call", [
    lambda: su.focus_window(object()),
    lambda: su.restore_window(object()),
    lambda: su._prepare_input(object()),
    lambda: su.phys_key(object(), "up"),
    lambda: su.pm_click_frac(object(), 0.5, 0.5),
    lambda: su.pm_swipe_frac(object(), "up"),
    lambda: su.pm_press_point(object(), 1, 1),
])
def test_gesture_choke_points_raise_when_held(call, monkeypatch):
    # Anything that got past the check would hit real platform calls.
    monkeypatch.setattr(su, "IS_MAC", True)
    monkeypatch.setattr(su, "IS_WIN", False)
    monkeypatch.setattr(su, "_osascript_best_effort",
                        lambda *a, **k: pytest.fail("reached the GUI"))
    hold.set_hold(seconds=600)
    with pytest.raises(hold.SimulatorHeld):
        call()
