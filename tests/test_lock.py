"""Single-instance tap lock: ksbot.lock queueing in the runner, and the supervisor's own lock."""
import importlib.util
import os
import random
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ksbot import lock as L
from ksbot import localsettings
from ksbot import navigation
from ksbot.config import ConfigError, config_from_dict
from ksbot.lock import InstanceLock, acquire_waiting
from ksbot.runner import EXIT_LOCK_TIMEOUT, EXIT_OK, Runner
from ksbot.state import State
from ksbot.tasks.base import TaskResult

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone(timedelta(hours=10)))
GAME = "com.run.tower.defense"


@pytest.fixture(autouse=True)
def home_stub(monkeypatch):
    monkeypatch.setattr(navigation, "ensure_home", lambda ctx: None)


# ------------------------------------------------------------------ the lock itself


def test_second_holder_is_refused_until_the_first_releases(tmp_path):
    path = tmp_path / "ksbot.lock"
    a, b = InstanceLock(path, "live"), InstanceLock(path, "dry-run")
    assert a.try_acquire() and a.held
    assert a.try_acquire()  # idempotent
    assert not b.try_acquire() and not b.held
    holder = b.holder()
    assert holder.pid == os.getpid() and holder.mode == "live" and holder.started
    assert f"pid {os.getpid()}" in holder.describe()
    a.release()
    a.release()  # releasing twice is harmless
    assert b.try_acquire()
    b.release()


def test_context_manager_releases(tmp_path):
    path = tmp_path / "x.lock"
    with InstanceLock(path) as held:
        assert held.held and not InstanceLock(path).try_acquire()
    other = InstanceLock(path)
    assert other.try_acquire()
    other.release()
    with InstanceLock(path):
        with pytest.raises(OSError):
            with InstanceLock(path):
                pass


def test_lock_is_freed_by_the_os_when_the_holder_process_dies(tmp_path):
    path = tmp_path / "ksbot.lock"
    code = ("import sys, time; from ksbot.lock import InstanceLock; "
            f"l = InstanceLock(r'{path}', 'child'); assert l.try_acquire(); "
            "print('held', flush=True); time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        mine = InstanceLock(path)
        assert not mine.try_acquire()
        real_pid = mine.holder().pid  # not child.pid: the venv python.exe may be a launcher stub
        assert real_pid != os.getpid() and mine.holder().mode == "child"
        os.kill(real_pid, signal.SIGTERM)  # hard kill on Windows, no release(): a crash
        child.wait(timeout=10)
        deadline = time.monotonic() + 10
        while not mine.try_acquire():
            assert time.monotonic() < deadline, "lock was not freed after the holder died"
            time.sleep(0.1)
        mine.release()
    finally:
        child.kill()
        child.wait(timeout=10)


# ------------------------------------------------------------------ waiting in the queue


class FakeTime:
    def __init__(self):
        self.t = 0.0
        self.hook = None

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s
        if self.hook:
            self.hook(self.t)


def test_waiter_proceeds_once_the_holder_releases_threads(tmp_path):
    path = tmp_path / "ksbot.lock"
    first = InstanceLock(path, "live")
    assert first.try_acquire()
    messages = []
    threading.Timer(0.4, first.release).start()
    second = InstanceLock(path, "dry-run")
    started = time.monotonic()
    outcome, holder = acquire_waiting(second, timeout_seconds=20, poll_seconds=0.05,
                                      log=messages.append)
    assert outcome == L.ACQUIRED and second.held
    assert 0.3 <= time.monotonic() - started < 10
    assert holder.pid == os.getpid()
    assert len(messages) == 1 and "waiting for another bot instance (pid " in messages[0]
    second.release()


def test_waiting_log_is_rate_limited(tmp_path):
    path = tmp_path / "ksbot.lock"
    holder = InstanceLock(path)
    assert holder.try_acquire()
    ft, messages = FakeTime(), []
    outcome, seen = acquire_waiting(InstanceLock(path), timeout_seconds=300, sleep=ft.sleep,
                                    clock=ft.clock, log=messages.append)
    assert outcome == L.TIMEOUT and seen.pid == os.getpid()
    assert 4 <= len(messages) <= 6  # first at once, then about once a minute over 5 minutes
    holder.release()


def test_timeout_path_and_zero_timeout(tmp_path):
    path = tmp_path / "ksbot.lock"
    holder = InstanceLock(path)
    assert holder.try_acquire()
    ft = FakeTime()
    outcome, _ = acquire_waiting(InstanceLock(path), timeout_seconds=30, sleep=ft.sleep, clock=ft.clock)
    assert outcome == L.TIMEOUT and 30 <= ft.t < 40
    outcome, _ = acquire_waiting(InstanceLock(path), timeout_seconds=0, sleep=ft.sleep, clock=ft.clock)
    assert outcome == L.TIMEOUT
    holder.release()
    outcome, _ = acquire_waiting(InstanceLock(path), timeout_seconds=0, sleep=ft.sleep, clock=ft.clock)
    assert outcome == L.ACQUIRED


def test_stop_while_waiting(tmp_path):
    path = tmp_path / "ksbot.lock"
    holder = InstanceLock(path)
    assert holder.try_acquire()
    ft = FakeTime()
    stop = {"now": False}
    ft.hook = lambda t: stop.update(now=t >= 9)
    outcome, _ = acquire_waiting(InstanceLock(path), timeout_seconds=1200, stop=lambda: stop["now"],
                                 sleep=ft.sleep, clock=ft.clock)
    assert outcome == L.STOPPED and ft.t < 20
    holder.release()


# ------------------------------------------------------------------ the runner


class Clock:
    def __init__(self):
        self.t = T0
        self.on_sleep = None

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)
        if self.on_sleep:
            self.on_sleep()

    def mono(self):
        return (self.t - T0).total_seconds()


class FakeDev:
    last_frame = None

    def connect(self): pass
    def screen_size(self): return (720, 1280)
    def http_proxy(self): return ""
    def foreground_package(self): return GAME
    def screenshot(self): return SimpleNamespace(image=None, id=1)


class Screens:
    def identify(self, frame): return SimpleNamespace(name="HOME")


class Probe:
    """A task that records whether the tap lock was held while it ran."""
    name = "probe"

    def __init__(self, lock=None, raises=None):
        self.lock, self.raises = lock, raises
        self.held_during = []

    def next_due(self, state, now): return now

    def run(self, ctx):
        self.held_during.append(self.lock.held if self.lock else None)
        if self.raises:
            raise self.raises
        return TaskResult("ok", None)


class Budget:
    def __init__(self, boom=False): self.boom = boom

    def new_cycle(self):
        if self.boom:
            raise RuntimeError("cycle blew up")


def make(tmp_path, *, live=False, observe=False, task=None, lock="auto", cfg=None, boom=False):
    config = config_from_dict(cfg or {}, root=tmp_path)
    clock = Clock()
    if lock == "auto":
        lock = InstanceLock(config.lock_path, "live" if live else "dry-run")
    if task is not None and task.lock is None:
        task.lock = lock
    gate = None if observe else SimpleNamespace(tap=lambda *a, **k: None, back=lambda *a, **k: None)
    r = Runner(config, FakeDev(), gate, [task] if task else [], State(), screens=Screens(),
               budget=Budget(boom), live=live, observe_only=observe, now=clock.now, sleep=clock.sleep,
               rng=random.Random(1), lock=lock, lock_clock=clock.mono)
    return r, clock, config, lock


@pytest.mark.parametrize("live", [True, False])
def test_live_and_dry_run_hold_the_lock_during_the_cycle_and_free_it_after(tmp_path, live):
    probe = Probe()
    r, clock, config, lock = make(tmp_path, live=live, task=probe)
    assert r.run(once=True) == EXIT_OK
    assert probe.held_during == [True]
    assert not lock.held
    other = InstanceLock(config.lock_path)
    assert other.try_acquire()  # free while the bot sleeps / after it ends
    other.release()


def test_observe_only_does_not_take_or_wait_for_the_lock(tmp_path):
    config = config_from_dict({}, root=tmp_path)
    blocker = InstanceLock(config.lock_path)
    assert blocker.try_acquire()  # someone else holds it
    lock = InstanceLock(config.lock_path)
    r, clock, _, _ = make(tmp_path, observe=True, lock=lock)
    assert r.run(once=True) == EXIT_OK  # ran straight away, no waiting
    assert not lock.held and clock.t == T0
    blocker.release()


def test_lock_released_when_a_cycle_raises(tmp_path):
    r, clock, config, lock = make(tmp_path, boom=True)
    with pytest.raises(RuntimeError, match="blew up"):
        r.run(once=True)
    assert not lock.held
    other = InstanceLock(config.lock_path)
    assert other.try_acquire()
    other.release()


def test_lock_released_when_a_task_raises(tmp_path):
    probe = Probe(raises=RuntimeError("task boom"))
    r, clock, config, lock = make(tmp_path, task=probe)
    assert r.run(once=True) == EXIT_OK  # the runner isolates task errors
    assert not lock.held and probe.held_during == [True]


def test_runner_queues_behind_another_instance_then_runs(tmp_path):
    probe = Probe()
    r, clock, config, lock = make(tmp_path, live=True, task=probe)
    holder = InstanceLock(config.lock_path, "live")
    assert holder.try_acquire()
    clock.on_sleep = lambda: holder.release() if clock.mono() >= 12 else None
    assert r.run(once=True) == EXIT_OK
    assert probe.held_during == [True] and clock.mono() >= 12
    assert not lock.held


def test_runner_times_out_with_a_distinct_exit_code(tmp_path, capsys):
    probe = Probe()
    r, clock, config, lock = make(tmp_path, live=True, task=probe, cfg={"scheduling": {"lock_wait_minutes": 2}})
    holder = InstanceLock(config.lock_path, "live")
    assert holder.try_acquire()
    assert r.run(once=True) == EXIT_LOCK_TIMEOUT == 4
    assert probe.held_during == []  # never ran a cycle
    assert 120 <= clock.mono() < 130
    err = capsys.readouterr().err
    assert "gave up waiting for another bot instance" in err and f"pid {os.getpid()}" in err
    holder.release()


def test_stop_file_is_honoured_while_queued(tmp_path):
    probe = Probe()
    r, clock, config, lock = make(tmp_path, live=True, task=probe)
    holder = InstanceLock(config.lock_path, "live")
    assert holder.try_acquire()
    clock.on_sleep = lambda: config.stop_file.write_text("") if clock.mono() >= 9 else None
    assert r.run(once=True) == EXIT_OK
    assert probe.held_during == [] and clock.mono() < 60 and not lock.held
    holder.release()


def test_lock_wait_config(tmp_path):
    c = config_from_dict({}, root=tmp_path)
    assert c.scheduling.lock_wait_minutes == 20
    assert c.lock_path == L.lock_dir(tmp_path) / "ksbot.lock"
    assert c.legacy_lock_path == tmp_path / "ksbot.lock"
    absolute = tmp_path / "elsewhere" / "my.lock"
    c = config_from_dict({"paths": {"lock": str(absolute)}}, root=tmp_path)
    assert c.lock_path == absolute and c.legacy_lock_path is None
    assert config_from_dict({"scheduling": {"lock_wait_minutes": 0}}).scheduling.lock_wait_minutes == 0
    with pytest.raises(ConfigError):
        config_from_dict({"scheduling": {"lock_wait_minutes": -1}})


# ------------------------------------------------------------------ supervisor


def load_supervisor():
    spec = importlib.util.spec_from_file_location("ksbot_supervisor_under_test", ROOT / "supervisor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_second_supervisor_refuses_and_launches_no_bot(tmp_path, monkeypatch, capsys):
    sup = load_supervisor()
    monkeypatch.setattr(sup, "SUPERVISOR_LOCK", tmp_path / "ksbot.supervisor.lock")
    first = InstanceLock(sup.SUPERVISOR_LOCK, "supervisor")
    assert first.try_acquire()

    def no_launch(*a, **k):
        raise AssertionError("a bot was launched although another supervisor is running")

    monkeypatch.setattr(sup.subprocess, "Popen", no_launch)
    assert sup.main() == sup.EXIT_ALREADY_RUNNING == 4
    assert "another supervisor is already running" in capsys.readouterr().err
    first.release()


def test_supervisor_holds_its_lock_while_running(tmp_path, monkeypatch):
    sup = load_supervisor()
    monkeypatch.setattr(sup, "SUPERVISOR_LOCK", tmp_path / "ksbot.supervisor.lock")
    monkeypatch.setattr(sup, "ROOT", tmp_path)
    seen = {}

    class FakeProc:
        pid, returncode = 1, 0

        def poll(self):
            seen["locked"] = not InstanceLock(sup.SUPERVISOR_LOCK).try_acquire()
            return 0

        def terminate(self): pass

    monkeypatch.setattr(sup.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(sup.time, "sleep", lambda s: None)
    monkeypatch.setattr(sup, "LOG", tmp_path / "logs" / "ksbot.log")
    monkeypatch.setattr(sup, "restore_normal_priority", lambda: seen.setdefault("priority", True))
    assert sup.main() == 0
    assert seen["priority"] is True
    assert seen["locked"] is True

# ------------------------------------------------------------------ where the lock files live
def test_default_lock_base_is_under_localappdata_without_creating_anything(tmp_path, monkeypatch):
    nowhere = tmp_path / "no-local.yml"
    base = L._resolve_base(nowhere, {"LOCALAPPDATA": str(tmp_path / "LA")})
    assert base == tmp_path / "LA" / "ksbot" / "locks"
    fallback = L._resolve_base(nowhere, {})
    assert fallback == Path.home() / ".local" / "state" / "ksbot" / "locks"
    assert not (tmp_path / "LA").exists()  # resolving never creates folders


def test_lock_folder_is_keyed_by_a_hash_of_the_project_root(tmp_path):
    a, b = tmp_path / "one", tmp_path / "two"
    a.mkdir(), b.mkdir()
    assert L.lock_dir(a) != L.lock_dir(b)
    assert L.lock_dir(a) == L.lock_dir(a) and L.lock_dir(a).parent == L.base_dir()
    assert len(L.lock_dir(a).name) == 12 and str(tmp_path).lower() not in str(L.lock_dir(a).name).lower()
    assert L.lock_file(a, "ksbot.lock") == L.lock_dir(a) / "ksbot.lock"
    assert not L.lock_dir(a).exists()


def test_local_yml_can_move_the_lock_base(tmp_path):
    yml = tmp_path / "local.yml"
    yml.write_text("locks:\n  dir: " + repr(str(tmp_path / "mylocks")) + "\n", encoding="utf-8")
    assert localsettings.lock_dir_override(yml) == tmp_path / "mylocks"
    assert L._resolve_base(yml, {"LOCALAPPDATA": "ignored"}) == tmp_path / "mylocks"
    for bad in ("locks: 3\n", "locks:\n  dir: ''\n", "other: 1\n"):
        yml.write_text(bad, encoding="utf-8")
        assert localsettings.lock_dir_override(yml) is None
    assert localsettings.lock_dir_override(tmp_path / "missing.yml") is None


def test_watchdog_and_supervisor_use_the_shared_resolver(tmp_path):
    import watchdog
    sup = load_supervisor()
    assert sup.SUPERVISOR_LOCK == L.lock_file(sup.ROOT, "ksbot.supervisor.lock")
    holder = InstanceLock(L.lock_file(tmp_path, "ksbot.supervisor.lock"), "t")
    assert not watchdog.supervisor_running(tmp_path)
    assert holder.try_acquire()
    assert watchdog.supervisor_running(tmp_path)
    holder.release()
    assert not (tmp_path / "ksbot.supervisor.lock").exists()  # nothing is written into the project folder


# TRANSITIONAL guard: an old process may still hold the lock in the project folder
HOLD_LEGACY = ("import sys, time; from ksbot.lock import InstanceLock; "
               "l = InstanceLock(sys.argv[1], 'old'); assert l.try_acquire(); "
               "print('held', flush=True); time.sleep(60)")


def test_a_legacy_lock_held_by_an_old_process_blocks_the_new_lock(tmp_path):
    legacy = tmp_path / "ksbot.lock"
    child = subprocess.Popen([sys.executable, "-c", HOLD_LEGACY, str(legacy)], cwd=ROOT,
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        before = InstanceLock(legacy).holder()
        new = InstanceLock(tmp_path / "locks" / "ksbot.lock", "live", legacy=legacy)
        assert not new.try_acquire() and not new.held
        assert InstanceLock(legacy).holder() == before  # never rewritten by the new lock
        free = InstanceLock(tmp_path / "locks" / "ksbot.lock")  # the new lock itself was released again
        assert free.try_acquire()
        free.release()
    finally:
        child.kill()
        child.wait(timeout=10)


def test_a_free_or_missing_legacy_lock_does_not_block_and_is_left_alone(tmp_path):
    legacy = tmp_path / "ksbot.lock"
    new = InstanceLock(tmp_path / "locks" / "ksbot.lock", "live", legacy=legacy)
    assert new.try_acquire() and not legacy.exists()  # missing: not created
    new.release()
    legacy.write_bytes(b"Lleftover")
    assert new.try_acquire()  # present but free: not held
    new.release()
    assert legacy.read_bytes() == b"Lleftover"
