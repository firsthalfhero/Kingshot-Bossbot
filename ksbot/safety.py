"""Pure tap-safety rules: allowlists, denylist, label normalisation, budget, STOP file."""
from __future__ import annotations

import re
import time
from collections import deque
from pathlib import Path
from typing import Callable

from .model import Target

# "Research" is the teal button of the tech-node popup. Only screens.parse_tech_popup produces it
# and only the tech_research task taps it (troop_training / construction refuse it themselves).
BUTTON_ALLOWLIST = frozenset({"Upgrade", "Use", "Replenish All", "Enable", "Restart", "Train",
                              "Research", "Promotion", "Heal", "Confirm",
                              # reward collectors, approved by the User 2026-12-09: "Claim" only from
                              # rewards_quests, "Claim All" only rewards_intel, "Free" only
                              # rewards_daily_panel (recruit_free; exact-"Free" rule in the parser)
                              "Claim", "Claim All", "Free",
                              # alliance_help only, approved by the User 2026-12-12: "build alliance
                              # help ... its in the alliance menu ... There is a menu item called help.
                              # when you go into that screen it has a CTA 'Help'". The teal "Help All"
                              # button at the bottom of the Alliance Help screen. Never the yellow
                              # banner's "View" (a purchase upsell): no parser produces it.
                              "Help All"})

NAV_TARGETS = frozenset({
    "panel_open_tab", "panel_close_tab", "panel_town_tab", "queue_arrow", "nav_alliance",
    "alliance_war_tile", "war_rally_tab", "queue_check", "menu_upgrade_hex", "reconnect_button", "dismiss_hand", "building_at_camera", "auto_join_button", "dialog_close_x", "back_arrow", "world_town_button",
    # tech research only: the Academy menu's Research hex, a node of the Growth tree, and the
    # teal Help button of the research-in-progress bar (never the red "-" cancel button)
    "menu_research_hex", "tech_node", "research_help", "tech_growth_tab",
    "tech_economy_tab", "tech_battle_tab",
    # construction only: the teal body Upgrade of a furniture item on a House-style info sheet
    "furniture_upgrade",
    # troop promotion only: a tier hex of the training screen and its orange up-arrow button
    "troop_tier", "troop_promote_arrow",
    # infirmary only: the Heal hex of the Infirmary menu
    "menu_heal_hex",
    # reward survey / collectors (navigation to the reward screens): the side panel's Daily tab, the
    # quest scroll and its Growth / Daily tabs, the Intel compass and the side panel's recruit-row
    # arrow (opens the recruit screen). Approved by the User 2026-12-09, together with the My Rewards
    # tick (rewards_daily_panel) and the Storehouse chest bubble (rewards_storehouse): tapping those
    # two is the claim itself. No quest chest.
    # User, 2026-12-11: (a) "to get to the watchtower without scrolling the city you can tap world
    # (bottom right) then the compass appears above the mail icon" -> world_button, the bottom-bar
    # World button, only on the plain city and only for rewards_intel (this supersedes the earlier
    # "no World button" rule for that one purpose); (b) "open the slideout menu -> Daily tab -> My
    # Rewards -> Tap green tick if available" -> my_rewards_claim (the green tick of a My Rewards row,
    # only rewards_daily_panel; it replaces the Online-Rewards-only online_reward_claim).
    "panel_daily_tab", "quest_scroll", "quest_tab_growth", "quest_tab_daily",
    "intel_compass", "daily_recruit_arrow", "my_rewards_claim", "storehouse_bubble",
    "world_button",
    # User, 2026-12-12 (quote above): the "Help" tile of the Alliance screen's menu grid, only for
    # alliance_help. Opens the Alliance Help screen; nothing is claimed or spent by tapping it.
    "alliance_help_tile",
    # PROPOSED, needs the User's approval (infirmary task, ships OFF): "infirmary_bubble" is the green "+"
    # bubble over the Infirmary in the city (private template; opens Heal Injured or the building menu,
    # spends nothing); "infirmary_ask_help" is the handshake bubble that appears after Heal and asks the
    # alliance for help (a further flag, tasks.infirmary.ask_help, false by default). Only the infirmary
    # task's own gate lets either through.
    "infirmary_bubble", "infirmary_ask_help",
})

# Matched case-insensitively against every token. Leading \b on short words avoids
# false hits like "management"; the rest are plain substrings (fail closed).
_DENY = re.compile(
    r"finish|stop|contact|purchase|recharge|top[ -]?up|speed[ -]?up|\$|\bbuy|\bgem|\bpay|\bvip",
    re.IGNORECASE,
)
# Number with optional thousands separators / decimals / K / M suffix, and no colon.
_PRICE = re.compile(r"^\d+(?:,\d{3})*(?:\.\d+)?[km]?$", re.IGNORECASE)

# Normalised OCR text -> canonical label. Deliberately tiny: exact match after
# normalisation plus a few known OCR slips (I/l confusion). No edit distance.
_ALIASES: dict[str, str] = {
    "upgrade": "Upgrade",
    "use": "Use",
    "replenishall": "Replenish All",
    "replenishaii": "Replenish All",
    "replenishali": "Replenish All",
    "enable": "Enable",
    "restart": "Restart",
    "train": "Train",
    "research": "Research",
    "promotion": "Promotion",
    "heal": "Heal",
    "confirm": "Confirm",
}


def canonical_label(text: str) -> str | None:
    key = re.sub(r"[^a-z0-9]", "", text.lower())
    return _ALIASES.get(key)


def _deny_token(token: str) -> str | None:
    if _DENY.search(token):
        return f"deny word in {token!r}"
    if _PRICE.match(token.replace(" ", "")):
        return f"price-like token {token!r}"
    return None


def deny_reason(target: Target) -> str | None:
    for token in (target.name.replace("_", " "), *target.texts):
        reason = _deny_token(token.strip())
        if reason:
            return reason
    return None


def stop_requested(stop_file: Path) -> bool:
    return Path(stop_file).exists()


class Budget:
    """Caps taps per cycle and per rolling hour."""

    def __init__(self, max_per_cycle: int, max_per_hour: int,
                 clock: Callable[[], float] = time.monotonic, max_swipes_per_cycle: int = 30) -> None:
        self.max_per_cycle = max_per_cycle
        self.max_per_hour = max_per_hour
        self.max_swipes_per_cycle = max_swipes_per_cycle
        self._clock = clock
        self._cycle = 0
        self._swipes = 0
        self._times: deque[float] = deque()

    def _prune(self) -> None:
        cutoff = self._clock() - 3600
        while self._times and self._times[0] <= cutoff:
            self._times.popleft()

    def can_spend(self) -> str | None:
        self._prune()
        if self._cycle >= self.max_per_cycle:
            return f"cycle budget exhausted ({self.max_per_cycle})"
        if len(self._times) >= self.max_per_hour:
            return f"hourly budget exhausted ({self.max_per_hour})"
        return None

    def remaining(self) -> int:
        """Actions still allowed right now (read-only, so a task can stop before it is refused)."""
        self._prune()
        return max(0, min(self.max_per_cycle - self._cycle, self.max_per_hour - len(self._times)))

    def swipes_remaining(self) -> int:
        return max(0, min(self.max_swipes_per_cycle - self._swipes, self.remaining()))

    def spend(self) -> None:
        self._cycle += 1
        self._times.append(self._clock())

    def can_swipe(self) -> str | None:
        """Swipes also spend the tap budget; this adds a hard per-cycle swipe cap."""
        if self._swipes >= self.max_swipes_per_cycle:
            return f"swipe cap reached ({self.max_swipes_per_cycle} per cycle)"
        return self.can_spend()

    def spend_swipe(self) -> None:
        self._swipes += 1
        self.spend()

    def new_cycle(self) -> None:
        self._cycle = 0
        self._swipes = 0
