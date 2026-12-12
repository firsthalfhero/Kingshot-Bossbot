"""Free hero recruit on the real native captures (rewards_daily_panel, recruit_free only).

Fixtures (kept outside git, see CONTRIBUTING.md section 6): the Hero Recruitment screen with a free
Advanced recruit, the chest animation (no text at all) and the Rewards result screen that carries the
orange key-cost "Recruit x1" button. Tests skip when an image is absent (a failure with
KSBOT_REQUIRE_FIXTURES=1)."""
import logging
import random
from datetime import datetime, timezone
from pathlib import Path

import cv2
import pytest

from conftest import REPO, require_fixture
from ksbot import screens
from ksbot.device import FakeDevice, TapGate
from ksbot.model import Frame
from ksbot.rewards import parsers as P
from ksbot.safety import BUTTON_ALLOWLIST, Budget
from ksbot.screens import Screen
from ksbot.tasks import rewards_daily_panel as DP
from ksbot.vision import gem_icon_in_region

FIX = REPO / "tests" / "fixtures"
T0 = datetime(2026, 12, 12, tzinfo=timezone.utc)


def load(name: str, fid: int = 1) -> Frame:
    img = cv2.imread(str(require_fixture(FIX / f"{name}_native.png")))
    assert img is not None and img.shape[:2] == (1280, 720)
    return Frame(img, fid, T0)


def test_recruit_screen_with_a_free_advanced_recruit_is_read():
    f = load("recruit_free")
    assert screens.identify(f) is Screen.RECRUIT
    info = P.parse_recruit_screen(f)
    btn = info.free_button
    assert btn is not None and btn.kind == "button" and btn.name == "Free"
    assert DP.free_button_ok(btn)
    assert info.free_left == 5  # "Daily free recruitments: 5"
    # the box is the green Advanced button, not the orange key-cost buttons (right of it / below it)
    x, y, w, h = btn.box
    assert x < 100 and 780 < y < 840 and w < 330 and x + w < 400
    assert "Free" in btn.texts and not any("times" in t.lower() for t in btn.texts)


def test_free_button_passes_the_gate_checks_and_only_the_gate_taps():
    f = load("recruit_free")
    btn = P.parse_recruit_screen(f).free_button
    assert "Free" in BUTTON_ALLOWLIST  # existing entry (User, 2026-12-09): nothing new is proposed
    dev = FakeDevice([f.image])
    dev.screenshot()
    gate = TapGate(dev, live=False, stop_file=Path("no-such-stop-file"), budget=Budget(10, 100),
                   gem_check=gem_icon_in_region, shots_dir=Path("."), rng=random.Random(1),
                   logger=logging.getLogger("t"))
    assert gate._check(btn.__class__(btn.kind, btn.name, btn.box, dev.last_frame.id, btn.texts,
                                     btn.confidence)) is None


def test_key_cost_and_multi_recruit_buttons_are_never_a_free_target():
    f = load("recruit_free")
    info = P.parse_recruit_screen(f)
    # only the one green button is offered; the Epic card's key-cost buttons and both "times" buttons are not
    assert info.free_button is not None and info.free_button.box[1] < 900
    texts = " ".join(info.free_button.texts).lower()
    assert "times" not in texts and "x2" not in texts and "x10" not in texts


def test_chest_animation_reads_as_no_known_screen_and_offers_nothing():
    f = load("recruit_chest_animation")
    assert screens.identify(f) is Screen.UNKNOWN
    assert P.parse_recruit_screen(f) is None


def test_result_screen_is_a_rewards_popup_left_by_back_and_offers_no_free_button():
    f = load("recruit_result")
    assert screens.identify(f) is Screen.REWARD_POPUP  # after_claim presses BACK on it, never taps
    assert P.parse_recruit_screen(f) is None  # the orange key-cost "Recruit x1" is not a Free target


def test_a_recruit_button_without_the_word_free_is_refused():
    assert not DP.free_button_ok(None)
    from ksbot.model import Target
    box = (47, 814, 288, 70)
    for texts in (("Recruitx1",), ("Recruit x1", "x1"), ("Recruit 2 times", "x2"), ("Free", "x1")):
        assert not DP.free_button_ok(Target("button", "Free", box, 1, texts))
