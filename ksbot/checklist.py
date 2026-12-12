"""The daily checklist: which daily goals are done today. A read-only observation of what the tasks
already do: nothing here taps, plans or decides anything.

Lives in state.json under "checklist" (schema-versioned). The day is the UTC date (the game's daily
reset is 00:00 UTC); the first record or view on a new UTC date starts a fresh day and keeps a short
summary of the previous one. Every time comes from the caller (`now`), so tests use a fake clock.

A goal is never "failed": a goal nobody has seen yet is "unknown", one with no task behind it is
"not automated", and a game-imposed wait (a locked button, a running timer) is "waiting".
Unknown keys (in the section, in a goal) are kept when a file is loaded and saved again.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

log = logging.getLogger("ksbot.checklist")

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class GoalDef:
    id: str
    label: str
    task: str | None  # the task that observes it (None: no task exists yet)
    mode: str  # "auto" (the task claims it) | "observe" (the task only reads it) | "none"


# Derived from docs/DAILY_GOALS_PLAN.md and docs/REWARDS.md.
GOALS: tuple[GoalDef, ...] = (
    GoalDef("online_rewards", "Online rewards", "rewards_daily_panel", "auto"),
    GoalDef("my_rewards", "Other My Rewards (Gourmet Feast ...)", "rewards_daily_panel", "auto"),
    GoalDef("daily_missions", "Daily missions (claim)", "rewards_quests", "auto"),
    GoalDef("quest_activity", "Quest activity points and chests", "rewards_quests", "observe"),
    GoalDef("intel_claim", "Intel missions: claim rewards", "rewards_intel", "auto"),
    GoalDef("intel_deploy", "Intel missions: deploy", None, "none"),
    GoalDef("alliance_help", "Alliance help (give)", "alliance_help", "auto"),
    GoalDef("storehouse", "Storehouse chest", "rewards_storehouse", "auto"),
    GoalDef("recruit", "Free hero recruit", None, "none"),
    GoalDef("infirmary", "Heal injured troops", None, "none"),
    GoalDef("mail", "Mail attachments", None, "none"),
    GoalDef("vip_chest", "VIP daily claim", None, "none"),
    GoalDef("world_actions", "Kill monsters / gather", None, "none"),
)
_BY_ID = {g.id: g for g in GOALS}

# statuses, in the order the page counts them
DONE, PARTIAL, PENDING, WAITING, UNKNOWN, NOT_AUTOMATED = (
    "done", "partial", "pending", "waiting", "unknown", "not automated")


def utc_day(now: datetime) -> str:
    return now.astimezone(timezone.utc).date().isoformat()


def next_reset(now: datetime) -> datetime:
    u = now.astimezone(timezone.utc)
    return (u + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def goal_status(defn: GoalDef | None, rec: dict | None) -> str:
    """One word for a goal's record (None: nothing recorded today). Never a failure."""
    if not rec:
        return NOT_AUTOMATED if defn is not None and defn.mode == "none" else UNKNOWN
    if rec.get("done") is True:
        return DONE
    prog, target = rec.get("progress"), rec.get("target")
    if isinstance(prog, int) and isinstance(target, int) and target > 0 and prog >= target:
        return DONE
    if rec.get("waiting"):
        return WAITING
    if (isinstance(prog, int) and prog > 0) or rec.get("claimed"):
        return PARTIAL
    return PENDING if rec.get("done") is False or isinstance(prog, int) else UNKNOWN


class Checklist:
    def __init__(self) -> None:
        self.schema_version = SCHEMA_VERSION
        self.day: str | None = None  # UTC date the goals belong to
        self.goals: dict[str, dict] = {}
        self.yesterday: dict | None = None  # {"day", "done", "tracked"}
        self.extra: dict = {}  # unknown keys, kept as they were

    # ---- day roll-over
    def summary(self) -> dict:
        done = sum(1 for gid, rec in self.goals.items() if goal_status(_BY_ID.get(gid), rec) == DONE)
        return {"day": self.day, "done": done, "tracked": len(self.goals)}

    def roll(self, now: datetime) -> bool:
        """Start a new day when the UTC date changed. True if the goals were reset."""
        today = utc_day(now)
        if self.day == today:
            return False
        if self.day is not None and self.goals:
            self.yesterday = self.summary()
        self.day, self.goals = today, {}
        return True

    # ---- recording
    def record(self, goal_id: str, now: datetime, *, progress: int | None = None, target: int | None = None,
               done: bool | None = None, waiting: bool | None = None, claimed_add: int = 0,
               note: str | None = None) -> None:
        self.roll(now)
        rec = self.goals.setdefault(goal_id, {"claimed": 0})
        if progress is not None:
            rec["progress"] = int(progress)
        if target is not None:
            rec["target"] = int(target)
        if done is not None:
            rec["done"] = bool(done)
        if waiting is not None:
            rec["waiting"] = bool(waiting)
        if claimed_add:
            rec["claimed"] = int(rec.get("claimed") or 0) + int(claimed_add)
        if note is not None:
            rec["note"] = str(note)[:200]
        rec["updated"] = now.astimezone(timezone.utc).isoformat()

    # ---- the status page's view (never changes anything)
    def view(self, now: datetime) -> dict:
        today = utc_day(now)
        fresh = self.day == today
        goals = self.goals if fresh else {}
        rows = []
        for g in GOALS:
            rec = goals.get(g.id)
            rows.append({"id": g.id, "label": g.label, "status": goal_status(g, rec), "mode": g.mode,
                         "task": g.task, "progress": (rec or {}).get("progress"),
                         "target": (rec or {}).get("target"), "claimed": (rec or {}).get("claimed", 0),
                         "updated": (rec or {}).get("updated"), "note": (rec or {}).get("note", "")})
        known = {g.id for g in GOALS}
        for gid, rec in goals.items():  # goals this version has no definition for
            if gid not in known:
                rows.append({"id": gid, "label": gid, "status": goal_status(None, rec), "mode": "observe",
                             "task": None, "progress": rec.get("progress"), "target": rec.get("target"),
                             "claimed": rec.get("claimed", 0), "updated": rec.get("updated"),
                             "note": rec.get("note", "")})
        y = self.yesterday if fresh else (self.summary() if self.day else None)
        return {"day": today, "rows": rows, "done": sum(r["status"] == DONE for r in rows),
                "total": len(rows), "resets_at": next_reset(now), "yesterday": y}

    # ---- serialisation
    def to_dict(self) -> dict:
        d = dict(self.extra)
        d.update({"schema_version": self.schema_version, "day": self.day, "goals": self.goals,
                  "yesterday": self.yesterday})
        return d

    @classmethod
    def from_dict(cls, d) -> "Checklist":
        c = cls()
        if not isinstance(d, dict):
            return c
        known = {"schema_version", "day", "goals", "yesterday"}
        c.extra = {k: v for k, v in d.items() if k not in known}
        try:
            c.schema_version = int(d.get("schema_version", SCHEMA_VERSION))
        except (TypeError, ValueError):
            c.schema_version = SCHEMA_VERSION
        c.day = str(d["day"]) if d.get("day") else None
        goals = d.get("goals")
        c.goals = {str(k): dict(v) for k, v in goals.items() if isinstance(v, dict)} if isinstance(goals, dict) else {}
        y = d.get("yesterday")
        c.yesterday = dict(y) if isinstance(y, dict) else None
        return c


def observe(state, goal_id: str, now: datetime, **fields) -> None:
    """Record into state.checklist. Recording is an extra: a failure here is logged and swallowed so it
    can never break (or even slow down) a task."""
    try:
        state.checklist.record(goal_id, now, **fields)
    except Exception:  # noqa: BLE001
        log.warning("checklist: could not record %s", goal_id, exc_info=True)
