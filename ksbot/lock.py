"""Cross-process mutual exclusion: one process at a time may tap the game.

An OS file lock on a small file (msvcrt.locking on Windows, fcntl.flock elsewhere so tests run
anywhere). The OS drops the lock when the owning process dies for any reason, so a crashed bot
never leaves a stale lock behind. Byte 0 is the locked byte; the holder's pid / start time /
mode are written as JSON from byte 1 on, which other processes can read while the lock is held
(Windows locks are mandatory, so the locked byte itself is never read).

The lock files live in a local per-user folder (see `lock_dir`), never in the project folder: the
project folder may be synced by a cloud-sync tool, which turns a file that is rewritten every few minutes
(the watchdog's probe) into "[conflicted N]" copies.

Standard library only: supervisor.py and watchdog.py import this too.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - exercised on non-Windows only
    msvcrt = None
    import fcntl

POLL_SECONDS = 3.0
LOG_EVERY_SECONDS = 60.0


def _resolve_base(local_file: Path | None = None, environ=None) -> Path:
    """The folder that holds one sub-folder per checkout: `locks.dir` of local.yml when set, else
    %LOCALAPPDATA%\\ksbot\\locks (~/.local/state/ksbot/locks when LOCALAPPDATA is unset)."""
    from ksbot import localsettings  # stdlib-only; reads PyYAML only if it is installed
    override = localsettings.lock_dir_override(local_file)
    if override is not None:
        return override
    environ = os.environ if environ is None else environ
    appdata = environ.get("LOCALAPPDATA")
    if appdata:
        return Path(appdata) / "ksbot" / "locks"
    return Path.home() / ".local" / "state" / "ksbot" / "locks"


def base_dir() -> Path:
    return _resolve_base()


def lock_dir(root: str | Path) -> Path:
    """The lock folder of the checkout at `root`: a short hash of its path keeps two checkouts apart
    without writing the path itself anywhere."""
    key = hashlib.sha1(str(Path(root).resolve()).lower().encode("utf-8")).hexdigest()[:12]
    return base_dir() / key


def lock_file(root: str | Path, name: str) -> Path:
    return lock_dir(root) / name


@dataclass(frozen=True)
class Holder:
    pid: int | None
    started: str  # local ISO time, "" if unknown
    mode: str

    def describe(self) -> str:
        who = f"pid {self.pid}" if self.pid is not None else "pid unknown"
        since = f", started {self.started}" if self.started else ""
        mode = f", {self.mode}" if self.mode else ""
        return f"{who}{since}{mode}"


class InstanceLock:
    """Non-blocking try-lock on `path`; see `acquire_waiting` for the queueing behaviour."""

    def __init__(self, path: str | Path, mode: str = "", legacy: str | Path | None = None) -> None:
        self.path = Path(path)
        self.mode = mode
        self.legacy = Path(legacy) if legacy is not None else None
        self._fh = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def try_acquire(self) -> bool:
        """True if this object now holds the lock (also when it already did)."""
        if self._fh is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o644)
        fh = os.fdopen(fd, "r+b", buffering=0)
        try:
            self._lock(fh)
        except OSError:
            fh.close()
            return False
        if self._legacy_held():
            self._unlock(fh)
            fh.close()
            return False
        self._fh = fh
        info = {"pid": os.getpid(), "started": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "mode": self.mode}
        fh.seek(0)
        fh.write(b"L" + json.dumps(info).encode("utf-8"))
        fh.truncate()
        return True

    def _legacy_held(self) -> bool:
        """TRANSITIONAL (remove once no process started before the lock move can still be running):
        an old supervisor / bot holds its lock in the project folder. Look at that file read-only: never
        create, write, truncate or delete it. Held by another process means we must not run."""
        if self.legacy is None or not self.legacy.exists() or self.legacy.resolve() == self.path.resolve():
            return False
        try:
            fd = os.open(str(self.legacy), os.O_RDWR)  # no O_CREAT
        except OSError:
            return False
        fh = os.fdopen(fd, "r+b", buffering=0)
        try:
            try:
                self._lock(fh)
            except OSError:
                return True
            self._unlock(fh)
            return False
        finally:
            fh.close()

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            fh.seek(0)
            fh.write(b"L")  # drop the holder info before the lock is gone
            fh.truncate()
            self._unlock(fh)
        finally:
            fh.close()

    def holder(self) -> Holder | None:
        """Who wrote the lock file last (meaningful while someone holds it); None if unreadable."""
        try:
            with open(self.path, "rb") as f:
                f.seek(1)
                data = json.loads(f.read().decode("utf-8"))
            pid = data.get("pid")
            return Holder(pid if isinstance(pid, int) else None, str(data.get("started", "")),
                          str(data.get("mode", "")))
        except (OSError, ValueError, AttributeError):
            return None

    def __enter__(self) -> "InstanceLock":
        if not self.try_acquire():
            raise OSError("lock is held by another process")
        return self

    def __exit__(self, *exc) -> None:
        self.release()

    @staticmethod
    def _lock(fh) -> None:
        if msvcrt is not None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:  # pragma: no cover - non-Windows
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(fh) -> None:
        if msvcrt is not None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - non-Windows
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


ACQUIRED, TIMEOUT, STOPPED = "acquired", "timeout", "stopped"


def acquire_waiting(
    lock: InstanceLock,
    *,
    timeout_seconds: float,
    stop: Callable[[], bool] = lambda: False,
    log: Callable[[str], None] = lambda msg: None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = POLL_SECONDS,
    log_every_seconds: float = LOG_EVERY_SECONDS,
) -> tuple[str, Holder | None]:
    """Queue for the lock: poll every few seconds until it is free (ACQUIRED), the timeout
    passes (TIMEOUT) or `stop()` turns true (STOPPED, checked before every attempt). Returns
    (outcome, last holder seen). Logs the first wait immediately, then every `log_every_seconds`."""
    start = clock()
    last_logged: float | None = None
    holder: Holder | None = None
    while True:
        if stop():
            return STOPPED, holder
        if lock.try_acquire():
            return ACQUIRED, holder
        holder = lock.holder() or holder
        now = clock()
        if now - start >= timeout_seconds:
            return TIMEOUT, holder
        if last_logged is None or now - last_logged >= log_every_seconds:
            who = holder.pid if holder and holder.pid is not None else "unknown"
            log(f"waiting for another bot instance (pid {who}); queued {int(now - start)}s, "
                f"giving up after {int(timeout_seconds)}s")
            last_logged = now
        sleep(min(poll_seconds, start + timeout_seconds - now))
