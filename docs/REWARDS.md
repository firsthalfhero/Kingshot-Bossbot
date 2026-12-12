# Reward collection (goal 3)

All examples use placeholders; no account data lives in this file.

## What exists

- `reward_survey` (Stage 1): look-only. Visits the city, side panel, quest window and Intel Mission,
  saves raw shots, taps nothing but navigation. Config: `tasks.reward_survey` (`enabled`,
  `interval_hours`, `visit_recruit`).
- Four collectors (Stage 2), all OFF in `config.yml`, none has run on the real game. Each has
  `enabled`, `interval_hours` and `max_claims_per_day` (claim taps per UTC day; reset 00:00 UTC):
  - `rewards_daily_panel`: side panel, Daily tab. Taps the green tick of each My Rewards row (Online
    Rewards, Gourmet Feast, ...) only when the row reads completed/complete/claimable and the tick is
    present, one row at a time with a re-read of the Daily tab between claims. With `recruit_free: true` (default false)
    it opens an Advanced/Epic row only when its text is exactly Free, and taps the recruit button
    only if its own text is exactly "Free" (the "Recruit x1" label printed above it is the only other
    text allowed; no price, gem, key count, "x2"/"times" or other token). The recruit screen is
    recognised by its "Recruit" title and fails closed; real captures (recruit screen, chest animation,
    Rewards result screen) are regression-tested. After the tap the chest animation plays, then the Rewards
    result screen, which has an orange key-cost "Recruit x1" and "times" buttons: those are NEVER tapped; the
    screen is left with the BACK key only. The recruit is verified by the "Daily free recruitments" counter going
    down (or the Free button going). `recruit_free_per_day` (default 1) caps the free recruits per UTC day.
    The panel is restored to the Town tab afterwards. If the Epic card is free at the same time as the
    Advanced one, two "Free" buttons are on screen and the parser refuses both (no capture of that state).
  - `rewards_quests`: quest scroll, Daily then Growth tab; taps rows whose button reads exactly
    "Claim" (never "Go"), bounded. Activity-point chests are NOT tapped (claimable and claimed
    cannot be told apart without a capture); points and thresholds are only logged.
  - `rewards_intel`: Intel Mission via the bottom-right World button, then the grey compass on the world map
    (the User, 2026-12-11); the Watchtower bubble is only a fallback when the World button is not read.
    Taps "Claim All" only when not locked (brightness and saturation check) and the text is exactly
    "Claim All"; dismisses the Rewards popup with BACK and re-reads. Returns by the Intel back arrow and the
    map's Town button (ensure_home). Needs the private template `intel_compass_world`.
  - `rewards_storehouse`: chest bubble in the city from the private template `storehouse_bubble`;
    OFF in `config.yml` since 2026-12-11 (the My Rewards list in rewards_daily_panel claims the chest).
- Shared rules (`ksbot/tasks/reward_collector.py`): ensure_home first and last; an unrecognised
  screen, missing template, "choose one" selector or refused claim means no claim tap, a raw shot
  `collector-<name>-<stamp>-<what>.png` in `paths.shots`, and result "skipped" (never red). Next run
  is last run + `interval_hours`, no later than 00:05 UTC after a run; after the cap, 00:05 UTC.
  Bag items are never used.

## Private templates

Image files never go in git. Templates live in `$KSBOT_PRIVATE_FIXTURES/templates` or
`<project root>/private/templates` (gitignored). Run `python tools/cut_templates.py` to cut the
Stage 1 ones (`quest_scroll_*`, `intel_compass_*`; the bubble one needs a private
survey fixture). `storehouse_bubble` needs a survey capture first: copy a survey shot showing the
bubble into `private/fixtures/`, then
`python tools/cut_templates.py --cut storehouse_bubble <fixture-name> X Y W H`.

Private fixture `world_map_compass_balloons_native.png` (a world-map frame where scenery behind the compass trips
the 12 px gem margin) lives in `private/fixtures/`; `tests/test_compass_gem_guard.py` reads it and skips when absent.

## Allowlist: approved by the User (2026-12-09)

`ksbot/safety.py` now holds these entries, each produced by one collector only:

| Entry | Kind | Produced by |
|---|---|---|
| `Claim` | button | rewards_quests |
| `Claim All` | button | rewards_intel |
| `Free` | button | rewards_daily_panel (recruit_free only) |
| `my_rewards_claim` | nav | rewards_daily_panel (the green tick of any My Rewards row; replaces `online_reward_claim`) |
| `world_button` | nav | rewards_intel (User, 2026-12-11; plain city only, never on the map or with the panel open) |
| `storehouse_bubble` | nav | rewards_storehouse |

The navigation targets `panel_daily_tab`, `quest_scroll`, `quest_tab_growth`, `quest_tab_daily`,
`intel_compass` and `daily_recruit_arrow` stay allowlisted.

- `quest_chest` was NOT added: activity-point chests are never tapped.
- `world_button` was removed on 2026-12-09 and re-added on 2026-12-11 by the User ("to get to the
  watchtower without scrolling the city you can tap world (bottom right) then the compass appears above
  the mail icon"), for rewards_intel only. The My Rewards tick generalises the old Online Rewards tick
  ("open the slideout menu -> Daily tab -> My Rewards -> Tap green tick if available").
- Unchanged: the deny rules, the price check, the gem check (none of the new entries is gem-exempt),
  the tap budget. A `Claim` / `Claim All` / `Free` button that shows a gem, a price or a deny word is
  still refused by TapGate. The "Free has no digit/price/gem/multi-recruit token" rule still lives in
  the recruit parser and collector.
- (historical) All reward tasks stay `enabled: false` (and `recruit_free: false`) in `config.yml` until the User has
  watched a first run and approves switching them on.

## Unverified

Nothing here has run on the real game. Unverified: every claim tap, the Rewards popup dismissal by
BACK, the recruit screen (no capture), Online Rewards tick geometry, Claim button geometry on quest
rows, the Intel locked colour threshold, the storehouse bubble template, and the cadence on a live
run. Tests use real captures only where private fixtures exist (otherwise they skip) and synthetic
frames elsewhere.
