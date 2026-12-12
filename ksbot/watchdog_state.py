"""What the watchdog remembers, in one stdlib-only place so that the watchdog (which writes it) and the status
page (which only reads it) agree. Importing this has no side effects.

logs/watchdog.json: ISO times of the supervisor starts made by the watchdog (the hourly limit and the loop flag
count those within the last hour). watchdog.alert.json, in the local lock folder (ksbot.lock.lock_dir, outside
the synced project folder): when each kind of "found down" alert was last sent, so one stack that stays down is
reported at most once an hour per kind.
"""
from __future__ import annotations

import datetime
import json
import pathlib

from ksbot.lock import lock_file

MAX_STARTS_PER_HOUR = 3  # the watchdog starts the supervisor no more often than this
LOOP_STARTS_PER_HOUR = 2  # the status page goes red at this many: a second death within an hour is a loop
ALERT_INTERVAL = datetime.timedelta(minutes=60)
ALERT_FILE = "watchdog.alert.json"


def load_starts(path: pathlib.Path) -> list[datetime.datetime]:
    try:
        return [datetime.datetime.fromisoformat(s).replace(tzinfo=None)
                for s in json.loads(path.read_text("utf-8"))]
    except (OSError, ValueError, TypeError):
        return []


def recent_starts(starts: list[datetime.datetime], now: datetime.datetime) -> list[datetime.datetime]:
    """Starts within the last hour. A time in the future (the clock was set back) does not count."""
    return [t for t in starts if datetime.timedelta(0) <= now - t < datetime.timedelta(hours=1)]


def claim_alert(root: pathlib.Path, kind: str, now: datetime.datetime) -> tuple[bool, str]:
    """(True, why) when an alert of this kind may be sent now, and the time is recorded first; (False, why)
    when one was sent within ALERT_INTERVAL, or the record cannot be read or written (then it errs on the side
    of not sending, and rewrites a corrupt record so that it recovers). Never raises."""
    path = lock_file(root, ALERT_FILE)
    try:
        try:
            sent = json.loads(path.read_text("utf-8"))
            if not isinstance(sent, dict):
                raise ValueError("not a mapping")
        except FileNotFoundError:
            sent = {}
        except (OSError, ValueError):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({kind: now.isoformat()}), encoding="utf-8")
            return False, "the alert record was unreadable (rewritten); not sending"
        try:
            last = datetime.datetime.fromisoformat(sent[kind]).replace(tzinfo=None)
            if datetime.timedelta(0) <= now - last < ALERT_INTERVAL:
                return False, f"one was sent at {last:%H:%M:%S}, less than {ALERT_INTERVAL} ago"
        except (KeyError, ValueError, TypeError):
            pass
        sent[kind] = now.isoformat()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sent), encoding="utf-8")
        return True, "ok"
    except OSError as e:
        return False, f"the alert record cannot be written ({type(e).__name__}); not sending"
