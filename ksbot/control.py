"""Stop / Start / Restart requests from the status page to the supervisor, through two files.

The status page never touches a process itself: it writes CONTROL (one word). The supervisor, which
owns the bot and the page, reads it, acts, and deletes it. While the bot is stopped on request the
supervisor keeps running (so the page stays up and Start works) and writes PAUSED, which outlives the
supervisor: a new one does not start the bot until Start (or Restart) is pressed.

To stop the bot the supervisor also writes STOP for a moment, with OWN_STOP_TEXT in it. Only a STOP with
exactly that text is ever removed by code; any other STOP is the User's kill switch. Stdlib only.
"""
from __future__ import annotations

from pathlib import Path

CONTROL_FILE = "CONTROL"
PAUSED_FILE = "PAUSED"
ACTIONS = ("stop", "start", "restart")
STOP_FILE = "STOP"
# starts with "stopped from the status page": ksbot/status/collect.py looks for that prefix
OWN_STOP_TEXT = "stopped from the status page (temporary file written by the supervisor, not the kill switch)"
HEARTBEAT_FILE = "logs/supervisor.heartbeat"  # rewritten by the supervisor's loop; read by watchdog.py


def request(root: Path, action: str) -> None:
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    tmp = Path(root) / (CONTROL_FILE + ".tmp")
    tmp.write_text(action, encoding="ascii")
    tmp.replace(Path(root) / CONTROL_FILE)  # appears whole, never half-written


def pending(root: Path) -> str | None:
    try:
        action = (Path(root) / CONTROL_FILE).read_text(encoding="ascii").strip().lower()
    except OSError:
        return None
    return action if action in ACTIONS else None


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
