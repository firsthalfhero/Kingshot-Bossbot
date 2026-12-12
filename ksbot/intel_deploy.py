"""Intel mission deploy flow: a state machine written against already-parsed screen fields (NOT run on the
real game, and DISABLED).

No capture exists of the mission info screen, the deploy / march screen, a march in progress or the result,
so nothing here reads pixels of those screens. Recognising them lives behind `ScreenReader`: it turns a
frame into `ScreenFields` (a kind, the text lines, a few parsed values and the buttons as Targets). The tests
feed synthetic fields; the only reader shipped, `MapOnlyReader`, knows the Intel map and reports every other
screen as UNKNOWN, so the flow stops there (fail closed). A real reader needs the captures listed in
docs/CAPTURES_NEEDED_INTEL.md.

The User's rules, as implemented:
- deploy ONLY if the mission info screen's assessment line reads exactly "you are quite likely to prevail"
  (compared after dropping case, spaces and punctuation); anything else skips that pin and saves a shot;
- never a crossed-swords, player or city pin; a pin whose kind is unknown is also never opened;
- the game picks the troops: the flow taps no troop-selection control, only the deploy button of the mission
  info screen and the march button of the screen that follows (both optional, both taken from the fields);
- ONE march at a time: the expected return time is kept in `state.reward_due[MARCH_KEY]`; nothing is
  deployed before it has passed AND the reader says no march is out;
- a stamina floor: no deploy unless the counter minus the assumed cost stays at or above it; an unread
  counter means no deploy.

The deploy tap is behind TWO hard locks that the normal `enabled` flag does not touch:
`INTEL_DEPLOY_ENABLED` below (a code constant, False) and `tasks.intel_deploy.intel_deploy_enabled`
(config, false). `deploy_allowed` is checked at the start of the flow AND again inside `_tap_deploy`, so the
tap is unreachable while either is false. Neither button name is in safety.NAV_TARGETS: TapGate refuses them
until the User approves entries after seeing the captures.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Protocol

from ksbot import navigation
from ksbot.model import Frame, Target
from ksbot.rewards import intel_pins as IP

# Hard lock 1 of 2. Only a reviewed code change, approved by the User after a watched run, may set this.
INTEL_DEPLOY_ENABLED = False

MARCH_KEY = "intel_deploy_march_return"   # state.reward_due key: when the single march is expected back
DEPLOY_COUNTER = "intel_deploys"          # state.counter name (per UTC day)
ASSESSMENT_OK = "youarequitelikelytoprevail"
FORBIDDEN_GLYPHS = frozenset({"swords", "player", "city"})
MAX_PIN_LOOKS_PER_RUN = 3   # pins opened per run; each is an info-screen visit that ends with BACK
RETURN_MARGIN = timedelta(seconds=30)
BTN_DEPLOY = "intel_deploy_button"   # nav names the flow taps; deliberately NOT in safety.NAV_TARGETS
BTN_MARCH = "intel_march_button"


class Kind(Enum):
    UNKNOWN = "unknown"
    INTEL_MAP = "intel_map"
    MISSION_INFO = "mission_info"
    DEPLOY = "deploy"        # the troop / march screen that follows Deploy (the game picks the troops)
    MARCH = "march"          # a march in progress or the post-deploy confirmation
    RESULT = "result"


@dataclass(frozen=True)
class PinView:
    target: Target | None
    glyph: str | None        # "bear", "tent", "swords", "player", "city", ... ; None = not recognised
    done: bool = False
    occluded: bool = False


@dataclass(frozen=True)
class ScreenFields:
    kind: Kind
    lines: tuple[str, ...] = ()
    assessment: str | None = None          # the mission info line that rates the fight
    stamina: int | None = None
    march_active: bool | None = None       # a march of ours is out (None: not shown / not read)
    march_return: timedelta | None = None  # time until the troops are back, as the screen shows it
    pins: tuple[PinView, ...] = ()
    deploy_button: Target | None = None
    march_button: Target | None = None


class ScreenReader(Protocol):
    def read(self, frame: Frame) -> ScreenFields: ...


class MapOnlyReader:
    """The only reader that exists today: the Intel map (pins by colour, no glyphs, no stamina meaning)."""

    def read(self, frame: Frame) -> ScreenFields:
        scr = IP.parse_intel_screen(frame)
        if scr is None:
            return ScreenFields(Kind.UNKNOWN)
        pins = tuple(PinView(p.tap_target(frame.id), None, p.done, p.occluded) for p in scr.pins)
        return ScreenFields(Kind.INTEL_MAP, pins=pins)  # stamina stays None: its meaning is unverified


def normalise(text: str | None) -> str:
    return re.sub(r"[^a-z]", "", (text or "").lower())


def assessment_ok(fields: ScreenFields) -> bool:
    """True only for the exact sentence the User allows deploying on (case and punctuation ignored)."""
    return normalise(fields.assessment) == ASSESSMENT_OK


def pin_eligible(pin: PinView) -> bool:
    return (pin.target is not None and not pin.done and not pin.occluded
            and pin.glyph is not None and pin.glyph not in FORBIDDEN_GLYPHS)


def deploy_allowed(cfg) -> bool:
    return bool(INTEL_DEPLOY_ENABLED) and bool(getattr(cfg, "intel_deploy_enabled", False))


class DeployDisabled(Exception):
    """The deploy tap was asked for while a hard lock is closed (a bug if it ever happens)."""


@dataclass
class FlowResult:
    outcome: str               # "disabled" | "capped" | "waiting" | "no-pin" | "deployed" | "unread" | ...
    note: str
    wake: datetime | None = None   # when to look again (a march's return, a retry)
    deployed: bool = False


@dataclass
class DeployFlow:
    run: object                    # reward_collector.Run: ctx, shot(), settle(), note()
    reader: ScreenReader
    cfg: object                    # config.IntelDeployConfig
    taps: list[str] = field(default_factory=list)

    # ------------------------------------------------------------ helpers
    @property
    def ctx(self):
        return self.run.ctx

    def _read(self, frame: Frame) -> ScreenFields:
        return self.reader.read(frame)

    def _tap(self, target: Target, reason: str) -> None:
        navigation.tap(self.ctx, target, reason)
        self.taps.append(target.name)

    def _tap_deploy(self, target: Target, reason: str) -> None:
        if not deploy_allowed(self.cfg):  # second check: the tap itself is unreachable while locked
            raise DeployDisabled("deploy tap requested while the hard flag is off")
        self._tap(target, reason)

    def _settle(self, *kinds: Kind) -> tuple[Frame, ScreenFields] | None:
        frame = self.run.settle(lambda f: self._read(f).kind in kinds)
        return None if frame is None else (frame, self._read(frame))

    def _back(self, why: str) -> None:
        navigation.back(self.ctx, why)

    def _today(self):
        return self.ctx.now().astimezone(timezone.utc).date()  # the game's day resets 00:00 UTC

    # ------------------------------------------------------------ the flow
    def run_once(self, map_frame: Frame) -> FlowResult:
        """One pass, starting on a recognised Intel map frame. At most one deploy."""
        if not deploy_allowed(self.cfg):
            return FlowResult("disabled", "deploy is locked off (hard flag); nothing tapped")
        ctx, state, now = self.ctx, self.ctx.state, self.ctx.now()
        if state.counter(DEPLOY_COUNTER, self._today()) >= self.cfg.max_deploys_per_day:
            return FlowResult("capped", f"{self.cfg.max_deploys_per_day} deploys today already")
        fields = self._read(map_frame)
        if fields.kind is not Kind.INTEL_MAP:
            self.run.shot("deploy-map-unread", map_frame)
            return FlowResult("unread", "the Intel map was not read")
        # --- one march at a time
        wait = timedelta(minutes=self.cfg.march_unknown_wait_minutes)
        ret = state.reward_due.get(MARCH_KEY)
        if ret is not None:
            if now < ret:
                return FlowResult("waiting", f"march out, back about {ret.isoformat()}", ret)
            if fields.march_active is False:
                del state.reward_due[MARCH_KEY]
                self.run.note("troops are back; the march slot is free")
            else:  # still out, or not readable: stay conservative
                state.reward_due[MARCH_KEY] = now + wait
                return FlowResult("waiting", "march still out or not readable", now + wait)
        # --- stamina floor
        if fields.stamina is None:
            self.run.shot("deploy-stamina-unread", map_frame)
            return FlowResult("unread", "stamina not read; not deploying", now + wait)
        if fields.stamina - self.cfg.stamina_cost < self.cfg.stamina_floor:
            return FlowResult("waiting", f"stamina {fields.stamina} too close to the floor "
                              f"{self.cfg.stamina_floor}", now + wait)
        # --- pins, one look at a time; every look ends with BACK
        rejected: set = set()
        frame = map_frame
        for _ in range(MAX_PIN_LOOKS_PER_RUN):
            pin = next((p for p in fields.pins if pin_eligible(p) and p.target.box not in rejected), None)
            if pin is None:
                break
            rejected.add(pin.target.box)
            self._tap(pin.target, "open one mission pin")
            seen = self._settle(Kind.MISSION_INFO, Kind.RESULT, Kind.DEPLOY, Kind.MARCH)
            if seen is None:
                self.run.shot("deploy-info-unread")
                self._back("leave an unrecognised screen after the pin tap")
            else:
                frame, info = seen
                if info.kind is not Kind.MISSION_INFO:
                    self.run.shot(f"deploy-unexpected-{info.kind.value}", frame)
                    self._back("leave an unexpected screen after the pin tap")
                elif not assessment_ok(info):
                    self.run.shot("deploy-assessment-not-ok", frame)
                    self.run.note(f"pin skipped: assessment {info.assessment!r}")
                    self._back("leave a mission that is not rated safe")
                elif info.deploy_button is None:
                    self.run.shot("deploy-no-button", frame)
                    self._back("leave: no deploy button read")
                else:
                    return self._deploy(info, now)
            back = self._settle(Kind.INTEL_MAP)
            if back is None:
                return FlowResult("unread", "did not get back to the Intel map after BACK", now + wait)
            frame, fields = back
        return FlowResult("no-pin", "no eligible pin passed the checks", now + wait)

    def _deploy(self, info: ScreenFields, now: datetime) -> FlowResult:
        state = self.ctx.state
        wait = timedelta(minutes=self.cfg.march_unknown_wait_minutes)
        self._tap_deploy(info.deploy_button, "deploy the rated-safe mission (the game picks the troops)")
        # From here a march may be out even if the rest cannot be read, so record it first.
        state.reward_due[MARCH_KEY] = now + wait
        state.bump(DEPLOY_COUNTER, self._today())
        seen = self._settle(Kind.DEPLOY, Kind.MARCH)
        ret = None
        if seen is not None:
            frame, after = seen
            if after.kind is Kind.DEPLOY:
                if after.march_button is not None:
                    self._tap_deploy(after.march_button, "send the march (troops picked by the game)")
                    seen = self._settle(Kind.MARCH, Kind.INTEL_MAP, Kind.RESULT)
                    after = seen[1] if seen else None
                else:
                    self.run.shot("deploy-no-march-button", frame)
                    after = None
            if after is not None and after.march_return is not None:
                ret = now + after.march_return + RETURN_MARGIN
        else:
            self.run.shot("deploy-after-deploy-unread")
        wake = ret or now + wait
        state.reward_due[MARCH_KEY] = wake
        return FlowResult("deployed", "deployed one mission" + ("" if ret else " (return time unknown)"),
                          wake, True)
