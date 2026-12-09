"""Automated emulator recovery (ksbot/recovery.py): fakes only (clock, sleep, device, emulator)."""
import logging
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_emulator import BOT, FakeBackend

from ksbot import control, navigation
from ksbot import emulator as E
from ksbot.config import config_from_dict
from ksbot.device import DeviceError, DeviceHealth, DeviceTimeout
from ksbot.recovery_state import next_preventive
from ksbot.runner import EXIT_OK, EXIT_PREFLIGHT, Runner, build_emulator_control
from ksbot.state import State
from ksbot.tasks.base import TaskResult

TZ = timezone(timedelta(hours=10))
T0 = datetime(2026, 12, 9, 12, 0, tzinfo=TZ)
MIN = timedelta(minutes=1)
GAME = "com.run.tower.defense"


@pytest.fixture(autouse=True)
def home_stub(monkeypatch):
    calls = []
    monkeypatch.setattr(navigation, "ensure_home", lambda ctx: calls.append(1))
    return calls


class Clock:
    def __init__(self, start=T0):
        self.t = start
        self.on_sleep = None

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)
        if self.on_sleep:
            self.on_sleep()


class Dev:
    """A device with a health record and the maintenance commands, recording what was asked."""

    def __init__(self, clock):
        self.clock = clock
        self.health = DeviceHealth(clock.now)
        self.calls = []
        self.last_frame = None
        self.fg = GAME
        self.dead = False  # every command fails
        self.booted = True
        self.size, self.proxy = (720, 1280), ""

    def _check(self):
        if self.dead:
            self.health.error()
            raise DeviceError("device offline")

    def connect(self):
        self._check()

    def reconnect(self):
        self.calls.append("reconnect")
        self._check()

    def force_stop_game(self, package):
        self.calls.append("force_stop")
        self._check()

    def start_game(self, package):
        self.calls.append("start_game")
        self._check()
        self.fg = package

    def boot_completed(self):
        return self.booted

    def screen_size(self):
        self._check()
        return self.size

    def http_proxy(self):
        return self.proxy

    def foreground_package(self):
        self._check()
        return self.fg

    def screenshot(self):
        self._check()
        return SimpleNamespace(image=None, id=1)


class Emu:
    def __init__(self, dev=None):
        self.dev = dev
        self.restarts = self.launches = 0
        self.running = True
        self.error = None
        self.identify_error = None

    def identify(self):
        if self.identify_error:
            raise self.identify_error
        return object() if self.running else None

    def restart(self, stop=None, on_terminate=None):
        self.restarts += 1
        self._up()
        return "restarted"

    def launch(self):
        self.launches += 1
        self._up()

    def _up(self):
        if self.error:
            raise self.error
        if self.dev is not None:
            self.dev.dead = False
        self.running = True


class EmuError(Exception):  # shaped like ksbot.emulator.EmulatorError
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Screens:
    name = "HOME"

    def identify(self, frame):
        return SimpleNamespace(name=self.name)


class Task:
    def __init__(self, due, run=None):
        self.name, self.due, self.runs, self._run = "t", due, 0, run

    def next_due(self, state, now):
        return self.due

    def run(self, ctx):
        self.runs += 1
        if self._run:
            self._run(ctx)
        return TaskResult("ok", ctx.now() + timedelta(hours=1))


def make(tmp_path, *, live=True, observe=False, cfg=None, start=T0, tasks=(), state=None, emu=True,
         factory=None):
    raw = {"recovery": {"preventive_restart_time": "off", **(cfg or {})}}
    config = config_from_dict(raw, root=tmp_path)
    clock = Clock(start)
    dev = Dev(clock)
    emulator = Emu(dev)
    gate = None if observe else SimpleNamespace()  # any tap through this stub would blow up
    r = Runner(config, dev, gate, list(tasks), state or State.load(config.state_path), screens=Screens(),
               live=live, observe_only=observe, now=clock.now, sleep=clock.sleep, rng=random.Random(1),
               emulator_factory=factory or ((lambda: emulator) if emu else None))
    return r, clock, dev, emulator


def slow(dev, n=10, seconds=9.8):
    for _ in range(n):
        dev.health.screencap(seconds)


def counts(r, now):
    return tuple(r.state.counter(f"recovery_{k}", now.date()) for k in ("reconnect", "game", "emulator"))


def alerts(caplog):
    return [x for x in caplog.messages if x.startswith("ALERT")]


# ---------------------------------------------------------------- triggers
def test_one_slow_screencap_or_one_timeout_does_not_trigger(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    for _ in range(9):
        dev.health.screencap(0.8)
    dev.health.screencap(25.0)
    dev.health.timeout()
    r.run_cycle()
    assert r.recovery.trigger(clock.t) is None
    assert dev.calls == [] and emu.restarts == 0 and "events" not in r.state.recovery


@pytest.mark.parametrize("bad, text", [
    (lambda d: slow(d, 6), "screencap median 9.8 s"),
    (lambda d: [d.health.timeout() or d.health.success() for _ in range(3)], "3 adb timeouts in the last 30"),
    (lambda d: [d.health.error() for _ in range(3)], "failed in a row"),
])
def test_sustained_trouble_triggers(tmp_path, bad, text):
    r, clock, dev, _ = make(tmp_path)
    bad(dev)
    assert text in r.recovery.trigger(clock.t)


def test_old_timeouts_and_five_slow_of_ten_do_not_trigger(tmp_path):
    r, clock, dev, _ = make(tmp_path)
    for _ in range(3):
        dev.health.timeout()
        dev.health.success()
    clock.t += 31 * MIN
    for i in range(10):
        dev.health.screencap(9.0 if i % 2 else 0.9)
    assert r.recovery.trigger(clock.t) is None


# ---------------------------------------------------------------- the ladder
def test_ladder_escalates_across_cooldowns_then_resets_after_a_healthy_period(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    r, clock, dev, emu = make(tmp_path)
    slow(dev)
    r.run_cycle()
    assert dev.calls == ["reconnect"] and emu.restarts == 0
    assert not dev.health.samples  # measured afresh after an action
    assert "screencap median 9.8 s over the last 10 (10 over the 5 s limit): reconnecting ADB (level 1)" in caplog.text

    clock.t += 5 * MIN  # still slow, but inside the cooldown
    slow(dev)
    r.run_cycle()
    assert counts(r, clock.t) == (1, 0, 0)

    clock.t += 16 * MIN
    dev.calls.clear()
    r.run_cycle()
    assert dev.calls == ["force_stop", "start_game"] and counts(r, clock.t) == (1, 1, 0)

    clock.t += 21 * MIN
    slow(dev)
    r.run_cycle()
    assert emu.restarts == 1 and counts(r, clock.t) == (1, 1, 1)
    assert [x["outcome"] for x in r.state.recovery["events"]] == ["ok", "ok", "ok"]
    assert not alerts(caplog)

    clock.t += 61 * MIN  # healthy for an hour: back to the gentlest step
    r.run_cycle()
    slow(dev)
    r.run_cycle()
    assert counts(r, clock.t) == (2, 1, 1) and emu.restarts == 1


def test_limit_reached_raises_one_red_flag_and_does_nothing_more_that_day(tmp_path, caplog):
    r, clock, dev, emu = make(tmp_path, cfg={"max_game_restarts_per_day": 0})
    for _ in range(4):
        slow(dev)
        r.run_cycle()
        clock.t += 21 * MIN
    assert counts(r, clock.t) == (1, 0, 0) and emu.restarts == 0 and dev.calls == ["reconnect"]
    assert len(alerts(caplog)) == 1 and "daily limit of 0 game restart(s)" in alerts(caplog)[0]
    clock.t += timedelta(days=1)
    dev.calls.clear()
    slow(dev)
    r.run_cycle()
    assert dev.calls == ["reconnect"]  # a new day


def test_emulator_error_flags_and_blocks_level_3_until_tomorrow(tmp_path, caplog):
    r, clock, dev, emu = make(tmp_path)
    emu.error = EmuError("cannot close BlueStacks without elevation")
    for _ in range(6):
        slow(dev)
        r.run_cycle()
        clock.t += 21 * MIN
    assert emu.restarts == 1
    assert len(alerts(caplog)) == 1 and "without elevation" in alerts(caplog)[0]
    assert r.state.recovery["events"][-1]["outcome"] == "failed"
    assert "without elevation" in r.state.recovery["flags"]["emulator"]["reason"]


@pytest.mark.parametrize("name", ["STOP", "PAUSED"])
def test_stop_or_paused_means_no_action(tmp_path, name):
    r, clock, dev, emu = make(tmp_path, cfg={"preventive_restart_time": "11:00"})
    (tmp_path / name).write_text("")
    slow(dev)
    r.run_cycle()
    assert r.recovery.run(clock.t) is False and r.recovery.preflight(DeviceError("x")) is False
    assert dev.calls == [] and emu.restarts == 0 and r.recovery.wake_at(clock.t) is None


def test_paused_appearing_during_a_wait_stops_the_action(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    dev.booted = False
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    clock.on_sleep = lambda: control.set_paused(tmp_path, True)
    slow(dev)
    r.run_cycle()
    assert emu.restarts == 1 and r.state.recovery["events"][-1]["outcome"] == "stopped"
    assert clock.t - T0 < MIN


def test_waits_are_bounded_when_android_never_comes_back(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    dev.booted = False
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    slow(dev)
    r.run_cycle()
    assert r.state.recovery["events"][-1]["outcome"] == "failed"
    assert timedelta(seconds=180) <= clock.t - T0 < 4 * MIN


def test_dry_run_only_says_what_it_would_do(tmp_path, caplog):
    r, clock, dev, emu = make(tmp_path, live=False)
    slow(dev)
    r.run_cycle()
    r.run_cycle()
    assert dev.calls == [] and emu.restarts == 0 and "events" not in r.state.recovery
    assert caplog.text.count("would be reconnecting ADB") == 1
    assert counts(r, clock.t) == (0, 0, 0)


def test_observe_only_never_acts(tmp_path):
    r, clock, dev, emu = make(tmp_path, live=False, observe=True, cfg={"preventive_restart_time": "11:00"})
    slow(dev)
    r.run_cycle()
    assert r.recovery.run(clock.t) is False and r.recovery.preflight(DeviceError("x")) is False
    assert dev.calls == [] and emu.restarts == 0


def test_disabled_never_acts(tmp_path):
    r, clock, dev, emu = make(tmp_path, cfg={"enabled": False, "preventive_restart_time": "11:00"})
    slow(dev)
    r.run_cycle()
    assert dev.calls == [] and emu.restarts == 0


@pytest.mark.parametrize("block", ["NO_RECONNECT", "state", "screen"])
def test_game_and_emulator_are_not_restarted_while_the_account_is_in_use_elsewhere(tmp_path, block):
    r, clock, dev, emu = make(tmp_path)
    r.state.recovery.update(level=1, last_trouble_at=(T0 - 25 * MIN).isoformat())
    if block == "NO_RECONNECT":
        (tmp_path / "NO_RECONNECT").write_text("")
    elif block == "state":
        r.state.disconnect_first_seen = T0 - MIN
    else:
        r.screens.name = "DISCONNECTED"
    slow(dev)
    assert r.recovery.run(clock.t) is False
    assert dev.calls == [] and counts(r, clock.t) == (0, 0, 0)


def test_disconnect_screen_after_a_restart_is_left_to_the_reconnect_rules(tmp_path, home_stub, monkeypatch):
    r, clock, dev, emu = make(tmp_path)
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    emu.restart = lambda **_: setattr(r.screens, "name", "DISCONNECTED") or "restarted"
    monkeypatch.setattr(r.recovery, "_account_in_use", lambda now, look: None)
    slow(dev)
    assert r.recovery.run(clock.t) is True
    assert r.state.recovery["events"][-1]["outcome"] == "disconnected" and home_stub == []


def test_loading_is_only_polled_then_ensure_home_runs(tmp_path, home_stub):
    r, clock, dev, emu = make(tmp_path)
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    r.screens.name = "UNKNOWN"
    slow(dev)
    r.recovery.run(clock.t)
    assert home_stub == [1] and clock.t - T0 >= timedelta(seconds=90)


def test_game_that_does_not_come_up_is_started_once_and_never_backed_out(tmp_path, home_stub):
    r, clock, dev, emu = make(tmp_path)
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    dev.fg = "com.android.launcher"
    dev.start_game = lambda package: dev.calls.append("start_game")
    slow(dev)
    r.recovery.run(clock.t)
    assert dev.calls.count("start_game") == 1 and home_stub == []
    assert r.state.recovery["events"][-1]["outcome"] == "failed"


def test_unsafe_settings_after_a_restart_block_taps_and_tasks(tmp_path, home_stub):
    task = Task(T0)
    r, clock, dev, emu = make(tmp_path, tasks=[task])
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    emu.restart = lambda **_: setattr(dev, "proxy", "1.2.3.4:8888") or "restarted"
    slow(dev)
    w = r.run_cycle()
    assert task.runs == 0 and home_stub == [] and "not ready" in w.reason
    dev.proxy = ""
    r.run_cycle()
    assert task.runs == 1


# ---------------------------------------------------------------- persistence
def test_a_new_process_keeps_the_cooldown_and_counts(tmp_path):
    r, clock, dev, _ = make(tmp_path)
    slow(dev)
    r.run_cycle()
    r2, clock2, dev2, emu2 = make(tmp_path, start=T0 + 5 * MIN)
    slow(dev2)
    r2.run_cycle()
    assert dev2.calls == [] and counts(r2, clock2.t) == (1, 0, 0)
    clock2.t += 20 * MIN
    r2.run_cycle()
    assert dev2.calls == ["force_stop", "start_game"]  # and the ladder carries on


def test_a_crash_in_the_middle_of_an_action_is_still_counted(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    emu.error = SystemExit("killed")
    slow(dev)
    with pytest.raises(SystemExit):
        r.run_cycle()
    saved = State.load(r.config.state_path)
    assert saved.counter("recovery_emulator", T0.date()) == 1
    assert saved.recovery["events"][-1]["outcome"] == "started"
    r2, _, dev2, emu2 = make(tmp_path, start=T0 + MIN)
    slow(dev2)
    r2.run_cycle()
    assert emu2.restarts == 0 and dev2.calls == []


def test_events_are_bounded(tmp_path):
    r, clock, dev, _ = make(tmp_path)
    for _ in range(25):
        slow(dev)
        r.run_cycle()
        clock.t += 61 * MIN
        r.run_cycle()
    assert len(r.state.recovery["events"]) == 20


# ---------------------------------------------------------------- the daily restart
def test_preventive_restart_once_at_its_time_quietly(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    r, clock, dev, emu = make(tmp_path, cfg={"preventive_restart_time": "04:30"},
                              start=T0.replace(hour=4, minute=10))
    w = r.run_cycle()
    assert emu.restarts == 0 and w.reason.startswith("recovery/")
    assert T0.replace(hour=4, minute=30) <= w.at <= T0.replace(hour=4, minute=32)
    clock.t = w.at
    r.run_cycle()
    assert emu.restarts == 1
    clock.t += 30 * MIN
    r.run_cycle()
    assert emu.restarts == 1
    assert counts(r, clock.t) == (0, 0, 0) and r.state.counter("recovery_preventive", T0.date()) == 1
    assert [x for x in caplog.records if x.levelno >= logging.WARNING] == []
    r2, _, _, emu2 = make(tmp_path, cfg={"preventive_restart_time": "04:30"}, start=T0.replace(hour=5, minute=30))
    r2.run_cycle()
    assert emu2.restarts == 0  # not twice the same day, even after a bot restart
    clock.t = T0.replace(hour=4, minute=31) + timedelta(days=1)
    r.run_cycle()
    assert emu.restarts == 2


@pytest.mark.parametrize("hour, minute, expected", [(4, 29, 0), (6, 29, 1), (6, 31, 0)])
def test_preventive_restart_missed_time_and_grace(tmp_path, hour, minute, expected):
    r, _, _, emu = make(tmp_path, cfg={"preventive_restart_time": "04:30"},
                        start=T0.replace(hour=hour, minute=minute))
    r.run_cycle()
    assert emu.restarts == expected


def test_preventive_restart_never_interrupts_a_task(tmp_path):
    seen = []
    task = Task(T0.replace(hour=4, minute=29))
    r, clock, dev, emu = make(tmp_path, cfg={"preventive_restart_time": "04:30"}, tasks=[task],
                              start=T0.replace(hour=4, minute=29))
    task._run = lambda ctx: (ctx.sleep(300), seen.append(emu.restarts))
    r.run_cycle()
    assert seen == [0] and emu.restarts == 0
    r.run_cycle()
    assert emu.restarts == 1


def test_preventive_off_and_next_time():
    off = config_from_dict({"recovery": {"preventive_restart_time": False}}).recovery
    assert off.preventive_restart_time == "off" and next_preventive(off, None, T0) is None
    cfg = config_from_dict({}).recovery
    assert next_preventive(cfg, None, T0) == (T0.replace(hour=4, minute=30) + timedelta(days=1), "2026-12-10")
    late = config_from_dict({"recovery": {"preventive_restart_time": "23:30"}}).recovery
    after_midnight = T0.replace(hour=0, minute=30)
    assert next_preventive(late, None, after_midnight)[1] == "2026-12-08"  # still within the grace
    assert next_preventive(late, "2026-12-08", after_midnight)[1] == "2026-12-09"


def test_preventive_emulator_error_is_flagged(tmp_path, caplog):
    r, _, _, emu = make(tmp_path, cfg={"preventive_restart_time": "11:00"})
    emu.error = EmuError("launch failed")
    r.run_cycle()
    assert len(alerts(caplog)) == 1 and r.state.recovery["flags"]["emulator"]["day"] == "2026-12-09"


# ---------------------------------------------------------------- preflight
def launched(r, now):
    return r.state.counter("recovery_launch", now.date())


def test_preflight_starts_bluestacks_when_it_is_not_running(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    dev.dead, emu.running = True, False
    assert r.preflight() == EXIT_OK
    assert (emu.launches, emu.restarts) == (1, 0) and dev.calls[0] == "reconnect"
    assert counts(r, clock.t) == (0, 0, 0) and launched(r, clock.t) == 1


def test_preflight_tries_a_reconnect_first_then_bluestacks(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    dev.dead = True
    assert r.preflight() == EXIT_OK
    assert counts(r, clock.t) == (1, 0, 1) and dev.calls[0] == "reconnect"


def test_preflight_respects_the_persisted_cooldown(tmp_path):
    r, _, dev, emu = make(tmp_path)
    dev.dead = True
    emu.restart = lambda **_: "nothing happens"
    assert r.preflight() == EXIT_PREFLIGHT
    r2, clock2, dev2, emu2 = make(tmp_path, start=T0 + 10 * MIN)
    dev2.dead = True
    assert r2.preflight() == EXIT_PREFLIGHT
    assert emu2.restarts == 0 and dev2.calls == []


def test_preflight_ambiguous_instance_is_flagged_and_not_restarted(tmp_path, caplog):
    r, _, dev, emu = make(tmp_path)
    dev.dead, emu.identify_error = True, EmuError("several processes listen")
    assert r.preflight() == EXIT_PREFLIGHT
    assert emu.restarts == 0 and "several processes listen" in alerts(caplog)[0]


def test_preflight_dry_run_and_stop_do_nothing(tmp_path):
    r, _, dev, emu = make(tmp_path, live=False)
    dev.dead = True
    assert r.preflight() == EXIT_PREFLIGHT
    assert emu.restarts == 0 and dev.calls == []
    (tmp_path / "STOP").write_text("")
    r2, _, dev2, emu2 = make(tmp_path)
    dev2.dead = True
    assert r2.run() == EXIT_OK and emu2.restarts == 0


def test_preflight_keeps_its_safety_checks_after_recovery(tmp_path):
    r, _, dev, emu = make(tmp_path)
    dev.dead, emu.running = True, False
    dev.proxy = "1.2.3.4:8888"
    assert r.preflight() == EXIT_PREFLIGHT and emu.launches == 1


# ---------------------------------------------------------------- the runner
def test_device_timeouts_in_cycles_and_tasks_feed_recovery(tmp_path):
    def boom(ctx):
        ctx.device.health.timeout()
        raise DeviceTimeout("adb screencap timed out")

    task = Task(T0, run=boom)
    r, clock, dev, _ = make(tmp_path, tasks=[task])
    for _ in range(2):
        dev.health.timeout()
        dev.health.success()
    w = r.run_cycle()  # the third timeout happens inside the task
    assert dev.calls == [] and w.reason.startswith("recovery/") and w.at < T0 + 3 * MIN
    clock.t = w.at
    r.run_cycle()
    assert dev.calls == ["reconnect"]


def test_device_error_before_tasks_rechecks_soon(tmp_path):
    r, clock, dev, _ = make(tmp_path)
    dev.dead = True
    w = r.run_cycle()
    assert w.at == T0 + 2 * MIN and dev.calls == []
    for _ in range(2):
        clock.t = w.at
        w = r.run_cycle()
    assert w.at <= clock.t + 2 * MIN
    clock.t = w.at
    r.run_cycle()
    assert dev.calls == ["reconnect"]


def test_game_not_in_foreground_is_still_only_waited_for(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    dev.fg = "com.android.launcher"
    for _ in range(5):
        r.run_cycle()
        clock.t += 30 * MIN
    assert dev.calls == [] and emu.restarts == 0


def test_latency_summary_is_persisted_for_the_status_page(tmp_path):
    r, clock, dev, _ = make(tmp_path)
    for s in (0.5, 0.75, 1.0):
        dev.health.screencap(s)
    dev.health.timeout()
    dev.health.success()
    r.run_cycle()
    saved = State.load(r.config.state_path).device_health
    assert saved["latencies"] == [0.5, 0.75, 1.0] and saved["timeouts"] == [T0.isoformat()]


def test_real_emulator_control_takes_its_port_from_adb_serial(tmp_path):
    config = config_from_dict({"adb": {"serial": "127.0.0.1:5585"}, "recovery": {"window_title": "my-instance"}}, root=tmp_path)
    s = build_emulator_control(config, logging.getLogger("t")).settings
    assert (s.adb_port, s.instance, s.window_title, s.package) == (5585, "Pie64_2", "my-instance", GAME)


def test_recovery_sends_no_input_with_a_real_gate_on_a_healthy_city(tmp_path, monkeypatch):
    import numpy as np

    from ksbot import screens
    from ksbot.device import FakeDevice, TapGate
    from ksbot.safety import Budget

    monkeypatch.undo()  # the real ensure_home
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen.HOME)
    config = config_from_dict({"recovery": {"preventive_restart_time": "off"}}, root=tmp_path)
    clock = Clock()
    dev = FakeDevice([np.zeros((1280, 720, 3), np.uint8)])
    dev.health.clock = clock.now
    gate = TapGate(dev, live=True, stop_file=config.stop_file, budget=Budget(10, 100),
                   gem_check=lambda i, b: False, shots_dir=tmp_path / "shots")
    emu = Emu()
    r = Runner(config, dev, gate, [], State(), screens=screens, live=True, now=clock.now,
               sleep=clock.sleep, rng=random.Random(1), emulator_factory=lambda: emu)
    for _ in range(3):
        slow(dev)
        r.run_cycle()
        clock.t += 21 * MIN
    assert emu.restarts == 1
    assert dev.maintenance == ["reconnect", f"force_stop {GAME}", f"start {GAME}", "reconnect"]
    assert dev.taps == [] and dev.swipes == [] and dev.holds == [] and dev.backs == 0


def test_preflight_recovery_holds_the_tap_lock_and_releases_it(tmp_path):
    from ksbot.lock import InstanceLock

    r, _, dev, emu = make(tmp_path)
    r.lock = InstanceLock(tmp_path / "ksbot.lock", "live")
    dev.dead, emu.running = True, False
    other = InstanceLock(tmp_path / "ksbot.lock", "probe")
    held = []

    def launch():
        held.append(not other.try_acquire())
        dev.dead = False

    emu.launch = launch
    assert r.preflight() == EXIT_OK and held == [True]
    assert other.try_acquire()
    other.release()


# ---------------------------------------------------------------- BlueStacks not running
def gave_up_today(r, now):
    r.state.recovery.update(
        last_action_at=(now - MIN).isoformat(),
        flags={scope: {"reason": "x", "day": now.date().isoformat()} for scope in ("emulator", "all")})
    r.state.bump("recovery_emulator", now.date(), 5)
    r._save()


def test_next_start_starts_a_closed_bluestacks_despite_flags_cooldown_and_limits(tmp_path):
    first, clock, _, _ = make(tmp_path)
    gave_up_today(first, clock.t)
    r, clock, dev, emu = make(tmp_path)
    dev.dead, emu.running = True, False
    assert r.preflight() == EXIT_OK
    assert (emu.launches, emu.restarts) == (1, 0)


def test_next_cycle_starts_a_closed_bluestacks_despite_flags_and_cooldown(tmp_path):
    r, clock, dev, emu = make(tmp_path)
    gave_up_today(r, clock.t)
    emu.running = False
    assert r.recovery.wake_at(clock.t) == clock.t
    r.run_cycle()
    assert (emu.launches, emu.restarts) == (1, 0) and r.state.recovery["events"][-1]["outcome"] == "ok"
    r.run_cycle()
    assert emu.launches == 1


def test_starts_have_their_own_daily_cap(tmp_path, caplog):
    r, clock, dev, emu = make(tmp_path, cfg={"max_emulator_launches_per_day": 2})

    def does_nothing():
        emu.launches += 1

    emu.launch = does_nothing
    emu.running = False
    for _ in range(5):
        r.run_cycle()
        clock.t += 5 * MIN
    assert emu.launches == 2 and launched(r, clock.t) == 2
    assert len(alerts(caplog)) == 1 and "limit of 2 start(s)" in alerts(caplog)[0]
    assert r.recovery.wake_at(clock.t) is None
    r2, _, dev2, emu2 = make(tmp_path, start=clock.t, cfg={"max_emulator_launches_per_day": 2})  # kept
    dev2.dead, emu2.running = True, False
    assert r2.preflight() == EXIT_PREFLIGHT and (emu2.launches, emu2.restarts) == (0, 0)
    clock.t += timedelta(days=1)
    r.run_cycle()
    assert emu.launches == 3


def test_a_start_that_errors_is_flagged_and_still_capped(tmp_path, caplog):
    r, clock, dev, emu = make(tmp_path)
    emu.running, emu.error = False, EmuError("player not found")
    for _ in range(5):
        r.run_cycle()
        emu.running = False
        clock.t += 5 * MIN
    assert emu.launches == 3 and "could not start BlueStacks: player not found" in alerts(caplog)[0]


@pytest.mark.parametrize("block", ["NO_RECONNECT", "state", "STOP", "PAUSED"])
def test_a_closed_bluestacks_is_left_closed_when_held(tmp_path, block):
    r, clock, dev, emu = make(tmp_path)
    emu.running, dev.dead = False, True
    if block == "state":
        r.state.disconnect_first_seen = T0 - MIN
    else:
        (tmp_path / block).write_text("")
    assert r.recovery.run(clock.t) is False and r.recovery.preflight(DeviceError("x")) is False
    assert (emu.launches, emu.restarts) == (0, 0) and r.recovery.wake_at(clock.t) is None


# ---------------------------------------------------------------- still booting
def booting(emu, clock, seconds):
    def identify():
        if (clock.t - T0).total_seconds() < seconds:
            raise E.EmulatorStarting("window exists but nothing listens")
        return object()

    emu.identify = identify


def test_bluestacks_still_booting_at_start_is_waited_for(tmp_path, caplog):
    r, clock, dev, emu = make(tmp_path)
    dev.dead = True
    booting(emu, clock, 40)
    clock.on_sleep = lambda: setattr(dev, "dead", clock.t - T0 < timedelta(seconds=40))
    assert r.preflight() == EXIT_OK
    assert (emu.launches, emu.restarts) == (0, 0) and counts(r, clock.t) == (0, 0, 0)
    assert not alerts(caplog) and not r.state.recovery.get("flags")


@pytest.mark.parametrize("stop", [False, True])
def test_bluestacks_that_never_listens_is_not_flagged_and_the_wait_is_bounded(tmp_path, caplog, stop):
    r, clock, dev, emu = make(tmp_path)
    dev.dead = True
    booting(emu, clock, 10 ** 9)
    if stop:
        clock.on_sleep = lambda: (tmp_path / "STOP").write_text("")
    assert r.preflight() == EXIT_PREFLIGHT
    assert clock.t - T0 <= (timedelta(seconds=10) if stop else 4 * MIN)
    assert (emu.launches, emu.restarts) == (0, 0) and not alerts(caplog)


def test_a_restart_refused_because_it_is_booting_raises_no_day_flag(tmp_path, caplog):
    r, clock, dev, emu = make(tmp_path)
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    emu.error = E.EmulatorStarting("window exists but nothing listens")
    slow(dev)
    r.run_cycle()
    assert r.state.recovery["events"][-1]["outcome"] == "failed"
    assert not alerts(caplog) and not r.state.recovery.get("flags")


# ---------------------------------------------------------------- the real control, fake Windows
def real_control(tmp_path, exit_seconds):
    """A runner at ladder level 3 with the real EmulatorControl; the process exits slowly."""
    backend, box = FakeBackend(), {}

    def seconds():
        return (box["clock"].t - T0).total_seconds()

    def terminate(pid):
        backend.windows = [w for w in backend.windows if w.pid != pid]
        backend.ports[5575] = set()
        box["exit_at"] = seconds() + exit_seconds

    def sleep(s):
        box["clock"].sleep(s)
        if seconds() >= box.get("exit_at", float("inf")):
            backend.die(BOT)

    backend.on_terminate = terminate
    emulator = E.EmulatorControl(E.EmulatorSettings(window_title="my-instance"), backend=backend, sleep=sleep, clock=seconds)
    r, box["clock"], dev, _ = make(tmp_path, factory=lambda: emulator)
    r.state.recovery.update(level=2, last_trouble_at=(T0 - 25 * MIN).isoformat())
    slow(dev)
    return r, box["clock"], backend


def test_an_exit_taking_150_seconds_ends_with_bluestacks_running_again(tmp_path, caplog):
    r, clock, backend = real_control(tmp_path, 150)
    r.run_cycle()
    assert len(backend.spawned) == 1 and r.state.recovery["events"][-1]["outcome"] == "ok"
    assert clock.t - T0 >= timedelta(seconds=150) and not alerts(caplog)


@pytest.mark.parametrize("name", ["STOP", "PAUSED"])
def test_stop_or_paused_during_the_long_exit_wait_then_the_next_start_launches(tmp_path, name):
    r, clock, backend = real_control(tmp_path, 150)
    wanted = timedelta(seconds=20)
    clock.on_sleep = lambda: clock.t - T0 >= wanted and (tmp_path / name).write_text("")
    r.run_cycle()
    assert clock.t - T0 < wanted + timedelta(seconds=2)  # well inside the supervisor's 90 s
    assert r.state.recovery["events"][-1]["outcome"] == "stopped" and not r.state.recovery.get("flags")
    assert backend.spawned == []

    (tmp_path / name).unlink()
    backend.die(BOT)  # it finished exiting meanwhile
    emulator = E.EmulatorControl(E.EmulatorSettings(window_title="my-instance"), backend=backend)
    r2, _, dev2, _ = make(tmp_path, start=clock.t + MIN, factory=lambda: emulator)  # inside the cooldown
    dev2.dead = True
    spawn = backend.spawn
    backend.spawn = lambda argv: spawn(argv) or setattr(dev2, "dead", False)
    assert r2.preflight() == EXIT_OK and len(backend.spawned) == 1


def stopped_mid_close(tmp_path):
    """STOP arrives while the terminated player is still exiting (port and window already gone)."""
    r, clock, backend = real_control(tmp_path, 10 ** 9)
    saved, terminate = [], backend.on_terminate
    backend.on_terminate = lambda pid: (
        saved.append(State.load(r.config.state_path).recovery.get("closing")), terminate(pid))
    clock.on_sleep = lambda: clock.t - T0 >= timedelta(seconds=20) and (tmp_path / "STOP").write_text("")
    r.run_cycle()
    assert saved == [{"pid": BOT, "at": T0.isoformat()}]  # on disk before TerminateProcess
    assert backend.spawned == [] and BOT in backend.images
    (tmp_path / "STOP").unlink()
    return clock.t, backend


def next_start(tmp_path, backend, at, **kwargs):
    emulator = E.EmulatorControl(E.EmulatorSettings(window_title="my-instance"), backend=backend)
    r, clock, dev, _ = make(tmp_path, start=at, factory=lambda: emulator, **kwargs)
    dev.dead = True
    spawn = backend.spawn
    backend.spawn = lambda argv: spawn(argv) or setattr(dev, "dead", False)
    return r, clock, dev


def test_nothing_is_launched_while_the_terminated_player_is_still_exiting(tmp_path, caplog):
    at, backend = stopped_mid_close(tmp_path)
    r, clock, dev = next_start(tmp_path, backend, at + MIN, cfg={"preventive_restart_time": "11:00"})
    assert r.preflight() == EXIT_PREFLIGHT
    assert r.recovery.wake_at(clock.t) == clock.t + MIN
    slow(dev)
    assert r.recovery.run(clock.t) is False  # neither a start, the daily restart nor the ladder
    assert backend.spawned == [] and dev.calls == [] and launched(r, clock.t) == 0
    assert not alerts(caplog) and not r.state.recovery.get("flags")

    backend.die(BOT)
    r2, clock2, _ = next_start(tmp_path, backend, clock.t + MIN)
    assert r2.preflight() == EXIT_OK and len(backend.spawned) == 1
    assert "closing" not in State.load(r2.config.state_path).recovery


@pytest.mark.parametrize("window_or_port", ["port", "neither"])
def test_a_stale_closing_record_stops_blocking(tmp_path, caplog, window_or_port):
    at, backend = stopped_mid_close(tmp_path)
    if window_or_port == "port":  # contradictory, but not worth a flag while it is exiting
        backend.ports[5575] = {BOT}
        r, _, _ = next_start(tmp_path, backend, at + MIN)
        assert r.preflight() == EXIT_PREFLIGHT and backend.spawned == [] and not alerts(caplog)
        backend.ports[5575] = set()
    # the PID is still an HD-Player: Windows may have given it to the other instance
    r, clock, _ = next_start(tmp_path, backend, T0 + 16 * MIN)
    assert r.preflight() == EXIT_OK and len(backend.spawned) == 1
    assert "no longer waiting" in caplog.text and "closing" not in r.state.recovery


def test_a_completed_restart_leaves_no_closing_record(tmp_path):
    r, _, backend = real_control(tmp_path, 150)
    r.run_cycle()
    assert len(backend.spawned) == 1 and "closing" not in State.load(r.config.state_path).recovery


# ---------------------------------------------------------------- the status page's imports
@pytest.mark.parametrize("module", ["ksbot.recovery_state", "ksbot.status.collect"])
def test_status_page_imports_do_not_load_the_screen_reading(module):
    code = (f"import sys, {module}; "
            "print([m for m in ('cv2', 'numpy', 'ksbot.screens', 'ksbot.recovery') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                         capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.stdout.strip() == "[]"
