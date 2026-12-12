# Alliance Help (`alliance_help`)

The User, 2026-12-12: "build alliance help ... its in the alliance menu, you already go into there for the auto
join feature. There is a menu item called help. when you go into that screen it has a CTA 'Help'".
The task helps the alliance's members (alliance tokens, a daily goal) without babysitting.

**Ships OFF** (`tasks.alliance_help.enabled: false` in `config.yml`). It has never run on the real game; it stays
off until the User approves switching it on.

## Flow (`ksbot/tasks/alliance_help.py`, a `Collector`)
1. `ensure_home`, then the bottom-nav Alliance button (`nav_alliance`).
2. On the Alliance screen, tap the `Help` tile (`alliance_help_tile`): the bottom-right tile of the menu grid,
   found by its OCR label (`screens.find_alliance_help_tile`, only offered on the Alliance screen).
3. `Screen.ALLIANCE_HELP` is recognised by the `Help` title beside the back arrow plus the text "Today's Alliance
   Token Rewards". `screens.parse_alliance_help` returns the state and the number of "Help me ..." rows (a count;
   player names and row text are never read into logs).
4. `requests` state: tap `Help All` ONCE (the button text reads exactly "Help All", its body is teal, nothing
   else sits inside it), re-read, and log "verified" (list shorter or empty) or "not verified" with a raw shot
   `collector-alliance_help-<stamp>-help-all-not-verified.png`.
5. `empty` state ("No help requests"): nothing is tapped; result ok, note "no help requests".
6. Anything unrecognised: nothing is tapped, a raw shot is saved, result skipped (never red).
7. Home again with `ensure_home`: the Alliance Help screen is left with Android BACK (never a tap), the Alliance
   screen with the back arrow.

Caps: one Help All per run; `max_claims_per_day: 6` per UTC day (`state.counter("alliance_help_claims")`, the
same counter the reward collectors use); `interval_hours: 3`.

## The two User-approved targets (`ksbot/safety.py`)
| Entry | Kind | Produced by |
|---|---|---|
| `alliance_help_tile` | nav | `find_alliance_help_tile`, tapped only by alliance_help |
| `Help All` | button | `parse_alliance_help`, tapped only by alliance_help |

Nothing else was loosened: `_DENY`, the price check, the gem check and the budget are unchanged. The task's gate
(`CollectorGate`, with `LEAVE = {back_arrow}`) lets through only `nav_alliance`, `alliance_help_tile`,
`back_arrow` and `Help All`, plus BACK; every other collector's gate refuses the two new targets.

## Never tapped
- The yellow banner's **View** button ("Unlock Alliance Auto-Help by purchasing the Ultra Value Monthly Card"):
  a purchase upsell. No parser produces a target for it and it is not allowlisted.
- The top-right **X** and the `!` info icons. `ensure_home` leaves this screen with BACK, never with the X finder.

## Private fixtures (never committed, `<private-fixtures-location>`)
- `alliance_help_1_native.png`: five requests, Help All, token bar 0/2,000, the View banner.
- `alliance_help_2_native.png`: empty state, no Help All, token bar 340/2,000, the View banner.
- `alliance.png`: the Alliance screen with the Help tile.
Tests: `tests/test_alliance_help.py` (plus `tests/test_screens.py`); they skip when an image is absent. Run them with
`KSBOT_REQUIRE_FIXTURES=1` on a machine that has the images.
