import json
import logging
from datetime import datetime, timedelta, timezone

from ksbot.facts import Fact, facts_from_dict
from ksbot.state import State
from ksbot.state_schema import SCHEMA_VERSION

T = datetime(2026, 12, 3, 20, 0, 0, tzinfo=timezone(timedelta(hours=10)))


def test_new_state_writes_schema_version(tmp_path):
    p = tmp_path / "state.json"
    State().save(p)
    assert json.loads(p.read_text(encoding="utf-8"))["schema_version"] == SCHEMA_VERSION


def test_old_file_without_version_upgrades_and_keeps_everything(tmp_path):
    p = tmp_path / "state.json"
    old = {"queue_end": {"0": T.isoformat()}, "last_error": "boom", "reconnect_step": 2,
           "counters": {"2026-12-03": {"replenish": 3}}}
    p.write_text(json.dumps(old), encoding="utf-8")
    s = State.load(p)
    assert s.queue_end["0"] == T and s.last_error == "boom" and s.reconnect_step == 2
    assert s.counters["2026-12-03"]["replenish"] == 3
    assert s.facts == {} and s.extra == {}
    s.save(p)
    assert json.loads(p.read_text(encoding="utf-8"))["schema_version"] == SCHEMA_VERSION
    assert not (tmp_path / "state.json.bad").exists()


def test_facts_round_trip(tmp_path):
    p = tmp_path / "state.json"
    s = State()
    s.record_fact("tech.points", 1234, "tech_screen", T, 0.9)
    s.record_fact("queue.0.level", {"name": "x", "n": 5}, "building_sheet", T)
    s.save(p)
    s2 = State.load(p)
    f = s2.fact("tech.points")
    assert (f.value, f.source, f.read_at, f.confidence) == (1234, "tech_screen", T, 0.9)
    assert s2.fact("queue.0.level").value == {"name": "x", "n": 5}
    assert s2.fact("missing") is None
    assert s2.to_dict() == s.to_dict()


def test_future_version_loads_best_effort_and_keeps_unknown_keys(tmp_path, caplog):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"schema_version": SCHEMA_VERSION + 5, "last_error": "e",
                             "brand_new_thing": {"a": 1}}), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="ksbot.state"):
        s = State.load(p)
    assert "newer than this bot" in caplog.text
    assert s.last_error == "e"
    s.save(p)
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert saved["brand_new_thing"] == {"a": 1}
    assert saved["schema_version"] == SCHEMA_VERSION + 5  # not downgraded
    assert not (tmp_path / "state.json.bad").exists()


def test_garbage_version_is_treated_as_old(tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"schema_version": "x", "last_error": "e"}), encoding="utf-8")
    s = State.load(p)
    assert s.last_error == "e"
    assert s.to_dict()["schema_version"] == SCHEMA_VERSION


def test_corrupt_facts_are_dropped_not_fatal(tmp_path, caplog):
    p = tmp_path / "state.json"
    good = Fact(7, "src", T, 0.5).to_dict()
    raw = {"last_error": "e", "facts": {
        "good": good, "not_dict": 5, "no_value": {"source": "s", "read_at": T.isoformat()},
        "bad_time": {"value": 1, "source": "s", "read_at": "yesterday-ish"},
        "no_time": {"value": 1, "source": "s"},
        "bad_conf": {"value": 1, "source": "s", "read_at": T.isoformat(), "confidence": "high"},
    }}
    p.write_text(json.dumps(raw), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="ksbot.facts"):
        s = State.load(p)
    assert list(s.facts) == ["good"] and s.last_error == "e"
    assert not (tmp_path / "state.json.bad").exists()
    assert "dropping unreadable fact" in caplog.text


def test_facts_not_an_object_is_ignored():
    assert facts_from_dict([1, 2]) == {}
    assert facts_from_dict(None) == {}
    assert State.from_dict({"facts": "oops"}).facts == {}


def test_confidence_is_clamped_and_naive_time_assumed_local():
    s = State()
    assert s.record_fact("a", 1, "s", T, 7).confidence == 1.0
    assert s.record_fact("a", 1, "s", T, -1).confidence == 0.0
    f = Fact.from_dict({"value": 1, "source": "s", "read_at": "2026-12-03T20:00:00", "confidence": 3})
    assert f.read_at.tzinfo is not None and f.confidence == 1.0


def test_staleness():
    s = State()
    s.record_fact("a", 1, "s", T)
    f = s.fact("a")
    assert f.age(T + timedelta(minutes=5)) == timedelta(minutes=5)
    assert not f.is_stale(T + timedelta(minutes=5), timedelta(minutes=5))  # exactly at the limit: fresh
    assert f.is_stale(T + timedelta(minutes=6), timedelta(minutes=5))
    assert s.fresh_fact("a", T + timedelta(minutes=1), timedelta(minutes=5)) is f
    assert s.fresh_fact("a", T + timedelta(hours=1), timedelta(minutes=5)) is None
    assert s.fresh_fact("nope", T, timedelta(minutes=5)) is None
