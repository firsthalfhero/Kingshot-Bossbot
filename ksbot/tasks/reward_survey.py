"""Look-first survey of the reward screens (goal 3, Stage 1): READ-ONLY.

On the real game it navigates to each reward screen with navigation-only taps, saves a raw native
screenshot of each (they become the regression fixtures for the Stage 2 collectors) and logs what
the parsers recognised. It never taps a claim, recruit or collect target: tapping the storehouse
bubble, "Claim All", a "Free" recruit button, a chest or a mission button is the claim itself.

Safety layers, in addition to TapGate:
- every tap in the run goes through `_SurveyGate`, which only lets listed NAV target names through
  (the survey's own plus those ensure_home needs to leave a screen) and refuses buttons, holds,
  swipes and pans outright;
- each leg is independent: it starts from ensure_home, a failure is logged and the next leg runs;
- an unrecognised screen means no further tap in that leg (the leg ends with ensure_home).

A failed or unrecognised leg is NOT a task failure: the result is "ok" or "skipped" (never red).
"""
from __future__ import annotations

import dataclasses
import logging
from datetime import datetime, timedelta
from pathlib import Path

import cv2

from ksbot import navigation, screens
from ksbot.device import TapOutcome
from ksbot.model import Frame, Target
from ksbot.navigation import DryRunStop, GaveUp, NavigationError
from ksbot.rewards import parsers as P
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.tasks.base import Context, TaskResult
from ksbot.vision import ocr

log = logging.getLogger("ksbot.reward_survey")

# Nav targets the survey itself taps (navigation to a screen, never a claim).
SURVEY_NAV = frozenset({
    "panel_open_tab", "panel_daily_tab", "panel_town_tab", "daily_recruit_arrow", "quest_scroll",
    "quest_tab_growth", "quest_tab_daily", "intel_compass",
})
# Nav targets ensure_home uses to leave whatever screen the survey ended up on.
LEAVE_NAV = frozenset({"panel_close_tab", "dialog_close_x", "back_arrow", "world_town_button"})
RECRUIT_LABELS = ("advanced", "epic")  # the free recruit rows on the Daily tab, in the order visited
SETTLE_TRIES = 5


class SurveyRefused(NavigationError):
    """The survey would have tapped something outside its whitelist (a bug: never happens)."""


class _SurveyGate:
    """Wraps the TapGate: nav targets from SURVEY_NAV / LEAVE_NAV and BACK only."""

    def __init__(self, gate) -> None:
        self._gate = gate
        self.tapped: list[str] = []

    def _refused(self, what: str) -> TapOutcome:
        log.warning("survey whitelist refused %s", what)
        return TapOutcome(False, False, f"survey whitelist: {what}", None)

    def tap(self, target: Target, *, reason: str) -> TapOutcome:
        if target.kind != "nav" or target.name not in SURVEY_NAV | LEAVE_NAV:
            return self._refused(f"{target.kind}:{target.name}")
        outcome = self._gate.tap(target, reason=reason)
        if not outcome.refused:
            self.tapped.append(target.name)
        return outcome

    def back(self, *, reason: str) -> TapOutcome:
        return self._gate.back(reason=reason)

    def hold(self, target: Target, seconds: float, *, reason: str) -> TapOutcome:
        return self._refused("hold")

    def swipe(self, *, reason: str, up: bool = False, distance: int | None = None) -> TapOutcome:
        return self._refused("swipe")

    def pan(self, dx: int, dy: int, *, reason: str) -> TapOutcome:
        return self._refused("pan")


class RewardSurveyTask:
    name = "reward_survey"

    def __init__(self, config) -> None:
        self.config = config

    @property
    def _cfg(self):
        return self.config.tasks.reward_survey

    # ------------------------------------------------------------ scheduling
    def next_due(self, state: State, now: datetime) -> datetime | None:
        if state.reward_survey_last is None:
            return now
        return state.reward_survey_last + timedelta(hours=self._cfg.interval_hours)

    # ------------------------------------------------------------ run
    def run(self, ctx: Context) -> TaskResult:
        gate = _SurveyGate(ctx.gate) if ctx.gate is not None else None
        sctx = dataclasses.replace(ctx, gate=gate)
        stamp = ctx.now().strftime("%Y%m%d-%H%M%S")
        legs = (("city", self._leg_city), ("panel", self._leg_panel),
                ("quests", self._leg_quests), ("intel", self._leg_intel))
        outcomes: list[str] = []
        gave_up = False
        try:
            for name, fn in legs:
                try:
                    navigation.ensure_home(sctx)
                    outcomes.append(f"{name}: {fn(sctx, stamp)}")
                except DryRunStop:
                    raise
                except GaveUp as e:  # disconnected / unknown screen: stop touching the game
                    log.warning("reward survey: stopping at leg %s: %s", name, e)
                    outcomes.append(f"{name}: gave up ({e})")
                    gave_up = True
                    break
                except Exception as e:  # noqa: BLE001 - a leg may fail; the next one still runs
                    log.warning("reward survey: leg %s failed: %s: %s", name, type(e).__name__, e)
                    outcomes.append(f"{name}: failed ({type(e).__name__}: {e})")
                finally:
                    if not gave_up:  # after a give-up nothing more is pressed
                        self._home(sctx)
        except DryRunStop as e:
            ctx.log.info("reward survey dry-run: %s", e)
            return TaskResult("dry_run_stopped", None, f"{'; '.join(outcomes)}; {e}"[:300])
        now = ctx.now()
        if ctx.live:  # a dry run must never make a later live run think the survey is done
            ctx.state.reward_survey_last = (
                now - timedelta(hours=self._cfg.interval_hours) + timedelta(hours=1)
                if gave_up else now)
        notes = "; ".join(outcomes)
        ctx.log.info("reward survey: %s (taps: %s)", notes, gate.tapped if gate else [])
        # the city leg only looks, so it always succeeds: it does not count as a recognised screen
        got = any(o.split(": ", 1)[1].startswith("ok") for o in outcomes if not o.startswith("city:"))
        return TaskResult("ok" if got else "skipped", self.next_due(ctx.state, now), notes[:300])

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _home(ctx: Context) -> None:
        try:
            navigation.ensure_home(ctx)
        except DryRunStop:
            raise
        except NavigationError as e:
            log.warning("reward survey: could not get back home: %s", e)

    @staticmethod
    def _shot(ctx: Context, frame: Frame, stamp: str, leg: str, what: str) -> Screen:
        """Save the raw native frame and log what was recognised on it."""
        screen = screens.identify(frame)
        d = Path(ctx.config.shots_dir)
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"survey-{stamp}-{leg}-{what}.png"
        n = 1
        while path.exists():
            n += 1
            path = d / f"survey-{stamp}-{leg}-{what}-{n}.png"
        cv2.imwrite(str(path), frame.image)
        tokens = [t.text for t in ocr(frame.image)]
        ctx.log.info("survey shot %s: screen=%s tokens=%s", path.name, screen.name, tokens)
        return screen

    @staticmethod
    def _settle(ctx: Context, ok) -> Frame | None:
        """Take frames (a pause between them) until `ok(frame)` is true; None if it never is."""
        for i in range(SETTLE_TRIES):
            frame = ctx.device.screenshot()
            if ok(frame):
                return frame
            if i < SETTLE_TRIES - 1:
                ctx.sleep(ctx.rng.uniform(*navigation.POLL_SECONDS))
        return None

    # ------------------------------------------------------------ legs
    def _leg_city(self, ctx: Context, stamp: str) -> str:
        frame = ctx.device.screenshot()
        self._shot(ctx, frame, stamp, "city", "home")
        bubbles = P.city_bubbles(frame)
        scroll = P.find_quest_scroll(frame)
        ctx.log.info("survey city: intel bubble=%s, storehouse bubble=%s (no detector yet; never "
                     "tapped), quest scroll=%s",
                     bubbles.intel is not None, bubbles.storehouse, scroll is not None)
        return "ok (no taps)"

    def _open_daily(self, ctx: Context, stamp: str, leg: str, shot: bool):
        """Home -> side panel -> Daily tab. Returns (frame, PanelDaily) or (frame, None)."""
        frame = navigation.ensure_home(ctx)
        navigation.tap(ctx, screens.find_panel_open_tab(frame), "open side panel")
        frame, _ = navigation.wait_for(ctx, {Screen.HOME_PANEL_OPEN})
        tab = P.find_panel_daily_tab(frame)
        if tab is None:
            if shot:
                self._shot(ctx, frame, stamp, leg, "panel-no-daily-tab")
            return frame, None
        navigation.tap(ctx, tab, "show the Daily tab")
        frame = self._settle(ctx, lambda f: P.parse_panel_daily(f) is not None)
        if frame is None:
            frame = ctx.device.screenshot()
            if shot:
                self._shot(ctx, frame, stamp, leg, "panel-daily-unrecognised")
            return frame, None
        if shot:
            self._shot(ctx, frame, stamp, leg, "panel-daily")
        return frame, P.parse_panel_daily(frame)

    def _leg_panel(self, ctx: Context, stamp: str) -> str:
        frame, daily = self._open_daily(ctx, stamp, "panel", shot=True)
        if daily is None:
            return "unrecognised (Daily tab not read, nothing else tapped)"
        ctx.log.info("survey panel: online=%s other=%s recruit=%s", daily.online, daily.other_rewards,
                     [(r.label, r.kind, r.texts) for r in daily.recruit])
        if not self._cfg.visit_recruit:
            # the panel remembers its last tab: put it back on Town (navigation.open_building_panel
            # also copes with a panel that opens on Daily, so this is only tidiness)
            self._restore_town_tab(ctx, frame)
            return "ok"
        seen = []
        for wanted in RECRUIT_LABELS:
            if wanted != RECRUIT_LABELS[0]:
                frame, daily = self._open_daily(ctx, stamp, "panel", shot=False)
                if daily is None:
                    seen.append(f"{wanted}: panel not re-read")
                    continue
            row = next((r for r in daily.recruit
                        if "".join(c for c in r.label.lower() if c.isalpha()) == wanted), None)
            if row is None or row.arrow is None:
                seen.append(f"{wanted}: row not read")
                continue
            navigation.tap(ctx, row.arrow, f"open the {wanted} recruit screen (look only)")
            after = self._settle(ctx, lambda f: screens.identify(f) != Screen.HOME_PANEL_OPEN)
            if after is None:
                after = ctx.device.screenshot()
            screen = self._shot(ctx, after, stamp, "panel", f"recruit-{wanted}")
            seen.append(f"{wanted}: {screen.name.lower()}")
        return "ok (" + ", ".join(seen) + ")"

    def _restore_town_tab(self, ctx: Context, frame: Frame) -> None:
        town = screens.find_town_tab(frame)
        if town is not None:
            try:
                navigation.tap(ctx, town, "back to the Town tab")
            except DryRunStop:
                raise
            except NavigationError as e:
                log.warning("survey: could not switch back to the Town tab: %s", e)

    def _leg_quests(self, ctx: Context, stamp: str) -> str:
        frame = ctx.device.screenshot()
        scroll = P.find_quest_scroll(frame)
        if scroll is None:
            self._shot(ctx, frame, stamp, "quests", "home-no-scroll")
            return "unrecognised (quest scroll not found, nothing tapped)"
        navigation.tap(ctx, scroll, "open the quest scroll")
        frame = self._settle(ctx, lambda f: screens.identify(f) == Screen.QUEST_WINDOW)
        if frame is None:
            self._shot(ctx, ctx.device.screenshot(), stamp, "quests", "after-scroll-unrecognised")
            return "unrecognised (quest window not recognised after the tap)"
        done = []
        for tab in (None, "growth", "daily"):
            if tab is not None:
                win = P.parse_quest_window(frame)
                target = P.find_quest_tab(frame, tab)
                if win is not None and win.tab == tab:
                    continue  # already showing it
                if target is None:
                    done.append(f"{tab}: tab not found")
                    continue
                navigation.tap(ctx, target, f"show the {tab} tab")
                nxt = self._settle(ctx, lambda f: (w := P.parse_quest_window(f)) is not None
                                   and w.tab == tab)
                if nxt is None:
                    done.append(f"{tab}: not shown")
                    continue
                frame = nxt
            win = P.parse_quest_window(frame)
            label = win.tab if win and win.tab else "tab"
            self._shot(ctx, frame, stamp, "quests", f"quest-{label}")
            ctx.log.info("survey quests: %s", win)
            done.append(label)
        return "ok (" + ", ".join(done) + ")"

    def _leg_intel(self, ctx: Context, stamp: str) -> str:
        note: list[str] = []
        # the Watchtower bubble in the city (the World button is never tapped)
        frame = navigation.ensure_home(ctx)
        compass = P.find_intel_compass(frame)
        if compass is None:
            self._shot(ctx, frame, stamp, "intel", "city-no-compass")
            return "unrecognised (no compass found)"
        navigation.tap(ctx, compass, "open Intel Mission")
        frame = self._settle(ctx, lambda f: screens.identify(f) == Screen.INTEL_MISSION)
        if frame is None:
            self._shot(ctx, ctx.device.screenshot(), stamp, "intel", "after-compass-unrecognised")
            return "unrecognised (" + "; ".join(note + ["Intel Mission not recognised"]) + ")"
        self._shot(ctx, frame, stamp, "intel", "intel-mission")
        info = P.parse_intel_mission(frame)
        ctx.log.info("survey intel: refreshes_in=%s claim_all_seen=%s locked=%s",
                     info.refreshes_in, info.claim_all is not None, info.locked)
        return "ok" + (f" ({'; '.join(note)})" if note else "")
