"""Rule: always train the highest tier that can be trained (the game remembers the last
selection, so after a promotion a plain Train would train Rookie troops). A locked tier ("Reach
Barracks Lv. 16 to unlock", Upgrade Now, no costs, no Train) is skipped, never trained."""
from datetime import timedelta
from pathlib import Path

import cv2
import pytest

from ksbot import screens
from ksbot.model import Frame
from ksbot.screens import Screen, TierSlot
from test_troop_training import (BOX_TRAIN, HOME, MENU, PROG, T0, TRAIN, TrainingInfo, Requirement,
                                 SCREEN_NAME, btn, install, make, nav)

LOW, HIGH, LOCKED, BACK = 75, 76, 77, 78  # training screens
for m in (LOW, HIGH, LOCKED, BACK):
    SCREEN_NAME[m] = "TRAINING"
CFG = {"tasks": {"troop_training": {"infantry": True, "cavalry": False, "archer": False}}}
X = (97, 230, 363, 496, 629, 640)


def setup(monkeypatch, strip, titles, n=4, locked=()):
    """strip: mark -> index of the selected hex (None = unreadable). titles: mark -> title.
    locked: marks whose screen is a locked tier (no costs, no Train button)."""
    install(monkeypatch)
    SCREEN_NAME[TRAIN] = "TRAINING"
    monkeypatch.setattr(screens, "identify",
                        lambda f: getattr(Screen, SCREEN_NAME[int(f.image[0, 0, 0])]))

    def tinfo(f):
        m = int(f.image[0, 0, 0])
        if m in locked:
            return TrainingInfo(titles[m], "infantry", [], True, None, None, None, False,
                                nav(f, "back_arrow", (10, 10, 60, 60)))
        return TrainingInfo(titles[m], "infantry", [Requirement("food", 900, 500, True)], False,
                            btn(f, "Train", BOX_TRAIN), timedelta(hours=1), 220, True,
                            nav(f, "back_arrow", (10, 10, 60, 60)))

    def tstrip(f):
        sel = strip[int(f.image[0, 0, 0])]
        return [] if sel is None else [
            TierSlot(X[i], i == sel, nav(f, "troop_tier", (X[i] - 45, 655, 90, 90))) for i in range(n)]

    monkeypatch.setattr(screens, "parse_training_screen", tinfo)
    monkeypatch.setattr(screens, "parse_tier_strip", tstrip)
    monkeypatch.setattr(screens, "tier_locked", lambda f: int(f.image[0, 0, 0]) in locked)


def tier_taps(dev, names):
    return [dev.taps[i][0] for i, n in enumerate(names) if n == "troop_tier"]


def around(x):
    return range(x - 45, x + 46)


def test_already_the_highest_selected_taps_no_tier(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 3}, {TRAIN: "Veteran Infantry"})
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, PROG, HOME], cfg=CFG)
    assert task.run(ctx).status == "ok"
    assert "troop_tier" not in names and names.count("Train") == 2
    assert task._top_tier["infantry"][0] == "Veteran Infantry"


def test_a_remembered_lower_tier_is_replaced_by_the_highest(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 0, HIGH: 3}, {TRAIN: "Rookie Infantry", HIGH: "Hardy Infantry"})
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, HIGH, PROG, HOME], cfg=CFG)
    assert task.run(ctx).status == "ok"
    assert names[names.index("Train"):][:3] == ["Train", "troop_tier", "Train"]
    assert tier_taps(dev, names)[0] in around(496)  # the rightmost hex
    assert task._top_tier["infantry"][0] == "Hardy Infantry"


def test_a_locked_top_tier_is_skipped_and_the_next_one_down_is_trained(tmp_path, monkeypatch):
    # the live case: VI is locked ("Heroic Infantry", Reach Barracks Lv. 16); V (Hardy) is the highest
    setup(monkeypatch, {TRAIN: 2, LOCKED: 4, HIGH: 3},
          {TRAIN: "Veteran Infantry", LOCKED: "Heroic Infantry", HIGH: "Hardy Infantry"},
          n=5, locked={LOCKED})
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, LOCKED, HIGH, PROG, HOME], cfg=CFG)
    assert task.run(ctx).status == "ok"
    taps = tier_taps(dev, names)
    assert len(taps) == 2 and taps[0] in around(629) and taps[1] in around(496)
    assert task._top_tier["infantry"][0] == "Hardy Infantry"
    assert names.count("Train") == 2  # the hex and the real Train; never anything on the locked screen


def test_when_every_higher_hex_is_locked_the_screen_ends_on_the_original_tier(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 0, LOCKED: 3, BACK: 0},
          {TRAIN: "Veteran Infantry", LOCKED: "Heroic Infantry", BACK: "Veteran Infantry"},
          locked={LOCKED})
    task, ctx, dev, names = make(
        tmp_path, [HOME, 20, MENU, TRAIN, LOCKED, LOCKED, LOCKED, BACK, PROG, HOME], cfg=CFG)
    assert task.run(ctx).status == "ok"
    assert len(tier_taps(dev, names)) == 4  # three locked hexes, then the original tier re-selected
    assert task._top_tier["infantry"][0] == "Veteran Infantry"


def test_too_many_locked_hexes_aborts_without_training(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 0, LOCKED: 5}, {TRAIN: "Veteran Infantry", LOCKED: "Heroic Infantry"},
          n=6, locked={LOCKED})
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN] + [LOCKED] * 9 + [HOME], cfg=CFG)
    task.run(ctx)
    assert names.count("Train") == 1  # only the menu hex; the training Train is never tapped
    assert len(tier_taps(dev, names)) == 5  # MAX_TIER_PROBES
    assert "infantry" not in ctx.state.training_end


def test_unreadable_tier_strip_aborts_without_training(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: None}, {TRAIN: "Veteran Infantry"})
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, HOME, HOME], cfg=CFG)
    task.run(ctx)
    assert names.count("Train") == 1 and "troop_tier" not in names


def test_a_fresh_cached_top_tier_is_trained_without_probing(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 0}, {TRAIN: "Veteran Infantry"})  # selected is not the rightmost...
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, PROG, HOME], cfg=CFG)
    task._top_tier["infantry"] = ("Veteran Infantry", T0 - timedelta(hours=1))  # ...but confirmed top
    task.run(ctx)
    assert "troop_tier" not in names and names.count("Train") == 2


def test_a_stale_cache_is_probed_again(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 2, HIGH: 3}, {TRAIN: "Veteran Infantry", HIGH: "Hardy Infantry"})
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, HIGH, PROG, HOME], cfg=CFG)
    task._top_tier["infantry"] = ("Veteran Infantry", T0 - timedelta(hours=13))
    task.run(ctx)
    assert "troop_tier" in names  # a new tier may have unlocked
    assert task._top_tier["infantry"][0] == "Hardy Infantry"


def test_the_rule_can_be_switched_off(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 0}, {TRAIN: "Rookie Infantry"})
    cfg = {"tasks": {"troop_training": {**CFG["tasks"]["troop_training"], "train_top_tier": False}}}
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, PROG, HOME], cfg=cfg)
    task.run(ctx)
    assert "troop_tier" not in names and names.count("Train") == 2


def test_a_locked_tier_never_reaches_the_train_step_even_with_the_rule_off(tmp_path, monkeypatch):
    setup(monkeypatch, {TRAIN: 3}, {TRAIN: "Heroic Infantry"}, locked={TRAIN})
    cfg = {"tasks": {"troop_training": {**CFG["tasks"]["troop_training"], "train_top_tier": False}}}
    task, ctx, dev, names = make(tmp_path, [HOME, 20, MENU, TRAIN, HOME, HOME], cfg=cfg)
    task.run(ctx)
    assert names.count("Train") == 1  # the menu hex only
    assert "infantry" not in ctx.state.training_end


# ---------------------------------------------------------------- the real parsers
TIERS = Path(__file__).parent / "fixtures" / "tiers"


def real(name):
    return Frame(cv2.imread(str(TIERS / f"{name}.png")), 1, T0)


@pytest.mark.parametrize("name, centres, selected", [
    ("veteran_cavalry_default", (79, 212, 345, 478, 611), 345),  # strip scrolled: IV selected
    ("veteran_infantry_v_owned_vi_locked", (84, 217, 350, 483, 616), 350),  # V coloured, not selected
    ("veteran_archer_hand_on_train", (84, 217, 350, 483, 616), 350),
    ("rookie_cavalry_tier1_selected", (95, 228, 361, 494, 627), 95),  # the remembered Rookie
    ("hardy_cavalry_selected_v_trainable", (101, 234, 367, 500, 633), 633),  # V: highest trainable
    ("heroic_infantry_locked_upgrade_now", (84, 217, 350, 483, 616), 616),  # VI selected but locked
])
def test_strip_finds_the_hexes_and_the_selected_one(name, centres, selected):
    slots = screens.parse_tier_strip(real(name))
    assert len(slots) == len(centres)
    assert all(abs(s.centre - c) <= 12 for s, c in zip(slots, centres))
    sel = [s for s in slots if s.selected]
    assert len(sel) == 1 and abs(sel[0].centre - selected) <= 12
    assert all(s.hex.kind == "nav" and s.hex.name == "troop_tier" for s in slots)


def test_strip_is_empty_off_the_training_screen():
    assert screens.parse_tier_strip(Frame(cv2.imread(str(TIERS.parent / "home.png")), 1, T0)) == []


def test_a_locked_tier_screen_is_recognised_and_has_no_train_button():
    locked = real("heroic_infantry_locked_upgrade_now")
    assert screens.tier_locked(locked) is True
    info = screens.parse_training_screen(locked)
    assert info is not None and info.train_button is None  # Upgrade Now is never offered as Train


@pytest.mark.parametrize("name", ["hardy_cavalry_selected_v_trainable", "rookie_cavalry_tier1_selected",
                                  "veteran_archer_hand_on_train", "veteran_cavalry_default"])
def test_trainable_tier_screens_are_not_locked(name):
    assert screens.tier_locked(real(name)) is False


# Live regression 2026-12-07 07:55 and 09:28: with the "Original:03:20:12" line showing, the Train box grew
# up into the text (y 1009..1139) and random taps at y 1056-1060 missed the button (it starts at y 1072).
@pytest.mark.parametrize("name", ["hardy_archer_original_time_line", "hardy_cavalry_selected_v_trainable",
                                  "rookie_cavalry_tier1_selected"])
def test_train_button_box_covers_only_the_teal_button_not_the_text_above(name):
    info = screens.parse_training_screen(real(name))
    assert info is not None and info.train_button is not None
    x, y, w, h = info.train_button.box
    assert 1066 <= y <= 1080 and y + h <= 1150, (x, y, w, h)  # the button spans y 1072..1148
    assert h >= 55 and w >= 280
