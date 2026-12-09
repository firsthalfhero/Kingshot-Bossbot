"""ksbot.emulator against a fake backend: no real process, window, socket or BlueStacks is touched."""
import struct
import subprocess

import pytest

from ksbot import emulator as E
from ksbot.procutil import NO_WINDOW

BOT, OTHER, STRANGER = 4000, 5000, 6000  # our instance, the other account's, anything else

CONF = '''bst.installed_images="Pie64"
bst.instance.Pie64.adb_port="5555"
bst.instance.Pie64.display_name="other-account@example.invalid"
bst.instance.Pie64.status.adb_port="5555"
bst.instance.Pie64_2.adb_port="5575"
bst.instance.Pie64_2.display_name="my-instance"
bst.instance.Pie64_2.status.adb_port="5575"
'''


class FakeBackend:
    """Two running instances: ours (BOT, 5575) and the other account (OTHER, 5555)."""

    def __init__(self):
        self.conf = CONF
        self.images = {BOT: "HD-Player.exe", OTHER: "HD-Player.exe", STRANGER: "explorer.exe"}
        self.ports = {5575: {BOT}, 5555: {OTHER}}
        self.windows = [E.Window(11, BOT, "my-instance"), E.Window(22, OTHER, "other-account@example.invalid")]
        self.touched = []  # (action, pid) for everything that opens or changes a process or window
        self.spawned = []
        self.open_error = self.terminate_error = self.spawn_error = None
        self.on_terminate = self.die  # replace to model a slow or odd exit
        self.player_exists = True

    def die(self, pid):
        self.images.pop(pid, None)
        self.ports = {p: s - {pid} for p, s in self.ports.items()}
        self.windows = [w for w in self.windows if w.pid != pid]

    def listening_pids(self, port):
        return set(self.ports.get(port, ()))

    def process_image(self, pid):
        return self.images.get(pid)

    def visible_windows(self):
        return list(self.windows)

    def open_for_terminate(self, pid):
        self.touched.append(("open", pid))
        if self.open_error:
            raise self.open_error
        return ("handle", pid)

    def has_exited(self, handle):
        return handle[1] not in self.images

    def terminate(self, handle):
        self.touched.append(("terminate", handle[1]))
        if self.terminate_error:
            raise self.terminate_error
        self.on_terminate(handle[1])

    def close_handle(self, handle):
        pass

    def file_exists(self, path):
        return self.player_exists

    def read_conf(self, path):
        return self.conf

    def spawn(self, argv):
        if self.spawn_error:
            raise self.spawn_error
        self.spawned.append(argv)

    def did(self, action):
        return [pid for a, pid in self.touched if a == action]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


@pytest.fixture
def backend():
    fake = FakeBackend()
    yield fake
    assert {pid for _, pid in fake.touched} <= {BOT}  # no test may ever touch anyone else's process


@pytest.fixture
def control(backend):
    clock = Clock()
    return E.EmulatorControl(E.EmulatorSettings(window_title="my-instance"), backend=backend, sleep=clock.sleep, clock=clock)


def before_terminate(control, change):
    """Run `change` after close() has identified the instance and before it re-checks it."""
    real, calls = control.identify, []

    def identify():
        found = real()
        calls.append(1)
        if len(calls) == 2:  # 1: the caller's, 2: close()'s own
            change()
        return found

    control.identify = identify


def slow_exit(control, backend, seconds):
    """Like the real one: port and window go at once, the process only after `seconds`."""
    def terminate(pid):
        backend.windows = [w for w in backend.windows if w.pid != pid]
        backend.ports[5575] = set()
        due = control.clock() + seconds
        real_sleep = control.sleep

        def sleep(s):
            real_sleep(s)
            if control.clock() >= due:
                backend.die(pid)

        control.sleep = sleep

    backend.on_terminate = terminate


def refused(control, match):
    with pytest.raises(E.EmulatorError, match=match) as e:
        control.restart()
    assert e.value.reason
    assert control.backend.touched == [] and control.backend.spawned == []


def test_identifies_the_bot_instance(control):
    assert control.identify() == E.Instance(pid=BOT, hwnd=11, title="my-instance")


def test_not_running(control, backend):
    backend.die(BOT)
    assert control.identify() is None


def test_another_programs_window_with_the_title_is_ignored(control, backend):
    backend.die(BOT)
    backend.windows.append(E.Window(66, STRANGER, "my-instance"))
    assert control.identify() is None


def test_port_owned_by_something_else(control, backend):
    backend.ports[5575] = {STRANGER}
    refused(control, "not HD-Player")


def test_two_processes_on_the_port(control, backend):
    backend.ports[5575] = {BOT, STRANGER}
    refused(control, "several processes")


def test_port_owner_without_the_titled_window(control, backend):
    backend.windows = [w for w in backend.windows if w.pid != BOT]
    refused(control, "no visible window")


def test_titled_window_but_nothing_on_the_port(control, backend):
    backend.ports[5575] = set()
    refused(control, "nothing listens")


def test_titled_window_owned_by_another_pid(control, backend):
    backend.windows = [E.Window(22, OTHER, "my-instance")]
    refused(control, "belongs to pid")


def test_candidate_also_on_the_other_instances_port(control, backend):
    backend.ports[5555] = {BOT}
    refused(control, "another instance's ADB port 5555")


@pytest.mark.parametrize("pid", [BOT, OTHER])
def test_two_windows_with_the_title(control, backend, pid):
    backend.windows.append(E.Window(33, pid, "my-instance"))
    refused(control, "several BlueStacks windows")


@pytest.mark.parametrize("old, new, match", [
    ('Pie64_2.display_name="my-instance"', 'Pie64_2.display_name="renamed"', "names Pie64_2"),
    ('adb_port="5575"', 'adb_port="5585"', "not 5575"),
    ('Pie64.status.adb_port="5555"', 'Pie64.status.adb_port="5575"', "also gives ADB port"),
    ('"other-account@example.invalid"', '"my-instance"', "also names"),
    ("Pie64_2.", "Pie64_9.", "not in"),
])
def test_conf_disagreeing_with_the_settings(control, backend, old, new, match):
    backend.conf = CONF.replace(old, new)
    refused(control, match)
    with pytest.raises(E.EmulatorError, match=match):
        control.launch()
    assert backend.spawned == []


def test_unreadable_conf_and_os_errors_become_emulator_errors(control, backend):
    def boom(*_):
        raise OSError("nope")

    backend.listening_pids = boom
    with pytest.raises(E.EmulatorError, match="identify failed: nope"):
        control.identify()
    backend.read_conf = boom
    refused(control, "cannot read")


def test_parse_conf():
    conf = E.parse_conf(CONF.replace("\n", "\r\n"))
    assert conf["Pie64_2"] == E.ConfInstance(frozenset({5575}), "my-instance")
    assert conf["Pie64"].ports == {5555}
    assert set(conf) == {"Pie64", "Pie64_2"}


def test_parse_tcp_tables():
    def port(p):
        return int.from_bytes(p.to_bytes(2, "big"), "little")

    v4 = struct.pack("<I", 2) + struct.pack("<6I", 2, 0, port(5575), 0, 0, BOT) + \
        struct.pack("<6I", 2, 0, port(5555), 0, 0, OTHER)
    assert E.parse_tcp_table(v4, E._TCP4_ROW, 5575) == {BOT}
    assert E.parse_tcp_table(v4, E._TCP4_ROW, 5037) == set()
    v6 = struct.pack("<I", 1) + struct.pack("<16sII16sIIII", b"", 0, port(5575), b"", 0, 0, 2, BOT)
    assert E.parse_tcp_table(v6, E._TCP6_ROW, 5575) == {BOT}


def test_close_terminates_that_pid_only_without_asking_the_window(control, backend):
    control.close(control.identify())
    assert backend.did("terminate") == [BOT] and OTHER in backend.images
    assert control.clock() == 0
    assert not hasattr(E.WindowsBackend, "post_close")  # WM_CLOSE would open a confirmation dialog


def test_half_closed_emulator_is_still_terminated(control, backend):
    def lose_window_and_port():
        backend.windows = [w for w in backend.windows if w.pid != BOT]
        backend.ports[5575] = set()

    before_terminate(control, lose_window_and_port)
    control.close(control.identify())
    assert backend.did("terminate") == [BOT]


def test_pid_changed_before_close(control, backend):
    inst = control.identify()
    backend.die(BOT)
    backend.images[STRANGER] = "HD-Player.exe"
    backend.ports[5575] = {STRANGER}
    backend.windows.append(E.Window(66, STRANGER, "my-instance"))
    with pytest.raises(E.EmulatorError, match="identity changed"):
        control.close(inst)
    assert backend.did("terminate") == []


@pytest.mark.parametrize("change", ["port", "window", "image"])
def test_identity_changed_between_identify_and_terminate(control, backend, change):
    def swap():
        if change == "port":
            backend.ports[5575] = {STRANGER}
        elif change == "window":
            backend.images[STRANGER] = "HD-Player.exe"
            backend.windows.append(E.Window(66, STRANGER, "my-instance"))
        else:
            backend.images[BOT] = "notepad.exe"

    before_terminate(control, swap)
    with pytest.raises(E.EmulatorError, match="nothing terminated"):
        control.close(control.identify())
    assert backend.did("terminate") == []


@pytest.mark.parametrize("where", ["open", "terminate"])
def test_terminate_denied(control, backend, where):
    setattr(backend, f"{where}_error", PermissionError("access denied"))
    inst = control.identify()
    with pytest.raises(E.EmulatorError, match="elevation"):
        control.close(inst)
    assert BOT in backend.images


def test_process_surviving_terminate(control, backend):
    backend.on_terminate = lambda pid: None
    with pytest.raises(E.EmulatorError, match="did not exit within 300 s"):
        control.restart()
    assert control.clock() >= E.EXIT_WAIT_S == 300
    assert backend.spawned == []  # it is still there: never launch on top of it


def test_an_exit_taking_minutes_is_waited_for_then_relaunched(control, backend):
    slow_exit(control, backend, 160)
    assert "terminated" in control.restart()
    assert 160 <= control.clock() < E.EXIT_WAIT_S
    assert BOT not in backend.images and len(backend.spawned) == 1


@pytest.mark.parametrize("fault", ["wait fails", "handle never signals"])
def test_a_failed_close_still_relaunches_once_the_instance_is_gone(control, backend, fault):
    def has_exited(handle):
        if fault == "wait fails" and handle[1] not in backend.images:
            raise OSError("WaitForSingleObject failed")
        return False

    backend.has_exited = has_exited
    assert "gone" in control.restart()
    assert len(backend.spawned) == 1


def test_stop_before_terminate_closes_nothing(control, backend):
    with pytest.raises(E.EmulatorStopped, match="STOP"):
        control.restart(stop=lambda: "STOP file present")
    assert backend.did("terminate") == [] and backend.spawned == []


def test_stop_during_the_exit_wait_gives_up_quickly(control, backend):
    slow_exit(control, backend, 160)
    with pytest.raises(E.EmulatorStopped, match="stopped waiting"):
        control.restart(stop=lambda: "STOP file present" if control.clock() >= 10 else None)
    assert control.clock() == 10 and backend.spawned == []


def test_stop_after_the_instance_has_gone_still_relaunches(control, backend):
    control.restart(stop=lambda: "STOP file present" if backend.did("terminate") else None)
    assert len(backend.spawned) == 1


def test_window_without_a_listener_is_reported_as_starting(control, backend):
    backend.ports[5575] = set()
    with pytest.raises(E.EmulatorStarting):
        control.identify()


def test_can_close(control, backend):
    inst = control.identify()
    assert control.can_close(inst) == (True, "ok")
    backend.open_error = PermissionError("access denied")
    ok, why = control.can_close(inst)
    assert not ok and "elevation" in why


def test_restart_closes_then_launches(control, backend):
    assert "terminated" in control.restart()
    assert len(backend.spawned) == 1
    assert backend.did("terminate") == [BOT]


def test_restart_without_permission_closes_nothing(control, backend):
    backend.open_error = PermissionError("access denied")
    with pytest.raises(E.EmulatorError, match="elevation"):
        control.restart()
    assert backend.did("terminate") == []
    assert backend.spawned == []


def test_restart_when_not_running_only_launches(control, backend):
    backend.die(BOT)
    assert "was not running" in control.restart()
    assert backend.touched == [] and len(backend.spawned) == 1


def test_restart_does_not_launch_while_the_instance_still_shows(control, backend):
    # the process exits but another one takes the port: never launch on top of that
    def replaced(pid):
        backend.die(pid)
        backend.ports[5575] = {STRANGER}

    backend.on_terminate = replaced
    with pytest.raises(E.EmulatorError, match="not starting it"):
        control.restart(gone_timeout_s=5)
    assert backend.spawned == []


def test_launch_command(control, backend):
    control.launch()
    assert backend.spawned == [[r"C:\Program Files\BlueStacks_nxt\HD-Player.exe", "--instance", "Pie64_2",
                                "--cmd", "launchApp", "--package", "com.run.tower.defense"]]


def test_spawn_is_detached_with_no_window(monkeypatch):
    calls = []
    monkeypatch.setattr(E.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    E.WindowsBackend().spawn(["player.exe", "--instance", "Pie64_2"])
    ((argv, kw),) = calls
    assert argv == ["player.exe", "--instance", "Pie64_2"]
    assert kw["creationflags"] == NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert kw["close_fds"] is True
    assert {kw["stdin"], kw["stdout"], kw["stderr"]} == {subprocess.DEVNULL}


@pytest.mark.parametrize("winerror, match", [(740, "needs elevation"), (None, "could not start")])
def test_launch_failure(control, backend, winerror, match):
    error = OSError("failed")
    error.winerror = winerror
    backend.spawn_error = error
    with pytest.raises(E.EmulatorError, match=match):
        control.launch()


def test_launch_missing_player(control, backend):
    backend.player_exists = False
    with pytest.raises(E.EmulatorError, match="not found"):
        control.launch()
    assert backend.spawned == []


def test_not_windows(monkeypatch):
    monkeypatch.setattr(E.sys, "platform", "linux")
    with pytest.raises(E.EmulatorError, match="only supported on Windows"):
        E.WindowsBackend().listening_pids(5575)


def test_probe_changes_nothing(control, backend, capsys):
    assert E.main(["--probe"], control=control) == 0
    assert f"pid {BOT}" in capsys.readouterr().out
    assert backend.did("terminate") == [] and backend.spawned == []


def test_no_window_title_refuses_every_action_and_logs_once(backend, caplog):
    import logging
    clock = Clock()
    ctl = E.EmulatorControl(E.EmulatorSettings(), backend=backend, sleep=clock.sleep, clock=clock)  # no title
    assert E.EmulatorSettings().window_title == ""  # no default title in tracked code
    with caplog.at_level(logging.WARNING, logger="ksbot.emulator"):
        for _ in range(3):
            with pytest.raises(E.EmulatorError, match="window_title is not set"):
                ctl.identify()
        with pytest.raises(E.EmulatorError):
            ctl.launch()
    assert sum("window_title is not set" in r.message for r in caplog.records) == 1
    assert not backend.touched  # nothing was closed, terminated or started


def test_main_probe_without_title_reports_refused(backend, capsys, monkeypatch):
    monkeypatch.setattr(E, "recovery_window_title", lambda: None)
    clock = Clock()
    ctl = E.EmulatorControl(E.EmulatorSettings(), backend=backend, sleep=clock.sleep, clock=clock)
    assert E.main(["--probe"], control=ctl) == 1
    assert "REFUSED" in capsys.readouterr().out
