# Reward collection (goal 3)

All examples use placeholders; no account data lives in this file.

## What exists

- `reward_survey` (Stage 1): look-only. Visits the city, side panel, quest window and Intel Mission,
  saves raw shots, taps nothing but navigation. Config: `tasks.reward_survey` (`enabled`,
  `interval_hours`, `visit_recruit`).
- Four collectors (Stage 2), all OFF in `config.yml`, none has run on the real game. Each has
  `enabled`, `interval_hours` and `max_claims_per_day` (claim taps per UTC day; reset 00:00 UTC):
  - `rewards_daily_panel`: side panel, Daily tab. Taps the Online Rewards green tick only when the
    row reads completed/claimable and the tick is present. With `recruit_free: true` (default false)
    it opens an Advanced/Epic row only when its text is exactly Free, and taps the recruit button
    only if its own text is exactly "Free" (no digit, price, gem, "x10" or other token). The recruit
    screen has no capture, so it is recognised by a "Recruit" title only, fails closed, and a shot
    is saved each visit. The panel is restored to the Town tab afterwards.
  - `rewards_quests`: quest scroll, Daily then Growth tab; taps rows whose button reads exactly
    "Claim" (never "Go"), bounded. Activity-point chests are NOT tapped (claimable and claimed
    cannot be told apart without a capture); points and thresholds are only logged.
  - `rewards_intel`: Intel Mission via the city Watchtower compass bubble (never the World map); taps "Claim All" only
    when not locked (colour check) and the text is exactly "Claim All"; dismisses the Rewards popup
    with BACK and re-reads.
  - `rewards_storehouse`: chest bubble in the city from the private template `storehouse_bubble`;
    inert (skipped, logged) until it is cut.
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

## Allowlist: approved by the User (2026-12-09)

`ksbot/safety.py` now holds these entries, each produced by one collector only:

| Entry | Kind | Produced by |
|---|---|---|
| `Claim` | button | rewards_quests |
| `Claim All` | button | rewards_intel |
| `Free` | button | rewards_daily_panel (recruit_free only) |
| `online_reward_claim` | nav | rewards_daily_panel |
| `storehouse_bubble` | nav | rewards_storehouse |

The navigation targets `panel_daily_tab`, `quest_scroll`, `quest_tab_growth`, `quest_tab_daily`,
`intel_compass` and `daily_recruit_arrow` stay allowlisted.

- `quest_chest` was NOT added: activity-point chests are never tapped.
- `world_button` was removed (nav target, detector, region and template). Intel is reached through
  the city Intel compass / Watchtower bubble only; the World map is never opened.
- Unchanged: the deny rules, the price check, the gem check (none of the new entries is gem-exempt),
  the tap budget. A `Claim` / `Claim All` / `Free` button that shows a gem, a price or a deny word is
  still refused by TapGate. The "Free has no digit/price/gem/multi-recruit token" rule still lives in
  the recruit parser and collector.
- All reward tasks stay `enabled: false` (and `recruit_free: false`) in `config.yml` until the User has
  watched a first run and approves switching them on.

## Unverified

Nothing here has run on the real game. Unverified: every claim tap, the Rewards popup dismissal by
BACK, the recruit screen (no capture), Online Rewards tick geometry, Claim button geometry on quest
rows, the Intel locked colour threshold, the storehouse bubble template, and the cadence on a live
run. Tests use real captures only where private fixtures exist (otherwise they skip) and synthetic
frames elsewhere.
