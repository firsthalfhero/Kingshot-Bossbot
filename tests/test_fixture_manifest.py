"""Every fixture that a regression table names must exist (checked only when it can be).

CI has no images, so about 500 image tests skip there. To keep parser and screen regressions gated, run the
affected test files, with KSBOT_REQUIRE_FIXTURES=1, on a machine that has the fixtures; the pull request must
say so (CONTRIBUTING.md sections 4 and 6). This test is the safety net: with the flag set, or when the fixtures
folder holds images, a fixture named in a table below that is not on disk fails the run, so a typo or a missing
image can never turn a regression test into a quiet skip. With the flag unset and no images (CI) it skips.
"""
from pathlib import Path

import pytest
from conftest import IMAGE_ROOTS, REPO, require_fixtures_flag

FIX = REPO / "tests" / "fixtures"
TEMPLATES = REPO / "ksbot" / "templates"
# Named in test_tech_screens.NATIVE but never captured (tests/fixtures/README.md, "Missing"): their tests skip by design.
NOT_YET_CAPTURED = {"tech_academy_menu_hand", "tech_tree_scrolled", "tech_node_popup_short", "tech_node_popup_locked"}
TEMPLATE_NAMES = ("back_arrow", "close_x", "panel_tab_left", "panel_tab_right", "queue_arrow", "war_tile_icon")


def _names() -> set[str]:
    """Fixture names (stems) from the explicit tables of the regression tests."""
    import test_alliance_help as ah
    import test_building_at_camera as bc
    import test_furniture as fu
    import test_hand_dismiss as hd
    import test_infirmary_task as inf_task
    import test_integration_training as it
    import test_observe as ob
    import test_tech_screens as ts
    import test_training_screens as tr

    names: set[str] = set()
    for table in (tr.PREVIOUS_IDENTIFY, tr.NATIVE, hd.WITH_HAND, hd.HAND_NOT_DETECTED, hd.HANDLED, ts.NATIVE,
                  ts.ALL_OTHER_IMAGES, ah.NATIVE, inf_task.NATIVE, hd.NO_HAND, bc.BUBBLES, fu.HOUSES, ob.FRAMES, it.HAPPY):
        for item in table:
            names.add(Path(str(item)).stem)
    return names


def _find(name: str) -> Path | None:
    # the private captures (alliance_help_*, inf_*) may live in private/fixtures instead of tests/fixtures
    for hit in [*FIX.rglob(f"{name}.*"), *(REPO / "private" / "fixtures").glob(f"{name}.*")]:
        if hit.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"):
            return hit
    return None


def _active() -> bool:
    return require_fixtures_flag() or any(FIX.rglob("*.png"))


def test_every_fixture_named_in_the_regression_tables_exists():
    if not _active():
        pytest.skip("no fixtures here and KSBOT_REQUIRE_FIXTURES is not set (CI): nothing to check")
    missing = sorted(n for n in _names() - NOT_YET_CAPTURED if _find(n) is None)
    assert not missing, f"fixtures named in the regression tables are missing from tests/fixtures: {missing}"


def test_runtime_templates_exist():
    if not _active():
        pytest.skip("no fixtures here and KSBOT_REQUIRE_FIXTURES is not set (CI): nothing to check")
    missing = [n for n in TEMPLATE_NAMES if not (TEMPLATES / f"{n}.png").exists()]
    assert not missing, f"runtime templates missing from ksbot/templates: {missing}"


def test_image_roots_cover_the_image_folders():
    assert {r.name for r in IMAGE_ROOTS} >= {"fixtures", "templates", "private"}
