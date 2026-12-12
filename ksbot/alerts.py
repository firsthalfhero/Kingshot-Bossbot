"""Sending a short report to the User's assistant over ssh. Standard library only (plus ksbot.localsettings),
so that the supervisor and the watchdog both use it and neither has to import the other.

The ssh host and the remote command come from the untracked local.yml (`notify:`, see local.example.yml);
without them nothing is sent. Best effort: it never raises, and says whether the message was sent.
"""
from __future__ import annotations

import re
import subprocess

from ksbot.localsettings import notify_settings  # machine-specific values live in local.yml
from ksbot.procutil import NO_WINDOW

MAX_NOTIFY_CHARS = 1500  # one plain-ASCII report; long enough to carry the cause and the restart steps
_notify_off_logged = False  # log "notifications are off" once, not on every report


def notify(msg: str) -> bool:
    """Send a short plain-ASCII report to the User's assistant over ssh (best effort, never raises). True if sent.
    The ssh host and the remote command come from local.yml; without them nothing is sent."""
    global _notify_off_logged
    settings = notify_settings()
    if settings is None:
        if not _notify_off_logged:
            _notify_off_logged = True
            print("[supervisor] notifications are off: no notify.ssh_host / notify.command in local.yml")
        return False
    ssh_host, command = settings
    clean = re.sub(r"[^A-Za-z0-9 .,:;()/%+=_-]", " ", msg)
    clean = re.sub(r"\s+", " ", clean).strip()[:MAX_NOTIFY_CHARS]
    try:
        res = subprocess.run(["ssh", ssh_host, command.format(msg="Kingshot bot: " + clean)],
                             capture_output=True, text=True, timeout=90, creationflags=NO_WINDOW)
        return res.returncode == 0
    except Exception as e:  # noqa: BLE001
        print(f"[supervisor] could not notify assistant: {e}")
        return False
