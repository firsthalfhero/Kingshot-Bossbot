"""What ksbot.recovery records in state.json, for it and for the status page. Standard library only:
the status page must not load the bot's screen reading (cv2, numpy) just to show these."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

RECONNECT, GAME, EMULATOR = 1, 2, 3
COUNTERS = {RECONNECT: "recovery_reconnect", GAME: "recovery_game", EMULATOR: "recovery_emulator"}
PREVENTIVE_COUNTER = "recovery_preventive"
LAUNCH_COUNTER = "recovery_launch"  # BlueStacks found not running and started


def parse_time(value: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()


def next_preventive(cfg, done_day: str | None, now: datetime) -> tuple[datetime, str] | None:
    """(time, day) of the next daily restart; a time in the past means it is due now (missed, but
    still within the grace). None when switched off."""
    if cfg.preventive_restart_time == "off":
        return None
    hour, minute = (int(x) for x in cfg.preventive_restart_time.split(":"))
    for offset in (-1, 0, 1, 2):
        at = (now + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        day = at.date().isoformat()
        if done_day is not None and day <= done_day:
            continue
        if now <= at + timedelta(minutes=cfg.preventive_grace_minutes):
            return at, day
    return None


def active_flags(data: dict, today: date) -> list[str]:
    """The reasons of the red flags raised today (they lapse at local midnight)."""
    return [str(f.get("reason", "")) for f in (data.get("flags") or {}).values()
            if isinstance(f, dict) and f.get("day") == today.isoformat()]
