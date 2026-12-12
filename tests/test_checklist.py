"""The daily checklist: schema, UTC day roll-over, recording from the collectors, the status page section.
Synthetic data only (no captures, no device)."""
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ksbot import checklist as CL
from ksbot.checklist import Checklist
from ksbot.state import State
from ksbot.status import collect as C
from ksbot.status.render import render
from ksbot.tasks import alliance_help, reward_collector as RC, rewards_intel, rewards_quests, rewards_storehouse
from ksbot.rewards import parsers as P

UTC = timezone.utc
T = datetime(2026, 12, 12, 23, 59, 30, tzinfo=UTC)


# ---- schema and migration
def test_old_state_without_the_key_loads_with_an_empty_checklist(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"queue_end": {}, "tasks": {}}))
    s = State.load(tmp_path / "state.json")
    assert s.checklist.goals == {} and s.checklist.day is None
    assert s.to_dict()["checklist"]["schema_version"] == CL.SCHEMA_VERSION


def test_round_trip_keeps_unknown_keys_and_goals(tmp_path):
    raw = {"checklist": {"schema_version": 7, "day": "2026-12-12", "future": {"a": 1},
                         "goals": {"mail": {"claimed": 2, "extra_field": "x", "done": True}, "newgoal": {"claimed": 1}}}}
    (tmp_path / "state.json").write_text(json.dumps(raw))
    s = State.load(tmp_path / "state.json")
    s.save(tmp_path / "out.json")
    out = json.loads((tmp_path / "out.json").read_text())["checklist"]
    assert out["future"] == {"a": 1} and out["schema_version"] == 7
    assert out["goals"]["mail"]["extra_field"] == "x" and "newgoal" in out["goals"]


def test_garbage_checklist_is_ignored():
    assert Checklist.from_dict("nope").goals == {}
    c = Checklist.from_dict({"schema_version": "x", "goals": {"a": 3, "b": {"done": True}}, "yesterday": 5})
    assert c.schema_version == CL.SCHEMA_VERSION and list(c.goals) == ["b"] and c.yesterday is None


# ---- day roll-over at 00:00 UTC with a fake clock
def test_goals_reset_at_utc_midnight_and_yesterday_is_kept():
    c = Checklist()
    c.record("intel_claim", T, done=True, claimed_add=1, note="x")
    c.record("alliance_help", T, claimed_add=2)
    assert c.day == "2026-12-12" and c.goals["intel_claim"]["claimed"] == 1
    assert c.roll(T + timedelta(seconds=29)) is False  # still 23:59:59 UTC
    assert c.roll(T + timedelta(seconds=30)) is True  # 00:00:00 UTC
    assert c.goals == {} and c.day == "2026-12-13"
    assert c.yesterday == {"day": "2026-12-12", "done": 1, "tracked": 2}


def test_the_boundary_is_utc_not_local_time():
    aest = timezone(timedelta(hours=10))
    c = Checklist()
    c.record("mail", datetime(2026, 12, 13, 9, 59, tzinfo=aest), done=True)  # 23:59 UTC on the 12th
    assert c.day == "2026-12-12"
    c.record("mail", datetime(2026, 12, 13, 10, 0, tzinfo=aest), claimed_add=1)  # 00:00 UTC on the 13th
    assert c.day == "2026-12-13" and c.goals["mail"].get("done") is None


def test_view_of_a_stale_day_shows_a_fresh_unseen_day_without_changing_state():
    c = Checklist()
    c.record("intel_claim", T, done=True)
    v = c.view(T + timedelta(hours=1))
    assert v["day"] == "2026-12-13" and v["done"] == 0
    assert v["yesterday"]["done"] == 1
    assert c.goals  # view never mutates


def test_statuses_never_say_failed():
    c = Checklist()
    c.record("quest_activity", T, progress=40, target=100)
    c.record("intel_claim", T, waiting=True)
    c.record("storehouse", T, done=True)
    c.record("alliance_help", T, done=False)
    st = {r["id"]: r["status"] for r in c.view(T)["rows"]}
    assert st["quest_activity"] == "partial" and st["intel_claim"] == "waiting" and st["storehouse"] == "done"
    assert st["alliance_help"] == "pending" and st["online_rewards"] == "unknown"
    assert st["mail"] == "not automated" and st["recruit"] == "not automated"
    assert "failed" not in st.values()
    c.record("quest_activity", T, progress=100)
    assert {r["id"]: r["status"] for r in c.view(T)["rows"]}["quest_activity"] == "done"


def test_observe_swallows_errors(caplog):
    bad = SimpleNamespace(checklist=None)
    with caplog.at_level(logging.WARNING, logger="ksbot.checklist"):
        CL.observe(bad, "mail", T, done=True)  # must not raise
    assert "could not record" in caplog.text


# ---- recording from the collectors (fake Run: no device, no screen)
class FakeRun:
    def __init__(self, live=True):
        self.ctx = SimpleNamespace(state=State(), now=lambda: T, live=live, log=logging.getLogger("t"),
                                   device=SimpleNamespace(screenshot=lambda: "frame"))
        self.notes, self.claimed_targets = [], []
        self.after = "after"

    observe = RC.Run.observe

    def note(self, text): self.notes.append(text)
    def skip(self, what, note, frame=None): raise RC.Skip(note)
    def choose_one(self, frame): pass
    def claim(self, target, reason): self.claimed_targets.append(target)
    def after_claim(self, ok): return self.after
    def verify_failed(self, what): self.notes.append("vf")
    def shot(self, *a, **k): pass


def rec(run, gid):
    return run.ctx.state.checklist.goals.get(gid)


def test_observe_is_off_in_dry_run():
    run = FakeRun(live=False)
    run.observe("mail", done=True)
    assert run.ctx.state.checklist.goals == {}


def test_alliance_help_records_help_all_and_empty(monkeypatch):
    cfg = SimpleNamespace()
    task = alliance_help.AllianceHelpTask(cfg)
    run = FakeRun()
    monkeypatch.setattr(task, "_open", lambda r: "frame")
    info = SimpleNamespace(state="requests", rows=3, help_all="T")
    after = SimpleNamespace(state="empty", rows=0)
    seq = iter([info, after])
    monkeypatch.setattr(alliance_help.screens, "parse_alliance_help", lambda f: next(seq))
    task.collect(run)
    g = rec(run, "alliance_help")
    assert g["claimed"] == 1 and g["done"] is True
    run2 = FakeRun()
    monkeypatch.setattr(alliance_help.screens, "parse_alliance_help",
                        lambda f: SimpleNamespace(state="empty", rows=0, help_all=None))
    task.collect(run2)
    assert rec(run2, "alliance_help")["done"] is True and rec(run2, "alliance_help")["claimed"] == 0


def test_intel_records_locked_as_waiting_and_claimed(monkeypatch):
    task = rewards_intel.RewardsIntelTask(SimpleNamespace())
    claim = SimpleNamespace(texts=("Claim All",), name="Claim All")
    monkeypatch.setattr(RC.Run, "open_intel", lambda self: "f", raising=False)
    run = FakeRun()
    run.open_intel = lambda: "f"
    monkeypatch.setattr(P, "parse_intel_mission",
                        lambda f: SimpleNamespace(claim_all=claim, locked=True, refreshes_in=None))
    task.collect(run)
    g = rec(run, "intel_claim")
    assert g["waiting"] is True and CL.goal_status(CL._BY_ID["intel_claim"], g) == "waiting"
    run = FakeRun()
    run.open_intel = lambda: "f"
    seq = iter([SimpleNamespace(claim_all=claim, locked=False, refreshes_in=None),
                SimpleNamespace(claim_all=None, locked=True)])
    monkeypatch.setattr(P, "parse_intel_mission", lambda f: next(seq))
    monkeypatch.setattr(rewards_intel.screens, "identify", lambda f: None)
    task.collect(run)
    g = rec(run, "intel_claim")
    assert g["claimed"] == 1 and g["done"] is True and g["waiting"] is False


def test_storehouse_records_waiting_then_claimed(monkeypatch):
    task = rewards_storehouse.RewardsStorehouseTask(SimpleNamespace())
    monkeypatch.setattr(rewards_storehouse.private, "template", lambda n: object())
    monkeypatch.setattr(P, "find_storehouse_bubble", lambda f: None)
    run = FakeRun()
    task.collect(run)
    assert rec(run, "storehouse")["waiting"] is True
    seq = iter(["bubble", None])
    monkeypatch.setattr(P, "find_storehouse_bubble", lambda f: next(seq))
    monkeypatch.setattr(rewards_storehouse.screens, "identify", lambda f: None)
    run = FakeRun()
    task.collect(run)
    assert rec(run, "storehouse")["claimed"] == 1 and rec(run, "storehouse")["done"] is True


def test_quests_record_activity_points_and_daily_claims(monkeypatch):
    task = rewards_quests.RewardsQuestsTask(SimpleNamespace())
    claim_row = SimpleNamespace(claim="T")
    win = SimpleNamespace(activity_points=60, chests=(40, 80, 325), missions=(claim_row,))
    after = SimpleNamespace(activity_points=60, chests=(40, 80, 325), missions=())
    monkeypatch.setattr(P, "parse_quest_window", lambda f: win if f == "frame" else after)
    run = FakeRun()
    task._claim_rows(run, "frame", "daily")
    assert rec(run, "quest_activity")["progress"] == 60 and rec(run, "quest_activity")["target"] == 325
    assert rec(run, "daily_missions")["claimed"] == 1
    run = FakeRun()
    task._claim_rows(run, "frame", "growth")
    assert rec(run, "daily_missions") is None  # growth claims are not daily goals


def test_a_recording_failure_never_breaks_a_collector(monkeypatch):
    monkeypatch.setattr(CL.Checklist, "record", lambda *a, **k: 1 / 0)
    run = FakeRun()
    run.observe("mail", done=True)  # swallowed


# ---- the status page
def _render(state, now):
    return render({"now": now, "checklist": C.checklist_report(state, now),
                   "health": {"level": "green", "flags": [], "info": []}})


def test_checklist_section_renders_and_the_collector_gathers_it():
    s = State()
    s.checklist.record("intel_claim", T, waiting=True, note="Claim All is locked")
    s.checklist.record("alliance_help", T, claimed_add=2, done=True)
    s.checklist.record("quest_activity", T, progress=60, target=325)
    html = C.checklist_report(s, T)
    assert html["done"] == 1
    from ksbot.status import render as R
    out = R._checklist({"now": T, "checklist": html})
    assert "Daily checklist: 1 / 13 done" in out
    assert "not automated" in out and "waiting" in out and "60 / 325" in out and "claimed 2" in out
    assert "Claim All is locked" in out and "00:00 UTC" in out
    assert "failed" not in out.replace("not a failure", "")


def test_checklist_section_shows_an_error_line_and_old_state_renders():
    from ksbot.status import render as R
    assert "could not gather" in R._checklist({"now": T, "checklist": {"error": "boom"}})
    assert R._checklist({"now": T}) == ""
    out = R._checklist({"now": T, "checklist": C.checklist_report(State(), T)})
    assert "0 / 13 done" in out
