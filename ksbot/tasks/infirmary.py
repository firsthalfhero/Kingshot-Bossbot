"""Heal injured troops at the Infirmary.

Two layers live here.

`heal_from_menu` (the original flow, kept) is the in-game part once the camera is on the Infirmary and
its floating menu is open: tap the third (Heal) hex, read the "Heal Injured" screen, tap its teal Heal
button. Only the Heal hex and the Heal button are tapped: Finish, Quick Select and Speedups never are,
and a shortfall is never bought or replenished.

`InfirmaryTask` (new, ships OFF, docs/INFIRMARY.md) is the scheduled wrapper: every `interval_hours` it
looks for the green "+" bubble over the Infirmary (a private template; the city camera brings the
building into view when a calibrated offset exists), opens Heal Injured, heals only when there are
injured troops AND the resource rule allows it, verifies the "N Soldiers healed!" toast, and detects the
handshake bubble that then appears over the Infirmary. Tapping that bubble (ask the alliance for help) is
PROPOSED, needs the User's approval, and is behind `tasks.infirmary.ask_help` (false).
"""
from __future__ import annotations

import logging
import re

from ksbot import navigation, screens
from ksbot import regions as R
from ksbot.city_camera import CameraError, CityCamera
from ksbot.device import TapOutcome
from ksbot.model import Frame, Target
from ksbot.navigation import DryRunStop, NavigationError
from ksbot.rewards import private
from ksbot.screens import HealInfo, Screen, _target
from ksbot.tasks.base import Context
from ksbot.tasks.reward_collector import Collector, CollectorGate, Run
from ksbot.vision import match_template, ocr

log = logging.getLogger("ksbot.infirmary")

HEAL_BUTTON = "Heal"
HEAL_HEX = "menu_heal_hex"
BUBBLE_NAV = "infirmary_bubble"
ASK_HELP_NAV = "infirmary_ask_help"  # PROPOSED, needs the User's approval
CAMERA_TARGET = "infirmary"  # name in private/city_offsets.yml (docs/CITY_CAMERA.md)
RESOURCES = ("food", "wood", "stone", "iron")  # the order the Heal screen lists its four costs in
BUBBLE_THRESHOLD = 0.85  # measured on the real captures: the other bubbles score <= 0.73 against the "+"
MAX_CAMERA_DRAGS = 20


class NothingToHeal(Exception):
    """The Heal screen shows no injured troops (a normal outcome, not a failure)."""


# ------------------------------------------------------------------ the in-game flow


def checked_heal_info(frame: Frame) -> HealInfo:
    """Parse the Heal Injured screen and refuse anything unsafe. Raises NothingToHeal when there are
    no injured troops, NavigationError for an unreadable or short screen."""
    info = screens.parse_heal_screen(frame)
    if info is None:
        raise NavigationError("heal screen not parsed")
    if not info.injured:
        raise NothingToHeal()
    if info.shortfall:
        raise NavigationError("heal resource shortfall (not buying or replenishing)")
    if not info.costs:
        raise NavigationError("no heal costs read (unreadable is unsafe)")
    if info.heal_button is None or info.heal_button.name != HEAL_BUTTON:
        raise NavigationError("no usable Heal button")
    return info


def open_heal_from_menu(ctx: Context, frame: Frame) -> tuple[Frame, HealInfo]:
    """Infirmary menu -> Heal hex -> the Heal Injured screen, read and checked (see checked_heal_info)."""
    hexagon = screens.parse_heal_hex(frame)
    if hexagon is None or hexagon.name != HEAL_HEX:
        raise NavigationError("infirmary menu without a usable Heal hex")
    navigation.tap(ctx, hexagon, "Heal hex on the Infirmary menu")
    frame, screen = navigation.wait_for(ctx, {Screen.HEAL, Screen.HOME, Screen.BUILDING_MENU})
    if screen != Screen.HEAL:
        raise NavigationError(f"expected the Heal Injured screen, saw {screen.name}")
    return frame, checked_heal_info(frame)


def heal_from_menu(ctx: Context, frame: Frame) -> int:
    """Heal everything the game offers. Returns the number of troops healed. Raises
    NothingToHeal when there are none, NavigationError for anything unexpected (the caller backs
    out with navigation.ensure_home)."""
    _, info = open_heal_from_menu(ctx, frame)
    log.info("healing %s injured troops, takes %s", info.injured, info.duration)
    navigation.tap(ctx, info.heal_button, "Heal")
    frame, screen = navigation.wait_for(ctx, {Screen.HOME, Screen.BUILDING_MENU, Screen.HEAL})
    if screen == Screen.HEAL:
        again = screens.parse_heal_screen(frame)
        if again is not None and again.injured:
            raise NavigationError("Heal was tapped but the injured count did not change")
    return int(info.injured)


# ------------------------------------------------------------------ resource rule


def heal_blocker(info: HealInfo, floor: int, max_share: float) -> str | None:
    """Why this heal must NOT be tapped, or None when it may be (docs/INFIRMARY.md, "Resource rule").

    Conservative on purpose, and only from what the Heal screen itself shows (the four stocks and the
    four costs of the whole heal; the sliders are never touched, so a heal is all or nothing):
      * all four stocks and costs must be read (unreadable = no heal);
      * for every resource the stock LEFT after the heal must still be >= `floor`;
      * for every resource the cost must be at most `max_share` of the stock, so a heal can never take
        more than that share of what troop training (which spends the same four resources) has.
    """
    if len(info.costs) != len(RESOURCES):
        return f"resource stocks not fully read ({len(info.costs)} of {len(RESOURCES)})"
    for name, cost in zip(RESOURCES, info.costs):
        if cost.have is None or cost.need is None:
            return f"{name} stock or cost unreadable"
        left = cost.have - cost.need
        if left < floor:
            return f"{name}: {left} would be left, below the floor of {floor}"
        if cost.need > cost.have * max_share:
            return f"{name}: heal costs {cost.need}, more than {max_share:.0%} of the {cost.have} in stock"
    return None


# ------------------------------------------------------------------ finders


def _bubble(frame: Frame, template: str, nav_name: str) -> Target | None:
    """A city bubble from its PRIVATE template: only on the plain city, at or above the strict
    threshold, and with no text inside its box (a toast over it is not the bubble)."""
    if screens.identify(frame) != Screen.HOME:
        return None
    tpl = private.template(template)
    if tpl is None:
        return None
    hit = match_template(frame.image, tpl, R.INFIRMARY_BUBBLE_SEARCH, BUBBLE_THRESHOLD)
    if hit is None:
        return None
    target = _target(frame, "nav", nav_name, hit[1], ocr(frame.image), hit[0])
    return target if not target.texts else None


def find_infirmary_bubble(frame: Frame) -> Target | None:
    """The green "+" bubble over the Infirmary (injured troops waiting). Nav name "infirmary_bubble"."""
    return _bubble(frame, "infirmary_bubble", BUBBLE_NAV)


def find_ask_help_bubble(frame: Frame) -> Target | None:
    """The handshake bubble over the Infirmary while it heals (asks the alliance for help). Nav name
    "infirmary_ask_help". Detection only; tapping it is PROPOSED and off by default."""
    return _bubble(frame, "infirmary_ask_help", ASK_HELP_NAV)


_HEALED = re.compile(r"(\d[\d,]*)\s*soldiers?\s*healed", re.IGNORECASE)
_HELP_SENT = re.compile(r"ally\s*help\s*request\s*sent", re.IGNORECASE)


def _toast_texts(frame: Frame) -> list[str]:
    x, y, w, h = R.TOAST_AREA
    return [t.text for t in ocr(frame.image) if x <= t.center[0] < x + w and y <= t.center[1] < y + h]


def parse_healed_toast(frame: Frame) -> int | None:
    """N from the "N Soldiers healed!" toast on the city, else None."""
    if screens.identify(frame) != Screen.HOME:
        return None
    for text in _toast_texts(frame):
        m = _HEALED.search(text)
        if m:
            return int(m.group(1).replace(",", ""))
    return None


def help_request_toast(frame: Frame) -> bool:
    """True when the "Ally help request sent!" toast shows on the city."""
    return screens.identify(frame) == Screen.HOME and any(_HELP_SENT.search(t) for t in _toast_texts(frame))


# ------------------------------------------------------------------ the task


class _InfirmaryGate(CollectorGate):
    """The collector gate plus city-camera drags (TapGate.pan keeps its own checks: plain city only,
    safe rectangle, per-axis limits, swipe cap, budget). Holds and swipes stay refused."""

    def pan(self, dx: int, dy: int, *, reason: str) -> TapOutcome:
        return self._gate.pan(dx, dy, reason=reason)


class InfirmaryTask(Collector):
    name = "infirmary"
    NAV = frozenset({BUBBLE_NAV, HEAL_HEX})  # infirmary_ask_help is added only when ask_help is on
    BUTTONS = frozenset({HEAL_BUTTON})  # never Finish, Quick Select or Speedups
    REQUIRED_TEMPLATES = ("infirmary_bubble",)

    def make_gate(self, gate):
        nav = self.NAV | ({ASK_HELP_NAV} if self.cfg.ask_help else set())
        return _InfirmaryGate(gate, frozenset(nav), self.BUTTONS, self.LEAVE)

    # ---- the run
    def collect(self, run: Run) -> None:
        ctx, cfg = run.ctx, self.cfg
        if run.remaining <= 0:
            run.note(f"heal cap of {cfg.max_claims_per_day} per UTC day reached")
            return
        if ctx.state.counter("training_replenish_failed", ctx.now().date()) > 0:
            run.note("troop training was short of resources today; not healing (training comes first)")
            return
        cam = None
        try:
            frame = ctx.device.screenshot()
            bubble = find_infirmary_bubble(frame)
            if bubble is None and cfg.use_camera:
                cam = CityCamera(ctx, max_drags=MAX_CAMERA_DRAGS, stamp=run.stamp)
                try:
                    res = cam.scroll_to(CAMERA_TARGET)
                    if res.ok:
                        frame = cam.look()
                        bubble = find_infirmary_bubble(frame)
                    else:
                        run.note(f"camera not used: {res.message}")
                except CameraError as e:
                    run.note(f"camera stopped: {e}")
            if bubble is None:
                self._no_bubble(run, frame)
                return
            self._heal(run, bubble)
        finally:
            self._restore_camera(ctx, cam)

    def _no_bubble(self, run: Run, frame: Frame) -> None:
        ask = find_ask_help_bubble(frame)
        if ask is None:
            run.note("no heal bubble on the Infirmary (nothing injured, or it is not in view)")
            return
        run.note("Infirmary is healing (handshake bubble showing)")
        self._ask_help(run, ask)

    def _heal(self, run: Run, bubble: Target) -> None:
        ctx, cfg = run.ctx, self.cfg
        navigation.tap(ctx, bubble, "open the Infirmary (heal bubble)")
        # Not captured on the real game: the bubble opens Heal Injured directly or the building menu.
        frame, screen = navigation.wait_for(ctx, {Screen.HEAL, Screen.BUILDING_MENU})
        try:
            if screen == Screen.BUILDING_MENU:
                frame, info = open_heal_from_menu(ctx, frame)
            else:
                info = checked_heal_info(frame)
        except NothingToHeal:
            run.note("Heal Injured shows no injured troops; nothing healed")
            return
        why = heal_blocker(info, cfg.resource_floor, cfg.max_cost_share)
        if why:
            run.note(f"not healing {info.injured} injured: {why}")
            return
        button = info.heal_button
        if button.name != HEAL_BUTTON or button.kind != "button":  # checked_heal_info says so too
            raise NavigationError("heal button is not the Heal button")
        run.claim(button, f"Heal {info.injured} injured troops")
        healed = run.after_claim(lambda f: parse_healed_toast(f) is not None)
        n = parse_healed_toast(healed) if healed is not None else None
        if n is None:
            run.verify_failed("heal")
            run.note(f"Heal tapped for {info.injured} (not verified: no 'N Soldiers healed' toast seen)")
        else:
            ctx.state.bump("infirmary_healed", run.day, n)
            run.note(f"healed {n} soldiers (toast)" + ("" if n == info.injured else f"; screen said {info.injured}"))
        ask = run.settle(lambda f: find_ask_help_bubble(f) is not None)
        if ask is not None:
            self._ask_help(run, find_ask_help_bubble(ask))

    def _ask_help(self, run: Run, bubble: Target | None) -> None:
        ctx = run.ctx
        if bubble is None:
            return
        if not self.cfg.ask_help:
            run.note("handshake bubble seen; ask-help tap is off (PROPOSED, needs the User's approval)")
            return
        # PROPOSED, needs the User's approval: tap the handshake bubble to ask the alliance for help.
        navigation.tap(ctx, bubble, "ask the alliance for help (handshake bubble)")
        sent = run.settle(help_request_toast)
        run.note("ally help requested" if sent is not None else "ask-help tapped (not verified: no toast seen)")

    def _restore_camera(self, ctx: Context, cam: CityCamera | None) -> None:
        """Best effort: put the view back where the run found it (a failure here is only logged)."""
        if cam is None or cam.pos is None or cam.home is None:
            return
        try:
            navigation.ensure_home(ctx)
            cam.max_drags = cam.drags + 8
            cam.move_by(cam.home[0] - cam.pos[0], cam.home[1] - cam.pos[1])
        except DryRunStop:
            raise
        except Exception as e:  # noqa: BLE001 - the view is cosmetic; never fail the run for it
            log.warning("infirmary: could not restore the camera view: %s: %s", type(e).__name__, e)
