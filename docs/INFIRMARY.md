# Infirmary heal task (`infirmary`)

Heals injured troops on a schedule (every `interval_hours`, default 3) so the User stops doing it by hand.
Code: `ksbot/tasks/infirmary.py` (`InfirmaryTask`, a reward `Collector`; the older `heal_from_menu` is kept).

**Ships OFF** (`tasks.infirmary.enabled: false`). It has never run on the real game; it stays off until the User
approves switching it on. Three things below are PROPOSED and need the User's approval first.

## Flow
1. `ensure_home`. Cheap exits first: daily cap reached, or troop training reported a resource shortfall today
   (`training_replenish_failed`): training comes first, nothing is looked at or tapped.
2. Look for the green "+" bubble over the Infirmary (`find_infirmary_bubble`, private template
   `infirmary_bubble`, strict threshold 0.85, plain city only, no text inside the box).
3. Not in view and `use_camera: true`: `CityCamera.scroll_to("infirmary")` (`docs/CITY_CAMERA.md`). **Dependency:**
   the camera must be calibrated, i.e. `private/city_offsets.yml` must hold an `infirmary:` offset (made from a
   survey with `tools/city_offsets.py`). Without that file or name `scroll_to` is a quiet skip (nothing is dragged)
   and the task only acts when the bubble is already on screen. The view is put back afterwards (best effort).
4. Tap the bubble (nav `infirmary_bubble`). What the bubble opens was **never captured**: the task accepts
   either the Heal Injured screen directly, or the Infirmary building menu (then the existing Heal hex path).
5. `parse_heal_screen` reads the injured count, the four stocks/costs and the Heal button. No injured, a
   shortfall, unreadable costs or no `Heal` button: nothing is tapped.
6. The resource rule (below). If it says no, nothing is tapped and the reason is noted.
7. Tap **Heal** once (the teal button, right). Never Finish (orange, gems), never Quick Select, never Speedups,
   never a slider. One tap per run, `max_claims_per_day` (default 4) per UTC day.
8. Verify the "N Soldiers healed!" toast (`parse_healed_toast`); N is recorded in `state` counter
   `infirmary_healed` and in the result note. No toast: "not verified" and a raw shot
   (`collector-infirmary-<stamp>-heal-not-verified.png`).
9. The handshake bubble (ask the alliance for help) then shows over the Infirmary
   (`find_ask_help_bubble`, template `infirmary_ask_help`). It is detected and noted. **Tapping it is PROPOSED**
   (below) and behind `ask_help: false`.

## Resource rule (`heal_blocker`)
Conservative, from the Heal screen's own numbers only (food, wood, stone, iron: stock `have` and cost `need` of
the whole heal; sliders are never touched, so a heal is all or nothing). Troop training spends the same four
resources, so a heal must never take a large share of them. A heal is allowed only if ALL hold:
- all four stocks and costs were read (unreadable = no heal);
- for each resource, stock left after the heal >= `resource_floor` (default 10,000);
- for each resource, cost <= `max_cost_share` of the stock (default 0.10): training keeps at least 90 % of
  anything it could need;
- troop training has not reported a resource shortfall today.
Both numbers are in `config.yml`. On the real capture (25.0M food, 548.9K wood, 185.7K stone, 25.9K iron against
costs 2.1K / 1.9K / 419 / 157) a heal passes with the defaults.

## Config (`tasks.infirmary`)
`enabled` (false), `interval_hours` (3), `max_claims_per_day` (heals per UTC day, 4), `resource_floor` (10000),
`max_cost_share` (0.10), `use_camera` (true), `ask_help` (false, PROPOSED).

## PROPOSED, needs the User's approval
1. **Allowlist, nav `infirmary_bubble`**: tap the green "+" bubble. Added to `NAV_TARGETS` with a comment; only this
   task's gate lets it through. `Heal` and `menu_heal_hex` were already allowlisted.
2. **Allowlist, nav `infirmary_ask_help`**: tap the handshake bubble to ask the alliance for help; only when
   `ask_help: true` (false by default), only this task's gate.
3. **Gem guard, inside-the-box exception for both bubbles.** On the real captures the REAL gem guard refuses a tap
   on either bubble ("gem icon/price near target"): the blue Infirmary roof behind the bubble trips the margin
   check; no gem is near it. Nothing was loosened, so today the first tap is refused and the run ends `skipped`
   (a test pins this). Making the task work needs the same kind of narrow exception the User gave the compass:
   add `("infirmary_bubble", "home")` and `("infirmary_ask_help", "home")` to `INSIDE_BOX_GEM_ON_SCREEN` in
   `ksbot/device.py` (the gem check then looks inside the matched box only). Shrinking the tap box to dodge the
   check was considered and rejected: the guard's margin is not to be worked around.

## Private assets (never committed)
- Captures in `<private-fixtures-location>`: `inf_1_native` (city, "+" bubble), `inf_2_native` (Heal Injured),
  `inf_3_native` (city while healing, handshake bubble), `inf_4_native` (the "N Soldiers healed!" and
  "Ally help request sent!" toasts). Tests find them in `tests/fixtures` or `private/fixtures`.
- Templates `infirmary_bubble` and `infirmary_ask_help` in `private/templates/` (git-ignored). Recreate them with
  `python tools/cut_templates.py --cut infirmary_bubble inf_1_native 372 452 46 46` and
  `python tools/cut_templates.py --cut infirmary_ask_help inf_3_native 368 452 46 46` (x y w h, native pixels;
  the boxes are also in `PRIVATE_TEMPLATES` there). Without `infirmary_bubble` the task waits quietly
  ("waiting: private template infirmary_bubble not cut") and does nothing.
- Only one capture of each bubble exists, so the template is validated by: the "+" scores 1.0 on its own capture and
  at most 0.73 on every other private capture (the handshake template scores at most 0.5 on every other capture, the "+" 0.64 on the handshake capture), plus
  a moved-and-dimmed copy of the city. A second capture (another day or another Infirmary level) would be better.

## Not verified on the real game
What tapping the bubble opens; the bubble position after the camera moves; that the toast appears within the
polling window (about 7 s); the handshake bubble tap and its toast; the camera step (no offsets file exists yet).

## Tests
`tests/test_infirmary_task.py` (finders, toasts, resource rule, config, gates, flow through the real `TapGate`,
camera with a stand-in) and `tests/test_infirmary.py` (the older flow). Run with `KSBOT_REQUIRE_FIXTURES=1` on a
machine that has the images.
