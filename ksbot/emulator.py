"""Identify, close and relaunch exactly one BlueStacks instance: the bot's own.

Other instances are other accounts and must never be touched, so a process is chosen only when every
signal agrees (it listens on this instance's ADB port, it is HD-Player.exe, it owns the one window
with this instance's title, bluestacks.conf says the same) and anything ambiguous is refused with an
EmulatorError. Nothing is ever selected by image name alone, no process tree is killed, no dialog is
clicked. Standard library only; importing this module does nothing.

Closing is TerminateProcess straight away, never WM_CLOSE: a close request only opens BlueStacks' own
"Close <instance>" confirmation window, which must not be clicked, so it would cost the whole wait and
leave a dialog on the screen. The process can then take minutes to exit (about 150 s seen live).

`python -m ksbot.emulator --probe` identifies the instance and says whether it could be closed. It
changes nothing.
"""
from __future__ import annotations

import argparse
import ctypes
import functools
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import time
from dataclasses import dataclass

from ksbot.localsettings import recovery_window_title
from .procutil import NO_WINDOW

PLAYER_IMAGE = "hd-player.exe"
EXIT_WAIT_S = 300.0  # after TerminateProcess
GONE_WAIT_S = 60.0  # after the process exited, for its port and window to disappear
POLL_S = 0.5
ERROR_ACCESS_DENIED = 5


@dataclass(frozen=True)
class EmulatorSettings:
    player_path: str = r"C:\Program Files\BlueStacks_nxt\HD-Player.exe"
    instance: str = "Pie64_2"  # BlueStacks internal instance name
    window_title: str = ""  # display name = main window title; no default (local.yml), empty = refuse
    adb_port: int = 5575  # this instance's ADB port (127.0.0.1:5575)
    package: str = "com.run.tower.defense"
    conf_path: str = r"C:\ProgramData\BlueStacks_nxt\bluestacks.conf"


@dataclass(frozen=True)
class Instance:
    pid: int
    hwnd: int | None  # main window handle if found
    title: str


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    title: str


class EmulatorError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EmulatorStarting(EmulatorError):
    """The window is there but nothing listens on the ADB port: booting (or closing). Transient."""


class EmulatorStopped(EmulatorError):
    """The caller's stop check asked us to give up waiting."""


def _never() -> None:
    return None


@dataclass(frozen=True)
class ConfInstance:
    ports: frozenset[int]
    display_name: str | None


_CONF_LINE = re.compile(r'^bst\.instance\.([^.=]+)\.((?:status\.)?adb_port|display_name)="(.*)"\s*$')


def parse_conf(text: str) -> dict[str, ConfInstance]:
    """Instance name -> its ADB ports (adb_port and status.adb_port) and display name."""
    ports: dict[str, set[int]] = {}
    names: dict[str, str] = {}
    for line in text.splitlines():
        m = _CONF_LINE.match(line)
        if not m:
            continue
        instance, key, value = m.groups()
        found = ports.setdefault(instance, set())
        if key == "display_name":
            names[instance] = value
        elif value.isdigit() and 0 < int(value) < 65536:
            found.add(int(value))
    return {i: ConfInstance(frozenset(p), names.get(i)) for i, p in ports.items()}


# MIB_TCPROW_OWNER_PID and MIB_TCP6ROW_OWNER_PID: (row layout, index of local port, index of pid)
_TCP4_ROW = (struct.Struct("<6I"), 2, 5)
_TCP6_ROW = (struct.Struct("<16sII16sIIII"), 2, 7)


def parse_tcp_table(buf: bytes, layout, port: int) -> set[int]:
    """PIDs owning a row for local `port` in a MIB_TCP(6)TABLE_OWNER_PID buffer."""
    row, port_at, pid_at = layout
    (count,) = struct.unpack_from("<I", buf, 0)
    pids = set()
    for i in range(count):
        fields = row.unpack_from(buf, 4 + i * row.size)
        if socket.ntohs(fields[port_at] & 0xFFFF) == port:  # network byte order
            pids.add(fields[pid_at])
    return pids


class WindowsBackend:
    """Every OS call, so tests can replace them all. DLLs load on first use."""

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000

    def __init__(self) -> None:
        self._dlls = None

    def _load(self):
        if self._dlls is None:
            if sys.platform != "win32":
                raise EmulatorError("emulator control is only supported on Windows")
            from ctypes import wintypes as w

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            iphlpapi = ctypes.WinDLL("iphlpapi")

            class ProcessEntry(ctypes.Structure):
                _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD),
                            ("cntThreads", w.DWORD), ("th32ParentProcessID", w.DWORD),
                            ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD), ("szExeFile", w.WCHAR * 260)]

            enum_proc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
            entry_ptr = ctypes.POINTER(ProcessEntry)
            for dll, name, restype, argtypes in (
                (kernel32, "OpenProcess", w.HANDLE, [w.DWORD, w.BOOL, w.DWORD]),
                (kernel32, "CloseHandle", w.BOOL, [w.HANDLE]),
                (kernel32, "WaitForSingleObject", w.DWORD, [w.HANDLE, w.DWORD]),
                (kernel32, "TerminateProcess", w.BOOL, [w.HANDLE, w.UINT]),
                (kernel32, "CreateToolhelp32Snapshot", w.HANDLE, [w.DWORD, w.DWORD]),
                (kernel32, "Process32FirstW", w.BOOL, [w.HANDLE, entry_ptr]),
                (kernel32, "Process32NextW", w.BOOL, [w.HANDLE, entry_ptr]),
                (user32, "EnumWindows", w.BOOL, [enum_proc, w.LPARAM]),
                (user32, "IsWindowVisible", w.BOOL, [w.HWND]),
                (user32, "GetWindowThreadProcessId", w.DWORD, [w.HWND, ctypes.POINTER(w.DWORD)]),
                (user32, "GetWindowTextW", ctypes.c_int, [w.HWND, w.LPWSTR, ctypes.c_int]),
                (iphlpapi, "GetExtendedTcpTable", w.DWORD,
                 [ctypes.c_void_p, ctypes.POINTER(w.DWORD), w.BOOL, w.ULONG, ctypes.c_int, w.ULONG]),
            ):
                fn = getattr(dll, name)
                fn.restype, fn.argtypes = restype, argtypes
            self._dlls = (kernel32, user32, iphlpapi, ProcessEntry, enum_proc)
        return self._dlls

    def listening_pids(self, port: int) -> set[int]:
        iphlpapi = self._load()[2]
        pids: set[int] = set()
        for family, layout in ((2, _TCP4_ROW), (23, _TCP6_ROW)):  # AF_INET, AF_INET6
            size = ctypes.c_ulong(0)
            buf = None
            for _ in range(5):  # the table can grow between the size query and the read
                # 3 = TCP_TABLE_OWNER_PID_LISTENER
                rc = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, 3, 0)
                if rc == 0 and buf is not None:
                    break
                if rc not in (0, 122):  # ERROR_INSUFFICIENT_BUFFER
                    raise OSError(f"GetExtendedTcpTable failed with error {rc}")
                buf = ctypes.create_string_buffer(max(size.value, 4))
            else:
                raise OSError("GetExtendedTcpTable: the TCP table kept changing size")
            pids |= parse_tcp_table(buf.raw, layout, port)
        return pids

    def process_image(self, pid: int) -> str | None:
        """Executable name of a running process (works for elevated ones too), None if there is none."""
        kernel32, _, _, process_entry, _ = self._load()
        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if snapshot in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = process_entry()
            entry.dwSize = ctypes.sizeof(entry)
            more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            if not more:
                raise ctypes.WinError(ctypes.get_last_error())
            while more:
                if entry.th32ProcessID == pid:
                    return entry.szExeFile
                more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
            return None
        finally:
            kernel32.CloseHandle(snapshot)

    def visible_windows(self) -> list[Window]:
        _, user32, _, _, enum_proc = self._load()
        from ctypes import wintypes as w

        found: list[Window] = []

        def visit(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                pid = w.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                # for another process this reads the stored caption: a hung window cannot block it
                title = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, title, len(title))
                found.append(Window(hwnd, pid.value, title.value))
            return True

        if not user32.EnumWindows(enum_proc(visit), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return found

    def open_for_terminate(self, pid: int):
        """A handle that can terminate and wait. While it is open Windows cannot reuse the PID."""
        kernel32 = self._load()[0]
        rights = self._PROCESS_TERMINATE | self._SYNCHRONIZE | self._PROCESS_QUERY_LIMITED_INFORMATION
        handle = kernel32.OpenProcess(rights, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def has_exited(self, handle) -> bool:
        kernel32 = self._load()[0]
        rc = kernel32.WaitForSingleObject(handle, 0)
        if rc == 0xFFFFFFFF:  # WAIT_FAILED
            raise ctypes.WinError(ctypes.get_last_error())
        return rc == 0  # WAIT_OBJECT_0

    def terminate(self, handle) -> None:
        kernel32 = self._load()[0]
        if not kernel32.TerminateProcess(handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close_handle(self, handle) -> None:
        self._load()[0].CloseHandle(handle)

    def file_exists(self, path: str) -> bool:
        return os.path.isfile(path)

    def read_conf(self, path: str) -> str:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()

    def spawn(self, argv: list[str]) -> None:
        """Start a program that outlives us. Never waited on; only the DEVNULL handles are inherited."""
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, cwd=os.path.dirname(argv[0]) or None,
                         creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))


def _wraps_os_errors(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except OSError as e:
            raise EmulatorError(f"{method.__name__.lstrip('_')} failed: {e}") from e
    return wrapper


class EmulatorControl:
    def __init__(self, settings: EmulatorSettings, *, backend=None, sleep=time.sleep,
                 clock=time.monotonic, log=None) -> None:
        self.settings = settings
        self.backend = backend if backend is not None else WindowsBackend()
        self.sleep = sleep
        self.clock = clock
        self.log = log or logging.getLogger("ksbot.emulator")
        self._warned_no_title = False

    # -- identification ---------------------------------------------------------------------------

    def _other_ports(self) -> set[int]:
        """Check bluestacks.conf agrees with the settings; return every other instance's ADB ports."""
        s = self.settings
        if not s.window_title:
            if not self._warned_no_title:
                self._warned_no_title = True
                self.log.warning("emulator control refused: recovery.window_title is not set in local.yml, "
                                 "so BlueStacks will not be restarted (no title is ever guessed)")
            raise EmulatorError("recovery.window_title is not set in local.yml; refusing to touch BlueStacks")
        try:
            conf = parse_conf(self.backend.read_conf(s.conf_path))
        except OSError as e:
            raise EmulatorError(f"cannot read {s.conf_path}: {e}") from e
        own = conf.get(s.instance)
        if own is None:
            raise EmulatorError(f"instance {s.instance} is not in {s.conf_path}")
        if s.adb_port not in own.ports:
            raise EmulatorError(f"bluestacks.conf gives {s.instance} ADB port(s) {sorted(own.ports)}, "
                                f"not {s.adb_port}")
        if own.display_name != s.window_title:
            raise EmulatorError(f"bluestacks.conf names {s.instance} {own.display_name!r}, "
                                f"not {s.window_title!r}")
        others = {name: c for name, c in conf.items() if name != s.instance}
        for name, c in others.items():
            if s.adb_port in c.ports:
                raise EmulatorError(f"bluestacks.conf also gives ADB port {s.adb_port} to {name}")
            if c.display_name == s.window_title:
                raise EmulatorError(f"bluestacks.conf also names {name} {s.window_title!r}")
        return {p for c in others.values() for p in c.ports}

    def _is_player(self, pid: int) -> bool:
        return (self.backend.process_image(pid) or "").lower() == PLAYER_IMAGE

    def _titled_players(self) -> list[Window]:
        # other programs may use the same title (an Explorer folder, say): only HD-Player counts
        return [w for w in self.backend.visible_windows()
                if w.title == self.settings.window_title and self._is_player(w.pid)]

    def _refuse_other_ports(self, pid: int, other_ports: set[int]) -> None:
        for port in sorted(other_ports):
            if pid in self.backend.listening_pids(port):
                raise EmulatorError(f"pid {pid} also listens on another instance's ADB port {port}")

    @_wraps_os_errors
    def identify(self) -> Instance | None:
        """None = unambiguously not running (no listener on adb_port AND no HD-Player window titled
        window_title). Raises EmulatorError when ambiguous or contradictory (refuse to act)."""
        port, title = self.settings.adb_port, self.settings.window_title
        other_ports = self._other_ports()
        owners = self.backend.listening_pids(port)
        windows = self._titled_players()
        if not owners and not windows:
            return None
        if len(owners) > 1:
            raise EmulatorError(f"several processes listen on port {port}: pids {sorted(owners)}")
        if len(windows) > 1:
            raise EmulatorError(f"several BlueStacks windows are titled {title!r}: pids "
                                f"{sorted(w.pid for w in windows)}")
        if not owners:
            raise EmulatorStarting(f"a BlueStacks window titled {title!r} (pid {windows[0].pid}) exists but "
                                   f"nothing listens on port {port} (starting, closing or ADB off?)")
        (pid,) = owners
        if not self._is_player(pid):
            raise EmulatorError(f"port {port} is owned by {self.backend.process_image(pid)!r} "
                                f"(pid {pid}), not HD-Player.exe")
        if not windows:
            raise EmulatorError(f"pid {pid} listens on port {port} but has no visible window titled {title!r}")
        if windows[0].pid != pid:
            raise EmulatorError(f"the window titled {title!r} belongs to pid {windows[0].pid} but port "
                                f"{port} belongs to pid {pid}")
        self._refuse_other_ports(pid, other_ports)
        return Instance(pid=pid, hwnd=windows[0].hwnd, title=title)

    def _reverify(self, pid: int) -> None:
        """Last check before terminating. The process was fully identified while we held its handle, so
        a half-closed emulator may have lost its window or port; neither may point anywhere else."""
        other_ports = self._other_ports()
        if not self._is_player(pid):
            raise EmulatorError(f"pid {pid} is no longer HD-Player.exe; nothing terminated")
        owners = self.backend.listening_pids(self.settings.adb_port)
        strangers = (owners | {w.pid for w in self._titled_players()}) - {pid}
        if strangers:
            raise EmulatorError(f"identity changed: expected pid {pid}, now also {sorted(strangers)}; "
                                "nothing terminated")
        self._refuse_other_ports(pid, other_ports)

    # -- closing ----------------------------------------------------------------------------------

    def can_close(self, inst: Instance) -> tuple[bool, str]:
        """Non-destructive: can this process open `inst` with the right to terminate it?"""
        try:
            handle = self.backend.open_for_terminate(inst.pid)
        except OSError as e:
            if getattr(e, "winerror", None) == ERROR_ACCESS_DENIED or isinstance(e, PermissionError):
                return False, (f"cannot close BlueStacks without elevation: Windows denied access to "
                               f"HD-Player (pid {inst.pid})")
            return False, f"cannot open HD-Player (pid {inst.pid}): {e}"
        self.backend.close_handle(handle)
        return True, "ok"

    @_wraps_os_errors
    def close(self, inst: Instance, *, timeout_s: float = EXIT_WAIT_S, stop=_never) -> None:
        """Terminate that exact PID and wait for it to exit. Raises EmulatorError on failure,
        EmulatorStopped when `stop()` returns a reason (nothing is terminated if it already does)."""
        self._close(inst, timeout_s, stop)

    @_wraps_os_errors
    def is_player(self, pid: int) -> bool:
        """Is that PID (still) an HD-Player process? True for one that is still exiting."""
        return self._is_player(pid)

    def _close(self, inst: Instance, timeout_s: float, stop, on_terminate=lambda pid: None) -> str:
        handle, denied = None, None
        # opened before identifying, so that the PID we check is the process we later act on
        try:
            handle = self.backend.open_for_terminate(inst.pid)
        except OSError as e:
            denied = e

        def exited() -> bool:
            return self.backend.has_exited(handle) if handle is not None else not self._is_player(inst.pid)

        try:
            current = self.identify()
            if current is None and exited():
                return "it had already exited"
            if current is None or current.pid != inst.pid:
                now = "nothing" if current is None else f"pid {current.pid}"
                raise EmulatorError(f"identity changed: expected pid {inst.pid}, found {now}; nothing closed")

            if handle is None:
                raise EmulatorError(f"cannot close BlueStacks without elevation: pid {inst.pid} could not "
                                    f"be opened for termination ({denied})")
            self._reverify(inst.pid)
            if exited():
                return "it had already exited"
            why = stop()
            if why:
                raise EmulatorStopped(f"{why}: BlueStacks was not closed")
            self.log.warning("terminating HD-Player pid %d", inst.pid)
            on_terminate(inst.pid)  # if the caller cannot record it, nothing is terminated
            try:
                self.backend.terminate(handle)
            except OSError as e:
                if not exited():  # TerminateProcess is also refused for a process already exiting
                    raise EmulatorError(f"cannot close BlueStacks without elevation: terminating pid "
                                        f"{inst.pid} was refused ({e})") from e
            if not self._wait(exited, timeout_s, stop):
                raise EmulatorError(f"BlueStacks (pid {inst.pid}) did not exit within {timeout_s:.0f} s "
                                    "of being terminated")
            return "terminated"
        finally:
            if handle is not None:
                self.backend.close_handle(handle)

    def _wait(self, done, timeout_s: float, stop=_never) -> bool:
        deadline = self.clock() + timeout_s
        while not done():
            why = stop()
            if why:
                raise EmulatorStopped(f"{why}: stopped waiting for BlueStacks to close")
            if self.clock() >= deadline:
                return False
            self.sleep(POLL_S)
        return True

    # -- launching --------------------------------------------------------------------------------

    @_wraps_os_errors
    def launch(self) -> None:
        """Start this instance and the game, like the User's shortcut. Does not wait for it."""
        s = self.settings
        self._other_ports()  # never start an instance that is not the one the settings describe
        if not self.backend.file_exists(s.player_path):
            raise EmulatorError(f"BlueStacks player not found at {s.player_path}")
        argv = [s.player_path, "--instance", s.instance, "--cmd", "launchApp", "--package", s.package]
        self.log.info("starting BlueStacks instance %s", s.instance)
        try:
            self.backend.spawn(argv)
        except OSError as e:
            hint = " (it needs elevation)" if getattr(e, "winerror", None) == 740 else ""
            raise EmulatorError(f"could not start BlueStacks{hint}: {e}") from e

    @_wraps_os_errors
    def restart(self, *, exit_timeout_s: float = EXIT_WAIT_S, gone_timeout_s: float = GONE_WAIT_S,
                stop=_never, on_terminate=lambda pid: None) -> str:
        """Close the instance if it is running, then launch it. Returns what was done.

        Once the instance is gone it is always launched again, even if closing it reported an error or
        `stop()` asked to give up: launching is instant and closed is the worse state. While it is not
        gone yet, `stop()` ends the wait with EmulatorStopped and the caller launches it later.
        `on_terminate(pid)` is called just before TerminateProcess, so the caller can remember the PID."""
        inst = self.identify()
        if inst is None:
            self.launch()
            return f"BlueStacks {self.settings.instance} was not running: started it"
        ok, why = self.can_close(inst)
        if not ok:
            raise EmulatorError(why)
        try:
            how = self._close(inst, exit_timeout_s, stop, on_terminate)
            self._wait_gone(gone_timeout_s, stop)
        except (EmulatorError, OSError) as e:
            if not self._gone(inst.pid):
                raise
            self.log.warning("closing BlueStacks reported a problem but it is gone: %s", e)
            how = "gone"
        self.launch()
        return f"BlueStacks {self.settings.instance} (pid {inst.pid}): {how}, then started it again"

    def _gone(self, pid: int) -> bool:
        """The process has exited and nothing of the instance shows. False when in any doubt."""
        try:
            return not self._is_player(pid) and self.identify() is None
        except (EmulatorError, OSError):
            return False

    def _wait_gone(self, timeout_s: float, stop) -> None:
        last = ""

        def gone() -> bool:
            nonlocal last
            try:
                inst = self.identify()
            except EmulatorError as e:  # half torn down looks contradictory: keep waiting
                last = e.reason
                return False
            last = f"pid {inst.pid} is running" if inst else ""
            return inst is None

        if not self._wait(gone, timeout_s, stop):
            raise EmulatorError(f"BlueStacks was closed but still shows after {timeout_s:.0f} s, "
                                f"not starting it: {last}")


def main(argv: list[str] | None = None, *, control: EmulatorControl | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ksbot.emulator",
                                     description="Read-only check of the bot's BlueStacks instance.")
    parser.add_argument("--probe", action="store_true", required=True,
                        help="identify the instance and check it could be closed; changes nothing")
    parser.parse_args(argv)
    control = control or EmulatorControl(EmulatorSettings(window_title=recovery_window_title() or ""))
    s = control.settings
    try:
        inst = control.identify()
    except EmulatorError as e:
        print(f"REFUSED: {e.reason}")
        return 1
    if inst is None:
        print(f"{s.instance} ({s.window_title}, port {s.adb_port}) is not running")
        return 0
    ok, why = control.can_close(inst)
    print(f"{s.instance} ({inst.title}, port {s.adb_port}) is pid {inst.pid}, window {inst.hwnd}")
    print("can close: yes" if ok else f"can close: NO - {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
