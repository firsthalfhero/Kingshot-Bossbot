"""City camera: reach any part of the town by dragging to a known corner first.

The city view can be dragged, and the map clamps at its edge. So a run of drags toward the top-left
leaves the camera at a position that is KNOWN (the corner), and from there a named target is a fixed
offset away (docs/CITY_CAMERA.md). Everything here only looks and drags: it never taps. The drags are small
(DRAG_PX) because the game keeps gliding after a long one; every drag is measured with a registration that
is checked for sanity (`register`), and a run that cannot trust a measurement stops and `recover`s.

Safety: every drag goes through navigation.pan -> TapGate.pan, the one approved city drag (plain city
screen only, at most CITY_PAN_MAX per axis (this module uses far less), both ends inside regions.CITY_PAN_SAFE, tap budget plus the
per-cycle swipe cap, STOP honoured, dry-run sends nothing). This module adds no gesture of its own.

Coordinates. A *camera offset* is how far the camera is from the corner view, in native pixels: x grows
to the right and y downwards, so the corner is (0, 0) and everything else is >= 0. Dragging "the view"
by (dx, dy) (the sign convention of TapGate.pan) moves the camera offset by about (dx, dy). The content
on screen moves the opposite way: `measure_shift(a, b)` returns how far the content moved from frame a
to frame b, so the camera displacement between the two frames is its negative.
"""
from __future__ import annotations

import functools
import json
import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
import yaml

from ksbot import navigation, regions as R, screens
from ksbot.model import Frame
from ksbot.navigation import DryRunStop, NavigationError
from ksbot.screens import Screen
from ksbot.tasks.base import Context

log = logging.getLogger("ksbot.city_camera")

# ---------------------------------------------------------------- registration
# Parts of the city screen that do not move with the camera (top bar, builder card, right-hand icons,
# left tab, chat and bottom bar): a match may never land on them. (x, y, w, h)
UI_BLOCKS = (
    (0, 0, 720, 115), (0, 1015, 720, 265), (0, 0, 170, 335), (615, 100, 105, 400),
    (615, 900, 105, 200), (0, 480, 45, 150),
)
PATCH = 140  # side of the square patches taken from frame a
# Patch origins over the whole map area (a patch that overlaps a UI block is dropped). Wide coverage matters:
# after a long drag only a strip of the old view is still on screen, and some patches must lie in it.
PATCH_XS = (0, 110, 220, 330, 440, 560)
PATCH_YS = (120, 260, 400, 540, 680, 820, 875)
SEARCH_Y = (115, 1015)  # rows of frame b searched for the patches
MIN_PATCH_STD = 8.0  # flat patches (water, grass) carry no information
MIN_PATCH_SCORE = 0.5  # normalised cross-correlation of one patch
COARSE = 4  # the first search runs on frames reduced by this factor, the result is refined at full size
CLUSTER_PX = 6  # patches that agree within this many pixels (coarse accuracy) vote for the same shift
REFINE_PATCHES = 8  # the best-scoring patches of the winning group are refined
REFINE_PX = 6  # the full-size refinement looks this far around the coarse shift
MIN_VOTES = 3
FULL_CONFIDENCE_VOTES = 6

# ---------------------------------------------------------------- settling and moving
SETTLE_SHIFT_PX = 1.5  # frames this close are "the same view"
SETTLE_DIFF_FRACTION = 0.15  # share of the central pixels that may differ (smoke, units, the day/night tint)
SETTLE_PIXEL_DELTA = 30
IDENTICAL_FRACTION = 0.005  # frames with fewer differing pixels than this are the same picture
SETTLE_AGREE = 2  # consecutive frame pairs that must agree before the view counts as at rest
SETTLE_MAX_FRAMES = 10  # frames taken after one drag before giving up (CameraNotSettled)
SETTLE_MAX_S = 60.0  # wall-clock limit for the same
SETTLE_PAUSE_S = 0.7
START_WAIT_FRAMES = 5  # frames that must all still look like the "before" view before "it did not move" is believed
MIN_CONFIDENCE = 0.5
# Registration sanity (see `register`): the overlap, after undoing the measured shift, must still be the same picture.
MIN_OVERLAP_NCC = 0.5
ZERO_SHIFT_NCC = 0.8  # a "did not move" verdict on frames that are not identical needs the views to match closely
# (real same-view captures with animation score 0.84-0.95; a view moved by 10 px or more scores below 0.55)
PHASE_AGREE_PX = 3.0  # a confident phase correlation must agree with the patch vote this closely
MIN_OVERLAP_FRACTION = 0.15  # share of the map area that must lie in the overlap
# Drag sizes. The first live run used CITY_PAN_MAX (380) drags and the game kept gliding after them.
DRAG_PX = 200  # per axis, for corner, sweep and recovery drags
CALIB_PX = 100  # the first drag of a run: small, so an unexpected glide stays inside the overlap of two frames
OVERSHOOT_FACTOR = 2.0  # a measured move above this multiple of the commanded one (times the learned gain) stops the run
OVERSHOOT_UNCALIBRATED = 3.0  # same, before the gain is known (first drags)
OVERSHOOT_SLACK_PX = 30.0
CORNER_EPS_PX = 4.0  # a drag toward the corner that moves the view less than this did not move it
CORNER_MAX_STEPS = 16
MOVE_TOLERANCE_PX = R.CITY_PAN_MIN // 2  # a drag cannot be shorter than CITY_PAN_MIN, so this is the best precision
MOVE_MAX_CORRECTIONS = 3
EDGE_FRACTION = 0.3  # moved less than this share of the expected movement = the edge of the town
# Recovery: drags kept back for it, how close to the start view counts as "back", and its step limit.
RECOVERY_EXTRA = 2
RECOVER_TOL_PX = 60.0
RECOVERY_MAX_STEPS = 14
SEARCH_STEPS = 4  # recovery drags backwards along a lost drag, looking for a known view
DEBUG_FRAMES = 40  # the first N drags of a run keep their frames in the shots dir
GAIN_RANGE = (0.2, 4.0)


class CameraError(NavigationError):
    """The camera could not be placed or moved; the caller skips (never retries blindly)."""


class NotHome(CameraError):
    """The screen is not the plain city."""


class CameraNotSettled(CameraError):
    """The view never came to rest (or the corner was never reached) within the step limit."""


class DragCapReached(CameraError):
    """The caller's drag cap for this run is used up (the drags kept for recovery included)."""


class CameraLost(CameraError):
    """The movement of a drag could not be measured trustworthily: where the camera is, is now a guess."""


class CameraOvershoot(CameraError):
    """A drag moved the view far more than commanded (the game glided). The position is known (measured)."""


def _gray(image: np.ndarray) -> np.ndarray:
    g = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    return cv2.GaussianBlur(g, (0, 0), 1.0)


def _hits_ui(x: int, y: int, w: int, h: int) -> bool:
    return any(x < bx + bw and bx < x + w and y < by + bh and by < y + h for bx, by, bw, bh in UI_BLOCKS)


def measure_shift(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float]:
    """How far the world content moved from frame `a` to frame `b`, as (dx, dy, confidence).

    Sign: content that sat at (x, y) in `a` and sits at (x + dx, y + dy) in `b` gives (dx, dy). Dragging
    the view right/down by 100 therefore gives about (-100, -100): the camera displacement is -(dx, dy).

    Method: sixteen textured patches from the central map area of `a` are each located in `b` by
    normalised cross-correlation; the shifts they find vote, and the largest group that agrees within
    a few pixels wins (a walking unit or a puff of smoke only spoils its own patch). Works for any shift
    up to the size of the overlap (a drag moves at most about 380 px). Confidence is 0..1: the winning
    group's size over FULL_CONFIDENCE_VOTES; fewer than MIN_VOTES agreeing patches gives (0, 0, 0.0).
    """
    ga, gb = _gray(a), _gray(b)
    small = lambda g: cv2.resize(g, None, fx=1 / COARSE, fy=1 / COARSE, interpolation=cv2.INTER_AREA)  # noqa: E731
    search = small(gb[SEARCH_Y[0]:SEARCH_Y[1]])  # coarse pass at reduced size (a full-size search is far slower)
    votes: list[tuple[float, float, float, int, int]] = []
    for oy in PATCH_YS:
        for ox in PATCH_XS:
            tpl = ga[oy:oy + PATCH, ox:ox + PATCH]
            if tpl.shape != (PATCH, PATCH) or _hits_ui(ox, oy, PATCH, PATCH) or float(tpl.std()) < MIN_PATCH_STD:
                continue
            res = cv2.matchTemplate(search, small(tpl), cv2.TM_CCOEFF_NORMED)
            _, score, _, (lx, ly) = cv2.minMaxLoc(res)
            lx, ly = COARSE * lx, COARSE * ly + SEARCH_Y[0]
            if not np.isfinite(score) or score < MIN_PATCH_SCORE or _hits_ui(lx, ly, PATCH, PATCH):
                continue
            votes.append((float(lx - ox), float(ly - oy), float(score), ox, oy))
    best: list[tuple[float, float, float, int, int]] = []
    for vx, vy, *_ in votes:
        group = [v for v in votes if abs(v[0] - vx) <= CLUSTER_PX and abs(v[1] - vy) <= CLUSTER_PX]
        if len(group) > len(best) or (len(group) == len(best)
                                      and sum(g[2] for g in group) > sum(g[2] for g in best)):
            best = group
    if len(best) < MIN_VOTES:
        return 0.0, 0.0, 0.0
    # fine pass: refine each winning patch at full size in a small window around its coarse shift
    fine: list[tuple[float, float]] = []
    for vx, vy, _, ox, oy in sorted(best, key=lambda v: -v[2])[:REFINE_PATCHES]:
        tpl = ga[oy:oy + PATCH, ox:ox + PATCH]
        x0, y0 = int(ox + vx) - REFINE_PX, int(oy + vy) - REFINE_PX
        win = gb[max(0, y0):y0 + PATCH + 2 * REFINE_PX, max(0, x0):x0 + PATCH + 2 * REFINE_PX]
        if x0 < 0 or y0 < 0 or win.shape[0] < PATCH or win.shape[1] < PATCH:
            fine.append((vx, vy))
            continue
        _, _, _, (fx, fy) = cv2.minMaxLoc(cv2.matchTemplate(win, tpl, cv2.TM_CCOEFF_NORMED))
        fine.append((float(x0 + fx - ox), float(y0 + fy - oy)))
    return (float(np.median([f[0] for f in fine])), float(np.median([f[1] for f in fine])),
            min(1.0, len(best) / FULL_CONFIDENCE_VOTES))


def frames_settled(a: np.ndarray, b: np.ndarray, max_shift: float = SETTLE_SHIFT_PX) -> bool:
    """True when the central map area of `a` and `b` is (nearly) the same view: the content did not move
    by more than `max_shift` px and only a small share of pixels differ (smoke and walking units are
    tolerated; a gliding camera is not)."""
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    ca = cv2.cvtColor(a[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY).astype(np.int16)
    cb = cv2.cvtColor(b[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY).astype(np.int16)
    differing = float((np.abs(ca - cb) > SETTLE_PIXEL_DELTA).mean())
    if differing <= 0.005:
        return True  # identical, whatever the texture
    if differing > 0.4:
        return False  # most of the view changed: not even close
    dx, dy, conf = measure_shift(a, b)
    return conf >= MIN_CONFIDENCE and abs(dx) <= max_shift and abs(dy) <= max_shift \
        and differing <= SETTLE_DIFF_FRACTION


# ---------------------------------------------------------------- trustworthy registration
@dataclass(frozen=True)
class Registration:
    """The result of `register`: a shift that may be believed (`trusted`) or a reason it may not."""
    dx: float  # content shift from frame a to frame b
    dy: float
    confidence: float  # patch votes, 0..1 (1.0 for identical frames)
    ncc: float  # correlation of the overlap after undoing the shift (1.0 for identical frames)
    differing: float  # share of central pixels that differ with NO shift applied
    phase: tuple[float, float, float] | None  # phase-correlation cross-check (dx, dy, response); logged only
    trusted: bool
    reason: str

    @property
    def moved(self) -> tuple[float, float]:
        """The camera displacement from frame a to frame b."""
        return (-self.dx + 0.0, -self.dy + 0.0)

    def as_dict(self) -> dict:
        return {"shift": [round(self.dx, 1), round(self.dy, 1)], "confidence": round(self.confidence, 2),
                "ncc": round(self.ncc, 3), "differing": round(self.differing, 4),
                "phase": None if self.phase is None else [round(v, 2) for v in self.phase],
                "trusted": self.trusted, "why": self.reason}


@functools.lru_cache(maxsize=1)
def _free_mask() -> np.ndarray:
    """Half-size boolean map: True where the frame shows town (inside the search band, clear of the HUD)."""
    m = np.ones((1280, 720), np.uint8)
    for bx, by, bw, bh in UI_BLOCKS:
        m[by:by + bh, bx:bx + bw] = 0
    m[:SEARCH_Y[0]] = 0
    m[SEARCH_Y[1]:] = 0
    return m[::2, ::2] > 0


def overlap_ncc(a: np.ndarray, b: np.ndarray, dx: float, dy: float) -> tuple[float, float]:
    """(correlation, overlap share): the zero-mean normalised correlation of the town pixels that `a` and `b`
    share once the content shift (dx, dy) is undone. About 1 for a right shift, near 0 for a wrong one."""
    half = lambda im: cv2.resize(_gray(im), (360, 640), interpolation=cv2.INTER_AREA).astype(np.float32)  # noqa: E731
    ga, gb = half(a), half(b)
    sx, sy = int(round(dx / 2)), int(round(dy / 2))
    h, w = ga.shape
    x0, x1, y0, y1 = max(0, -sx), min(w, w - sx), max(0, -sy), min(h, h - sy)
    free = _free_mask()
    if x1 - x0 < 8 or y1 - y0 < 8:
        return 0.0, 0.0
    m = free[y0:y1, x0:x1] & free[y0 + sy:y1 + sy, x0 + sx:x1 + sx]
    share = float(m.sum()) / float(free.sum())
    if m.sum() < 200:
        return 0.0, share
    va = ga[y0:y1, x0:x1][m]
    vb = gb[y0 + sy:y1 + sy, x0 + sx:x1 + sx][m]
    va, vb = va - va.mean(), vb - vb.mean()
    d = float(np.sqrt((va * va).sum() * (vb * vb).sum()))
    return (float((va * vb).sum() / d) if d > 1e-6 else 0.0), share


def _phase(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float] | None:
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    try:
        ga = _gray(a)[y0:y1, x0:x1].astype(np.float32)
        gb = _gray(b)[y0:y1, x0:x1].astype(np.float32)
        (sx, sy), response = cv2.phaseCorrelate(ga, gb, cv2.createHanningWindow(ga.shape[::-1], cv2.CV_32F))
        return float(sx), float(sy), float(response)
    except cv2.error:
        return None


def register(a: np.ndarray, b: np.ndarray) -> Registration:
    """Measure the content shift from `a` to `b` and decide whether to believe it.

    1. Frames that are the same picture (almost no differing pixels) are "no movement", trusted.
    2. Otherwise the patch vote must be confident, the overlap must still be the same picture once the shift
       is undone (`overlap_ncc`), and a confident phase correlation must agree with the vote. A zero shift on frames that are not identical is held to a much higher bar: the
       first live run accepted (0, 0) on views that had really moved, because the patches matched static content.
    Anything else is untrusted: the caller treats the camera as lost, never as "the edge of the town"."""
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    ca = cv2.cvtColor(a[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY).astype(np.int16)
    cb = cv2.cvtColor(b[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY).astype(np.int16)
    differing = float((np.abs(ca - cb) > SETTLE_PIXEL_DELTA).mean())
    if differing <= IDENTICAL_FRACTION:
        return Registration(0.0, 0.0, 1.0, 1.0, differing, None, True, "identical frames: no movement")
    dx, dy, conf = measure_shift(a, b)
    phase = _phase(a, b)
    if conf < MIN_CONFIDENCE:
        return Registration(dx, dy, conf, 0.0, differing, phase, False,
                            f"no common content (confidence {conf:.2f})")
    ncc, share = overlap_ncc(a, b, dx, dy)
    zero = abs(dx) <= SETTLE_SHIFT_PX and abs(dy) <= SETTLE_SHIFT_PX
    if share < MIN_OVERLAP_FRACTION:
        return Registration(dx, dy, conf, ncc, differing, phase, False, f"overlap too small ({share:.2f})")
    if ncc < (ZERO_SHIFT_NCC if zero else MIN_OVERLAP_NCC):
        why = "zero shift but the views differ" if zero else "the overlap does not agree with the shift"
        return Registration(dx, dy, conf, ncc, differing, phase, False, f"{why} (correlation {ncc:.2f})")
    if phase is not None and phase[2] >= 0.5 and max(abs(phase[0] - dx), abs(phase[1] - dy)) > PHASE_AGREE_PX:
        return Registration(dx, dy, conf, ncc, differing, phase, False,
                            f"phase correlation disagrees ({phase[0]:.0f}, {phase[1]:.0f}) vs ({dx:.0f}, {dy:.0f})")
    return Registration(dx, dy, conf, ncc, differing, phase, True, "ok")


# ---------------------------------------------------------------- the camera
@dataclass
class MoveResult:
    moved: tuple[float, float]  # camera displacement actually achieved (measured)
    drags: int
    reached: bool  # within MOVE_TOLERANCE_PX of the request
    blocked: bool = False  # the view stopped moving (the edge of the town) before the request was met


@dataclass
class ScrollResult:
    name: str
    ok: bool
    message: str = ""
    moved: MoveResult | None = None


@dataclass
class Recovery:
    recovered: bool  # the camera is back at the start view (tracked, and checked against the first frame if possible)
    message: str
    drags: int = 0
    verified: bool = False  # the final view was matched against the first frame of the run


@dataclass
class CityCamera:
    """Keeps the last frame, the drag count, the measured camera displacement and the learned drag gain.

    `net` is the camera displacement since the FIRST frame of the run (the start view): the sum of the measured
    moves. `exact` is False once a drag could not be measured (then `net` is only an estimate and `recover`
    must find the way back by looking)."""
    ctx: Context
    max_drags: int | None = None  # None = only the gate's own limits
    stamp: str = ""
    debug_frames: int = DEBUG_FRAMES  # the frames of the first N drags are saved to the shots dir
    frame: Frame | None = None
    drags: int = 0
    pos: tuple[float, float] | None = None  # camera offset from the corner; None until known
    home: tuple[float, float] | None = None  # offset of the view the run started from (after go_to_corner)
    gain: list = field(default_factory=lambda: [1.0, 1.0])  # view movement per commanded px, per axis
    cal: list = field(default_factory=lambda: [False, False])  # gain measured (not just assumed), per axis
    net: list = field(default_factory=lambda: [0.0, 0.0])
    exact: bool = True
    start_frame: Frame | None = None
    trail: list = field(default_factory=list)  # (frame, net) of the last few measured views
    corner_ref: tuple | None = None  # (frame, net) of the corner view, once reached
    lost_cmd: tuple | None = None  # the commanded (dx, dy) of the drag whose movement is unknown, if any
    events: list = field(default_factory=list)  # one JSON-able dict per drag
    _saved: tuple | None = None  # (frame id, file name) of the last debug frame written

    # ------------------------------------------------------------ looking
    def look(self) -> Frame:
        """A fresh frame; refuses (NotHome) when it is not the plain city."""
        frame = self.ctx.device.screenshot()
        self._require_home(frame)
        self.frame = frame
        if self.start_frame is None:
            self.start_frame = frame
        return frame

    @staticmethod
    def _require_home(frame: Frame) -> None:
        screen = screens.identify(frame)
        if screen is not Screen.HOME:
            raise NotHome(f"the camera needs the plain city; the screen is {screen.name}")

    def _rested_frame(self, before: Frame, reason: str) -> tuple[Frame, dict]:
        """Frames until SETTLE_AGREE pairs in a row show the same view (the drag's glide has ended). While the
        frames still look like `before` the view may simply not have started to move (the game lags behind the
        input), so agreement is not counted until START_WAIT_FRAMES frames have passed. Bounded by
        SETTLE_MAX_FRAMES and SETTLE_MAX_S; a view that never rests raises CameraNotSettled."""
        t0 = time.monotonic()
        prev = self.ctx.device.screenshot()
        frames, agree = 1, 0
        while True:
            if frames >= SETTLE_MAX_FRAMES or time.monotonic() - t0 > SETTLE_MAX_S:
                self._save_shot(prev, "unsettled")
                raise CameraNotSettled(f"the view did not come to rest after {frames} frames ({reason})")
            self.ctx.sleep(SETTLE_PAUSE_S)
            cur = self.ctx.device.screenshot()
            frames += 1
            if frames_settled(prev.image, cur.image):
                unmoved = frames <= START_WAIT_FRAMES and frames_settled(before.image, cur.image)
                agree = 0 if unmoved else agree + 1
                if agree >= SETTLE_AGREE:
                    break
            else:
                agree = 0
            prev = cur
        self._require_home(cur)
        self.frame = cur
        return cur, {"frames": frames, "seconds": round(time.monotonic() - t0, 1)}

    def _save_shot(self, frame: Frame, what: str) -> str | None:
        try:
            d = Path(self.ctx.config.shots_dir)
            d.mkdir(parents=True, exist_ok=True)
            name = f"camera-{self.stamp or 'x'}-{what}-{self.drags:02d}.png"
            cv2.imwrite(str(d / name), frame.image)
            return name
        except Exception:  # noqa: BLE001 - a failed debug shot must not hide the real error
            log.exception("could not save the camera debug shot")
            return None

    def _debug_frame(self, frame: Frame, label: str, index: int) -> str | None:
        """Save a frame of drag number `index` (the first `debug_frames` drags only); returns the file name.
        The "before" frame of a drag is the "after" frame of the previous one and is not written twice."""
        if index > self.debug_frames:
            return None
        if self._saved is not None and self._saved[0] == frame.id:
            return self._saved[1]
        try:
            d = Path(self.ctx.config.shots_dir)
            d.mkdir(parents=True, exist_ok=True)
            name = f"camera-{self.stamp or 'x'}-d{index:02d}-{label}.png"
            cv2.imwrite(str(d / name), frame.image)
            self._saved = (frame.id, name)
            return name
        except Exception:  # noqa: BLE001
            log.exception("could not save a camera debug frame")
            return None

    # ------------------------------------------------------------ dragging
    def drags_left(self) -> int | None:
        return None if self.max_drags is None else self.max_drags - self.drags

    def reserve_after(self, dx: float, dy: float) -> int:
        """Drags to keep back for recovery if the view is dragged by (dx, dy): the way back to the start view."""
        return self.drags_needed(self.net[0] + dx * self.gain[0], self.net[1] + dy * self.gain[1]) + RECOVERY_EXTRA

    def displaced(self) -> bool:
        """True when the camera may be away from the start view (moved, and not known to be back)."""
        return self.drags > 0 and not self._at_start()

    def _at_start(self) -> bool:
        return self.exact and max(abs(self.net[0]), abs(self.net[1])) <= RECOVER_TOL_PX

    def drag(self, dx: int, dy: int, reason: str, *, recovery: bool = False) -> tuple[tuple[float, float], float]:
        """One city drag (view moves by about (dx, dy)), then the rested frame. Returns the MEASURED camera
        displacement and the registration confidence.

        Raises DragCapReached (normal drags also keep the drags recovery will need), NotHome, CameraNotSettled,
        CameraLost (the move could not be measured trustworthily), CameraOvershoot (it moved far more than
        commanded; the measured position is kept) or whatever navigation.pan raises (refusal, DryRunStop)."""
        left = self.drags_left()
        if left is not None:
            reserve = 0 if recovery else self.reserve_after(dx, dy)
            if left - 1 - reserve < 0:
                raise DragCapReached(f"drag cap {self.max_drags} reached ({self.drags} used"
                                     f"{'' if recovery else f', {reserve} kept for recovery'})")
        index = self.drags + 1
        drift: dict = {}
        before = self._fresh_before(drift)
        navigation.pan(self.ctx, dx, dy, reason)
        self.drags += 1
        expected = (dx * self.gain[0], dy * self.gain[1])
        ev = {"index": index, "reason": reason, "commanded": [dx, dy], "recovery": recovery,
              "before": self._debug_frame(before, "before", index)}
        if drift:
            ev["drift_before"] = drift
        self.events.append(ev)
        try:
            after, info = self._rested_frame(before, reason)
        except CameraError as e:
            self._estimate(expected)
            self.lost_cmd = (dx, dy)
            ev.update(verdict=type(e).__name__, net=[round(v) for v in self.net], exact=self.exact)
            raise
        ev.update(info, after=self._debug_frame(after, "after", index))
        reg = register(before.image, after.image)
        ev.update(reg.as_dict())
        if not reg.trusted:
            self._estimate(expected)
            self.lost_cmd = (dx, dy)
            ev.update(verdict="lost", net=[round(v) for v in self.net], exact=False)
            self._save_shot(after, "lost")
            log.warning("camera drag (%d, %d): LOST, %s (%s)", dx, dy, reg.reason, reason)
            raise CameraLost(f"could not measure how far the view moved: {reg.reason}")
        moved = reg.moved
        overshoot = self._implausible((dx, dy), moved)
        self._learn((dx, dy), moved)
        self._apply(after, moved)
        ev.update(verdict="overshoot" if overshoot else "ok", moved=[round(v, 1) for v in moved],
                  net=[round(v) for v in self.net], exact=self.exact)
        log.info("camera drag (%d, %d) -> moved (%.0f, %.0f) conf %.2f ncc %.2f (%s)",
                 dx, dy, *moved, reg.confidence, reg.ncc, reason)
        if overshoot:
            raise CameraOvershoot(f"drag ({dx}, {dy}) moved the view ({moved[0]:.0f}, {moved[1]:.0f}): {overshoot}")
        return moved, reg.confidence

    def _fresh_before(self, drift: dict) -> Frame:
        """The frame a drag starts from: taken now, never reused. If the view has moved since the last rested
        frame (a glide that outlived the settle wait, a game that lagged), that movement is measured and added
        to `net` first; if it cannot be measured the camera is lost."""
        if self.frame is None:
            return self.look()
        last_id = self.frame.id
        cur = self.ctx.device.screenshot()
        if frames_settled(self.frame.image, cur.image):
            self._require_home(cur)
            self.frame = cur
            if self._saved is not None and self._saved[0] == last_id:  # the same view as the saved "after" frame
                self._saved = (cur.id, self._saved[1])
            return cur
        last = self.frame
        rested, info = self._rested_frame(last, "the view moved on its own")
        reg = register(last.image, rested.image)
        drift.update(reg.as_dict(), frames=info["frames"])
        log.warning("camera: the view moved by itself before the next drag: %s", reg.as_dict())
        if not reg.trusted:
            self.exact, self.pos = False, None
            self._save_shot(rested, "lost-drift")
            raise CameraLost(f"the view moved on its own and could not be measured: {reg.reason}")
        self._apply(rested, reg.moved)
        return rested

    def _apply(self, frame: Frame, moved: tuple[float, float]) -> None:
        """Add a measured camera displacement to `net` and `pos`, and remember the view."""
        self.net[0] += moved[0]
        self.net[1] += moved[1]
        if self.pos is not None:
            self.pos = (self.pos[0] + moved[0], self.pos[1] + moved[1])
        if self.exact:
            self.trail = (self.trail + [(frame, tuple(self.net))])[-3:]

    def _estimate(self, expected: tuple[float, float]) -> None:
        """A drag was sent but its movement is unknown: assume the commanded one, and stop trusting `net`."""
        self.net[0] += expected[0]
        self.net[1] += expected[1]
        self.exact = False
        self.pos = None

    def _implausible(self, cmd: tuple[int, int], moved: tuple[float, float]) -> str:
        """Why a measured move is not believable as the result of this drag (empty string when it is)."""
        for i, axis in enumerate("xy"):
            factor = OVERSHOOT_FACTOR if self.cal[i] else OVERSHOOT_UNCALIBRATED
            limit = factor * abs(cmd[i]) * self.gain[i] + OVERSHOOT_SLACK_PX
            if abs(moved[i]) > limit:
                return f"{axis} moved {abs(moved[i]):.0f} px, more than {factor:g}x the commanded {abs(cmd[i])}"
            if cmd[i] * moved[i] < 0 and abs(moved[i]) > OVERSHOOT_SLACK_PX:
                return f"{axis} moved against the drag"
        return ""

    def _learn(self, cmd: tuple[int, int], moved: tuple[float, float]) -> None:
        """Update the movement-per-commanded-pixel estimate from a drag that actually moved. The first measurement
        of an axis replaces the assumed 1.0; later ones are blended."""
        for i in (0, 1):
            if abs(cmd[i]) < R.CITY_PAN_MIN or moved[i] * cmd[i] <= 0 or abs(moved[i]) < 20:
                continue
            measured = moved[i] / cmd[i]
            if not self.cal[i]:
                self.gain[i], self.cal[i] = max(GAIN_RANGE[0], min(GAIN_RANGE[1], measured)), True
            elif abs(moved[i]) >= 0.5 * abs(cmd[i]) * self.gain[i]:
                self.gain[i] = max(GAIN_RANGE[0], min(GAIN_RANGE[1], 0.5 * self.gain[i] + 0.5 * measured))

    # ------------------------------------------------------------ the corner
    def go_to_corner(self, max_steps: int = CORNER_MAX_STEPS) -> None:
        """Drag toward the top-left corner until two drags in a row do not move the view.

        Top-left because the existing town sweep (citymap_capture) already walks to it, so the two share
        one idea of "the corner", and a clamped drag there leaves the first screen of the town in view
        for the survey. The map clamps hard at its edge, so the position afterwards is the same every
        time. The first drag is a small calibration drag (CALIB_PX), the rest are DRAG_PX; every drag is
        measured and none is believed unless the registration is trustworthy, so "the view did not move"
        (the edge) never comes from a lost measurement. Fails safe: not at rest after max_steps drags -> a
        screenshot is saved and CameraNotSettled is raised; a lost or overshooting drag raises
        CameraLost / CameraOvershoot; no more drags are sent.
        """
        total = [0.0, 0.0]
        still = 0
        self.look()
        for step in range(max_steps):
            n = CALIB_PX if (step == 0 and not all(self.cal)) else DRAG_PX
            moved, _ = self.drag(-n, -n, "city camera: to the top-left corner")
            total[0] += moved[0]
            total[1] += moved[1]
            still = still + 1 if max(abs(moved[0]), abs(moved[1])) < CORNER_EPS_PX else 0
            if still >= 2:
                self.pos = (0.0, 0.0)
                self.home = (-total[0], -total[1])  # the start view, as an offset from the corner
                self.corner_ref = (self.frame, tuple(self.net))
                return
        self._save_shot(self.frame, "no-corner")
        raise CameraNotSettled(f"the top-left corner was not reached in {max_steps} drags")

    # ------------------------------------------------------------ calibrated moves
    def drags_needed(self, dx: float, dy: float) -> int:
        """Drags to cover (dx, dy) at a cautious 90% of DRAG_PX (times the learned gain), plus one correction."""
        n = max(abs(dx) / (DRAG_PX * self.gain[0]), abs(dy) / (DRAG_PX * self.gain[1])) / 0.9
        return math.ceil(n) + 1

    def _command_for(self, rem: tuple[float, float], cap: int = DRAG_PX) -> tuple[int, int]:
        cmd = [int(max(-cap, min(cap, round(rem[i] / self.gain[i])))) for i in (0, 1)]
        if max(abs(cmd[0]), abs(cmd[1])) < R.CITY_PAN_MIN:  # the longer axis must read as a drag
            i = 0 if abs(rem[0] / self.gain[0]) >= abs(rem[1] / self.gain[1]) else 1
            cmd[i] = R.CITY_PAN_MIN if rem[i] > 0 else -R.CITY_PAN_MIN
        return cmd[0], cmd[1]

    def move_by(self, dx: float, dy: float, *, tolerance: int = MOVE_TOLERANCE_PX,
                max_corrections: int = MOVE_MAX_CORRECTIONS) -> MoveResult:
        """Move the camera by (dx, dy) (x right, y down) in drags of at most DRAG_PX per axis.

        After every drag the real displacement is measured and the rest is re-planned with the movement
        gain learned so far, so a short or long drag is corrected by a further one (at most
        `max_corrections` beyond the planned drags). A drag cannot be shorter than `CITY_PAN_MIN`, so the
        best precision is half of that (the default tolerance). A drag that moves nothing along the
        requested axes means the edge of the town: the result is `blocked`, not an error.
        """
        goal = (float(dx), float(dy))
        done = [0.0, 0.0]
        used = 0
        wanted = [i for i in (0, 1) if abs(goal[i]) > tolerance]  # the axes whose gain matters here
        calibrated = all(self.cal[i] for i in wanted)
        bound = self.drags_needed(dx, dy) - 1 + max_corrections
        while used < bound:
            rem = (goal[0] - done[0], goal[1] - done[1])
            if max(abs(rem[0]), abs(rem[1])) <= tolerance:
                return MoveResult((done[0], done[1]), used, True)
            cmd = self._command_for(rem, DRAG_PX if calibrated else CALIB_PX)
            gain_before = list(self.gain)
            moved, _ = self.drag(cmd[0], cmd[1], "city camera: move")
            used += 1
            done[0] += moved[0]
            done[1] += moved[1]
            expected = [abs(c) * g for c, g in zip(cmd, gain_before)]
            if all(abs(moved[i]) < EDGE_FRACTION * expected[i] for i in (0, 1) if abs(cmd[i]) >= 40):
                return MoveResult((done[0], done[1]), used, False, blocked=True)
            if not calibrated and all(self.cal[i] for i in wanted):  # the gain is known now: re-plan the drags
                calibrated = True
                rem = (goal[0] - done[0], goal[1] - done[1])
                bound = used + self.drags_needed(*rem) - 1 + max_corrections
        rem = (goal[0] - done[0], goal[1] - done[1])
        return MoveResult((done[0], done[1]), used, max(abs(rem[0]), abs(rem[1])) <= tolerance)

    # ------------------------------------------------------------ recovery
    def _locate(self, frame: Frame):
        """Where `frame` is relative to the start view, by registering it against the frames whose position is
        known (the first frame, the corner view, the last measured views). Returns (net, reference name) or None."""
        refs = [("start", self.start_frame, (0.0, 0.0))]
        if self.corner_ref is not None:
            refs.append(("corner", *self.corner_ref))
        refs += [("trail", f, n) for f, n in reversed(self.trail)]
        for name, ref, ref_net in refs:
            if ref is None or ref is frame:
                continue
            reg = register(ref.image, frame.image)
            if reg.trusted:
                m = reg.moved
                return (ref_net[0] + m[0], ref_net[1] + m[1]), name
        return None

    def _relocate(self, frame: Frame) -> str | None:
        found = self._locate(frame)
        if found is None:
            return None
        self.net[0], self.net[1] = found[0]
        self.exact = True
        if self.corner_ref is not None and found[1] != "start":
            self.trail = (self.trail + [(frame, tuple(self.net))])[-3:]
        return found[1]

    def recover(self) -> Recovery:
        """Best effort, drags only: bring the camera back to the start view of the run.

        (a) The net displacement is known (every drag was measured): reverse it in small verified drags.
        (b) The position was lost: look for the first frame, the corner view or a recent measured view in what is
        on screen; failing that, reverse the estimated displacement, and as a last resort drag to the corner and
        from there by the known offset of the start view. It uses the drags the run kept back for it. It never
        taps; a refusal (not on the city, STOP, cap) ends it. Returns what happened; never raises (except for
        a dry run)."""
        if self.drags == 0 or self._at_start():
            return Recovery(True, "the camera is at the start view", 0, self.drags == 0 or self.exact)
        first = self.drags
        log.warning("city camera: recovering the view (net displacement %.0f, %.0f, measured: %s)",
                    self.net[0], self.net[1], self.exact)
        try:
            return self._recover(first)
        except DryRunStop:
            raise
        except Exception as e:  # noqa: BLE001 - recovery reports, it does not raise
            log.exception("city camera: recovery stopped")
            return Recovery(False, f"recovery stopped: {type(e).__name__}: {e}", self.drags - first)

    def _verified(self) -> bool:
        if self.frame is None or self.start_frame is None:
            return False
        reg = register(self.start_frame.image, self.frame.image)
        return reg.trusted and max(abs(reg.dx), abs(reg.dy)) <= RECOVER_TOL_PX

    def _walk_to_start(self) -> str:
        """Drag toward the start view until near it. Returns '' (arrived) or why it stopped."""
        for _ in range(RECOVERY_MAX_STEPS):
            if self._at_start():
                return ""
            cmd = self._command_for((-self.net[0], -self.net[1]))
            try:
                self.drag(cmd[0], cmd[1], "city camera: recovery", recovery=True)
            except CameraOvershoot:
                pass  # measured: net is right, the next step corrects it
            except CameraLost as e:
                if self._relocate(self.frame) is None:
                    return f"lost again: {e}"
                continue
            except CameraError as e:
                return f"{type(e).__name__}: {e}"
            self._relocate(self.frame)  # a look at the first frame corrects any drift of the tracking
        return f"not back after {RECOVERY_MAX_STEPS} drags"

    def _search_back(self) -> str | None:
        """The view moved by an unknown amount along the last drag: drag back along it in small steps and look
        for a frame whose position is known after each one. Returns the reference found, or None."""
        dx, dy = self.lost_cmd
        scale = DRAG_PX / max(abs(dx), abs(dy), 1)
        cmd = (-int(round(dx * scale)), -int(round(dy * scale)))
        if max(abs(cmd[0]), abs(cmd[1])) < R.CITY_PAN_MIN:
            return None
        for _ in range(SEARCH_STEPS):
            try:
                self.drag(cmd[0], cmd[1], "city camera: recovery, search back", recovery=True)
            except CameraOvershoot:
                pass
            except CameraLost:
                pass  # the frames did not overlap: keep looking, from the frame just taken
            except CameraError:
                return None
            found = self._relocate(self.frame)
            if found:
                return found
        return None

    def _recover(self, first: int) -> Recovery:
        frame = self.look()
        where = self._relocate(frame)
        if where:
            log.info("city camera: recognised the view against the %s frame: net (%.0f, %.0f)", where, *self.net)
        if not self.exact and not where and self.lost_cmd is not None:
            found = self._search_back()
            if found:
                log.info("city camera: found a known view again (%s) after the search", found)
        if self.exact or self.home is None:  # a guess of the position is only worth walking with when nothing else is
            why = self._walk_to_start()
            if not why and self._at_start():
                return self._done(first)
        else:
            why = "the position is unknown"
        log.warning("city camera: recovery by the displacement did not work (%s); trying the corner", why)
        if self.home is None:
            return Recovery(False, f"{why or 'not back'}; the start view's offset from the corner is not known",
                            self.drags - first)
        corner = self._to_corner()  # the corner, then back by the known offset of the start view
        if corner:
            return Recovery(False, f"{why or 'not back'}; corner: {corner}", self.drags - first)
        self.net[0], self.net[1] = -self.home[0], -self.home[1]
        self.exact = True
        why2 = self._walk_to_start()
        if not why2 and self._at_start():
            return self._done(first)
        return Recovery(False, f"{why or 'not back'}; from the corner: {why2 or 'not back'}", self.drags - first)

    def _to_corner(self) -> str:
        """Recovery drags toward the top-left corner until two in a row do not move the view. '' or why not."""
        still = 0
        for _ in range(CORNER_MAX_STEPS):
            try:
                moved, _ = self.drag(-DRAG_PX, -DRAG_PX, "city camera: recovery to the corner", recovery=True)
            except CameraOvershoot:
                still = 0
                continue
            except CameraError as e:
                return f"{type(e).__name__}: {e}"
            still = still + 1 if max(abs(moved[0]), abs(moved[1])) < CORNER_EPS_PX else 0
            if still >= 2:
                return ""
        return "the corner was not reached"

    def _done(self, first: int) -> Recovery:
        verified = self._verified()
        return Recovery(True, "back at the start view" + (" (checked against the first frame)" if verified
                                                           else " (tracked)"), self.drags - first, verified)

    # ------------------------------------------------------------ named targets
    def scroll_to(self, name: str, offsets_path: Path | None = None) -> ScrollResult:
        """Bring the named target on screen: to the corner (if the position is unknown), then the
        target's offset. A missing offsets file or name is a quiet skip (nothing is dragged)."""
        offsets, why = load_offsets(self._offsets_path(offsets_path))
        if offsets is None:
            return ScrollResult(name, False, why)
        if name not in offsets:
            return ScrollResult(name, False, f"no offset for {name!r} in the private offsets file")
        if self.pos is None:
            self.go_to_corner()
        want = offsets[name]
        res = self.move_by(want[0] - self.pos[0], want[1] - self.pos[1])
        return ScrollResult(name, res.reached or res.blocked, "" if res.reached else
                            "stopped short (edge of the town or out of corrections)", res)

    def _offsets_path(self, path: Path | None) -> Path:
        return Path(path) if path else Path(self.ctx.config.root) / "private" / "city_offsets.yml"


def load_offsets(path: Path) -> tuple[dict[str, tuple[int, int]] | None, str]:
    """Named camera offsets from the corner, from an UNTRACKED private file (private/ is git-ignored):

        targets:
          <name>: [x, y]      # camera offset from the corner view, native px, >= 0

    Returns (offsets, "") or (None, reason): a missing or unreadable file is a quiet skip, not a crash."""
    path = Path(path)
    if not path.is_file():
        return None, f"no private offsets file ({path.name}); nothing to scroll to"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        out = {str(k): (int(v[0]), int(v[1])) for k, v in (raw.get("targets") or {}).items()}
    except Exception as e:  # noqa: BLE001 - any malformed file is a skip with the reason
        return None, f"could not read {path.name}: {type(e).__name__}: {e}"
    return out, ""


# ---------------------------------------------------------------- thin functions
def go_to_corner(ctx: Context, *, max_drags: int | None = None) -> CityCamera:
    cam = CityCamera(ctx, max_drags=max_drags)
    cam.go_to_corner()
    return cam


def move_by(ctx: Context, dx: float, dy: float, *, max_drags: int | None = None) -> MoveResult:
    return CityCamera(ctx, max_drags=max_drags).move_by(dx, dy)


def scroll_to(ctx: Context, name: str, offsets_path: Path | None = None) -> ScrollResult:
    return CityCamera(ctx).scroll_to(name, offsets_path)


def write_json(path: Path, data: dict) -> None:
    Path(path).write_text(json.dumps(data, indent=1), encoding="utf-8")
