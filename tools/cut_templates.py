"""Cut ksbot/templates/*.png from the native fixtures in tests/fixtures/.

Run:  python tools/cut_templates.py  (from the project venv)
Boxes are (x, y, w, h) in native 720x1280 pixels. Templates are matched in grayscale
(UI overlay graphics are not tinted by the day/night cycle; see vision.match_template).
"""
import sys
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
OUT = ROOT / "ksbot" / "templates"

# name -> (fixture, box)
TEMPLATES = {
    # white right-pointing chevron on the closed left-edge tab (no red dot in the box)
    "panel_tab_right": ("home.png", (3, 532, 22, 36)),
    # white left-pointing chevron on the open panel's tab
    "panel_tab_left": ("home_panel_open.png", (454, 532, 22, 36)),
    # teal back arrow, top left of Alliance / War screens
    "back_arrow": ("alliance.png", (14, 14, 72, 54)),
    # white X in the tan title bar of the Auto-Join dialog
    "close_x": ("auto_join_locked.png", (650, 126, 36, 36)),
    # teal hex arrow of a queue row (Cavalry row: no red-dot badge on it)
    "queue_arrow": ("home_panel_open.png", (382, 612, 46, 50)),
    # crossed-swords icon of the "War" tile on the Alliance screen (its label is mis-OCRed)
    "war_tile_icon": ("alliance.png", (44, 644, 72, 70)),
}

# Reward-screen templates are PRIVATE (never committed): they are written to
# <private dir>/templates (see ksbot/rewards/private.py) and cut from a committed fixture or from a
# private native capture in <private dir>/fixtures. name -> (fixture, box, private source?)
PRIVATE_TEMPLATES = {
    # quest scroll, bottom left of the city (badge number and quest text are outside the box)
    "quest_scroll_city": ("home.png", (10, 1042, 46, 44), False),
    # the quest scroll on the world map is a different icon (quill, no glow)
    "quest_scroll_world": ("world_map.png", (14, 1024, 52, 52), False),
    # grey compass button on the world map (right side) that opens the Intel Mission screen
    "intel_compass_world": ("world_map.png", (632, 930, 54, 58), False),
    # map icon of the "World" button in the city bottom bar (its label is often mis-read)
    # compass bubble floating over the Watchtower in the city (private capture)
    "intel_compass_bubble": ("city_watchtower_compass_native.png", (342, 318, 56, 56), True),
    # green "+" bubble over the Infirmary (injured troops waiting) and the handshake bubble that replaces it while
    # it heals (ask alliance help): the white body of each bubble, pointer and rim cut off (private captures)
    "infirmary_bubble": ("inf_1_native.png", (372, 452, 46, 46), True),
    "infirmary_ask_help": ("inf_3_native.png", (368, 452, 46, 46), True),
}


def cut_one(args: list[str]) -> None:
    """--cut NAME FIXTURE X Y W H: cut one private template from a native capture in the private
    fixtures folder (e.g. storehouse_bubble from a survey shot copied there)."""
    sys.path.insert(0, str(ROOT))
    from ksbot.rewards import private

    name, fixture, *box = args
    x, y, w, h = (int(v) for v in box)
    src = private.fixture_path(fixture.removesuffix(".png"))
    img = cv2.imread(str(src))
    if img is None:
        raise SystemExit(f"cannot read {src}")
    out = private.template_path(name)
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), img[y:y + h, x:x + w])
    print(f"private {name}.png <- {src.name} {x},{y},{w},{h}")


def main() -> None:
    if len(sys.argv) == 8 and sys.argv[1] == "--cut":
        return cut_one(sys.argv[2:])
    OUT.mkdir(parents=True, exist_ok=True)
    for name, (fixture, (x, y, w, h)) in TEMPLATES.items():
        img = cv2.imread(str(FIXTURES / fixture))
        if img is None:
            raise SystemExit(f"missing fixture {fixture}")
        cv2.imwrite(str(OUT / f"{name}.png"), img[y:y + h, x:x + w])
        print(f"{name}.png <- {fixture} {x},{y},{w},{h}")
    sys.path.insert(0, str(ROOT))
    from ksbot.rewards import private

    out = private.template_path("x").parent
    out.mkdir(parents=True, exist_ok=True)
    for name, (fixture, (x, y, w, h), is_private) in PRIVATE_TEMPLATES.items():
        src = private.fixture_path(fixture[:-4]) if is_private else FIXTURES / fixture
        img = cv2.imread(str(src))
        if img is None:
            print(f"skipped {name}: cannot read {src}")
            continue
        cv2.imwrite(str(private.template_path(name)), img[y:y + h, x:x + w])
        print(f"private {name}.png <- {src.name} {x},{y},{w},{h}")


if __name__ == "__main__":
    main()
