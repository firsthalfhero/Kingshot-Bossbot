"""Reward screens (goal 3, Stage 1): parsers on the native captures, nav-only finders through the
real TapGate, ensure_home on the new screens, config, and the look-first survey on a scripted
fake device. Nothing here taps a claim; the Daily tab and the quest window have no native capture,
so those parsers are exercised on synthetic OCR tokens only."""
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
import pytest

from ksbot import navigation, screens
from ksbot import regions as R
from ksbot import rewards
from ksbot.rewards import private
from ksbot.config import ConfigError, config_from_dict
from ksbot.device import FakeDevice, TapGate
from ksbot.model import Frame, Target
from ksbot.rewards import parsers as P
from ksbot.safety import NAV_TARGETS, Budget, BUTTON_ALLOWLIST, deny_reason
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.tasks import build_tasks, reward_survey as RS
from ksbot.tasks.base import Context
from ksbot.vision import OcrToken, gem_icon_in_region

FIX = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone(timedelta(hours=10)))
CLAIM_NAMES = {"intel_claim_all", "claim", "Claim", "Claim All", "Free", "storehouse_bubble"}


def native(name, fid=1) -> Frame:
    """A committed native fixture, or a PRIVATE one (never committed: ksbot/rewards/private.py;
    the test skips when this machine does not have it)."""
    path = FIX / f"{name}.png"
    if not path.exists():
        path = private.fixture_path(name)
    if not path.exists():
        pytest.skip(f"private fixture {name}.png not available (see ksbot/rewards/private.py)")
    img = cv2.imread(str(path))
    assert img is not None, name
    return Frame(img, fid, T0)


def needs_templates(*names):
    return pytest.mark.skipif(
        not all(private.template_path(n).exists() for n in names),
        reason="private templates not cut here (run tools/cut_templates.py; see ksbot/rewards/private.py)")


def real_gate(tmp_path, image, *, live=True):
    dev = FakeDevice([image])
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=gem_icon_in_region, shots_dir=tmp_path / "shots", rng=random.Random(1),
                   logger=logging.getLogger("test"))
    return dev, gate


def make_ctx(tmp_path, frames, *, live=True, config=None, advance=True):
    dev = FakeDevice(frames, advance_on_tap=advance)
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=lambda img, box: False, shots_dir=tmp_path / "gate", rng=random.Random(1))
    cfg = config or config_from_dict({}, root=tmp_path)
    ctx = Context(device=dev, gate=gate, config=cfg, state=State(), log=logging.getLogger("test"),
                  live=live, now=lambda: T0, sleep=lambda s: None, rng=random.Random(2))
    return ctx, dev, gate


def inside(point, box):
    x, y, w, h = box
    return x <= point[0] <= x + w and y <= point[1] <= y + h


# ------------------------------------------------------------------ identification


@pytest.mark.parametrize("name,expected", [
    ("intel_mission_claim_all_locked_native", Screen.INTEL_MISSION),
    ("rewards_popup_native", Screen.REWARD_POPUP),
    ("city_watchtower_compass_native", Screen.HOME),
    ("home", Screen.HOME),
    ("home_panel_open", Screen.HOME_PANEL_OPEN),
    ("world_map", Screen.WORLD_MAP),
])
def test_identify_new_and_neighbouring_screens(name, expected):
    assert screens.identify(native(name)) is expected


def fake_tokens(monkeypatch, tokens):
    def fake(image, region=None):
        if region is None:
            return list(tokens)
        x, y, w, h = region
        return [t for t in tokens if x <= t.center[0] < x + w and y <= t.center[1] < y + h]
    monkeypatch.setattr(screens, "ocr", fake)
    monkeypatch.setattr(P, "ocr", fake)


def tok(text, x, y, w=120, h=30):
    return OcrToken(text, (x, y, w, h), 0.95)


QUEST_DAILY = [
    tok("Daily", 300, 300), tok("Refreshes In: 16:17:35", 40, 380, 300),
    tok("40", 160, 450, 40), tok("120", 300, 450, 50), tok("215", 450, 450, 50), tok("325", 600, 450, 50),
    tok("260", 60, 560, 50), tok("80", 220, 560, 40), tok("160", 360, 560, 50), tok("270", 520, 560, 50),
    tok("Make 5 Alliance Contribution(s) (0 / 5)", 60, 660, 520), tok("Go", 600, 700, 60),
    tok("Recruit 1 Hero(es) (0 / 1)", 60, 800, 400), tok("Go", 600, 840, 60),
    tok("Growth", 160, 1000, 100), tok("Daily", 420, 1000, 100),
]


def blank_frame(fid=1):
    return Frame(np.zeros((1280, 720, 3), np.uint8), fid, T0)


def test_quest_window_identified_and_parsed_from_text_anchors(monkeypatch):
    fake_tokens(monkeypatch, QUEST_DAILY)
    f = blank_frame()
    assert screens.identify(f) is Screen.QUEST_WINDOW
    win = P.parse_quest_window(f)
    assert win.tab == "daily" and win.refreshes_in == timedelta(hours=16, minutes=17, seconds=35)
    assert win.activity_points == 260
    assert win.chests == (40, 80, 120, 160, 215, 270, 325)
    assert [(m.progress, m.button) for m in win.missions] == [((0, 5), "Go"), ((0, 1), "Go")]
    assert win.growth_tab.name == "quest_tab_growth" and win.daily_tab.name == "quest_tab_daily"
    assert win.growth_tab.box[1] > 560  # the lower tab, not a title


def test_quest_window_needs_both_tabs_and_a_mission_anchor(monkeypatch):
    fake_tokens(monkeypatch, [t for t in QUEST_DAILY if t.text != "Growth"])
    assert screens.identify(blank_frame()) is not Screen.QUEST_WINDOW
    assert P.parse_quest_window(blank_frame()) is None
    fake_tokens(monkeypatch, [t for t in QUEST_DAILY if "Refreshes" not in t.text])
    assert screens.identify(blank_frame()) is not Screen.QUEST_WINDOW


def test_hud_growth_and_panel_daily_do_not_make_a_quest_window():
    # the world map shows a "Growth" event icon, the open side panel a "Daily" tab
    assert screens.identify(native("world_map")) is Screen.WORLD_MAP
    assert screens.identify(native("home_panel_open")) is Screen.HOME_PANEL_OPEN


PANEL_DAILY = [
    tok("Town", 46, 254, 70, 30), tok("Wilderness", 165, 254, 121, 29), tok("Daily", 338, 251, 62, 37),
    tok("My Rewards", 53, 320, 160), tok("Online Rewards", 140, 358, 190), tok("Completed", 180, 390, 130),
    tok("Gourmet Feast", 140, 438, 190), tok("04:19:17", 190, 470, 90),
    tok("Conquer", 53, 512, 120), tok("Rebel Conquest Idle Income", 100, 552, 280),
    tok("06:11:22", 190, 584, 90),
    tok("Recruit Heroes", 53, 632, 190),
    tok("Advanced", 190, 668, 100), tok("Free", 210, 700, 60),
    tok("Epic", 210, 745, 60), tok("11:22:33", 190, 777, 90),
]


def panel_frame():
    img = np.zeros((1280, 720, 3), np.uint8)
    arrow = cv2.imread(str(Path(rewards.__file__).parent.parent / "templates" / "queue_arrow.png"))
    for cy in (699, 776):  # row centres of Advanced and Epic
        img[cy - 25:cy + 25, 382:428] = arrow
    return Frame(img, 1, T0)


def test_panel_daily_rows_free_completed_and_other(monkeypatch):
    fake_tokens(monkeypatch, PANEL_DAILY)
    f = panel_frame()
    assert screens.identify(f) is Screen.HOME_PANEL_OPEN
    daily = P.parse_panel_daily(f)
    assert daily.online is not None and daily.online.kind == "completed"
    assert [(r.label, r.kind) for r in daily.recruit] == [("Advanced", "free"), ("Epic", "timer")]
    assert daily.recruit[1].remaining == timedelta(hours=11, minutes=22, seconds=33)
    assert all(r.arrow is not None and r.arrow.name == "daily_recruit_arrow" for r in daily.recruit)
    assert any(r.kind == "timer" for r in daily.other_rewards)


def test_panel_daily_none_on_the_town_tab():
    assert P.parse_panel_daily(native("home_panel_open")) is None
    assert P.parse_panel_daily(native("home")) is None


# ------------------------------------------------------------ native-capture parsers
# Real captures: the My Rewards panel (tests/fixtures), the city, the world map and the Intel screens.


def test_my_rewards_panel_capture_online_and_gourmet_both_get_a_tick_target():
    f = native("panel_daily_my_rewards_native")
    daily = P.parse_panel_daily(f)
    rows = {re.sub(r"[^a-z]", "", r.label.lower()): r for r in daily.my_rewards}
    assert set(rows) == {"onlinerewards", "gourmetfeast"}
    # "Completed" (Online Rewards) and "Complete" (Gourmet Feast): both words read as claimable
    assert rows["onlinerewards"].texts[1:] == ("Completed",) and rows["gourmetfeast"].texts[1:] == ("Complete",)
    for r in rows.values():
        assert r.kind == "completed" and r.tick and r.claim is not None
        assert (r.claim.kind, r.claim.name) == ("nav", "my_rewards_claim")
        x, y, w, h = r.claim.box
        assert 382 <= x <= 430 and w == 46
        label_y = [t for t in ocr_tokens(f) if t.text == r.label][0].center[1]
        assert y <= label_y + 20 <= y + h + 20  # the tick sits on the row's own line pair
    assert rows["onlinerewards"].claim.box[1] < rows["gourmetfeast"].claim.box[1]
    assert [r.label for r in daily.recruit] == ["Advanced", "Epic"]
    assert all(r.claim is None and r.tick is False for r in daily.recruit)  # recruit rows: never a tick
    assert P.parse_panel_daily(f).online is rows["onlinerewards"] or P.parse_panel_daily(f).online.claim


def ocr_tokens(frame):
    from ksbot.vision import ocr
    return ocr(frame.image)


def test_my_rewards_tick_targets_pass_the_real_gate_on_the_capture(tmp_path):
    f = native("panel_daily_my_rewards_native")
    dev, gate = real_gate(tmp_path, f.image, live=False)
    daily = P.parse_panel_daily(dev.screenshot())
    for r in daily.my_rewards:
        assert gate.tap(r.claim, reason="test").refused is None


def test_world_button_found_on_the_city_capture_and_nowhere_else(tmp_path):
    f = native("home")
    t = screens.find_world_button(f)
    assert t is not None and (t.kind, t.name) == ("nav", "world_button")
    x, y, w, h = t.box
    assert x > 540 and y > 1180 and x + w <= 720 and y + h <= 1280  # bottom right
    dev, gate = real_gate(tmp_path, f.image, live=False)
    assert gate.tap(screens.find_world_button(dev.screenshot()), reason="test").refused is None
    # never with the panel open, never on the world map (the slot reads "Town" there), never off the city
    for name in ("home_panel_open", "world_map", "alliance", "panel_daily_my_rewards_native"):
        assert screens.find_world_button(native(name)) is None, name
    for name in ("intel_mission_claim_all_native", "intel_rewards_popup_native"):
        assert screens.find_world_button(native(name)) is None, name


def test_world_button_needs_the_slot_token_and_the_map_icon():
    f = native("home")
    img = f.image.copy()
    img[1175:1237, 600:715] = (60, 60, 60)  # the map icon gone: refuse
    assert screens.find_world_button(Frame(img, 2, T0)) is None
    img = f.image.copy()
    img[1235:1280, 590:720] = (120, 120, 120)  # the label gone: refuse
    assert screens.find_world_button(Frame(img, 3, T0)) is None


def test_intel_compass_found_on_the_real_world_map_capture():
    f = native("world_map")
    if private.template("intel_compass_world") is None:
        pytest.skip("private template intel_compass_world not cut here")
    t = P.find_intel_compass(f)
    assert t is not None and t.name == "intel_compass"
    x, y, w, h = t.box
    rx, ry, rw, rh = R.INTEL_COMPASS_WORLD_SEARCH
    assert rx <= x and x + w <= rx + rw and ry <= y and y + h <= ry + rh
    assert P.find_intel_compass(native("home")) is None or private.template("intel_compass_bubble") is not None


def test_claim_all_armed_on_the_real_capture_with_margin():
    f = native("intel_mission_claim_all_native")
    info = P.parse_intel_mission(f)
    assert info.locked is False and info.claim_all.texts == ("Claim All",)
    x, y, w, h = info.claim_all.box
    hsv = cv2.cvtColor(f.image[y:y + h, x:x + w], cv2.COLOR_BGR2HSV)
    assert hsv[..., 2].mean() > P._DIM_MEAN_V + 25  # measured 160 against the threshold 130
    assert hsv[..., 1].mean() > P._DIM_MEAN_S + 50  # measured 171 against the threshold 100


@pytest.mark.parametrize("dim", ["grey", "dark"])
def test_claim_all_reads_locked_for_a_greyed_or_darkened_button(dim):
    f = native("intel_mission_claim_all_native")
    x, y, w, h = P.parse_intel_mission(f).claim_all.box
    img = f.image.copy()
    sub = img[y:y + h, x:x + w]
    if dim == "grey":  # same brightness class, colour drained: only the saturation check catches it
        img[y:y + h, x:x + w] = cv2.cvtColor(cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
    else:
        img[y:y + h, x:x + w] = (sub * 0.5).astype(np.uint8)
    assert P.parse_intel_mission(Frame(img, 2, T0)).locked is True


def test_rewards_popup_capture_is_identified_and_dismissed_with_back_only():
    assert screens.identify(native("intel_rewards_popup_native")) is Screen.REWARD_POPUP


def test_intel_mission_locked_claim_all():
    f = native("intel_mission_claim_all_locked_native")
    info = P.parse_intel_mission(f)
    assert info.locked is True
    assert info.refreshes_in == timedelta(hours=5, minutes=39, seconds=44)
    assert info.claim_all is not None and info.claim_all.texts == ("Claim All",)
    assert info.back_arrow is not None and info.back_arrow.name == "back_arrow"


def test_intel_claim_all_is_allowlisted_but_the_gate_still_checks_it(tmp_path):
    f = native("intel_mission_claim_all_locked_native")
    claim = P.parse_intel_mission(f).claim_all
    # Stage 2 names it as the "Claim All" button; the User approved it 2026-12-09 (rewards_intel only).
    # Whether to tap is the collector's decision (the locked colour check), not the gate's.
    assert (claim.kind, claim.name) == ("button", "Claim All")
    assert claim.name in BUTTON_ALLOWLIST
    dev, gate = real_gate(tmp_path, f.image, live=False)
    frame = dev.screenshot()
    out = gate.tap(Target(claim.kind, claim.name, claim.box, frame.id, claim.texts), reason="test")
    assert not (out.refused and "not allowlisted" in out.refused) and dev.taps == []


def test_parse_intel_none_elsewhere():
    for name in ("home", "world_map", "rewards_popup_native"):
        assert P.parse_intel_mission(native(name)) is None


def test_panel_daily_tab_found_on_the_open_panel_only(tmp_path):
    f = native("home_panel_open")
    t = P.find_panel_daily_tab(f)
    assert t.name == "panel_daily_tab" and "Daily" in t.texts and t.box[1] < 300
    assert P.find_panel_daily_tab(native("home")) is None
    dev, gate = real_gate(tmp_path, f.image)
    t = P.find_panel_daily_tab(dev.screenshot())
    assert gate.tap(t, reason="test").refused is None and len(dev.taps) == 1


@needs_templates("quest_scroll_city", "quest_scroll_world")
@pytest.mark.parametrize("name", ["home", "world_map", "home_panel_closed"])
def test_quest_scroll_found_on_city_and_world_map(name, tmp_path):
    f = native(name)
    t = P.find_quest_scroll(f)
    assert t is not None and t.name == "quest_scroll" and t.box[0] < 40 and t.box[1] > 1000
    dev, gate = real_gate(tmp_path, f.image)
    out = gate.tap(P.find_quest_scroll(dev.screenshot()), reason="test")
    assert out.refused is None


@needs_templates("quest_scroll_city", "quest_scroll_world")
@pytest.mark.parametrize("name", ["intel_mission_claim_all_locked_native", "rewards_popup_native",
                                  "home_panel_open", "alliance"])
def test_quest_scroll_not_offered_on_other_screens(name):
    assert P.find_quest_scroll(native(name)) is None


@needs_templates("intel_compass_world", "intel_compass_bubble")
def test_intel_compass_on_world_map_and_watchtower_bubble(tmp_path):
    for name, x_min in (("world_map", 600), ("city_watchtower_compass_native", 300)):
        f = native(name)
        t = P.find_intel_compass(f)
        assert t is not None and t.name == "intel_compass" and t.box[0] >= x_min - 300
        dev, gate = real_gate(tmp_path / name, f.image)
        assert gate.tap(P.find_intel_compass(dev.screenshot()), reason="test").refused is None
    assert P.find_intel_compass(native("home")) is None
    assert P.find_intel_compass(native("intel_mission_claim_all_locked_native")) is None


@needs_templates("intel_compass_world", "intel_compass_bubble")
def test_city_bubbles():
    assert P.city_bubbles(native("city_watchtower_compass_native")).intel is not None
    assert P.city_bubbles(native("home")).intel is None
    assert P.city_bubbles(native("world_map")).intel is None
    # tapping the storehouse bubble would be the claim: no detector (and no target) until Stage 2
    assert P.city_bubbles(native("city_watchtower_compass_native")).storehouse is None


@needs_templates("quest_scroll_city", "intel_compass_world")
def test_finders_return_none_without_their_private_template(monkeypatch, tmp_path):
    monkeypatch.setenv("KSBOT_PRIVATE_FIXTURES", str(tmp_path))
    monkeypatch.setattr(private, "_cache", {})
    assert P.find_quest_scroll(native("home")) is None
    assert P.find_intel_compass(native("world_map")) is None


@pytest.mark.parametrize("name", ["intel_mission_claim_all_locked_native", "rewards_popup_native",
                                  "city_watchtower_compass_native"])
def test_private_captures_have_no_tutorial_hand_and_no_dismiss_target(name):
    from ksbot.vision import find_tutorial_hand
    f = native(name)
    if "city" not in name:  # the city view's gold gear tower reads as a hand (known); popups never do
        assert find_tutorial_hand(f.image, screens.HAND_POPUP_AREA) is None
    assert screens.parse_dismiss_hand(f) is None  # never offered on a city view or these screens


def test_new_nav_targets_pass_the_deny_rules_and_are_not_gem_exempt():
    from ksbot.device import GEM_EXEMPT_NAV_TARGETS, TIGHT_GEM_NAV_TARGETS
    new = {"panel_daily_tab", "quest_scroll", "quest_tab_growth", "quest_tab_daily",
           "intel_compass", "daily_recruit_arrow", "world_button"}
    assert new <= NAV_TARGETS
    # User-approved 2026-12-11: the World button (rewards_intel only) and the My Rewards tick
    assert {"world_button", "my_rewards_claim"} <= NAV_TARGETS and "online_reward_claim" not in NAV_TARGETS
    assert hasattr(screens, "find_world_button")
    assert not new & (GEM_EXEMPT_NAV_TARGETS | TIGHT_GEM_NAV_TARGETS)
    assert not new & CLAIM_NAMES
    for n in new:
        assert deny_reason(Target("nav", n, (0, 0, 20, 20), 1)) is None


# --------------------------------------------------------------------- ensure_home


def test_ensure_home_leaves_intel_with_the_back_arrow_never_claim_all(tmp_path):
    ctx, dev, _ = make_ctx(tmp_path, [native("intel_mission_claim_all_locked_native").image,
                                      native("world_map").image, native("home").image])
    navigation.ensure_home(ctx)
    assert len(dev.taps) == 2 and dev.backs == 0
    arrow = P.parse_intel_mission(native("intel_mission_claim_all_locked_native")).back_arrow
    claim = P.parse_intel_mission(native("intel_mission_claim_all_locked_native")).claim_all
    assert inside(dev.taps[0], arrow.box) and not inside(dev.taps[0], claim.box)


def test_ensure_home_leaves_rewards_popup_with_bounded_back(tmp_path):
    ctx, dev, _ = make_ctx(tmp_path, [native("rewards_popup_native").image], advance=False)
    with pytest.raises(navigation.GaveUp):
        navigation.ensure_home(ctx)
    assert dev.taps == [] and dev.backs == navigation.MAX_UNKNOWN_BACKS


def test_ensure_home_leaves_rewards_popup_then_home(tmp_path):
    ctx, dev, _ = make_ctx(tmp_path, [native("rewards_popup_native").image, native("home").image])
    navigation.ensure_home(ctx)
    assert dev.taps == [] and dev.backs == 1


def test_ensure_home_leaves_quest_window_by_close_x_or_back(tmp_path, monkeypatch):
    fake_tokens(monkeypatch, QUEST_DAILY)
    ctx, dev, _ = make_ctx(tmp_path, [blank_frame().image], advance=False)
    with pytest.raises(navigation.GaveUp):  # no X found on a blank frame: BACK, bounded
        navigation.ensure_home(ctx)
    assert dev.taps == [] and dev.backs == navigation.MAX_UNKNOWN_BACKS


# ------------------------------------------------------------------------- config


def test_reward_config_defaults_are_off():
    c = config_from_dict({})
    t = c.tasks
    assert t.reward_survey.enabled is False and t.reward_survey.interval_hours == 24
    assert t.reward_survey.visit_recruit is False
    for name in ("rewards_daily_panel", "rewards_quests", "rewards_intel", "rewards_storehouse"):
        assert getattr(t, name).enabled is False


def test_reward_config_rejects_unknown_keys_and_bad_values():
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"reward_survey": {"enabeld": True}}})
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"rewards_intel": {"bogus": 1}}})
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"rewards_unknown": {"enabled": False}}})
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"reward_survey": {"interval_hours": 0}}})


def test_live_config_yml_reward_switches():
    from ksbot.config import load_config
    t = load_config(Path(__file__).parent.parent / "config.yml").tasks
    assert t.reward_survey.enabled  # on 2026-12-10 for a watched first run (the User approved)
    assert t.reward_survey.visit_recruit is False and t.rewards_daily_panel.recruit_free is False
    assert all(getattr(t, n).enabled for n in  # on 2026-12-11 (the User approved)
               ("rewards_daily_panel", "rewards_quests", "rewards_intel"))
    assert t.rewards_storehouse.enabled is False  # off again 2026-12-11: the My Rewards list covers it


def test_survey_is_registered_only_when_enabled():
    assert not any(isinstance(t, RS.RewardSurveyTask) for t in build_tasks(config_from_dict({})))
    on = config_from_dict({"tasks": {"reward_survey": {"enabled": True}}})
    assert any(isinstance(t, RS.RewardSurveyTask) for t in build_tasks(on))


def test_state_round_trips_the_survey_time():
    s = State()
    s.reward_survey_last = T0
    assert State.from_dict(s.to_dict()).reward_survey_last == T0


# ------------------------------------------------------------------------ survey
HOME, P_TOWN, P_DAILY, P_TOWN2, Q_DAILY, Q_GROWTH, WORLD, INTEL, RECRUIT = 10, 20, 21, 22, 30, 31, 40, 50, 60
SCREEN_OF = {HOME: Screen.HOME, P_TOWN: Screen.HOME_PANEL_OPEN, P_DAILY: Screen.HOME_PANEL_OPEN,
             P_TOWN2: Screen.HOME_PANEL_OPEN, Q_DAILY: Screen.QUEST_WINDOW,
             Q_GROWTH: Screen.QUEST_WINDOW, WORLD: Screen.WORLD_MAP, INTEL: Screen.INTEL_MISSION,
             RECRUIT: Screen.UNKNOWN}


def marked(mark):
    img = np.zeros((1280, 720, 3), np.uint8)
    img[0, 0, 0] = mark
    return img


def mk(frame):
    return int(frame.image[0, 0, 0])


def nav_t(frame, name):
    return Target("nav", name, (100, 100, 60, 60), frame.id)


def finder(name, *marks):
    return lambda f: nav_t(f, name) if mk(f) in marks else None


def install_world(monkeypatch, *, scroll=True):
    monkeypatch.setattr(screens, "identify", lambda f: SCREEN_OF[mk(f)])
    monkeypatch.setattr(RS, "ocr", lambda image: [])
    monkeypatch.setattr(screens, "find_panel_open_tab", finder("panel_open_tab", HOME))
    monkeypatch.setattr(screens, "find_panel_close_tab", finder("panel_close_tab", P_TOWN, P_DAILY, P_TOWN2))
    monkeypatch.setattr(screens, "find_town_tab", finder("panel_town_tab", P_DAILY))
    monkeypatch.setattr(screens, "find_back_arrow", finder("back_arrow", INTEL))
    monkeypatch.setattr(screens, "find_dialog_close_x", finder("dialog_close_x", Q_DAILY, Q_GROWTH))
    monkeypatch.setattr(screens, "find_world_town_button", finder("world_town_button", WORLD))
    monkeypatch.setattr(P, "find_panel_daily_tab", finder("panel_daily_tab", P_TOWN))
    monkeypatch.setattr(P, "find_quest_scroll", finder("quest_scroll", HOME) if scroll else lambda f: None)
    monkeypatch.setattr(P, "find_intel_compass", finder("intel_compass", HOME))
    monkeypatch.setattr(P, "find_quest_tab", lambda f, tab: nav_t(f, f"quest_tab_{tab}")
                        if SCREEN_OF[mk(f)] is Screen.QUEST_WINDOW else None)
    monkeypatch.setattr(P, "city_bubbles", lambda f: P.CityBubbles(None))
    monkeypatch.setattr(P, "parse_panel_daily", lambda f: P.PanelDaily(None, (), (
        P.DailyRow("Advanced", "free", ("Advanced", "Free"), None, False, nav_t(f, "daily_recruit_arrow")),
        P.DailyRow("Epic", "free", ("Epic", "Free"), None, False, nav_t(f, "daily_recruit_arrow"))))
        if mk(f) == P_DAILY else None)
    monkeypatch.setattr(P, "parse_quest_window", lambda f: P.QuestWindow(
        "daily" if mk(f) == Q_DAILY else "growth", None, None, (), (), None, None, None)
        if SCREEN_OF[mk(f)] is Screen.QUEST_WINDOW else None)
    monkeypatch.setattr(P, "parse_intel_mission", lambda f: P.IntelMission(None, None, True, None)
                        if mk(f) == INTEL else None)


def run_survey(tmp_path, frames, *, live=True, visit=False, spy=True):
    cfg = config_from_dict({"tasks": {"reward_survey": {"enabled": True, "visit_recruit": visit}},
                            "paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)
    ctx, dev, gate = make_ctx(tmp_path, [marked(m) for m in frames], live=live, config=cfg)
    names = []
    real = gate.tap
    gate.tap = lambda t, **k: (names.append(t.name), real(t, **k))[1]
    task = RS.RewardSurveyTask(cfg)
    return task, task.run(ctx), ctx, dev, names


HAPPY = [HOME, P_TOWN, P_DAILY, P_TOWN2, HOME,  # panel leg: open, Daily, back to Town, close
         Q_DAILY, Q_GROWTH, Q_DAILY, HOME,  # quests leg: scroll, Growth, Daily, close X
         INTEL, HOME]  # intel leg: city compass bubble, back arrow


def test_survey_taps_only_whitelisted_nav_and_saves_a_shot_per_leg(tmp_path, monkeypatch):
    install_world(monkeypatch)
    task, res, ctx, dev, names = run_survey(tmp_path, HAPPY)
    assert res.status == "ok", res.notes
    assert names == ["panel_open_tab", "panel_daily_tab", "panel_town_tab", "panel_close_tab",
                     "quest_scroll", "quest_tab_growth", "quest_tab_daily", "dialog_close_x",
                     "intel_compass", "back_arrow"]
    assert set(names) <= RS.SURVEY_NAV | RS.LEAVE_NAV and not set(names) & CLAIM_NAMES
    shots = sorted(p.name for p in (tmp_path / "shots").glob("survey-*.png"))
    for leg in ("city", "panel", "quests", "intel"):
        assert any(f"-{leg}-" in s for s in shots), (leg, shots)
    assert len(dev.taps) == len(names) and ctx.state.reward_survey_last == T0
    raw = cv2.imread(str(tmp_path / "shots" / shots[0]))
    assert raw.shape == (1280, 720, 3)  # raw native frame, not an annotated copy


def test_survey_visits_the_recruit_screens_look_only(tmp_path, monkeypatch):
    install_world(monkeypatch)
    for leg in ("_leg_city", "_leg_quests", "_leg_intel"):
        monkeypatch.setattr(RS.RewardSurveyTask, leg, lambda self, ctx, stamp: "ok")
    frames = [HOME, P_TOWN, P_DAILY, RECRUIT, HOME, P_TOWN, P_DAILY, RECRUIT, HOME]
    task, res, ctx, dev, names = run_survey(tmp_path, frames, visit=True)
    assert res.status == "ok", res.notes
    assert names == ["panel_open_tab", "panel_daily_tab", "daily_recruit_arrow",
                     "panel_open_tab", "panel_daily_tab", "daily_recruit_arrow"]
    assert "advanced: unknown" in res.notes and "epic: unknown" in res.notes
    shots = [p.name for p in (tmp_path / "shots").glob("survey-*.png")]
    assert any("recruit-advanced" in s for s in shots) and any("recruit-epic" in s for s in shots)


def test_a_failing_leg_is_logged_and_the_next_legs_still_run(tmp_path, monkeypatch):
    install_world(monkeypatch)

    def boom(self, ctx, stamp):
        raise RuntimeError("parser exploded")
    monkeypatch.setattr(RS.RewardSurveyTask, "_leg_panel", boom)
    task, res, ctx, dev, names = run_survey(tmp_path, [HOME, Q_DAILY, Q_GROWTH, Q_DAILY, HOME, INTEL,
                                                        HOME])
    assert "panel: failed (RuntimeError" in res.notes
    assert "quests: ok" in res.notes and "intel: ok" in res.notes
    assert res.status == "ok"  # a failed leg is never a task failure


def test_unrecognised_screens_mean_no_tap_and_a_skipped_not_failed_result(tmp_path, monkeypatch):
    install_world(monkeypatch, scroll=False)
    monkeypatch.setattr(P, "find_panel_daily_tab", lambda f: None)
    monkeypatch.setattr(P, "find_intel_compass", lambda f: None)
    task, res, ctx, dev, names = run_survey(tmp_path, [HOME, P_TOWN, HOME])
    assert res.status == "skipped" and res.status not in ("failed", "aborted")
    assert "panel: unrecognised" in res.notes and "quests: unrecognised" in res.notes
    assert "intel: unrecognised" in res.notes
    assert set(names) <= {"panel_open_tab", "panel_close_tab"}  # opening / closing the panel only
    assert any(p.name.startswith("survey-") for p in (tmp_path / "shots").glob("*.png"))


def test_unknown_screen_gives_up_without_a_tap_and_is_retried_in_an_hour(tmp_path, monkeypatch):
    install_world(monkeypatch)
    monkeypatch.setattr(screens, "identify", lambda f: Screen.UNKNOWN)
    task, res, ctx, dev, names = run_survey(tmp_path, [HOME])
    assert names == [] and dev.taps == []
    assert dev.backs == navigation.MAX_UNKNOWN_BACKS  # one bounded recovery, then it stops
    assert res.status == "skipped" and "gave up" in res.notes
    assert task.next_due(ctx.state, T0) == T0 + timedelta(hours=1)


def test_dry_run_follows_the_dry_run_stop_convention(tmp_path, monkeypatch):
    install_world(monkeypatch)
    task, res, ctx, dev, names = run_survey(tmp_path, HAPPY, live=False)
    assert res.status == "dry_run_stopped"
    assert dev.taps == [] and dev.backs == 0 and names == ["panel_open_tab"]
    assert ctx.state.reward_survey_last is None


def test_survey_intel_is_reached_through_the_city_compass_only(tmp_path, monkeypatch):
    install_world(monkeypatch)
    for leg in ("_leg_city", "_leg_panel", "_leg_quests"):
        monkeypatch.setattr(RS.RewardSurveyTask, leg, lambda self, ctx, stamp: "ok")
    assert "world_button" not in RS.SURVEY_NAV
    task, res, ctx, dev, names = run_survey(tmp_path, [HOME, INTEL, HOME])
    assert "intel: ok" in res.notes
    assert "world_button" not in names
    assert [n for n in names if n.startswith("intel") or n == "back_arrow"] == ["intel_compass", "back_arrow"]


def test_survey_gate_refuses_everything_outside_the_whitelist(tmp_path):
    ctx, dev, gate = make_ctx(tmp_path, [marked(HOME)])
    sg = RS._SurveyGate(gate)
    f = dev.screenshot()
    for t in (Target("button", "Upgrade", (100, 100, 60, 60), f.id, ("Upgrade",)),
              Target("button", "Claim All", (100, 100, 60, 60), f.id, ("Claim All",)),
              Target("button", "Claim", (100, 100, 60, 60), f.id, ("Claim",)),
              Target("button", "Free", (100, 100, 60, 60), f.id, ("Free",)),
              Target("nav", "my_rewards_claim", (100, 100, 60, 60), f.id),
              Target("nav", "world_button", (100, 100, 60, 60), f.id),
              Target("nav", "storehouse_bubble", (100, 100, 60, 60), f.id),
              Target("nav", "queue_arrow", (100, 100, 60, 60), f.id),
              Target("nav", "tech_node", (100, 100, 60, 60), f.id)):
        out = sg.tap(t, reason="test")
        assert out.refused and "survey whitelist" in out.refused
    assert sg.hold(Target("nav", "furniture_upgrade", (1, 1, 20, 20), f.id), 1.0, reason="t").refused
    assert sg.swipe(reason="t").refused and sg.pan(100, 0, reason="t").refused
    assert dev.taps == [] and dev.swipes == [] and dev.holds == []
    ok = sg.tap(Target("nav", "quest_scroll", (100, 100, 60, 60), f.id), reason="test")
    assert ok.refused is None and len(dev.taps) == 1


def test_survey_cadence_runs_once_then_waits_the_interval():
    task = RS.RewardSurveyTask(config_from_dict({}))
    st = State()
    assert task.next_due(st, T0) == T0
    st.reward_survey_last = T0
    assert task.next_due(st, T0 + timedelta(hours=1)) == T0 + timedelta(hours=24)


def test_survey_whitelist_contains_no_claim_target():
    assert not (RS.SURVEY_NAV | RS.LEAVE_NAV) & CLAIM_NAMES
    assert (RS.SURVEY_NAV | RS.LEAVE_NAV) <= NAV_TARGETS
