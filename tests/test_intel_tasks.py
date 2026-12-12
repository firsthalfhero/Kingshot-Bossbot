"""intel_survey, intel_pin_look and intel_deploy (all OFF, none run on the real game).

The survey and the pin look replay marker frames through the real TapGate (as test_reward_collectors does).
The deploy flow has no capture of its screens at all, so it runs on a fake device and SYNTHETIC screen fields:
a scripted reader maps a frame marker to ScreenFields. Its taps go through a recording gate (the real
TapGate would refuse the deploy and march button names, which are deliberately not allowlisted; a separate
test proves that)."""
import logging
import random
from datetime import timedelta

import pytest

from ksbot import intel_deploy as D
from ksbot.config import ConfigError, config_from_dict, load_config
from ksbot.device import FakeDevice, TapGate, TapOutcome
from ksbot.model import Target
from ksbot.rewards import intel_pins as IP
from ksbot.safety import NAV_TARGETS, Budget
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.tasks import build_tasks
from ksbot.tasks import reward_collector as RC
from ksbot.tasks import reward_survey as RS
from ksbot.tasks.base import Context
from ksbot.tasks.intel_deploy import IntelDeployTask
from ksbot.tasks.intel_survey import IntelPinLookTask, IntelSurveyTask
from test_reward_collectors import (HOME, INTEL, POPUP, SCREEN_OF, WORLD, rewards_intel, rewards_quests,  # noqa: F401
                                    rewards_storehouse, world)
from test_rewards import T0, marked, mk

INFO, INFO_BAD, DEPLOYSCR, DEPLOYSCR_NOBTN, MARCHSCR, MAP_NO_MARCH = 100, 101, 102, 103, 104, 105
for m in (INFO, INFO_BAD, DEPLOYSCR, DEPLOYSCR_NOBTN, MARCHSCR):
    SCREEN_OF[m] = Screen.UNKNOWN  # no recognised screen: the info / deploy / march screens are unseen
SCREEN_OF[MAP_NO_MARCH] = Screen.INTEL_MISSION
BOX = (100, 100, 40, 30)


def tgt(frame, name):
    return Target("nav", name, BOX, frame.id)


def pin(frame, n, glyph="bear", **kw):
    return D.PinView(Target("nav", "intel_pin", (50 * n, 300, 40, 32), frame.id), glyph, **kw)


class Script:
    """A ScreenReader over marker frames. `stamina`, `pins`, `march_active`, `assessment` are the knobs."""

    def __init__(self, *, stamina=100, glyphs=("bear",), march_active=None, assessment="You are quite likely to prevail.",
                 march_return=timedelta(minutes=20), **pin_kw):
        self.stamina, self.glyphs, self.march_active = stamina, glyphs, march_active
        self.assessment, self.march_return, self.pin_kw = assessment, march_return, pin_kw

    def read(self, frame):
        m = mk(frame)
        if m in (INTEL, MAP_NO_MARCH):
            pins = tuple(pin(frame, i + 1, g, **self.pin_kw) for i, g in enumerate(self.glyphs))
            return D.ScreenFields(D.Kind.INTEL_MAP, stamina=self.stamina, march_active=self.march_active, pins=pins)
        if m == INFO:
            return D.ScreenFields(D.Kind.MISSION_INFO, assessment=self.assessment,
                                  deploy_button=tgt(frame, D.BTN_DEPLOY))
        if m == INFO_BAD:
            return D.ScreenFields(D.Kind.MISSION_INFO, assessment=self.assessment)
        if m == DEPLOYSCR:
            return D.ScreenFields(D.Kind.DEPLOY, march_button=tgt(frame, D.BTN_MARCH))
        if m == DEPLOYSCR_NOBTN:
            return D.ScreenFields(D.Kind.DEPLOY)
        if m == MARCHSCR:
            return D.ScreenFields(D.Kind.MARCH, march_return=self.march_return)
        return D.ScreenFields(D.Kind.UNKNOWN)


class RecGate:
    """Records every tap and BACK and advances the fake device; refuses nothing."""

    def __init__(self, dev):
        self.dev, self.names, self.backs = dev, [], 0

    def tap(self, target, *, reason):
        self.names.append(target.name)
        self.dev._send_tap(1, 1)
        return TapOutcome(True, False, None, (1, 1))

    def back(self, *, reason):
        self.backs += 1
        self.dev._send_back()
        return TapOutcome(True, False, None, None)


def ctx_for(tmp_path, frames, *, state=None, cfg_extra=None, gate="rec", task_name="intel_deploy"):
    cfg = config_from_dict({"tasks": {task_name: {"enabled": True, **(cfg_extra or {})}},
                            "paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)
    dev = FakeDevice([marked(m) for m in frames], advance_on_tap=True)
    g = RecGate(dev) if gate == "rec" else TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                                                    gem_check=lambda i, b: False, shots_dir=tmp_path / "gate",
                                                    rng=random.Random(1))
    names = []
    if gate != "rec":
        real = g.tap
        g.tap = lambda t, **k: (names.append(t.name), real(t, **k))[1]
    ctx = Context(device=dev, gate=g, config=cfg, state=state or State(), log=logging.getLogger("t"),
                  live=True, now=lambda: T0, sleep=lambda s: None, rng=random.Random(2))
    return cfg, ctx, dev, g, (g.names if gate == "rec" else names)


@pytest.fixture
def intel_screen(monkeypatch):
    monkeypatch.setattr(IP, "parse_intel_screen", lambda f: IP.IntelScreen(
        timedelta(minutes=5), 343, (16, 70),
        (IP.IntelPin("blue", (100, 300, 70, 97), occluded=False, done=False),
         IP.IntelPin("purple", (300, 300, 72, 84), occluded=False, done=False),
         IP.IntelPin("blue", (500, 300, 71, 97), occluded=True, done=False))) if SCREEN_OF[mk(f)] is Screen.INTEL_MISSION else None)


def shots(tmp_path, part=""):
    return sorted(p.name for p in (tmp_path / "shots").glob(f"collector-*{part}*.png"))


def utc_day():
    return T0.astimezone(RC.timezone.utc).date()


# ------------------------------------------------------------------ everything ships off
def test_every_new_task_is_off_in_the_shipped_config_and_deploy_is_locked_twice():
    cfg = load_config(safety_root() / "config.yml")
    for n in ("intel_survey", "intel_pin_look", "intel_deploy"):
        assert getattr(cfg.tasks, n).enabled is False, n
    assert cfg.tasks.intel_deploy.intel_deploy_enabled is False
    assert D.INTEL_DEPLOY_ENABLED is False
    assert not D.deploy_allowed(cfg.tasks.intel_deploy)
    assert [t.name for t in build_tasks(cfg) if t.name.startswith("intel")] == []


def safety_root():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent


def test_defaults_are_off_and_conservative():
    c = config_from_dict({}).tasks
    assert not c.intel_survey.enabled and not c.intel_pin_look.enabled and not c.intel_deploy.enabled
    assert c.intel_deploy.intel_deploy_enabled is False and c.intel_deploy.stamina_floor >= 50
    assert c.intel_deploy.max_deploys_per_day <= 3
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"intel_deploy": {"stamina_floor": -1}}})


# ------------------------------------------------------------------ the read-only survey
def test_survey_reads_and_saves_a_shot_and_taps_only_navigation(world, intel_screen, tmp_path):
    cfg, ctx, dev, g, names = ctx_for(tmp_path, [HOME, WORLD, INTEL, HOME], gate="real", task_name="intel_survey")
    res = IntelSurveyTask(cfg).run(ctx)
    assert res.status == "ok", res.notes
    assert names == ["world_button", "intel_compass", "back_arrow"] and dev.backs == 0
    assert "3 pins (2 blue, 1 purple, 0 done, 1 partly covered)" in res.notes and "top_right_counter=343" in res.notes
    assert shots(tmp_path, "intel-mission")


def test_survey_cannot_tap_a_pin_or_a_button():
    cls = IntelSurveyTask
    assert "intel_pin" not in cls.NAV and not cls.BUTTONS
    gate = RC.CollectorGate(type("G", (), {"tap": lambda s, t, reason: pytest.fail("reached the gate")})(),
                            cls.NAV, cls.BUTTONS, cls.LEAVE)
    for t in (Target("nav", "intel_pin", BOX, 1), Target("button", "Claim All", BOX, 1, ("Claim All",)),
              Target("nav", D.BTN_DEPLOY, BOX, 1)):
        assert gate.tap(t, reason="x").refused


# ------------------------------------------------------------------ one pin look
def test_pin_look_taps_one_pin_photographs_the_info_screen_and_leaves_with_back(world, intel_screen, tmp_path):
    cfg, ctx, dev, g, names = ctx_for(tmp_path, [HOME, WORLD, INTEL, POPUP, INTEL, HOME], gate="real",
                                      task_name="intel_pin_look")
    res = IntelPinLookTask(cfg).run(ctx)
    assert res.status == "ok", res.notes
    assert names == ["world_button", "intel_compass", "intel_pin", "back_arrow"]  # then home; no other tap
    assert dev.backs == 1  # the info screen is left with BACK
    assert shots(tmp_path, "pin-info") and shots(tmp_path, "intel-mission")


def test_pin_look_picks_a_clear_unfinished_blue_pin():
    scr = IP.IntelScreen(None, None, None, (IP.IntelPin("purple", (1, 1, 1, 1), occluded=False, done=False),
                                            IP.IntelPin("blue", (2, 2, 1, 1), occluded=False, done=True),
                                            IP.IntelPin("blue", (3, 3, 1, 1), occluded=True, done=False),
                                            IP.IntelPin("blue", (4, 4, 1, 1), occluded=False, done=False)))
    assert IntelPinLookTask.choose(scr).box == (4, 4, 1, 1)
    assert IntelPinLookTask.choose(IP.IntelScreen(None, None, None, scr.pins[1:3])) is None


def test_pin_look_taps_nothing_on_the_info_screen_if_the_screen_does_not_change(world, intel_screen, tmp_path):
    cfg, ctx, dev, g, names = ctx_for(tmp_path, [HOME, WORLD, INTEL, INTEL, HOME], gate="real",
                                      task_name="intel_pin_look")
    # (tap on the pin leaves the Intel screen up: nothing else is tapped, a shot is saved, home again)
    res = IntelPinLookTask(cfg).run(ctx)
    assert res.status == "skipped" and shots(tmp_path, "intel-pin-no-change")
    assert names.count("intel_pin") == 1 and set(names) <= {"world_button", "intel_compass", "intel_pin", "back_arrow"}


def test_intel_pin_is_proposed_in_the_allowlist_and_only_the_two_tasks_build_it():
    assert "intel_pin" in NAV_TARGETS
    src = (safety_root() / "ksbot" / "safety.py").read_text(encoding="utf-8")
    assert "PROPOSED, needs the User's approval" in src.split('"intel_pin"')[0].rsplit("\n", 6)[-1] + src[
        src.index("PROPOSED") : src.index("PROPOSED") + 80]
    assert "intel_pin" not in (RS.SURVEY_NAV | RS.LEAVE_NAV)
    for cls in (rewards_intel.RewardsIntelTask, rewards_quests.RewardsQuestsTask, rewards_storehouse.RewardsStorehouseTask,
                IntelSurveyTask):
        assert "intel_pin" not in cls.NAV | cls.LEAVE
    assert "intel_pin" in IntelPinLookTask.NAV and "intel_pin" in IntelDeployTask.NAV


def test_deploy_and_march_buttons_are_not_allowlisted_so_the_real_gate_refuses_them(tmp_path):
    dev = FakeDevice([marked(INTEL)])
    gate = TapGate(dev, live=True, stop_file=tmp_path / "STOP", budget=Budget(100, 1000),
                   gem_check=lambda i, b: False, shots_dir=tmp_path / "g", rng=random.Random(1))
    frame = dev.screenshot()
    for name in (D.BTN_DEPLOY, D.BTN_MARCH):
        assert name not in NAV_TARGETS
        assert gate.tap(Target("nav", name, BOX, frame.id), reason="x").refused
        assert gate.tap(Target("button", name, BOX, frame.id, ("Deploy",)), reason="x").refused
    assert dev.taps == []


# ------------------------------------------------------------------ the deploy flow (synthetic fields)
ON = {"intel_deploy_enabled": True}
FULL = [HOME, WORLD, INTEL, INFO, DEPLOYSCR, MARCHSCR, INTEL, HOME]


def deploy(tmp_path, frames, reader, *, state=None, extra=None, locks_open=True, monkeypatch=None):
    if locks_open:
        monkeypatch.setattr(D, "INTEL_DEPLOY_ENABLED", True)
    cfg, ctx, dev, g, names = ctx_for(tmp_path, frames, state=state, cfg_extra={**ON, **(extra or {})})
    return IntelDeployTask(cfg, reader), ctx, dev, g, names


def test_the_deploy_tap_is_unreachable_when_the_code_constant_is_false(world, intel_screen, tmp_path):
    task, ctx, dev, g, names = deploy(tmp_path, FULL, Script(), locks_open=False)
    res = task.run(ctx)
    assert res.status == "skipped" and "locked" in res.notes
    assert names == [] and g.backs == 0 and dev._next_id == 0  # nothing touched, not even a screenshot


def test_the_deploy_tap_is_unreachable_when_the_config_flag_is_false(world, intel_screen, tmp_path, monkeypatch):
    monkeypatch.setattr(D, "INTEL_DEPLOY_ENABLED", True)
    cfg, ctx, dev, g, names = ctx_for(tmp_path, FULL, cfg_extra={"intel_deploy_enabled": False})
    res = IntelDeployTask(cfg, Script()).run(ctx)
    assert res.status == "skipped" and names == [] and dev._next_id == 0


@pytest.mark.parametrize("constant,flag", [(False, True), (True, False), (False, False)])
def test_the_flow_itself_and_the_tap_function_check_both_locks(world, intel_screen, tmp_path, monkeypatch, constant, flag):
    monkeypatch.setattr(D, "INTEL_DEPLOY_ENABLED", constant)
    cfg, ctx, dev, g, names = ctx_for(tmp_path, FULL, cfg_extra={"intel_deploy_enabled": flag})
    run = RC.Run(IntelDeployTask(cfg), ctx, "s")
    flow = D.DeployFlow(run, Script(), ctx.config.tasks.intel_deploy)
    frame = dev.screenshot()
    out = flow.run_once(frame)
    assert out.outcome == "disabled" and names == []
    with pytest.raises(D.DeployDisabled):
        flow._tap_deploy(tgt(frame, D.BTN_DEPLOY), "x")
    assert names == []


def test_full_happy_path_deploys_exactly_once_and_records_the_march(world, intel_screen, tmp_path, monkeypatch):
    task, ctx, dev, g, names = deploy(tmp_path, FULL, Script(), monkeypatch=monkeypatch)
    res = task.run(ctx)
    assert res.status == "ok", res.notes
    assert names == ["world_button", "intel_compass", "intel_pin", D.BTN_DEPLOY, D.BTN_MARCH, "back_arrow"]
    assert names.count(D.BTN_DEPLOY) == 1
    assert ctx.state.counter(D.DEPLOY_COUNTER, utc_day()) == 1
    back = T0 + timedelta(minutes=20) + D.RETURN_MARGIN
    assert ctx.state.reward_due[D.MARCH_KEY] == back and res.next_due == back == ctx.state.reward_due["intel_deploy"]
    assert "deployed" in res.notes


def test_no_troop_selection_or_other_taps_ever(world, intel_screen, tmp_path, monkeypatch):
    task, ctx, dev, g, names = deploy(tmp_path, FULL, Script(), monkeypatch=monkeypatch)
    task.run(ctx)
    assert set(names) <= {"world_button", "intel_compass", "intel_pin", D.BTN_DEPLOY, D.BTN_MARCH, "back_arrow",
                          "world_town_button"}
    assert not task.BUTTONS and dev.swipes == [] and dev.holds == []


@pytest.mark.parametrize("text", ["You are quite likely to prevail.", "YOU ARE QUITE LIKELY TO PREVAIL",
                                  " you are  quite likely to prevail! "])
def test_the_exact_sentence_is_accepted_ignoring_case_and_punctuation(text):
    assert D.assessment_ok(D.ScreenFields(D.Kind.MISSION_INFO, assessment=text))


@pytest.mark.parametrize("text", [None, "", "You are likely to prevail", "You are quite likely to lose",
                                  "You are quite likely to prevail, but at a heavy cost",
                                  "You are almost certain to prevail", "You will be crushed", "prevail"])
def test_anything_else_is_not_deployed_and_leaves_a_shot(world, intel_screen, tmp_path, monkeypatch, text):
    frames = [HOME, WORLD, INTEL, INFO, INTEL, INFO, INTEL, INFO, INTEL, HOME]
    task, ctx, dev, g, names = deploy(tmp_path, frames, Script(assessment=text, glyphs=("bear", "tent")),
                                      monkeypatch=monkeypatch)
    res = task.run(ctx)
    assert D.BTN_DEPLOY not in names and D.MARCH_KEY not in ctx.state.reward_due
    assert shots(tmp_path, "deploy-assessment-not-ok") and g.backs >= 1
    assert ctx.state.counter(D.DEPLOY_COUNTER, utc_day()) == 0
    assert "no-pin" in res.notes  # both pins were looked at and skipped, then it gave up for this run


@pytest.mark.parametrize("glyph", ["swords", "player", "city", None])
def test_forbidden_and_unknown_pin_kinds_are_never_opened(world, intel_screen, tmp_path, monkeypatch, glyph):
    task, ctx, dev, g, names = deploy(tmp_path, [HOME, WORLD, INTEL, HOME], Script(glyphs=(glyph,)),
                                      monkeypatch=monkeypatch)
    task.run(ctx)
    assert "intel_pin" not in names and D.BTN_DEPLOY not in names


@pytest.mark.parametrize("kw", [{"done": True}, {"occluded": True}])
def test_finished_and_covered_pins_are_never_opened(world, intel_screen, tmp_path, monkeypatch, kw):
    task, ctx, dev, g, names = deploy(tmp_path, [HOME, WORLD, INTEL, HOME], Script(**kw), monkeypatch=monkeypatch)
    task.run(ctx)
    assert "intel_pin" not in names


def test_a_swords_pin_is_skipped_and_the_next_eligible_pin_is_used(world, intel_screen, tmp_path, monkeypatch):
    task, ctx, dev, g, names = deploy(tmp_path, FULL, Script(glyphs=("swords", "bear")), monkeypatch=monkeypatch)
    task.run(ctx)
    assert names.count("intel_pin") == 1 and names.count(D.BTN_DEPLOY) == 1


def test_default_reader_knows_no_glyphs_so_nothing_is_ever_eligible():
    # the real reader on a non-map frame: UNKNOWN; on a map its pins have glyph None (see test_intel_pins for the capture)
    assert D.pin_eligible(D.PinView(Target("nav", "intel_pin", BOX, 1), None)) is False
    assert D.pin_eligible(D.PinView(Target("nav", "intel_pin", BOX, 1), "bear")) is True
    assert D.pin_eligible(D.PinView(None, "bear")) is False


def test_one_march_at_a_time_waits_for_the_return_time(world, intel_screen, tmp_path, monkeypatch):
    st = State()
    st.reward_due[D.MARCH_KEY] = T0 + timedelta(minutes=10)
    task, ctx, dev, g, names = deploy(tmp_path, [HOME, WORLD, INTEL, HOME], Script(), state=st, monkeypatch=monkeypatch)
    res = task.run(ctx)
    assert "intel_pin" not in names and D.BTN_DEPLOY not in names
    assert res.next_due == T0 + timedelta(minutes=10) and res.status == "ok" and "waiting" in res.notes


@pytest.mark.parametrize("active", [True, None])
def test_after_the_return_time_a_march_that_is_still_out_or_unreadable_keeps_waiting(world, intel_screen, tmp_path,
                                                                                    monkeypatch, active):
    st = State()
    st.reward_due[D.MARCH_KEY] = T0 - timedelta(minutes=1)
    task, ctx, dev, g, names = deploy(tmp_path, [HOME, WORLD, INTEL, HOME], Script(march_active=active), state=st,
                                      monkeypatch=monkeypatch)
    res = task.run(ctx)
    assert "intel_pin" not in names
    assert ctx.state.reward_due[D.MARCH_KEY] == T0 + timedelta(minutes=30) == res.next_due


def test_after_the_return_time_a_confirmed_free_slot_allows_the_next_deploy(world, intel_screen, tmp_path, monkeypatch):
    st = State()
    st.reward_due[D.MARCH_KEY] = T0 - timedelta(minutes=1)
    task, ctx, dev, g, names = deploy(tmp_path, FULL, Script(march_active=False), state=st, monkeypatch=monkeypatch)
    task.run(ctx)
    assert names.count(D.BTN_DEPLOY) == 1
    assert ctx.state.reward_due[D.MARCH_KEY] > T0  # the new march


@pytest.mark.parametrize("stamina,deploys", [(59, False), (60, True), (None, False), (500, True)])
def test_stamina_floor_with_the_default_cost(world, intel_screen, tmp_path, monkeypatch, stamina, deploys):
    task, ctx, dev, g, names = deploy(tmp_path, FULL, Script(stamina=stamina), monkeypatch=monkeypatch)
    res = task.run(ctx)
    assert (D.BTN_DEPLOY in names) is deploys and (stamina is None or deploys or res.next_due is not None)


def test_the_daily_cap_stops_the_flow(world, intel_screen, tmp_path, monkeypatch):
    st = State()
    st.bump(D.DEPLOY_COUNTER, utc_day(), 3)
    task, ctx, dev, g, names = deploy(tmp_path, [HOME, WORLD, INTEL, HOME], Script(), state=st, monkeypatch=monkeypatch)
    res = task.run(ctx)
    assert "intel_pin" not in names and "deploys today" in res.notes


def test_a_deploy_screen_without_a_march_button_still_records_the_march(world, intel_screen, tmp_path, monkeypatch):
    frames = [HOME, WORLD, INTEL, INFO, DEPLOYSCR_NOBTN, INTEL, HOME]
    task, ctx, dev, g, names = deploy(tmp_path, frames, Script(), monkeypatch=monkeypatch)
    task.run(ctx)
    assert D.BTN_MARCH not in names and shots(tmp_path, "deploy-no-march-button")
    assert ctx.state.reward_due[D.MARCH_KEY] == T0 + timedelta(minutes=30)  # unknown return: conservative wait


def test_a_mission_info_without_a_deploy_button_is_left_with_back(world, intel_screen, tmp_path, monkeypatch):
    frames = [HOME, WORLD, INTEL, INFO_BAD, INTEL, HOME]
    task, ctx, dev, g, names = deploy(tmp_path, frames, Script(), monkeypatch=monkeypatch)
    task.run(ctx)
    assert D.BTN_DEPLOY not in names and shots(tmp_path, "deploy-no-button") and g.backs == 1


def test_an_unrecognised_screen_after_the_pin_tap_is_left_with_back_only(world, intel_screen, tmp_path, monkeypatch):
    frames = [HOME, WORLD, INTEL, POPUP, INTEL, HOME]
    task, ctx, dev, g, names = deploy(tmp_path, frames, Script(), monkeypatch=monkeypatch)
    task.run(ctx)
    assert D.BTN_DEPLOY not in names and g.backs == 1 and shots(tmp_path, "deploy-info-unread")


def test_the_real_gate_would_refuse_the_deploy_tap_even_with_both_locks_open(world, intel_screen, tmp_path, monkeypatch):
    monkeypatch.setattr(D, "INTEL_DEPLOY_ENABLED", True)
    cfg, ctx, dev, g, names = ctx_for(tmp_path, FULL, cfg_extra=ON, gate="real")
    # the Script's targets are nav names the production allowlist does not contain
    res = IntelDeployTask(cfg, Script()).run(ctx)
    assert D.BTN_DEPLOY in names and names.count(D.BTN_DEPLOY) == 1
    assert ctx.state.counter(D.DEPLOY_COUNTER, utc_day()) == 0 and D.MARCH_KEY not in ctx.state.reward_due
    assert not any(t == (1, 1) for t in dev.taps)
