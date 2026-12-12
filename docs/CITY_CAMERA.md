# City camera

Some buildings (Infirmary, the Watchtower compass bubble, Storehouse) are off screen in the city. The
User's idea: pick a corner, drag until the map stops (it clamps at its edge, so the camera position is
then KNOWN), and from there reach any building with the same fixed, calibrated drags every time.

Status: look-first. The mechanism (`ksbot/city_camera.py`) and a survey task
(`city_camera_survey`, ships **disabled**) exist; nothing else uses them yet. Wiring it into the
infirmary, storehouse or intel tasks is a later PR, after a survey has run on the real game.

## Design

- **Coordinates.** A camera offset is the distance from the corner view in native pixels: x to the
  right, y downwards, so the corner is (0, 0). Dragging the view by (dx, dy) (the sign convention of
  `TapGate.pan`) changes the offset by about (dx, dy).
- **Corner: top-left.** The existing town sweep (`citymap_capture`) already walks to the top-left, so
  both share one idea of "the corner". `go_to_corner` repeats a max-length diagonal drag toward it
  and stops when two drags in a row do not move the view (`frames_settled`). It is bounded
  (12 drags); if the view never comes to rest, it saves a screenshot to `logs/shots` and raises
  `CameraNotSettled`, and the task skips. While going it adds up the measured movement, so it also
  learns where the run started, as an offset from the corner.
- **Registration.** `measure_shift(a, b)` returns `(dx, dy, confidence)`: how far the world content
  moved from frame a to frame b (content at (x, y) in a and (x+dx, y+dy) in b). Dragging the view
  right by 100 gives about (-100, 0); the camera displacement is the negative. About thirty textured
  patches from the map area (never the HUD) are located in the other frame by normalised
  cross-correlation (coarse at quarter size, refined at full size) and vote; the largest group that
  agrees wins, so walking units and smoke only spoil their own patch. It works for any shift up to
  the overlap (a drag moves about 300-380 px) and is accurate to about 1-2 px. Confidence 0 means "no
  common content".
- **Calibrated moves.** `move_by(dx, dy)` drags in steps of at most `CITY_PAN_MAX`, measures what each
  drag really did, learns the movement per commanded pixel, and corrects with further drags (bounded).
  A drag cannot be shorter than `CITY_PAN_MIN` (80 px), so the best precision is about 40 px. A drag
  that moves nothing means the edge of the town (reported as `blocked`, not an error).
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

`ensure_home`, a screenshot of the start view, `go_to_corner`, then a serpentine sweep of fixed drags
(300 px along a row, 340 px to the next row), a screenshot at every stop, until the right and bottom
edges are reached or the drag cap is. Drags are reserved so the run can get back: it ends with one
`move_by` from where the sweep stopped to the start view (not via the corner again: fewer drags, and
the position is tracked). Shots go to `logs/shots/camera-<stamp>-<index>-<label>.png` (raw native frames)
and the log to `logs/shots/camera-<stamp>.json` (per stop: the offset from the corner, the drag
commanded, the movement measured, the confidence). Config (`config.yml`, all optional, off by default):

```yaml
city_camera_survey: {enabled: false, interval_hours: 24, max_drags: 28}
```

`max_drags` (1..30) counts every drag of the run; it is also limited to the gate's remaining per-cycle
swipes minus one, and a run with fewer than 4 usable swipes skips. Any failure (view never at rest, camera
lost, not on the plain city, STOP) ends the drags; the result is `skipped` (never red) and the survey
waits the full interval. A dry run stops at the first drag and does not set `city_camera_survey_last`.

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

## Tests

`tests/test_city_camera.py` uses a synthetic world (a large textured image cropped to 720x1280 and clamped
at its edges, with glide, animation and jitter options) to check registration (sign, size), settling, the
corner, the fail-safe, calibrated moves, refusals off the city, the safe rectangle, the task's gate and the
no-tap guarantee. The tests on real captures (same city view, a real frame moved by a known amount, two
views with no common content) need the private fixtures: run them with `KSBOT_REQUIRE_FIXTURES=1`.
