"""The bot's heartbeat: a small JSON file the bot rewrites while it lives, so that a bot that stopped
silently, or hangs, can be noticed (status page, watchdog.py) and leaves evidence of when it last was alive.

    {"pid": 1234, "at": "2026-12-07T17:17:46+11:00", "phase": "sleeping until 17:30:32"}

It lives in the checkout's local lock folder (ksbot.lock.lock_file), not in the project folder, because the
project folder may be synced and a file rewritten every half minute would turn into "[conflicted N]" copies.
Writing is best effort and never raises: it must not be able to affect the bot. Observe only: nothing acts
on a stale heartbeat except a red flag, a log line and one message.

Standard library only: watchdog.py imports this too.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ksbot.lock import lock_file

HEARTBEAT_NAME = "bot.heartbeat"
BEAT_EVERY_SECONDS = 30.0  # at most one write this often

# The bot beats from its sleep loop (every 5 s of waiting) and from every sleep a task or recovery makes, so a
# normal gap is seconds. The longest stretch without a sleep is one blocking call: an adb command (timeouts
# are about a minute) or a single screen read. 20 minutes is far beyond that, and a little over the
# supervisor's own 15 minute heartbeat limit (watchdog.HEARTBEAT_STALE) so a bot that is merely slow is not
# reported before a supervisor is. A PC waking from sleep shows stale until the bot's next beat (seconds).
BOT_HEARTBEAT_STALE = timedelta(minutes=20)


@dataclass(frozen=True)
class Beat:
    pid: int | None
    at: datetime  # timezone-aware
    phase: str

    def age(self, now: datetime) -> timedelta:
        """How long ago, never negative (a clock set back must not read as the future)."""
        return max(timedelta(0), now.astimezone() - self.at)

    def describe(self) -> str:
        who = f"pid {self.pid}" if self.pid is not None else "pid unknown"
        return f"{self.at.strftime('%Y-%m-%d %H:%M:%S')} ({who}, {self.phase or 'no phase'})"


def path(root: str | Path) -> Path:
    return lock_file(root, HEARTBEAT_NAME)


def write(root: str | Path, phase: str, now: datetime | None = None) -> bool:
    """Rewrite the heartbeat. True if written. Never raises."""
    try:
        at = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
        p = path(root)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"pid": os.getpid(), "at": at, "phase": str(phase)[:200]}), encoding="utf-8")
        return True
    except Exception:  # noqa: BLE001 - a heartbeat that cannot be written must not touch the bot
        return False


def read(root: str | Path) -> Beat | None:
    """The last heartbeat; None when there is none, or it cannot be read (code from before this change,
    or caught while being rewritten): callers treat that as 'unknown', never as a fault."""
    try:
        data = json.loads(path(root).read_text("utf-8"))
        pid = data.get("pid")
        return Beat(pid if isinstance(pid, int) else None,
                    datetime.fromisoformat(data["at"]).astimezone(), str(data.get("phase", "")))
    except Exception:  # noqa: BLE001
        return None


def stale(root: str | Path, now: datetime) -> Beat | None:
    """The heartbeat if it exists and is older than BOT_HEARTBEAT_STALE, else None."""
    beat = read(root)
    return beat if beat is not None and beat.age(now) >= BOT_HEARTBEAT_STALE else None


class Beater:
    """What the bot holds: `beat(phase)` writes at most every BEAT_EVERY_SECONDS; `force` always writes."""

    def __init__(self, root: str | Path, clock=time.monotonic) -> None:
        self.root, self.clock = root, clock
        self._last: float | None = None

    def beat(self, phase: str, force: bool = False) -> None:
        now = self.clock()
        if not force and self._last is not None and now - self._last < BEAT_EVERY_SECONDS:
            return
        self._last = now
        write(self.root, phase)
