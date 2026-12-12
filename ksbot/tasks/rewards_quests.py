"""Collector B: the quest scroll window. Taps mission rows whose button reads exactly "Claim" on the
Daily and Growth tabs (never "Go": that navigates away). Activity-point chests are NOT tapped: a
claimable chest cannot be told from an already-claimed one without a native capture, so the run
only logs the points and chest thresholds read. See ksbot/tasks/reward_collector.py.
"""
from __future__ import annotations

from ksbot import navigation, screens
from ksbot.rewards import parsers as P
from ksbot.screens import Screen
from ksbot.tasks.reward_collector import Collector, Run

MAX_CLAIMS_PER_TAB = 10  # bounded loop; the per-day cap applies as well


class RewardsQuestsTask(Collector):
    name = "rewards_quests"
    NAV = frozenset({"quest_scroll", "quest_tab_growth", "quest_tab_daily"})
    BUTTONS = frozenset({"Claim"})

    def collect(self, run: Run) -> None:
        ctx = run.ctx
        frame = ctx.device.screenshot()
        scroll = P.find_quest_scroll(frame)
        if scroll is None:
            run.skip("home-no-scroll", "quest scroll not found (missing private template?)", frame)
        navigation.tap(ctx, scroll, "open the quest scroll")
        frame = run.settle(lambda f: screens.identify(f) == Screen.QUEST_WINDOW)
        if frame is None:
            run.skip("after-scroll-unrecognised", "quest window not recognised after the tap")
        for tab in ("daily", "growth"):
            frame = self._show(run, frame, tab)
            if frame is None:
                run.note(f"{tab} tab not shown")
                frame = ctx.device.screenshot()
                if screens.identify(frame) != Screen.QUEST_WINDOW:
                    return
                continue
            frame = self._claim_rows(run, frame, tab)
            if frame is None:
                return

    def _show(self, run: Run, frame, tab: str):
        win = P.parse_quest_window(frame)
        if win is not None and win.tab == tab:
            return frame
        target = P.find_quest_tab(frame, tab)
        if target is None:
            return None
        navigation.tap(run.ctx, target, f"show the {tab} tab")
        return run.settle(lambda f: (w := P.parse_quest_window(f)) is not None and w.tab == tab)

    def _claim_rows(self, run: Run, frame, tab: str):
        for _ in range(MAX_CLAIMS_PER_TAB):
            win = P.parse_quest_window(frame)
            if win is None:
                run.shot(f"{tab}-unrecognised", frame)
                run.note(f"{tab}: window not read")
                return None
            if tab == "daily" and win.activity_points is not None:
                top = max(win.chests) if win.chests else None
                run.observe("quest_activity", progress=win.activity_points, target=top,
                            note="chests are not tapped by the bot")
            if tab == "daily" and not any("chests" in n for n in run.notes):
                run.note(f"activity chests not tapped (no capture tells claimable from claimed): "
                         f"points={win.activity_points} chests={win.chests}")
            claims = [m for m in win.missions if m.claim is not None]
            if not claims:
                run.note(f"{tab}: no Claim rows")
                return frame
            run.choose_one(frame)
            run.claim(claims[0].claim, f"claim a {tab} mission")
            if tab == "daily":
                run.observe("daily_missions", claimed_add=1)
            after = run.after_claim(lambda f: P.parse_quest_window(f) is not None)
            if after is None:
                run.shot(f"{tab}-after-claim-unrecognised", run.last_after)
                run.note(f"{tab}: window not read after a claim; stopping")
                return None
            left = sum(1 for m in P.parse_quest_window(after).missions if m.claim is not None)
            frame = after
            if left >= len(claims):
                run.verify_failed(tab)
                run.note(f"{tab}: claim not verified (Claim rows {len(claims)} -> {left}); stopping")
                return frame
        run.note(f"{tab}: stopped at {MAX_CLAIMS_PER_TAB} claims this run")
        return frame
