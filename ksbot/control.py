"""Stop / Start / Restart / play / resume requests from the status page to the supervisor, through two files.

The status page never touches a process itself: it writes CONTROL (one word, or "play <minutes>"). The
supervisor, which owns the bot and the page, reads it, acts, and deletes it. While the bot is stopped on
request the supervisor keeps running (so the page stays up and Start works) and writes PAUSED, which
outlives the supervisor: a new one does not start the bot until Start (or Restart) is pressed.

"I'm playing" is the same Stop with an expiry: PAUSED then records the resume time (epoch seconds), and the
supervisor starts the bot again when it passes, whether or not the status page is up. A playing pause can
never become permanent: it lasts at most MAX_PLAY_MINUTES, and one whose content cannot be read, or whose
resume time is further away than that (clock set back, file edited), counts as expired. The functions that
decide this are pure (they take `now`, epoch seconds), so a fake clock tests them.

To stop the bot the supervisor also writes STOP for a moment, with OWN_STOP_TEXT in it. Only a STOP with
exactly that text is ever removed by code; any other STOP is the User's kill switch. Stdlib only.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

CONTROL_FILE = "CONTROL"
PAUSED_FILE = "PAUSED"
ACTIONS = ("stop", "start", "restart", "play", "resume")
DEFAULT_PLAY_MINUTES = 60
MAX_PLAY_MINUTES = 240  # the longest "I'm playing" pause; longer needs a plain Stop, which is indefinite
PLAY_MARK = "playing pause"  # first words of a playing PAUSED; a plain Stop's PAUSED does not start so
_RESUME_AT = re.compile(r"resume_at_epoch=([0-9]+)")
STOP_FILE = "STOP"
# starts with "stopped from the status page": ksbot/status/collect.py looks for that prefix
OWN_STOP_TEXT = "stopped from the status page (temporary file written by the supervisor, not the kill switch)"
HEARTBEAT_FILE = "logs/supervisor.heartbeat"  # rewritten by the supervisor's loop; read by watchdog.py


def clamp_minutes(value) -> int:
    """Whole minutes in [1, MAX_PLAY_MINUTES]; anything that is not a number gives the default."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_PLAY_MINUTES
    return max(1, min(MAX_PLAY_MINUTES, n))


def parse_request(text: str) -> tuple[str | None, int | None]:
    """(action, minutes) from CONTROL's content; (None, None) for anything else. Minutes only for play."""
    parts = (text or "").split()
    action = parts[0].lower() if parts else ""
    if action not in ACTIONS:
        return None, None
    if action != "play":
        return (action, None) if len(parts) == 1 else (None, None)
    return action, clamp_minutes(parts[1]) if len(parts) > 1 else DEFAULT_PLAY_MINUTES


def request(root: Path, action: str, minutes=None) -> None:
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    if action == "play":
        action = f"play {DEFAULT_PLAY_MINUTES if minutes is None else clamp_minutes(minutes)}"
    tmp = Path(root) / (CONTROL_FILE + ".tmp")
    tmp.write_text(action, encoding="ascii")
    tmp.replace(Path(root) / CONTROL_FILE)  # appears whole, never half-written


def pending_request(root: Path) -> tuple[str | None, int | None]:
    try:
        text = (Path(root) / CONTROL_FILE).read_text(encoding="ascii", errors="replace")
    except OSError:
        return None, None
    return parse_request(text)


def pending(root: Path) -> str | None:
    return pending_request(root)[0]


def clear(root: Path) -> None:
    (Path(root) / CONTROL_FILE).unlink(missing_ok=True)


def is_paused(root: Path) -> bool:
    return (Path(root) / PAUSED_FILE).exists()


def set_paused(root: Path, paused: bool) -> None:
    p = Path(root) / PAUSED_FILE
    if paused:
        p.write_text("stopped from the status page\n", encoding="ascii")
    else:
        p.unlink(missing_ok=True)


def paused_text(root: Path) -> str | None:
    try:
        return (Path(root) / PAUSED_FILE).read_text(encoding="ascii", errors="replace")
    except OSError:
        return None


def set_play_pause(root: Path, now: float, minutes) -> float:
    """Write PAUSED as a playing pause ending `minutes` (clamped) from `now`. Returns the resume time."""
    resume = int(now) + clamp_minutes(minutes) * 60
    iso = datetime.fromtimestamp(resume).isoformat(timespec="seconds")
    (Path(root) / PAUSED_FILE).write_text(
        f"{PLAY_MARK}: the bot starts again by itself\nresume_at_epoch={resume}\nresume_at={iso}\n",
        encoding="ascii")
    return float(resume)


def is_play_pause_text(text: str | None) -> bool:
    return bool(text) and text.startswith(PLAY_MARK)


def is_play_pause(root: Path) -> bool:
    return is_play_pause_text(paused_text(root))


def play_pause_expired(text: str | None, now: float) -> bool:
    """True when `text` (PAUSED's content) is a playing pause that is over, unreadable or implausible.
    A plain Stop (or no PAUSED) is never "expired": it waits for Start."""
    if not is_play_pause_text(text):
        return False
    m = _RESUME_AT.search(text)
    if not m:
        return True
    resume = int(m.group(1))
    return resume <= now or resume > now + MAX_PLAY_MINUTES * 60


def resume_due(root: Path, now: float) -> bool:
    return play_pause_expired(paused_text(root), now)


def playing_until(root: Path, now: float) -> float | None:
    """Resume time (epoch seconds) of a live playing pause, else None."""
    text = paused_text(root)
    if not is_play_pause_text(text) or play_pause_expired(text, now):
        return None
    return float(_RESUME_AT.search(text).group(1))


def write_own_stop(root: Path) -> None:
    """Ask the bot to exit. An existing STOP is left as it is (the bot honours it just the same)."""
    try:
        with open(Path(root) / STOP_FILE, "x", encoding="ascii") as f:
            f.write(OWN_STOP_TEXT)
    except FileExistsError:
        pass


def is_own_stop(root: Path) -> bool:
    try:
        text = (Path(root) / STOP_FILE).read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    return text.strip() == OWN_STOP_TEXT


def clear_own_stop(root: Path) -> bool:
    """Remove STOP only if the supervisor wrote it. True if it was removed."""
    if not is_own_stop(root):
        return False
    (Path(root) / STOP_FILE).unlink(missing_ok=True)
    return True
