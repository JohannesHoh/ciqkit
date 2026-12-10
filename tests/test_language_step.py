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
