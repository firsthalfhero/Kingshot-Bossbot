"""Collector C: Intel Mission "Claim All". Opens the screen (bottom-right World button -> world map ->
grey compass; the User's route of 2026-12-11), taps Claim All only when it is present, NOT locked (colour check) and its OCR text is exactly
"Claim All"; the Rewards popup is dismissed with BACK and the screen is re-read to check that the
button is now locked or gone. See ksbot/tasks/reward_collector.py.
"""
from __future__ import annotations

from ksbot import screens
from ksbot.rewards import parsers as P
from ksbot.screens import Screen
from ksbot.tasks.reward_collector import Collector, Run


class RewardsIntelTask(Collector):
    name = "rewards_intel"
    NAV = frozenset({"world_button", "intel_compass"})
    BUTTONS = frozenset({"Claim All"})
    REQUIRED_TEMPLATES = ("intel_compass_world",)

    def collect(self, run: Run) -> None:
        frame = run.open_intel()
        info = P.parse_intel_mission(frame)
        if info is None or info.claim_all is None:
            run.skip("intel-no-claim-all", "Claim All not read on the Intel Mission screen", frame)
        claim = info.claim_all
        run.ctx.log.info("intel: refreshes_in=%s locked=%s texts=%s", info.refreshes_in, info.locked,
                         claim.texts)
        if info.locked is not False:
            run.observe("intel_claim", waiting=True, note="Claim All is locked: nothing to claim yet")
            run.note("Claim All is locked; nothing to claim")
            return
        if not claim.texts or any(t.replace(" ", "").lower() != "claimall" for t in claim.texts):
            run.skip("intel-claim-ambiguous", f"Claim All box also reads {claim.texts!r}; not tapping",
                     frame)
        run.choose_one(frame)
        run.claim(claim, "claim all intel missions")
        after = run.after_claim(lambda f: screens.identify(f) == Screen.INTEL_MISSION)
        again = P.parse_intel_mission(after) if after is not None else None
        done = again is not None and (again.claim_all is None or again.locked is True)
        if not done:
            run.verify_failed("intel")
        run.observe("intel_claim", claimed_add=1, done=done, waiting=False, note="Intel rewards claimed")
        run.note("Intel rewards claimed" + ("" if done else " (not verified: button still armed or screen unread)"))
