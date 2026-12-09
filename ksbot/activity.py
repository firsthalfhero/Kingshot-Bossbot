"""What each slot is actually doing, in words, for the status page. Pure text helpers."""
from __future__ import annotations

import re

_TITLE = re.compile(r"^(?P<name>.*?)\s*(?:lv\.?\s*(?P<lv>\d+))?\s*$", re.IGNORECASE)
_BUSY_SUFFIX = re.compile(r"\s*(?:upgrad|build|train|research|promot)ing\s*$", re.IGNORECASE)


MAX_BUILDING_LEVEL = 40  # a bigger number is a "Lv. 14" followed by the "(!)" icon read as a digit


def _level(digits: str) -> int | None:
    n = int(digits)
    if n > MAX_BUILDING_LEVEL and len(digits) > 1:
        n = int(digits[:-1])  # "140" -> 14
    return n if 0 < n <= MAX_BUILDING_LEVEL else None


def split_title(title: str) -> tuple[str, int | None]:
    """'Defense Tower Lv.9' -> ('Defense Tower', 9); no level read -> (title, None).
    A bare '14' / '.14' (the level alone) gives ('', 14); 'Lv.140' and 'Lv. 14 0' are level 14."""
    t = (title or "").strip()
    m = re.search(r"\s*lv\.?\s*\d+", t, re.IGNORECASE)
    levels = title_levels(t)
    if m:
        return t[:m.start()].strip(), (levels[0] if levels else None)
    if levels:
        return "", levels[0]
    return t, None


def title_levels(title: str) -> list[int]:
    """Every level a title could mean, most likely first: 'Lv.140' -> [14] (140 is impossible),
    'Lv.14' -> [14], 'Lv.30' -> [30, 3]; no level read -> []."""
    t = (title or "").strip()
    m = re.search(r"lv\.?\s*(\d+)", t, re.IGNORECASE) or re.match(r"^\W*(\d{1,3})\W*$", t)
    if not m:
        return []
    digits = m.group(1)
    out = []
    for d in (digits, digits[:-1]):  # the second: a "(!)" icon read as a trailing digit
        if d and 0 < int(d) <= MAX_BUILDING_LEVEL and int(d) not in out:
            out.append(int(d))
    return out


def pick_level(readings: list[list[int]], known: int | None) -> tuple[int | None, str]:
    """The level a building is at now, from one or more OCR readings (each a list of possible
    levels) and the level it should be at (known: the target of its last upgrade). Levels go up
    one at a time, so a reading that agrees with what we know wins; then a level two readings
    agree on; then the first reading. Returns (level, why)."""
    cands = [lv for r in readings for lv in r]
    if known is not None and known in cands:
        return known, "matches the last upgrade"
    for lv in cands:
        if sum(lv in r for r in readings) > 1:
            return lv, "two readings agree" if known is None else f"two readings agree, not the {known} expected"
    if cands:
        first = next(r[0] for r in readings if r)
        return first, "single reading" if known is None else f"single reading, not the {known} expected"
    return None, "no level read"


def building_from_row(label: str) -> str:
    """'Embassy Upgrading' -> 'Embassy' (the growth panel row's text)."""
    return _BUSY_SUFFIX.sub("", (label or "").strip()).strip()


def upgrade_text(title: str) -> tuple[str, str]:
    """('Defense Tower', 'Lv.9 -> Lv.10') from the upgrade screen's title, detail '' if no level."""
    name, lv = split_title(title)
    return name, (f"Lv.{lv} -> Lv.{lv + 1}" if lv is not None else "")


def level_detail(lv: int | None) -> str:
    return f"Lv.{lv} -> Lv.{lv + 1}" if lv is not None else ""


CAMP_TROOP = {"barracks": "infantry", "stable": "cavalry", "archeryrange": "archer", "range": "archer"}


def camp_upgrade_end(state, troop: str):
    """When the troop camp is being upgraded in a building queue, the time that upgrade is
    recorded to end (None if its end is unknown); returns False if it is not being upgraded.
    A camp being upgraded shows 'busy' with no timer, and cannot train until the upgrade ends."""
    for i in ("0", "1"):
        act = (state.activity or {}).get(f"queue:{i}") or {}
        name = re.sub(r"\s+", "", act.get("what") or "").lower()
        if CAMP_TROOP.get(name) == troop and (i in state.queue_end or act):
            return state.queue_end.get(i)
    return False
