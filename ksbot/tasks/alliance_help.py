"""Alliance Help (the User, 2026-12-12: "build alliance help"): tap "Help All" on the Alliance Help screen.

Flow: plain city -> Alliance (bottom nav) -> the menu's Help tile -> Alliance Help screen. If requests are
listed and the teal "Help All" button reads exactly that, tap it ONCE, re-read and say honestly whether
the list shrank or emptied. The empty state ("No help requests") taps nothing and is not a failure. An
unrecognised screen taps nothing and saves a raw screenshot. The way home is ensure_home, which leaves
the Alliance Help screen with Android BACK.

Only two targets are approved by the User for this task: the nav target "alliance_help_tile" and the
button "Help All". The yellow banner's "View" button (a purchase upsell) and the top-right X are never
tapped: no parser produces them and the gate below refuses everything outside this task's own names.
Caps: one Help All per run, `max_claims_per_day` per UTC day. Counts only are logged, never player names.
Ships OFF in config.yml. See docs/ALLIANCE_HELP.md.
"""
from __future__ import annotations

from ksbot import navigation, screens
from ksbot.screens import Screen
from ksbot.tasks.reward_collector import Collector, Run

# ensure_home leaves HOME <- ALLIANCE with the back arrow and ALLIANCE_HELP with Android BACK. Nothing
# else (in particular not dialog_close_x) is let through.
LEAVE = frozenset({"back_arrow"})


class AllianceHelpTask(Collector):
    name = "alliance_help"
    NAV = frozenset({"nav_alliance", "alliance_help_tile"})
    BUTTONS = frozenset({"Help All"})
    LEAVE = LEAVE

    def _open(self, run: Run):
        ctx = run.ctx
        frame = navigation.ensure_home(ctx)
        nav = screens.find_nav_alliance(frame)
        if nav is None:
            run.skip("no-alliance-nav", "Alliance button not read on the city", frame)
        navigation.tap(ctx, nav, "open Alliance")
        frame = run.settle(lambda f: screens.identify(f) == Screen.ALLIANCE)
        if frame is None:
            run.skip("alliance-unrecognised", "Alliance screen not recognised after the tap")
        tile = screens.find_alliance_help_tile(frame)
        if tile is None:
            run.skip("no-help-tile", "Help tile not read on the Alliance screen", frame)
        navigation.tap(ctx, tile, "open Alliance Help")
        frame = run.settle(lambda f: screens.identify(f) == Screen.ALLIANCE_HELP)
        if frame is None:
            run.skip("help-unrecognised", "Alliance Help not recognised after the Help tile tap")
        return frame

    def collect(self, run: Run) -> None:
        frame = self._open(run)
        info = screens.parse_alliance_help(frame)
        if info is None or info.state == "unknown" or (info.state == "requests" and info.help_all is None):
            run.skip("help-unread", "Alliance Help screen not read; nothing tapped", frame)
        if info.state == "empty":
            run.note("no help requests")
            run.observe("alliance_help", done=True, waiting=False, note="no help requests")
            return
        run.ctx.log.info("alliance_help: %d request rows", info.rows)
        run.claim(info.help_all, "help all alliance members")
        after = run.after_claim(lambda f: screens.identify(f) == Screen.ALLIANCE_HELP)
        again = screens.parse_alliance_help(after) if after is not None else None
        done = again is not None and (again.state == "empty" or again.rows < info.rows)
        if not done:
            run.verify_failed("help-all")
        run.observe("alliance_help", claimed_add=1, done=done, waiting=False,
                    note=f"Help All tapped ({info.rows} requests)")
        run.note(f"Help All tapped ({info.rows} requests)"
                 + ("" if done else " (not verified: list unchanged or screen unread)"))
