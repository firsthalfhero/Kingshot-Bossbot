"""Event-driven runner: act, work out the earliest moment anything needs attention, sleep until then.

Default mode is dry-run (the tap gate is built with live=False). --observe-only never builds a gate.
"""
from __future__ import annotations

import logging
import random
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from ksbot import heartbeat
from ksbot import lock as locking
from ksbot.config import Config
from ksbot.device import DeviceError
from ksbot.reconnect import Reconnector
from ksbot.recovery import Recovery
from ksbot.recovery_state import active_flags
from ksbot.state import State, TaskRecord
from ksbot.tasks.base import Context, TaskResult

# exit codes
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_PREFLIGHT = 3
EXIT_LOCK_TIMEOUT = 4  # another bot instance held the tap lock for the whole wait
EXIT_INTERRUPTED = 130

CHUNK_SECONDS = 5.0
NATIVE_SIZE = (720, 1280)
PROXY_FIX = 'settings put global http_proxy :0'
DEVICE_ERROR_RETRY_MINUTES = 2  # look again soon while recovery is collecting evidence


def local_now() -> datetime:
    return datetime.now().astimezone()


@dataclass
class Wake:
    at: datetime
    reason: str


def compute_wake(
    now: datetime,
    candidates: list[tuple[str, datetime | None]],
    config: Config,
    rng: random.Random,
) -> Wake:
    """Earliest candidate + jitter, capped at now+fallback, floored at now+min_sleep.

    `candidates` is (label, due-or-None); None means unknown and counts as the fallback recheck.
    """
    sch = config.scheduling
    cap = now + timedelta(minutes=sch.fallback_recheck_minutes)
    floor = now + timedelta(seconds=sch.min_sleep_seconds)
    best: tuple[datetime, str] | None = None
    for label, due in candidates:
        if due is None:
            due, label = cap, f"{label}/unknown end time, fallback recheck"
        else:
            lo, hi = sch.wake_jitter_seconds
            due = due + timedelta(seconds=rng.uniform(lo, hi))
            label = f"{label}/due"
        if best is None or due < best[0]:
            best = (due, label)
    if best is None:
        return Wake(max(cap, floor), "no tasks/fallback recheck")
    at, reason = best
    if at > cap:
        at, reason = cap, f"{reason.split('/')[0]}/capped at fallback recheck"
    if at < floor:
        at = floor
    return Wake(at, reason)


class Runner:
    def __init__(
        self,
        config: Config,
        device: Any,
        gate: Any,
        tasks: list,
        state: State,
        *,
        screens: Any,
        budget: Any = None,
        live: bool = False,
        observe_only: bool = False,
        log: logging.Logger | None = None,
        now: Callable[[], datetime] = local_now,
        sleep: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
        lock: Any = None,
        lock_clock: Callable[[], float] | None = None,
        policy: Any = None,
        emulator_factory: Callable[[], Any] | None = None,  # builds ksbot.emulator.EmulatorControl
    ) -> None:
        if live and observe_only:
            raise ValueError("--live and --observe-only cannot be combined")
        self.config, self.device, self.gate, self.tasks, self.state = config, device, gate, tasks, state
        self.screens, self.budget = screens, budget
        self.policy = policy
        self.live, self.observe_only = live, observe_only
        self.log = log or logging.getLogger("ksbot.runner")
        self.now = now
        self._raw_sleep = sleep or time.sleep
        self.sleep = self._beating_sleep  # tasks and recovery sleep through this, so they beat too
        self._beater = heartbeat.Beater(config.root)
        self._phase = "starting"
        self.rng = rng or random.Random()
        self._result_due: dict[str, datetime | None] = {}
        self._dry_records: dict[str, TaskRecord] = {}
        self.lock = lock  # InstanceLock or None; only cycles that can tap (live, dry-run) take it
        self.lock_clock = lock_clock or time.monotonic
        self.lock_outcome: str | None = None
        self.reconnector = Reconnector(self)
        self.recovery = Recovery(self, emulator_factory)
        self._not_home_streak = 0  # consecutive cycles that could not get back to the city

    # ------------------------------------------------------------ helpers
    def stop_requested(self) -> bool:
        return self.config.stop_file.exists()

    def beat(self, phase: str | None = None, force: bool = False) -> None:
        """Write the bot's heartbeat (throttled; never raises, see ksbot/heartbeat.py)."""
        if phase is not None:
            self._phase = phase
        self._beater.beat(self._phase, force)

    def _beating_sleep(self, seconds: float) -> None:
        self.beat()
        self._raw_sleep(seconds)

    def _save(self) -> None:
        self.state.save(self.config.state_path)

    def _context(self) -> Context:
        return Context(
            device=self.device, gate=self.gate, config=self.config, state=self.state, log=self.log,
            live=self.live, now=self.now, sleep=self.sleep, rng=self.rng, policy=self.policy,
        )

    def _failure_shot(self, tag: str) -> None:
        try:
            import cv2

            frame = getattr(self.device, "last_frame", None)
            if frame is None:
                return
            d = self.config.shots_dir
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"{self.now().strftime('%Y%m%d-%H%M%S')}-{tag}.png"
            cv2.imwrite(str(path), frame.image)
            self.log.info("saved failure screenshot %s", path)
        except Exception:  # noqa: BLE001 - best effort only
            self.log.debug("could not save failure screenshot", exc_info=True)

    # ------------------------------------------------------------ preflight (read-only)
    def _read_device(self) -> tuple[tuple, str]:
        self.device.connect()
        return tuple(self.device.screen_size()), (self.device.http_proxy() or "").strip()

    def device_problem(self, info: tuple[tuple, str] | None = None) -> str | None:
        """The safety checks the bot needs before it may touch the game: native screen, no proxy."""
        try:
            size, proxy = info or self._read_device()
        except Exception as e:  # noqa: BLE001
            return f"cannot talk to the device: {e}"
        if size != NATIVE_SIZE:
            return "screen is %sx%s, need 720x1280" % size
        if proxy not in ("", ":0", "null"):
            cmd = f'"{self.config.adb.path}" -s {self.config.adb.serial} shell {PROXY_FIX}'
            return (f"BlueStacks has an HTTP proxy set ({proxy}). Refusing to start. "
                    f"Clear it yourself with:\n    {cmd}")
        return None

    def _recover_at_start(self, error: Exception) -> bool:
        """Let recovery try to bring the device back, under the tap lock."""
        if self.lock is None or self.observe_only:
            return self.recovery.preflight(error)
        outcome, _ = locking.acquire_waiting(
            self.lock, timeout_seconds=self.config.scheduling.lock_wait_minutes * 60,
            stop=self.stop_requested, log=self.log.warning, sleep=self.sleep, clock=self.lock_clock)
        if outcome != locking.ACQUIRED:
            return False
        try:
            return self.recovery.preflight(error)
        finally:
            self.lock.release()

    def preflight(self) -> int:
        try:
            try:
                info = self._read_device()
            except Exception as e:  # noqa: BLE001
                if not self._recover_at_start(e):
                    raise
                info = self._read_device()  # once more, after recovery
        except Exception as e:  # noqa: BLE001
            self.log.error("preflight: cannot talk to the device: %s", e)
            return EXIT_PREFLIGHT
        problem = self.device_problem(info)
        if problem:
            msg = f"preflight: {problem}"
            self.log.error(msg)
            if "proxy" in problem:
                print(msg, file=sys.stderr)
            return EXIT_PREFLIGHT
        try:
            fg = self.device.foreground_package()
        except Exception as e:  # noqa: BLE001
            self.log.error("preflight: cannot read foreground app: %s", e)
            return EXIT_PREFLIGHT
        if fg != self.config.game.package:
            self.log.warning("preflight: foreground app is %r, not the game; will wait (never starting it)", fg)
        return EXIT_OK

    # ------------------------------------------------------------ tap lock
    def _locked_cycle(self) -> Wake | None:
        """run_cycle under the cross-process tap lock (queueing if another instance has it).
        Released when the cycle ends or raises, so it is free while this process sleeps.
        Observe-only is read-only and takes no lock. Sets self.lock_outcome on TIMEOUT/STOPPED."""
        self.lock_outcome = None
        if self.lock is None or self.observe_only:
            return self.run_cycle()
        outcome, holder = locking.acquire_waiting(
            self.lock,
            timeout_seconds=self.config.scheduling.lock_wait_minutes * 60,
            stop=self.stop_requested, log=self.log.warning, sleep=self.sleep,
            clock=self.lock_clock)
        if outcome != locking.ACQUIRED:
            self.lock_outcome = outcome
            if outcome == locking.TIMEOUT:
                who = holder.describe() if holder else "unknown holder"
                msg = (f"gave up waiting for another bot instance ({who}) after "
                       f"{self.config.scheduling.lock_wait_minutes} min; not running a cycle")
                self.log.error(msg)
                print(msg, file=sys.stderr)
            return None
        try:
            return self.run_cycle()
        finally:
            self.lock.release()

    # ------------------------------------------------------------ cycle
    def run_cycle(self) -> Wake | None:
        """One cycle. Returns when to wake next, or None if the STOP file asked us to exit."""
        try:
            return self._cycle()
        finally:
            self.recovery.publish()

    def _recover(self, now: datetime) -> None:
        try:
            self.recovery.run(now)
        except Exception as e:  # noqa: BLE001 - recovery must never take the bot down
            self.log.exception("recovery failed: %s", e)

    def _cycle(self) -> Wake | None:
        if self.budget is not None:
            self.budget.new_cycle()
        self.beat("cycle")
        if self.stop_requested():
            return None
        now = self.now()
        st = self.state
        if st.disconnected_until and st.disconnected_until > now:
            return Wake(st.disconnected_until, "disconnected re-check")
        self._recover(now)  # before any task, so a restart never interrupts one
        if self.stop_requested():
            return None
        now = self.now()
        fallback = timedelta(minutes=self.config.scheduling.fallback_recheck_minutes)
        if self.recovery.unsafe:
            self.recovery.unsafe = self.device_problem()
            if self.recovery.unsafe:
                self.log.warning("not running tasks after the restart: %s", self.recovery.unsafe)
                unreachable = self.recovery.unsafe.startswith("cannot talk")
                wait = timedelta(minutes=DEVICE_ERROR_RETRY_MINUTES) if unreachable else fallback
                return self._recovery_cap(Wake(now + wait, "device not ready after a restart"))
        try:
            fg = self.device.foreground_package()
            if fg != self.config.game.package:
                self.log.warning("game is not in the foreground (%r); not starting it, waiting", fg)
                return Wake(now + timedelta(seconds=max(self.config.scheduling.min_sleep_seconds, 60)),
                            "game not in foreground")
            frame = self.device.screenshot()
            screen = self.screens.identify(frame)
        except Exception as e:  # noqa: BLE001 - ADB flake etc.
            self.log.exception("cycle failed before tasks: %s", e)
            st.last_error = f"{type(e).__name__}: {e}"
            st.last_error_at = now
            self._save()
            wake = Wake(now + fallback, "device error, fallback recheck")
            if (isinstance(e, DeviceError) and self.recovery.enabled and self.live
                    and self.recovery.trigger(now) is None and not active_flags(st.recovery, now.date())):
                retry = min(fallback, timedelta(minutes=DEVICE_ERROR_RETRY_MINUTES))
                wake = Wake(now + retry, "device error, quick recheck")
            return self._recovery_cap(wake)
        self.log.debug("screen: %s", getattr(screen, "name", screen))

        if getattr(screen, "name", "") == "DISCONNECTED":
            at, reason = self.reconnector.handle(frame, now)
            return Wake(at, reason)
        self.reconnector.screen_ok(now)

        if self.observe_only:
            self._observe(frame, screen, now)
            return Wake(now + timedelta(minutes=self.config.scheduling.observe_interval_minutes),
                        "observe interval")

        ctx = self._context()
        for task in self.tasks:
            if self.stop_requested():
                return None
            try:
                due = self._is_due(task, self.now())
            except Exception:  # noqa: BLE001 - _run_task isolates and reports it
                due = True
            if not due:
                continue  # nothing due: do not touch the game (the user may be playing)
            wake = self._return_home(ctx)
            if wake is not None:
                return self._recovery_cap(wake)
            self._run_task(task, ctx)
        return self._capped(self._next_wake())

    def _capped(self, wake: Wake) -> Wake:
        """While the kick window after a reconnect is open, wake soon enough to notice a kick."""
        at = self.reconnector.watch_cap(self.now(), wake.at)
        return wake if at == wake.at else Wake(at, "watching for a kick after reconnect")

    def _recovery_cap(self, wake: Wake) -> Wake:
        """Wake earlier if recovery has something due before then."""
        now = self.now()
        at = self.recovery.wake_at(now)
        if at is None:
            return wake
        at = max(at, now + timedelta(seconds=self.config.scheduling.min_sleep_seconds))
        return wake if at >= wake.at else Wake(at, "emulator recovery due")

    def _return_home(self, ctx: Context) -> Wake | None:
        """Get back to the city before a due task runs (the camera may be on the world map or
        in a dialog; Auto-Join also moves it). On HOME this only takes a screenshot. Returns a
        fallback Wake when we cannot get home, None when the task may run."""
        from ksbot import navigation

        now = self.now()
        fallback = timedelta(minutes=self.config.scheduling.fallback_recheck_minutes)
        try:
            navigation.ensure_home(ctx)
            self._not_home_streak = 0
            return None
        except navigation.DryRunStop as e:
            self.log.info("%s", e)
            return Wake(now + fallback, "dry-run: not home")
        except navigation.NavigationError as e:
            self.log.warning("could not return to the city before running tasks: %s", e)
            if "disconnected" in str(e).lower():
                # The disconnect screen showed up mid-cycle (e.g. we were kicked straight back
                # out after a reconnect): hand it to the reconnect rules (5 min wait, kick
                # backoff ladder) instead of the generic 30-minute fallback.
                frame = getattr(self.device, "last_frame", None)
                if frame is not None:
                    at, reason = self.reconnector.handle(frame, now)
                    return Wake(at, reason)
            self._failure_shot("not-home")
            self._not_home_streak += 1
            retry = timedelta(minutes=min(
                self.config.scheduling.fallback_recheck_minutes,
                self.config.scheduling.not_home_retry_minutes * 2 ** (self._not_home_streak - 1)))
            return Wake(now + retry, f"could not return home, retry in {int(retry.total_seconds() // 60)} min")
        except Exception as e:  # noqa: BLE001
            self.log.exception("returning home failed: %s", e)
            self.state.last_error = f"ensure_home: {type(e).__name__}: {e}"
            self.state.last_error_at = now
            self._save()
            return Wake(now + fallback, "device error, fallback recheck")

    def _record(self, name: str) -> TaskRecord:
        """Task bookkeeping. Live runs persist it in state.json. Non-live (dry-run) runs keep
        it in memory only, so a dry run can never make a later live run think the task is
        not due; the loop still uses it to avoid repeating immediately."""
        if self.live:
            return self.state.task(name)
        if name not in self._dry_records:
            self._dry_records[name] = replace(self.state.task(name))
        return self._dry_records[name]

    def _is_due(self, task, now: datetime) -> bool:
        due = task.next_due(self.state, now)
        if due is None:
            last = self._record(task.name).last_run
            return last is None or now - last >= timedelta(minutes=self.config.scheduling.fallback_recheck_minutes)
        return due <= now

    def _run_task(self, task, ctx: Context) -> None:
        rec = self._record(task.name)
        now = self.now()
        try:
            if not self._is_due(task, now):
                return
            self.log.info("running task %s%s", task.name, "" if self.live else " (dry-run)")
            self.beat(f"running task {task.name}", force=True)
            if self.live:
                self.state.running = {"task": task.name, "since": now.isoformat()}
                self._save()  # so the status page can say what is running right now
            result = task.run(ctx)
            if not isinstance(result, TaskResult):
                raise TypeError(f"task {task.name} returned {result!r}, not TaskResult")
            rec.last_run, rec.last_result = self.now(), result.status
            rec.last_note = (result.notes or "")[:300]
            self._result_due[task.name] = result.next_due if result.status in ("ok", "skipped") else None
            if result.status in ("failed", "aborted"):
                rec.consecutive_failures += 1
            elif result.status == "ok":
                rec.consecutive_failures = 0
            self.log.info("task %s: %s %s", task.name, result.status, result.notes)
        except Exception as e:  # noqa: BLE001 - isolate each task
            rec.last_run, rec.last_result = self.now(), "failed"
            rec.last_note = f"{type(e).__name__}: {e}"[:300]
            rec.consecutive_failures += 1
            self.state.last_error = f"{task.name}: {type(e).__name__}: {e}"
            self.state.last_error_at = rec.last_run
            self._result_due[task.name] = None
            self.log.exception("task %s raised: %s", task.name, e)
            self._failure_shot(f"{task.name}-error")
        finally:
            self._phase = "cycle"
            self.state.running = None
            self._save()

    def _next_wake(self) -> Wake:
        now = self.now()
        cands: list[tuple[str, datetime | None]] = []
        for t in self.tasks:
            rec = self._record(t.name)
            if rec.last_result in ("failed", "aborted", "dry_run_stopped") and rec.last_run:
                # don't hammer a task that just failed / can't progress in dry-run
                due = rec.last_run + timedelta(minutes=self.config.scheduling.fallback_recheck_minutes)
            else:
                due = self._result_due.get(t.name) or t.next_due(self.state, now)
                if due is None and rec.last_run:
                    due = rec.last_run + timedelta(minutes=self.config.scheduling.fallback_recheck_minutes)
            cands.append((t.name, due))
        at = self.recovery.wake_at(now)
        if at is not None:
            cands.append(("recovery", at))
        return compute_wake(now, cands, self.config, self.rng)

    # ------------------------------------------------------------ observe-only
    def _observe(self, frame, screen, now: datetime) -> None:
        name = getattr(screen, "name", str(screen))
        self.log.info("observe: screen=%s", name)
        st = self.state
        if name == "HOME_PANEL_OPEN":
            rows = self.screens.parse_building_queue(frame) or []
            for i, row in enumerate(rows):
                idx = str(getattr(row, "index", i))
                row_state = getattr(row, "state", "unknown")
                if row_state == "busy":
                    remaining = getattr(row, "remaining", None)
                    if remaining is None:
                        self.log.info("observe: queue %s busy, timer not read", idx)
                        continue
                    st.queue_end[idx] = now + remaining
                    self.log.info("observe: queue %s busy, ends %s", idx, st.queue_end[idx].strftime("%H:%M:%S"))
                elif row_state == "idle":
                    st.queue_end.pop(idx, None)
                    self.log.info("observe: queue %s idle", idx)
                    idle_window = getattr(row, "idle_window", None)
                    if idle_window is not None:
                        st.queue_idle_expiry = now + idle_window
                        self.log.info("observe: queue %s locks again at %s", idx,
                                      st.queue_idle_expiry.strftime("%H:%M:%S"))
                else:
                    self.log.info("observe: queue %s state unknown (%s); leaving as is", idx,
                                  getattr(row, "label", ""))
            self._observe_troops(frame, now)
            self._observe_tech(frame, now)
        elif name == "AUTO_JOIN":
            res = self.screens.parse_auto_join(frame)
            remaining = getattr(res, "remaining", None)
            res_state = getattr(res, "state", "unknown")
            if res_state == "locked":
                st.auto_join_expiry = None
                self.log.info("observe: auto-join is off (Locked)")
            elif res_state == "running" and remaining is not None:
                st.auto_join_expiry = now + remaining
                self.log.info("observe: auto-join expires %s", st.auto_join_expiry.strftime("%H:%M:%S"))
            else:
                self.log.warning("observe: could not read the auto-join countdown")
        self._save()

    def _observe_troops(self, frame, now: datetime) -> None:
        parse = getattr(self.screens, "parse_troop_rows", None)  # absent until screens has it
        if parse is None:
            return
        st = self.state
        for row in parse(frame) or []:
            troop = getattr(row, "troop", "unknown")
            if troop not in ("infantry", "cavalry", "archer"):
                continue
            row_state = getattr(row, "state", "unknown")
            remaining = getattr(row, "remaining", None)
            if row_state == "busy" and remaining is not None:
                st.training_end[troop] = now + remaining
                self.log.info("observe: %s training ends %s", troop,
                              st.training_end[troop].strftime("%H:%M:%S"))
            elif row_state == "busy":
                self.log.info("observe: %s training, timer not read", troop)
            elif row_state in ("idle", "completed"):
                st.training_end.pop(troop, None)
                self.log.info("observe: %s training %s", troop, row_state)

    def _observe_tech(self, frame, now: datetime) -> None:
        parse = getattr(self.screens, "parse_tech_row", None)
        if parse is None:
            return
        row = parse(frame)
        if row is None:
            return
        st = self.state
        row_state = getattr(row, "state", "unknown")
        remaining = getattr(row, "remaining", None)
        if row_state == "busy" and remaining is not None:
            st.research_end = now + remaining
            self.log.info("observe: tech research ends %s", st.research_end.strftime("%H:%M:%S"))
        elif row_state == "busy":
            self.log.info("observe: tech research busy, timer not read")
        elif row_state in ("idle", "completed"):
            st.research_end = None
            self.log.info("observe: tech research %s", row_state)

    # ------------------------------------------------------------ main loop
    def _sleep_until(self, wake: Wake) -> bool:
        """Sleep in small chunks. False if the STOP file appeared."""
        self.log.info("next wake at %s because %s", wake.at.strftime("%H:%M:%S"), wake.reason)
        self.beat(f"sleeping until {wake.at.strftime('%H:%M:%S')}", force=True)
        while True:
            self.beat()
            if self.stop_requested():
                return False
            remaining = (wake.at - self.now()).total_seconds()
            if remaining <= 0:
                return True
            self.sleep(min(CHUNK_SECONDS, remaining))

    def run(self, once: bool = False) -> int:
        mode = "OBSERVE-ONLY (no taps at all)" if self.observe_only else ("LIVE" if self.live else "DRY-RUN (no taps)")
        if self.live:
            banner = "!" * 60
            for line in (banner, "!!  LIVE MODE: THE BOT WILL TAP THE REAL GAME  !!", banner):
                print(line)
                self.log.warning(line)
        self.log.info("starting in %s mode, stop file: %s", mode, self.config.stop_file)
        self.beat("starting", force=True)
        code = self.preflight()
        if code:
            return EXIT_OK if self.stop_requested() else code
        try:
            while True:
                wake = self._locked_cycle()
                if wake is None:
                    if self.lock_outcome == locking.TIMEOUT:
                        return EXIT_LOCK_TIMEOUT
                    self.log.info("STOP file present: exiting")
                    return EXIT_OK
                if once:
                    self.log.info("--once: done")
                    return EXIT_OK
                if not self._sleep_until(wake):
                    self.log.info("STOP file present: exiting")
                    return EXIT_OK
        except KeyboardInterrupt:
            self.log.info("interrupted: exiting")
            self._save()
            return EXIT_INTERRUPTED


# ---------------------------------------------------------------- real runtime
def setup_logging(config: Config, verbose: bool = False) -> None:
    from logging.handlers import RotatingFileHandler

    config.logs_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for h in list(root.handlers):
        root.removeHandler(h)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    fileh = RotatingFileHandler(config.logs_dir / "ksbot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fileh.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(fileh)


def build_emulator_control(config: Config, log: logging.Logger):
    """The real BlueStacks control for the bot's own instance; its ADB port is adb.serial's."""
    from ksbot.emulator import EmulatorControl, EmulatorSettings
    from ksbot.localsettings import recovery_window_title

    rec = config.recovery
    return EmulatorControl(EmulatorSettings(
        player_path=rec.player_path, instance=rec.instance,
        window_title=rec.window_title or recovery_window_title() or "",
        adb_port=int(config.adb.serial.rsplit(":", 1)[1]), package=config.game.package,
        conf_path=rec.conf_path), log=log)


def build_runner(config: Config, *, live: bool, observe_only: bool) -> Runner:
    """Wire the real device, gate and tasks. Imports U1/U2 modules lazily."""
    from ksbot import screens
    from ksbot.device import AdbDevice, TapGate
    from ksbot.lock import InstanceLock
    from ksbot.safety import Budget
    from ksbot.tasks import build_tasks

    log = logging.getLogger("ksbot.runner")
    device = AdbDevice(config.adb.path, config.adb.serial)
    budget = Budget(config.safety.max_taps_per_cycle, config.safety.max_taps_per_hour)
    gate = None
    tasks: list = []
    if not observe_only:
        from ksbot.vision import gem_icon_in_region, gem_icon_inside_box

        gate = TapGate(
            device, live=live, stop_file=config.stop_file, budget=budget,
            gem_check=gem_icon_in_region, shots_dir=config.shots_dir, rng=random.Random(), logger=log,
            tight_gem_check=gem_icon_inside_box,
        )
        tasks = build_tasks(config)
    state = State.load(config.state_path)
    lock = None if observe_only else InstanceLock(config.lock_path, "live" if live else "dry-run",
                                             legacy=config.legacy_lock_path)
    from ksbot.policy.gate import load_gate

    return Runner(config, device, gate, tasks, state, screens=screens, budget=budget,
                  live=live, observe_only=observe_only, log=log, lock=lock,
                  policy=None if observe_only else load_gate(config),
                  emulator_factory=None if observe_only else lambda: build_emulator_control(config, log))
