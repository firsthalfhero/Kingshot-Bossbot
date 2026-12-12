"""Collector A: the side panel's Daily tab. The "My Rewards" claims (Online Rewards, Gourmet Feast, the
Storehouse chest ...), and (only when `recruit_free` is on) the free hero recruits. See
ksbot/tasks/reward_collector.py for the shared safety rules.

My Rewards: a row's green tick is tapped only when parse_panel_daily reads the row, inside the My Rewards
section, as completed / complete / claimable AND the tick is present. One row at a time: after each claim
the Daily tab is read again (positively recognised, re-opened if need be) before the next.

Free recruit: a row is opened only when its second line reads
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
MAX_MY_REWARDS_CLAIMS = 6  # bounded loop; the per-day cap applies as well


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
                     "my_rewards_claim"})
    BUTTONS = frozenset({"Free"})

    def collect(self, run: Run) -> None:
        frame, daily = run.open_daily()
        run.ctx.log.info("daily panel: online=%s recruit=%s", daily.online,
                         [(r.label, r.kind, r.texts) for r in daily.recruit])
        self._my_rewards(run, frame, daily)
        if self.cfg.recruit_free:
            self._recruits(run)

    # ---- My Rewards
    def _my_rewards(self, run: Run, frame, daily) -> None:
        online = daily.online
        if online is None:
            run.note("Online Rewards row not read")
        elif online.claim is None:
            if online.kind == "timer":
                run.observe("online_rewards", waiting=True, note="timer running")
            elif online.kind == "completed" and not online.tick:
                run.observe("online_rewards", done=True, waiting=False, note="already claimed")
            run.note(f"Online Rewards: {online.kind}, tick={online.tick}; nothing to claim")
        tried: set[str] = set()  # a row is tapped at most once per run, whatever the re-read says
        for _ in range(MAX_MY_REWARDS_CLAIMS):
            row = next((r for r in daily.my_rewards
                        if r.claim is not None and _letters(r.label) not in tried), None)
            if row is None:
                return
            tried.add(_letters(row.label))
            run.choose_one(frame)
            run.claim(row.claim, f"claim My Rewards: {row.label}")
            after = run.after_claim(lambda f: P.parse_panel_daily(f) is not None)
            again = P.parse_panel_daily(after) if after is not None else None
            left = None
            if again is not None:
                left = next((r for r in again.my_rewards if _letters(r.label) == _letters(row.label)), None)
            done = again is not None and (left is None or left.claim is None)
            if not done:
                run.verify_failed("daily")
            run.observe("online_rewards" if "online" in _letters(row.label) else "my_rewards",
                        claimed_add=1, done=True if done else None, waiting=False)
            run.note(f"{row.label} claimed" + ("" if done else " (not verified: tick still there or panel unread)"))
            if again is None:  # the panel is not showing: open the Daily tab again before the next claim
                frame, again = run.open_daily()
            else:
                frame = after
            daily = again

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
            run.observe("recruit", claimed_add=1, done=True if done else None)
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
