# City camera

Some buildings (Infirmary, the Watchtower compass bubble, Storehouse) are off screen in the city. The
User's idea: pick a corner, drag until the map stops (it clamps at its edge, so the camera position is
then KNOWN), and from there reach any building with the same fixed, calibrated drags every time.

Status: look-first. The mechanism (`ksbot/city_camera.py`) and a survey task (`city_camera_survey`)
exist; nothing else uses them yet. Wiring it into the infirmary, storehouse or intel tasks is a later PR,
after a survey has run on the real game.

## What went wrong on the first live run (2026-12-12), and what changed

The first run (380 px drags, view settled by "two frames agree") logged `moved (0, 0) conf 1.00` for a
drag that had really moved the view, `moved (-68, 56) conf 0.50`, another `(0, 0)`, then "frames do not
overlap". The camera was left far from the town (a waterfall and a shipwreck on screen), and the
two saved frames could not show what happened in between.

Diagnosis (from the code and the two saved frames; the in-between frames were not kept, so the cause of the
`(0, 0)` readings is the most likely one, not proven):

- `TapGate.pan` is synchronous (`adb shell input swipe` returns after the 700 ms gesture), so the swipe was
  not "async". About 20-30 s passed between a drag and its log line: five frames (each a screenshot plus an
  OCR identify under a loaded emulator) before two agreed. The view was therefore still changing for most of
  that time (gliding, or the game catching up on input).
- `(0, 0)` with confidence 1.0 needs six patches that all match at zero shift, i.e. content that was really
  the same in both frames. The patch grid avoids the HUD, so this was the world itself: the "after" frame was
  taken before the view had moved (the game lags behind the input), or the frame was frozen. The old settle
  rule accepted two identical frames as "at rest", and the next drag then started from that stale frame.
  Nothing checked the shift against the pictures.
- The 380 px drags let the game glide on, so the totals were not predictable and a later measure ("frames do not
  overlap") was the first sign.
- Not supported: static overlay content outside `UI_BLOCKS` (the HUD, builder card, chat and bottom bar are
  all covered); a change of zoom (the two frames show the same scale: HUD, timers and building proportions
  match).

Changes: registration is checked for sanity before it is believed (`register`); drags are small (200 px, the
first 100 px) and the response is learned before big moves; a drag is not "at rest" until frames have agreed
twice and the view has had time to start moving; the "before" frame of every drag is taken fresh; a jump of
more than twice the commanded movement, or any measure that cannot be trusted, stops the run; the camera is
brought back to the start view when the run stops for any reason, and a camera that cannot be brought back is
a red failure; every drag keeps its frames and a JSON record.

## Design

- **Coordinates.** A camera offset is the distance from the corner view in native pixels: x to the
  right, y downwards, so the corner is (0, 0). Dragging the view by (dx, dy) (the sign convention of
  `TapGate.pan`) changes the offset by about (dx, dy).
- **Corner: top-left.** The existing town sweep (`citymap_capture`) already walks to the top-left, so
  both share one idea of "the corner". `go_to_corner` drags toward it (first a 100 px calibration drag, then
  200 px diagonal drags) and stops when two drags in a row do not move the view. "Did not move" only counts
  when the registration is trustworthy (identical frames after the settle wait); a lost or untrusted measure
  is never read as "the edge". It is bounded (16 drags); if the view never comes to rest, it saves a
  screenshot to `logs/shots` and raises `CameraNotSettled`. While going it adds up the measured movement, so
  it also learns where the run started, as an offset from the corner.
- **Registration.** `measure_shift(a, b)` returns `(dx, dy, confidence)`: how far the world content
  moved from frame a to frame b (content at (x, y) in a and (x+dx, y+dy) in b). Dragging the view
  right by 100 gives about (-100, 0); the camera displacement is the negative. About thirty textured
  patches from the map area (never the HUD) are located in the other frame by normalised
  cross-correlation (coarse at quarter size, refined at full size) and vote; the largest group that
  agrees wins, so walking units and smoke only spoil their own patch. It works for shifts up to about 350 px
  (diagonal; more along one axis) and is accurate to about 1-2 px. Confidence 0 means "no common content".
- **Trusting a registration (`register`).** The vote alone is not believed. Identical frames (under 0.5%
  of the central pixels differ) are "no movement". Otherwise the vote needs confidence >= 0.5, the overlap
  (HUD masked) must still correlate once the shift is undone (zero-mean normalised correlation >= 0.5; for a
  zero shift on frames that are not identical >= 0.8, real same-view captures with animation score
  0.84-0.95 and a view moved by 10 px or more scores below 0.55), at least 15% of the map area must overlap, and
  a confident phase correlation (response >= 0.5) must agree within 3 px. Anything else is untrusted: the
  drag raises `CameraLost`. The phase shift, correlation and differing-pixel share are logged per drag.
- **Drags and the glide.** Drags are `DRAG_PX` = 200 per axis (the gate allows 380, which the game glided
  past), the first of a run `CALIB_PX` = 100 (never below `CITY_PAN_MIN` = 80). The first measured drag
  of an axis sets its gain (view px per commanded px); later ones are blended. A measured move above 2x the
  commanded movement (3x before the gain is known) plus 30 px, or against the drag direction, raises
  `CameraOvershoot` and the run stops (the position is still known: it was measured).
- **Settle rule.** After a drag, frames are taken until two consecutive pairs agree (`frames_settled`).
  While the frames still look like the "before" view, agreement is not counted for the first 5 frames (the game
  may simply not have started to move), so "it did not move" takes at least 7 frames. Bounded by 10 frames and
  60 s (`CameraNotSettled`, which also saves a frame). Every drag also starts from a FRESH frame: if the view
  moved since the last rested frame (a glide that outlived the wait), that movement is measured and added
  first; if it cannot be measured the camera is lost.
- **Calibrated moves.** `move_by(dx, dy)` drags in steps of at most `DRAG_PX`, measures what each
  drag really did, learns the movement per commanded pixel, and corrects with further drags (bounded).
  A drag cannot be shorter than `CITY_PAN_MIN` (80 px), so the best precision is about 40 px. A drag
  that moves nothing means the edge of the town (reported as `blocked`, not an error).
- **Drag cap and the recovery reserve.** `max_drags` counts every drag. A normal drag is refused
  (`DragCapReached`) when the drags still needed to return to the start view (plus 2) would no longer fit;
  recovery may use that reserve. With the 28-drag cap a survey of a large town ends early ("drag cap") rather
  than leave the camera away.
- **Named targets.** `scroll_to(name)` goes to the corner (if the position is unknown) and then to
  the target's offset, read from the untracked `private/city_offsets.yml`. A missing file or name is a
  quiet skip: nothing is dragged.

  ```yaml
  targets:
    <target-name>: [x, y]   # camera offset from the corner view, native px
  ```

## Safety (approved by the User, 2026-12-12)

Camera movement is swipe/drag gestures only, never a tap, and only through the existing
`TapGate.pan`:

- only while the screen is the plain city (`Screen.HOME`; no panel, dialog or world map), checked by the
  camera before every drag and again by the gate;
- at most `CITY_PAN_MAX` (380) per axis and at least `CITY_PAN_MIN` (80) on the longer axis, slow (700 ms);
- **both ends of every drag (jitter included) must lie inside `regions.CITY_PAN_SAFE` =
  (60, 340, 600, 1000)**: clear of the top bar, the builder card and upgrade button at the top left, the
  right-hand icon column and its two lower buttons, the left growth-panel tab, the quest scroll, the chat
  strip and the bottom bar. The gate computes the real endpoints first, checks them, then sends. The
  widest allowed drag lands at x 122..518, y 422..818, so the rectangle changes nothing for the existing
  callers (`pan_to`, `citymap_capture`); it only refuses if the centre, jitter or a constant is ever
  changed to leave it;
- the tap budget and the per-cycle swipe cap (30) apply, STOP is honoured, dry-run sends nothing;
- the survey task wraps the gate in `_CameraGate`: only `pan` (plus BACK and the nav targets
  `ensure_home` needs to leave a screen it did not expect) pass; every other tap, every hold and every
  swipe is refused. The survey taps nothing itself.

Not changed: `CITY_PAN_MAX`, the swipe cap, the tap budgets, the allowlist, deny rules and gem check.

## The survey task (`city_camera_survey`)

`ensure_home`, a screenshot of the start view, `go_to_corner`, then a serpentine sweep (a 300 px camera move
along a row, 340 px to the next row, each made of as many 200 px drags as it takes), a screenshot at every
stop, until the right and bottom edges are reached or the drag cap is. Drags are reserved so the run can get
back: it ends with a `move_by` from where the sweep stopped to the start view (not via the corner again).
Stop shots go to `logs/shots/camera-<stamp>-<index>-<label>.png` (raw native frames) and the log to
`logs/shots/camera-<stamp>.json` (per stop: the offset from the corner, the move, the confidence; per drag
under `drags`: commanded, measured movement, confidence, correlation, differing share, phase cross-check,
settle frames and seconds, the net displacement, whether it is measured, the verdict, the frame file names,
and `recovery` when it ran). Config (`config.yml`, all optional):

```yaml
city_camera_survey: {enabled: true, interval_hours: 24, max_drags: 28, debug_frames: 40}
```

`max_drags` (1..30) counts every drag of the run; it is also limited to the gate's remaining per-cycle
swipes minus one, and a run with fewer than 4 usable swipes skips. A dry run stops at the first drag and does
not set `city_camera_survey_last`.

**Debug frames.** The first `debug_frames` drags (default 40, 0..200) keep their frames next to the stop
shots: `camera-<stamp>-d<NN>-before.png` (drag 1 only; the "before" of every later drag is the previous
"after") and `camera-<stamp>-d<NN>-after.png`, plus a `camera-<stamp>-lost-<NN>.png` or `-unsettled-<NN>.png` for
a drag that failed. About 1 MB each, git-ignored; delete old ones with the other shots.

**Recovery.** Whenever the run stops (lost, overshoot, never at rest, drag cap, an unexpected error, a
screen that is not the city), the survey first closes whatever opened (`ensure_home`) and then asks the camera
to `recover()`: drags only, using the drags kept in reserve, never a tap.
1. The measured displacement is reversed in verified drags; each frame is also matched against the first
   frame, the corner view and the last measured views, which corrects any drift.
2. If a drag could not be measured, the camera drags back along it (up to 4 drags) looking for a view whose
   position is known; failing that it drags to the corner and from there by the known offset of the start view
   (if the corner was reached earlier in the run).
3. Done when the camera is within 60 px of the start view, checked against the first frame when it overlaps.

**Result.** Completed: `ok`. Stopped but the camera is back: `skipped` with the reason and "camera recovered".
Camera not recovered (or the screen is not the city so it cannot be tried): `failed`, note "camera lost: ...",
an ERROR line in the log and a red task on the status page. Either way the survey waits the full interval
(no retry storm), and a failed survey needs a person to look at the game.

## Turning a survey into private offsets

1. Run the survey (the User enables it for one watched run), or feed `tools/city_offsets.py` a past one.
2. `python tools/city_offsets.py list logs/shots/camera-<stamp>.json` lists the stops.
   `python tools/city_offsets.py stitch logs/shots/camera-<stamp>.json` writes a quarter-size preview of
   the whole town to `private/city_stitch.png` (git-ignored) to find where things are.
3. Open the stop's shot where the target is visible, read the pixel (PX, PY) of it (the building, or the
   bubble above it), then
   `python tools/city_offsets.py offset logs/shots/camera-<stamp>.json --step <N> --px <PX> <PY> --name <target-name>`
   prints the line `<target-name>: [x, y]`: the camera offset from the corner that puts that pixel at the
   middle of the map area (`--at X Y` to choose another point). Paste it under `targets:` in
   `private/city_offsets.yml`.
4. The offsets file holds real positions, so it stays untracked (`private/` is git-ignored). Never commit
   it, the shots, or the stitched preview; docs and tests use placeholders only.

## Who depends on the camera position

Nothing yet uses `city_camera`. The other tasks do not drag the camera: construction, tech research and troop
training tap a queue arrow or tick in the growth panel, which makes the GAME move the camera to that building,
and then (`parse_building_at_camera`) tap the building at the screen centre once. They work from wherever the
camera is. `navigation.pan_to` / `citymap_capture` (panorama based) are not used by a running task. So a camera
left far from the town does not break these tasks, but they leave the camera where the game put it, and the survey must not leave it elsewhere.

## Proposals (need the User's approval; not implemented)

Recovering by drags alone cannot always work (a view flung away with no known frame in range, and the start
offset unknown). Things that would make it reliable, each needing a tap or a wider gesture:
- Tap the bottom-right World button and then Town (`world_town_button`): the game recentres the city on its
  default view. Two taps on allowlisted nav targets, but a tap on the plain city screen, so it is outside the
  drag-only scope.
- Tap a queue arrow in the growth panel (the game recentres on that building, as construction already does).
- Restart the game (the bot's existing recovery does this for other reasons): the city opens centred.
- A zoom-out gesture to see more of the town in one frame (a pinch is a different gesture).
- A longer drag only if the glide proves predictable: not proposed.

## Tests

`tests/test_city_camera.py` uses a synthetic world (a large textured image cropped to 720x1280 and clamped
at its edges, with glide, animation, jitter, lag, fling and jump options) to check registration (sign, size,
sanity: a zero shift on a changed view is rejected), settling, a delayed or late-moving view, the corner, the
fail-safe, overshoot, lost drags, recovery (reversal, search, by way of the corner), the 'failed' result, the
drag cap with the recovery reserve, the debug frames, calibrated moves, refusals off the city, the safe
rectangle, the task's gate and the no-tap guarantee (every swipe of every scenario ends inside
`CITY_PAN_SAFE`). The tests on real captures (same city view, a real frame moved by a known amount with and
without a static band, views with no common content, the start and lost views of the first live run) need the
private fixtures: run them with `KSBOT_REQUIRE_FIXTURES=1`.
