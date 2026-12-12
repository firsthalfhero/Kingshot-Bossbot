"""Look-first survey of the city camera (docs/CITY_CAMERA.md): drags only, NEVER a tap.

Goes to the top-left corner of the town (the map clamps there, so the position is known), then sweeps
the town in a serpentine of small drags, saving a native screenshot at every stop together with the
measured camera offset from the corner, and finally drags back to where it started. The shots and a
JSON log (logs/shots/camera-<stamp>.json) are what tools/city_offsets.py turns into private target
offsets. Enabled in config.yml (the User approved it); it is not wired into any other task.

Safety layers, in addition to TapGate (plain-city-only drags inside regions.CITY_PAN_SAFE, per-axis
limit, swipe cap, tap budget, STOP):
- every gesture of the run goes through `_CameraGate`, which lets only `pan` through, plus the BACK press
  and the nav targets ensure_home needs to leave a screen it did not expect; it refuses every other tap,
  every hold and every swipe;
- the drag count is capped (`max_drags`, at most the gate's per-cycle swipe cap) and drags are reserved
  for the way back;
- any failure (view never at rest, camera lost, a drag that overshoots, not on the plain city) stops the
  drags and the camera is brought back to the start view (`CityCamera.recover`, drags only, using the drags
  the run kept back for it). If that worked the result is "skipped" with the reason; if the camera could not
  be brought back the result is "failed" ("camera lost ...": red on the status page, ERROR in the log). Either
  way it waits the full interval.
"""
from __future__ import annotations

import dataclasses
import logging
from datetime import datetime, timedelta
from pathlib import Path

import cv2

from ksbot import navigation
from ksbot.city_camera import EDGE_FRACTION, RECOVERY_EXTRA, CityCamera, DragCapReached, write_json
from ksbot.device import TapOutcome
from ksbot.model import Target
from ksbot.navigation import DryRunStop, GaveUp, NavigationError
from ksbot.state import State
from ksbot.tasks.base import Context, TaskResult
from ksbot.tasks.reward_survey import LEAVE_NAV

log = logging.getLogger("ksbot.city_camera_survey")

STEP_X = 300  # camera move along a row (the screen is 720 wide: 420 px overlap with the previous stop)
STEP_Y = 340  # camera move to the next row (about 900 px of town is visible between the bars)
# (a move is made of as many DRAG_PX drags as it takes, each measured)
MAX_ROWS = 12
MAX_COLS = 12
SWIPE_RESERVE = 1  # keep this many of the gate's per-cycle swipes for other tasks


class _CameraGate:
    """Wraps the TapGate: `pan`, BACK and the ensure_home nav targets (LEAVE_NAV) only."""

    def __init__(self, gate) -> None:
        self._gate = gate
        self.tapped: list[str] = []
        self.panned = 0

    def _refused(self, what: str) -> TapOutcome:
        log.warning("city camera survey refused %s", what)
        return TapOutcome(False, False, f"city camera survey whitelist: {what}", None)

    def tap(self, target: Target, *, reason: str) -> TapOutcome:
        if target.kind != "nav" or target.name not in LEAVE_NAV:
            return self._refused(f"{target.kind}:{target.name}")
        outcome = self._gate.tap(target, reason=reason)
        if not outcome.refused:
            self.tapped.append(target.name)
        return outcome

    def back(self, *, reason: str) -> TapOutcome:
        return self._gate.back(reason=reason)

    def hold(self, target: Target, seconds: float, *, reason: str) -> TapOutcome:
        return self._refused("hold")

    def swipe(self, *, reason: str, up: bool = False, distance: int | None = None) -> TapOutcome:
        return self._refused("swipe")

    def pan(self, dx: int, dy: int, *, reason: str) -> TapOutcome:
        outcome = self._gate.pan(dx, dy, reason=reason)
        if not outcome.refused:
            self.panned += 1
        return outcome


class CityCameraSurveyTask:
    name = "city_camera_survey"

    def __init__(self, config) -> None:
        self.config = config

    @property
    def _cfg(self):
        return self.config.tasks.city_camera_survey

    # ------------------------------------------------------------ scheduling
    def next_due(self, state: State, now: datetime) -> datetime | None:
        if state.city_camera_survey_last is None:
            return now
        return state.city_camera_survey_last + timedelta(hours=self._cfg.interval_hours)

    # ------------------------------------------------------------ run
    def run(self, ctx: Context) -> TaskResult:
        if ctx.gate is None:
            return TaskResult("skipped", self.next_due(ctx.state, ctx.now()), "no tap gate (observe-only)")
        gate = _CameraGate(ctx.gate)
        cctx = dataclasses.replace(ctx, gate=gate)
        stamp = ctx.now().strftime("%Y%m%d-%H%M%S")
        report: dict = {"stamp": stamp, "steps": []}
        retry_soon = False
        cam: CityCamera | None = None
        try:
            try:
                navigation.ensure_home(cctx)
                cap = self._cap(ctx)
                cam = CityCamera(cctx, max_drags=cap, stamp=stamp, debug_frames=self._cfg.debug_frames)
                note = self._survey(cctx, cam, stamp, report)
                status = "ok"
            except DryRunStop:
                raise
            except GaveUp as e:  # disconnected / unknown screen: nothing was dragged, look again soon
                log.warning("city camera survey: gave up: %s", e)
                note, status, retry_soon = f"gave up ({e})", "skipped", True
            except NavigationError as e:  # CameraError, a gate refusal, ensure_home failing ...
                log.warning("city camera survey: stopped: %s: %s", type(e).__name__, e)
                note, status = f"stopped ({type(e).__name__}: {e})", "skipped"
                report["stopped"] = note
            except Exception as e:  # noqa: BLE001 - any bug or I/O error must still reach the recovery below
                log.exception("city camera survey: unexpected error")
                note, status = f"error ({type(e).__name__}: {e})", "failed"
                report["stopped"] = note
            finally:
                self._home(cctx)  # close whatever opened; the camera can only be recovered on the plain city
            if cam is not None:
                note, status = self._recover(cam, report, note, status)
        except DryRunStop as e:
            ctx.log.info("city camera survey dry-run: %s", e)
            return TaskResult("dry_run_stopped", None, str(e)[:300])
        finally:
            if cam is not None:
                report["drags"] = cam.events
            self._write_report(ctx, stamp, report)
        now = ctx.now()
        if ctx.live:  # a dry run must never make a later live run think the survey is done
            ctx.state.city_camera_survey_last = (
                now - timedelta(hours=self._cfg.interval_hours) + timedelta(hours=1) if retry_soon else now)
        ctx.log.info("city camera survey: %s (drags: %d, taps: %s)", note, gate.panned, gate.tapped)
        return TaskResult(status, self.next_due(ctx.state, now), note[:300])

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _recover(cam: CityCamera, report: dict, note: str, status: str) -> tuple[str, str]:
        """Bring the camera back to the start view if it is not there. Unrecovered = 'failed' (camera lost)."""
        if not cam.displaced():
            return note, status
        rec = cam.recover()
        report["recovery"] = dataclasses.asdict(rec)
        if not rec.recovered:
            log.error("city camera survey: CAMERA LOST, could not bring the view back: %s", rec.message)
            return f"camera lost: {rec.message} (survey: {note})", "failed"
        log.warning("city camera survey: camera recovered: %s (%d drags)", rec.message, rec.drags)
        return f"{note}; camera recovered ({rec.message}, {rec.drags} drags)", status

    def _cap(self, ctx: Context) -> int:
        """The run's drag cap: the config value, but never the last swipes of the gate's per-cycle cap."""
        cap = self._cfg.max_drags
        budget = getattr(ctx.gate, "budget", None)
        if budget is not None:
            cap = min(cap, budget.swipes_remaining() - SWIPE_RESERVE)
        return max(cap, 0)

    @staticmethod
    def _home(ctx: Context) -> None:
        try:
            navigation.ensure_home(ctx)
        except DryRunStop:
            raise
        except NavigationError as e:
            log.warning("city camera survey: could not get back home: %s", e)

    @staticmethod
    def _write_report(ctx: Context, stamp: str, report: dict) -> None:
        try:
            d = Path(ctx.config.shots_dir)
            d.mkdir(parents=True, exist_ok=True)
            write_json(d / f"camera-{stamp}.json", report)
        except Exception:  # noqa: BLE001 - the log is a convenience
            log.exception("could not write the camera survey log")

    @staticmethod
    def _shot(ctx: Context, cam: CityCamera, stamp: str, report: dict, label: str, **info) -> None:
        """Save the native frame of the current stop and log it (step index in the name)."""
        index = len(report["steps"])
        name = f"camera-{stamp}-{index:02d}-{label}.png"
        d = Path(ctx.config.shots_dir)
        d.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(d / name), cam.frame.image)
        offset = None if cam.pos is None else [round(cam.pos[0]), round(cam.pos[1])]
        report["steps"].append({"index": index, "label": label, "file": name, "offset": offset, **info})
        ctx.log.info("camera survey shot %s offset=%s %s", name, offset, info)

    # ------------------------------------------------------------ the survey
    def _survey(self, ctx: Context, cam: CityCamera, stamp: str, report: dict) -> str:
        if cam.max_drags is not None and cam.max_drags < 4:
            raise DragCapReached(f"only {cam.max_drags} swipes left in this cycle: not enough for a survey")
        cam.look()
        self._shot(ctx, cam, stamp, report, "home")  # where the run started; its offset is known below
        cam.go_to_corner()
        report["home_offset"] = [round(v) for v in cam.home]
        report["steps"][0]["offset"] = report["home_offset"]
        self._shot(ctx, cam, stamp, report, "corner", commanded=None, measured=[0, 0])
        why = self._sweep(ctx, cam, stamp, report)
        report["stopped"] = why
        # back to the start view in one move from here (not via the corner again: it costs drags and the
        # camera position is tracked); a failure here only leaves the camera elsewhere, which is harmless
        ret = cam.move_by(-cam.net[0], -cam.net[1])
        report["return"] = {"reached": ret.reached, "drags": ret.drags,
                            "left_at": [round(v) for v in cam.pos]}
        return (f"ok ({len(report['steps']) - 2} sweep stops, {cam.drags} drags; sweep ended: {why}; "
                f"back at the start view: {ret.reached})")

    def _step(self, ctx: Context, cam: CityCamera, stamp: str, report: dict, delta: tuple[int, int],
              label: str) -> bool | str:
        """One sweep move of the camera by `delta`. False = the cap leaves no room for it plus the way back;
        'edge' = the view did not move (the town ends here); True = moved and a shot was saved."""
        if cam.max_drags is not None:
            net_after = (cam.net[0] + delta[0], cam.net[1] + delta[1])
            need = cam.drags_needed(*delta) + cam.drags_needed(*net_after) + RECOVERY_EXTRA
            if cam.drags + need > cam.max_drags:
                return False
        try:
            res = cam.move_by(delta[0], delta[1])
        except DragCapReached:
            return False
        along = 0 if delta[0] else 1
        if abs(res.moved[along]) < EDGE_FRACTION * abs(delta[along]):
            return "edge"
        self._shot(ctx, cam, stamp, report, label,
                   commanded=list(delta), measured=[round(v) for v in res.moved], drags=res.drags)
        return True

    def _sweep(self, ctx: Context, cam: CityCamera, stamp: str, report: dict) -> str:
        direction = 1
        for row in range(MAX_ROWS):
            for _ in range(MAX_COLS):
                r = self._step(ctx, cam, stamp, report, (direction * STEP_X, 0), "row")
                if r is False:
                    return "drag cap (the rest is kept for the way back)"
                if r == "edge":
                    break
            r = self._step(ctx, cam, stamp, report, (0, STEP_Y), "down")
            if r is False:
                return "drag cap (the rest is kept for the way back)"
            if r == "edge":
                return "bottom edge reached"
            direction = -direction
        return "row limit"
