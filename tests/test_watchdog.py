import datetime as dt
import json
import os
import re

import pytest

import watchdog
from ksbot import control

NOW = dt.datetime(2026, 12, 7, 19, 0)


def test_running_supervisor_is_left_alone(tmp_path):
    assert watchdog.decide(tmp_path, NOW, True, [])[0] == "skip"


def test_starts_when_not_running(tmp_path):
    assert watchdog.decide(tmp_path, NOW, False, [])[0] == "start"


def test_stop_file_blocks_start(tmp_path):
    (tmp_path / "STOP").write_text("")
    action, why = watchdog.decide(tmp_path, NOW, False, [])
    assert action == "skip" and "STOP" in why


def test_crash_loop_is_limited(tmp_path):
    starts = [NOW - dt.timedelta(minutes=m) for m in (5, 20, 40)]
    assert watchdog.decide(tmp_path, NOW, False, starts)[0] == "skip"
    old = [NOW - dt.timedelta(minutes=m) for m in (65, 90, 120)]
    assert watchdog.decide(tmp_path, NOW, False, old)[0] == "start"


def test_probe_sees_a_held_lock(tmp_path):
    from ksbot.lock import InstanceLock, lock_file
    lock = InstanceLock(lock_file(tmp_path, "ksbot.supervisor.lock"), "t")
    assert not watchdog.supervisor_running(tmp_path)
    assert lock.try_acquire()
    assert watchdog.supervisor_running(tmp_path)
    lock.release()


class Launches(list):
    def __call__(self, cmd, **kw):
        self.append(cmd[-1])


@pytest.fixture
def run(tmp_path, monkeypatch):
    """watchdog.main() against tmp_path: no process is ever started and no message ever sent."""
    launches, alerts = Launches(), []
    monkeypatch.setattr(watchdog, "ROOT", tmp_path)
    monkeypatch.setattr(watchdog.subprocess, "Popen", launches)
    monkeypatch.setattr(watchdog, "send_alert", lambda msg: alerts.append(msg) or True)
    return tmp_path, launches, alerts


def log_text(root):
    return (root / "logs" / "watchdog.log").read_text(encoding="utf-8")


def age(path, minutes):
    t = dt.datetime.now().timestamp() - minutes * 60
    os.utime(path, (t, t))


def test_a_stop_file_left_by_a_dead_supervisor_is_removed_and_the_stack_started(run):
    root, launches, _ = run
    control.write_own_stop(root)
    age(root / "STOP", 6)
    assert watchdog.main() == 0
    assert not (root / "STOP").exists() and len(launches) == 1
    assert "removed the STOP file" in log_text(root)


def test_a_fresh_supervisor_stop_file_is_left_for_the_bot_to_see(run):
    root, launches, _ = run
    control.write_own_stop(root)
    assert watchdog.main() == 0
    assert (root / "STOP").exists() and not launches


@pytest.mark.parametrize("text", ["", "\n", "stop", "stopped from the status page"])
def test_any_other_stop_file_is_never_removed(run, text):
    root, launches, _ = run
    (root / "STOP").write_text(text)
    age(root / "STOP", 60 * 24 * 30)
    assert watchdog.main() == 0
    assert (root / "STOP").exists() and not launches


def test_the_stop_file_of_a_running_supervisor_is_left_alone(run, monkeypatch):
    root, launches, _ = run
    control.write_own_stop(root)
    age(root / "STOP", 6)
    monkeypatch.setattr(watchdog, "supervisor_running", lambda r: True)
    assert watchdog.main() == 0
    assert (root / "STOP").exists() and not launches


def test_a_hung_supervisor_is_reported_once_and_only_on_the_second_sighting(run, monkeypatch):
    root, launches, alerts = run
    monkeypatch.setattr(watchdog, "supervisor_running", lambda r: True)
    (root / "logs").mkdir()
    beat = root / control.HEARTBEAT_FILE
    beat.write_text("x")
    age(beat, 20)
    watchdog.main()
    assert not alerts  # could be a PC that has just woken
    for _ in range(3):
        watchdog.main()
    assert len(alerts) == 1 and "looks hung" in alerts[0] and "looks hung" in log_text(root)
    # it goes to an agent: addressed to the User, and nothing in it is lost to notify's ASCII filter
    assert alerts[0].startswith("For the User only (agents must not kill processes")
    assert re.fullmatch(r"[A-Za-z0-9 .,:;()/%+=_-]+", alerts[0])
    beat.write_text("y")  # it came back
    watchdog.main()
    age(beat, 30)  # and hung again: a new report
    watchdog.main()
    watchdog.main()
    assert len(alerts) == 2 and not launches


def test_a_failed_alert_is_logged(run, monkeypatch):
    root, _, _ = run
    monkeypatch.setattr(watchdog, "supervisor_running", lambda r: True)
    monkeypatch.setattr(watchdog, "send_alert", lambda msg: False)
    (root / "logs").mkdir()
    (root / control.HEARTBEAT_FILE).write_text("x")
    age(root / control.HEARTBEAT_FILE, 20)
    watchdog.main()
    watchdog.main()
    assert "could not send that alert" in log_text(root)


@pytest.mark.parametrize("beat_age, running", [(1, True), (None, True), (60, False)])
def test_no_hang_report_without_a_stale_heartbeat_of_a_running_supervisor(run, monkeypatch, beat_age, running):
    root, _, alerts = run
    monkeypatch.setattr(watchdog, "supervisor_running", lambda r: running)
    if beat_age is not None:
        (root / "logs").mkdir()
        (root / control.HEARTBEAT_FILE).write_text("x")
        age(root / control.HEARTBEAT_FILE, beat_age)
    watchdog.main()
    watchdog.main()
    assert not alerts


@pytest.mark.parametrize("content", ["", "{", "null", "5", "[1, 2]", '{"a": 1}', b"\xff\xfe",
                                     '["2026-12-07T10:00:00+11:00"]'])
def test_a_corrupt_start_record_does_not_stop_the_watchdog(run, content):
    root, launches, _ = run
    (root / "logs").mkdir()
    path = root / "logs" / "watchdog.json"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    assert watchdog.main() == 0
    assert len(launches) == 1 and json.loads(path.read_text("utf-8"))


def test_starts_recorded_in_the_future_do_not_block(tmp_path):
    ahead = [NOW + dt.timedelta(hours=h) for h in (1, 2, 3)]
    assert watchdog.decide(tmp_path, NOW, False, ahead)[0] == "start"


def test_a_failed_launch_is_logged_and_not_counted(run, monkeypatch):
    root, _, _ = run

    def boom(*a, **k):
        raise OSError("no python")

    monkeypatch.setattr(watchdog.subprocess, "Popen", boom)
    assert watchdog.main() == 1
    assert "watchdog failed" in log_text(root) and "no python" in log_text(root)
    assert not (root / "logs" / "watchdog.json").exists()


def test_any_error_is_logged(run, monkeypatch):
    root, _, _ = run

    def boom(r):
        raise PermissionError("lock file")

    monkeypatch.setattr(watchdog, "supervisor_running", boom)
    assert watchdog.main() == 1
    assert "lock file" in log_text(root)


@pytest.mark.parametrize("blocked", ["watchdog.json", "watchdog.log"])
def test_an_unwritable_record_or_log_does_not_block_the_start(run, blocked):
    root, launches, _ = run
    (root / "logs" / blocked).mkdir(parents=True)  # a folder where the file should be
    assert watchdog.main() == 0
    assert len(launches) == 1


def test_paused_does_not_stop_the_watchdog(run):
    root, launches, _ = run
    control.set_paused(root, True)
    assert watchdog.main() == 0
    assert len(launches) == 1 and control.is_paused(root)


def test_a_broken_hang_check_does_not_block_the_start(run):
    root, launches, _ = run
    (root / "logs" / "watchdog.hang.json").mkdir(parents=True)
    assert watchdog.main() == 0
    assert len(launches) == 1 and "hang check failed" in log_text(root)


@pytest.mark.parametrize("code, sent", [(0, True), (255, False)])
def test_the_alert_goes_through_the_supervisors_notify(monkeypatch, code, sent):
    import supervisor

    class Done:
        returncode = code

    calls = []
    monkeypatch.setattr(supervisor, "notify_settings", lambda: ("some-host", "say {msg}"))  # local.yml is untracked
    monkeypatch.setattr(supervisor.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)) or Done())
    assert watchdog.send_alert("The supervisor looks hung") is sent
    assert calls[0][0][0] == "ssh" and calls[0][1]["timeout"] < 120  # inside the task's 2 minute limit
