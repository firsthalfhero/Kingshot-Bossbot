"""The status page's data gathering and rendering, on synthetic inputs (no real processes, no gh)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from ksbot.activity import building_from_row, split_title, upgrade_text
from ksbot.config import config_from_dict
from ksbot.state import State
from ksbot.status import collect as C
from ksbot.status.render import render

TZ = timezone(timedelta(hours=10))
NOW = datetime(2026, 12, 7, 8, 0, tzinfo=TZ)


# ---- activity text
def test_title_and_row_text():
    assert split_title("Defense Tower Lv.9") == ("Defense Tower", 9)
    assert split_title("Barracks Lv. 14 (!)") == ("Barracks", 14)
    assert split_title("Embassy") == ("Embassy", None)
    assert building_from_row("Embassy Upgrading") == "Embassy"
    assert building_from_row("Building Queue 2") == "Building Queue 2"
    assert upgrade_text("Range Lv.13") == ("Range", "Lv.13 -> Lv.14")


# ---- state round trip
def test_activity_running_and_note_survive_save_and_load(tmp_path):
    s = State()
    s.note("queue:0", "Embassy", "Lv.9 -> Lv.10", NOW)
    s.note("queue:0", "Embassy", "Upgrading", NOW + timedelta(minutes=5))
    assert s.activity["queue:0"]["since"] == NOW.isoformat()  # same building: `since` is kept
    s.note("queue:0", "Range", "x", NOW + timedelta(minutes=9))
    assert s.activity["queue:0"]["since"] == (NOW + timedelta(minutes=9)).isoformat()
    s.running = {"task": "construction", "since": NOW.isoformat()}
    s.task("construction").last_note = "started training ['archer']"
    s.save(tmp_path / "state.json")
    r = State.load(tmp_path / "state.json")
    assert r.activity == s.activity and r.running == s.running
    assert r.tasks["construction"].last_note == "started training ['archer']"
    s.clear_note("queue:0")
    assert "queue:0" not in s.activity


def test_old_state_files_without_the_new_keys_still_load(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"queue_end": {}, "tasks": {"x": {"last_run": None}}}))
    r = State.load(tmp_path / "state.json")
    assert r.activity == {} and r.running is None and r.tasks["x"].last_note == ""


# ---- formatting
def test_ago_and_until():
    assert C.ago(None, NOW) == "never"
    assert C.ago(NOW - timedelta(minutes=7, seconds=5), NOW) == "7m 05s ago"
    assert C.until(NOW + timedelta(hours=2, minutes=3), NOW) == "in 2h 03m"
    assert C.until(NOW - timedelta(seconds=1), NOW) == "due now"


# ---- processes
def P(pid, ppid, role, cmd="x"):
    return {"pid": pid, "ppid": ppid, "role": role, "started": NOW - timedelta(minutes=30), "cmd": cmd}


def test_a_launcher_pair_is_one_instance_but_two_supervisors_are_flagged(tmp_path):
    ok = C.process_report([P(1, 0, "supervisor"), P(2, 1, "supervisor"), P(3, 1, "bot"), P(4, 3, "bot")],
                          tmp_path, NOW)
    assert ok["problems"] == [] and len(ok["roles"]["supervisor"]) == 1 and len(ok["roles"]["bot"]) == 1
    dup = C.process_report([P(1, 0, "supervisor"), P(5, 0, "supervisor"), P(3, 1, "bot")], tmp_path, NOW)
    assert any("2 supervisors" in p for p in dup["problems"])
    none = C.process_report([P(1, 0, "supervisor")], tmp_path, NOW)
    assert any("bot process is not running" in p for p in none["problems"])
    two_bots = C.process_report([P(1, 0, "supervisor"), P(3, 1, "bot"), P(8, 0, "bot")], tmp_path, NOW)
    assert any("2 bot processes" in p for p in two_bots["problems"])


def test_conflict_copy_files_are_reported(tmp_path):
    (tmp_path / "ksbot.supervisor [conflicted 2].lock").write_text("x")
    rep = C.process_report([P(1, 0, "supervisor"), P(3, 1, "bot")], tmp_path, NOW)
    assert any("conflict-copy" in p for p in rep["problems"])


def test_classify():
    assert C._classify(r'python.exe supervisor.py') == "supervisor"
    assert C._classify(r'python.exe -m ksbot --live') == "bot"
    assert C._classify(r'python.exe status_server.py') == "status page"
    assert C._classify(r'python.exe something_else.py') is None


# ---- log
def test_log_report_counts_taps_and_keeps_only_meaningful_events():
    lines = [
        "2026-12-07 07:10:00,100 WARNING ksbot.runner: starting in LIVE mode, stop file: x",
        "2026-12-07 07:50:00,100 INFO    ksbot.runner: TAP Train at (1, 2) (Train hex)",
        "2026-12-07 07:51:00,100 INFO    ksbot.runner: archer: training started, ends 09:00:00",
        "2026-12-07 07:52:00,100 WARNING ksbot.runner: slot 0 aborted: building menu without a usable Upgrade hex",
        "2026-12-07 07:53:00,100 INFO    ksbot.runner: next wake at 08:00 because x",
        "garbage line",
    ]
    local_now = datetime(2026, 12, 7, 8, 0).astimezone()  # the log is read in local time
    r = C.log_report(lines, local_now)
    assert r["mode"] == "LIVE" and r["taps_last_hour"] == 1
    msgs = [e["msg"] for e in r["events"]]
    assert msgs[0].startswith("slot 0 aborted") and any("training started" in m for m in msgs)
    assert not any(m.startswith("TAP") or "next wake" in m for m in msgs)


# ---- slots and policy
def test_slots_show_the_building_the_tier_and_the_research(tmp_path):
    s = State()
    s.queue_end = {"0": NOW + timedelta(hours=2)}
    s.queue_idle = ["1"]
    s.training_end = {"archer": NOW + timedelta(minutes=30)}
    s.training_idle = ["infantry"]
    s.research_end = NOW + timedelta(minutes=10)
    s.note("queue:0", "Embassy", "Lv.9 -> Lv.10", NOW - timedelta(minutes=5))
    s.note("troop:archer", "Veteran Archer", "27 troops", NOW)
    s.note("research", "Wood Gathering II", "researching", NOW)
    s.camp_wanted = {"infantry": NOW}
    rep = C.slot_report(s, NOW)
    by = {x["label"]: x for x in rep["slots"]}
    assert by["Building queue 1"]["what"] == "Embassy" and by["Building queue 1"]["detail"] == "Lv.9 -> Lv.10"
    assert by["Building queue 2"]["status"] == "idle"
    assert by["Archer"]["what"] == "Veteran Archer" and by["Infantry"]["status"] == "idle"
    assert by["Tech research"]["what"] == "Wood Gathering II"
    assert rep["camps_held"] == ["infantry"]


def test_policy_report_lists_the_rules_caps_and_the_blocked_decisions(tmp_path):
    import shutil
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    (tmp_path / "policy").mkdir()
    shutil.copy(root / "policy" / "f2p.yaml", tmp_path / "policy" / "f2p.yaml")
    (tmp_path / "logs").mkdir()
    rows = [
        {"ts": NOW.isoformat(), "verdict": "allow", "rules": ["RES-001"], "reasons": ["1 of 5"],
         "tap_outcome": "shadow-agree", "action": "capped_action", "facts": {}},
        {"ts": NOW.isoformat(), "verdict": "deny", "rules": ["RES-001"], "reasons": ["daily cap reached"],
         "tap_outcome": "shadow-DISAGREE", "action": "capped_action", "facts": {}},
    ]
    (tmp_path / "logs" / "decisions.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n{bad\n")
    cfg = config_from_dict({}, root=tmp_path)
    rep = C.policy_report(cfg, State(), NOW)
    assert rep["version"] == 1 and {r["id"] for r in rep["rules"]} >= {"GEM-001", "STA-001", "DATA-001"}
    assert any(r["id"] == "STA-001" and r["params"]["floor"] == 10 for r in rep["rules"])
    assert rep["total_today"] == 2 and rep["disagreements_today"] == 1
    assert rep["recent_blocks"][0]["verdict"] == "deny"
    assert {c["kind"] for c in rep["caps"]} == {"furniture", "replenish_all", "research_replenish_all", "reconnect"}


def test_a_broken_section_becomes_an_error_line_not_a_crash(tmp_path):
    out = C._safe(lambda: 1 / 0)
    assert "ZeroDivisionError" in out["error"]


# ---- the whole page
def test_collect_and_render_on_an_empty_project(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    State().save(cfg.state_path)
    d = C.collect(cfg, NOW, with_gh=False)
    html = render(d)
    assert "<html" in html and "Tasks" in html and "Policy decisions" in html
    assert d["health"]["level"] in ("green", "amber")


def test_render_escapes_what_the_log_contains(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    State().save(cfg.state_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "ksbot.log").write_text(
        "2026-12-07 07:59:00,100 WARNING ksbot.runner: ALERT <script>alert(1)</script>\n", encoding="utf-8")
    html = render(C.collect(cfg, NOW, with_gh=False))
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


def test_construction_records_the_building_from_the_panel_row():
    import logging
    from types import SimpleNamespace
    from ksbot.screens import QueueRow
    from ksbot.tasks.construction import ConstructionTask

    st = State()
    ctx = SimpleNamespace(state=st, now=lambda: NOW, log=logging.getLogger("t"))
    task = ConstructionTask(config_from_dict({}))
    st.note("queue:0", "Embassy", "Lv.9 -> Lv.10", NOW - timedelta(minutes=3))  # noted at the Upgrade tap
    rows = [QueueRow(0, "busy", "Embassy Upgrading", timedelta(hours=2), None, None),
            QueueRow(1, "idle", "Building Queue 2", None, None, None)]
    task._record(ctx, rows)
    assert st.activity["queue:0"]["what"] == "Embassy" and st.activity["queue:0"]["detail"] == "Lv.9 -> Lv.10"
    st.note("queue:1", "Range", "x", NOW)
    task._record(ctx, rows)
    assert "queue:1" not in st.activity  # an idle queue clears its note


def test_attention_lists_failing_tasks_idle_slots_and_gives_paste_ready_text(tmp_path, monkeypatch):
    from ksbot.status.render import attention_report
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    st = State()
    st.queue_idle = ["1"]
    t = st.task("construction")
    t.last_run, t.last_result, t.consecutive_failures, t.last_note = NOW, "aborted", 2, "slot 0 aborted: no Upgrade hex"
    st.last_error = "construction: RuntimeError: boom"
    st.last_error_at = NOW - timedelta(minutes=1)
    st.save(cfg.state_path)
    d = C.collect(cfg, NOW, with_gh=False)
    texts = [f["text"] for f in d["health"]["flags"]]
    assert d["health"]["level"] == "red"
    assert any("task construction" in x and "2 in a row" in x and "no Upgrade hex" in x for x in texts)
    assert any("Building queue 2 is idle" in x for x in texts)
    assert any("RuntimeError: boom" in x for x in texts)
    report = attention_report(d)
    assert "NEEDS ATTENTION" in report and "construction: last aborted" in report and "boom" in report
    html = render(d)
    assert "Copy details for Claude" in html and "What needs attention" in html


def test_a_clean_state_has_no_attention_box(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    st = State()
    st.queue_end = {"0": NOW + timedelta(hours=1), "1": NOW + timedelta(hours=1)}
    st.training_end = {t: NOW + timedelta(hours=1) for t in ("infantry", "cavalry", "archer")}
    st.research_end = NOW + timedelta(hours=1)
    st.save(cfg.state_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "ksbot.log").write_text("2026-12-07 07:59:00,100 INFO    ksbot.runner: x\n")
    d = C.collect(cfg, datetime(2026, 12, 7, 8, 0).astimezone(), with_gh=False)
    assert d["health"]["flags"] == [] and "What needs attention" not in render(d)


def test_recent_aborts_in_the_log_raise_a_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    State().save(cfg.state_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "ksbot.log").write_text(
        "2026-12-07 06:20:00,100 WARNING ksbot.runner: archer aborted: resource shortfall\n"
        "2026-12-07 07:59:00,100 WARNING ksbot.runner: could not return to the city before running tasks\n")
    d = C.collect(cfg, datetime(2026, 12, 7, 8, 0).astimezone(), with_gh=False)
    texts = [f["text"] for f in d["health"]["flags"]]
    assert any("1 abort/failure line(s) in the last hour" in t and "could not return" in t for t in texts)


def test_a_camp_being_upgraded_is_shown_as_blocked_not_unknown_or_idle():
    s = State()
    s.queue_end = {"1": NOW + timedelta(hours=1, minutes=30)}
    s.note("queue:1", "Barracks", "Lv.14 -> Lv.15", NOW)
    s.training_end = {"cavalry": NOW + timedelta(hours=2)}
    rep = C.slot_report(s, NOW)
    by = {x["label"]: x for x in rep["slots"]}
    assert by["Infantry"]["status"] == "blocked"
    assert by["Infantry"]["what"] == "Barracks is being upgraded" and by["Infantry"]["end"] == s.queue_end["1"]
    assert by["Cavalry"]["status"] == "busy"  # a different camp is unaffected
    s.training_idle = ["infantry"]  # an idle row for the camp being upgraded is not an "idle slot" flag either
    assert {x["label"]: x for x in C.slot_report(s, NOW)["slots"]}["Infantry"]["status"] == "blocked"


def test_the_page_refreshes_itself_every_minute(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    State().save(cfg.state_path)
    html = render(C.collect(cfg, NOW, with_gh=False))
    assert "location.reload()},60000)" in html and 'http-equiv="refresh" content="60"' in html
    assert "30000" not in html


def test_the_abort_flag_clears_once_a_task_has_succeeded_afterwards(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    local_now = datetime(2026, 12, 7, 9, 0).astimezone()
    st = State()
    st.save(cfg.state_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "ksbot.log").write_text(
        "2026-12-07 08:43:00,100 WARNING ksbot.runner: could not return to the city before running tasks\n"
        "2026-12-07 08:59:00,100 INFO    ksbot.runner: task construction: ok\n")
    # no successful task recorded yet: the abort still counts
    d = C.collect(cfg, local_now, with_gh=False)
    assert any("abort/failure line(s)" in f["text"] for f in d["health"]["flags"])
    # a task succeeds at 08:54, after the 08:43 abort: the flag goes away
    st.task("construction").last_run = datetime(2026, 12, 7, 8, 54).astimezone()
    st.task("construction").last_result = "ok"
    st.save(cfg.state_path)
    d = C.collect(cfg, local_now, with_gh=False)
    assert not any("abort/failure line(s)" in f["text"] for f in d["health"]["flags"])
    # but an abort AFTER that success still flags
    (tmp_path / "logs" / "ksbot.log").write_text(
        "2026-12-07 08:58:00,100 WARNING ksbot.runner: archer aborted: resource shortfall\n")
    d = C.collect(cfg, local_now, with_gh=False)
    assert any("abort/failure line(s)" in f["text"] for f in d["health"]["flags"])


def test_a_camp_upgrading_with_a_stale_training_end_is_blocked_and_not_flagged_overdue():
    s = State()
    s.queue_end = {"1": NOW + timedelta(hours=5)}
    s.note("queue:1", "Stable", "Upgrading", NOW)
    s.training_end = {"cavalry": NOW - timedelta(minutes=45)}  # the training that finished earlier
    by = {x["label"]: x for x in C.slot_report(s, NOW)["slots"]}
    assert by["Cavalry"]["status"] == "blocked" and by["Cavalry"]["overdue"] is False


def test_each_task_card_holds_the_slots_it_works_on():
    from ksbot.status import render as R
    s = State()
    s.note("queue:0", "Embassy", "Lv.9 -> Lv.10", NOW)
    s.queue_end = {"0": NOW + timedelta(hours=2)}
    s.training_end = {"archer": NOW + timedelta(minutes=30)}
    s.research_end = NOW + timedelta(minutes=10)
    row = lambda n: {"name": n, "last_result": "ok", "last_run": NOW, "next": NOW + timedelta(minutes=5),
                     "failures": 0, "note": ""}
    d = {"now": NOW, "tasks": {"running": None, "next_up": None,
                               "rows": [row("construction"), row("troop_training"), row("tech_research"), row("auto_join")]},
         "slots": C.slot_report(s, NOW)}
    html = R._doing(d)
    assert "What is being built" not in html and html.count("Tasks and what they are doing") == 1
    pos = {n: html.index(f">{n}<") for n in ("construction", "troop_training", "tech_research", "auto_join")}
    assert pos["construction"] < html.index("Embassy") < pos["troop_training"] < html.index("Archer") \
        < pos["tech_research"] < html.index("Tech research") < pos["auto_join"]


def test_title_level_misreads():
    assert split_title("Sawmill Lv.140") == ("Sawmill", 14)  # the (!) icon read as a trailing 0
    assert split_title("Quarry Lv. 14 0") == ("Quarry", 14)
    assert split_title(".14") == ("", 14)
    assert split_title("14") == ("", 14)
    assert split_title("Mill Lv. 9") == ("Mill", 9)
    assert upgrade_text("Sawmill Lv.140") == ("Sawmill", "Lv.14 -> Lv.15")


def test_level_continuity():
    from ksbot.activity import pick_level, title_levels
    assert title_levels("Quarry Lv.140") == [14]
    assert title_levels("Quarry Lv.30") == [30, 3]
    assert pick_level([title_levels("Lv.30")], 3)[0] == 3  # it was 2 -> 3 last time
    assert pick_level([title_levels("Lv.140"), title_levels("14")], None)[0] == 14
    assert pick_level([[]], 13) == (None, "no level read")
    assert pick_level([title_levels("Lv.15")], 13)[0] == 15  # a sure reading wins over stale memory


# ---- recovery
def _recovery_page(tmp_path, monkeypatch, state, raw=None):
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict(raw or {}, root=tmp_path)
    state.save(cfg.state_path)
    d = C.collect(cfg, NOW, with_gh=False)
    return d, render(d)


def test_recovery_section_shows_latency_counts_next_restart_and_events(tmp_path, monkeypatch):
    s = State()
    s.device_health = {"at": NOW.isoformat(), "latencies": [0.8, 1.2, 9.0],
                       "timeouts": [(NOW - timedelta(minutes=5)).isoformat(), (NOW - timedelta(hours=3)).isoformat()]}
    s.bump("recovery_game", NOW.date())
    s.bump("recovery_preventive", NOW.date())
    s.recovery = {"preventive_day": NOW.date().isoformat(),
                  "events": [{"at": NOW.isoformat(), "level": 3, "trigger": "daily preventive restart",
                              "action": "preventive restart", "outcome": "ok", "detail": ""}]}
    d, html = _recovery_page(tmp_path, monkeypatch, s)
    r = d["recovery"]
    assert r["latency"] == 1.2 and r["timeouts_hour"] == 1
    assert r["next_preventive"] == NOW.replace(hour=4, minute=30) + timedelta(days=1)
    assert "Recovery" in html and "1 / 4" in html and "0 / 2" in html and "preventive restart" in html
    # a preventive restart is not a failure
    assert not any("recovery" in f["text"] for f in d["health"]["flags"])


def test_recovery_giving_up_is_a_red_item_for_that_day_only(tmp_path, monkeypatch):
    s = State()
    s.recovery = {"flags": {"emulator": {"reason": "could not restart BlueStacks: <elevated>",
                                         "day": NOW.date().isoformat(), "at": NOW.isoformat()}}}
    d, html = _recovery_page(tmp_path, monkeypatch, s)
    assert d["health"]["level"] == "red"
    assert any("could not restart BlueStacks" in f["text"] and f["sev"] == "red" for f in d["health"]["flags"])
    assert "<elevated>" not in html and "needs you" in html
    s.recovery["flags"]["emulator"]["day"] = (NOW.date() - timedelta(days=1)).isoformat()
    d, _ = _recovery_page(tmp_path, monkeypatch, s)
    assert not any("recovery" in f["text"] for f in d["health"]["flags"])


def test_recovery_section_when_disabled(tmp_path, monkeypatch):
    d, html = _recovery_page(tmp_path, monkeypatch, State(), {"recovery": {"enabled": False}})
    assert d["recovery"]["next_preventive"] is None and "OFF" in html and "not measured yet" in html


def _health_for_error(tmp_path, monkeypatch, error_at, task_ok_at=None):
    from ksbot.status.render import attention_report
    monkeypatch.setattr(C, "list_processes", lambda: [P(1, 0, "supervisor"), P(3, 1, "bot")])
    C._cache.clear()
    cfg = config_from_dict({}, root=tmp_path)
    st = State()
    st.queue_end = {"0": NOW + timedelta(hours=1), "1": NOW + timedelta(hours=1)}
    st.last_error, st.last_error_at = "construction: RuntimeError: boom", error_at
    if task_ok_at:
        t = st.task("construction")
        t.last_run, t.last_result = task_ok_at, "ok"
    st.save(cfg.state_path)
    d = C.collect(cfg, NOW, with_gh=False)
    return d["health"], attention_report(d)


def test_recent_error_is_a_red_flag_with_its_age(tmp_path, monkeypatch):
    h, _ = _health_for_error(tmp_path, monkeypatch, NOW - timedelta(minutes=5))
    assert any(f["sev"] == "red" and "boom" in f["text"] and "5m 00s ago" in f["text"] for f in h["flags"])


def test_old_error_is_not_a_red_flag_but_still_shown(tmp_path, monkeypatch):
    h, report = _health_for_error(tmp_path, monkeypatch, NOW - timedelta(hours=2))
    assert not any("boom" in f["text"] for f in h["flags"])
    assert any("cleared" in x and "boom" in x and "2h 00m ago" in x for x in h["info"])
    assert "cleared" in report


def test_error_followed_by_an_ok_run_is_not_a_red_flag(tmp_path, monkeypatch):
    h, _ = _health_for_error(tmp_path, monkeypatch, NOW - timedelta(minutes=10),
                             task_ok_at=NOW - timedelta(minutes=2))
    assert not any("boom" in f["text"] for f in h["flags"])
    assert any("cleared" in x for x in h["info"])


def test_error_without_a_timestamp_is_not_a_red_flag(tmp_path, monkeypatch):
    h, _ = _health_for_error(tmp_path, monkeypatch, None)
    assert not any("boom" in f["text"] for f in h["flags"])
    assert not any("boom" in x for x in h["info"])  # an untimed old error is not worth a banner line


# ---- "no log activity": an announced sleep is not a stall
def _health_for_log(tmp_path, lines, now):
    cfg = config_from_dict({}, root=tmp_path)
    st = State()
    st.queue_end = {"0": now + timedelta(hours=1), "1": now + timedelta(hours=1)}
    log = C.log_report(lines, now)
    return C.health_report(cfg, st, {"problems": []}, log, now, None, None)


def _wake_line(at, wake_hms):
    return (f"{at.strftime('%Y-%m-%d %H:%M:%S')},000 INFO    ksbot.runner: next wake at {wake_hms} "
            "because reconnect back-off")


def test_a_long_announced_sleep_is_not_a_stall_until_a_grace_after_the_wake_time(tmp_path):
    t0 = datetime(2026, 12, 7, 8, 0, 0).astimezone()
    lines = [_wake_line(t0, "09:00:00")]
    asleep = _health_for_log(tmp_path, lines, t0 + timedelta(minutes=50))  # silent 50 min, wake in 10
    assert not any("no log activity" in f["text"] for f in asleep["flags"])
    overdue = _health_for_log(tmp_path, lines, t0 + timedelta(minutes=71))  # 11 min past the wake time
    assert any("no log activity" in f["text"] for f in overdue["flags"])


def test_the_sleep_announcement_handles_midnight_and_must_be_the_newest_line(tmp_path):
    t0 = datetime(2026, 12, 7, 23, 30, 0).astimezone()
    lines = [_wake_line(t0, "00:20:00")]
    assert not any("no log activity" in f["text"]
                   for f in _health_for_log(tmp_path, lines, t0 + timedelta(minutes=50))["flags"])
    later = t0 + timedelta(minutes=1)
    lines.append(f"{later.strftime('%Y-%m-%d %H:%M:%S')},000 INFO    ksbot.runner: cycle start")
    stalled = _health_for_log(tmp_path, lines, later + timedelta(minutes=50))
    assert any("no log activity" in f["text"] for f in stalled["flags"])


def test_genuine_silence_without_an_announced_sleep_still_alarms(tmp_path):
    t0 = datetime(2026, 12, 7, 8, 0, 0).astimezone()
    lines = [f"{t0.strftime('%Y-%m-%d %H:%M:%S')},000 INFO    ksbot.runner: cycle start"]
    h = _health_for_log(tmp_path, lines, t0 + timedelta(minutes=46))
    assert any("no log activity" in f["text"] for f in h["flags"])


# ---- the bot's heartbeat flag

def _health_for_heartbeat(tmp_path, beat_age_minutes, procs=None, write=True):
    from ksbot import heartbeat
    now = datetime(2026, 12, 7, 17, 40, 0).astimezone()
    cfg = config_from_dict({}, root=tmp_path)
    if write:
        heartbeat.write(tmp_path, "sleeping until 17:30:32", now=now - timedelta(minutes=beat_age_minutes))
    st = State()
    st.queue_end = {"0": now + timedelta(hours=1), "1": now + timedelta(hours=1)}
    log = C.log_report([f"{now.strftime('%Y-%m-%d %H:%M:%S')},000 INFO    ksbot.runner: cycle start"], now)
    base = {"problems": [], "roles": {"supervisor": [{"pid": 1}], "bot": [{"pid": 2}]}, "paused": False}
    return C.health_report(cfg, st, procs or base, log, now, None, None)


def test_a_stale_bot_heartbeat_with_a_running_supervisor_is_a_red_flag(tmp_path):
    h = _health_for_heartbeat(tmp_path, 25)
    flag = next(f for f in h["flags"] if "heartbeat" in f["text"])
    assert flag["sev"] == "red" and h["level"] == "red"
    assert "25 min" in flag["text"] and "may be hung or stopped silently" in flag["text"]
    assert any("bot heartbeat" in i for i in h["info"])


def test_a_fresh_bot_heartbeat_is_only_information(tmp_path):
    h = _health_for_heartbeat(tmp_path, 1)
    assert h["flags"] == [] and any("bot heartbeat 1m 00s ago (sleeping until 17:30:32)" in i for i in h["info"])


def test_no_heartbeat_file_means_no_flag(tmp_path):
    h = _health_for_heartbeat(tmp_path, 99, write=False)
    assert h["flags"] == [] and h["info"] == []


def test_a_stale_heartbeat_is_not_flagged_when_paused_or_without_a_supervisor(tmp_path):
    paused = {"problems": [], "roles": {"supervisor": [{"pid": 1}], "bot": []}, "paused": True}
    assert not any("heartbeat" in f["text"] for f in _health_for_heartbeat(tmp_path, 60, paused)["flags"])
    none = {"problems": ["no supervisor is running"], "roles": {"supervisor": [], "bot": []}, "paused": False}
    assert not any("heartbeat" in f["text"] for f in _health_for_heartbeat(tmp_path, 60, none)["flags"])


# ---- the watchdog's starts

def _health_for_watchdog(tmp_path, minutes_ago=None, raw=None):
    now = datetime(2026, 12, 7, 17, 40, 0).astimezone()
    cfg = config_from_dict({}, root=tmp_path)
    (tmp_path / "logs").mkdir(exist_ok=True)
    if raw is not None:
        (tmp_path / "logs" / "watchdog.json").write_text(raw, encoding="utf-8")
    elif minutes_ago is not None:
        (tmp_path / "logs" / "watchdog.json").write_text(json.dumps(
            [(now.replace(tzinfo=None) - timedelta(minutes=m)).isoformat() for m in minutes_ago]), encoding="utf-8")
    st = State()
    st.queue_end = {"0": now + timedelta(hours=1), "1": now + timedelta(hours=1)}
    log = C.log_report([f"{now.strftime('%Y-%m-%d %H:%M:%S')},000 INFO    ksbot.runner: cycle start"], now)
    base = {"problems": [], "roles": {"supervisor": [{"pid": 1}], "bot": [{"pid": 2}]}, "paused": False}
    return C.health_report(cfg, st, base, log, now, None, None)


def _watchdog_flags(h):
    return [f for f in h["flags"] if "watchdog" in f["text"]]


def test_no_watchdog_starts_shows_nothing(tmp_path):
    h = _health_for_watchdog(tmp_path, [])
    assert not _watchdog_flags(h) and not any("watchdog" in i for i in h["info"])
    assert not any("watchdog" in i for i in _health_for_watchdog(tmp_path)["info"])  # and no file at all


def test_one_watchdog_start_is_information_only(tmp_path):
    h = _health_for_watchdog(tmp_path, [30])
    assert not _watchdog_flags(h)
    assert "watchdog started the supervisor 30m 00s ago; 1 start(s) in the last hour" in h["info"]


def test_two_watchdog_starts_in_an_hour_are_a_red_restart_loop(tmp_path):
    h = _health_for_watchdog(tmp_path, [50, 10])
    (flag,) = _watchdog_flags(h)
    assert flag["sev"] == "red" and "2 times" in flag["text"] and "restart loop" in flag["text"]
    assert "hit its limit" not in flag["text"]
    assert any("watchdog started the supervisor 10m 00s ago; 2 start" in i for i in h["info"])


def test_three_watchdog_starts_say_the_limit_is_hit(tmp_path):
    (flag,) = _watchdog_flags(_health_for_watchdog(tmp_path, [50, 30, 10]))
    assert flag["sev"] == "red" and "hit its limit" in flag["text"] and "will not start the supervisor again" in flag["text"]


def test_old_watchdog_starts_do_not_count(tmp_path):
    h = _health_for_watchdog(tmp_path, [300, 200, 100, 70])
    assert not _watchdog_flags(h) and any("0 start(s) in the last hour" in i for i in h["info"])


@pytest.mark.parametrize("raw", ["{broken", "", "42", '["not a time"]', '{"a": 1}', "[null]"])
def test_a_corrupt_watchdog_file_shows_nothing_and_does_not_raise(tmp_path, raw):
    h = _health_for_watchdog(tmp_path, raw=raw)
    assert not _watchdog_flags(h) and not any("watchdog" in i for i in h["info"])
