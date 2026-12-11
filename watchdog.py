"""Starts the supervisor if it is not running. Meant to be run every few minutes by Windows Task
Scheduler (tools/install_watchdog.ps1), so a supervisor that died silently comes back by itself.

Never starts anything when: the supervisor is already running (its lock is held), the STOP file
exists (the User's kill switch), or the supervisor was started too many times in the last hour (a
crash loop must not keep tapping the game). Standard library only. Logs to logs/watchdog.log,
including its own failures.

The one STOP it removes is the supervisor's temporary one (control.OWN_STOP_TEXT), left behind when the
supervisor died while stopping its bot: only when no supervisor is running and the file is 5 minutes old.
A supervisor that is running but whose heartbeat stopped is reported once (log and message); nothing is
killed. PAUSED does not stop the watchdog: the supervisor it starts keeps the bot stopped.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import subprocess
import sys
import traceback

ROOT = pathlib.Path(__file__).parent
sys.path.insert(0, str(ROOT))
from ksbot import control  # noqa: E402 - stdlib-only module
from ksbot.lock import InstanceLock, lock_file  # noqa: E402 - stdlib-only module
from ksbot.procutil import HIDDEN_LAUNCH  # noqa: E402 - stdlib-only module

MAX_STARTS_PER_HOUR = 3
OWN_STOP_MIN_AGE = datetime.timedelta(minutes=5)
HEARTBEAT_STALE = datetime.timedelta(minutes=15)  # the loop's slowest turn (diagnosis, ssh) is under 10


def supervisor_running(root: pathlib.Path) -> bool:
    lock = InstanceLock(lock_file(root, "ksbot.supervisor.lock"), "watchdog probe",
                        legacy=root / "ksbot.supervisor.lock")
    if lock.try_acquire():
        lock.release()
        return False
    return True


def decide(root: pathlib.Path, now: datetime.datetime, running: bool,
           starts: list[datetime.datetime]) -> tuple[str, str]:
    """('start' | 'skip', why)."""
    if running:
        return "skip", "supervisor is running"
    if (root / "STOP").exists():
        return "skip", "STOP file present (kill switch): not starting"
    recent = _recent(starts, now)
    if len(recent) >= MAX_STARTS_PER_HOUR:
        return "skip", f"already started {len(recent)} times in the last hour: not starting again"
    return "start", "supervisor is not running"


def _recent(starts: list[datetime.datetime], now: datetime.datetime) -> list[datetime.datetime]:
    """Starts within the last hour. A time in the future (the clock was set back) does not count."""
    return [t for t in starts if datetime.timedelta(0) <= now - t < datetime.timedelta(hours=1)]


def _load_starts(path: pathlib.Path) -> list[datetime.datetime]:
    try:
        return [datetime.datetime.fromisoformat(s).replace(tzinfo=None)
                for s in json.loads(path.read_text("utf-8"))]
    except (OSError, ValueError, TypeError):
        return []


def _age(path: pathlib.Path, now: datetime.datetime) -> datetime.timedelta:
    return datetime.timedelta(seconds=abs(now.timestamp() - path.stat().st_mtime))


def clear_stale_own_stop(root: pathlib.Path, now: datetime.datetime) -> bool:
    """Call only when no supervisor is running. True if its leftover STOP was removed."""
    if not control.is_own_stop(root) or _age(root / control.STOP_FILE, now) < OWN_STOP_MIN_AGE:
        return False
    return control.clear_own_stop(root)


def check_hung(root: pathlib.Path, now: datetime.datetime, running: bool) -> str | None:
    """The alert to send, at most once per hang. The same stale heartbeat must be seen on two runs, so
    that a PC waking from sleep is not reported."""
    seen_file = root / "logs" / "watchdog.hang.json"
    beat = root / control.HEARTBEAT_FILE
    if not running or not beat.exists() or _age(beat, now) < HEARTBEAT_STALE:
        seen_file.unlink(missing_ok=True)
        return None
    mtime = beat.stat().st_mtime
    try:
        seen = json.loads(seen_file.read_text("utf-8"))
        alerted = seen["alerted"] if seen["beat"] == mtime else None
    except (OSError, ValueError, TypeError, KeyError):
        alerted = None
    if alerted:
        return None
    seen_file.write_text(json.dumps({"beat": mtime, "alerted": alerted is not None}), encoding="utf-8")
    if alerted is None:
        _log(root, "the supervisor's heartbeat is stale; checking again next run")
        return None
    minutes = int(_age(beat, now).total_seconds() // 60)
    # read by the User's assistant, an agent: it must not take this as an instruction to kill anything
    return ("For the User only (agents must not kill processes or reboot the PC): the supervisor looks hung. "
            f"It is running but has not written its heartbeat for {minutes} minutes, and nothing restarts "
            "it by itself. Check the PC; rebooting it, or the User ending the supervisor by hand, lets the "
            "watchdog start a fresh one.")


def send_alert(msg: str) -> bool:
    import supervisor  # here, so that a broken supervisor.py cannot stop the watchdog from running

    return supervisor.notify(msg)


def _log(root: pathlib.Path, msg: str) -> None:
    """Never raises: a log that cannot be written must not keep the supervisor from being started."""
    try:
        (root / "logs").mkdir(exist_ok=True)
        line = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
        with open(root / "logs" / "watchdog.log", "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def main() -> int:
    try:
        return run()
    except Exception:  # noqa: BLE001 - under pythonw an uncaught error would leave no trace
        _log(ROOT, "watchdog failed: " + traceback.format_exc())
        return 1


def report_hung(root: pathlib.Path, now: datetime.datetime, running: bool) -> None:
    """Never raises: reporting a hang must not get in the way of starting a supervisor."""
    try:
        alert = check_hung(root, now, running)
        if alert:
            _log(root, alert)  # before sending: a stuck ssh must not lose it
            if not send_alert(alert):
                _log(root, "could not send that alert")
    except Exception:  # noqa: BLE001
        _log(root, "hang check failed: " + traceback.format_exc())


def run() -> int:
    now = datetime.datetime.now()
    state_file = ROOT / "logs" / "watchdog.json"
    starts = _load_starts(state_file)
    running = supervisor_running(ROOT)
    if not running and clear_stale_own_stop(ROOT, now):
        _log(ROOT, "removed the STOP file a dead supervisor left behind (its own temporary one)")
    report_hung(ROOT, now, running)
    action, why = decide(ROOT, now, running, starts)
    if action == "skip":
        if "not starting" in why:  # the running case is the normal one: keep the log quiet
            _log(ROOT, why)
        return 0
    subprocess.Popen([sys.executable, str(ROOT / "supervisor.py")], cwd=ROOT, creationflags=HIDDEN_LAUNCH,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    recent = _recent(starts, now) + [now]
    try:
        state_file.parent.mkdir(exist_ok=True)
        state_file.write_text(json.dumps([t.isoformat() for t in recent]), encoding="utf-8")
    except OSError as e:
        _log(ROOT, f"could not record this start, so the hourly limit may not hold: {e}")
    _log(ROOT, "started the supervisor (it was not running)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
