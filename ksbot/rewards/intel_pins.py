"""Read-only reading of the Intel Mission screen's pins and counters (the intel survey tasks).

Everything here is validated on the one real capture of the screen (see tests/test_intel_pins.py):
- the pins are teardrop markers on a green map. Two colour classes are visible there: blue (hue ~101-105)
  and purple (hue ~125-129); the glyph inside (bear, tent, crossed swords) is NOT read, so a pin's kind is
  unknown here (docs/CAPTURES_NEEDED_INTEL.md says what is needed);
- a finished pin carries a green tick on the top right of its head (one example on the capture);
- the counter at the top right (an icon, a number, a plus button) and the "16/70"-style progress at the
  bottom left are plain OCR integers. What the top-right counter MEANS (stamina or another currency) is
  not shown by the capture, so it is only reported as `counter_top_right`;
- "Refreshes In: hh:mm:ss" comes from the existing Intel parser.

Nothing here makes a Target the gate would accept; `IntelPin.tap_target` is a "nav" target named
`intel_pin` (PROPOSED allowlist entry, see ksbot/safety.py) that only intel_pin_look / intel_deploy build.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

import cv2
import numpy as np

from .. import screens
from ..model import Box, Frame, Target
from ..screens import Screen
from ..vision import ocr
from . import parsers as P

# Map area between the "Refreshes In" bar and the Claim All button: pins outside it are never looked for.
MAP_Y0, MAP_Y1 = 150, 1080
# Hue (OpenCV 0..179) ranges measured on the capture; grass (hue ~50) and sky are far from both.
_HUES = {"blue": (99, 107), "purple": (122, 132)}
_MIN_SAT, _MIN_VAL = 70, 90
_MIN_AREA = 1000        # smaller blobs are scenery or a sliver of a covered pin
_FULL_AREA = 2800       # a pin whose blob is smaller is partly covered by another pin (3 of 8 on the capture)
_TICK_GREEN_MIN = 100   # saturated green pixels in the tick window (tick pin: 173; best other pin: 73)
_TICK_WHITE_MIN = 350   # white ring pixels in the same window (tick pin: 546; best other pin: 386)
_COUNTER_BOX: Box = (540, 10, 170, 60)       # top right: icon, number, plus button
_PROGRESS_BOX: Box = (100, 1190, 300, 80)    # bottom left: the "16/70" bar
_INT = re.compile(r"^\d{1,6}$")
_FRACTION = re.compile(r"^(\d{1,4})/(\d{1,4})$")


@dataclass(frozen=True)
class IntelPin:
    colour: str          # "blue" | "purple"
    box: Box             # bounding box of the coloured marker (head and tail) in native pixels
    occluded: bool       # True: partly hidden by another pin, so not safe to point at
    done: bool           # the green tick is present

    @property
    def head_centre(self) -> tuple[int, int]:
        x, y, w, h = self.box
        return x + w // 2, y + int(h * 0.34)

    def tap_target(self, frame_id: int) -> Target:
        """The marker's head as a navigation target (opens its info screen; the head is clear of the tail)."""
        cx, cy = self.head_centre
        return Target("nav", "intel_pin", (cx - 20, cy - 16, 40, 32), frame_id, (), 1.0)


@dataclass(frozen=True)
class IntelScreen:
    refreshes_in: timedelta | None
    counter_top_right: int | None
    progress: tuple[int, int] | None  # (current, target) as printed, e.g. (16, 70)
    pins: tuple[IntelPin, ...]


def _pin_blobs(image: np.ndarray) -> list[tuple[str, Box, int]]:
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    found: list[tuple[str, Box, int]] = []
    for colour, (lo, hi) in _HUES.items():
        mask = ((h >= lo) & (h <= hi) & (s >= _MIN_SAT) & (v >= _MIN_VAL)).astype(np.uint8)
        mask[:MAP_Y0] = 0
        mask[MAP_Y1:] = 0
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        for x, y, w, hh, area in stats[1:n]:
            if area >= _MIN_AREA:
                found.append((colour, (int(x), int(y), int(w), int(hh)), int(area)))
    return sorted(found, key=lambda b: (b[1][1], b[1][0]))


def _has_tick(image: np.ndarray, box: Box) -> bool:
    x, y, w, _ = box
    x0, y0 = max(0, x + w - 30), max(0, y - 6)
    win = cv2.cvtColor(image[y0:y0 + 42, x0:x0 + 42], cv2.COLOR_BGR2HSV)
    h, s, v = win[..., 0], win[..., 1], win[..., 2]
    green = int(((h >= 48) & (h <= 70) & (s >= 120) & (v >= 130)).sum())
    white = int(((s < 40) & (v > 235)).sum())
    return green >= _TICK_GREEN_MIN and white >= _TICK_WHITE_MIN


def _inside(box: Box, region: Box) -> bool:
    cx, cy = box[0] + box[2] // 2, box[1] + box[3] // 2
    return region[0] <= cx <= region[0] + region[2] and region[1] <= cy <= region[1] + region[3]


def parse_intel_screen(frame: Frame) -> IntelScreen | None:
    """Pins and counters of the Intel Mission screen; None when the frame is not that screen."""
    if screens.identify(frame) != Screen.INTEL_MISSION:
        return None
    info = P.parse_intel_mission(frame)
    counter = progress = None
    for t in ocr(frame.image):
        if counter is None and _inside(t.box, _COUNTER_BOX) and _INT.match(t.text.strip()):
            counter = int(t.text)
        m = _FRACTION.match(t.text.replace(" ", ""))
        if progress is None and m and _inside(t.box, _PROGRESS_BOX):
            progress = (int(m.group(1)), int(m.group(2)))
    pins = tuple(IntelPin(c, b, a < _FULL_AREA, _has_tick(frame.image, b))
                 for c, b, a in _pin_blobs(frame.image))
    return IntelScreen(info.refreshes_in if info else None, counter, progress, pins)
