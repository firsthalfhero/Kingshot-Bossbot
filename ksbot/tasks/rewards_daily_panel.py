"""Collector A: the side panel's Daily tab. Online Rewards claim, and (only when `recruit_free` is
on) the free hero recruits. See ksbot/tasks/reward_collector.py for the shared safety rules.

Online Rewards: the green tick is tapped only when parse_panel_daily reads the row as completed or
claimable AND the tick is present. Free recruit: a row is opened only when its second line reads
exactly "Free"; on the recruit screen the button is tapped only if its own OCR text is exactly
"Free" with no digit, price, gem or multi-recruit token inside it (parse_recruit_screen); anything
else backs out. Nothing is bought; no bag item is used.
"""
from __future__ import annotations

import re

from ksbot import navigation, screens
from ksbot.navigation import DryRunStop, NavigationError
from ksbot.rewards import parsers as P
from ksbot.screens import Screen
from ksbot.tasks.reward_collector import Collector, Run

RECRUIT_ROWS = ("advanced", "epic")


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


def reads_exactly_free(row) -> bool:
    """The row's text after its label is exactly "Free": no timer, count or price beside it."""
    return tuple(_letters(t) for t in row.texts[1:]) == ("free",) and all(
        not re.search(r"\d", t) for t in row.texts[1:])


def free_button_ok(button) -> bool:
    """Second line of defence on the recruit button: its own text is exactly Free, nothing else."""
    return (button is not None and button.kind == "button" and button.name == "Free"
            and bool(button.texts) and all(_letters(t) == "free" and not re.search(r"\d", t)
                                           for t in button.texts))


class RewardsDailyPanelTask(Collector):
    name = "rewards_daily_panel"
    NAV = frozenset({"panel_open_tab", "panel_daily_tab", "panel_town_tab", "daily_recruit_arrow",
                     "online_reward_claim"})
    BUTTONS = frozenset({"Free"})

    def collect(self, run: Run) -> None:
        frame, daily = run.open_daily()
        run.ctx.log.info("daily panel: online=%s recruit=%s", daily.online,
                         [(r.label, r.kind, r.texts) for r in daily.recruit])
        self._online(run, frame, daily)
        if self.cfg.recruit_free:
            self._recruits(run)

    # ---- Online Rewards
    def _online(self, run: Run, frame, daily) -> None:
        online = daily.online
        if online is None:
            run.note("Online Rewards row not read; nothing tapped")
            return
        if online.claim is None:
            run.note(f"Online Rewards: {online.kind}, tick={online.tick}; nothing to claim")
            return
        run.choose_one(frame)
        run.claim(online.claim, "claim Online Rewards")
        after = run.after_claim(lambda f: P.parse_panel_daily(f) is not None)
        row = P.parse_panel_daily(after).online if after is not None else None
        done = after is not None and (row is None or row.claim is None)
        run.note("Online Rewards claimed" + ("" if done else " (not verified: tick still there or panel unread)"))

    # ---- free recruits
    def _recruits(self, run: Run) -> None:
        ctx = run.ctx
        visited = False
        for wanted in RECRUIT_ROWS:
            frame, daily = run.open_daily()
            row = next((r for r in daily.recruit if _letters(r.label) == wanted), None)
            if row is None or row.arrow is None:
                run.note(f"{wanted} recruit row not read")
                continue
            if not reads_exactly_free(row):
                run.note(f"{wanted} recruit row reads {row.texts[1:]!r}, not Free: not opened")
                continue
            run.choose_one(frame)
            navigation.tap(ctx, row.arrow, f"open the {wanted} recruit screen")
            visited = True
            rframe = run.settle(lambda f: screens.identify(f) == Screen.RECRUIT)
            if rframe is None:
                run.shot(f"recruit-{wanted}-unrecognised")
                run.note(f"{wanted}: recruit screen not recognised; backing out")
                continue
            run.shot(f"recruit-{wanted}", rframe)  # evidence: there is no native capture of this screen
            info = P.parse_recruit_screen(rframe)
            if info is None or not free_button_ok(info.free_button):
                run.note(f"{wanted}: no unambiguous Free button; backing out")
                continue
            run.choose_one(rframe)
            run.claim(info.free_button, f"free {wanted} recruit")
            after = run.after_claim(lambda f: screens.identify(f) == Screen.RECRUIT)
            again = P.parse_recruit_screen(after) if after is not None else None
            done = after is not None and (again is None or again.free_button is None)
            run.note(f"{wanted} free recruit claimed" + ("" if done else " (not verified)"))
        if visited:
            self._restore_town(run)

    def _restore_town(self, run: Run) -> None:
        ctx = run.ctx
        try:
            frame = navigation.ensure_home(ctx)
            navigation.tap(ctx, screens.find_panel_open_tab(frame), "open side panel")
            frame, _ = navigation.wait_for(ctx, {Screen.HOME_PANEL_OPEN})
            town = screens.find_town_tab(frame)
            if town is not None:
                navigation.tap(ctx, town, "back to the Town tab")
        except DryRunStop:
            raise
        except NavigationError as e:
            ctx.log.warning("rewards_daily_panel: could not restore the Town tab: %s", e)
