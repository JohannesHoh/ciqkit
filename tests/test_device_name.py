"""The loaded watch model, read off the simulator's device window title and
carried with each peek frame as ``device_name``: no simulator, no GUI."""

import pytest
from PIL import Image

from ciqkit.capture import screenshot_utils as su
from ciqkit.capture import simwindows as sw
from ciqkit.sim import client
from ciqkit.sim import session as session_mod

from test_broker_peek import PeekSession, _peek, start  # noqa: F401
from test_client_peek import _out, no_spawn  # noqa: F401


@pytest.mark.parametrize("title,name", [
    ("CIQ Simulator - Venu® Sq (3.3.6)", "Venu Sq"),
    ("CIQ Simulator - Approach® S62 (3.3.0)", "Approach S62"),
    ("CIQ Simulator – fenix™ 8 47mm", "fenix 8 47mm"),
    ("CIQ Simulator - Edge 1050 (5.0)", "Edge 1050"),
    ("CIQ Simulator", None),
    ("CIQ Simulator - ", None),
    ("Webpage Window", None),
    ("", None),
    (None, None),
])
def test_the_title_names_the_watch(title, name):
    assert sw.device_name_from_title(title) == name


def test_a_grab_is_tagged_with_the_windows_device():
    w = su._SimWindow(0, 0, 10, 10)
    w.title = "CIQ Simulator - Venu® Sq (3.3.6)"
    img = su.tag_device(Image.new("RGB", (2, 2)), w)
    assert img.info["ciq_device_name"] == "Venu Sq"
    assert "ciq_device_name" not in su.tag_device(Image.new("RGB", (2, 2)), None).info
    assert su.tag_device(None, w) is None


class NamedPeekSession(PeekSession):
    def peek_raw(self):
        img, reason = super().peek_raw()
        if img is not None:
            img.info["ciq_device_name"] = "Approach S62"
        return img, reason


def test_a_broker_peek_names_the_watch(start):  # noqa: F811
    b, _ = start(NamedPeekSession())
    r = _peek(b)
    assert r["ok"] and r["device_name"] == "Approach S62", r
    assert _peek(b)["device_name"] == "Approach S62"     # from the cache too


def test_a_broker_peek_without_a_title_says_none(start):  # noqa: F811
    b, _ = start()
    r = _peek(b)
    assert r["ok"] and r["device_name"] is None


def test_a_direct_peek_names_the_watch(tmp_path, monkeypatch, capsys, no_spawn):  # noqa: F811
    def fake_peek_window(hwnd=None):
        img = Image.new("RGB", (6, 4))
        img.info["ciq_device_name"] = "Venu Sq"
        return img, ""
    monkeypatch.setattr(session_mod.su, "peek_window", fake_peek_window)
    monkeypatch.setattr(session_mod.SimSession, "peek_view",
                        lambda self, img, crop="display": (Image.new("RGB", (6, 4)), "display"))
    assert client.main(["peek", "--out", str(tmp_path / "x.png")]) == 0
    assert _out(capsys)["device_name"] == "Venu Sq"
