"""Shared base of the four reward collectors (goal 3, Stage 2).

A collector is a Task that goes to one reward surface, positively recognises the screen with the
Stage 1 parsers, taps only its OWN claim targets, re-reads to verify, and leaves via ensure_home.
Anything unrecognised or ambiguous (a screen that is not read, a missing private template, a
"choose one" selector, a claim the gate refuses) means no claim tap, a raw screenshot, and a result
of "skipped" (never red on the status page). A cap reached or nothing to claim is not a failure.

Safety layers on top of TapGate: every tap goes through `CollectorGate`, which lets through only the
collector's own nav names, the names ensure_home needs and the collector's own claim button names,
and refuses holds, swipes and pans. Claim taps are counted per UTC day (the game's daily reset is
00:00 UTC) and stop at `max_claims_per_day`.

The claim names are in the production allowlists (safety.BUTTON_ALLOWLIST / NAV_TARGETS, approved by
the User 2026-12-09); a claim TapGate still refuses is reported as skipped with the gate's reason.
"""
from __future__ import annotations

import dataclasses
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2

from ksbot import checklist, navigation, screens
from ksbot.device import TapOutcome
from ksbot.model import Frame, Target
from ksbot.navigation import DryRunStop, GaveUp, NavigationError
from ksbot.rewards import parsers as P
from ksbot.rewards import private
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.tasks.base import Context, TaskResult
from ksbot.tasks.reward_survey import LEAVE_NAV
from ksbot.vision import ocr

log = logging.getLogger("ksbot.rewards")
SETTLE_TRIES = 5
MIDNIGHT_MARGIN = timedelta(minutes=5)
# A "choose one" reward selector is a decision for the User, never the bot's.
_CHOOSE = re.compile(r"^(choose|select|pick)|chooseone|selectone|pickone|chooseareward", re.IGNORECASE)


class Skip(Exception):
    """Stop this run without a claim and without a failure."""


class CapReached(Skip):
    pass


class NotAllowlisted(Skip):
    pass


class CollectorGate:
    """Wraps the TapGate: this collector's nav names, LEAVE_NAV and its own claim button names."""

    def __init__(self, gate, nav: frozenset, buttons: frozenset, leave: frozenset = LEAVE_NAV) -> None:
        self._gate, self._nav, self._buttons = gate, nav | leave, buttons

    def _refused(self, what: str) -> TapOutcome:
        log.warning("collector whitelist refused %s", what)
        return TapOutcome(False, False, f"collector whitelist: {what}", None)

    def tap(self, target: Target, *, reason: str) -> TapOutcome:
        ok = ((target.kind == "nav" and target.name in self._nav)
              or (target.kind == "button" and target.name in self._buttons))
        return self._gate.tap(target, reason=reason) if ok else self._refused(
            f"{target.kind}:{target.name}")

    def back(self, *, reason: str) -> TapOutcome:
        return self._gate.back(reason=reason)

    def hold(self, target: Target, seconds: float, *, reason: str) -> TapOutcome:
        return self._refused("hold")

    def swipe(self, *, reason: str, up: bool = False, distance: int | None = None) -> TapOutcome:
        return self._refused("swipe")

    def pan(self, dx: int, dy: int, *, reason: str) -> TapOutcome:
        return self._refused("pan")


def next_midnight_utc(now: datetime) -> datetime:
    u = now.astimezone(timezone.utc)
    return (u + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) + MIDNIGHT_MARGIN


class Run:
    """One collector run: the wrapped context, the claim budget and the notes."""

    def __init__(self, task: "Collector", ctx: Context, stamp: str) -> None:
        self.task, self.ctx, self.stamp = task, ctx, stamp
        self.day = ctx.now().astimezone(timezone.utc).date()
        self.key = f"{task.name}_claims"
        self.remaining = max(0, task.cfg.max_claims_per_day - ctx.state.counter(self.key, self.day))
        self.claimed = 0
        self.notes: list[str] = []
        self.last_after: Frame | None = None  # last frame after_claim looked at (evidence when it fails)

    # ---- evidence
    def shot(self, what: str, frame: Frame | None = None) -> None:
        """Save the raw native frame (default: the last one taken) and log its OCR tokens."""
        frame = frame or getattr(self.ctx.device, "last_frame", None)
        if frame is None:
            return
        d = Path(self.ctx.config.shots_dir)
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"collector-{self.task.name}-{self.stamp}-{what}.png"
        n = 1
        while path.exists():
            n += 1
            path = d / f"collector-{self.task.name}-{self.stamp}-{what}-{n}.png"
        cv2.imwrite(str(path), frame.image)
        self.ctx.log.info("collector shot %s: tokens=%s", path.name, [t.text for t in ocr(frame.image)])

    def note(self, text: str) -> None:
        self.notes.append(text)
        self.ctx.log.info("%s: %s", self.task.name, text)

    def observe(self, goal: str, **fields) -> None:
        """Record what this run saw into the daily checklist (read-only; live runs only; never raises)."""
        if self.ctx.live:
            checklist.observe(self.ctx.state, goal, self.ctx.now(), **fields)

    def skip(self, what: str, note: str, frame: Frame | None = None) -> None:
        """Save a shot and end the run as skipped (an unrecognised or ambiguous screen)."""
        self.shot(what, frame)
        raise Skip(note)

    def choose_one(self, frame: Frame) -> None:
        if any(_CHOOSE.search(t.text) or _CHOOSE.search(t.compact) for t in ocr(frame.image)):
            self.ctx.log.warning("ALERT %s: a choose-one reward selector is showing; not tapping "
                                 "anything (the User decides)", self.task.name)
            self.skip("choose-one", "choose-one reward selector: left alone", frame)

    # ---- the one claim path
    def claim(self, target: Target, reason: str) -> None:
        if self.remaining <= 0:
            raise CapReached(f"claim cap of {self.task.cfg.max_claims_per_day} per UTC day reached")
        outcome = self.ctx.gate.tap(target, reason=reason)
        if outcome.refused:
            if "not allowlisted" in outcome.refused or "unknown" in outcome.refused:
                self.ctx.log.warning("%s: claim %r is not allowlisted: %s",
                                     self.task.name, target.name, outcome.refused)
                raise NotAllowlisted(f"claim {target.name!r} not allowlisted")
            raise Skip(f"claim {target.name!r} refused: {outcome.refused}")
        if outcome.simulated:
            raise DryRunStop(f"dry-run: would tap {target.name} ({reason}) next; stopping flow here")
        self.ctx.state.bump(self.key, self.day)
        self.remaining -= 1
        self.claimed += 1
        self.ctx.sleep(self.ctx.rng.uniform(*navigation.HUMAN_PAUSE))

    # ---- looking
    def settle(self, ok) -> Frame | None:
        """Frames (a pause between them) until `ok(frame)`; None if it never is."""
        for i in range(SETTLE_TRIES):
            frame = self.ctx.device.screenshot()
            if ok(frame):
                return frame
            if i < SETTLE_TRIES - 1:
                self.ctx.sleep(self.ctx.rng.uniform(*navigation.POLL_SECONDS))
        return None

    def after_claim(self, ok) -> Frame | None:
        """Re-read after a claim: a Rewards popup is dismissed with BACK (never a tap), then the
        first frame satisfying `ok` is returned (None if none does)."""
        self.last_after = None
        for i in range(SETTLE_TRIES + 2):
            frame = self.ctx.device.screenshot()
            self.last_after = frame
            if screens.identify(frame) == Screen.REWARD_POPUP:
                navigation.back(self.ctx, "dismiss the rewards popup")
                continue
            if ok(frame):
                return frame
            self.ctx.sleep(self.ctx.rng.uniform(*navigation.POLL_SECONDS))
        return None

    def open_daily(self) -> tuple[Frame, "P.PanelDaily"]:
        """Home -> side panel -> Daily tab, positively recognised, else Skip with a shot."""
        ctx = self.ctx
        frame = navigation.ensure_home(ctx)
        navigation.tap(ctx, screens.find_panel_open_tab(frame), "open side panel")
        frame, _ = navigation.wait_for(ctx, {Screen.HOME_PANEL_OPEN})
        tab = P.find_panel_daily_tab(frame)
        if tab is None:
            self.skip("panel-no-daily-tab", "Daily tab not found on the side panel", frame)
        navigation.tap(ctx, tab, "show the Daily tab")
        frame = self.settle(lambda f: P.parse_panel_daily(f) is not None)
        if frame is None:
            self.skip("panel-daily-unrecognised", "Daily tab not recognised after the tap")
        return frame, P.parse_panel_daily(frame)

    def open_intel(self) -> Frame:
        """Home -> World button (bottom right) -> world map -> grey compass -> Intel Mission, else Skip.
        The Watchtower bubble in the city is only a free fallback when the World button is not read.
        The way back is ensure_home (BACK arrow out of Intel, then the map's Town button)."""
        ctx = self.ctx
        frame = navigation.ensure_home(ctx)
        world = screens.find_world_button(frame)
        if world is None:
            bubble = P.find_intel_compass(frame)  # the city bubble template, when one is cut
            if bubble is None:
                self.skip("intel-no-world-button", "World button not read on the city", frame)
            navigation.tap(ctx, bubble, "open Intel Mission (Watchtower bubble)")
        else:
            navigation.tap(ctx, world, "open the world map")
            frame = self.settle(lambda f: screens.identify(f) == Screen.WORLD_MAP)
            if frame is None:
                self.skip("intel-world-unrecognised", "world map not recognised after the World tap")
            compass = P.find_intel_compass(frame)
            if compass is None:
                self.skip("intel-no-compass", "no Intel compass found on the world map", frame)
            navigation.tap(ctx, compass, "open Intel Mission")
        frame = self.settle(lambda f: screens.identify(f) == Screen.INTEL_MISSION)
        if frame is None:
            self.skip("intel-unrecognised", "Intel Mission not recognised after the compass tap")
        return frame

    def verify_failed(self, what: str) -> None:
        """Evidence for a claim whose result could not be verified: the last frame after_claim saw."""
        self.shot(f"{what}-not-verified", self.last_after)


class Collector:
    """Task base. Subclasses set `name` (the tasks.<name> config key), `NAV` and `BUTTONS` (their own
    nav and claim-button names) and implement `collect(run)`."""

    name = ""
    NAV: frozenset = frozenset()
    BUTTONS: frozenset = frozenset()
    LEAVE: frozenset = LEAVE_NAV  # nav names ensure_home may tap on the way home (a task may narrow it)
    # Private templates (ksbot/rewards/private.py) without which the collector can do nothing: a missing
    # one is a quiet, game-independent wait checked before anything touches the device.
    REQUIRED_TEMPLATES: tuple[str, ...] = ()

    def __init__(self, config) -> None:
        self.config = config

    @property
    def cfg(self):
        return getattr(self.config.tasks, self.name)

    def next_due(self, state: State, now: datetime) -> datetime | None:
        return state.reward_due.get(self.name) or now

    def collect(self, run: Run) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def _home(ctx: Context) -> None:
        try:
            navigation.ensure_home(ctx)
        except DryRunStop:
            raise
        except NavigationError as e:
            log.warning("reward collector: could not get back home: %s", e)

    def run(self, ctx: Context) -> TaskResult:
        missing = [n for n in self.REQUIRED_TEMPLATES if private.template(n) is None]
        if missing:
            due = ctx.now() + timedelta(hours=self.cfg.interval_hours)
            if ctx.live:
                ctx.state.reward_due[self.name] = due
            notes = f"waiting: private template {', '.join(missing)} not cut"
            ctx.log.info("%s: %s", self.name, notes)
            return TaskResult("skipped", due, notes)
        gate = CollectorGate(ctx.gate, self.NAV, self.BUTTONS, self.LEAVE) if ctx.gate is not None else None
        sctx = dataclasses.replace(ctx, gate=gate)
        run = Run(self, sctx, ctx.now().strftime("%Y%m%d-%H%M%S"))
        now = ctx.now()
        status, due = "ok", min(now + timedelta(hours=self.cfg.interval_hours), next_midnight_utc(now))
        gave_up = False
        try:
            try:
                navigation.ensure_home(sctx)
                self.collect(run)
                if not run.claimed and not run.notes:
                    run.note("nothing to claim")
            except CapReached as e:
                status, due = "skipped", next_midnight_utc(now)
                run.note(str(e))
            except Skip as e:
                status, due = "skipped", now + timedelta(hours=self.cfg.interval_hours)
                ctx.log.warning("%s skipped: %s", self.name, e)
                run.notes.append(str(e))
            except GaveUp as e:
                gave_up, status, due = True, "skipped", now + timedelta(hours=1)
                run.notes.append(f"gave up ({e})")
            except DryRunStop:
                raise
            except Exception as e:  # noqa: BLE001 - a collector never turns the status page red
                status, due = "skipped", now + timedelta(hours=self.cfg.interval_hours)
                ctx.log.warning("%s: %s: %s", self.name, type(e).__name__, e, exc_info=True)
                run.notes.append(f"{type(e).__name__}: {e}")
                run.shot("error")
            finally:
                if not gave_up:
                    self._home(sctx)
        except DryRunStop as e:
            ctx.log.info("%s dry-run: %s", self.name, e)
            return TaskResult("dry_run_stopped", None, f"{'; '.join(run.notes)}; {e}"[:300])
        if ctx.live:
            ctx.state.reward_due[self.name] = due
        notes = "; ".join(run.notes) or f"claimed {run.claimed}"
        if run.claimed:
            notes = f"claimed {run.claimed}; {notes}"
        ctx.log.info("%s: %s %s", self.name, status, notes)
        return TaskResult(status, due, notes[:300])
