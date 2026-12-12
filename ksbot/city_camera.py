"""City camera: reach any part of the town by dragging to a known corner first.

The city view can be dragged, and the map clamps at its edge. So a few max-length drags toward the
top-left leave the camera at a position that is KNOWN (the corner), and from there a named target is
a fixed offset away (docs/CITY_CAMERA.md). Everything here only looks and drags: it never taps.

Safety: every drag goes through navigation.pan -> TapGate.pan, the one approved city drag (plain city
screen only, at most CITY_PAN_MAX per axis, both ends inside regions.CITY_PAN_SAFE, tap budget plus the
per-cycle swipe cap, STOP honoured, dry-run sends nothing). This module adds no gesture of its own.

Coordinates. A *camera offset* is how far the camera is from the corner view, in native pixels: x grows
to the right and y downwards, so the corner is (0, 0) and everything else is >= 0. Dragging "the view"
by (dx, dy) (the sign convention of TapGate.pan) moves the camera offset by about (dx, dy). The content
on screen moves the opposite way: `measure_shift(a, b)` returns how far the content moved from frame a
to frame b, so the camera displacement between the two frames is its negative.
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
import yaml

from ksbot import navigation, regions as R, screens
from ksbot.model import Frame
from ksbot.navigation import NavigationError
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
SETTLE_TRIES = 4  # extra frames to wait for the view to stop gliding after a drag
SETTLE_PAUSE_S = 0.5
MIN_CONFIDENCE = 0.5
CORNER_EPS_PX = 4.0  # a drag toward the corner that moves the view less than this did not move it
CORNER_MAX_STEPS = 12
MOVE_TOLERANCE_PX = R.CITY_PAN_MIN // 2  # a drag cannot be shorter than CITY_PAN_MIN, so this is the best precision
MOVE_MAX_CORRECTIONS = 3
EDGE_FRACTION = 0.3  # moved less than this share of the expected movement = the edge of the town


class CameraError(NavigationError):
    """The camera could not be placed or moved; the caller skips (never retries blindly)."""


class NotHome(CameraError):
    """The screen is not the plain city."""


class CameraNotSettled(CameraError):
    """The view never came to rest (or the corner was never reached) within the step limit."""


class DragCapReached(CameraError):
    """The caller's drag cap for this run is used up."""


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
class CityCamera:
    """Keeps the last frame, the drag count, the measured camera offset and the learned drag gain."""
    ctx: Context
    max_drags: int | None = None  # None = only the gate's own limits
    stamp: str = ""
    frame: Frame | None = None
    drags: int = 0
    pos: tuple[float, float] | None = None  # camera offset from the corner; None until known
    home: tuple[float, float] | None = None  # offset of the view the run started from (after go_to_corner)
    gain: list = field(default_factory=lambda: [1.0, 1.0])  # view movement per commanded px, per axis

    # ------------------------------------------------------------ looking
    def look(self) -> Frame:
        """A fresh frame; refuses (NotHome) when it is not the plain city."""
        frame = self.ctx.device.screenshot()
        screen = screens.identify(frame)
        if screen is not Screen.HOME:
            raise NotHome(f"the camera needs the plain city; the screen is {screen.name}")
        self.frame = frame
        return frame

    def _rested_frame(self, reason: str) -> Frame:
        """Take frames until two in a row show the same view (the drag's glide has ended)."""
        prev = self.look()
        for _ in range(SETTLE_TRIES):
            self.ctx.sleep(SETTLE_PAUSE_S)
            cur = self.look()
            if frames_settled(prev.image, cur.image):
                return cur
            prev = cur
        self._save_shot(prev, "unsettled")
        raise CameraNotSettled(f"the view did not come to rest after {SETTLE_TRIES} frames ({reason})")

    def _save_shot(self, frame: Frame, what: str) -> None:
        try:
            d = Path(self.ctx.config.shots_dir)
            d.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(d / f"camera-{self.stamp or 'x'}-{what}-{self.drags:02d}.png"), frame.image)
        except Exception:  # noqa: BLE001 - a failed debug shot must not hide the real error
            log.exception("could not save the camera debug shot")

    # ------------------------------------------------------------ dragging
    def drags_left(self) -> int | None:
        return None if self.max_drags is None else self.max_drags - self.drags

    def drag(self, dx: int, dy: int, reason: str) -> tuple[tuple[float, float], float]:
        """One city drag (view moves by about (dx, dy)), then the rested frame. Returns the MEASURED camera
        displacement and the registration confidence. Raises DragCapReached, NotHome, CameraError (the
        movement could not be measured) or whatever navigation.pan raises (refusal, DryRunStop)."""
        if self.drags_left() is not None and self.drags_left() <= 0:
            raise DragCapReached(f"drag cap {self.max_drags} reached")
        if self.frame is None:
            self.look()
        before = self.frame
        navigation.pan(self.ctx, dx, dy, reason)
        self.drags += 1
        after = self._rested_frame(reason)
        sx, sy, conf = measure_shift(before.image, after.image)
        if conf < MIN_CONFIDENCE:
            self._save_shot(after, "lost")
            raise CameraError("could not measure how far the view moved (frames do not overlap)")
        moved = (-sx, -sy)
        if self.pos is not None:
            self.pos = (self.pos[0] + moved[0], self.pos[1] + moved[1])
        log.info("camera drag (%d, %d) -> moved (%.0f, %.0f) conf %.2f (%s)", dx, dy, *moved, conf, reason)
        return moved, conf

    def _learn(self, cmd: tuple[int, int], moved: tuple[float, float]) -> None:
        """Update the movement-per-commanded-pixel estimate from a long drag that actually moved."""
        for i in (0, 1):
            if abs(cmd[i]) >= 100 and abs(moved[i]) >= 0.5 * abs(cmd[i]) * self.gain[i] \
                    and moved[i] * cmd[i] > 0:
                self.gain[i] = max(0.3, min(1.5, 0.5 * self.gain[i] + 0.5 * moved[i] / cmd[i]))

    # ------------------------------------------------------------ the corner
    def go_to_corner(self, max_steps: int = CORNER_MAX_STEPS) -> None:
        """Drag toward the top-left corner until two drags in a row do not move the view.

        Top-left because the existing town sweep (citymap_capture) already walks to it, so the two share
        one idea of "the corner", and a clamped drag there leaves the first screen of the town in view
        for the survey. The map clamps hard at its edge, so the position afterwards is the same every
        time. Fails safe: never at rest after max_steps drags -> a screenshot is saved and CameraNotSettled
        is raised (the caller skips); no more drags are sent.
        """
        total = [0.0, 0.0]
        still = 0
        self.look()
        for _ in range(max_steps):
            cmd = (-R.CITY_PAN_MAX, -R.CITY_PAN_MAX)
            moved, _ = self.drag(*cmd, "city camera: to the top-left corner")
            total[0] += moved[0]
            total[1] += moved[1]
            self._learn(cmd, moved)
            still = still + 1 if max(abs(moved[0]), abs(moved[1])) < CORNER_EPS_PX else 0
            if still >= 2:
                self.pos = (0.0, 0.0)
                self.home = (-total[0], -total[1])  # the start view, as an offset from the corner
                return
        self._save_shot(self.frame, "no-corner")
        raise CameraNotSettled(f"the top-left corner was not reached in {max_steps} drags")

    # ------------------------------------------------------------ calibrated moves
    def drags_needed(self, dx: float, dy: float) -> int:
        """Drags to cover (dx, dy) at a cautious 80% of the longest allowed drag, plus one correction."""
        return math.ceil(max(abs(dx), abs(dy)) / (R.CITY_PAN_MAX * 0.8)) + 1

    def move_by(self, dx: float, dy: float, *, tolerance: int = MOVE_TOLERANCE_PX,
                max_corrections: int = MOVE_MAX_CORRECTIONS) -> MoveResult:
        """Move the camera by (dx, dy) (x right, y down) in drags of at most CITY_PAN_MAX per axis.

        After every drag the real displacement is measured and the rest is re-planned with the movement
        gain learned so far, so a short or long drag is corrected by a further one (at most
        `max_corrections` beyond the planned drags). A drag cannot be shorter than CITY_PAN_MIN, so the
        best precision is half of that (the default tolerance). A drag that moves nothing along the
        requested axes means the edge of the town: the result is `blocked`, not an error.
        """
        goal = (float(dx), float(dy))
        done = [0.0, 0.0]
        planned = math.ceil(max(abs(dx), abs(dy)) / R.CITY_PAN_MAX)
        used = 0
        for _ in range(planned + max_corrections):
            rem = (goal[0] - done[0], goal[1] - done[1])
            if max(abs(rem[0]), abs(rem[1])) <= tolerance:
                return MoveResult((done[0], done[1]), used, True)
            cmd = [int(max(-R.CITY_PAN_MAX, min(R.CITY_PAN_MAX, round(rem[i] / self.gain[i]))))
                   for i in (0, 1)]
            if max(abs(cmd[0]), abs(cmd[1])) < R.CITY_PAN_MIN:  # the longer axis must read as a drag
                i = 0 if abs(cmd[0]) >= abs(cmd[1]) else 1
                cmd[i] = R.CITY_PAN_MIN if rem[i] > 0 else -R.CITY_PAN_MIN
            moved, _ = self.drag(cmd[0], cmd[1], "city camera: move")
            used += 1
            done[0] += moved[0]
            done[1] += moved[1]
            expected = [abs(c) * g for c, g in zip(cmd, self.gain)]
            if all(abs(moved[i]) < EDGE_FRACTION * expected[i] for i in (0, 1) if abs(cmd[i]) >= 40):
                return MoveResult((done[0], done[1]), used, False, blocked=True)
            self._learn((cmd[0], cmd[1]), moved)
        rem = (goal[0] - done[0], goal[1] - done[1])
        return MoveResult((done[0], done[1]), used, max(abs(rem[0]), abs(rem[1])) <= tolerance)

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
