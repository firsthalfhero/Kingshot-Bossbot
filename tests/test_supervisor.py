"""The supervisor's alert text: it must make sense to a reader who has not seen the code."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("supervisor", ROOT / "supervisor.py")
sup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sup)


def test_planned_stop_says_so_and_how_to_resume():
    msg = sup.describe_exit(0, True, "STOP file present: exiting", "building queue 1 finishes 22:44")
    assert msg.startswith("Planned stop, not a fault") and "on purpose" in msg
    assert "delete the file STOP" in msg and "supervisor.py" in msg
    assert "building queue 1 finishes 22:44" in msg


def test_unplanned_exit_gives_code_last_line_and_restart_steps():
    msg = sup.describe_exit(1, False, "Traceback in runner", "alliance auto-join expires 22:31")
    assert msg.startswith("Unexpected stop") and "exited with code 1" in msg
    assert "Traceback in runner" in msg and "delete the file STOP" in msg


def test_status_line_is_in_plain_words(tmp_path, monkeypatch):
    state = {"queue_end": {"0": "2026-12-06T22:44:47+11:00", "1": "2026-12-06T16:01:59+11:00"},
             "training_end": {"infantry": "2026-12-06T15:22:09+11:00"},
             "research_end": None, "research_idle": True,
             "auto_join_expiry": "2026-12-06T22:31:50+11:00",
             "tasks": {"construction": {"last_result": "ok"}, "tech_research": {"last_result": "skipped"}}}
    f = tmp_path / "state.json"
    f.write_text(json.dumps(state))
    monkeypatch.setattr(sup, "STATE", f)
    line = sup.status_line()
    assert "building queue 1 finishes" in line and "building queue 2 finishes" in line
    assert "infantry training finishes" in line and "no tech research running" in line
    assert "alliance auto-join expires" in line
    assert "construction ok, tech_research skipped" in line


def test_status_line_survives_a_missing_state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sup, "STATE", tmp_path / "missing.json")
    assert sup.status_line() == "state unreadable"


def test_message_survives_the_ascii_filter_and_fits_the_cap():
    import re

    from ksbot import alerts
    msg = sup.describe_exit(0, True, "x", "a; b")
    clean = re.sub(r"[^A-Za-z0-9 .,:;()/%+=_-]", " ", msg)
    clean = re.sub(r"\s+", " ", clean).strip()
    assert "delete the file STOP" in clean and len(clean) <= alerts.MAX_NOTIFY_CHARS


def test_the_supervisor_owns_the_status_page_and_stops_unmanaged_copies_first(monkeypatch):
    calls = []

    class Done:
        stdout = "111 222\n"

    class Child:
        pid = 333

        def poll(self):
            return None

    monkeypatch.setattr(sup.subprocess, "run", lambda cmd, **kw: calls.append(("run", cmd[-1])) or Done())
    monkeypatch.setattr(sup.subprocess, "Popen", lambda cmd, **kw: calls.append(("popen", cmd[1])) or Child())
    child = sup.start_status_page()
    assert child.pid == 333
    kinds = [k for k, _ in calls]
    assert kinds == ["run", "popen"]  # orphans are stopped BEFORE our own copy starts
    assert "status_server[.]py" in calls[0][1] and calls[1][1].endswith("status_server.py")


def test_status_page_problems_never_stop_the_supervisor(monkeypatch):
    def boom(*a, **k):
        raise OSError("no powershell")

    monkeypatch.setattr(sup.subprocess, "run", boom)
    monkeypatch.setattr(sup.subprocess, "Popen", boom)
    assert sup.start_status_page() is None  # swallowed, not raised
    assert sup.kill_orphan_status_pages() == 0


class FakeWindows:
    """Stands in for kernel32 and ntdll, so no test touches a real process priority."""

    def __init__(self, cpu, memory, io, fail=()):
        self.cpu, self.memory, self.io, self.fail, self.sets = cpu, memory, io, fail, []

    def GetCurrentProcess(self):
        return -1

    def GetPriorityClass(self, handle):
        return self.cpu

    def SetPriorityClass(self, handle, value):
        if "cpu" in self.fail:
            return 0
        self.sets.append(("cpu", value))
        return 1

    def GetProcessInformation(self, handle, info, ref, size):
        ref._obj.value = self.memory
        return 1

    def SetProcessInformation(self, handle, info, ref, size):
        if "memory" in self.fail:
            raise OSError("blocked")
        self.sets.append(("memory", ref._obj.value))
        return 1

    def NtQueryInformationProcess(self, handle, info, ref, size, returned):
        ref._obj.value = self.io
        return 0

    def NtSetInformationProcess(self, handle, info, ref, size):
        if "io" in self.fail:
            return -1073741727  # STATUS_PRIVILEGE_NOT_HELD
        self.sets.append(("io", ref._obj.value))
        return 0


def run_priority(monkeypatch, fake):
    monkeypatch.setattr(sup.sys, "platform", "win32")
    monkeypatch.setattr(sup, "_win_dlls", lambda: (fake, fake))
    sup.restore_normal_priority()
    return fake.sets


@pytest.mark.parametrize("cpu_class", [0x4000, 0x40])  # below normal, idle
def test_low_priority_is_raised_to_normal(monkeypatch, cpu_class):
    sets = run_priority(monkeypatch, FakeWindows(cpu_class, memory=4, io=1))
    assert sets == [("cpu", 0x20), ("memory", 5), ("io", 2)]


@pytest.mark.parametrize("cpu_class, io", [(0x20, 2), (0x8000, 2), (0x80, 3)])  # normal, above normal, high
def test_normal_or_higher_priority_is_left_alone(monkeypatch, cpu_class, io):
    assert run_priority(monkeypatch, FakeWindows(cpu_class, memory=5, io=io)) == []


def test_priority_failures_are_warnings_and_do_not_block_the_other_settings(monkeypatch, capsys):
    assert run_priority(monkeypatch, FakeWindows(0x4000, memory=4, io=1, fail=("cpu", "io"))) == [("memory", 5)]
    err = capsys.readouterr().err
    assert "could not raise CPU priority" in err and "could not raise I/O priority" in err
    assert run_priority(monkeypatch, FakeWindows(0x4000, memory=4, io=1, fail=("memory",))) == [
        ("cpu", 0x20), ("io", 2)]
    assert "could not raise memory priority" in capsys.readouterr().err


def test_priority_check_survives_missing_windows_libraries(monkeypatch, capsys):
    def boom():
        raise OSError("no kernel32")

    monkeypatch.setattr(sup.sys, "platform", "win32")
    monkeypatch.setattr(sup, "_win_dlls", boom)
    sup.restore_normal_priority()
    assert "could not check process priority" in capsys.readouterr().err


def test_priority_is_untouched_outside_windows(monkeypatch):
    monkeypatch.setattr(sup.sys, "platform", "linux")
    monkeypatch.setattr(sup, "_win_dlls", lambda: pytest.fail("called outside Windows"))
    sup.restore_normal_priority()


# ---- the evidence log (logs/supervisor.log)

@pytest.fixture
def evidence(tmp_path, monkeypatch):
    monkeypatch.setenv(sup.SUPERVISOR_LOG_ENV, str(tmp_path / "logs" / "supervisor.log"))
    return tmp_path / "logs" / "supervisor.log"


def test_log_event_appends_timestamped_lines_and_never_raises(evidence, tmp_path, monkeypatch):
    sup.log_event("first")
    sup.log_event("second")
    lines = evidence.read_text(encoding="utf-8").splitlines()
    assert [l[20:] for l in lines] == ["first", "second"] and lines[0][4] == "-"
    evidence.unlink()
    evidence.mkdir()  # a folder where the file should be
    sup.log_event("lost")  # must not raise
    monkeypatch.setenv(sup.SUPERVISOR_LOG_ENV, str(tmp_path / "file" / "x" / "supervisor.log"))
    (tmp_path / "file").write_text("not a folder")
    sup.log_event("lost too")


def test_end_logs_the_reason_and_returns_the_code(evidence):
    assert sup.end("the bot exited; no auto-restart", 3) == 3
    assert evidence.read_text(encoding="utf-8").endswith("ending: the bot exited; no auto-restart (exit code 3)\n")


def test_ancestry_lists_the_parents_and_survives_failures(monkeypatch):
    seen = {}

    class Done:
        stdout = "100 python.exe\n 50   node.exe \n\n"

    def fake_run(cmd, **kw):
        seen.update(kw)
        return Done()

    monkeypatch.setattr(sup.sys, "platform", "win32")
    monkeypatch.setattr(sup.subprocess, "run", fake_run)
    assert sup.ancestry(100) == "100 python.exe <- 50 node.exe"
    assert seen["timeout"] <= 30 and "creationflags" in seen  # bounded, and no console window

    def boom(*a, **k):
        raise OSError("no powershell")

    monkeypatch.setattr(sup.subprocess, "run", boom)
    assert sup.ancestry(100).startswith("unknown")
    monkeypatch.setattr(sup.sys, "platform", "linux")
    assert sup.ancestry(100).startswith("unknown")


def test_an_uncaught_error_leaves_an_ending_line_and_propagates(evidence, monkeypatch):
    def boom():
        raise RuntimeError("it broke")

    monkeypatch.setattr(sup, "_main", boom)
    with pytest.raises(RuntimeError):
        sup.main()
    assert "ending: uncaught RuntimeError: it broke" in evidence.read_text(encoding="utf-8")


def test_a_refused_second_start_is_logged_without_a_start_line(evidence, tmp_path, monkeypatch):
    from ksbot.lock import InstanceLock
    path = tmp_path / "held.lock"
    monkeypatch.setattr(sup, "SUPERVISOR_LOCK", path)
    monkeypatch.setattr(sup, "ROOT", tmp_path)
    with InstanceLock(path, "supervisor"):
        assert sup._main() == sup.EXIT_ALREADY_RUNNING
    text = evidence.read_text(encoding="utf-8")
    assert "refused: another supervisor is already running" in text and "start pid" not in text
