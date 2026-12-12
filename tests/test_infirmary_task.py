"""infirmary task (docs/INFIRMARY.md): bubble finders, the resource rule, the toast, the gate and the flow.

Real captures (never committed, `<private-fixtures-location>`): inf_1_native (city with the green "+"
bubble over the Infirmary), inf_2_native (Heal Injured), inf_3_native (city while healing: handshake
bubble), inf_4_native (the "211 Soldiers healed!" and "Ally help request sent!" toasts). The two bubble
templates (infirmary_bubble, infirmary_ask_help) are cut from inf_1 / inf_3 with tools/cut_templates.py.
Tests that need an image or a template skip when it is absent (fail with KSBOT_REQUIRE_FIXTURES=1).
The flow tests replay those captures on a fake device through the REAL TapGate."""
import logging
import random
from datetime import timedelta
from pathlib import Path

import cv2
import numpy as np
import pytest
from conftest import require_fixture

from ksbot import navigation, screens
from ksbot.config import ConfigError, config_from_dict, load_config
from ksbot.device import FakeDevice, TapGate
from ksbot.model import Frame, Target
from ksbot.rewards import private
from ksbot.safety import BUTTON_ALLOWLIST, NAV_TARGETS, Budget, deny_reason
from ksbot.screens import HealInfo, Requirement, Screen
from ksbot.state import State
from ksbot.tasks import build_tasks
from ksbot.tasks import infirmary as inf
from ksbot.tasks import reward_collector as RC
from ksbot.tasks import rewards_daily_panel, rewards_intel, rewards_quests, rewards_storehouse
from ksbot.tasks.alliance_help import AllianceHelpTask
from ksbot.tasks.base import Context
from ksbot.tasks.infirmary import InfirmaryTask
from ksbot.vision import OcrToken, gem_icon_in_region
from test_rewards import T0

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
NATIVE = ["inf_1_native", "inf_2_native", "inf_3_native", "inf_4_native"]  # the four private captures
# Heal Injured bottom row on inf_2_native: Quick Select (left), Finish (orange, gems), Heal (right)
QUICK_SELECT_BOX, FINISH_BOX, HEAL_BOX = (22, 1168, 117, 79), (165, 1168, 253, 79), (445, 1168, 253, 79)


def path_of(name):
    p = FIX / f"{name}.png"
    return p if p.exists() else private.fixture_path(name)


def img(name):
    im = cv2.imread(str(path_of(name)))  # a missing image skips (fails with KSBOT_REQUIRE_FIXTURES=1)
    assert im is not None, name
    return im


def frame(name, fid=1) -> Frame:
    return Frame(img(name), fid, T0)


def need_templates(*names):
    for n in names:
        require_fixture(private.template_path(n))
        assert private.template(n) is not None


def inside(point, box):
    x, y, w, h = box
    return x <= point[0] < x + w and y <= point[1] < y + h


# ------------------------------------------------------------------ finders on the real captures


def test_bubble_is_found_on_the_city_with_the_plus_bubble():
    need_templates("infirmary_bubble")
    t = inf.find_infirmary_bubble(frame("inf_1_native"))
    assert (t.kind, t.name, t.texts) == ("nav", "infirmary_bubble", ())
    cx, cy = t.box[0] + t.box[2] // 2, t.box[1] + t.box[3] // 2
    assert 380 < cx < 410 and 460 < cy < 490  # the bubble above the Infirmary roof, not the chest or the nav bar
    assert t.confidence >= inf.BUBBLE_THRESHOLD


@pytest.mark.parametrize("name", ["inf_2_native", "inf_3_native", "inf_4_native", "alliance_help_1_native",
                                  "city_intel_bubble_native", "city_storehouse_bubble_native"])
def test_plus_bubble_is_not_found_elsewhere(name):
    need_templates("infirmary_bubble")
    assert inf.find_infirmary_bubble(frame(name)) is None


def test_handshake_bubble_is_found_while_healing_and_not_confused_with_the_plus_bubble():
    need_templates("infirmary_bubble", "infirmary_ask_help")
    t = inf.find_ask_help_bubble(frame("inf_3_native"))
    assert (t.kind, t.name) == ("nav", "infirmary_ask_help")
    assert 370 < t.box[0] + t.box[2] // 2 < 410 and 460 < t.box[1] + t.box[3] // 2 < 490
    assert inf.find_ask_help_bubble(frame("inf_1_native")) is None  # the "+" is not the handshake
    assert inf.find_infirmary_bubble(frame("inf_3_native")) is None  # and the handshake is not the "+"


def test_the_alliance_nav_handshake_badge_is_not_the_infirmary_bubble():
    """inf_4 has the Alliance handshake near the bottom bar and no bubble over the Infirmary."""
    need_templates("infirmary_ask_help")
    assert inf.find_ask_help_bubble(frame("inf_4_native")) is None
    assert inf.find_ask_help_bubble(frame("inf_1_native")) is None


def test_bubble_is_found_when_the_view_is_moved_and_the_light_changes():
    """Only one capture of each bubble exists, so a self-match proves little: move the town and tint it."""
    need_templates("infirmary_bubble")
    base = img("inf_1_native")
    shifted = np.roll(np.roll(base, 37, axis=1), -53, axis=0)
    # the HUD would move too with np.roll; keep the identify() check honest by pasting the HUD bars back
    shifted[:150] = base[:150]
    shifted[1050:] = base[1050:]
    shifted = cv2.convertScaleAbs(shifted, alpha=0.85, beta=-12)
    t = inf.find_infirmary_bubble(Frame(shifted, 1, T0))
    assert t is not None
    assert abs((t.box[0] - 372) - 37) <= 3 and abs((t.box[1] - 452) + 53) <= 3


def test_bubble_needs_the_plain_city():
    need_templates("infirmary_bubble")
    assert inf.find_infirmary_bubble(frame("inf_2_native")) is None  # Heal Injured screen: identified, no tap


def test_a_toast_over_the_bubble_is_not_the_bubble(monkeypatch):
    need_templates("infirmary_bubble")
    f = frame("inf_1_native")
    assert inf.find_infirmary_bubble(f) is not None
    real = inf.ocr
    monkeypatch.setattr(inf, "ocr", lambda image: real(image) + [OcrToken("Soldiers", (370, 455, 60, 30), 0.9)])
    assert inf.find_infirmary_bubble(f) is None


# ------------------------------------------------------------------ toasts


def test_healed_toast_is_read_from_the_real_capture():
    f = frame("inf_4_native")
    assert inf.parse_healed_toast(f) == 211
    assert inf.help_request_toast(f) is True


@pytest.mark.parametrize("name", ["inf_1_native", "inf_3_native", "inf_2_native"])
def test_no_toast_on_the_other_captures(name):
    f = frame(name)
    assert inf.parse_healed_toast(f) is None and inf.help_request_toast(f) is False


@pytest.mark.parametrize("name,screen", [("inf_1_native", Screen.HOME), ("inf_2_native", Screen.HEAL),
                                         ("inf_3_native", Screen.HOME), ("inf_4_native", Screen.HOME)])
def test_the_four_captures_are_identified(name, screen):
    assert screens.identify(frame(name)) is screen


def test_heal_screen_reading_of_the_new_layout():
    info = inf.checked_heal_info(frame("inf_2_native"))
    assert info.injured == 211
    assert [(c.have, c.need) for c in info.costs] == [(25_000_000, 2100), (548_900, 1900), (185_700, 419),
                                                      (25_900, 157)]
    b = info.heal_button
    assert (b.kind, b.name) == ("button", "Heal") and deny_reason(b) is None
    assert inside((b.box[0] + b.box[2] // 2, b.box[1] + b.box[3] // 2), HEAL_BOX)
    # the orange Finish (gems) and Quick Select buttons are never the target
    assert b.box[0] > FINISH_BOX[0] + FINISH_BOX[2]
    assert not (inside((b.box[0], b.box[1]), FINISH_BOX) or inside((b.box[0], b.box[1]), QUICK_SELECT_BOX))


# ------------------------------------------------------------------ the resource rule (no images)


def costs(*pairs):
    return [Requirement("", have, need, True) for have, need in pairs]


def info_with(c):
    return HealInfo(10, c, False, timedelta(seconds=5), Target("button", "Heal", HEAL_BOX, 1, ("Heal",)), None)


PLENTY = [(25_000_000, 2100), (548_900, 1900), (185_700, 419), (25_900, 157)]  # the real inf_2 numbers


def test_plenty_of_everything_may_heal():
    assert inf.heal_blocker(info_with(costs(*PLENTY)), 10_000, 0.10) is None


def test_a_stock_that_would_fall_below_the_floor_blocks():
    why = inf.heal_blocker(info_with(costs(*PLENTY)), 25_800, 0.10)
    assert why and why.startswith("iron") and "floor" in why
    assert inf.heal_blocker(info_with(costs(*PLENTY)), 25_743, 0.10) is None  # exactly at the floor is fine


def test_a_heal_that_takes_too_big_a_share_of_one_stock_blocks():
    c = [(25_000_000, 2100), (548_900, 1900), (185_700, 419), (1_000, 157)]
    why = inf.heal_blocker(info_with(costs(*c)), 0, 0.10)
    assert why and why.startswith("iron") and "more than 10%" in why
    assert inf.heal_blocker(info_with(costs(*c)), 0, 0.20) is None


@pytest.mark.parametrize("bad", [
    costs(*PLENTY[:3]),                                  # only three of the four read
    costs(*PLENTY, (5, 5)),                              # five: not the layout we know
    costs(*PLENTY[:3], (None, 157)),                     # unreadable stock
    costs(*PLENTY[:3], (25_900, None)),                  # unreadable cost
    [],                                                  # nothing read
])
def test_unreadable_resources_never_heal(bad):
    assert inf.heal_blocker(info_with(bad), 0, 1.0)


def test_the_rule_matches_the_real_capture_with_the_shipped_defaults():
    info = inf.checked_heal_info(frame("inf_2_native"))
    cfg = config_from_dict({}).tasks.infirmary
    assert inf.heal_blocker(info, cfg.resource_floor, cfg.max_cost_share) is None
    assert inf.heal_blocker(info, 0, 0.005)  # 157 of 25,900 iron is 0.6 %


# ------------------------------------------------------------------ config


def test_it_ships_off_and_proposed_things_default_off():
    shipped = load_config(ROOT / "config.yml").tasks.infirmary
    assert shipped.enabled is False and shipped.ask_help is False
    d = config_from_dict({}).tasks.infirmary
    assert (d.enabled, d.ask_help, d.interval_hours, d.max_claims_per_day) == (False, False, 3, 4)
    assert d.resource_floor == 10_000 and d.max_cost_share == 0.10 and d.use_camera is True


@pytest.mark.parametrize("bad", [{"resource_floor": -1}, {"max_cost_share": 0}, {"max_cost_share": 1.5},
                                 {"interval_hours": 0}, {"max_claims_per_day": -1}, {"ask_help": "yes"},
                                 {"unknown_key": 1}])
def test_bad_config_is_rejected(bad):
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"infirmary": bad}})


def test_the_task_is_built_only_when_enabled():
    off = config_from_dict({})
    on = config_from_dict({"tasks": {"infirmary": {"enabled": True}}})
    assert "infirmary" not in [t.name for t in build_tasks(off)]
    assert "infirmary" in [t.name for t in build_tasks(on)]


# ------------------------------------------------------------------ the gate and the allowlist


def synth(kind, name, texts=()):
    return Target(kind, name, (100, 100, 80, 40), 1, tuple(texts))


def task_gate(ask_help=False):
    cfg = config_from_dict({"tasks": {"infirmary": {"enabled": True, "ask_help": ask_help}}})
    sent = []

    class Inner:
        def tap(self, target, *, reason):
            sent.append(target.name)
            return RC.TapOutcome(True, False, None, (1, 1))

        def back(self, *, reason):
            sent.append("BACK")
            return RC.TapOutcome(True, False, None, None)

        def pan(self, dx, dy, *, reason):
            sent.append(f"pan{dx},{dy}")
            return RC.TapOutcome(True, False, None, None)

    return InfirmaryTask(cfg).make_gate(Inner()), sent


def test_the_new_nav_entries_are_the_proposed_two_and_nothing_else_was_added():
    assert {"infirmary_bubble", "infirmary_ask_help"} <= NAV_TARGETS
    assert "Heal" in BUTTON_ALLOWLIST and "menu_heal_hex" in NAV_TARGETS  # these two already existed
    assert not {"Finish", "Quick Select", "QuickSelect", "Speedup", "Speed Up", "Buy"} & BUTTON_ALLOWLIST


def test_gate_lets_through_only_its_own_names():
    gate, sent = task_gate()
    for t in (synth("nav", "infirmary_bubble"), synth("nav", "menu_heal_hex"), synth("button", "Heal", ("Heal",)),
              synth("nav", "back_arrow")):
        assert gate.tap(t, reason="x").refused is None
    for t in (synth("button", "Finish", ("Finish", "26")), synth("button", "Quick Select", ("Quick Select",)),
              synth("button", "Speedups"), synth("button", "Buy"), synth("button", "Stop"), synth("button", "Claim"),
              synth("button", "Help All"), synth("nav", "infirmary_ask_help"),
              synth("nav", "world_button"), synth("nav", "alliance_help_tile"), synth("nav", "storehouse_bubble")):
        assert gate.tap(t, reason="x").refused, t.name
    assert sent == ["infirmary_bubble", "menu_heal_hex", "Heal", "back_arrow"]
    assert gate.hold(synth("button", "Heal"), 1, reason="x").refused and gate.swipe(reason="x").refused


def test_ask_help_is_tappable_only_with_the_flag():
    assert task_gate(False)[0].tap(synth("nav", "infirmary_ask_help"), reason="x").refused
    gate, sent = task_gate(True)
    assert gate.tap(synth("nav", "infirmary_ask_help"), reason="x").refused is None and sent == ["infirmary_ask_help"]


def test_the_camera_may_pan_through_this_gate_only():
    gate, sent = task_gate()
    assert gate.pan(100, 0, reason="x").refused is None and sent == ["pan100,0"]


@pytest.mark.parametrize("task_cls", [rewards_daily_panel.RewardsDailyPanelTask, rewards_quests.RewardsQuestsTask,
                                      rewards_intel.RewardsIntelTask, rewards_storehouse.RewardsStorehouseTask,
                                      AllianceHelpTask])
def test_other_collectors_cannot_tap_the_new_targets_or_pan(task_cls):
    cfg = config_from_dict({})
    sent = []

    class Inner:
        def tap(self, target, *, reason):
            sent.append(target.name)
            return RC.TapOutcome(True, False, None, (1, 1))

        def pan(self, dx, dy, *, reason):
            sent.append("pan")
            return RC.TapOutcome(True, False, None, None)

    gate = task_cls(cfg).make_gate(Inner())
    for t in (synth("nav", "infirmary_bubble"), synth("nav", "infirmary_ask_help"), synth("nav", "menu_heal_hex"),
              synth("button", "Heal")):
        assert gate.tap(t, reason="x").refused, t.name
    assert gate.pan(1, 1, reason="x").refused and sent == []


def real_gate(tmp_path, name):
    dev = FakeDevice([img(name)])
    gate = TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=gem_icon_in_region, shots_dir=tmp_path / "gate", rng=random.Random(1),
                   logger=logging.getLogger("test"))
    return dev, gate


def test_real_gate_refuses_the_bubbles_today_because_of_the_blue_roof_behind_them(tmp_path):
    """PROPOSED, needs the User's approval (docs/INFIRMARY.md): the REAL gem guard's margin check trips on the
    blue Infirmary roof behind both bubbles (no gem is anywhere near). Nothing was loosened, so on the real
    game the task's first tap is refused and the run ends as skipped. Pins today's behaviour: when the
    User approves a narrow inside-the-box exception (like the compass one) this test is replaced."""
    need_templates("infirmary_bubble", "infirmary_ask_help")
    for name, finder in (("inf_1_native", inf.find_infirmary_bubble), ("inf_3_native", inf.find_ask_help_bubble)):
        dev, gate = real_gate(tmp_path, name)
        out = gate.tap(finder(dev.screenshot()), reason="test")
        assert out.refused and "gem" in out.refused and dev.taps == []


def test_with_the_real_gem_guard_the_task_is_refused_and_skips_without_tapping(tmp_path):
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"], gem_check=gem_icon_in_region)
    assert res.status == "skipped" and dev.taps == [] and "refused" in res.notes


def test_real_gate_accepts_the_heal_button_on_the_real_capture(tmp_path):
    dev, gate = real_gate(tmp_path, "inf_2_native")
    button = inf.checked_heal_info(dev.screenshot()).heal_button
    assert gate.tap(button, reason="test").refused is None and len(dev.taps) == 1
    assert inside(dev.taps[0], HEAL_BOX)  # not Finish, not Quick Select


def test_real_gate_refuses_finish_and_quick_select_on_the_real_capture(tmp_path):
    dev, gate = real_gate(tmp_path, "inf_2_native")
    f = dev.screenshot()
    finish = Target("button", "Finish", FINISH_BOX, f.id, ("Finish", "26"))
    quick = Target("button", "Quick Select", QUICK_SELECT_BOX, f.id, ("Quick", "Select"))
    assert gate.tap(finish, reason="test").refused
    assert gate.tap(quick, reason="test").refused
    # even a "Heal"-named target laid over the Finish button is refused by the gem check
    over_finish = Target("button", "Heal", FINISH_BOX, f.id, ("Heal",))
    assert gate.tap(over_finish, reason="test").refused and dev.taps == []


# ------------------------------------------------------------------ the flow on a fake device


def go(tmp_path, names, *, state=None, task_cfg=None, live=True, gem_check=None):
    cfg = config_from_dict({"tasks": {"infirmary": {"enabled": True, "use_camera": False, **(task_cfg or {})}},
                            "paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)
    dev = FakeDevice([img(n) if isinstance(n, str) else n for n in names], advance_on_tap=True)
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=gem_check or (lambda i, b: False), shots_dir=tmp_path / "gate", rng=random.Random(1))
    tapped = []
    real = gate.tap
    gate.tap = lambda t, **k: (tapped.append(t.name), real(t, **k))[1]
    ctx = Context(device=dev, gate=gate, config=cfg, state=state or State(), log=logging.getLogger("t"),
                  live=live, now=lambda: T0, sleep=lambda s: None, rng=random.Random(2))
    return InfirmaryTask(cfg).run(ctx), ctx, dev, tapped


def utc_day():
    return T0.astimezone(RC.timezone.utc).date()


def shots(tmp_path, part=""):
    return sorted(p.name for p in (tmp_path / "shots").glob(f"collector-infirmary-*{part}.png" if part else "collector-infirmary-*.png"))


def no_finish_or_quick_select_tap(dev):
    assert not any(inside(p, FINISH_BOX) or inside(p, QUICK_SELECT_BOX) for p in dev.taps), dev.taps


def test_heals_and_verifies_the_toast(tmp_path):
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"])
    assert res.status == "ok", res.notes
    assert tapped == ["infirmary_bubble", "Heal"]
    assert "healed 211 soldiers (toast)" in res.notes and "not verified" not in res.notes
    assert ctx.state.counter("infirmary_claims", utc_day()) == 1
    assert ctx.state.counter("infirmary_healed", utc_day()) == 211
    assert len(dev.taps) == 2 and inside(dev.taps[1], HEAL_BOX)
    no_finish_or_quick_select_tap(dev)
    assert not shots(tmp_path)


def test_through_the_building_menu_when_the_bubble_opens_it(tmp_path, monkeypatch):
    """The bubble's result was never captured; if it opens the menu the Heal hex is used (existing flow)."""
    need_templates("infirmary_bubble")
    menu = FIX / "infirmary" / "building_menu_heal.png"
    require_fixture(menu)
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", cv2.imread(str(menu)), "inf_2_native", "inf_4_native"])
    assert res.status == "ok", res.notes
    assert tapped == ["infirmary_bubble", "menu_heal_hex", "Heal"] and "healed 211" in res.notes
    no_finish_or_quick_select_tap(dev)


def test_without_a_toast_it_says_not_verified_and_saves_a_shot(tmp_path):
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_1_native"])
    assert tapped == ["infirmary_bubble", "Heal"]  # never a second Heal tap in the same run
    assert "not verified" in res.notes
    assert shots(tmp_path, "heal-not-verified")


def test_handshake_bubble_is_detected_but_not_tapped_by_default(tmp_path):
    need_templates("infirmary_bubble", "infirmary_ask_help")
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_3_native"])
    assert tapped == ["infirmary_bubble", "Heal"]
    assert "handshake bubble seen; ask-help tap is off" in res.notes and "PROPOSED" in res.notes


def test_ask_help_flag_taps_the_handshake_bubble_and_checks_the_toast(tmp_path):
    need_templates("infirmary_bubble", "infirmary_ask_help")
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_3_native", "inf_4_native"],
                               task_cfg={"ask_help": True})
    assert tapped == ["infirmary_bubble", "Heal", "infirmary_ask_help"]
    assert "ally help requested" in res.notes
    no_finish_or_quick_select_tap(dev)


def test_a_healing_infirmary_gets_no_second_heal(tmp_path):
    need_templates("infirmary_bubble", "infirmary_ask_help")
    res, ctx, dev, tapped = go(tmp_path, ["inf_3_native"])
    assert res.status == "ok" and tapped == [] and "healing" in res.notes


def test_no_bubble_means_nothing_is_tapped(tmp_path):
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_4_native"])
    assert res.status == "ok" and tapped == [] and "no heal bubble" in res.notes


def test_a_resource_floor_that_is_not_met_taps_no_heal(tmp_path):
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"],
                               task_cfg={"resource_floor": 30_000})
    assert tapped == ["infirmary_bubble"] and "not healing 211 injured" in res.notes and "iron" in res.notes
    assert ctx.state.counter("infirmary_claims", utc_day()) == 0


def test_nothing_injured_taps_no_heal(tmp_path, monkeypatch):
    need_templates("infirmary_bubble")
    monkeypatch.setattr(screens, "parse_heal_screen", lambda f: HealInfo(
        0, costs(*PLENTY), False, None, Target("button", "Heal", HEAL_BOX, f.id, ("Heal",)), None))
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"])
    assert tapped == ["infirmary_bubble"] and "no injured troops" in res.notes


def test_training_short_of_resources_today_blocks_healing(tmp_path):
    need_templates("infirmary_bubble")
    state = State()
    state.bump("training_replenish_failed", T0.date())
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"], state=state)
    assert tapped == [] and dev.taps == [] and "training" in res.notes


def test_daily_cap_is_honoured(tmp_path):
    need_templates("infirmary_bubble")
    state = State()
    state.bump("infirmary_claims", utc_day(), 4)
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"], state=state)
    assert res.status == "ok" and tapped == [] and "cap of 4" in res.notes


def test_dry_run_taps_nothing(tmp_path):
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"], live=False)
    assert res.status == "dry_run_stopped" and dev.taps == []


def test_the_next_run_is_in_the_configured_interval(tmp_path):
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_4_native"], task_cfg={"interval_hours": 5})
    assert res.next_due == T0 + timedelta(hours=5)
    assert ctx.state.reward_due["infirmary"] == res.next_due


def test_without_the_private_template_the_task_waits_quietly(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "template", lambda name: None)
    dev_frames = [np.zeros((1280, 720, 3), np.uint8)]
    res, ctx, dev, tapped = go(tmp_path, dev_frames)
    assert res.status == "skipped" and "infirmary_bubble" in res.notes and tapped == [] and dev.taps == []


# ------------------------------------------------------------------ the camera


class FakeCamera:
    """Stands in for CityCamera: scroll_to moves 'the view' to inf_1 (the real camera has its own tests)."""
    instances = []

    def __init__(self, ctx, max_drags=None, stamp=""):
        self.ctx, self.max_drags, self.drags, self.pos, self.home = ctx, max_drags, 0, None, None
        self.scrolled, self.moved_back = [], []
        FakeCamera.instances.append(self)

    def scroll_to(self, name, offsets_path=None):
        self.scrolled.append(name)
        self.home, self.pos = (10.0, 20.0), (300.0, 400.0)
        self.ctx.device._advance()
        return type("R", (), {"ok": True, "message": ""})()

    def look(self):
        return self.ctx.device.screenshot()

    def move_by(self, dx, dy):
        self.moved_back.append((dx, dy))


def test_camera_brings_the_infirmary_into_view_and_puts_the_view_back(tmp_path, monkeypatch):
    need_templates("infirmary_bubble")
    FakeCamera.instances.clear()
    monkeypatch.setattr(inf, "CityCamera", FakeCamera)
    # frames: city without the bubble (start view) -> after the scroll: city with the bubble -> Heal -> toast
    res, ctx, dev, tapped = go(tmp_path, ["inf_4_native", "inf_1_native", "inf_2_native", "inf_4_native"],
                               task_cfg={"use_camera": True})
    cam = FakeCamera.instances[0]
    assert res.status == "ok", res.notes
    assert cam.scrolled == ["infirmary"] and tapped == ["infirmary_bubble", "Heal"]
    assert cam.moved_back == [(10.0 - 300.0, 20.0 - 400.0)]


def test_a_bubble_already_in_view_needs_no_camera(tmp_path, monkeypatch):
    need_templates("infirmary_bubble")
    FakeCamera.instances.clear()
    monkeypatch.setattr(inf, "CityCamera", FakeCamera)
    res, ctx, dev, tapped = go(tmp_path, ["inf_1_native", "inf_2_native", "inf_4_native"], task_cfg={"use_camera": True})
    assert FakeCamera.instances == [] and tapped == ["infirmary_bubble", "Heal"]


def test_without_a_calibrated_offset_the_camera_is_a_quiet_skip(tmp_path):
    """The real CityCamera with no private/city_offsets.yml under the config root: nothing is dragged."""
    need_templates("infirmary_bubble")
    res, ctx, dev, tapped = go(tmp_path, ["inf_4_native"], task_cfg={"use_camera": True})
    assert res.status == "ok" and tapped == [] and dev.swipes == []
    assert "camera not used" in res.notes and "no private offsets file" in res.notes


def test_navigation_helper_is_unchanged_for_other_callers():
    assert navigation.tap and inf.heal_from_menu and inf.NothingToHeal
