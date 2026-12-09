"""Automated recovery of a slow or hung emulator, and a quiet daily preventive restart.

Triggers (sustained trouble only, measured by the device's health record): most of the last
screencaps slow, several adb timeouts in a short window, or several adb failures in a row.

Ladder, gentlest first, with `cooldown_minutes` between actions and back to step 1 after
`healthy_minutes` without a trigger:
  1. reconnect ADB (this device only);
  2. force-stop the game and start it again;
  3. restart the bot's own BlueStacks instance (ksbot.emulator) and wait for the game.

A BlueStacks that is cleanly identified as not running is started at the next cycle or bot start. That
closes nothing, so the cooldown, the restart limits and their flags do not apply; it has its own daily
cap (`max_emulator_launches_per_day`). It logs the account in, so it is held back like a restart.

A terminated player can lose its port and window minutes before it exits, so its PID is saved before it
is terminated, and nothing is started or restarted while that PID is still an HD-Player (at most
CLOSING_LIMIT, in case Windows has given the PID to another instance).

Never acts while the STOP or PAUSED file exists or in observe-only; dry-run only logs "would".
Every attempt is counted and saved BEFORE it is made, so a crash cannot repeat it. At a daily limit,
or when the emulator cannot be restarted, a red flag is raised (one ALERT line, red on the status
page) until the next local day. Steps 2 and 3 log the account in again, so they are held back while
the account is in use elsewhere (disconnect screen) or NO_RECONNECT exists.

No taps happen here except through navigation.ensure_home (TapGate).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Any, Callable

from ksbot import control, navigation
from ksbot.emulator import EmulatorStarting, EmulatorStopped
from ksbot.reconnect import await_city
from ksbot.recovery_state import (COUNTERS, EMULATOR, GAME, LAUNCH_COUNTER, PREVENTIVE_COUNTER, RECONNECT,
                                  next_preventive, parse_time)
from ksbot.screens import Screen

ACTIONS = {RECONNECT: "reconnecting ADB", GAME: "restarting the game", EMULATOR: "restarting BlueStacks"}
POLL_SECONDS = 5.0
STOP_SETTLE_SECONDS = 3.0
BACK_AFTER_SECONDS = 90.0  # a cold start takes longer than a reconnect before Back is worth trying
MAX_EVENTS = 20
CLOSING_LIMIT = timedelta(minutes=15)
CLOSING_RECHECK = timedelta(minutes=1)
SUMMARY_LATENCIES = 10


class _Halted(Exception):
    """STOP or PAUSED appeared while an action was under way."""


class _EmulatorFailed(Exception):
    """BlueStacks could not be restarted."""


class Recovery:
    def __init__(self, runner, emulator_factory: Callable[[], Any] | None = None) -> None:
        self.r = runner
        self._factory = emulator_factory
        self._emulator: Any = None
        self._dry_last: datetime | None = None  # dry-run never persists its "would" timing
        self._dry_day: str | None = None
        self._dry_launch_day: str | None = None
        self.unsafe: str | None = None  # a preflight check that failed after a restart

    # ------------------------------------------------------------ helpers
    @property
    def cfg(self):
        return self.r.config.recovery

    @property
    def health(self):
        return getattr(self.r.device, "health", None)

    @property
    def data(self) -> dict:
        return self.r.state.recovery

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled and not self.r.observe_only

    def halted(self) -> str | None:
        if self.r.config.stop_file.exists():
            return "STOP file present"
        if control.is_paused(self.r.config.root):
            return "PAUSED file present"
        return None

    def _check_halt(self) -> None:
        why = self.halted()
        if why:
            raise _Halted(why)

    def _control(self):
        if self._emulator is None and self._factory is not None:
            self._emulator = self._factory()
        return self._emulator

    def _flag(self, scope: str, now: datetime) -> bool:
        f = (self.data.get("flags") or {}).get(scope)
        return isinstance(f, dict) and f.get("day") == now.date().isoformat()

    def _raise_flag(self, scope: str, reason: str, now: datetime) -> None:
        if self._flag(scope, now):
            return
        self.data.setdefault("flags", {})[scope] = {
            "reason": reason, "day": now.date().isoformat(), "at": now.isoformat()}
        stops = {"emulator": "BlueStacks restarts", "launch": "BlueStacks starts"}
        self.r.log.warning("ALERT: emulator recovery needs you: %s (no more %s until tomorrow)", reason,
                           stops.get(scope, "recovery actions"))
        self.r._save()

    def _event(self, now: datetime, level: int, trigger: str, action: str) -> dict:
        event = {"at": now.isoformat(), "level": level, "trigger": trigger, "action": action,
                 "outcome": "started", "detail": ""}
        self.data["events"] = ([*self.data.get("events", []), event])[-MAX_EVENTS:]
        return event

    # ------------------------------------------------------------ measuring
    def trigger(self, now: datetime) -> str | None:
        """Why the device needs help now, or None. Only measurements since the last action count
        (the record is cleared after each one)."""
        h, cfg = self.health, self.cfg
        if h is None:
            return None
        if h.consecutive_errors >= cfg.errors_to_trigger:
            return f"{h.consecutive_errors} adb commands failed in a row (device offline?)"
        since = now - timedelta(minutes=cfg.timeout_window_minutes)
        timeouts = sum(1 for t in h.timeouts if t >= since)
        if timeouts >= cfg.timeouts_to_trigger:
            return f"{timeouts} adb timeouts in the last {cfg.timeout_window_minutes} min"
        recent = now - timedelta(minutes=cfg.healthy_minutes)
        secs = [s.seconds for s in h.samples if s.when >= recent][-cfg.sample_window:]
        slow = sum(1 for s in secs if s > cfg.slow_screencap_seconds)
        if slow >= cfg.slow_samples:
            return (f"screencap median {median(secs):.1f} s over the last {len(secs)} "
                    f"({slow} over the {cfg.slow_screencap_seconds:g} s limit)")
        return None

    def publish(self) -> None:
        """Put a small latency summary into state.json for the status page (once per cycle)."""
        try:
            h = self.health
            if h is None:
                return
            now = self.r.now()
            old = self.r.state.device_health
            hour_ago = now - timedelta(hours=1)
            stamps = {*old.get("timeouts", []), *(t.isoformat() for t in h.timeouts)}
            timeouts = sorted(s for s in stamps if (parse_time(s) or hour_ago) > hour_ago)[-50:]
            secs = [round(s.seconds, 2) for s in h.samples][-SUMMARY_LATENCIES:]
            at = h.samples[-1].when.isoformat() if h.samples else old.get("at")
            summary = {"at": at, "latencies": secs or old.get("latencies", []), "timeouts": timeouts}
            if summary != old and (old or secs or timeouts):
                self.r.state.device_health = summary
                self.r._save()
        except Exception:  # noqa: BLE001 - reporting must never break a cycle
            self.r.log.warning("could not record the device latency summary", exc_info=True)

    def _clear_health(self) -> None:
        self.publish()  # keep the timeouts that led here visible on the page
        if self.health is not None:
            self.health.clear()

    # ------------------------------------------------------------ deciding
    def _account_in_use(self, now: datetime, *, look: bool) -> str | None:
        """Why restarting the game (which logs the account in) would be unwelcome, or None."""
        r, st = self.r, self.r.state
        if r.config.no_reconnect_file.exists():
            return f"{r.config.no_reconnect_file.name} exists"
        seen = st.disconnected_until or st.disconnect_first_seen
        if st.disconnect_first_seen is not None and seen >= now - timedelta(hours=1):
            return "the account is logged in on another device"
        if look:
            try:
                screen = r.screens.identify(r.device.screenshot())
            except Exception:  # noqa: BLE001 - an unreadable screen is what we are here to fix
                return None
            if getattr(screen, "name", "") == Screen.DISCONNECTED.name:
                return "the disconnect screen is showing"
        return None

    def _ladder_expired(self, now: datetime) -> bool:
        last = parse_time(self.data.get("last_trouble_at"))
        return last is None or now - last >= timedelta(minutes=self.cfg.healthy_minutes)

    def _next_level(self, now: datetime) -> int:
        level = 0 if self._ladder_expired(now) else int(self.data.get("level", 0))
        return min(level + 1, EMULATOR)

    def _cooldown_end(self) -> datetime | None:
        times = [t for t in (parse_time(self.data.get("last_action_at")), self._dry_last) if t]
        return max(times) + timedelta(minutes=self.cfg.cooldown_minutes) if times else None

    def _limit(self, level: int, now: datetime) -> str | None:
        cap = {GAME: self.cfg.max_game_restarts_per_day,
               EMULATOR: self.cfg.max_emulator_restarts_per_day}.get(level)
        if cap is None or self.r.state.counter(COUNTERS[level], now.date()) < cap:
            return None
        what = "game" if level == GAME else "BlueStacks"
        return f"daily limit of {cap} {what} restart(s) reached and the trouble is back"

    def run(self, now: datetime) -> bool:
        """Called at the start of a cycle, before any task. True if something was done."""
        if not self.enabled or self.halted():
            return False
        state, detail = self._instance_state()
        if state == "closing":  # a restart now would launch on top of the exiting player
            self.r.log.info("waiting: %s", detail)
            return False
        if state == "stopped" and self._start_closed("BlueStacks is not running", now):
            return True
        return self._preventive(now) or self._on_trouble(now)

    # ------------------------------------------------------------ BlueStacks not running
    def _terminating(self, pid: int) -> None:
        self.data["closing"] = {"pid": pid, "at": self.r.now().isoformat()}
        self.r._save()

    def _still_closing(self) -> str | None:
        """Why the player we terminated is not gone yet, or None. Forgets the record once it is."""
        record = self.data.get("closing")
        if not record:
            return None
        pid, since = record.get("pid"), parse_time(record.get("at"))
        try:
            alive = self._control().is_player(pid)
        except Exception:  # noqa: BLE001 - cannot tell: assume it is still there (bounded below)
            alive = True
        if alive and since is not None and self.r.now() - since < CLOSING_LIMIT:
            return f"BlueStacks (pid {pid}) is still exiting"
        if alive:
            self.r.log.warning("pid %s is still an HD-Player long after it was terminated; no longer "
                               "waiting for it", pid)
        del self.data["closing"]
        self.r._save()
        return None

    def _instance_state(self) -> tuple[str, str]:
        """(running | stopped | starting | closing | unknown | none, why). Acts on nothing."""
        if self._factory is None:
            return "none", ""
        closing = self._still_closing()
        state, detail = self._identified()
        # "running" stays: both its port and window show, e.g. because terminating it was refused
        return ("closing", closing) if closing and state != "running" else (state, detail)

    def _identified(self) -> tuple[str, str]:
        try:
            running = self._control().identify() is not None
        except EmulatorStarting as e:
            return "starting", e.reason
        except Exception as e:  # noqa: BLE001 - ambiguous: never act on a guess
            return "unknown", str(getattr(e, "reason", e))
        return ("running" if running else "stopped"), ""

    def _starts_left(self, now: datetime) -> bool:
        return self.r.state.counter(LAUNCH_COUNTER, now.date()) < self.cfg.max_emulator_launches_per_day

    def _start_closed(self, reason: str, now: datetime) -> bool:
        """Start the instance, which is identified as not running. True if a start was attempted."""
        if self.halted():
            return False
        why = self._account_in_use(now, look=False)
        if why:
            self.r.log.info("not starting BlueStacks: %s", why)
            return False
        if not self.r.live:
            if self._dry_launch_day != now.date().isoformat():
                self.r.log.warning("DRY-RUN: %s: would be starting it", reason)
                self._dry_launch_day = now.date().isoformat()
            return False
        if not self._starts_left(now):
            self._raise_flag("launch", "BlueStacks is not running and the daily limit of "
                             f"{self.cfg.max_emulator_launches_per_day} start(s) is reached", now)
            return False
        return self._act(EMULATOR, reason, now, launch=True)

    def _on_trouble(self, now: datetime) -> bool:
        reason = self.trigger(now)
        if reason is None:
            return False
        level = self._next_level(now)
        if self.r.live:
            if self._ladder_expired(now):
                self.data["level"] = 0  # forget the old ladder before noting the new trouble
            self.data["last_trouble_at"] = now.isoformat()
        end = self._cooldown_end()
        if (end is not None and now < end) or self._flag("all", now):
            return False
        if level == EMULATOR and (self._factory is None or self._flag("emulator", now)):
            return False
        limit = self._limit(level, now)
        if limit:
            if self.r.live:
                self._raise_flag("all", f"{limit} ({reason})", now)
            return False
        if level >= GAME:
            why = self._account_in_use(now, look=True)
            if why:
                self.r.log.info("not %s: %s", ACTIONS[level], why)
                return False
        if not self.r.live:
            self.r.log.warning("DRY-RUN: %s: would be %s (level %d)", reason, ACTIONS[level], level)
            self._dry_last = now
            return False
        return self._act(level, reason, now)

    # ------------------------------------------------------------ daily preventive restart
    def _preventive_due(self, now: datetime) -> tuple[datetime, str] | None:
        """The next daily restart, if this process could carry it out at all."""
        if self._factory is None or self._flag("emulator", now):
            return None
        done = self.data.get("preventive_day")
        if not self.r.live and self._dry_day:
            done = max(done or "", self._dry_day)
        return next_preventive(self.cfg, done, now)

    def _preventive(self, now: datetime) -> bool:
        due = self._preventive_due(now)
        if due is None or due[0] > now:
            return False
        end = self._cooldown_end()
        if end is not None and now < end:
            return False
        why = self._account_in_use(now, look=True)
        if why:
            self.r.log.info("daily restart held back: %s", why)
            return False
        if not self.r.live:
            self.r.log.info("DRY-RUN: would do the daily preventive restart of BlueStacks")
            self._dry_day = due[1]
            return False
        return self._act(EMULATOR, "daily preventive restart", now, preventive_day=due[1])

    def wake_at(self, now: datetime) -> datetime | None:
        """When the runner should wake for recovery's sake (None: no reason to)."""
        if not self.enabled or self.halted():
            return None
        wakes = []
        state = self._instance_state()[0]
        if state == "closing":
            return now + CLOSING_RECHECK
        if (state == "stopped" and self.r.live and self._starts_left(now)
                and not self._account_in_use(now, look=False)):
            wakes.append(now)
        end = self._cooldown_end()
        due = self._preventive_due(now)
        if due is not None:
            at = due[0]
            if at > now:
                wakes.append(at)
            elif not self._account_in_use(now, look=False):
                wakes.append(max(now, end or now))
        if self.trigger(now) is not None and not self._flag("all", now):
            level = self._next_level(now)
            blocked = (level == EMULATOR and (self._factory is None or self._flag("emulator", now))) \
                or (level >= GAME and self._account_in_use(now, look=False))
            if not blocked:
                wakes.append(max(now, end or now))
        return min(wakes) if wakes else None

    # ------------------------------------------------------------ acting
    def _act(self, level: int, reason: str, now: datetime, *, preventive_day: str | None = None,
             launch: bool = False) -> bool:
        if self.halted():
            return False
        r, quiet = self.r, preventive_day is not None
        action = "starting BlueStacks" if launch else "preventive restart" if quiet else ACTIONS[level]
        # counted and saved before acting: a crash or restart in the middle can never repeat it
        r.state.bump(LAUNCH_COUNTER if launch else PREVENTIVE_COUNTER if quiet else COUNTERS[level], now.date())
        if quiet:
            self.data["preventive_day"] = preventive_day
        elif not launch:
            self.data["level"] = level
        self.data["last_action_at"] = now.isoformat()
        event = self._event(now, level, reason, action)
        r._save()
        if quiet:
            r.log.info("daily preventive restart of BlueStacks")
        elif launch:
            r.log.warning("%s: starting it", reason)
        else:
            r.log.warning("%s: %s (level %d)", reason, ACTIONS[level], level)
        try:
            outcome, detail = self._do(level, quiet, launch)
        except _Halted as e:
            outcome, detail = "stopped", str(e)
        except _EmulatorFailed as e:
            outcome, detail = "failed", str(e)
            self._raise_flag("emulator", f"could not {'start' if launch else 'restart'} BlueStacks: {e}",
                             r.now())
        except Exception as e:  # noqa: BLE001 - adb refused or timed out: the ladder goes on
            outcome, detail = "failed", f"{type(e).__name__}: {e}"
        event["outcome"], event["detail"] = outcome, detail[:200]
        done = self.data["last_action_at"] = r.now().isoformat()  # cooldown runs from the end
        if quiet:
            if outcome == "ok":
                self.data["level"] = 0
        elif not launch:
            self.data["last_trouble_at"] = done
        self._clear_health()
        r._save()
        fine = ("ok", "disconnected", "stopped", *(("city not seen",) if quiet else ()))
        log = r.log.info if outcome in fine else r.log.warning
        log("recovery: %s: %s %s", action, outcome, detail)
        return True

    def _do(self, level: int, quiet: bool, launch: bool) -> tuple[str, str]:
        r, package = self.r, self.r.config.game.package
        self._check_halt()
        if level == RECONNECT:
            r.device.reconnect()
            return "ok", ""
        if level == GAME:
            r.device.force_stop_game(package)
            r.sleep(STOP_SETTLE_SECONDS)
            self._check_halt()
            r.device.start_game(package)
            return self._await_game(quiet)
        try:
            emulator = self._control()
            self._check_halt()
            # until the preflight checks pass again, the runner runs no task
            self.unsafe = "not checked since the restart"
            if launch:
                emulator.launch()
                what = "started BlueStacks"
            else:
                what = emulator.restart(stop=self.halted, on_terminate=self._terminating)
                self.data.pop("closing", None)  # it only returns once the old player has gone
        except _Halted:
            raise
        except EmulatorStopped as e:
            raise _Halted(e.reason) from e
        except EmulatorStarting as e:  # booting or closing: not worth the day-long flag
            return "failed", e.reason
        except Exception as e:  # noqa: BLE001 - EmulatorError, or anything else from that layer
            raise _EmulatorFailed(getattr(e, "reason", None) or f"{type(e).__name__}: {e}") from e
        r.log.info("%s", what)
        if not self._wait(self._booted, self.cfg.boot_timeout_seconds):
            return "failed", f"Android was not back within {self.cfg.boot_timeout_seconds} s"
        return self._await_game(quiet)

    def _booted(self) -> bool:
        self.r.device.reconnect()
        return self.r.device.boot_completed()

    def _in_game(self) -> bool:
        try:
            return self.r.device.foreground_package() == self.r.config.game.package
        except Exception:  # noqa: BLE001
            return False

    def _wait(self, check: Callable[[], bool], timeout_s: float) -> bool:
        """Poll `check` until true. Bounded by both the sleeps and the clock; STOP-aware."""
        start, elapsed = self.r.now(), 0.0
        while True:
            self._check_halt()
            try:
                if check():
                    return True
            except Exception:  # noqa: BLE001 - not there yet
                pass
            if elapsed >= timeout_s or (self.r.now() - start).total_seconds() >= timeout_s:
                return False
            self.r.sleep(POLL_SECONDS)
            elapsed += POLL_SECONDS

    def _await_game(self, quiet: bool) -> tuple[str, str]:
        """Game in front (started once by adb if needed), the preflight safety checks, the city."""
        r, cfg = self.r, self.cfg
        if not self._wait(self._in_game, cfg.game_start_timeout_seconds):
            self._check_halt()
            r.device.start_game(r.config.game.package)
            if not self._wait(self._in_game, cfg.game_start_timeout_seconds):
                return "failed", "the game did not come to the front"
        self.unsafe = r.device_problem()
        if self.unsafe:
            return "failed", self.unsafe
        result = await_city(
            r, r._context(), cfg.load_timeout_seconds, label="recovery",
            done="recovery: the game is back in the city",
            disconnected="disconnect screen after the restart; leaving it to the reconnect rules",
            back_after_s=BACK_AFTER_SECONDS, wall_limit_s=cfg.load_timeout_seconds, retry_reads=True,
            abort=lambda: self.halted() is not None, in_game=self._in_game,
            warn=r.log.info if quiet else r.log.warning)
        if result == "stopped":
            raise _Halted(self.halted() or "stopped")
        if result == "home":
            return "ok", ""
        if result == "disconnected":
            return "disconnected", "left to the reconnect rules"
        return "city not seen", "the next cycle will try to get home"

    # ------------------------------------------------------------ preflight
    def _reachable(self) -> bool:
        try:
            self.r.device.connect()
            self.r.device.screen_size()
            return True
        except Exception:  # noqa: BLE001
            return False

    def preflight(self, error: Exception) -> bool:
        """The bot is starting and cannot talk to the device. True: it is worth checking again."""
        if not self.enabled or self.halted() or not hasattr(self.r.device, "reconnect"):
            return False
        now = self.r.now()
        reason = f"cannot reach the device at start ({error})"[:200]
        if not self.r.live:
            self.r.log.warning("DRY-RUN: %s: would try to recover the emulator", reason)
            return False
        state, detail = self._instance_state()
        if state in ("starting", "closing"):  # booting at logon with the bot, or still exiting
            self.r.log.warning("%s: waiting, %s", reason, detail)
            try:
                if not self._wait(lambda: self._instance_state()[0] not in ("starting", "closing"),
                                  self.cfg.boot_timeout_seconds):
                    self.r.log.warning("BlueStacks is still starting or closing; looking again at the next "
                                       "start")
                    return False
                state, detail = self._instance_state()
                if state == "running" and self._wait(self._booted, self.cfg.boot_timeout_seconds):
                    return True
            except _Halted:
                return False
            now = self.r.now()
        if state == "stopped":
            return self._start_closed(f"{reason}; BlueStacks is not running", now) and self._reachable()
        end = self._cooldown_end()
        if (end is not None and now < end) or self._flag("all", now):
            self.r.log.warning("%s: not recovering (cooldown or daily limit)", reason)
            return False
        usable = self._factory is not None and not self._flag("emulator", now)
        if usable and state == "unknown":
            self._raise_flag("emulator", f"cannot identify BlueStacks: {detail}", now)
            usable = False
        self._act(RECONNECT, reason, now)
        if self._reachable():
            return True
        if not usable or self.halted():
            return False
        now = self.r.now()
        limit = self._limit(EMULATOR, now)
        if limit:
            self._raise_flag("all", f"{limit} ({reason})", now)
            return False
        why = self._account_in_use(now, look=False)
        if why:
            self.r.log.warning("%s: not restarting BlueStacks: %s", reason, why)
            return False
        self._act(EMULATOR, reason, now)
        return self._reachable()
