"""Persistent bot state (state.json). Atomic writes; corrupt files are kept as state.json.bad."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from .facts import Fact, facts_from_dict, facts_to_dict
from .state_schema import SCHEMA_VERSION, migrate, read_version

log = logging.getLogger("ksbot.state")


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    d = datetime.fromisoformat(value)
    return d if d.tzinfo else d.astimezone()  # naive -> assume local


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


# os.replace can fail with PermissionError for a moment when sync / antivirus holds state.json
REPLACE_ATTEMPTS = 5
REPLACE_RETRY_SLEEP = 0.1  # seconds, doubled each retry: at most 0.1+0.2+0.4+0.8 = 1.5 s in total


def _replace_with_retry(tmp: Path, path: Path) -> None:
    for attempt in range(1, REPLACE_ATTEMPTS + 1):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as e:
            if attempt == REPLACE_ATTEMPTS:
                raise
            log.warning("replacing %s was refused (%s); retry %d/%d", path, e, attempt, REPLACE_ATTEMPTS - 1)
            time.sleep(REPLACE_RETRY_SLEEP * 2 ** (attempt - 1))


@dataclass
class TaskRecord:
    last_run: datetime | None = None
    last_result: str | None = None
    consecutive_failures: int = 0
    last_note: str = ""  # the task's own words about its last run (TaskResult.notes)


@dataclass
class State:
    queue_end: dict[str, datetime] = field(default_factory=dict)  # queue index -> build end time
    queue_idle_expiry: datetime | None = None  # when the VIP queue locks again
    queue_idle: list[str] = field(default_factory=list)  # queues last seen idle but unfilled
    # queue index -> "Guard Station needs Town Center Level 16": the recommended building cannot be
    # upgraded yet (unmet prerequisite); construction waits for a build to finish instead of retrying
    construction_blocked: dict[str, str] = field(default_factory=dict)
    training_end: dict[str, datetime] = field(default_factory=dict)  # troop type -> training end
    training_idle: list[str] = field(default_factory=list)  # types last seen idle but unfilled
    research_end: datetime | None = None  # Tech Research row countdown / chosen research end
    furniture_recheck: datetime | None = None  # re-check soon after a furniture Upgrade (builder queue)
    camp_wanted: dict[str, datetime] = field(default_factory=dict)  # troop type -> when construction
    # found its camp (Barracks/Stable/Range) busy training; troop training leaves that type alone
    research_idle: bool = False  # Tech Research last seen idle but not started
    research_retry_soon: bool = False  # ... and some tree was not fully scanned
    # tech tree tab -> do not scan it again before this (the last full scan found nothing to start)
    tech_tree_wait: dict[str, datetime] = field(default_factory=dict)
    # tech node key -> do not open it again before this (its popup showed an unmet prerequisite)
    tech_blocked: dict[str, datetime] = field(default_factory=dict)
    tech_resume: str | None = None  # tree tab to start with: the last run ran out of budget there
    auto_join_expiry: datetime | None = None
    reward_survey_last: datetime | None = None  # last time the look-first reward survey ran
    city_camera_survey_last: datetime | None = None  # last time the look-first city camera survey ran
    reward_due: dict[str, datetime] = field(default_factory=dict)  # reward collector -> next run
    tasks: dict[str, TaskRecord] = field(default_factory=dict)
    counters: dict[str, dict[str, int]] = field(default_factory=dict)  # "YYYY-MM-DD" -> name -> n
    disconnected_until: datetime | None = None  # next re-check of the disconnect screen
    disconnect_first_seen: datetime | None = None  # set while a disconnect episode is open
    last_reconnect_at: datetime | None = None
    reconnect_step: int = 0  # next index into reconnect.backoff_minutes
    last_error: str | None = None
    last_error_at: datetime | None = None  # when last_error was set (None in old state files)
    # what each slot is doing: "queue:0" / "troop:archer" / "research" -> {what, detail, since}
    activity: dict[str, dict[str, str]] = field(default_factory=dict)
    running: dict[str, str] | None = None  # {"task", "since"} while a task is mid-run
    # building name (lower case) -> the level it should be at now (the target of its last upgrade);
    # used to check an OCR-read level: levels go up one at a time
    building_levels: dict[str, int] = field(default_factory=dict)
    # ksbot.recovery: {level, last_action_at, last_trouble_at, flags, preventive_day, events, closing}
    recovery: dict = field(default_factory=dict)
    # latency summary for the status page: {at, latencies (last 10, seconds), timeouts (last hour)}
    device_health: dict = field(default_factory=dict)
    # name -> Fact (value + source + read_at + confidence); see ksbot/facts.py, docs/STATE_SCHEMA.md
    facts: dict[str, Fact] = field(default_factory=dict)
    # top-level keys this bot does not know (written by a newer or parallel version), kept so a save loses nothing
    extra: dict = field(default_factory=dict)
    file_version: int = SCHEMA_VERSION  # schema_version of the loaded file (never written lower than SCHEMA_VERSION)

    def note(self, key: str, what: str, detail: str, now: datetime) -> None:
        """Record what a slot is doing; `since` is kept while it is still the same thing."""
        old = self.activity.get(key)
        since = old["since"] if old and old.get("what") == what else now.isoformat()
        self.activity[key] = {"what": what, "detail": detail, "since": since}

    def clear_note(self, key: str) -> None:
        self.activity.pop(key, None)

    def task(self, name: str) -> TaskRecord:
        return self.tasks.setdefault(name, TaskRecord())

    def counter(self, name: str, day: date) -> int:
        return self.counters.get(day.isoformat(), {}).get(name, 0)

    def bump(self, name: str, day: date, by: int = 1) -> int:
        d = self.counters.setdefault(day.isoformat(), {})
        d[name] = d.get(name, 0) + by
        return d[name]

    def camps_held(self, now: datetime, max_age_hours: float = 12.0) -> set[str]:
        """Troop types whose camp construction wants to upgrade (entries older than the cap are
        ignored so a missed clear can never stop a troop type for good)."""
        return {t for t, since in self.camp_wanted.items()
                if (now - since).total_seconds() < max_age_hours * 3600}

    # -- facts with provenance ----------------------------------------
    def record_fact(self, name: str, value: object, source: str, now: datetime, confidence: float = 1.0) -> Fact:
        f = Fact(value, source, now, min(1.0, max(0.0, confidence)))
        self.facts[name] = f
        return f

    def fact(self, name: str) -> Fact | None:
        return self.facts.get(name)

    def fresh_fact(self, name: str, now: datetime, max_age: timedelta) -> Fact | None:
        """The fact, or None when it is missing or older than max_age."""
        f = self.facts.get(name)
        return f if f is not None and not f.is_stale(now, max_age) else None

    def prune_counters(self, today: date, keep_days: int = 7) -> None:
        for key in list(self.counters):
            try:
                if (today - date.fromisoformat(key)).days >= keep_days:
                    del self.counters[key]
            except ValueError:
                del self.counters[key]

    # -- serialisation -------------------------------------------------
    def to_dict(self) -> dict:
        return {
            **self.extra,  # unknown keys first, so every key this bot knows wins
            "schema_version": max(SCHEMA_VERSION, self.file_version),
            "facts": facts_to_dict(self.facts),
            "queue_end": {k: _iso(v) for k, v in self.queue_end.items()},
            "queue_idle_expiry": _iso(self.queue_idle_expiry),
            "queue_idle": list(self.queue_idle),
            "construction_blocked": dict(self.construction_blocked),
            "training_end": {k: _iso(v) for k, v in self.training_end.items()},
            "training_idle": list(self.training_idle),
            "research_end": _iso(self.research_end),
            "furniture_recheck": _iso(self.furniture_recheck),
            "camp_wanted": {k: _iso(v) for k, v in self.camp_wanted.items()},
            "research_idle": self.research_idle,
            "research_retry_soon": self.research_retry_soon,
            "tech_tree_wait": {k: _iso(v) for k, v in self.tech_tree_wait.items()},
            "tech_blocked": {k: _iso(v) for k, v in self.tech_blocked.items()},
            "tech_resume": self.tech_resume,
            "auto_join_expiry": _iso(self.auto_join_expiry),
            "reward_survey_last": _iso(self.reward_survey_last),
            "city_camera_survey_last": _iso(self.city_camera_survey_last),
            "reward_due": {k: _iso(v) for k, v in self.reward_due.items()},
            "tasks": {
                n: {
                    "last_run": _iso(t.last_run),
                    "last_result": t.last_result,
                    "consecutive_failures": t.consecutive_failures,
                    "last_note": t.last_note,
                }
                for n, t in self.tasks.items()
            },
            "counters": self.counters,
            "disconnected_until": _iso(self.disconnected_until),
            "disconnect_first_seen": _iso(self.disconnect_first_seen),
            "last_reconnect_at": _iso(self.last_reconnect_at),
            "reconnect_step": self.reconnect_step,
            "last_error": self.last_error,
            "last_error_at": _iso(self.last_error_at),
            "activity": self.activity,
            "running": self.running,
            "building_levels": self.building_levels,
            "recovery": self.recovery,
            "device_health": self.device_health,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "State":
        s = cls()
        s.file_version = read_version(d)
        d = migrate(d)
        known = set(cls().to_dict())
        s.extra = {k: v for k, v in d.items() if k not in known}
        s.facts = facts_from_dict(d.get("facts"))
        s.queue_end = {str(k): _dt(v) for k, v in (d.get("queue_end") or {}).items() if v}
        s.queue_idle_expiry = _dt(d.get("queue_idle_expiry"))
        s.queue_idle = [str(k) for k in (d.get("queue_idle") or [])]
        s.construction_blocked = {str(k): str(v) for k, v in (d.get("construction_blocked") or {}).items()}
        s.training_end = {str(k): _dt(v) for k, v in (d.get("training_end") or {}).items() if v}
        s.training_idle = [str(k) for k in (d.get("training_idle") or [])]
        s.research_end = _dt(d.get("research_end"))
        s.furniture_recheck = _dt(d.get("furniture_recheck"))
        s.camp_wanted = {str(k): _dt(v) for k, v in (d.get("camp_wanted") or {}).items() if v}
        s.research_idle = bool(d.get("research_idle", False))
        s.research_retry_soon = bool(d.get("research_retry_soon", False))
        s.tech_tree_wait = {str(k): _dt(v) for k, v in (d.get("tech_tree_wait") or {}).items() if v}
        s.tech_blocked = {str(k): _dt(v) for k, v in (d.get("tech_blocked") or {}).items() if v}
        s.tech_resume = str(d["tech_resume"]) if d.get("tech_resume") else None
        s.auto_join_expiry = _dt(d.get("auto_join_expiry"))
        s.reward_survey_last = _dt(d.get("reward_survey_last"))
        s.city_camera_survey_last = _dt(d.get("city_camera_survey_last"))
        s.reward_due = {str(k): _dt(v) for k, v in (d.get("reward_due") or {}).items() if v}
        for n, t in (d.get("tasks") or {}).items():
            s.tasks[n] = TaskRecord(
                _dt(t.get("last_run")), t.get("last_result"), int(t.get("consecutive_failures", 0)),
                str(t.get("last_note") or ""),
            )
        s.counters = {
            str(day): {str(k): int(v) for k, v in c.items()} for day, c in (d.get("counters") or {}).items()
        }
        s.disconnected_until = _dt(d.get("disconnected_until"))
        s.disconnect_first_seen = _dt(d.get("disconnect_first_seen"))
        s.last_reconnect_at = _dt(d.get("last_reconnect_at"))
        s.reconnect_step = max(0, int(d.get("reconnect_step", 0)))
        s.last_error = d.get("last_error")
        s.last_error_at = _dt(d.get("last_error_at"))
        act = d.get("activity") or {}
        s.activity = {str(k): {str(a): str(b) for a, b in v.items()} for k, v in act.items()
                      if isinstance(v, dict)}
        s.building_levels = {str(k): int(v) for k, v in (d.get("building_levels") or {}).items()}
        run = d.get("running")
        s.running = {str(a): str(b) for a, b in run.items()} if isinstance(run, dict) else None
        rec, health = d.get("recovery"), d.get("device_health")
        s.recovery = dict(rec) if isinstance(rec, dict) else {}
        s.device_health = dict(health) if isinstance(health, dict) else {}
        return s

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp, path)

    @classmethod
    def load(cls, path: Path) -> "State":
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, TypeError, AttributeError, OSError) as e:
            bad = path.with_name(path.name + ".bad")
            log.warning("state file %s is corrupt (%s); keeping it as %s and starting fresh", path, e, bad)
            try:
                os.replace(path, bad)
            except OSError:
                pass
            return cls()
