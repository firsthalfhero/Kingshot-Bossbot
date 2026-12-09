import subprocess
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from ksbot import device as device_mod
from ksbot.device import (AdbDevice, DeviceError, DeviceHealth, DeviceTimeout, FakeDevice, TapGate,
                          human_pause, parse_foreground)
from ksbot.model import Target
from ksbot.safety import Budget
import random


def blank():
    return np.zeros((1280, 720, 3), np.uint8)


def make(tmp_path, *, live=True, gem=lambda img, box: False, cycle=10, hour=100, frames=None):
    dev = FakeDevice(frames or [blank()])
    dev.screenshot()
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=Budget(cycle, hour),
                   gem_check=gem, shots_dir=tmp_path / "shots", rng=random.Random(1))
    return dev, gate


def tgt(dev, name="Upgrade", kind="button", texts=("Upgrade",), box=(200, 600, 200, 80), frame_id=None):
    return Target(kind, name, box, dev.last_frame.id if frame_id is None else frame_id, tuple(texts))


def test_live_tap_once_inside_inner_box(tmp_path):
    dev, gate = make(tmp_path)
    out = gate.tap(tgt(dev), reason="t")
    assert out.sent and not out.refused and not out.simulated
    assert dev.taps == [out.point]
    x, y = out.point
    assert 250 <= x <= 350 and 620 <= y <= 660


def test_dry_run_never_sends_but_spends(tmp_path):
    dev, gate = make(tmp_path, live=False, cycle=1)
    out = gate.tap(tgt(dev), reason="t")
    assert out.simulated and not out.sent and dev.taps == []
    assert gate.tap(tgt(dev), reason="t").refused  # budget counted


def test_stop_file_blocks(tmp_path):
    dev, gate = make(tmp_path)
    (tmp_path / "STOP").write_text("")
    assert gate.tap(tgt(dev), reason="t").refused
    assert gate.back(reason="t").refused
    assert dev.taps == [] and dev.backs == 0


@pytest.mark.parametrize("name", ["Finish", "Stop", "Buy", "Mystery"])
def test_bad_button_names_refused(tmp_path, name):
    dev, gate = make(tmp_path)
    assert gate.tap(tgt(dev, name=name, texts=(name,)), reason="t").refused
    assert dev.taps == []


def test_price_text_refused_and_time_allowed(tmp_path):
    dev, gate = make(tmp_path)
    assert gate.tap(tgt(dev, texts=("Upgrade", "754")), reason="t").refused
    assert not gate.tap(tgt(dev, texts=("Upgrade", "00:56:30")), reason="t").refused
    assert len(dev.taps) == 1


def test_stale_frame_refused(tmp_path):
    dev, gate = make(tmp_path)
    old = dev.last_frame.id
    dev.screenshot()
    assert "stale" in gate.tap(tgt(dev, frame_id=old), reason="t").refused


def test_no_frame_refused(tmp_path):
    dev, gate = make(tmp_path)
    dev.last_frame = None
    assert gate.tap(Target("button", "Upgrade", (200, 600, 200, 80), 1), reason="t").refused


def test_gem_check_none_fails_closed(tmp_path):
    dev, gate = make(tmp_path, gem=None)
    assert gate.tap(tgt(dev), reason="t").refused and dev.taps == []


def test_gem_check_true_and_raising_refuse(tmp_path):
    dev, gate = make(tmp_path, gem=lambda i, b: True)
    assert gate.tap(tgt(dev), reason="t").refused

    def boom(i, b):
        raise ValueError("x")

    dev, gate = make(tmp_path, gem=boom)
    assert gate.tap(tgt(dev), reason="t").refused and dev.taps == []


@pytest.mark.parametrize("box", [(-1, 0, 50, 50), (700, 100, 50, 50), (0, 1270, 50, 50), (10, 10, 7, 50)])
def test_insane_boxes_refused(tmp_path, box):
    dev, gate = make(tmp_path)
    assert gate.tap(tgt(dev, box=box), reason="t").refused


def test_nav_targets(tmp_path):
    dev, gate = make(tmp_path)
    assert gate.tap(tgt(dev, name="bogus", kind="nav", texts=()), reason="t").refused
    assert gate.tap(tgt(dev, name="queue_arrow", kind="nav", texts=()), reason="t").sent
    assert gate.tap(tgt(dev, kind="weird"), reason="t").refused


def test_budget_per_cycle_and_new_cycle(tmp_path):
    dev, gate = make(tmp_path, cycle=2)
    assert gate.tap(tgt(dev), reason="t").sent
    assert gate.tap(tgt(dev), reason="t").sent
    assert gate.tap(tgt(dev), reason="t").refused
    gate.budget.new_cycle()
    assert gate.tap(tgt(dev), reason="t").sent


def test_budget_per_hour(tmp_path):
    dev, gate = make(tmp_path, hour=1)
    assert gate.tap(tgt(dev), reason="t").sent
    gate.budget.new_cycle()
    assert gate.tap(tgt(dev), reason="t").refused


def test_annotated_shots_written(tmp_path):
    dev, gate = make(tmp_path)
    gate.tap(tgt(dev), reason="t")
    gate.tap(tgt(dev, name="Finish"), reason="t")
    names = [p.name for p in (tmp_path / "shots").glob("*.png")]
    assert any("LIVE" in n for n in names) and any("REFUSED" in n for n in names)


def test_back_live_dry_budget(tmp_path):
    dev, gate = make(tmp_path)
    assert gate.back(reason="t").sent and dev.backs == 1
    dev, gate = make(tmp_path, live=False)
    assert gate.back(reason="t").simulated and dev.backs == 0
    dev, gate = make(tmp_path, cycle=0)
    assert gate.back(reason="t").refused


def test_live_is_keyword_only_required(tmp_path):
    with pytest.raises(TypeError):
        TapGate(FakeDevice([blank()]), stop_file=tmp_path, budget=Budget(1, 1),
                gem_check=None, shots_dir=tmp_path)


def test_fake_device_replay_and_advance_on_tap():
    a, b = blank(), blank() + 1
    d = FakeDevice([a, b])
    assert d.screenshot().image is a and d.screenshot().image is b and d.screenshot().image is b
    d = FakeDevice([a, b], advance_on_tap=True)
    assert d.screenshot().image is a and d.screenshot().image is a
    d._send_tap(1, 2)
    assert d.screenshot().image is b and d.taps == [(1, 2)]


def test_real_device_input_blocked_by_conftest():
    with pytest.raises(AssertionError):
        AdbDevice()._send_tap(1, 1)


def test_human_pause():
    slept = []
    v = human_pause(random.Random(0), 1, 2, sleeper=slept.append)
    assert slept == [v] and 1 <= v <= 2


def test_parse_foreground():
    s = "  mCurrentFocus=Window{abc u0 com.run.tower.defense/com.x.Main}"
    assert parse_foreground(s) == "com.run.tower.defense"
    assert parse_foreground("nothing") is None


# ---- health measurement and maintenance commands (no input) --------------
def fake_adb(monkeypatch, replies=None, raises=None):
    """Patch subprocess.run for AdbDevice: records the argv; replies are matched by substring."""
    calls = []

    def run(argv, **kw):
        calls.append(list(argv[1:]))
        assert kw["timeout"] == 30
        line = " ".join(argv[1:])
        if raises and raises in line:
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        out = next((v for k, v in (replies or {}).items() if k in line), b"")
        if isinstance(out, Exception):
            return SimpleNamespace(returncode=1, stdout=b"", stderr=str(out).encode())
        return SimpleNamespace(returncode=0, stdout=out, stderr=b"")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_screencap_latency_is_recorded(monkeypatch):
    png = cv2.imencode(".png", blank())[1].tobytes()
    fake_adb(monkeypatch, {"screencap": png})
    ticks = iter([100.0, 106.5])
    monkeypatch.setattr(device_mod.time, "monotonic", lambda: next(ticks))
    dev = AdbDevice("adb.exe", "127.0.0.1:5575")
    dev.health.consecutive_errors = 2
    dev.screenshot()
    (s,) = dev.health.samples
    assert (s.seconds, s.ok, s.kind) == (6.5, True, "ok") and dev.health.consecutive_errors == 0


def test_timeout_is_a_device_timeout_and_recorded(monkeypatch):
    fake_adb(monkeypatch, raises="screencap")
    dev = AdbDevice("adb.exe", "127.0.0.1:5575")
    with pytest.raises(DeviceTimeout, match="timed out"):
        dev.screenshot()
    assert issubclass(DeviceTimeout, RuntimeError)  # existing handlers still catch it
    assert len(dev.health.timeouts) == 1 and dev.health.samples[0].kind == "timeout"
    assert dev.health.consecutive_errors == 1


def test_errors_and_undecodable_screencaps_count_in_a_row(monkeypatch):
    fake_adb(monkeypatch, {"screencap": b"not a png"})
    dev = AdbDevice("adb.exe", "127.0.0.1:5575")
    for _ in range(3):
        with pytest.raises(DeviceError):
            dev.screenshot()
    assert dev.health.consecutive_errors == 3


def test_health_record_is_bounded():
    h = DeviceHealth()
    for _ in range(200):
        h.screencap(1.0)
        h.timeout()
    assert len(h.samples) == 50 and len(h.timeouts) == 50
    h.clear()
    assert not h.samples and not h.timeouts and h.consecutive_errors == 0


def test_reconnect_argv_never_kills_the_shared_adb_server(monkeypatch):
    calls = fake_adb(monkeypatch, {"disconnect": RuntimeError("no such device"), "get-state": b"device\n"})
    AdbDevice("adb.exe", "127.0.0.1:5575").reconnect()
    assert calls == [["disconnect", "127.0.0.1:5575"], ["connect", "127.0.0.1:5575"],
                     ["-s", "127.0.0.1:5575", "get-state"]]
    assert not any("kill-server" in c for c in calls)
    fake_adb(monkeypatch, {"get-state": b"offline\n"})
    with pytest.raises(DeviceError):
        AdbDevice("adb.exe", "127.0.0.1:5575").reconnect()


def test_game_commands_argv_and_no_monkey(monkeypatch):
    pkg = "com.run.tower.defense"
    resolved = f"priority=0 preferredOrder=0 match=0x108000\n{pkg}/com.x.Main\n".encode()
    calls = fake_adb(monkeypatch, {"resolve-activity": resolved, "getprop": b"1\n"})
    dev = AdbDevice("adb.exe", "127.0.0.1:5575")
    dev.force_stop_game(pkg)
    dev.start_game(pkg)
    assert dev.boot_completed() is True
    s = ["-s", "127.0.0.1:5575", "shell"]
    assert calls == [
        [*s, "am", "force-stop", pkg],
        [*s, "cmd", "package", "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", pkg],
        [*s, "am", "start", "-n", f"{pkg}/com.x.Main"],
        [*s, "getprop", "sys.boot_completed"],
    ]
    assert not any("monkey" in c or "input" in c for c in calls)


def test_start_game_without_a_launcher_activity_starts_nothing(monkeypatch):
    calls = fake_adb(monkeypatch, {"resolve-activity": b"No activity found\n"})
    with pytest.raises(DeviceError):
        AdbDevice("adb.exe", "127.0.0.1:5575").start_game("com.run.tower.defense")
    assert len(calls) == 1
