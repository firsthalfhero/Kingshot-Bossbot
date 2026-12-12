"""ADB device access and TapGate, the only path allowed to make the device tap."""
from __future__ import annotations

import logging
import random
import re
import shlex
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from . import regions as R
from .model import Box, Frame, Target
from .procutil import NO_WINDOW
from .safety import BUTTON_ALLOWLIST, NAV_TARGETS, Budget, deny_reason, stop_requested

ADB = r"C:\Program Files\BlueStacks_nxt\HD-Adb.exe"
SERIAL = "127.0.0.1:5575"
PACKAGE = "com.run.tower.defense"
SCREEN_SIZE = (720, 1280)
MIN_BOX_SIDE = 8
ADB_TIMEOUT_SECONDS = 30
HEALTH_SAMPLES = 50  # the most screencaps (and timeouts) the health record remembers


class DeviceError(RuntimeError):
    """An adb command failed (device offline, not found, bad output)."""


class DeviceTimeout(DeviceError):
    """An adb command did not finish in time: the emulator is hung or very slow."""


@dataclass(frozen=True)
class Sample:
    when: datetime
    seconds: float
    ok: bool
    kind: str  # "ok" | "timeout" | "error"


class DeviceHealth:
    """Bounded in-memory record of how the device has been answering (read by ksbot.recovery)."""

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.samples: deque[Sample] = deque(maxlen=HEALTH_SAMPLES)  # screencaps only
        self.timeouts: deque[datetime] = deque(maxlen=HEALTH_SAMPLES)  # any adb command
        self.consecutive_errors = 0  # adb commands failing in a row (timeouts included)

    def screencap(self, seconds: float, ok: bool = True, kind: str = "ok") -> None:
        self.samples.append(Sample(self.clock(), seconds, ok, kind))

    def success(self) -> None:
        self.consecutive_errors = 0

    def error(self) -> None:
        self.consecutive_errors += 1

    def timeout(self) -> None:
        self.timeouts.append(self.clock())
        self.error()

    def clear(self) -> None:
        self.samples.clear()
        self.timeouts.clear()
        self.consecutive_errors = 0


class AdbDevice:
    """Queries, a few maintenance commands (no input), and private input methods used solely by
    TapGate."""

    def __init__(self, adb_path: str = ADB, serial: str = SERIAL) -> None:
        self.adb_path = adb_path
        self.serial = serial
        self.last_frame: Frame | None = None
        self._next_id = 0
        self.health = DeviceHealth()

    def _adb(self, *args: str) -> bytes:
        try:
            result = subprocess.run([self.adb_path, *args], capture_output=True,
                                    timeout=ADB_TIMEOUT_SECONDS, check=False, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired as e:
            self.health.timeout()
            raise DeviceTimeout(f"adb {' '.join(args)} timed out after {ADB_TIMEOUT_SECONDS} s") from e
        except OSError:
            self.health.error()
            raise
        if result.returncode != 0:
            self.health.error()
            raise DeviceError(result.stderr.decode(errors="replace").strip() or "adb failed")
        if "screencap" not in args:  # a screencap only counts as a success once it decodes
            self.health.success()
        return result.stdout

    def _dev(self, *args: str) -> bytes:
        return self._adb("-s", self.serial, *args)

    def connect(self) -> None:
        self._adb("connect", self.serial)
        if self._dev("get-state").decode().strip() != "device":
            raise DeviceError("BlueStacks is not reachable; is it running with ADB on?")

    # -- maintenance (ksbot.recovery). None of these sends input to the game. --------------------
    def reconnect(self) -> None:
        """Drop and remake this device's connection only. Never `kill-server`: the ADB server is
        shared with another BlueStacks instance."""
        try:
            self._adb("disconnect", self.serial)
        except DeviceError:  # "no such device" is fine: there was nothing to drop
            pass
        self.connect()

    def force_stop_game(self, package: str) -> None:
        self._dev("shell", "am", "force-stop", package)

    def start_game(self, package: str) -> None:
        """Start the game's launcher activity (not `monkey`, which can inject random input)."""
        out = self._dev("shell", "cmd", "package", "resolve-activity", "--brief", "-c",
                        "android.intent.category.LAUNCHER", package).decode(errors="replace")
        wanted = re.compile(re.escape(package) + r"/[\w.$]+")
        component = next((line.strip() for line in reversed(out.splitlines())
                          if wanted.fullmatch(line.strip())), None)
        if component is None:
            raise DeviceError(f"no launcher activity found for {package}: {out.strip()[:200]!r}")
        self._dev("shell", "am", "start", "-n", shlex.quote(component))

    def boot_completed(self) -> bool:
        return self._dev("shell", "getprop", "sys.boot_completed").decode().strip() == "1"

    def screenshot(self) -> Frame:
        start = time.monotonic()
        try:
            data = self._dev("exec-out", "screencap", "-p")
        except Exception as e:
            self.health.screencap(time.monotonic() - start, False,
                                  "timeout" if isinstance(e, DeviceTimeout) else "error")
            raise
        seconds = time.monotonic() - start
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            self.health.error()
            self.health.screencap(seconds, False, "error")
            raise DeviceError("could not decode screenshot")
        self.health.success()
        self.health.screencap(seconds)
        self._next_id += 1
        self.last_frame = Frame(image, self._next_id, datetime.now())
        return self.last_frame

    def screen_size(self) -> tuple[int, int]:
        out = self._dev("shell", "wm", "size").decode()
        w, h = out.strip().splitlines()[-1].split(":")[-1].strip().split("x")
        return int(w), int(h)

    def http_proxy(self) -> str:
        return self._dev("shell", "settings", "get", "global", "http_proxy").decode().strip()

    def foreground_package(self) -> str | None:
        return parse_foreground(self._dev("shell", "dumpsys", "window").decode(errors="replace"))

    def _send_tap(self, x: int, y: int) -> None:
        self._dev("shell", "input", "tap", str(x), str(y))

    def _send_back(self) -> None:
        self._dev("shell", "input", "keyevent", "4")

    def _send_swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        self._dev("shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms))

    def _send_hold(self, x: int, y: int, duration_ms: int) -> None:
        """Long press: a swipe that starts and ends on the same point. Used solely by TapGate.hold."""
        self._dev("shell", "input", "swipe", str(x), str(y), str(x), str(y), str(duration_ms))


def parse_foreground(dumpsys: str) -> str | None:
    for key in ("mCurrentFocus", "mFocusedApp"):
        m = re.search(rf"{key}=.*?\s([\w.]+)/", dumpsys)
        if m:
            return m.group(1)
    return None


class FakeDevice:
    """Replays frames and records taps. Same interface as AdbDevice."""

    def __init__(self, frames: list, *, advance_on_tap: bool = False,
                 size: tuple[int, int] = SCREEN_SIZE, proxy: str = ":0",
                 foreground: str | None = PACKAGE) -> None:
        self._frames = [f if isinstance(f, np.ndarray) else cv2.imread(str(f)) for f in frames]
        self.advance_on_tap = advance_on_tap
        self._size, self._proxy, self._foreground = size, proxy, foreground
        self._index = 0
        self._next_id = 0
        self.last_frame: Frame | None = None
        self.taps: list[tuple[int, int]] = []
        self.backs = 0
        self.swipes: list[tuple[int, int, int, int, int]] = []
        self.holds: list[tuple[int, int, int]] = []
        self.health = DeviceHealth()  # tests record samples on it; replaying frames records nothing
        self.maintenance: list[str] = []

    def connect(self) -> None:
        pass

    def reconnect(self) -> None:
        self.maintenance.append("reconnect")

    def force_stop_game(self, package: str) -> None:
        self.maintenance.append(f"force_stop {package}")

    def start_game(self, package: str) -> None:
        self.maintenance.append(f"start {package}")

    def boot_completed(self) -> bool:
        return True

    def screenshot(self) -> Frame:
        self._next_id += 1
        self.last_frame = Frame(self._frames[self._index], self._next_id, datetime.now())
        if not self.advance_on_tap:
            self._index = min(self._index + 1, len(self._frames) - 1)
        return self.last_frame

    def screen_size(self) -> tuple[int, int]:
        return self._size

    def http_proxy(self) -> str:
        return self._proxy

    def foreground_package(self) -> str | None:
        return self._foreground

    def _advance(self) -> None:
        if self.advance_on_tap:
            self._index = min(self._index + 1, len(self._frames) - 1)

    def _send_tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))
        self._advance()

    def _send_back(self) -> None:
        self.backs += 1
        self._advance()

    def _send_swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        self.swipes.append((x1, y1, x2, y2, duration_ms))
        self._advance()

    def _send_hold(self, x: int, y: int, duration_ms: int) -> None:
        self.holds.append((x, y, duration_ms))
        self._advance()


@dataclass(frozen=True)
class TapOutcome:
    sent: bool
    simulated: bool
    refused: str | None
    point: tuple[int, int] | None


def human_pause(rng: random.Random, lo: float, hi: float,
                sleeper: Callable[[float], None] = time.sleep) -> float:
    seconds = rng.uniform(lo, hi)
    sleeper(seconds)
    return seconds


# Pure navigation controls that sit on the moving city scene. Their gem check looks inside the
# control only, because water/roofs behind them are blue. Buttons and every other nav target keep
# the full margin check.
TIGHT_GEM_NAV_TARGETS = frozenset({
    "panel_open_tab", "panel_close_tab",
    # the floating building menu's hexes sit on the city scene too (blue roofs set off the margin)
    "menu_upgrade_hex", "menu_research_hex",
})


# (nav target, Screen value) pairs whose gem/price check looks only INSIDE the matched button box
# (margin 0, the tight check) instead of box + GEM_MARGIN. The grey compass on the world map sits
# on a map where a neighbouring player's decorated city (balloons) shows behind it and trips the
# margin check. The User (project owner), 2026-12-12, chose: "Narrow guard exception (my pick). For
# the compass tap on the world map only, the gem check ignores the strip of map behind the button,
# and the gem check stays everywhere else." Nothing else may be added without the User's say-so.
# The compass bubble in the city (same nav name, Screen.HOME) keeps the full margin check.
INSIDE_BOX_GEM_ON_SCREEN = frozenset({("intel_compass", "world_map")})


# Targets where the gem/price detector only misfires, so it is skipped (the allowlist, deny rules,
# STOP file, stale-frame and budget checks still apply):
# - building_at_camera: a city-scene target; the detector only fires on blue roofs there. The parser
#   guarantees HOME + no text in the box (see parse_building_at_camera).
# - tech_node: a tech-tree node icon. Nodes carry no price, and the blue-armoured icons (Reprisal
#   Tactics, Cavalry Charge, Defensive, Picket Lines) trip the detector, which stopped all research
#   on the battle tree (logs 12-05/12-06). Tapping a node only opens its popup; the popup's Research
#   and Finish buttons keep the full gem check.
# - troop_tier: a tier hex of the troop training screen; the tier hexes trip the detector (all
#   five did on the real capture). Selecting a tier only changes which troop is shown; the Promotion button keeps the
#   full gem check.
GEM_EXEMPT_NAV_TARGETS = frozenset({"building_at_camera", "tech_node", "troop_tier"})


HOLD_TARGETS = frozenset({"furniture_upgrade"})  # the only target that may ever be held
HOLD_MAX_SECONDS = 8.0  # hard cap on one long press


class TapGate:
    """THE ONLY path that can make the device tap."""

    def __init__(self, device, *, live: bool, stop_file: Path, budget: Budget,
                 gem_check: Callable[[np.ndarray, Box], bool] | None, shots_dir: Path,
                 rng: random.Random | None = None, logger: logging.Logger | None = None,
                 tight_gem_check: Callable[[np.ndarray, Box], bool] | None = None) -> None:
        self.device = device
        self.live = live
        self.stop_file = Path(stop_file)
        self.budget = budget
        self.gem_check = gem_check
        # Margin-free check, used ONLY for TIGHT_GEM_NAV_TARGETS (never for buttons).
        self.tight_gem_check = tight_gem_check
        self.shots_dir = Path(shots_dir)
        self.rng = rng or random.Random()
        self.log = logger or logging.getLogger("ksbot.gate")

    def tap(self, target: Target, *, reason: str) -> TapOutcome:
        refusal = self._check(target)
        if refusal:
            return self._refuse(f"{target.kind}:{target.name}", refusal, target.box, reason)
        x, y, w, h = target.box
        point = (self.rng.randint(x + w // 4, x + w - w // 4), self.rng.randint(y + h // 4, y + h - h // 4))
        label = f"{target.name}"
        mode = "LIVE" if self.live else "DRY-RUN"
        self._shot(label, mode, target.box, point)
        if self.live:
            self.log.info("TAP %s at %s (%s)", label, point, reason)
            self.device._send_tap(*point)
        else:
            self.log.info("DRY-RUN would tap %s at %s (%s)", label, point, reason)
        self.budget.spend()
        return TapOutcome(self.live, not self.live, None, point)

    def hold(self, target: Target, seconds: float, *, reason: str) -> TapOutcome:
        """The one bounded long press: holding the teal body Upgrade of a furniture item on a
        House-style sheet (nav "furniture_upgrade") repeats the upgrade. Every tap check applies
        (allowlist, deny rules, fresh frame, box, gem check, STOP, budget) plus: nothing else is
        ever held, the duration is 0 < s <= HOLD_MAX_SECONDS, and the CURRENT frame must still
        parse as a House sheet offering that very button. Dry-run logs and sends nothing."""
        label = f"{target.kind}:{target.name}"
        refusal = self._check_hold(target, seconds)
        if refusal:
            return self._refuse(label, refusal, target.box, reason)
        x, y, w, h = target.box
        jx, jy = min(6, w // 8), min(6, h // 8)  # tiny jitter around the centre of the button
        point = (x + w // 2 + self.rng.randint(-jx, jx), y + h // 2 + self.rng.randint(-jy, jy))
        ms = int(seconds * 1000)
        mode = "LIVE" if self.live else "DRY-RUN"
        self._shot(f"hold {target.name}", mode, target.box, point)
        if self.live:
            self.log.info("HOLD %s at %s for %d ms (%s)", target.name, point, ms, reason)
            self.device._send_hold(*point, ms)
        else:
            self.log.info("DRY-RUN would hold %s at %s for %d ms (%s)", target.name, point, ms, reason)
        self.budget.spend()
        return TapOutcome(self.live, not self.live, None, point)

    def _check_hold(self, target: Target, seconds: float) -> str | None:
        if not (0 < seconds <= HOLD_MAX_SECONDS):
            return f"hold of {seconds}s outside 0..{HOLD_MAX_SECONDS}s"
        if target.kind != "nav" or target.name not in HOLD_TARGETS:
            return f"hold not allowed on {target.kind}:{target.name}"
        refusal = self._check(target)
        if refusal:
            return refusal
        from . import screens  # lazy: screens does not depend on the device layer

        try:
            current = screens.parse_furniture_upgrade(self.device.last_frame)
        except Exception as exc:  # fail closed
            return f"could not read the sheet: {exc!r}"
        if current is None or current.name != target.name or current.box != target.box:
            return "hold only on a House sheet whose furniture Upgrade is offered by this frame"
        return None

    def back(self, *, reason: str) -> TapOutcome:
        refusal = (("STOP file present" if stop_requested(self.stop_file) else None)
                   or self.budget.can_spend())
        if refusal:
            return self._refuse("back", refusal, None, reason)
        if self.live:
            self.log.info("BACK (%s)", reason)
            self.device._send_back()
        else:
            self.log.info("DRY-RUN would press BACK (%s)", reason)
        self.budget.spend()
        return TapOutcome(self.live, not self.live, None, None)

    def swipe(self, *, reason: str, up: bool = False, distance: int | None = None) -> TapOutcome:
        """The one bounded drag: a vertical swipe inside the Tech Research tree card, offered ONLY
        while the current frame is identified as TECH_TREE. Fixed region (regions.TECH_SWIPE_*, a
        few px of jitter), counted in the tap budget plus a hard per-cycle swipe cap, STOP honoured,
        dry-run logs and sends nothing. `distance` makes a shorter drag from the same start point
        (for corrective scrolls); it is refused outside TECH_SWIPE_MIN .. the full drag."""
        full = R.TECH_SWIPE_FROM[1] - R.TECH_SWIPE_TO[1]
        length = full if distance is None else distance
        if isinstance(length, bool) or not isinstance(length, int) or not R.TECH_SWIPE_MIN <= length <= full:
            return self._refuse("swipe", f"swipe distance must be {R.TECH_SWIPE_MIN}..{full} px, "
                                f"got {distance!r}", None, reason)
        refusal = self._check_swipe()
        if refusal:
            return self._refuse("swipe", refusal, None, reason)
        j = R.TECH_SWIPE_JITTER
        # up=True: the drag reversed, which brings the top of the tree back
        start = R.TECH_SWIPE_TO if up else R.TECH_SWIPE_FROM
        end = (start[0], start[1] + length if up else start[1] - length)
        x1, y1 = (self.rng.randint(v - j, v + j) for v in start)
        x2, y2 = (self.rng.randint(v - j, v + j) for v in end)
        duration = max(R.TECH_SWIPE_MIN_MS, R.TECH_SWIPE_MS * length // full)  # same speed
        if self.live:
            self.log.info("SWIPE (%d,%d) -> (%d,%d) (%s)", x1, y1, x2, y2, reason)
            self.device._send_swipe(x1, y1, x2, y2, duration)
        else:
            self.log.info("DRY-RUN would swipe (%d,%d) -> (%d,%d) (%s)", x1, y1, x2, y2, reason)
        self.budget.spend_swipe()
        return TapOutcome(self.live, not self.live, None, None)

    def pan(self, dx: int, dy: int, *, reason: str) -> TapOutcome:
        """Drag the town view so it moves by about (dx, dy) pixels. The only drag on the city:
        offered ONLY while the frame is the plain city (Screen.HOME), at most CITY_PAN_MAX px per
        axis, from a fixed safe area (regions.CITY_PAN_*), counted in the tap budget plus the
        per-cycle swipe cap, STOP honoured. Dry-run logs and sends nothing."""
        refusal = self._check_pan(dx, dy)
        points = None
        if not refusal:
            points = self._pan_points(dx, dy)  # the real endpoints (jitter included), checked before sending
            refusal = self._check_pan_points(points)
        if refusal:
            return self._refuse("pan", refusal, None, reason)
        x1, y1, x2, y2 = points
        if self.live:
            self.log.info("PAN (%d,%d) -> (%d,%d) view moves (%d,%d) (%s)", x1, y1, x2, y2, dx, dy, reason)
            self.device._send_swipe(x1, y1, x2, y2, R.CITY_PAN_MS)
        else:
            self.log.info("DRY-RUN would pan view (%d,%d) (%s)", dx, dy, reason)
        self.budget.spend_swipe()
        return TapOutcome(self.live, not self.live, None, None)

    def _pan_points(self, dx: int, dy: int) -> tuple[int, int, int, int]:
        cx, cy = R.CITY_PAN_CENTRE
        j = R.CITY_PAN_JITTER
        # the finger moves opposite to the view
        return (cx + dx // 2 + self.rng.randint(-j, j), cy + dy // 2 + self.rng.randint(-j, j),
                cx - dx // 2 + self.rng.randint(-j, j), cy - dy // 2 + self.rng.randint(-j, j))

    @staticmethod
    def _check_pan_points(points: tuple[int, int, int, int]) -> str | None:
        """Both ends of the drag must lie inside regions.CITY_PAN_SAFE (clear of every UI control)."""
        x0, y0, x1, y1 = R.CITY_PAN_SAFE
        x1_, y1_, x2_, y2_ = points
        for x, y in ((x1_, y1_), (x2_, y2_)):
            if not (x0 <= x <= x1 and y0 <= y <= y1):
                return f"pan endpoint ({x}, {y}) outside the safe area {R.CITY_PAN_SAFE}"
        return None

    def _check_pan(self, dx, dy) -> str | None:
        if stop_requested(self.stop_file):
            return "STOP file present"
        for v in (dx, dy):
            if isinstance(v, bool) or not isinstance(v, int):
                return f"pan distances must be whole numbers, got {dx!r}, {dy!r}"
        if max(abs(dx), abs(dy)) < R.CITY_PAN_MIN:
            return f"pan too short ({dx}, {dy}); the minimum is {R.CITY_PAN_MIN} px (it must not read as a tap)"
        if abs(dx) > R.CITY_PAN_MAX or abs(dy) > R.CITY_PAN_MAX:
            return f"pan too long ({dx}, {dy}); the limit is {R.CITY_PAN_MAX} px per axis"
        frame = self.device.last_frame
        if frame is None:
            return "no frame"
        from . import screens  # lazy: screens does not depend on the device layer

        try:
            screen = screens.identify(frame)
        except Exception as exc:  # fail closed
            return f"could not identify the screen: {exc!r}"
        if screen is not screens.Screen.HOME:
            return f"pan only allowed on the plain city (screen is {screen.name})"
        return self.budget.can_swipe()

    def _check_swipe(self) -> str | None:
        if stop_requested(self.stop_file):
            return "STOP file present"
        frame = self.device.last_frame
        if frame is None:
            return "no frame"
        from . import screens  # lazy: screens does not depend on the device layer

        try:
            screen = screens.identify(frame)
        except Exception as exc:  # fail closed
            return f"could not identify the screen: {exc!r}"
        if screen is not screens.Screen.TECH_TREE:
            return f"swipe only allowed on the tech tree (screen is {screen.name})"
        return self.budget.can_swipe()

    def _check(self, target: Target) -> str | None:
        if stop_requested(self.stop_file):
            return "STOP file present"
        if target.kind == "button":
            if target.name not in BUTTON_ALLOWLIST:
                return f"button {target.name!r} not allowlisted"
        elif target.kind == "nav":
            if target.name not in NAV_TARGETS:
                return f"nav target {target.name!r} unknown"
        else:
            return f"unknown target kind {target.kind!r}"
        denied = deny_reason(target)
        if denied:
            return denied
        frame = self.device.last_frame
        if frame is None or target.frame_id != frame.id:
            return "stale frame"
        x, y, w, h = target.box
        if w < MIN_BOX_SIDE or h < MIN_BOX_SIDE or x < 0 or y < 0 \
                or x + w > SCREEN_SIZE[0] or y + h > SCREEN_SIZE[1]:
            return f"box {target.box} not sane"
        if self.gem_check is None:
            return "no gem check configured (fail closed)"
        if target.kind == "nav" and target.name in GEM_EXEMPT_NAV_TARGETS:
            return self.budget.can_spend()
        check = self.gem_check
        if (target.kind == "nav" and target.name in TIGHT_GEM_NAV_TARGETS
                and self.tight_gem_check is not None):
            check = self.tight_gem_check
        elif (target.kind == "nav" and self.tight_gem_check is not None
                and self._inside_box_gem_applies(target, frame)):
            check = self.tight_gem_check
        try:
            if check(frame.image, target.box):
                return "gem icon/price near target"
        except Exception as exc:  # fail closed on any detector error
            return f"gem check failed: {exc!r}"
        return self.budget.can_spend()

    def _inside_box_gem_applies(self, target: Target, frame) -> bool:
        """True only for an INSIDE_BOX_GEM_ON_SCREEN pair whose screen the gate's own frame shows.
        Any other target skips the lookup; an identify error or any other screen is False (the
        full margin check stays)."""
        names = {name for name, _ in INSIDE_BOX_GEM_ON_SCREEN}
        if target.name not in names:
            return False
        from . import screens  # lazy: screens does not depend on the device layer

        try:
            screen = screens.identify(frame)
        except Exception:  # fail closed: keep the full check
            return False
        return (target.name, screen.value) in INSIDE_BOX_GEM_ON_SCREEN

    def _refuse(self, label: str, refusal: str, box: Box | None, reason: str) -> TapOutcome:
        self.log.warning("REFUSED %s: %s (%s)", label, refusal, reason)
        self._shot(label, "REFUSED", box, None)
        return TapOutcome(False, False, refusal, None)

    def _shot(self, label: str, mode: str, box: Box | None, point: tuple[int, int] | None) -> None:
        frame = self.device.last_frame
        if frame is None:
            return
        try:
            img = frame.image.copy()
            color = (0, 0, 255) if mode == "REFUSED" else (0, 200, 0)
            if box is not None:
                x, y, w, h = box
                cv2.rectangle(img, (x, y), (x + w, y + h), color, 2)
            if point is not None:
                cv2.circle(img, point, 6, color, -1)
            cv2.putText(img, f"{mode} {label}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)
            self.shots_dir.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() else "_" for c in label)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            cv2.imwrite(str(self.shots_dir / f"{stamp}-{mode}-{safe}.png"), img)
        except Exception:
            self.log.exception("could not save annotated shot")
