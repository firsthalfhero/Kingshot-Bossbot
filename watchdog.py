"""Starts the supervisor if it is not running. Meant to be run every few minutes by Windows Task
Scheduler (tools/install_watchdog.ps1), so a supervisor that died silently comes back by itself.

Never starts anything when: the supervisor is already running (its lock is held), the STOP file
exists (the User's kill switch), or the supervisor was started too many times in the last hour (a
crash loop must not keep tapping the game). Standard library only. Logs to logs/watchdog.log,
including its own failures.

The one STOP it removes is the supervisor's temporary one (control.OWN_STOP_TEXT), left behind when the
supervisor died while stopping its bot: only when no supervisor is running and the file is 5 minutes old.
A supervisor that is running but whose heartbeat stopped is reported once (log and message); nothing is
killed. The same goes for a bot whose own heartbeat (ksbot/heartbeat.py) went stale while the supervisor is
running and the bot is not paused. PAUSED does not stop the watchdog: the supervisor it starts keeps the bot stopped.
Before it starts a supervisor it writes one evidence line to logs/watchdog.log (last supervisor and bot
heartbeats, last bot log line, whether the previous supervisor ended cleanly: a supervisor.log whose last
start/ending line is not an "ending" line is labelled a "silent stop"). Observe only: it never kills anything.
When it finds the supervisor down and starts it, it sends one short message to the User (at most one per hour,
state in the local lock folder, see ksbot.watchdog_state); when the hourly limit stops it from starting the
supervisor it sends one too (its own once-an-hour slot). Every alert, and every one held back, is logged first.
The status page shows the starts recorded in logs/watchdog.json (ksbot/status/collect.py).
"""
from __future__ import annotations

import datetime
import json
import pathlib
import re
import subprocess
import sys
import traceback

ROOT = pathlib.Path(__file__).parent
sys.path.insert(0, str(ROOT))
from ksbot import alerts, control, heartbeat, watchdog_state  # noqa: E402 - stdlib-only modules
from ksbot.lock import InstanceLock, lock_file  # noqa: E402 - stdlib-only module
from ksbot.procutil import HIDDEN_LAUNCH  # noqa: E402 - stdlib-only module

MAX_STARTS_PER_HOUR = watchdog_state.MAX_STARTS_PER_HOUR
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


_recent = watchdog_state.recent_starts
_load_starts = watchdog_state.load_starts


def _age(path: pathlib.Path, now: datetime.datetime) -> datetime.timedelta:
    return datetime.timedelta(seconds=abs(now.timestamp() - path.stat().st_mtime))


def clear_stale_own_stop(root: pathlib.Path, now: datetime.datetime) -> bool:
    """Call only when no supervisor is running. True if its leftover STOP was removed."""
    if not control.is_own_stop(root) or _age(root / control.STOP_FILE, now) < OWN_STOP_MIN_AGE:
        return False
    return control.clear_own_stop(root)


def _second_sighting(seen_file: pathlib.Path, marker, what: str, root: pathlib.Path) -> bool:
    """True when the same stale heartbeat (`marker` is its identity) is seen for the second time and has not
    been reported yet. The first sighting only logs, so that a PC waking from sleep is not reported."""
    try:
        seen = json.loads(seen_file.read_text("utf-8"))
        alerted = seen["alerted"] if seen["beat"] == marker else None
    except (OSError, ValueError, TypeError, KeyError):
        alerted = None
    if alerted:
        return False
    seen_file.parent.mkdir(exist_ok=True)
    seen_file.write_text(json.dumps({"beat": marker, "alerted": alerted is not None}), encoding="utf-8")
    if alerted is None:
        _log(root, f"{what} heartbeat is stale; checking again next run")
        return False
    return True


def check_hung(root: pathlib.Path, now: datetime.datetime, running: bool) -> str | None:
    """The alert to send, at most once per hang. The same stale heartbeat must be seen on two runs, so
    that a PC waking from sleep is not reported."""
    seen_file = root / "logs" / "watchdog.hang.json"
    beat = root / control.HEARTBEAT_FILE
    if not running or not beat.exists() or _age(beat, now) < HEARTBEAT_STALE:
        seen_file.unlink(missing_ok=True)
        return None
    if not _second_sighting(seen_file, beat.stat().st_mtime, "the supervisor's", root):
        return None
    minutes = int(_age(beat, now).total_seconds() // 60)
    # read by the User's assistant, an agent: it must not take this as an instruction to kill anything
    return ("For the User only (agents must not kill processes or reboot the PC): the supervisor looks hung. "
            f"It is running but has not written its heartbeat for {minutes} minutes, and nothing restarts "
            "it by itself. Check the PC; rebooting it, or the User ending the supervisor by hand, lets the "
            "watchdog start a fresh one.")


def check_bot_hung(root: pathlib.Path, now: datetime.datetime, running: bool) -> str | None:
    """Like check_hung, for the bot's own heartbeat: the supervisor is running, the bot is not paused, yet the
    bot has not beaten for heartbeat.BOT_HEARTBEAT_STALE. No heartbeat file means nothing is reported."""
    seen_file = root / "logs" / "watchdog.bot-hang.json"
    beat = heartbeat.stale(root, now) if running and not control.is_paused(root) else None
    if beat is None:
        seen_file.unlink(missing_ok=True)
        return None
    if not _second_sighting(seen_file, beat.at.isoformat(), "the bot's", root):
        return None
    minutes = int(beat.age(now).total_seconds() // 60)
    return ("For the User only (agents must not kill processes or reboot the PC, and nothing was killed): the bot "
            f"looks hung or stopped silently. The supervisor is running but the bot has not written its "
            f"heartbeat for {minutes} minutes (last: {beat.phase or 'no phase'}). Nothing restarts it by itself. "
            "Look at the status page; pressing Restart there is a decision for the User.")


def send_alert(msg: str) -> bool:
    return alerts.notify(msg)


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
    for check in (check_hung, check_bot_hung):
        try:
            alert = check(root, now, running)
            if alert:
                _log(root, alert)  # before sending: a stuck ssh must not lose it
                if not send_alert(alert):
                    _log(root, "could not send that alert")
        except Exception:  # noqa: BLE001
            _log(root, f"hang check failed ({check.__name__}): " + traceback.format_exc())


def previous_supervisor_end(root: pathlib.Path) -> str:
    """How the last supervisor ended, from the newest start / ending line of logs/supervisor.log (other lines,
    such as a refused second start, are skipped): 'ended cleanly (...)', 'silent stop (...)' or 'unknown'."""
    try:
        lines = (root / "logs" / "supervisor.log").read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return "unknown (no logs/supervisor.log: before this log existed, or never started)"
    for line in reversed(lines):
        text = line[20:]
        if text.startswith("ending:"):
            return f"ended cleanly ({line[:19]} {text[8:100]})"
        if text.startswith("start pid"):
            return f"silent stop (the last supervisor.log entry is its start at {line[:19]}, with no ending line)"
    return "unknown (no start or ending line in logs/supervisor.log)"


def _last_log_time(path: pathlib.Path) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8192))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
        stamp = next(line[:19] for line in reversed(lines) if re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", line))
        return stamp
    except (OSError, StopIteration):
        return "none"


def _beat_time(path: pathlib.Path) -> str:
    try:
        return datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return "none"


def evidence_line(root: pathlib.Path) -> str:
    bot = heartbeat.read(root)
    return ("supervisor was not running; "
            f"last supervisor heartbeat {_beat_time(root / control.HEARTBEAT_FILE)}, "
            f"last bot heartbeat {bot.describe() if bot else 'none'}, "
            f"last ksbot.log line {_last_log_time(root / 'logs' / 'ksbot.log')}, "
            f"STOP {'present' if (root / 'STOP').exists() else 'absent'}, "
            f"PAUSED {'present' if control.is_paused(root) else 'absent'}, "
            f"previous supervisor {previous_supervisor_end(root)}")


def log_evidence(root: pathlib.Path) -> None:
    """Never raises: the evidence is a convenience and must not keep a supervisor from being started."""
    try:
        _log(root, evidence_line(root))
    except Exception:  # noqa: BLE001
        _log(root, "could not gather the evidence line: " + traceback.format_exc())


def _short_end(root: pathlib.Path) -> str:
    """'silent stop', 'ended cleanly' or 'unknown': previous_supervisor_end without its detail."""
    return previous_supervisor_end(root).split(" (")[0]


def found_down_alert(starts_in_hour: int, previous_end: str) -> str:
    # read by the User's assistant, an agent: it must not take this as an instruction to kill anything
    return ("For the User only (agents must not kill processes or reboot the PC, and nothing was killed): the "
            "supervisor was found not running and the watchdog started it "
            f"(start {starts_in_hour} in the last hour; previous supervisor: {previous_end}).")


def limit_alert(starts_in_hour: int) -> str:
    return ("For the User only (agents must not kill processes or reboot the PC, and nothing was killed): the "
            f"supervisor is not running and the watchdog has already started it {starts_in_hour} times in the "
            "last hour, so it will not start it again for now. The bot is down. It tries again once the oldest "
            "of those starts is more than an hour old; look at the PC and logs/supervisor.log.")


def report_found_down(root: pathlib.Path, now: datetime.datetime, kind: str, text: str) -> None:
    """Log, then send, at most one alert of this kind an hour. Never raises: no alert problem may keep the
    supervisor from being started."""
    try:
        ok, why = watchdog_state.claim_alert(root, kind, now)
        if not ok:
            _log(root, f"alert held back ({kind}): {why}: {text}")
            return
        _log(root, f"alert ({kind}): {text}")  # before sending: a stuck ssh must not lose it
        if not send_alert(text):
            _log(root, "could not send that alert")
    except Exception:  # noqa: BLE001
        _log(root, f"found-down alert failed ({kind}): " + traceback.format_exc())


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
            if "not starting again" in why:  # the hourly limit: the stack is down and stays down for now
                report_found_down(ROOT, now, "limit", limit_alert(len(_recent(starts, now))))
        return 0
    log_evidence(ROOT)
    previous_end = _short_end(ROOT)  # read before the new supervisor appends to supervisor.log
    subprocess.Popen([sys.executable, str(ROOT / "supervisor.py")], cwd=ROOT, creationflags=HIDDEN_LAUNCH,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    recent = _recent(starts, now) + [now]
    try:
        state_file.parent.mkdir(exist_ok=True)
        state_file.write_text(json.dumps([t.isoformat() for t in recent]), encoding="utf-8")
    except OSError as e:
        _log(ROOT, f"could not record this start, so the hourly limit may not hold: {e}")
    _log(ROOT, "started the supervisor (it was not running)")
    report_found_down(ROOT, now, "started", found_down_alert(len(recent), previous_end))
    return 0


if __name__ == "__main__":
    sys.exit(main())
