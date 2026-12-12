"""Reward collectors (goal 3, Stage 2) on a scripted fake device. Where there is no native capture
the screens are synthetic (marked blank frames with patched finders and parsers, or synthetic OCR
tokens). The claim names are in the production allowlists (approved by the User 2026-12-09); the gate
tests below prove the deny rules and the gem check still refuse a claim that shows a price or a gem."""
import logging
import random
from datetime import timedelta, timezone

import cv2
import numpy as np
import pytest

from ksbot import device as device_mod
from ksbot import navigation, screens
from ksbot.config import ConfigError, config_from_dict, load_config
from ksbot.device import FakeDevice, TapGate, TapOutcome
from ksbot.model import Target
from ksbot.rewards import parsers as P
from ksbot.rewards import private
from ksbot.safety import BUTTON_ALLOWLIST, NAV_TARGETS, Budget
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.tasks import build_tasks
from ksbot.tasks import reward_collector as RC
from ksbot.tasks import reward_survey as RS
from ksbot.tasks import rewards_daily_panel as DP
from ksbot.tasks import rewards_intel, rewards_quests, rewards_storehouse
from ksbot.tasks.base import Context
from ksbot.vision import OcrToken
from test_rewards import (PANEL_DAILY, QUEST_DAILY, T0, blank_frame, fake_tokens, marked, mk, nav_t,
                          panel_frame, tok)

CLAIM_BUTTONS = {"Claim", "Claim All", "Free"}
CLAIM_NAV = {"my_rewards_claim", "storehouse_bubble"}
WORLD_NAV = {"world_button"}  # User-approved 2026-12-11, rewards_intel only
BOX = (100, 100, 60, 60)
(HOME, HOME_B, PANEL, DAILY, DAILY_DONE, DAILY_RECRUIT, QUEST_D, QUEST_D2, QUEST_G, QUEST_G2, WORLD,
 INTEL, INTEL_LOCKED, INTEL_DONE, INTEL_AMBIG, RECRUIT, RECRUIT_PAID, RECRUIT_NUM, POPUP, CHOOSE,
 UNKNOWN, DAILY2, DAILY2B) = (10, 11, 20, 21, 22, 23, 30, 31, 32, 33, 40, 50, 51, 52, 53, 60, 61, 62, 70, 80,
                              90, 24, 25)
SCREEN_OF = {
    HOME: Screen.HOME, HOME_B: Screen.HOME, PANEL: Screen.HOME_PANEL_OPEN, DAILY: Screen.HOME_PANEL_OPEN,
    DAILY_DONE: Screen.HOME_PANEL_OPEN, DAILY_RECRUIT: Screen.HOME_PANEL_OPEN,
    DAILY2: Screen.HOME_PANEL_OPEN, DAILY2B: Screen.HOME_PANEL_OPEN,
    QUEST_D: Screen.QUEST_WINDOW, QUEST_D2: Screen.QUEST_WINDOW, QUEST_G: Screen.QUEST_WINDOW,
    QUEST_G2: Screen.QUEST_WINDOW, WORLD: Screen.WORLD_MAP, INTEL: Screen.INTEL_MISSION,
    INTEL_LOCKED: Screen.INTEL_MISSION, INTEL_DONE: Screen.INTEL_MISSION,
    INTEL_AMBIG: Screen.INTEL_MISSION, RECRUIT: Screen.RECRUIT, RECRUIT_PAID: Screen.RECRUIT,
    RECRUIT_NUM: Screen.RECRUIT, POPUP: Screen.REWARD_POPUP, CHOOSE: Screen.HOME_PANEL_OPEN,
    UNKNOWN: Screen.UNKNOWN,
}


def finder(name, *marks):
    return lambda f: nav_t(f, name) if mk(f) in marks else None


def btn_t(frame, name, *texts):
    return Target("button", name, BOX, frame.id, tuple(texts or (name,)))


def daily_row(label, second, *, arrow=None, claim=None, tick=False, kind="other"):
    return P.DailyRow(label, kind, (label, second), None, tick, arrow, claim)


def panel_daily(f):
    m = mk(f)
    if m not in (DAILY, DAILY_DONE, DAILY_RECRUIT, CHOOSE, DAILY2, DAILY2B):
        return None
    armed = m in (DAILY, CHOOSE, DAILY2)
    online = P.DailyRow("Online Rewards", "completed", ("Online Rewards", "Completed"), None, True, None,
                        nav_t(f, "my_rewards_claim") if armed else None)
    mine = [online]
    if m in (DAILY2, DAILY2B):
        mine.append(P.DailyRow("Gourmet Feast", "completed", ("Gourmet Feast", "Complete"), None, True,
                               None, nav_t(f, "my_rewards_claim")))
    recruit = ()
    if m == DAILY_RECRUIT:
        recruit = (daily_row("Advanced", "Free", kind="free", arrow=nav_t(f, "daily_recruit_arrow")),
                   daily_row("Epic", "11:22:33", kind="timer", arrow=nav_t(f, "daily_recruit_arrow")))
    return P.PanelDaily(online, tuple(mine[1:]), recruit, tuple(mine))


def quest_window(f):
    m = mk(f)
    if m not in (QUEST_D, QUEST_D2, QUEST_G, QUEST_G2):
        return None
    armed = m in (QUEST_D, QUEST_G)
    go = P.QuestMission("Recruit 1 Hero(es) (0 / 1)", (0, 1), "Go", None)
    claim = P.QuestMission("Make 5 Contributions (5 / 5)", (5, 5), "Claim",
                           btn_t(f, "Claim") if armed else None)
    return P.QuestWindow("daily" if m in (QUEST_D, QUEST_D2) else "growth", None, 260,
                         (40, 80, 120), (go, claim), None, None, None)


def recruit_screen(f):
    m = mk(f)
    if m == RECRUIT:
        return P.RecruitScreen(("Free",), btn_t(f, "Free"))
    if m == RECRUIT_NUM:
        return P.RecruitScreen(("Free", "x10"), btn_t(f, "Free", "Free", "x10"))
    if m == RECRUIT_PAID:
        return P.RecruitScreen(("300",), None)
    return None


def intel(f):
    m = mk(f)
    if m == INTEL:
        return P.IntelMission(None, btn_t(f, "Claim All"), False, None)
    if m == INTEL_AMBIG:
        return P.IntelMission(None, btn_t(f, "Claim All", "Claim All", "x2"), False, None)
    if m in (INTEL_LOCKED, INTEL_DONE):
        return P.IntelMission(None, btn_t(f, "Claim All"), True, None)
    return None


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(private, "template", lambda name: np.zeros((8, 8), np.uint8))  # "cut" everywhere
    monkeypatch.setattr(screens, "identify", lambda f: SCREEN_OF[mk(f)])
    monkeypatch.setattr(RC, "ocr", lambda image: [OcrToken("Choose one", (10, 10, 100, 30), 0.9)]
                        if int(image[0, 0, 0]) == CHOOSE else [])
    monkeypatch.setattr(screens, "find_panel_open_tab", finder("panel_open_tab", HOME))
    monkeypatch.setattr(screens, "find_panel_close_tab",
                        finder("panel_close_tab", PANEL, DAILY, DAILY_DONE, DAILY_RECRUIT, CHOOSE,
                               DAILY2, DAILY2B))
    monkeypatch.setattr(screens, "find_town_tab", finder("panel_town_tab", PANEL, DAILY_RECRUIT))
    monkeypatch.setattr(screens, "find_back_arrow",
                        finder("back_arrow", INTEL, INTEL_LOCKED, INTEL_DONE, INTEL_AMBIG, RECRUIT,
                               RECRUIT_PAID, RECRUIT_NUM))
    monkeypatch.setattr(screens, "find_dialog_close_x",
                        finder("dialog_close_x", QUEST_D, QUEST_D2, QUEST_G, QUEST_G2))
    monkeypatch.setattr(screens, "find_world_town_button", finder("world_town_button", WORLD))
    monkeypatch.setattr(P, "find_panel_daily_tab", finder("panel_daily_tab", PANEL))
    monkeypatch.setattr(P, "find_quest_scroll", finder("quest_scroll", HOME))
    monkeypatch.setattr(P, "find_quest_tab", lambda f, tab: nav_t(f, f"quest_tab_{tab}")
                        if SCREEN_OF[mk(f)] is Screen.QUEST_WINDOW else None)
    monkeypatch.setattr(screens, "find_world_button", finder("world_button", HOME))
    monkeypatch.setattr(P, "find_intel_compass", finder("intel_compass", WORLD))
    monkeypatch.setattr(P, "find_storehouse_bubble",
                        lambda f: nav_t(f, "storehouse_bubble") if mk(f) == HOME_B else None)
    monkeypatch.setattr(P, "parse_panel_daily", panel_daily)
    monkeypatch.setattr(P, "parse_quest_window", quest_window)
    monkeypatch.setattr(P, "parse_recruit_screen", recruit_screen)
    monkeypatch.setattr(P, "parse_intel_mission", intel)


@pytest.fixture
def allowed():
    """Kept for the happy-path tests: the claim names are in the production allowlists now."""
    assert CLAIM_BUTTONS <= BUTTON_ALLOWLIST and CLAIM_NAV <= NAV_TARGETS


def go(tmp_path, task_cls, frames, *, live=True, tasks=None, state=None):
    cfg = config_from_dict({"tasks": {task_cls.name: {"enabled": True, **(tasks or {})}},
                            "paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)
    dev = FakeDevice([marked(m) for m in frames], advance_on_tap=True)
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=lambda img, box: False, shots_dir=tmp_path / "gate", rng=random.Random(1))
    names = []
    real = gate.tap
    gate.tap = lambda t, **k: (names.append(t.name), real(t, **k))[1]
    ctx = Context(device=dev, gate=gate, config=cfg, state=state or State(), log=logging.getLogger("t"),
                  live=live, now=lambda: T0, sleep=lambda s: None, rng=random.Random(2))
    task = task_cls(cfg)
    return task, task.run(ctx), ctx, dev, names


def shots(tmp_path, part=""):
    return sorted(p.name for p in (tmp_path / "shots").glob(f"collector-*{part}*.png"))


def utc_day():
    return T0.astimezone(timezone.utc).date()


def midnight_due():
    return RC.next_midnight_utc(T0)


# ------------------------------------------------------------------ A: daily panel
ONLINE = [HOME, PANEL, DAILY, POPUP, DAILY_DONE, HOME]


def test_my_rewards_claimed_and_verified(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, ONLINE)
    assert res.status == "ok" and "claimed 1" in res.notes and "not verified" not in res.notes
    assert names == ["panel_open_tab", "panel_daily_tab", "my_rewards_claim", "panel_close_tab"]
    assert dev.backs == 1  # the Rewards popup is dismissed with BACK, never a tap
    assert ctx.state.counter("rewards_daily_panel_claims", utc_day()) == 1
    assert ctx.state.reward_due["rewards_daily_panel"] <= midnight_due()
    assert res.next_due == ctx.state.reward_due["rewards_daily_panel"]


MULTI = [HOME, PANEL, DAILY2, POPUP, DAILY2B, POPUP, DAILY_DONE, HOME]


def test_every_my_rewards_row_is_claimed_one_at_a_time_with_a_re_read_between(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, MULTI)
    assert res.status == "ok" and "claimed 2" in res.notes and "not verified" not in res.notes
    assert names == ["panel_open_tab", "panel_daily_tab", "my_rewards_claim", "my_rewards_claim",
                     "panel_close_tab"]
    assert "Online Rewards claimed" in res.notes and "Gourmet Feast claimed" in res.notes
    assert dev.backs == 2  # a Rewards popup after each claim, closed with BACK only
    assert ctx.state.counter("rewards_daily_panel_claims", utc_day()) == 2


def test_a_row_whose_tick_stays_is_not_tapped_twice(world, allowed, tmp_path):
    # the tick of the first row is still there after the claim: the run moves on, never re-taps that row
    frames = [HOME, PANEL, DAILY2, POPUP, DAILY2, POPUP, DAILY_DONE, HOME]
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, frames)
    assert names.count("my_rewards_claim") == 2 and "not verified" in res.notes
    assert shots(tmp_path, "daily-not-verified")  # evidence for the next live run


def test_the_cap_counts_every_my_rewards_claim(world, allowed, tmp_path):
    st = State()
    st.bump("rewards_daily_panel_claims", utc_day(), 4)
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, MULTI, state=st)
    assert names.count("my_rewards_claim") == 1 and "cap" in res.notes
    assert ctx.state.counter("rewards_daily_panel_claims", utc_day()) == 5


def test_nothing_to_claim_taps_no_claim(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, [HOME, PANEL, DAILY_DONE, HOME])
    assert res.status == "ok" and "nothing to claim" in res.notes
    assert not set(names) & (CLAIM_BUTTONS | CLAIM_NAV)


def test_unrecognised_daily_tab_means_no_claim_and_a_shot(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, [HOME, PANEL, PANEL, PANEL, HOME])
    assert res.status == "skipped" and not set(names) & (CLAIM_BUTTONS | CLAIM_NAV)
    assert shots(tmp_path, "unrecognised")


def test_cap_reached_means_no_claim_and_waits_for_the_reset(world, allowed, tmp_path):
    st = State()
    st.bump("rewards_daily_panel_claims", utc_day(), 5)
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, ONLINE, state=st)
    assert res.status == "skipped" and "cap" in res.notes
    assert "my_rewards_claim" not in names and ctx.state.reward_due["rewards_daily_panel"] == midnight_due()


def test_choose_one_means_no_claim_and_an_alert(world, allowed, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, [HOME, PANEL, CHOOSE, HOME])
    assert res.status == "skipped" and "my_rewards_claim" not in names
    assert any("choose-one" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
    assert shots(tmp_path, "choose-one")


def test_claim_refused_by_the_gem_check_is_skipped_and_not_counted(world, tmp_path, monkeypatch):
    real = device_mod.TapGate._check
    monkeypatch.setattr(device_mod.TapGate, "_check", lambda self, t: (
        "gem icon/price near target" if t.name == "my_rewards_claim" else real(self, t)))
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, ONLINE)
    assert res.status == "skipped" and "gem icon/price near target" in res.notes
    assert names.count("my_rewards_claim") == 1  # attempted once, refused by the gate
    assert ctx.state.counter("rewards_daily_panel_claims", utc_day()) == 0


def test_dry_run_stops_at_the_first_simulated_tap(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, ONLINE, live=False)
    assert res.status == "dry_run_stopped" and dev.taps == [] and names == ["panel_open_tab"]
    assert "rewards_daily_panel" not in ctx.state.reward_due


RECRUIT_RUN = [HOME, PANEL, DAILY_RECRUIT, HOME, PANEL, DAILY_RECRUIT, RECRUIT, POPUP, RECRUIT_PAID,
               HOME, PANEL, DAILY_RECRUIT, HOME, PANEL, PANEL, HOME]


def test_free_recruit_only_when_enabled(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, [HOME, PANEL, DAILY_RECRUIT, HOME])
    assert "daily_recruit_arrow" not in names and "Free" not in names  # recruit_free defaults to off


def test_free_recruit_taps_only_the_free_row_and_button_then_restores_town(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, RECRUIT_RUN,
                                    tasks={"recruit_free": True, "recruit_free_per_day": 2})
    assert res.status == "ok", res.notes
    assert names.count("daily_recruit_arrow") == 1  # Epic reads a timer, not Free: not opened
    assert names.count("Free") == 1 and "advanced free recruit claimed" in res.notes
    assert "epic recruit row reads" in res.notes and "panel_town_tab" in names
    assert shots(tmp_path, "recruit-advanced")  # evidence for the screen that has no capture


def test_free_recruit_leaves_the_result_screen_with_back_only_and_counts_the_day(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, RECRUIT_RUN,
                                    tasks={"recruit_free": True})
    # the Rewards result screen (POPUP: key-cost Recruit x1, x2 / times buttons) is only ever left by BACK
    assert dev.backs >= 1 and names.count("Free") == 1
    assert set(names) <= {"panel_open_tab", "panel_daily_tab", "daily_recruit_arrow", "Free", "panel_town_tab",
                          "panel_close_tab", "back_arrow", "dialog_close_x", "world_town_button"}
    assert ctx.state.counter(DP.RECRUIT_COUNTER, utc_day()) == 1


def test_free_recruit_is_capped_per_utc_day(world, allowed, tmp_path):
    st = State()
    st.bump(DP.RECRUIT_COUNTER, utc_day(), 1)  # the default cap of 1 is already used
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, [HOME, PANEL, DAILY_RECRUIT, HOME],
                                    tasks={"recruit_free": True}, state=st)
    assert "daily_recruit_arrow" not in names and "Free" not in names
    assert "free recruit cap of 1 per UTC day reached" in res.notes


def test_recruit_free_per_day_config():
    assert config_from_dict({}).tasks.rewards_daily_panel.recruit_free_per_day == 1
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"rewards_daily_panel": {"recruit_free_per_day": -1}}})


@pytest.mark.parametrize("screen", [RECRUIT_NUM, RECRUIT_PAID])
def test_recruit_with_a_number_or_price_is_never_tapped(world, allowed, tmp_path, screen):
    frames = [HOME, PANEL, DAILY_RECRUIT, HOME, PANEL, DAILY_RECRUIT, screen, HOME, PANEL, DAILY_RECRUIT,
              HOME, PANEL, PANEL, HOME]
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, frames, tasks={"recruit_free": True})
    assert "Free" not in names and "no unambiguous Free button" in res.notes


def test_recruit_screen_not_recognised_means_no_claim(world, allowed, tmp_path):
    frames = [HOME, PANEL, DAILY_RECRUIT, HOME, PANEL, DAILY_RECRUIT, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN,
              UNKNOWN, UNKNOWN, HOME]
    task, res, ctx, dev, names = go(tmp_path, DP.RewardsDailyPanelTask, frames, tasks={"recruit_free": True})
    assert "Free" not in names and shots(tmp_path, "recruit-advanced-unrecognised")


def test_recruit_row_and_button_helpers_fail_closed():
    row = lambda *t: P.DailyRow(t[0], "x", t, None, False, None)  # noqa: E731
    assert DP.reads_exactly_free(row("Advanced", "Free"))
    for second in ("Free x10", "300", "Free 1", "11:22:33", ""):
        assert not DP.reads_exactly_free(row("Advanced", second))
    f = Target("button", "Free", BOX, 1, ("Free",))
    assert DP.free_button_ok(f)
    assert DP.free_button_ok(Target("button", "Free", BOX, 1, ("Recruitx1", "Free")))
    assert DP.free_button_ok(Target("button", "Free", BOX, 1, ("Recruit x1", "Free")))
    for texts in (("Free", "x10"), ("Recruitx1",), ("Recruitx1", "x1"), ("Recruit x1", "Free", "x1"),
                  ("Recruit 2 times", "Free"), ("Recruitx1", "300"), ("Recruitx1", "Free", "Gems")):
        assert not DP.free_button_ok(Target("button", "Free", BOX, 1, texts))
    assert not DP.free_button_ok(Target("button", "Free", BOX, 1, ("Free", "x10")))
    assert not DP.free_button_ok(Target("button", "Free", BOX, 1, ()))
    assert not DP.free_button_ok(Target("button", "Claim", BOX, 1, ("Free",)))


# ------------------------------------------------------------------ B: quests
QUESTS = [HOME, QUEST_D, QUEST_D2, QUEST_G, QUEST_G2, HOME]


def test_quests_claims_only_claim_rows_never_go_or_chests(world, allowed, tmp_path):
    task, res, ctx, dev, names = go(tmp_path, rewards_quests.RewardsQuestsTask, QUESTS)
    assert res.status == "ok" and names == ["quest_scroll", "Claim", "quest_tab_growth", "Claim",
                                            "dialog_close_x"]
    assert "activity chests not tapped" in res.notes
    assert ctx.state.counter("rewards_quests_claims", utc_day()) == 2


def test_quests_nothing_to_claim_and_unrecognised(world, allowed, tmp_path):
    t = rewards_quests.RewardsQuestsTask
    _, res, _, _, names = go(tmp_path, t, [HOME, QUEST_D2, QUEST_G2, QUEST_G2, HOME])
    assert res.status == "ok" and "Claim" not in names
    _, res, _, _, names = go(tmp_path / "b", t, [HOME, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, HOME])
    assert res.status == "skipped" and names == ["quest_scroll"] and shots(tmp_path / "b", "unrecognised")


def test_quests_unverified_claim_stops_after_one_tap(world, allowed, tmp_path):
    _, res, _, _, names = go(tmp_path, rewards_quests.RewardsQuestsTask,
                             [HOME, QUEST_D, QUEST_D, QUEST_D, QUEST_D, QUEST_D, HOME])
    assert names.count("Claim") == 1 and "claim not verified" in res.notes


def test_quests_cap_reached(world, allowed, tmp_path):
    t = rewards_quests.RewardsQuestsTask
    st = State()
    st.bump("rewards_quests_claims", utc_day(), 12)
    _, res, _, _, names = go(tmp_path, t, QUESTS, state=st)
    assert res.status == "skipped" and "Claim" not in names


def test_quests_claim_with_a_price_on_the_button_is_refused_by_the_gate(world, tmp_path, monkeypatch):
    monkeypatch.setattr(P, "parse_quest_window", lambda f: P.QuestWindow(
        "daily", None, 260, (40, 80, 120), (P.QuestMission("Make 5 Contributions (5 / 5)", (5, 5), "Claim",
                                                           btn_t(f, "Claim", "Claim", "1,000")),),
        None, None, None) if mk(f) == QUEST_D else None)
    _, res, ctx, dev, names = go(tmp_path, rewards_quests.RewardsQuestsTask, [HOME, QUEST_D, HOME])
    assert res.status == "skipped" and "price-like token" in res.notes
    assert ctx.state.counter("rewards_quests_claims", utc_day()) == 0 and "Claim" in names


# ------------------------------------------------------------------ C: intel
INTEL_RUN = [HOME, WORLD, INTEL, POPUP, INTEL_DONE, WORLD, HOME]


def test_intel_claim_all_when_armed_via_the_world_route_and_back_home(world, allowed, tmp_path):
    _, res, ctx, dev, names = go(tmp_path, rewards_intel.RewardsIntelTask, INTEL_RUN)
    assert res.status == "ok" and "claimed 1" in res.notes and "not verified" not in res.notes
    # World button -> compass on the map -> Claim All (popup closed by BACK) -> back arrow out of Intel
    # -> the map's Town button -> city
    assert names == ["world_button", "intel_compass", "Claim All", "back_arrow", "world_town_button"]
    assert dev.backs == 1 and dev.taps and mk(dev.last_frame) == HOME
    assert rewards_intel.RewardsIntelTask.NAV == frozenset({"world_button", "intel_compass"})


def test_intel_unverified_claim_saves_evidence(world, allowed, tmp_path):
    frames = [HOME, WORLD, INTEL, POPUP, INTEL, INTEL, INTEL, INTEL, INTEL, INTEL, INTEL, INTEL_DONE, WORLD,
              HOME]
    _, res, _, _, names = go(tmp_path, rewards_intel.RewardsIntelTask, frames)
    assert "not verified" in res.notes and shots(tmp_path, "intel-not-verified")


def test_intel_falls_back_to_the_watchtower_bubble_when_the_world_button_is_not_read(
        world, allowed, tmp_path, monkeypatch):
    monkeypatch.setattr(screens, "find_world_button", lambda f: None)
    monkeypatch.setattr(P, "find_intel_compass", finder("intel_compass", HOME))
    _, res, ctx, dev, names = go(tmp_path, rewards_intel.RewardsIntelTask,
                                 [HOME, INTEL, POPUP, INTEL_DONE, HOME])
    assert res.status == "ok" and names == ["intel_compass", "Claim All", "back_arrow"]


def test_intel_world_route_stops_when_the_map_is_not_recognised(world, allowed, tmp_path):
    _, res, ctx, dev, names = go(tmp_path, rewards_intel.RewardsIntelTask,
                                 [HOME, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, HOME])
    assert res.status == "skipped" and names[0] == "world_button" and "intel_compass" not in names
    assert shots(tmp_path, "intel-world-unrecognised")


def test_intel_without_the_compass_on_the_map_is_skipped_and_comes_back(world, allowed, tmp_path, monkeypatch):
    monkeypatch.setattr(P, "find_intel_compass", lambda f: None)
    _, res, ctx, dev, names = go(tmp_path, rewards_intel.RewardsIntelTask, [HOME, WORLD, HOME])
    assert res.status == "skipped" and "no Intel compass" in res.notes
    assert names == ["world_button", "world_town_button"] and shots(tmp_path, "intel-no-compass")


def test_intel_locked_means_no_tap(world, allowed, tmp_path):
    _, res, ctx, dev, names = go(tmp_path, rewards_intel.RewardsIntelTask,
                                 [HOME, WORLD, INTEL_LOCKED, WORLD, HOME])
    assert res.status == "ok" and "Claim All" not in names and "locked" in res.notes


def test_intel_ambiguous_button_text_means_no_tap_and_a_shot(world, allowed, tmp_path):
    _, res, ctx, dev, names = go(tmp_path, rewards_intel.RewardsIntelTask,
                                 [HOME, WORLD, INTEL_AMBIG, WORLD, HOME])
    assert res.status == "skipped" and "Claim All" not in names and shots(tmp_path, "ambiguous")


def test_intel_not_recognised_cap_and_refusal(world, allowed, tmp_path):
    t = rewards_intel.RewardsIntelTask
    _, res, _, _, names = go(tmp_path, t, [HOME, WORLD, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN,
                                           UNKNOWN, HOME])
    assert res.status == "skipped" and "Claim All" not in names and shots(tmp_path, "unrecognised")
    st = State()
    st.bump("rewards_intel_claims", utc_day(), 5)
    _, res, _, _, names = go(tmp_path / "c", t, INTEL_RUN, state=st)
    assert res.status == "skipped" and "Claim All" not in names


def test_intel_without_a_world_button_or_bubble_taps_nothing(world, tmp_path, monkeypatch):
    monkeypatch.setattr(screens, "find_world_button", lambda f: None)
    monkeypatch.setattr(P, "find_intel_compass", lambda f: None)
    _, res, ctx, dev, names = go(tmp_path, rewards_intel.RewardsIntelTask, [HOME])
    assert res.status == "skipped" and "World button not read" in res.notes and names == []
    assert shots(tmp_path, "intel-no-world-button")


# ------------------------------------------------------------------ missing private template
class SpyGate:
    """A gate that records every call: a waiting collector must make none."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append(name) or TapOutcome(False, False, None, None)


class CountDevice(FakeDevice):
    shots_taken = 0

    def screenshot(self, *a, **k):
        self.shots_taken += 1
        return super().screenshot(*a, **k)


@pytest.fixture
def no_templates(monkeypatch, tmp_path):
    monkeypatch.setenv("KSBOT_PRIVATE_FIXTURES", str(tmp_path / "empty-private"))
    monkeypatch.setattr(private, "_missing", set())
    monkeypatch.setattr(private, "_cache", {})


WAITING = [(rewards_intel.RewardsIntelTask, "intel_compass_world"),
           (rewards_storehouse.RewardsStorehouseTask, "storehouse_bubble")]


def waiting_ctx(tmp_path, task_cls, state=None, live=True):
    cfg = config_from_dict({"tasks": {task_cls.name: {"enabled": True}},
                            "paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)
    dev, gate = CountDevice([marked(HOME)] * 3), SpyGate()
    ctx = Context(device=dev, gate=gate, config=cfg, state=state or State(), log=logging.getLogger("t"),
                  live=live, now=lambda: T0, sleep=lambda s: None, rng=random.Random(2))
    return task_cls(cfg), ctx, dev, gate


@pytest.mark.parametrize("task_cls,template", WAITING)
def test_missing_private_template_is_a_quiet_wait_with_zero_device_activity(
        no_templates, tmp_path, task_cls, template):
    task, ctx, dev, gate = waiting_ctx(tmp_path, task_cls)
    res = task.run(ctx)
    assert res.status == "skipped" and res.notes == f"waiting: private template {template} not cut"
    assert res.next_due == T0 + timedelta(hours=24)
    assert ctx.state.reward_due[task.name] == res.next_due
    assert gate.calls == [] and dev.shots_taken == 0 and dev.taps == [] and dev.backs == 0
    assert not (tmp_path / "shots").exists()
    assert ctx.state.last_error is None
    _, ctx2, _, _ = waiting_ctx(tmp_path, task_cls, live=False)  # dry run: due time is not stored
    assert task.run(ctx2).status == "skipped" and task.name not in ctx2.state.reward_due


def test_missing_template_warns_once_per_name_per_process(no_templates, tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    for task_cls, _ in WAITING:
        for _ in range(3):
            task, ctx, _, _ = waiting_ctx(tmp_path, task_cls)
            task.run(ctx)
    frame = CountDevice([marked(HOME)]).screenshot()
    for _ in range(3):
        P.find_intel_compass(frame)
        P.find_storehouse_bubble(frame)
        P.city_bubbles(frame)
    warned = [r.getMessage() for r in caplog.records
              if r.levelno >= logging.WARNING and "private template" in r.getMessage()]
    for name in ("intel_compass_world", "storehouse_bubble"):
        assert sum(f"private template {name} not found" in m for m in warned) == 1, warned
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING
                and "private template" not in r.getMessage()]


@pytest.mark.parametrize("task_cls,template", WAITING)
def test_runner_records_a_waiting_collector_as_skipped_not_failed(no_templates, tmp_path, task_cls,
                                                                  template):
    from ksbot.runner import Runner
    cfg = config_from_dict({"tasks": {task_cls.name: {"enabled": True}}}, root=tmp_path)
    dev, gate, state = CountDevice([marked(HOME)] * 3), SpyGate(), State()
    r = Runner(cfg, dev, gate, [], state, screens=screens, live=True, now=lambda: T0,
               sleep=lambda s: None, rng=random.Random(1))
    r._run_task(task_cls(cfg), r._context())
    rec = state.tasks[task_cls.name]
    assert rec.last_result == "skipped" and rec.consecutive_failures == 0 and template in rec.last_note
    assert state.last_error is None and r._result_due[task_cls.name] == T0 + timedelta(hours=24)
    assert gate.calls == [] and dev.shots_taken == 0


# ------------------------------------------------------------------ D: storehouse
def with_template(monkeypatch):
    monkeypatch.setattr(private, "template", lambda name: np.zeros((8, 8), np.uint8))


def test_storehouse_bubble_collected_and_gone(world, allowed, tmp_path, monkeypatch):
    with_template(monkeypatch)
    _, res, ctx, dev, names = go(tmp_path, rewards_storehouse.RewardsStorehouseTask,
                                 [HOME_B, POPUP, HOME])
    assert res.status == "ok" and names == ["storehouse_bubble"] and "not verified" not in res.notes


def test_storehouse_nothing_missing_template_and_dry_run(world, allowed, tmp_path, monkeypatch):
    t = rewards_storehouse.RewardsStorehouseTask
    monkeypatch.setattr(private, "template", lambda name: None)  # not cut
    _, res, ctx, dev, names = go(tmp_path, t, [HOME])
    assert res.status == "skipped" and "waiting" in res.notes and names == []
    with_template(monkeypatch)
    _, res, _, _, names = go(tmp_path / "b", t, [HOME])
    assert res.status == "ok" and names == [] and "nothing to claim" in res.notes
    _, res, ctx, dev, names = go(tmp_path / "c", t, [HOME_B, POPUP, HOME], live=False)
    assert res.status == "dry_run_stopped" and dev.taps == []


def test_storehouse_cap_and_refusal(world, tmp_path, monkeypatch, allowed):
    with_template(monkeypatch)
    t = rewards_storehouse.RewardsStorehouseTask
    st = State()
    st.bump("rewards_storehouse_claims", utc_day(), 5)
    _, res, _, _, names = go(tmp_path, t, [HOME_B, POPUP, HOME], state=st)
    assert res.status == "skipped" and names == []


# ------------------------------------------------------------------ gate wrappers and allowlists
def make_gate(tmp_path, *, live=False, gem=False):
    dev = FakeDevice([marked(HOME)])
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=lambda img, box: gem, shots_dir=tmp_path / "gate", rng=random.Random(1))
    return dev, gate, dev.screenshot()


@pytest.mark.parametrize("name", sorted(CLAIM_BUTTONS))
def test_approved_buttons_pass_the_gate_when_clean(tmp_path, name):
    dev, gate, f = make_gate(tmp_path)
    out = gate.tap(Target("button", name, BOX, f.id, (name,)), reason="t")
    assert out.refused is None and out.simulated  # dry run: allowed, not sent
    assert dev.taps == []


@pytest.mark.parametrize("name", sorted(CLAIM_NAV))
def test_approved_nav_targets_pass_the_gate_when_clean(tmp_path, name):
    dev, gate, f = make_gate(tmp_path)
    out = gate.tap(Target("nav", name, BOX, f.id), reason="t")
    assert out.refused is None and out.simulated


@pytest.mark.parametrize("name", ["quest_chest", "online_reward_claim"])
def test_quest_chest_and_the_retired_online_tick_name_are_refused_as_unknown_nav(tmp_path, name):
    assert name not in NAV_TARGETS
    dev, gate, f = make_gate(tmp_path)
    out = gate.tap(Target("nav", name, BOX, f.id), reason="t")
    assert out.refused and "unknown" in out.refused


def test_world_button_is_allowlisted_clean_and_checked_like_any_nav_target(tmp_path):
    assert "world_button" in NAV_TARGETS
    assert not {"world_button"} & (device_mod.GEM_EXEMPT_NAV_TARGETS | device_mod.TIGHT_GEM_NAV_TARGETS)
    dev, gate, f = make_gate(tmp_path)
    assert gate.tap(Target("nav", "world_button", BOX, f.id, ("World",)), reason="t").refused is None
    for texts in (("World", "1,000"), ("Shop", "Buy")):
        assert gate.tap(Target("nav", "world_button", BOX, f.id, texts), reason="t").refused
    dev, gate, f = make_gate(tmp_path, gem=True)
    assert gate.tap(Target("nav", "world_button", BOX, f.id), reason="t").refused == "gem icon/price near target"


def test_only_rewards_intel_may_tap_world_button(tmp_path):
    dev, gate, f = make_gate(tmp_path, live=True)
    for cls in (DP.RewardsDailyPanelTask, rewards_quests.RewardsQuestsTask,
                rewards_storehouse.RewardsStorehouseTask):
        out = RC.CollectorGate(gate, cls.NAV, cls.BUTTONS).tap(Target("nav", "world_button", BOX, f.id),
                                                               reason="t")
        assert "collector whitelist" in out.refused, cls
    cls = rewards_intel.RewardsIntelTask
    assert RC.CollectorGate(gate, cls.NAV, cls.BUTTONS).tap(
        Target("nav", "world_button", BOX, f.id), reason="t").refused is None
    assert "world_button" not in RS.SURVEY_NAV | RS.LEAVE_NAV  # not in LEAVE_NAV or the survey
    for task_cls in (DP.RewardsDailyPanelTask, rewards_quests.RewardsQuestsTask,
                     rewards_storehouse.RewardsStorehouseTask):
        assert "world_button" not in task_cls.NAV


@pytest.mark.parametrize("name", sorted(CLAIM_BUTTONS))
@pytest.mark.parametrize("texts", [("100",), ("1,000",), ("Buy",), ("Gem",), ("$0.99",), ("Finish",)])
def test_a_claim_button_with_price_or_gem_text_is_still_refused(tmp_path, name, texts):
    dev, gate, f = make_gate(tmp_path)
    out = gate.tap(Target("button", name, BOX, f.id, (name, *texts)), reason="t")
    assert out.refused and ("deny word" in out.refused or "price-like" in out.refused)


@pytest.mark.parametrize("name", sorted(CLAIM_BUTTONS))
def test_a_claim_button_near_a_gem_icon_is_refused(tmp_path, name):
    dev, gate, f = make_gate(tmp_path, gem=True)
    out = gate.tap(Target("button", name, BOX, f.id, (name,)), reason="t")
    assert out.refused == "gem icon/price near target"


@pytest.mark.parametrize("name", sorted(CLAIM_NAV))
def test_approved_nav_targets_are_not_gem_exempt_and_refused_near_a_gem(tmp_path, name):
    assert not {name} & (device_mod.GEM_EXEMPT_NAV_TARGETS | device_mod.TIGHT_GEM_NAV_TARGETS)
    dev, gate, f = make_gate(tmp_path, gem=True)
    assert gate.tap(Target("nav", name, BOX, f.id), reason="t").refused == "gem icon/price near target"


@pytest.mark.parametrize("name", sorted(CLAIM_BUTTONS))
def test_the_real_gem_detector_refuses_a_claim_button_with_a_gem_beside_it(tmp_path, name):
    from ksbot.vision import gem_icon_in_region
    img = np.full((1280, 720, 3), 40, np.uint8)
    img[110:150, 165:185] = (230, 120, 20)  # blue (BGR) gem-like block in the margin right of the box
    dev = FakeDevice([img])
    gate = TapGate(dev, live=False, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=gem_icon_in_region, shots_dir=tmp_path / "gate", rng=random.Random(1))
    f = dev.screenshot()
    assert gate.tap(Target("button", name, BOX, f.id, (name,)), reason="t").refused == "gem icon/price near target"
    clean = FakeDevice([np.full((1280, 720, 3), 40, np.uint8)])
    gate2 = TapGate(clean, live=False, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                    gem_check=gem_icon_in_region, shots_dir=tmp_path / "gate2", rng=random.Random(1))
    f2 = clean.screenshot()
    assert gate2.tap(Target("button", name, BOX, f2.id, (name,)), reason="t").refused is None


@pytest.mark.parametrize("extra", ["x10", "10", "300", "Gem", "$0.99", "Free x10"])
def test_free_with_a_number_or_price_is_refused_by_the_recruit_rule(extra):
    # the exact-"Free" rule lives in the recruit parser and the collector (DP.free_button_ok)
    assert not DP.free_button_ok(Target("button", "Free", BOX, 1, ("Free", extra)))
    assert not DP.free_button_ok(Target("button", "Free", BOX, 1, (extra,)))


@pytest.mark.parametrize("cls,own", [(DP.RewardsDailyPanelTask, {"Free", "my_rewards_claim"}),
                                     (rewards_quests.RewardsQuestsTask, {"Claim"}),
                                     (rewards_intel.RewardsIntelTask, {"Claim All"}),
                                     (rewards_storehouse.RewardsStorehouseTask, {"storehouse_bubble"})])
def test_each_collector_gate_lets_through_only_its_own_claims(world, allowed, tmp_path, cls, own):
    dev = FakeDevice([marked(HOME)])
    base = TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=lambda img, box: False, shots_dir=tmp_path / "gate", rng=random.Random(1))
    g = RC.CollectorGate(base, cls.NAV, cls.BUTTONS)
    f = dev.screenshot()
    for name in CLAIM_BUTTONS:
        out = g.tap(Target("button", name, BOX, f.id, (name,)), reason="t")
        assert (out.refused is None) == (name in own), name
    for name in CLAIM_NAV | WORLD_NAV:
        out = g.tap(Target("nav", name, BOX, f.id), reason="t")
        assert (out.refused is None) == (name in own or (name in WORLD_NAV and cls is rewards_intel.RewardsIntelTask)), name
    for t in (Target("button", "Upgrade", BOX, f.id, ("Upgrade",)), Target("nav", "queue_arrow", BOX, f.id),
              Target("nav", "tech_node", BOX, f.id)):
        assert "collector whitelist" in g.tap(t, reason="t").refused
    assert g.hold(Target("nav", "furniture_upgrade", BOX, f.id), 1.0, reason="t").refused
    assert g.swipe(reason="t").refused and g.pan(100, 0, reason="t").refused


def test_survey_gate_still_refuses_every_claim_name(tmp_path):
    dev = FakeDevice([marked(HOME)])
    base = TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=lambda img, box: False, shots_dir=tmp_path / "gate", rng=random.Random(1))
    g = RS._SurveyGate(base)
    f = dev.screenshot()
    for name in CLAIM_BUTTONS:
        assert "survey whitelist" in g.tap(Target("button", name, BOX, f.id, (name,)), reason="t").refused
    for name in CLAIM_NAV:
        assert "survey whitelist" in g.tap(Target("nav", name, BOX, f.id), reason="t").refused
    assert not (RS.SURVEY_NAV | RS.LEAVE_NAV) & (CLAIM_BUTTONS | CLAIM_NAV | WORLD_NAV)


def test_collector_whitelists_hold_no_other_collectors_claim():
    sets = [DP.RewardsDailyPanelTask, rewards_quests.RewardsQuestsTask, rewards_intel.RewardsIntelTask,
            rewards_storehouse.RewardsStorehouseTask]
    claims = [(c.NAV & CLAIM_NAV) | c.BUTTONS for c in sets]
    assert sum(len(c) for c in claims) == len(set().union(*claims)) == 5  # each name has one owner
    for c in sets:
        assert not c.NAV & (RS.SURVEY_NAV - {"panel_open_tab", "panel_daily_tab", "panel_town_tab",
                                             "daily_recruit_arrow", "quest_scroll", "quest_tab_growth",
                                             "quest_tab_daily", "intel_compass"})


# ------------------------------------------------------------------ config and registry
def test_collector_config_defaults_off_and_validated():
    t = config_from_dict({}).tasks
    for n in ("rewards_daily_panel", "rewards_quests", "rewards_intel", "rewards_storehouse"):
        c = getattr(t, n)
        assert c.enabled is False and c.interval_hours == 24 and c.max_claims_per_day > 0
    assert t.rewards_daily_panel.recruit_free is False and t.rewards_quests.max_claims_per_day == 12
    for bad in ({"max_claims_per_day": -1}, {"interval_hours": 0}, {"bogus": 1}):
        with pytest.raises(ConfigError):
            config_from_dict({"tasks": {"rewards_intel": bad}})
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"rewards_storehouse": {"recruit_free": True}}})  # not its key
    assert config_from_dict({"tasks": {"rewards_daily_panel": {"recruit_free": True}}}
                            ).tasks.rewards_daily_panel.recruit_free


def test_live_config_yml_has_three_collectors_on_storehouse_off_and_recruit_off():
    from pathlib import Path
    t = load_config(Path(__file__).parent.parent / "config.yml").tasks
    for n in ("rewards_daily_panel", "rewards_quests", "rewards_intel"):
        assert getattr(t, n).enabled is True  # on 2026-12-11 (the User approved)
    assert t.rewards_storehouse.enabled is False  # redundant: the My Rewards list claims the chest
    assert t.rewards_daily_panel.recruit_free is False


def test_collectors_register_only_when_enabled():
    assert not [x for x in build_tasks(config_from_dict({})) if isinstance(x, RC.Collector)]
    on = config_from_dict({"tasks": {n: {"enabled": True} for n in
                                     ("rewards_daily_panel", "rewards_quests", "rewards_intel",
                                      "rewards_storehouse")}})
    assert sorted(x.name for x in build_tasks(on) if isinstance(x, RC.Collector)) == [
        "rewards_daily_panel", "rewards_intel", "rewards_quests", "rewards_storehouse"]


def test_cadence_waits_the_interval_but_never_past_the_next_utc_reset():
    task = rewards_intel.RewardsIntelTask(config_from_dict({"tasks": {"rewards_intel": {"interval_hours": 48}}}))
    st = State()
    assert task.next_due(st, T0) == T0
    nm = RC.next_midnight_utc(T0)
    assert nm.astimezone(timezone.utc).hour == 0 and nm.astimezone(timezone.utc).minute == 5
    assert nm - T0 < timedelta(days=1)


def test_state_round_trips_reward_due():
    s = State()
    s.reward_due["rewards_intel"] = T0
    assert State.from_dict(s.to_dict()).reward_due == {"rewards_intel": T0}


# ------------------------------------------------------------------ parsers on synthetic OCR
def test_recruit_screen_identified_by_its_title_band_only(monkeypatch):
    fake_tokens(monkeypatch, [tok("Epic Recruit", 200, 60, 300), tok("Free", 300, 1000, 100)])
    f = blank_frame()
    assert screens.identify(f) is Screen.RECRUIT
    info = P.parse_recruit_screen(f)
    assert info.free_button.kind == "button" and info.free_button.name == "Free"
    assert info.free_button.texts == ("Free",)
    fake_tokens(monkeypatch, PANEL_DAILY)  # "Recruit Heroes" header low on the side panel
    assert screens.identify(panel_frame()) is Screen.HOME_PANEL_OPEN
    fake_tokens(monkeypatch, QUEST_DAILY)  # "Recruit 1 Hero(es)" mission row
    assert screens.identify(blank_frame()) is Screen.QUEST_WINDOW


@pytest.mark.parametrize("extra", [[tok("x10", 310, 1000, 40, 20)], [tok("300", 330, 1000, 40, 20)],
                                   [tok("Gems", 310, 1000, 60, 20)], [tok("Free", 300, 1100, 100)]])
def test_recruit_free_button_fails_closed(monkeypatch, extra):
    fake_tokens(monkeypatch, [tok("Epic Recruit", 200, 60, 300), tok("Free", 300, 1000, 100), *extra])
    assert P.parse_recruit_screen(blank_frame()).free_button is None


def test_my_rewards_claim_needs_the_green_tick(monkeypatch):
    fake_tokens(monkeypatch, PANEL_DAILY)
    f = panel_frame()
    assert P.parse_panel_daily(f).online.claim is None  # completed but no tick: nothing to tap
    img = f.image.copy()
    img[340:440, 380:430] = (40, 200, 60)  # a green tick at the Online Rewards row
    ticked = type(f)(img, 2, f.taken_at)
    daily = P.parse_panel_daily(ticked)
    claim = daily.online.claim
    assert claim is not None and (claim.kind, claim.name) == ("nav", "my_rewards_claim")
    assert [r.label for r in daily.my_rewards] == ["Online Rewards", "Gourmet Feast"]


def test_a_tick_outside_the_my_rewards_section_never_gets_a_claim_target(monkeypatch):
    fake_tokens(monkeypatch, PANEL_DAILY)
    f = panel_frame()
    img = f.image.copy()
    for cy in (584, 699, 776):  # Conquer row, Advanced and Epic rows
        img[cy - 25:cy + 25, 380:430] = (40, 200, 60)
    daily = P.parse_panel_daily(type(f)(img, 2, f.taken_at))
    assert all(r.claim is None for r in daily.recruit + daily.other_rewards)
    assert all(r.label != "Rebel Conquest Idle Income" for r in daily.my_rewards)


def test_quest_claim_button_only_when_it_reads_exactly_claim(monkeypatch):
    claim_tokens = [t if t.text != "Go" or t.box[1] != 700 else tok("Claim", 600, 700, 80) for t in QUEST_DAILY]
    fake_tokens(monkeypatch, claim_tokens)
    win = P.parse_quest_window(blank_frame())
    assert [m.claim is not None for m in win.missions] == [True, False]
    assert win.missions[0].claim.name == "Claim" and win.missions[1].button == "Go"
    fake_tokens(monkeypatch, QUEST_DAILY)  # Go buttons only
    assert all(m.claim is None for m in P.parse_quest_window(blank_frame()).missions)
    fake_tokens(monkeypatch, [t if t.text != "Go" or t.box[1] != 700 else tok("Claim", 600, 700, 80)
                              for t in QUEST_DAILY] + [tok("x2", 610, 705, 30, 20)])
    assert P.parse_quest_window(blank_frame()).missions[0].claim is None  # extra text inside the button
