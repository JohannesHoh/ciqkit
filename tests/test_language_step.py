"""Settings > Language control. simulator.ini Language=N is the simulator's own
list position (eng 4, deu 7, spa 18, measured), so the menu is the safe switch."""
from ciqkit.capture import simwindows as sw
from ciqkit.sim import protocol as proto

ITEMS = ["English (eng)", "German (deu)", "Spanish (spa)", "Dutch (dut)"]


def test_match_by_code_and_name():
    assert sw.match_language_item("deu", ITEMS) == "German (deu)"
    assert sw.match_language_item("spa", ITEMS) == "Spanish (spa)"
    assert sw.match_language_item("english", ITEMS) == "English (eng)"
    assert sw.match_language_item("xx", ITEMS) is None


def test_language_step_needs_a_value():
    assert "language" in proto.STEP_KINDS
    assert proto.step_errors({"kind": "language", "value": "deu"}) == []
    assert any("language" in e for e in proto.step_errors({"kind": "language"}))


def test_language_click_passes_the_name_as_an_argument_not_script_text(monkeypatch):
    # Pasted into the script, a name with a quote ends the literal and the rest
    # runs as AppleScript (which can `do shell script`).
    from ciqkit.capture import fit_panel, screenshot_utils as su
    monkeypatch.setattr(su, "IS_MAC", True)
    seen = []

    class R:
        stdout = ""
    monkeypatch.setattr(su.subprocess, "run", lambda cmd, **k: (seen.append(cmd), R())[1])
    evil = 'German" \n do shell script "touch /tmp/x'
    fit_panel.read_language_menu(click=evil)
    (cmd,) = seen
    assert cmd[:2] == ["osascript", "-e"] and cmd[3:] == ["--", evil]
    assert evil not in cmd[2] and "do shell script" not in cmd[2]
    assert "click menu item (item 1 of argv)" in cmd[2]
    seen.clear()
    fit_panel.read_language_menu()
    assert len(seen[0]) == 3 and "click menu item" not in seen[0][2]


def test_language_and_phone_steps_do_not_click_during_a_hold(monkeypatch):
    # A nav chunk can carry several steps; a hold set mid-chunk must stop these
    # two as it stops taps and keys. Reading the menu is passive and may go on.
    import pytest
    from ciqkit import hold
    from ciqkit.capture import fit_panel, screenshot_utils as su
    from ciqkit.capture import simwindows
    monkeypatch.setattr(su, "IS_MAC", True)
    monkeypatch.setattr(su, "read_phone_connection", lambda: "Connected")

    class R:
        stdout = (f"English (eng){simwindows.FS}\u2713\n"
                  f"German (deu){simwindows.FS}\n")

    def run(cmd, **k):
        if "click menu item" in cmd[2]:
            pytest.fail("clicked during a hold")
        return R()
    monkeypatch.setattr(su.subprocess, "run", run)
    hold.set_hold(seconds=600)
    with pytest.raises(hold.SimulatorHeld):
        su.set_phone_connection(False)
    with pytest.raises(hold.SimulatorHeld):
        fit_panel.set_simulator_language("deu")
    assert fit_panel.read_language_menu() == [("English (eng)", True), ("German (deu)", False)]
