"""City camera: registration, settling, the corner, calibrated moves, the survey task and the safe area.

Synthetic frames come from a large textured "world" that is cropped to 720x1280 at the camera position
(clamped at the edges, like the game). The real captures are used where they can be (same view, a real
image translated by a known amount)."""
import json
import logging
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
import pytest
from conftest import require_fixture

from ksbot import city_camera as CC
from ksbot import navigation, regions as R, screens
from ksbot.city_camera import (CameraError, CameraLost, CameraNotSettled, CameraOvershoot, CityCamera,
                               DragCapReached, NotHome)
from ksbot.config import ConfigError, config_from_dict
from ksbot.device import FakeDevice, TapGate
from ksbot.model import Target
from ksbot.navigation import DryRunStop, NavigationError
from ksbot.safety import Budget
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.tasks import build_tasks
from ksbot.tasks import city_camera_survey as CS
from ksbot.tasks.base import Context

FIX = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone(timedelta(hours=10)))
WORLD_W, WORLD_H = 1800, 2400


def make_world(w=WORLD_W, h=WORLD_H, seed=5):
    rng = np.random.default_rng(seed)
    acc = np.zeros((h, w), np.float32)
    for scale in (6, 12, 24, 48, 96):  # texture at the scale of a patch and below
        small = rng.standard_normal((h // scale + 2, w // scale + 2)).astype(np.float32)
        acc += cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC) * (scale ** 0.3)
    acc = (acc - acc.mean()) / acc.std() * 45 + 128
    img = np.clip(acc, 0, 255).astype(np.uint8)
    return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)


WORLD = make_world()
UI = np.zeros((1280, 720), bool)  # the fixed HUD, drawn over every frame
for bx, by, bw, bh in CC.UI_BLOCKS:
    UI[by:by + bh, bx:bx + bw] = True


class CamDevice(FakeDevice):
    """A fake device whose camera moves when dragged (view moves by gain * finger travel), clamped to the
    world. `glide`: the first frame after a drag shows half the movement. `animate`: a few blobs change
    every frame. `jitter`: the view shakes every frame, so it never rests. `world`: another map.
    `lag`: a drag only takes effect after that many screenshots (the game lags behind the input). `fling`: the
    view really moves this many times the finger travel (a glide). `jump`: {n: (dx, dy)} extra camera movement
    on the n-th swipe (1-based), e.g. a fling that carries the view out of overlap."""

    def __init__(self, start, gain=0.85, *, glide=False, animate=False, jitter=False, world=None,
                 lag=0, fling=1.0, jump=None, shake_after=None):
        super().__init__([WORLD[:1280, :720]])
        self.world = WORLD if world is None else world
        self.cam = [float(start[0]), float(start[1])]
        self.gain, self.glide, self.animate, self.jitter = gain, glide, animate, jitter
        self._pending = None
        self.lag, self.fling, self.jump, self.shake_after = lag, fling, dict(jump or {}), shake_after
        self._queued = None  # [screenshots still to wait, target camera position]
        self._n = 0
        self._rng = np.random.default_rng(3)

    def _clamp(self, x, y):
        h, w = self.world.shape[:2]
        return max(0, min(w - 720, x)), max(0, min(h - 1280, y))

    def _view(self):
        cx, cy = self.cam
        if self._pending is not None:  # still gliding: halfway between the old and the new position
            cx, cy = (cx + self._pending[0]) / 2, (cy + self._pending[1]) / 2
            self._pending = None
        if self.jitter or (self.shake_after is not None and len(self.swipes) >= self.shake_after):
            cx, cy = cx + self._rng.integers(-60, 60), cy + self._rng.integers(-60, 60)
        x, y = self._clamp(int(round(cx)), int(round(cy)))
        img = self.world[y:y + 1280, x:x + 720].copy()
        if self.animate:  # smoke / walking units: small blobs that differ per frame
            self._n += 1
            for _ in range(4):
                cx_, cy_ = self._rng.integers(60, 600), self._rng.integers(340, 980)
                cv2.circle(img, (int(cx_), int(cy_)), 18, (int(self._rng.integers(0, 255)),) * 3, -1)
        img[UI] = (90, 60, 40)
        return img

    def screenshot(self):
        if self._queued is not None:
            if self._queued[0] <= 0:
                self.cam, self._queued = list(self._queued[1]), None
            else:
                self._queued[0] -= 1
        self._frames = [self._view()]
        self._index = 0
        return super().screenshot()

    def _send_swipe(self, x1, y1, x2, y2, duration_ms):
        self.swipes.append((x1, y1, x2, y2, duration_ms))
        old = tuple(self.cam)
        extra = self.jump.get(len(self.swipes), (0, 0))
        target = self._clamp(self.cam[0] + self.fling * self.gain * (x1 - x2) + extra[0],
                             self.cam[1] + self.fling * self.gain * (y1 - y2) + extra[1])
        if self.lag:
            self._queued = [self.lag, target]
            return
        self.cam[0], self.cam[1] = target
        if self.glide:
            self._pending = old


@pytest.fixture
def home(monkeypatch):
    state = {"screen": Screen.HOME}
    monkeypatch.setattr(screens, "identify", lambda f: state["screen"])
    return state


def make_ctx(tmp_path, dev, *, live=True, budget=None, config=None):
    gate = TapGate(dev, live=live, stop_file=tmp_path / "STOP", budget=budget or Budget(200, 1000),
                   gem_check=lambda i, b: False, shots_dir=tmp_path / "gate", rng=random.Random(1))
    cfg = config or config_from_dict({"paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)
    return Context(device=dev, gate=gate, config=cfg, state=State(), log=logging.getLogger("t"), live=live,
                   now=lambda: T0, sleep=lambda s: None, rng=random.Random(2)), gate


def frame_at(x, y, animate=False, seed=0):
    d = CamDevice((x, y), animate=animate)
    d._rng = np.random.default_rng(seed)
    return d.screenshot().image


def assert_only_safe_drags(dev):
    """Every swipe the device saw is a city drag with both ends inside the safe rectangle; nothing was tapped."""
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    assert not dev.taps and not dev.holds and dev.backs == 0
    for a, b, c, d, ms in dev.swipes:
        assert x0 <= a <= x1 and x0 <= c <= x1 and y0 <= b <= y1 and y0 <= d <= y1 and ms == R.CITY_PAN_MS
        assert max(abs(a - c), abs(b - d)) <= CC.DRAG_PX + 2 * R.CITY_PAN_JITTER  # far below CITY_PAN_MAX


# ---------------------------------------------------------------- registration
@pytest.mark.parametrize("cam_move", [(0, 0), (30, 50), (-120, 200), (300, -100), (-340, 0), (0, 350),
                                      (250, -300), (-60, -330), (7, -3)])
def test_measure_shift_recovers_known_shifts_and_the_sign(cam_move):
    a = frame_at(700, 600)
    b = frame_at(700 + cam_move[0], 600 + cam_move[1])
    dx, dy, conf = CC.measure_shift(a, b)
    # the camera moved by cam_move, so the content moved by the opposite
    assert abs(dx + cam_move[0]) <= 2 and abs(dy + cam_move[1]) <= 2, (dx, dy)
    assert conf >= CC.MIN_CONFIDENCE


def test_measure_shift_is_antisymmetric():
    a, b = frame_at(700, 600), frame_at(560, 1010)
    ab, ba = CC.measure_shift(a, b), CC.measure_shift(b, a)
    assert abs(ab[0] + ba[0]) <= 2 and abs(ab[1] + ba[1]) <= 2


def test_measure_shift_copes_with_animations():
    a, b = frame_at(700, 900, animate=True, seed=1), frame_at(560, 1010, animate=True, seed=2)
    dx, dy, conf = CC.measure_shift(a, b)
    assert abs(dx - -(-140)) <= 2 and abs(dy - -(110)) <= 2 and conf >= CC.MIN_CONFIDENCE


def test_unrelated_frames_have_no_confidence():
    other = make_world(seed=99)
    a = frame_at(700, 600)
    b = CamDevice((700, 900), world=other).screenshot().image
    assert CC.measure_shift(a, b)[2] == 0.0


def with_static_band(a, b, y0=240, y1=720, x1=600):
    """b with a band of frame a pasted over it: content that does not move although the view did (a static
    overlay the UI blocks do not cover, which is what fooled the first live run)."""
    out = b.copy()
    out[y0:y1, :x1] = a[y0:y1, :x1]
    return out


def test_register_trusts_a_right_shift_and_identical_frames():
    a = frame_at(700, 600)
    reg = CC.register(a, frame_at(700 - 90, 600 + 60))
    assert reg.trusted and reg.moved == pytest.approx((-90, 60), abs=2) and reg.ncc > 0.9
    assert reg.phase is not None and abs(reg.phase[0] - reg.dx) <= 2 and abs(reg.phase[1] - reg.dy) <= 2
    same = CC.register(a, a.copy())
    assert same.trusted and same.moved == (0.0, 0.0) and same.confidence == 1.0


def test_register_rejects_a_zero_shift_on_a_view_that_changed():
    a = frame_at(700, 900)
    b = with_static_band(a, frame_at(700 + 60, 900 + 120))  # the view moved; a band of it did not
    dx, dy, conf = CC.measure_shift(a, b)
    assert (abs(dx), abs(dy)) <= (1, 1) and conf >= CC.MIN_CONFIDENCE  # the vote alone is fooled: the old bug
    reg = CC.register(a, b)
    assert not reg.trusted and "differ" in reg.reason


def test_register_rejects_a_vote_the_overlap_does_not_confirm():
    a = frame_at(700, 900)
    b = with_static_band(a, frame_at(700 + 60, 900 + 120), y0=700, y1=900)  # a minority band: a wrong vote
    reg = CC.register(a, b)
    if reg.trusted:  # whichever group wins, a trusted answer must be the real shift
        assert reg.moved == pytest.approx((60, 120), abs=3)


def test_register_rejects_frames_without_common_content():
    reg = CC.register(frame_at(700, 600), CamDevice((700, 900), world=make_world(seed=99)).screenshot().image)
    assert not reg.trusted and reg.confidence < CC.MIN_CONFIDENCE


def test_register_with_animation_still_trusts_the_same_view_and_a_real_shift():
    a = frame_at(700, 900, animate=True, seed=1)
    assert CC.register(a, frame_at(700, 900, animate=True, seed=2)).trusted
    reg = CC.register(a, frame_at(560, 1010, animate=True, seed=2))
    assert reg.trusted and reg.moved == pytest.approx((-140, 110), abs=2)


# ---------------------------------------------------------------- settle detection
def test_frames_settled_same_view_with_animation():
    assert CC.frames_settled(frame_at(700, 900, animate=True, seed=1), frame_at(700, 900, animate=True, seed=2))
    assert CC.frames_settled(frame_at(700, 600), frame_at(700, 600))


@pytest.mark.parametrize("move", [(40, 0), (0, 25), (-120, 90), (400, 400)])
def test_frames_settled_is_false_while_the_view_moves(move):
    assert not CC.frames_settled(frame_at(700, 600), frame_at(700 + move[0], 900 + move[1]))


# ---------------------------------------------------------------- the corner
def test_go_to_corner_converges_and_knows_the_start(tmp_path, home):
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=30, stamp="s")
    cam.go_to_corner()
    assert dev.cam == [0, 0] and cam.pos == (0.0, 0.0)
    assert abs(cam.home[0] - 900) <= 12 and abs(cam.home[1] - 1100) <= 12
    assert 6 <= cam.drags <= 14 and len(dev.swipes) == cam.drags
    assert dev.swipes[0] and max(abs(dev.swipes[0][0] - dev.swipes[0][2]), abs(dev.swipes[0][1] - dev.swipes[0][3])) <= 110
    assert_only_safe_drags(dev)


def test_go_to_corner_with_a_gliding_camera(tmp_path, home):
    dev = CamDevice((900, 1100), glide=True)
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx)
    cam.go_to_corner()
    assert dev.cam == [0, 0] and abs(cam.home[0] - 900) <= 12


def test_go_to_corner_already_there(tmp_path, home):
    dev = CamDevice((0, 0))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx)
    cam.go_to_corner()
    assert cam.drags == 2 and cam.home == pytest.approx((0, 0), abs=4)


def test_a_view_that_never_rests_fails_safe(tmp_path, home):
    dev = CamDevice((900, 1100), jitter=True)
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=20, stamp="fs")
    with pytest.raises(CameraNotSettled):  # an unsteady view is never dragged
        cam.go_to_corner()
    assert cam.drags == 0 and not dev.swipes
    assert list((tmp_path / "shots").glob("camera-fs-unsettled-*.png"))


def test_a_view_that_starts_shaking_after_a_drag_fails_safe(tmp_path, home):
    dev = CamDevice((900, 1100), shake_after=1)
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=20, stamp="fs")
    with pytest.raises(CameraNotSettled):
        cam.go_to_corner()
    assert cam.drags == 1 and len(dev.swipes) == 1  # no further drag after the failure
    assert not cam.exact
    assert list((tmp_path / "shots").glob("camera-fs-unsettled-*.png"))


def test_a_corner_that_is_never_reached_gives_up_at_the_step_limit(tmp_path, home):
    huge = make_world(w=720 + 4000, h=1280 + 4000, seed=7)  # no edge within reach of 4 drags
    dev = CamDevice((4000, 4000), world=huge)
    ctx, _ = make_ctx(tmp_path, dev, budget=Budget(500, 5000, max_swipes_per_cycle=500))
    cam = CityCamera(ctx, stamp="nc")
    with pytest.raises(CameraNotSettled):
        cam.go_to_corner(max_steps=4)
    assert cam.drags == 4 and list((tmp_path / "shots").glob("camera-nc-no-corner-*.png"))


def test_the_drag_cap_is_respected(tmp_path, home):
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=6)
    with pytest.raises(DragCapReached):
        cam.go_to_corner()
    # the drags recovery would need are kept back: it stops while they are still there, then recovery uses them
    assert 1 <= len(dev.swipes) < 6
    rec = cam.recover()
    assert rec.recovered and len(dev.swipes) <= 6
    assert abs(dev.cam[0] - 900) <= 70 and abs(dev.cam[1] - 1100) <= 70
    assert_only_safe_drags(dev)


# ---------------------------------------------------------------- calibrated moves
@pytest.mark.parametrize("gain", [0.6, 0.85, 1.0])
@pytest.mark.parametrize("want", [(500, 300), (900, 1100), (150, 100), (0, 600)])
def test_move_by_corrects_a_short_or_long_drag(tmp_path, home, gain, want):
    dev = CamDevice((0, 0), gain)
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx)
    cam.look()
    cam.pos = (0.0, 0.0)
    res = cam.move_by(*want)
    assert res.reached, res
    assert abs(dev.cam[0] - want[0]) <= CC.MOVE_TOLERANCE_PX + 5 and abs(dev.cam[1] - want[1]) <= CC.MOVE_TOLERANCE_PX + 5
    assert abs(cam.pos[0] - dev.cam[0]) <= 4 and abs(cam.pos[1] - dev.cam[1]) <= 4  # tracked, not assumed


def test_move_by_a_wrong_gain_costs_a_correction_but_still_arrives(tmp_path, home):
    dev = CamDevice((0, 0), 0.7)
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx)
    cam.look()
    res = cam.move_by(300, 0)
    assert res.drags >= 2 and res.reached


def test_move_by_stops_at_the_edge_of_the_town(tmp_path, home):
    dev = CamDevice((WORLD_W - 720 - 100, 0))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx)
    cam.look()
    res = cam.move_by(1000, 0)
    assert res.blocked and not res.reached and dev.cam[0] == WORLD_W - 720
    assert res.drags <= 3


# ---------------------------------------------------------------- refusals
def test_look_refuses_a_screen_that_is_not_the_city(tmp_path, home):
    dev = CamDevice((0, 0))
    ctx, _ = make_ctx(tmp_path, dev)
    home["screen"] = Screen.WORLD_MAP
    with pytest.raises(NotHome):
        CityCamera(ctx).look()


@pytest.mark.parametrize("screen", [Screen.WORLD_MAP, Screen.HOME_PANEL_OPEN, Screen.UPGRADE, Screen.UNKNOWN])
def test_a_drag_is_refused_off_the_city_and_nothing_is_sent(tmp_path, home, screen):
    dev = CamDevice((500, 500))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx)
    cam.look()
    home["screen"] = screen  # a panel / the map opened in the meantime
    with pytest.raises(NavigationError):  # the gate's own HOME check refuses
        cam.drag(-200, 0, "t")
    assert not dev.swipes and not dev.taps


def test_a_drag_that_leaves_the_city_midway_stops(tmp_path, home):
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx)
    cam.look()
    real = dev._send_swipe

    def swipe_then_popup(*a):
        real(*a)
        home["screen"] = Screen.UPGRADE

    dev._send_swipe = swipe_then_popup
    with pytest.raises(NotHome):
        cam.go_to_corner()
    assert len(dev.swipes) == 1


# ---------------------------------------------------------------- the safe area (gate)
def test_the_safe_rect_clears_every_ui_region():
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    rect = (x0, y0, x1 - x0, y1 - y0)
    named = [R.HUD_TOP, R.HUD_GEM, R.HUD_VIP, R.BOTTOM_NAV, R.CHAT_TICKER, R.PANEL_TAB_CLOSED_SEARCH,
             R.QUEST_SCROLL_SEARCH, *CC.UI_BLOCKS]
    for bx, by, bw, bh in named:
        assert not (rect[0] < bx + bw and bx < rect[0] + rect[2] and rect[1] < by + bh and by < rect[1] + rect[3]), \
            (bx, by, bw, bh)


@pytest.mark.parametrize("dx,dy", [(380, 380), (-380, 380), (380, -380), (-380, -380), (0, 380), (380, 0), (90, 0)])
def test_every_allowed_drag_starts_and_ends_inside_the_safe_rect(tmp_path, home, dx, dy):
    dev = CamDevice((500, 500))
    dev.screenshot()
    _, gate = make_ctx(tmp_path, dev, budget=Budget(500, 5000, max_swipes_per_cycle=500))
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    for seed in range(60):  # jitter included
        gate.rng = random.Random(seed)
        assert gate.pan(dx, dy, reason="t").sent
    for a, b, c, d, _ in dev.swipes:
        assert x0 <= a <= x1 and x0 <= c <= x1 and y0 <= b <= y1 and y0 <= d <= y1


@pytest.mark.parametrize("centre,jitter", [((320, 1000), 8), ((60, 620), 8), ((320, 620), 80), ((590, 330), 8)])
def test_the_gate_refuses_a_drag_that_would_land_outside_the_safe_rect(tmp_path, home, monkeypatch, centre, jitter):
    dev = CamDevice((500, 500))
    dev.screenshot()
    _, gate = make_ctx(tmp_path, dev)
    monkeypatch.setattr(R, "CITY_PAN_CENTRE", centre)
    monkeypatch.setattr(R, "CITY_PAN_JITTER", jitter)
    outs = [gate.pan(380, 380, reason="t") for _ in range(20)]
    assert any(o.refused and "safe area" in o.refused for o in outs)
    assert len(dev.swipes) == sum(1 for o in outs if o.sent)  # nothing refused was sent


def test_the_endpoint_check_is_exact():
    ok = TapGate._check_pan_points
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    assert ok((x0, y0, x1, y1)) is None
    for bad in ((x0 - 1, y0, x1, y1), (x0, y0 - 1, x1, y1), (x0, y0, x1 + 1, y1), (x0, y0, x1, y1 + 1)):
        assert ok(bad) and "safe area" in ok(bad)


def test_the_existing_pan_callers_still_work(tmp_path, home):
    dev = CamDevice((500, 500))
    ctx, _ = make_ctx(tmp_path, dev)
    ctx.device.screenshot()
    navigation.pan(ctx, 200, -150, "t")
    assert len(dev.swipes) == 1


# ---------------------------------------------------------------- offsets (private file)
def test_scroll_to_without_the_private_file_is_a_quiet_skip(tmp_path, home):
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    res = CityCamera(ctx).scroll_to("target_a")
    assert not res.ok and "no private offsets file" in res.message
    assert not dev.swipes and not dev.taps


def test_scroll_to_an_unknown_name_is_a_quiet_skip(tmp_path, home):
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "city_offsets.yml").write_text("targets:\n  target_a: [300, 200]\n")
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    res = CityCamera(ctx).scroll_to("target_b")
    assert not res.ok and "target_b" in res.message and not dev.swipes


def test_scroll_to_a_malformed_file_is_a_quiet_skip(tmp_path, home):
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "city_offsets.yml").write_text("targets: [1, 2")
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    res = CityCamera(ctx).scroll_to("target_a")
    assert not res.ok and "could not read" in res.message and not dev.swipes


def test_scroll_to_goes_to_the_corner_then_the_offset(tmp_path, home):
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "city_offsets.yml").write_text("targets:\n  target_a: [640, 480]\n")
    dev = CamDevice((900, 1500))
    ctx, _ = make_ctx(tmp_path, dev)
    res = CityCamera(ctx).scroll_to("target_a")
    assert res.ok, res
    assert abs(dev.cam[0] - 640) <= 50 and abs(dev.cam[1] - 480) <= 50 and not dev.taps


# ---------------------------------------------------------------- config, state, registry
def test_config_defaults_and_validation():
    c = config_from_dict({}).tasks.city_camera_survey
    assert c.enabled is False and c.interval_hours == 24 and c.max_drags == 28
    for bad in ({"max_drags": 0}, {"max_drags": 31}, {"interval_hours": 0}, {"enabeld": True}):
        with pytest.raises(ConfigError):
            config_from_dict({"tasks": {"city_camera_survey": bad}})
    assert config_from_dict({"tasks": {"city_camera_survey": {"max_drags": 30}}}).tasks.city_camera_survey.max_drags == 30


def test_the_shipped_config_has_the_survey_on():
    from ksbot.config import load_config
    root = Path(__file__).resolve().parent.parent
    c = load_config(root / "config.yml").tasks.city_camera_survey
    assert c.enabled is True and c.interval_hours == 24 and c.max_drags == 28


def test_state_round_trip():
    s = State()
    s.city_camera_survey_last = T0
    assert State.from_dict(s.to_dict()).city_camera_survey_last == T0
    assert State.from_dict({}).city_camera_survey_last is None


def test_registry_builds_it_only_when_enabled():
    assert not any(isinstance(t, CS.CityCameraSurveyTask) for t in build_tasks(config_from_dict({})))
    on = config_from_dict({"tasks": {"city_camera_survey": {"enabled": True}}})
    assert any(isinstance(t, CS.CityCameraSurveyTask) for t in build_tasks(on))


# ---------------------------------------------------------------- the task's gate
def nav_target(name, kind="nav"):
    return Target(kind, name, (100, 100, 60, 60), 1)


def test_survey_gate_allows_only_pan_back_and_the_leave_targets(tmp_path, home):
    dev = CamDevice((500, 500))
    ctx, gate = make_ctx(tmp_path, dev)
    dev.screenshot()
    g = CS._CameraGate(gate)
    for t in (nav_target("quest_scroll"), nav_target("intel_compass"), nav_target("panel_open_tab"),
              nav_target("upgrade", "button"), nav_target("claim", "button"), nav_target("world_town_button", "button")):
        assert g.tap(t, reason="t").refused
    assert g.hold(nav_target("furniture_upgrade"), 1.0, reason="t").refused
    assert g.swipe(reason="t").refused and g.swipe(reason="t", up=True, distance=200).refused
    assert not dev.taps and not dev.holds and not dev.swipes
    assert g.pan(200, 0, reason="t").sent and len(dev.swipes) == 1 and g.panned == 1
    assert g.back(reason="t").sent and dev.backs == 1


def test_survey_gate_exposes_nothing_else_of_the_tap_gate(tmp_path):
    class FakeGate:
        budget = object()
        device = object()

        def some_new_method(self, *a, **k):
            raise AssertionError("must not be reachable")

    g = CS._CameraGate(FakeGate())
    for name in ("some_new_method", "budget", "device", "live"):
        assert not hasattr(g, name)
    public = {n for n in dir(g) if not n.startswith("_")}
    assert public == {"tap", "back", "hold", "swipe", "pan", "tapped", "panned"}


# ---------------------------------------------------------------- the survey task
def survey_cfg(tmp_path, **kw):
    return config_from_dict({"tasks": {"city_camera_survey": {"enabled": True, **kw}},
                             "paths": {"shots": str(tmp_path / "shots")}}, root=tmp_path)


def run_survey(tmp_path, dev, *, live=True, budget=None, **kw):
    cfg = survey_cfg(tmp_path, **kw)
    ctx, gate = make_ctx(tmp_path, dev, live=live, budget=budget, config=cfg)
    task = CS.CityCameraSurveyTask(cfg)
    return task, task.run(ctx), ctx


def log_drags_ok(tmp_path):
    log = json.loads(next((tmp_path / "shots").glob("camera-*.json")).read_text())
    return bool(log["drags"]) and all(d["verdict"] in ("ok", "overshoot") for d in log["drags"])


def test_survey_sweeps_saves_shots_and_returns_without_a_single_tap(tmp_path, home):
    world = make_world(w=720 + 450, h=1280 + 400, seed=11)
    dev = CamDevice((300, 150), world=world)
    task, res, ctx = run_survey(tmp_path, dev)
    assert res.status == "ok", res.notes
    assert dev.taps == [] and dev.holds == [] and dev.backs == 0 and len(dev.swipes) >= 6
    assert len(dev.swipes) <= 28
    assert_only_safe_drags(dev)
    assert log_drags_ok(tmp_path)
    shots = sorted((tmp_path / "shots").glob("camera-*-[0-9][0-9]-*.png"))  # the stops (not the d<N> debug frames)
    log = json.loads(next((tmp_path / "shots").glob("camera-*.json")).read_text())
    assert len(shots) == len(log["steps"]) >= 4
    assert [s["label"] for s in log["steps"]][:2] == ["home", "corner"]
    assert abs(log["home_offset"][0] - 300) <= 15 and abs(log["home_offset"][1] - 150) <= 15
    assert cv2.imread(str(shots[0])).shape == (1280, 720, 3)
    assert log["stopped"].startswith("bottom edge")  # the whole small town was covered
    # the sweep reached the far edges, and the camera came back to about where it started
    xs = [s["offset"][0] for s in log["steps"][1:]]
    assert max(xs) >= 450 - 40
    assert abs(dev.cam[0] - 300) <= 60 and abs(dev.cam[1] - 150) <= 60
    assert ctx.state.city_camera_survey_last == T0
    assert res.next_due == T0 + timedelta(hours=24)


def test_survey_respects_the_drag_cap_and_still_gets_back(tmp_path, home):
    world = make_world(w=720 + 700, h=1280 + 900, seed=11)
    dev = CamDevice((420, 300), world=world)
    task, res, ctx = run_survey(tmp_path, dev, max_drags=16)
    assert res.status == "ok", res.notes
    assert len(dev.swipes) <= 16 and not dev.taps
    assert abs(dev.cam[0] - 420) <= 70 and abs(dev.cam[1] - 300) <= 70
    log = json.loads(next((tmp_path / "shots").glob("camera-*.json")).read_text())
    assert "drag cap" in log["stopped"]


def test_survey_that_cannot_reach_the_corner_within_its_cap_recovers_and_skips(tmp_path, home):
    dev = CamDevice((900, 1100))
    task, res, ctx = run_survey(tmp_path, dev, max_drags=14)
    assert res.status == "skipped" and "drag cap" in res.notes and "camera recovered" in res.notes
    assert len(dev.swipes) <= 14
    assert abs(dev.cam[0] - 900) <= 70 and abs(dev.cam[1] - 1100) <= 70
    assert_only_safe_drags(dev)


def test_survey_keeps_swipes_for_other_tasks(tmp_path, home):
    dev = CamDevice((900, 1100))
    task, res, ctx = run_survey(tmp_path, dev, budget=Budget(200, 1000, max_swipes_per_cycle=4))
    assert res.status == "skipped" and not dev.swipes  # 3 usable swipes is not a survey


def test_survey_dry_run_stops_at_the_first_drag_and_does_not_set_last(tmp_path, home):
    dev = CamDevice((900, 1100))
    task, res, ctx = run_survey(tmp_path, dev, live=False)
    assert res.status == "dry_run_stopped"
    assert not dev.swipes and not dev.taps and ctx.state.city_camera_survey_last is None


def test_survey_whose_view_shakes_after_the_first_drag_cannot_be_checked_and_fails(tmp_path, home):
    dev = CamDevice((900, 1100), shake_after=1)
    task, res, ctx = run_survey(tmp_path, dev)
    # the view shakes for ever: the camera cannot be checked back at the start, so this is a red failure
    assert res.status == "failed" and "camera lost" in res.notes and "rest" in res.notes
    assert len(dev.swipes) <= 3 and not dev.taps
    assert_only_safe_drags(dev)


def test_survey_that_never_settles_skips_cleanly(tmp_path, home):
    dev = CamDevice((900, 1100), jitter=True)
    task, res, ctx = run_survey(tmp_path, dev)
    assert res.status == "skipped" and "rest" in res.notes  # nothing was dragged: the camera is where it was
    assert not dev.swipes and not dev.taps
    assert list((tmp_path / "shots").glob("camera-*-unsettled-*.png"))
    assert ctx.state.city_camera_survey_last == T0  # waits the full interval, no retry storm


def test_survey_off_the_city_does_not_drag(tmp_path, home):
    home["screen"] = Screen.WORLD_MAP
    dev = CamDevice((900, 1100))
    task, res, ctx = run_survey(tmp_path, dev)
    assert not dev.swipes and not dev.taps  # ensure_home found no allowed way out: nothing pressed
    assert res.status == "skipped"


def test_survey_honours_the_stop_file(tmp_path, home):
    (tmp_path / "STOP").write_text("x")
    dev = CamDevice((900, 1100))
    task, res, ctx = run_survey(tmp_path, dev)
    assert not dev.swipes and res.status == "skipped"


def test_next_due_is_now_until_it_has_run():
    task = CS.CityCameraSurveyTask(survey_cfg(Path(".")))
    st = State()
    assert task.next_due(st, T0) == T0
    st.city_camera_survey_last = T0
    assert task.next_due(st, T0) == T0 + timedelta(hours=24)



# ---------------------------------------------------------------- the first live run's failure modes
def test_a_delayed_game_response_is_not_read_as_no_movement(tmp_path, home):
    """The game applies the drag a few frames late: the 'after' frame must not be taken as the answer while it
    still looks like the 'before' one."""
    dev = CamDevice((500, 500), lag=3)
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, stamp="lag")
    cam.look()
    moved, _ = cam.drag(-100, -100, "t")
    assert moved == pytest.approx((-85, -85), abs=3), moved
    assert cam.events[0]["frames"] >= CC.START_WAIT_FRAMES


def test_a_very_late_response_is_measured_before_the_next_drag(tmp_path, home):
    """Longer than the start wait: the first drag reads as 'no movement'; the next drag starts from a FRESH frame,
    sees the view has moved on its own and adds that movement instead of mixing it into the next measurement."""
    dev = CamDevice((500, 500), lag=CC.START_WAIT_FRAMES + 4)
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, stamp="late")
    cam.look()
    cam.drag(-100, -100, "t")
    dev._queued = dev._queued or None
    for _ in range(3):  # the view arrives on its own while the camera is idle
        dev.screenshot()
    cam.drag(-100, -100, "t")
    assert cam.events[1].get("drift_before"), cam.events[1]
    assert cam.net == pytest.approx([-170, -170], abs=6) or abs(cam.net[0] - (dev.cam[0] - 500)) <= 6


def test_a_late_glide_is_added_to_the_position_not_lost(tmp_path, home):
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, stamp="gl")
    cam.look()
    cam.drag(-100, -100, "t")
    dev.cam[0], dev.cam[1] = dev.cam[0] - 150, dev.cam[1] - 90  # the view slides on after the rest
    cam.drag(-100, -100, "t")
    assert cam.events[1]["drift_before"]["trusted"]
    assert abs(cam.net[0] - (dev.cam[0] - 900)) <= 6 and abs(cam.net[1] - (dev.cam[1] - 1100)) <= 6


def test_an_overshooting_drag_stops_the_run_and_recovery_reverses_it(tmp_path, home):
    dev = CamDevice((900, 1100), jump={3: (-250, 0)})  # the third drag glides far beyond what was commanded
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=30, stamp="os")
    with pytest.raises(CameraOvershoot):
        cam.go_to_corner()
    assert cam.drags == 3 and len(dev.swipes) == 3  # stopped at once: no run-away toward the corner
    assert cam.exact and abs(cam.net[0] - (dev.cam[0] - 900)) <= 6  # a measured position, not a guess
    rec = cam.recover()
    assert rec.recovered and rec.verified, rec
    assert abs(dev.cam[0] - 900) <= 70 and abs(dev.cam[1] - 1100) <= 70
    assert len(dev.swipes) <= 30
    assert_only_safe_drags(dev)


def test_the_first_calibration_drag_is_small_and_an_extreme_glide_is_caught_there(tmp_path, home):
    dev = CamDevice((900, 1100), fling=4.0)  # a glide of four times the finger travel
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=30, stamp="fl")
    with pytest.raises(CameraOvershoot):
        cam.go_to_corner()
    assert cam.drags == 1
    first = dev.swipes[0]
    assert max(abs(first[0] - first[2]), abs(first[1] - first[3])) <= CC.CALIB_PX + 2 * R.CITY_PAN_JITTER
    rec = cam.recover()
    assert rec.recovered, rec
    assert abs(dev.cam[0] - 900) <= 70 and abs(dev.cam[1] - 1100) <= 70
    assert_only_safe_drags(dev)


def test_a_lost_drag_after_the_corner_is_recovered_by_way_of_the_corner(tmp_path, home, monkeypatch):
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=30, stamp="lc")
    cam.go_to_corner()
    assert dev.cam == [0, 0]
    dev.jump = {len(dev.swipes) + 1: (1080, 0)}  # a drag carries the view out of overlap with every known frame
    with pytest.raises(CameraLost):
        cam.drag(200, 200, "t")
    assert not cam.exact
    monkeypatch.setattr(CityCamera, "_locate", lambda self, frame: None)  # and nothing on screen is recognised
    rec = cam.recover()
    assert rec.recovered, rec
    assert "corner" in "".join(e["reason"] for e in cam.events if e["recovery"])
    assert abs(dev.cam[0] - 900) <= 70 and abs(dev.cam[1] - 1100) <= 70
    assert len(dev.swipes) <= 30
    assert_only_safe_drags(dev)


def test_the_survey_reports_failed_camera_lost_when_it_cannot_recover(tmp_path, home, caplog, monkeypatch):
    # lost on the 3rd drag, before the corner was ever reached: the start view's offset is unknown, and nothing
    # on screen is recognised
    monkeypatch.setattr(CityCamera, "_locate", lambda self, frame: None)
    dev = CamDevice((900, 1100), jump={3: (1080, 1300)})
    with caplog.at_level(logging.WARNING):
        task, res, ctx = run_survey(tmp_path, dev)
    assert res.status == "failed" and res.notes.startswith("camera lost"), res
    assert any(r.levelno == logging.ERROR and "CAMERA LOST" in r.getMessage() for r in caplog.records)
    assert not dev.taps and len(dev.swipes) <= 28
    assert ctx.state.city_camera_survey_last == T0  # waits the full interval: no retry storm
    assert res.next_due == T0 + timedelta(hours=24)
    assert_only_safe_drags(dev)
    log = json.loads(next((tmp_path / "shots").glob("camera-*.json")).read_text())
    assert log["recovery"]["recovered"] is False and any(d["verdict"] == "lost" for d in log["drags"])


def test_survey_that_is_lost_but_recovers_stays_skipped(tmp_path, home):
    world = make_world(w=720 + 700, h=1280 + 900, seed=11)
    dev = CamDevice((420, 300), world=world)
    probe = {}
    # a drag far out of overlap on the 8th swipe (after the corner is known)
    dev.jump = {8: (650, 800)}
    task, res, ctx = run_survey(tmp_path, dev)
    assert res.status == "skipped" and "camera recovered" in res.notes, res
    assert abs(dev.cam[0] - 420) <= 70 and abs(dev.cam[1] - 300) <= 70
    assert len(dev.swipes) <= 28 and not dev.taps
    assert_only_safe_drags(dev)


def test_an_unexpected_error_mid_survey_still_recovers_the_camera(tmp_path, home, monkeypatch):
    world = make_world(w=720 + 700, h=1280 + 900, seed=11)
    dev = CamDevice((420, 300), world=world)
    calls = {"n": 0}
    real_shot = CS.CityCameraSurveyTask._shot

    def failing_shot(ctx, cam, stamp, report, label, **info):
        calls["n"] += 1
        if calls["n"] == 4:  # after several drags
            raise OSError("disk full")
        return real_shot(ctx, cam, stamp, report, label, **info)

    monkeypatch.setattr(CS.CityCameraSurveyTask, "_shot", staticmethod(failing_shot))
    task, res, ctx = run_survey(tmp_path, dev)
    assert res.status == "failed" and "OSError" in res.notes, res
    assert abs(dev.cam[0] - 420) <= 70 and abs(dev.cam[1] - 300) <= 70  # the camera was brought back
    assert not dev.taps and len(dev.swipes) <= 28
    assert_only_safe_drags(dev)
    log = json.loads(next((tmp_path / "shots").glob("camera-*.json")).read_text())
    assert log["recovery"]["recovered"] is True and "OSError" in log["stopped"]


def test_every_drag_keeps_its_frames_and_json(tmp_path, home):
    world = make_world(w=720 + 700, h=1280 + 900, seed=11)
    dev = CamDevice((420, 300), world=world)
    task, res, ctx = run_survey(tmp_path, dev, debug_frames=5)
    shots = tmp_path / "shots"
    stamp = T0.strftime("%Y%m%d-%H%M%S")
    log = json.loads((shots / f"camera-{stamp}.json").read_text())
    assert (shots / f"camera-{stamp}-d01-before.png").is_file()
    for i in range(1, 6):
        assert (shots / f"camera-{stamp}-d{i:02d}-after.png").is_file()
    assert not (shots / f"camera-{stamp}-d06-after.png").exists()  # only the first N drags
    assert cv2.imread(str(shots / f"camera-{stamp}-d01-after.png")).shape == (1280, 720, 3)
    d = log["drags"][0]
    assert {"index", "commanded", "moved", "confidence", "ncc", "differing", "phase", "verdict", "net",
            "before", "after", "frames"} <= set(d)
    assert d["before"].endswith("d01-before.png") and d["after"].endswith("d01-after.png")
    assert log["drags"][1]["before"] == d["after"]  # the before frame of a drag is the after frame of the previous


def test_debug_frames_config():
    assert config_from_dict({}).tasks.city_camera_survey.debug_frames == 40
    with pytest.raises(ConfigError):
        config_from_dict({"tasks": {"city_camera_survey": {"debug_frames": 201}}})


def test_recover_with_nothing_dragged_does_nothing(tmp_path, home):
    dev = CamDevice((500, 500))
    ctx, _ = make_ctx(tmp_path, dev)
    rec = CityCamera(ctx).recover()
    assert rec.recovered and not dev.swipes


def test_recover_fails_loudly_when_the_screen_is_not_the_city(tmp_path, home):
    dev = CamDevice((900, 1100))
    ctx, _ = make_ctx(tmp_path, dev)
    cam = CityCamera(ctx, max_drags=30)
    cam.look()
    cam.drag(-200, -200, "t")
    home["screen"] = Screen.UPGRADE
    rec = cam.recover()
    assert not rec.recovered and "NotHome" in rec.message
    assert len(dev.swipes) == 1  # nothing was sent off the city


# ---------------------------------------------------------------- real captures
def real(name):
    return cv2.imread(str(require_fixture(FIX / f"{name}_native.png")))


def test_real_same_view_is_settled_and_unmoved():
    a, b, c = real("inf_1"), real("inf_3"), real("inf_4")  # three captures of one city view
    for x, y in ((a, b), (b, c), (a, c)):
        dx, dy, conf = CC.measure_shift(x, y)
        assert (abs(dx), abs(dy)) <= (1, 1) and conf >= 0.8
        assert CC.frames_settled(x, y)
        reg = CC.register(x, y)  # animation (units, smoke) must not make a genuine "did not move" untrusted
        assert reg.trusted and reg.moved == pytest.approx((0, 0), abs=1) and reg.ncc >= CC.ZERO_SHIFT_NCC, reg


def test_real_different_views_are_not_settled():
    a, intel, store = real("inf_1"), real("city_intel_bubble"), real("city_storehouse_bubble")
    assert not CC.frames_settled(a, intel) and not CC.frames_settled(intel, store)
    assert CC.measure_shift(intel, store)[2] < CC.MIN_CONFIDENCE  # no common content to register


@pytest.mark.parametrize("move", [(30, 50), (-120, 200), (150, -230), (-200, -120)])
def test_real_city_frame_registers_a_known_translation(move):
    """A real frame moved by a known amount (the content shifts, the HUD stays), both ways round."""
    a = real("inf_1")
    m = np.float32([[1, 0, move[0]], [0, 1, move[1]]])
    b = cv2.warpAffine(a, m, (720, 1280), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    dx, dy, conf = CC.measure_shift(a, b)
    assert abs(dx - move[0]) <= 2 and abs(dy - move[1]) <= 2 and conf >= CC.MIN_CONFIDENCE, (dx, dy, conf)
    bx, by, _ = CC.measure_shift(b, a)
    assert abs(bx + move[0]) <= 2 and abs(by + move[1]) <= 2


def test_real_first_live_run_pair_is_lost_not_zero():
    """The first live run: the start view and the view after four drags (neutral names; the captures are private)."""
    start, lost = real("camera_run_start"), real("camera_run_lost")
    reg = CC.register(start, lost)
    assert not reg.trusted and reg.confidence < CC.MIN_CONFIDENCE and reg.differing > 0.3
    assert CC.measure_shift(start, lost)[2] == 0.0 and not CC.frames_settled(start, lost)


@pytest.mark.parametrize("a,b", [("inf_1", "inf_2"), ("inf_1", "city_intel_bubble"), ("inf_2", "city_storehouse_bubble"),
                                 ("city_intel_bubble", "city_storehouse_bubble"), ("camera_run_start", "inf_1")])
def test_real_views_that_differ_are_never_trusted(a, b):
    assert not CC.register(real(a), real(b)).trusted


@pytest.mark.parametrize("move", [(30, 50), (-120, 200), (150, -230), (-200, -120), (10, 10)])
def test_real_frame_with_a_static_band_and_a_moved_view(move):
    """A real city frame moved by a known amount with the HUD kept in place registers right; the same frame with a
    band of it left unmoved (static content the vote may latch onto) is never read as a zero shift."""
    a = real("inf_1")
    m = np.float32([[1, 0, move[0]], [0, 1, move[1]]])
    moved = cv2.warpAffine(a, m, (720, 1280), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    reg = CC.register(a, moved)
    assert reg.trusted and abs(reg.dx - move[0]) <= 2 and abs(reg.dy - move[1]) <= 2
    banded = with_static_band_real(a, moved)
    reg2 = CC.register(a, banded)
    assert not (reg2.trusted and abs(reg2.dx) <= 1.5 and abs(reg2.dy) <= 1.5), reg2


def with_static_band_real(a, b):
    out = b.copy()
    out[240:720, :600] = a[240:720, :600]
    return out


# ---------------------------------------------------------------- tools/city_offsets.py
def test_city_offsets_tool(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import city_offsets as T

    # pixel (400, 700) of a stop at offset (600, 340): corner-view position (1000, 1040), centred at (360, 640)
    assert T.target_offset((600, 340), (400, 700)) == (640, 400, False)
    assert T.target_offset((0, 0), (100, 300)) == (0, 0, True)  # near the corner: clamped, with a note
    img = np.full((1280, 720, 3), 80, np.uint8)
    cv2.imwrite(str(tmp_path / "a.png"), img)
    cv2.imwrite(str(tmp_path / "b.png"), img)
    survey = {"steps": [{"index": 0, "label": "corner", "file": "a.png", "offset": [0, 0]},
                        {"index": 1, "label": "row", "file": "b.png", "offset": [300, 0]}]}
    (tmp_path / "camera-x.json").write_text(json.dumps(survey))
    assert T.main(["list", str(tmp_path / "camera-x.json")]) == 0
    assert T.main(["offset", str(tmp_path / "camera-x.json"), "--step", "1", "--px", "400", "700",
                   "--name", "target_a"]) == 0
    out = tmp_path / "stitch.png"
    assert T.main(["stitch", str(tmp_path / "camera-x.json"), "--out", str(out)]) == 0
    assert cv2.imread(str(out)).shape[1] == int((300 + 720) * 0.25)
