"""alliance_help (the User, 2026-12-12): the Alliance Help screen's "Help All" button.

Real captures (never committed; see docs/ALLIANCE_HELP.md): alliance_help_1_native (requests listed, Help All,
the yellow View banner), alliance_help_2_native (empty state), alliance (the menu grid with the Help tile),
home. Tests that read them skip when the image is absent. The flow tests replay those captures on a fake
device through the real TapGate; the gate tests use synthetic targets."""
import logging
import random
from pathlib import Path

import cv2
import pytest

from ksbot import navigation, screens
from ksbot.config import config_from_dict, load_config
from ksbot.device import FakeDevice, TapGate
from ksbot.model import Frame, Target
from ksbot.rewards import private
from ksbot.safety import BUTTON_ALLOWLIST, NAV_TARGETS, Budget, deny_reason
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.tasks import build_tasks
from ksbot.tasks import reward_collector as RC
from ksbot.tasks import reward_survey as RS
from ksbot.tasks import rewards_daily_panel, rewards_intel, rewards_quests, rewards_storehouse
from ksbot.tasks.alliance_help import AllianceHelpTask
from ksbot.tasks.base import Context
from ksbot.vision import gem_icon_in_region
from test_rewards import T0

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
NATIVE = ["alliance_help_1_native", "alliance_help_2_native"]  # the two private captures
BANNER = ("Unlock Alliance Auto-Help by", "purchasing the Ultra Value Monthly", "Card")


def path_of(name):
    p = FIX / f"{name}.png"
    return p if p.exists() else private.fixture_path(name)


def img(name):
    im = cv2.imread(str(path_of(name)))  # a missing image skips (fails with KSBOT_REQUIRE_FIXTURES=1)
    assert im is not None, name
    return im


def frame(name, fid=1) -> Frame:
    return Frame(img(name), fid, T0)


def utc_day():
    return T0.astimezone(RC.timezone.utc).date()


def real_gate(tmp_path, name):
    dev = FakeDevice([img(name)])
    gate = TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=gem_icon_in_region, shots_dir=tmp_path / "gate", rng=random.Random(1),
                   logger=logging.getLogger("test"))
    return dev, gate


# ------------------------------------------------------------------ recognition on the real captures


@pytest.mark.parametrize("name", NATIVE)
def test_alliance_help_screen_is_identified(name):
    assert screens.identify(frame(name)) is Screen.ALLIANCE_HELP


def test_requests_screen_has_a_help_all_target_and_counts_rows():
    f = frame("alliance_help_1_native")
    info = screens.parse_alliance_help(f)
    assert info.state == "requests" and info.rows == 5
    t = info.help_all
    assert (t.kind, t.name, t.texts, t.frame_id) == ("button", "Help All", ("Help All",), f.id)
    x, y, w, h = t.box
    assert x >= 150 and x + w <= 570 and y >= 1130 and y + h <= 1280  # the bottom button, not the banner
    assert not any("view" in s.lower() for s in t.texts)


def test_empty_screen_has_no_help_all_target():
    info = screens.parse_alliance_help(frame("alliance_help_2_native"))
    assert info.state == "empty" and info.help_all is None and info.rows == 0


@pytest.mark.parametrize("name", NATIVE)
def test_no_parser_ever_targets_the_view_banner_or_the_x(name):
    f = frame(name)
    info = screens.parse_alliance_help(f)
    targets = [t for t in (info.help_all,) if t is not None]
    for t in targets:  # the yellow banner is at y 250-360, the X top right
        assert t.box[1] > 1000 and t.name == "Help All"
    # the finders that could reach a banner/X on this screen are not offered by the Alliance Help parser
    assert not hasattr(info, "view") and not hasattr(info, "close_x")


def test_alliance_screen_offers_the_help_tile_and_the_real_gate_accepts_it(tmp_path):
    dev, gate = real_gate(tmp_path, "alliance")
    f = dev.screenshot()
    tile = screens.find_alliance_help_tile(f)
    assert (tile.kind, tile.name, tile.texts) == ("nav", "alliance_help_tile", ("Help",))
    x, y, w, h = tile.box
    assert x > 360 and y > 1000 and y + h < 1180  # bottom-right tile of the grid, not Members/Settings
    assert gate.tap(tile, reason="test").refused is None and len(dev.taps) == 1


def test_real_gate_accepts_help_all_on_the_real_capture(tmp_path):
    dev, gate = real_gate(tmp_path, "alliance_help_1_native")
    f = dev.screenshot()
    out = gate.tap(screens.parse_alliance_help(f).help_all, reason="test")
    assert out.refused is None and len(dev.taps) == 1


def _native_images():
    return sorted(p for p in FIX.glob("*.png") if cv2.imread(str(p)) is not None
                  and cv2.imread(str(p)).shape[:2] == (1280, 720))


def test_nothing_else_is_misread_as_alliance_help():
    paths = [p for p in _native_images() if p.stem not in NATIVE]
    if not paths:
        pytest.skip("no other native fixtures here")
    for p in paths:
        f = Frame(cv2.imread(str(p)), 1, T0)
        assert screens.identify(f) is not Screen.ALLIANCE_HELP, p.name
        assert screens.parse_alliance_help(f) is None, p.name
        assert screens.find_alliance_help_tile(f) is None or screens.identify(f) is Screen.ALLIANCE, p.name


def test_the_help_tile_is_only_offered_on_the_alliance_screen():
    for name in ("alliance_help_1_native", "alliance_help_2_native", "home"):
        assert screens.find_alliance_help_tile(frame(name)) is None


# ------------------------------------------------------------------ the gate


def synth(kind, name, texts=()):
    return Target(kind, name, (100, 100, 80, 40), 1, tuple(texts))


def test_allowlist_entries_are_exactly_the_two_approved_ones():
    assert "Help All" in BUTTON_ALLOWLIST and "alliance_help_tile" in NAV_TARGETS
    assert not {"View", "view", "Help"} & BUTTON_ALLOWLIST
    assert deny_reason(synth("button", "Help All", ("Help All",))) is None


@pytest.mark.parametrize("target", [
    synth("button", "View", ("View",)),
    synth("button", "View", BANNER),
    synth("nav", "view_banner", ("View",)),
    synth("nav", "dialog_close_x", ("X",)),
])
def test_the_real_tap_gate_refuses_view_and_x(tmp_path, target):
    dev, gate = real_gate(tmp_path, "home") if path_of("home").exists() else (None, None)
    if gate is None:
        pytest.skip("home fixture missing")
    f = dev.screenshot()
    t = Target(target.kind, target.name, target.box, f.id, target.texts)
    out = RC.CollectorGate(gate, AllianceHelpTask.NAV, AllianceHelpTask.BUTTONS, AllianceHelpTask.LEAVE).tap(
        t, reason="test")
    assert out.refused and dev.taps == []
    if t.name == "View":  # the production TapGate refuses it on its own as well
        assert gate.tap(t, reason="test").refused and dev.taps == []


def task_gate(task_cls, **kw):
    sent = []

    class Inner:
        def tap(self, target, *, reason):
            sent.append(target.name)
            return RC.TapOutcome(True, False, None, (1, 1))

        def back(self, *, reason):
            sent.append("BACK")
            return RC.TapOutcome(True, False, None, None)

    return RC.CollectorGate(Inner(), task_cls.NAV, task_cls.BUTTONS, task_cls.LEAVE), sent


HELP_TARGETS = [synth("button", "Help All", ("Help All",)), synth("nav", "alliance_help_tile", ("Help",))]


@pytest.mark.parametrize("task_cls", [rewards_daily_panel.RewardsDailyPanelTask, rewards_quests.RewardsQuestsTask,
                                      rewards_intel.RewardsIntelTask, rewards_storehouse.RewardsStorehouseTask])
def test_other_collectors_cannot_tap_the_two_new_targets(task_cls):
    gate, sent = task_gate(task_cls)
    for t in HELP_TARGETS:
        assert gate.tap(t, reason="x").refused
    assert sent == []


def test_the_survey_whitelist_cannot_tap_the_two_new_targets():
    assert not ({"alliance_help_tile"} & (RS.SURVEY_NAV | RS.LEAVE_NAV))


def test_alliance_help_gate_lets_through_only_its_own_names():
    gate, sent = task_gate(AllianceHelpTask)
    for t in HELP_TARGETS + [synth("nav", "nav_alliance"), synth("nav", "back_arrow")]:
        assert gate.tap(t, reason="x").refused is None
    for t in [synth("button", "Claim All"), synth("button", "Claim"), synth("button", "Free"),
              synth("button", "View"), synth("button", "Confirm"), synth("nav", "dialog_close_x"),
              synth("nav", "world_button"), synth("nav", "intel_compass"), synth("nav", "my_rewards_claim"),
              synth("nav", "panel_close_tab"), synth("nav", "auto_join_button")]:
        assert gate.tap(t, reason="x").refused, t.name
    assert sent == ["Help All", "alliance_help_tile", "nav_alliance", "back_arrow"]
    assert gate.hold(HELP_TARGETS[0], 1, reason="x").refused and gate.swipe(reason="x").refused
    assert gate.pan(1, 1, reason="x").refused


# ------------------------------------------------------------------ the flow on a fake device


def go(tmp_path, names, *, state=None, tasks=None, live=True):
    cfg = config_from_dict({"tasks": {"alliance_help": {"enabled": True, **(tasks or {})}},
                            "paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)
    dev = FakeDevice([img(n) if isinstance(n, str) else n for n in names], advance_on_tap=True)
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=lambda i, b: False, shots_dir=tmp_path / "gate", rng=random.Random(1))
    tapped = []
    real = gate.tap
    gate.tap = lambda t, **k: (tapped.append(t.name), real(t, **k))[1]
    ctx = Context(device=dev, gate=gate, config=cfg, state=state or State(), log=logging.getLogger("t"),
                  live=live, now=lambda: T0, sleep=lambda s: None, rng=random.Random(2))
    task = AllianceHelpTask(cfg)
    return task.run(ctx), ctx, dev, tapped


def shots(tmp_path, part=""):
    return sorted(p.name for p in (tmp_path / "shots").glob(f"collector-alliance_help-*{part}*.png".replace("**", "*")))


HAPPY = ["home", "alliance", "alliance_help_1_native", "alliance_help_2_native", "alliance", "home"]


def test_help_all_is_tapped_once_and_verified(tmp_path):
    res, ctx, dev, tapped = go(tmp_path, HAPPY)
    assert res.status == "ok", res.notes
    assert tapped == ["nav_alliance", "alliance_help_tile", "Help All", "back_arrow"]
    assert dev.backs == 1  # the Alliance Help screen is left with BACK, never a tap
    assert "Help All tapped (5 requests)" in res.notes and "not verified" not in res.notes
    assert ctx.state.counter("alliance_help_claims", utc_day()) == 1
    assert not shots(tmp_path)


def test_a_list_that_does_not_change_is_reported_as_not_verified_with_a_shot(tmp_path):
    res, ctx, dev, tapped = go(tmp_path, ["home", "alliance", "alliance_help_1_native",
                                          "alliance_help_1_native", "alliance", "home"])
    assert tapped.count("Help All") == 1  # never a second tap in the same run
    assert "not verified" in res.notes
    assert shots(tmp_path, "help-all-not-verified")


def test_the_empty_state_taps_nothing_and_is_not_a_failure(tmp_path):
    res, ctx, dev, tapped = go(tmp_path, ["home", "alliance", "alliance_help_2_native", "alliance", "home"])
    assert res.status == "ok" and "no help requests" in res.notes
    assert "Help All" not in tapped and tapped == ["nav_alliance", "alliance_help_tile", "back_arrow"]
    assert ctx.state.counter("alliance_help_claims", utc_day()) == 0


def test_an_unrecognised_screen_after_the_tile_taps_nothing_and_saves_a_shot(tmp_path):
    blank = (img("home") * 0).astype("uint8")
    res, ctx, dev, tapped = go(tmp_path, ["home", "alliance", blank, "home"])
    assert res.status == "skipped" and "Help All" not in tapped
    assert shots(tmp_path, "help-unrecognised")


def test_an_unreadable_help_screen_taps_no_help_all(tmp_path, monkeypatch):
    monkeypatch.setattr(screens, "parse_alliance_help",
                        lambda f: screens.AllianceHelp("unknown", 0, None))
    res, ctx, dev, tapped = go(tmp_path, ["home", "alliance", "alliance_help_1_native", "alliance", "home"])
    assert res.status == "skipped" and "Help All" not in tapped
    assert shots(tmp_path, "help-unread")


def test_no_help_tile_means_no_tile_tap(tmp_path, monkeypatch):
    monkeypatch.setattr(screens, "find_alliance_help_tile", lambda f: None)
    res, ctx, dev, tapped = go(tmp_path, ["home", "alliance", "home"])
    assert res.status == "skipped" and "alliance_help_tile" not in tapped and shots(tmp_path, "no-help-tile")


def test_the_daily_cap_is_enforced(tmp_path):
    st = State()
    st.bump("alliance_help_claims", utc_day(), 6)
    res, ctx, dev, tapped = go(tmp_path, HAPPY, state=st)
    assert res.status == "skipped" and "cap" in res.notes and "Help All" not in tapped
    assert ctx.state.counter("alliance_help_claims", utc_day()) == 6
    assert ctx.state.reward_due["alliance_help"] == RC.next_midnight_utc(T0)


def test_the_sixth_tap_of_the_day_is_allowed_and_counted(tmp_path):
    st = State()
    st.bump("alliance_help_claims", utc_day(), 5)
    res, ctx, dev, tapped = go(tmp_path, HAPPY, state=st)
    assert tapped.count("Help All") == 1 and ctx.state.counter("alliance_help_claims", utc_day()) == 6


def test_dry_run_sends_nothing(tmp_path):
    res, ctx, dev, tapped = go(tmp_path, HAPPY, live=False)
    assert res.status == "dry_run_stopped" and dev.taps == [] and dev.backs == 0


def test_ensure_home_from_the_alliance_help_screen_uses_back_only(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("ensure_home looked for an X / back arrow on the Alliance Help screen")
    monkeypatch.setattr(screens, "find_dialog_close_x", boom)
    monkeypatch.setattr(screens, "find_back_arrow", boom)
    for name in NATIVE:
        cfg = config_from_dict({}, root=tmp_path)
        dev = FakeDevice([img(name), img("home")], advance_on_tap=True)
        gate = TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                       gem_check=lambda i, b: False, shots_dir=tmp_path / "gate", rng=random.Random(1))
        ctx = Context(device=dev, gate=gate, config=cfg, state=State(), log=logging.getLogger("t"), live=True,
                      now=lambda: T0, sleep=lambda s: None, rng=random.Random(2))
        navigation.ensure_home(ctx)
        assert dev.taps == [] and dev.backs == 1


# ------------------------------------------------------------------ config


def test_alliance_help_ships_off_with_the_agreed_defaults():
    d = config_from_dict({}).tasks.alliance_help
    assert (d.enabled, d.interval_hours, d.max_claims_per_day) == (False, 3, 6)
    s = load_config(ROOT / "config.yml").tasks.alliance_help
    assert (s.enabled, s.interval_hours, s.max_claims_per_day) == (False, 3, 6)


def test_alliance_help_is_registered_only_when_enabled():
    assert not [t for t in build_tasks(config_from_dict({})) if t.name == "alliance_help"]
    on = config_from_dict({"tasks": {"alliance_help": {"enabled": True}}})
    assert [t.name for t in build_tasks(on) if t.name == "alliance_help"] == ["alliance_help"]
