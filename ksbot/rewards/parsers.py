"""Parsers and navigation-only finders for the daily-reward screens (see ksbot/rewards/__init__.py).

Every finder returns a Target found in the frame it was given, only on the screen it belongs to
(checked with screens.identify, which is OCR-cached for that frame), and only a "nav" target whose
name is in safety.NAV_TARGETS. Claim-side facts are returned as plain data, never as Targets that
the gate would accept.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import timedelta

import cv2
import numpy as np

from .. import regions as R
from .. import screens
from . import private
from ..model import Box, Frame, Target
from ..screens import Screen, _first, _has, _target
from ..vision import (
    OcrToken,
    button_body,
    find_text,
    line_text,
    match_template,
    ocr,
    parse_duration,
)

THRESHOLD = screens.TEMPLATE_THRESHOLD
ACTIVITY_THRESHOLDS = (40, 80, 120, 160, 215, 270, 325)  # chest points seen on the reference capture
# A locked (greyed) Claim All button is darker and desaturated compared with an armed one. Measured on the
# native capture of an armed button: mean V 160, mean S 171 (hue ~70, bright green). A greyed copy of the
# same pixels has S 0 and V <= 122. Locked unless BOTH the brightness and the saturation are armed-like,
# so either signal alone is enough to refuse the tap.
_DIM_MEAN_V = 130
_DIM_MEAN_S = 100


def _hit(frame: Frame, name: str, region: Box):
    """(score, box) of a private template inside `region`, or None (also when it is not cut)."""
    tpl = private.template(name)
    return None if tpl is None else match_template(frame.image, tpl, region, THRESHOLD)


# ------------------------------------------------------------------- nav finders


def _on(frame: Frame, *wanted: Screen) -> bool:
    return screens.identify(frame) in wanted


def find_panel_daily_tab(frame: Frame) -> Target | None:
    """The "Daily" tab of the open side panel (only while the panel is open)."""
    if not _on(frame, Screen.HOME_PANEL_OPEN):
        return None
    return screens._label_target(frame, R.PANEL_TABS_ROW, r"^daily$", "panel_daily_tab", (24, 10, 24, 10))


def find_quest_scroll(frame: Frame) -> Target | None:
    """The quest scroll icon, bottom left of the city or the world map (the badge number and the
    quest text next to it are outside the box). The city and the map draw it differently."""
    if not _on(frame, Screen.HOME, Screen.WORLD_MAP):
        return None
    best = None
    for tpl in ("quest_scroll_city", "quest_scroll_world"):
        hit = _hit(frame, tpl, R.QUEST_SCROLL_SEARCH)
        if hit is not None and (best is None or hit[0] > best[0]):
            best = hit
    if best is None:
        return None
    return _target(frame, "nav", "quest_scroll", best[1], ocr(frame.image), best[0])


def find_quest_tab(frame: Frame, tab: str) -> Target | None:
    """The "Growth" / "Daily" tab under the quest window (name quest_tab_<tab>)."""
    if tab not in ("growth", "daily") or not _on(frame, Screen.QUEST_WINDOW):
        return None
    return screens._label_target(frame, R.QUEST_TABS_ROW, rf"^{tab}$", f"quest_tab_{tab}",
                                 (40, 18, 40, 18))


def find_intel_compass(frame: Frame) -> Target | None:
    """The compass that opens the Intel Mission screen: the grey button on the world map, or the
    bubble floating over the Watchtower in the city (nav name intel_compass either way)."""
    screen = screens.identify(frame)
    if screen == Screen.WORLD_MAP:
        tpl, region = "intel_compass_world", R.INTEL_COMPASS_WORLD_SEARCH
    elif screen == Screen.HOME:
        tpl, region = "intel_compass_bubble", R.INTEL_BUBBLE_SEARCH
    else:
        return None
    hit = _hit(frame, tpl, region)
    if hit is None:
        return None
    return _target(frame, "nav", "intel_compass", hit[1], ocr(frame.image), hit[0])


# ------------------------------------------------------------------ city bubbles


@dataclass(frozen=True)
class CityBubbles:
    intel: Target | None  # compass bubble over the Watchtower (navigation only)
    # A chest bubble over the Storehouse. Tapping it IS the claim, so this stays None until Stage 2:
    # there is no native capture of it to build a detector on (only a phone screenshot).
    storehouse: bool | None = None


STOREHOUSE_THRESHOLD = 0.85  # stricter than the nav templates: tapping the bubble IS the claim


def find_storehouse_bubble(frame: Frame) -> Target | None:
    """The chest bubble over the Storehouse in the city, from the PRIVATE template "storehouse_bubble"
    (no native capture exists yet: cut one from a survey shot). None when the template is not cut,
    off the plain city, below the threshold or when any text sits inside the box. Nav name
    "storehouse_bubble"; only rewards_storehouse taps it."""
    if not _on(frame, Screen.HOME):
        return None
    tpl = private.template("storehouse_bubble")
    if tpl is None:
        return None
    hit = match_template(frame.image, tpl, R.STOREHOUSE_BUBBLE_SEARCH, STOREHOUSE_THRESHOLD)
    if hit is None:
        return None
    target = _target(frame, "nav", "storehouse_bubble", hit[1], ocr(frame.image), hit[0])
    return target if not target.texts else None


def city_bubbles(frame: Frame) -> CityBubbles:
    home = _on(frame, Screen.HOME)
    store = None
    if home and private.template("storehouse_bubble") is not None:
        store = find_storehouse_bubble(frame) is not None
    return CityBubbles(find_intel_compass(frame) if home else None, store)


# ------------------------------------------------------------------ recruit screen


@dataclass(frozen=True)
class RecruitScreen:
    texts: tuple[str, ...]  # every token read (for the log)
    # The button whose OWN text is exactly "Free": kind "button", name "Free". None when there is not
    # exactly one such button or when any other text (a digit, a price, a gem word, "x10") sits inside
    # its body. Tapping it IS the free recruit (rewards_daily_panel, recruit_free only).
    free_button: Target | None
    # The "Daily free recruitments: N" counter of the Advanced card (None when not read). A free recruit
    # is verified by this number going down (the button stays while free recruits are left).
    free_left: int | None = None


_PAID_WORDS = re.compile(r"\d|gem|x\s*\d|buy|pay|price|purchase", re.IGNORECASE)
# The green button reads "Recruit x1" over "Free" (real capture). That label is the one extra text allowed
# inside the body; the orange key-cost button has no "Free" token and any key count ("x1") or "times" text
# inside the body still fails closed.
_FREE_LABEL = "recruitx1"
_FREE_LEFT = re.compile(r"^dailyfreerecruitments:?(\d{1,2})$")


def parse_recruit_screen(frame: Frame) -> RecruitScreen | None:
    """The hero recruit screen (text anchor only, no capture). Fails closed on the Free button."""
    if not _on(frame, Screen.RECRUIT):
        return None
    tokens = ocr(frame.image)
    seeds = [t for t in tokens if t.compact == "free" and t.center[1] > 260]
    free = None
    if len(seeds) == 1:
        body = button_body(frame.image, seeds[0].box)
        inside = [t for t in tokens if screens.boxes_overlap(t.box, body)]
        if (all(t.compact in ("free", _FREE_LABEL) for t in inside)
                and not any(_PAID_WORDS.search(t.text) for t in inside if t.compact != _FREE_LABEL)):
            free = _target(frame, "button", "Free", body, tokens, seeds[0].score)
    counts = [int(m.group(1)) for t in tokens if (m := _FREE_LEFT.match(t.compact))]
    return RecruitScreen(tuple(t.text for t in tokens), free, counts[0] if len(counts) == 1 else None)


# --------------------------------------------------------- side panel, Daily tab


@dataclass(frozen=True)
class DailyRow:
    label: str
    kind: str  # "free" | "completed" | "timer" | "other" | "unknown"  (what the row's second line says)
    texts: tuple[str, ...]  # every token of the row, label first
    remaining: timedelta | None
    tick: bool  # a green tick on the row's arrow (a finished or claimable reward)
    arrow: Target | None  # nav "daily_recruit_arrow" (opens the recruit screen only); recruit rows only
    # nav "my_rewards_claim": the green tick of a My Rewards row (Online Rewards, Gourmet Feast ...), only
    # when the row reads completed / complete / claimable AND the tick is present. Tapping it IS the claim
    # (rewards_daily_panel). Rows outside the My Rewards section never get one.
    claim: Target | None = None


@dataclass(frozen=True)
class PanelDaily:
    online: DailyRow | None  # the "Online Rewards" row
    other_rewards: tuple[DailyRow, ...]  # rest of "My Rewards" (Gourmet Feast ...)
    recruit: tuple[DailyRow, ...]  # rows under "Recruit Heroes" (Advanced, Epic ...)
    my_rewards: tuple[DailyRow, ...] = ()  # every row of the "My Rewards" section, top to bottom


def _green_tick_at(image: np.ndarray, cy: int) -> bool:
    ax, _, aw, _ = R.PANEL_ARROW_COLUMN
    y0 = max(0, cy - 30)
    hsv = cv2.cvtColor(image[y0:cy + 30, ax:ax + aw], cv2.COLOR_BGR2HSV)
    green = (hsv[..., 0] >= 45) & (hsv[..., 0] <= 80) & (hsv[..., 1] > 110) & (hsv[..., 2] > 110)
    return int(green.sum()) >= 40


def _daily_row(frame: Frame, row: screens.QueueRow, with_arrow: bool, claimable: bool = False) -> DailyRow:
    texts = row.texts
    rest = texts[1:]
    kind, remaining = "unknown", None
    for t in rest:
        key = re.sub(r"[^a-z]", "", t.lower())
        if key == "free":
            kind = "free"
            break
        if key.startswith("complete"):
            kind = "completed"
            break
        if key.startswith("claim"):
            kind = "claimable"
            break
        d = parse_duration(t)
        if d is not None:
            kind, remaining = "timer", d
            break
        kind = "other"
    cy = row.box[1] + row.box[3] // 2 if row.box[3] else (
        row.arrow.box[1] + row.arrow.box[3] // 2 if row.arrow else 0)
    arrow = replace(row.arrow, name="daily_recruit_arrow") if (with_arrow and row.arrow) else None
    tick = _green_tick_at(frame.image, cy) if cy else False
    claim = None
    if claimable and tick and kind in ("completed", "claimable"):
        ax = R.PANEL_ARROW_COLUMN[0] + 12
        claim = _target(frame, "nav", "my_rewards_claim", (ax, cy - 25, 46, 50),
                        ocr(frame.image), 0.0)
    return DailyRow(texts[0] if texts else "", kind, tuple(texts), remaining, tick, arrow, claim)


def parse_panel_daily(frame: Frame) -> PanelDaily | None:
    """The open side panel's Daily tab; None unless the panel is open and one of its section
    headers ("My Rewards" / "Recruit Heroes") is read (so never on the Town tab)."""
    if not _on(frame, Screen.HOME_PANEL_OPEN):
        return None
    tokens = ocr(frame.image, R.PANEL_AREA)
    left = [t for t in tokens if t.box[0] < R.PANEL_HEADER_MAX_X]
    if not (find_text(left, r"^myrewards$") or find_text(left, r"^recruitheroes$")):
        return None
    mine = screens.parse_section(frame, (r"^myrewards$", (r"^conquer$", r"^recruitheroes$")))
    recruit = screens.parse_section(frame, (r"^recruitheroes$", ()))
    rows = [_daily_row(frame, r, with_arrow=False, claimable=True) for r in mine]  # My Rewards only
    online = next((r for r in rows if re.sub(r"[^a-z]", "", r.label.lower()) == "onlinerewards"), None)
    others = tuple(r for r in rows if r is not online)
    return PanelDaily(online, others, tuple(_daily_row(frame, r, with_arrow=True) for r in recruit),
                      tuple(rows))


# ------------------------------------------------------------------ quest window


@dataclass(frozen=True)
class QuestMission:
    text: str
    progress: tuple[int, int] | None  # "(0 / 5)" -> (0, 5)
    button: str | None  # label of the button on the row ("Go", "Claim", ...), as read
    # button "Claim": only when that button's label reads exactly Claim (never Go) and no other text
    # sits inside its body. Tapping it IS the claim (rewards_quests).
    claim: Target | None = None


@dataclass(frozen=True)
class QuestWindow:
    tab: str | None  # "daily" | "growth" | None (title not read)
    refreshes_in: timedelta | None  # Daily tab: "Refreshes In: hh:mm:ss"
    activity_points: int | None  # Daily tab: the number under the star at the left of the bar
    chests: tuple[int, ...]  # chest thresholds read (40, 80, ... 325)
    missions: tuple[QuestMission, ...]
    close_x: Target | None
    growth_tab: Target | None
    daily_tab: Target | None


_PROGRESS = re.compile(r"\(\s*(\d[\d,]*)\s*/\s*(\d[\d,]*)\s*\)")


def parse_quest_window(frame: Frame) -> QuestWindow | None:
    """The quest scroll's window (Growth or Daily tab). Regions are guesses (no native capture):
    values come from text anchors, a value that is not read is None."""
    if not _on(frame, Screen.QUEST_WINDOW):
        return None
    tokens = ocr(frame.image)
    title = next((t.compact for t in find_text(tokens, r"^(daily|growth)$", R.QUEST_HEADER)), None)
    refresh = _first(tokens, r"refreshesin")
    remaining = parse_duration(line_text(tokens, refresh)) if refresh is not None else None

    digits = [t for t in find_text(tokens, r"^\d{1,4}$", R.QUEST_POINTS_AREA)]
    chests = tuple(sorted({int(t.text) for t in digits if int(t.text) in ACTIVITY_THRESHOLDS}))
    points = None
    if chests:
        left = [t for t in digits if int(t.text) not in ACTIVITY_THRESHOLDS
                and t.center[0] < min(c.center[0] for c in digits if int(c.text) in ACTIVITY_THRESHOLDS)]
        if left:
            points = int(min(left, key=lambda t: t.box[0]).text)

    buttons = find_text(tokens, r"^(go|claim)$")
    missions = []
    for t in find_text(tokens, _PROGRESS.pattern):
        m = _PROGRESS.search(t.text)
        below = [b for b in buttons if 0 <= b.center[1] - t.center[1] <= 130 and b.center[0] > 450]
        seed = min(below, key=lambda b: b.center[1] - t.center[1]) if below else None
        btn = seed.text if seed is not None else None
        prog = (int(m[1].replace(",", "")), int(m[2].replace(",", ""))) if m else None
        claim = None
        if seed is not None and seed.compact == "claim":
            body = button_body(frame.image, seed.box)
            inside = [x for x in tokens if screens.boxes_overlap(x.box, body)]
            if all(x.compact == "claim" for x in inside):
                claim = _target(frame, "button", "Claim", body, tokens, seed.score)
        missions.append(QuestMission(t.text, prog, btn, claim))
    return QuestWindow(title, remaining, points, chests, tuple(missions),
                       screens.find_dialog_close_x(frame), find_quest_tab(frame, "growth"),
                       find_quest_tab(frame, "daily"))


# ---------------------------------------------------------------- Intel Mission


@dataclass(frozen=True)
class IntelMission:
    refreshes_in: timedelta | None
    # The Claim All button as read: kind "button", name "Claim All" (only rewards_intel taps it, and
    # only when it is not locked and its text is exactly Claim All). None if not read.
    claim_all: Target | None
    locked: bool | None  # True: the button is dim (greyed, padlock); None: no button read
    back_arrow: Target | None


def parse_intel_mission(frame: Frame) -> IntelMission | None:
    if not _on(frame, Screen.INTEL_MISSION):
        return None
    tokens = ocr(frame.image)
    refresh = _first(tokens, r"refreshesin")
    remaining = parse_duration(line_text(tokens, refresh)) if refresh is not None else None
    seed = _first(tokens, r"^claimall$", R.INTEL_CLAIM_ALL)
    claim = locked = None
    if seed is not None:
        body = button_body(frame.image, seed.box)
        claim = _target(frame, "button", "Claim All", body, tokens, seed.score)
        x, y, w, h = body
        hsv = cv2.cvtColor(frame.image[y:y + h, x:x + w], cv2.COLOR_BGR2HSV)
        locked = (float(hsv[..., 2].mean()) < _DIM_MEAN_V  # greyed-out button; no padlock template
                  or float(hsv[..., 1].mean()) < _DIM_MEAN_S)
    return IntelMission(remaining, claim, locked, screens.find_back_arrow(frame))
