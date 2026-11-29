"""A window-id grab's transparent rounded corners must not read as black."""
import numpy as np
from PIL import Image

from ciqkit.capture.screenshot_utils import _flatten_window_alpha


def _window(chrome=236):
    a = np.full((200, 120, 4), (chrome, chrome, chrome, 255), np.uint8)
    a[30:170, 10:110, :3] = 20            # the device art
    for ys in (slice(0, 8), slice(-8, None)):
        for xs in (slice(0, 8), slice(-8, None)):
            a[ys, xs] = (0, 0, 0, 0)      # rounded corners: transparent
    return Image.fromarray(a, "RGBA")


def test_transparent_corners_take_the_windows_edge_colour():
    out = np.array(_flatten_window_alpha(_window()))
    assert out.shape[2] == 3
    assert (out[:8, :8] == 236).all() and (out[-8:, -8:] == 236).all()
    assert (out[100, 60] == 20).all()     # opaque content untouched


def test_a_dark_window_stays_dark():
    out = np.array(_flatten_window_alpha(_window(chrome=30)))
    assert (out[:8, :8] == 30).all()


def test_an_rgb_grab_passes_through():
    img = Image.new("RGB", (4, 4), (1, 2, 3))
    assert np.array_equal(np.array(_flatten_window_alpha(img)), np.array(img))



def test_a_process_without_screen_recording_is_told_so(monkeypatch):
    import pytest
    from ciqkit.capture import screenshot_utils as su
    monkeypatch.setattr(su, "_screen_recording_allowed", lambda: False)
    with pytest.raises(su.ScreenRecordingDenied, match="ciqkit broker"):
        su._require_screen_recording()
    for ok in (True, None):          # granted, or no API to ask: carry on
        monkeypatch.setattr(su, "_screen_recording_allowed", lambda ok=ok: ok)
        su._require_screen_recording()
