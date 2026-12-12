"""Intel Mission look-only tasks (both ship OFF; neither has run on the real game).

`intel_survey`: opens the Intel Mission screen the way rewards_intel does (World button, grey compass; nav
taps only), saves a raw shot and logs what ksbot.rewards.intel_pins reads (pins by colour, finished ticks,
the top-right counter, the "Refreshes In" timer, the progress numbers). It has no claim button and no pin
name in its whitelist, so it cannot tap anything but navigation.

`intel_pin_look`: the same, then taps ONE pin (nav target `intel_pin`, a PROPOSED allowlist entry that the
User has not approved yet) to photograph the mission info screen, saves shots, and leaves with BACK. It never
taps anything on the info screen (Deploy, March or otherwise): the only taps it can make are the navigation
names below and that single pin tap, enforced by the collector gate. Shots go to `paths.shots` as
`collector-<task>-<stamp>-<what>.png` (see reward_collector.Run.shot).
"""
from __future__ import annotations

from ksbot import navigation, screens
from ksbot.rewards import intel_pins as IP
from ksbot.screens import Screen
from ksbot.tasks.reward_collector import Collector, Run

INTEL_NAV = frozenset({"world_button", "intel_compass"})


def read_intel(run: Run):
    """Open the Intel Mission screen, save a shot, return (frame, IntelScreen) or skip."""
    frame = run.open_intel()
    run.shot("intel-mission", frame)
    scr = IP.parse_intel_screen(frame)
    if scr is None:
        run.skip("intel-not-read", "Intel Mission screen not read", frame)
    return frame, scr


def describe(scr: IP.IntelScreen) -> str:
    pins = scr.pins
    counts = {c: sum(1 for p in pins if p.colour == c) for c in ("blue", "purple")}
    return (f"{len(pins)} pins ({counts['blue']} blue, {counts['purple']} purple, "
            f"{sum(p.done for p in pins)} done, {sum(p.occluded for p in pins)} partly covered); "
            f"refreshes_in={scr.refreshes_in}; top_right_counter={scr.counter_top_right}; "
            f"progress={scr.progress}")


class IntelSurveyTask(Collector):
    name = "intel_survey"
    NAV = INTEL_NAV
    BUTTONS = frozenset()
    REQUIRED_TEMPLATES = ("intel_compass_world",)

    def collect(self, run: Run) -> None:
        _, scr = read_intel(run)
        run.note(describe(scr))


class IntelPinLookTask(Collector):
    name = "intel_pin_look"
    NAV = INTEL_NAV | {"intel_pin"}
    BUTTONS = frozenset()
    REQUIRED_TEMPLATES = ("intel_compass_world",)

    @staticmethod
    def choose(scr: IP.IntelScreen) -> IP.IntelPin | None:
        """One clear (not covered), unfinished pin: blue first, then any."""
        free = [p for p in scr.pins if not p.occluded and not p.done]
        return next((p for p in free if p.colour == "blue"), free[0] if free else None)

    def collect(self, run: Run) -> None:
        ctx = run.ctx
        frame, scr = read_intel(run)
        run.note(describe(scr))
        pin = self.choose(scr)
        if pin is None:
            run.skip("intel-no-pin", "no clear unfinished pin to look at", frame)
        navigation.tap(ctx, pin.tap_target(frame.id), f"open one {pin.colour} pin (look only)")
        # Whatever shows is photographed; nothing on it is ever tapped, the way out is BACK.
        info = run.settle(lambda f: screens.identify(f) != Screen.INTEL_MISSION)
        if info is None:
            run.skip("intel-pin-no-change", "the screen did not change after the pin tap",
                     ctx.device.screenshot())
        ctx.sleep(ctx.rng.uniform(*navigation.POLL_SECONDS))  # let the info screen finish drawing
        info = ctx.device.screenshot()
        run.shot("pin-info", info)
        run.note(f"mission info screen photographed ({screens.identify(info).name})")
        navigation.back(ctx, "leave the pin info screen")
        after = run.settle(lambda f: screens.identify(f) == Screen.INTEL_MISSION)
        if after is None:
            run.shot("pin-back-not-intel")  # ensure_home (the base class) takes it from here
