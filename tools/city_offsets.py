"""Turn a city camera survey into private target offsets (docs/CITY_CAMERA.md).

The survey (tasks.city_camera_survey) saves native screenshots and logs/shots/camera-<stamp>.json with
the camera offset of every stop, measured from the top-left corner view. Run from the project venv:

  python tools/city_offsets.py list    logs/shots/camera-<stamp>.json
  python tools/city_offsets.py offset  logs/shots/camera-<stamp>.json --step 3 --px 410 520 --name <target>
  python tools/city_offsets.py stitch  logs/shots/camera-<stamp>.json [--out private/city_stitch.png]

`offset`: you looked at shot STEP, found the target at pixel (PX, PY) of that 720x1280 shot. Its position
in the corner view's coordinates is the stop's offset plus the pixel; the camera offset that puts it
at the screen point --at (default the middle of the map area) is that minus --at. Paste the printed
line under `targets:` in private/city_offsets.yml (untracked: it holds real positions). An offset
cannot be negative (the corner is the limit): such a target simply sits closer to the corner and is
printed clamped, with a note.

`stitch`: a quarter-size preview of the whole surveyed town for choosing pixels by eye (default
private/city_stitch.png, git-ignored). Where stops overlap, the later one wins; the fixed HUD (top
bar, side icons, bottom bar) is left out.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ksbot import regions as R  # noqa: E402

DEFAULT_AT = (360, 640)  # middle of the map area between the top bar and the chat / bottom bar


def load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def step_of(survey: dict, index: int) -> dict:
    for s in survey["steps"]:
        if s["index"] == index:
            return s
    raise SystemExit(f"no step {index}; have {[s['index'] for s in survey['steps']]}")


def target_offset(step_offset, px, at=DEFAULT_AT) -> tuple[int, int, bool]:
    """Camera offset from the corner that puts the pixel `px` of a shot taken at `step_offset` at the screen
    point `at`. Returns (x, y, clamped): negative values are clamped to 0 (the corner is the limit)."""
    raw = (step_offset[0] + px[0] - at[0], step_offset[1] + px[1] - at[1])
    return max(0, round(raw[0])), max(0, round(raw[1])), raw[0] < 0 or raw[1] < 0


def stitch(survey: dict, shots_dir: Path, scale: float = 0.25) -> np.ndarray:
    placed = [s for s in survey["steps"] if s.get("offset") is not None]
    w = int(max(s["offset"][0] for s in placed) + 720)
    h = int(max(s["offset"][1] for s in placed) + 1280)
    canvas = np.zeros((int(h * scale), int(w * scale), 3), np.uint8)
    x0, y0, x1, y1 = R.CITY_PAN_SAFE
    for s in placed:
        img = cv2.imread(str(shots_dir / s["file"]))
        if img is None:
            continue
        part = cv2.resize(img[y0:y1, x0:x1], None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        ox, oy = int((s["offset"][0] + x0) * scale), int((s["offset"][1] + y0) * scale)
        ph, pw = part.shape[:2]
        canvas[oy:oy + ph, ox:ox + pw] = part[:canvas.shape[0] - oy, :canvas.shape[1] - ox]
    return canvas


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "offset", "stitch"):
        p = sub.add_parser(name)
        p.add_argument("survey", type=Path, help="logs/shots/camera-<stamp>.json")
        if name == "offset":
            p.add_argument("--step", type=int, required=True)
            p.add_argument("--px", type=int, nargs=2, required=True, metavar=("X", "Y"))
            p.add_argument("--at", type=int, nargs=2, default=DEFAULT_AT, metavar=("X", "Y"))
            p.add_argument("--name", default="<target>")
        if name == "stitch":
            p.add_argument("--out", type=Path, default=ROOT / "private" / "city_stitch.png")
    args = ap.parse_args(argv)
    survey = load(args.survey)
    if args.cmd == "list":
        print(f"home view offset from the corner: {survey.get('home_offset')}; sweep ended: {survey.get('stopped')}")
        for s in survey["steps"]:
            print(f"{s['index']:>3}  {s['label']:<8} offset={s['offset']}  {s['file']}")
    elif args.cmd == "offset":
        step = step_of(survey, args.step)
        if step["offset"] is None:
            raise SystemExit("that step has no known offset")
        x, y, clamped = target_offset(step["offset"], args.px, tuple(args.at))
        print(f"  {args.name}: [{x}, {y}]")
        if clamped:
            print("# note: clamped to the corner; the target is near the top or left edge of the town", file=sys.stderr)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(args.out), stitch(survey, args.survey.parent))
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
