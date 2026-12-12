"""Collector D: the Storehouse chest bubble in the city. Detection uses the PRIVATE template
"storehouse_bubble" (no native capture exists yet: cut one from a survey shot, see docs/REWARDS.md);
without it the task is inert and says so. The bubble is tapped only on the plain city, matched above
the strict threshold with no text in its box; afterwards the bubble must be gone.
See ksbot/tasks/reward_collector.py.
"""
from __future__ import annotations

from ksbot import screens
from ksbot.rewards import parsers as P
from ksbot.rewards import private
from ksbot.screens import Screen
from ksbot.tasks.reward_collector import Collector, Run, Skip


class RewardsStorehouseTask(Collector):
    name = "rewards_storehouse"
    NAV = frozenset({"storehouse_bubble"})
    BUTTONS = frozenset()
    REQUIRED_TEMPLATES = ("storehouse_bubble",)

    def collect(self, run: Run) -> None:
        if private.template("storehouse_bubble") is None:
            raise Skip("storehouse bubble template not cut (private/templates/storehouse_bubble.png); "
                       "the collector is inert until it is")
        frame = run.ctx.device.screenshot()
        bubble = P.find_storehouse_bubble(frame)
        if bubble is None:
            run.observe("storehouse", waiting=True, note="no chest bubble on screen")
            run.note("no storehouse bubble on screen; nothing to claim")
            return
        run.choose_one(frame)
        run.claim(bubble, "collect the storehouse chest")
        after = run.after_claim(lambda f: screens.identify(f) == Screen.HOME)
        done = after is not None and P.find_storehouse_bubble(after) is None
        run.observe("storehouse", claimed_add=1, done=done, waiting=False, note="chest collected")
        run.note("storehouse chest collected" + ("" if done else " (not verified: bubble still there)"))
