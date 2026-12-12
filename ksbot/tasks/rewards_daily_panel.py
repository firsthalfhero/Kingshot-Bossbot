"""Collector A: the side panel's Daily tab. The "My Rewards" claims (Online Rewards, Gourmet Feast, the
Storehouse chest ...), and (only when `recruit_free` is on) the free hero recruits. See
ksbot/tasks/reward_collector.py for the shared safety rules.

My Rewards: a row's green tick is tapped only when parse_panel_daily reads the row, inside the My Rewards
section, as completed / complete / claimable AND the tick is present. One row at a time: after each claim
the Daily tab is read again (positively recognised, re-opened if need be) before the next.

Free recruit: a row is opened only when its second line reads
exactly "Free"; on the recruit screen the button is tapped only if its own OCR text is exactly
"Free" (plus the "Recruit x1" label printed above it) with no price, gem, key count or multi-recruit token
inside it (parse_recruit_screen); anything else backs out. Nothing is bought; no bag item is used.

After the Free tap the chest animation plays (no text), then the Rewards result screen. That screen carries an
orange key-cost "Recruit x1" button: it is NEVER tapped. It is left with the BACK key only (after_claim), and the
recruit is verified by the "Daily free recruitments" counter going down. A per-UTC-day cap (`recruit_free_per_day`,
default 1) bounds the free recruits taps.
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
RECRUIT_COUNTER = "rewards_daily_panel_recruits"  # free recruit taps per UTC day (state counter)
RECRUIT_ANIMATION_POLLS = 15  # frames to wait for the chest animation to end (it has no text to read)


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


def reads_exactly_free(row) -> bool:
    """The row's text after its label is exactly "Free": no timer, count or price beside it."""
    return tuple(_letters(t) for t in row.texts[1:]) == ("free",) and all(
        not re.search(r"\d", t) for t in row.texts[1:])


def _free_label_text(text: str) -> bool:
    """"Free", or the "Recruit x1" label printed above it on the green button (nothing else)."""
    return _letters(text) == "free" and not re.search(r"\d", text) or re.sub(r"\s", "", text.lower()) == "recruitx1"


def free_button_ok(button) -> bool:
    """Second line of defence on the recruit button: its text is exactly "Free" (optionally with the
    "Recruit x1" label above it), at least one "Free", nothing else: no price, gem, key count or "times"."""
    return (button is not None and button.kind == "button" and button.name == "Free"
            and bool(button.texts) and all(_free_label_text(t) for t in button.texts)
            and any(_letters(t) == "free" for t in button.texts))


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
            if ctx.state.counter(RECRUIT_COUNTER, run.day) >= self.cfg.recruit_free_per_day:
                run.note(f"free recruit cap of {self.cfg.recruit_free_per_day} per UTC day reached")
                break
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
            ctx.state.bump(RECRUIT_COUNTER, run.day)
            # chest animation (nothing to read) -> Rewards result screen (left with BACK only, by
            # after_claim; its key-cost Recruit button is never tapped) -> the recruit screen again
            after = run.after_claim(lambda f: screens.identify(f) == Screen.RECRUIT,
                                    tries=RECRUIT_ANIMATION_POLLS)
            again = P.parse_recruit_screen(after) if after is not None else None
            done = again is not None and (
                again.free_button is None
                or (info.free_left is not None and again.free_left is not None
                    and again.free_left < info.free_left))
            if not done:
                run.verify_failed("recruit")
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
