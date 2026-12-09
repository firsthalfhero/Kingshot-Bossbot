"""Daily-reward screens: identification helpers, parsers and navigation-only finders.

Stage 1 of goal 3 (see docs/DAILY_GOALS_PLAN.md). Everything here is read-only and fail-closed: a
screen that is not positively recognised from OCR text anchors gives None and therefore no tap.
Nothing in this package produces a Target for a claim, recruit or collect button; the parsers
only REPORT what the screen offers (Free / Completed / locked / activity points) so that the
Stage 2 collectors can build on them.
"""
from .parsers import (  # noqa: F401
    CityBubbles,
    DailyRow,
    IntelMission,
    PanelDaily,
    QuestMission,
    RecruitScreen,
    QuestWindow,
    city_bubbles,
    find_intel_compass,
    find_panel_daily_tab,
    find_quest_scroll,
    find_quest_tab,
    find_storehouse_bubble,
    parse_intel_mission,
    parse_panel_daily,
    parse_quest_window,
    parse_recruit_screen,
)
