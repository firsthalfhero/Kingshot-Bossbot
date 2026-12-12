"""The compass tap on the world map checks for gems inside the button only (User, 2026-12-12).

A neighbouring player's decorated city sits behind the grey compass and trips the 12 px margin check.
The exception is one named pair (INSIDE_BOX_GEM_ON_SCREEN); every other target, screen or button keeps
the full margin check, and any doubt falls back to it."""
import logging
import random
from datetime import datetime, timezone

import cv2
import numpy as np
import pytest

from conftest import require_fixture
from ksbot import screens
from ksbot.device import INSIDE_BOX_GEM_ON_SCREEN, FakeDevice, TapGate
from ksbot.model import Frame, Target
from ksbot.rewards import parsers as P
from ksbot.rewards import private
from ksbot.safety import Budget
from ksbot.screens import Screen
from ksbot.vision import gem_blue_pixels, gem_icon_in_region, gem_icon_inside_box

BOX = (632, 930, 54, 58)
INSIDE = (650, 950, 666, 966)    # 17x17 patch fully inside BOX
OUTSIDE = (640, 918, 670, 929)   # strip above BOX, inside the 12 px margin, not touching the box
GEM_BGR = cv2.cvtColor(np.uint8([[[108, 220, 230]]]), cv2.COLOR_HSV2BGR)[0, 0].tolist()
T0 = datetime(2026, 12, 12, tzinfo=timezone.utc)


def _paint(img, rect):
    x1, y1, x2, y2 = rect
    cv2.rectangle(img, (x1, y1), (x2, y2), GEM_BGR, -1)
    return img


def _plain():
    return np.full((1280, 720, 3), 128, np.uint8)


def _gate(tmp_path, img, *, tight=gem_icon_inside_box):
    dev = FakeDevice([img])
    dev.screenshot()  # the gate only taps targets found in the current frame
    gate = TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=gem_icon_in_region, tight_gem_check=tight, shots_dir=tmp_path / "shots",
                   rng=random.Random(1), logger=logging.getLogger("test"))
    return dev, gate


def _tap(tmp_path, img, *, name="intel_compass", kind="nav", texts=(), tight=gem_icon_inside_box):
    dev, gate = _gate(tmp_path, img, tight=tight)
    target = Target(kind, name, BOX, dev.last_frame.id, texts, 0.99)
    return gate.tap(target, reason="test")


def _world(monkeypatch, screen=Screen.WORLD_MAP):
    monkeypatch.setattr(screens, "identify", lambda frame: screen)


def test_allow_set_is_exactly_the_world_map_compass():
    assert INSIDE_BOX_GEM_ON_SCREEN == {("intel_compass", Screen.WORLD_MAP.value)}


def test_synthetic_frame_geometry():
    img = _paint(_plain(), OUTSIDE)
    assert gem_icon_in_region(img, BOX) is True
    assert gem_icon_inside_box(img, BOX) is False
    assert gem_blue_pixels(img, BOX, margin=0) == 0


def test_gem_inside_the_box_is_refused(tmp_path, monkeypatch):
    _world(monkeypatch)
    out = _tap(tmp_path, _paint(_plain(), INSIDE))
    assert out.refused == "gem icon/price near target"


def test_gem_beside_the_box_is_allowed_for_the_world_compass_only(tmp_path, monkeypatch):
    _world(monkeypatch)
    img = _paint(_plain(), OUTSIDE)
    assert _tap(tmp_path, img).refused is None
    for other in ("quest_scroll", "back_arrow"):
        assert _tap(tmp_path, img, name=other).refused == "gem icon/price near target"


def test_not_on_the_home_bubble_route(tmp_path, monkeypatch):
    _world(monkeypatch, Screen.HOME)
    out = _tap(tmp_path, _paint(_plain(), OUTSIDE))
    assert out.refused == "gem icon/price near target"


def test_not_on_other_screens(tmp_path, monkeypatch):
    _world(monkeypatch, Screen.UNKNOWN)
    out = _tap(tmp_path, _paint(_plain(), OUTSIDE))
    assert out.refused == "gem icon/price near target"


def test_not_for_a_button_of_the_same_name(tmp_path, monkeypatch):
    _world(monkeypatch)
    out = _tap(tmp_path, _paint(_plain(), OUTSIDE), kind="button")
    assert out.refused is not None and "not allowlisted" in out.refused


def test_falls_back_to_full_check_when_identify_raises(tmp_path, monkeypatch):
    def boom(frame):
        raise RuntimeError("ocr down")
    monkeypatch.setattr(screens, "identify", boom)
    out = _tap(tmp_path, _paint(_plain(), OUTSIDE))
    assert out.refused == "gem icon/price near target"


def test_falls_back_to_full_check_without_a_tight_check(tmp_path, monkeypatch):
    _world(monkeypatch)
    out = _tap(tmp_path, _paint(_plain(), OUTSIDE), tight=None)
    assert out.refused == "gem icon/price near target"


@pytest.mark.parametrize("texts", [("Buy",), ("100",), ("Speedup",)])
def test_deny_text_still_refuses_on_the_world_map(tmp_path, monkeypatch, texts):
    _world(monkeypatch)
    out = _tap(tmp_path, _plain(), texts=texts)
    assert out.refused is not None and out.refused != "stale frame"


def test_identify_is_not_called_for_other_targets(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(screens, "identify", lambda f: calls.append(1) or Screen.WORLD_MAP)
    _tap(tmp_path, _plain(), name="back_arrow")
    assert calls == []


# ---- the real refused frame (private fixture, never committed) ----

def _real():
    path = require_fixture(private.fixture_path("world_map_compass_balloons_native"))
    img = cv2.imread(str(path))
    assert img is not None and img.shape[:2] == (1280, 720)
    return img


def _real_target(img):
    if private.template("intel_compass_world") is None:
        pytest.skip("private template intel_compass_world not available")
    return P.find_intel_compass(Frame(img, 1, T0))  # frame id 1 = FakeDevice's first screenshot


def test_real_frame_compass_is_found_and_tapped(tmp_path):
    img = _real()
    target = _real_target(img)
    assert target is not None and target.name == "intel_compass"
    assert gem_icon_in_region(img, target.box) is True      # the old refusal
    assert gem_icon_inside_box(img, target.box) is False
    dev, gate = _gate(tmp_path, img)
    assert gate.tap(target, reason="test").refused is None


def test_real_frame_gem_inside_or_beside_the_box(tmp_path):
    img = _real()
    target = _real_target(img)
    assert target is not None
    x, y, w, h = target.box
    inside = _paint(img.copy(), (x + 10, y + 10, x + 26, y + 26))
    dev, gate = _gate(tmp_path, inside)
    assert gate.tap(target, reason="t").refused == "gem icon/price near target"
    beside = _paint(img.copy(), (x + 10, y - 11, x + 40, y - 1))
    assert gem_icon_inside_box(beside, target.box) is False
    dev, gate = _gate(tmp_path, beside)
    assert gate.tap(target, reason="t").refused is None
