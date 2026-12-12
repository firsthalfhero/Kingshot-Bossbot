# Captures needed for the next reward collectors (mail, VIP, quest chests)

Status: notes, 2026-12-12. Docs only: no code, no allowlist change, nothing here is switched on. Every tap
target named below is only PROPOSED and needs the User's approval before it is added to `ksbot/safety.py`
(`CONTRIBUTING.md` section 5). Gems are never spent; never tap a gem or price button, Buy, Speedups, Finish,
Stop or the red cancel button.

The intel deploy flow has its own list: `docs/CAPTURES_NEEDED_INTEL.md` (to be added by the Intel survey PR).

## Part 1: what to photograph

### Rules for every capture
- Native BlueStacks screenshot, exactly 720x1280, taken from the emulator (not a phone photo, not scaled,
  no cropping). Check the file is 720x1280 before filing it.
- Name `<name>_native.png` (lower case, underscores), using the names below.
- Store in the private fixtures location (the folder named in `CLAUDE.md`, copied into `tests/fixtures`,
  which is git-ignored). **Never commit an image**; a capture is never attached to a PR or an issue.
- The screen must be fully loaded and still (no half-open slide animation, no number counting up).
- Take them in the state described, with the real account; nothing needs to be claimed on purpose except
  where a "before / after" pair is asked for. Do the claim by hand between the two shots of a pair.
- If the screen shows a "choose one" reward selector, take that too and name it `<name>_choose_native.png`.
- Players, alliance names and coordinates may be visible in the shots (fixtures are private); they must not
  be copied into any document or test name.

### (a) Mail
Entry: the mail icon is on the bottom bar of the world map view (the User, 2026-12-11: the compass sits above
it) and, depending on the layout, in the city. Closest existing capture: the `world_map` and
`city_watchtower_compass_native` frames show where the icon sits; **no mail capture exists at all**.

| File | State | Must be visible |
|---|---|---|
| `mail_inbox_unread_native.png` | Inbox, tab with at least one unread mail | tab bar (all tabs, each tab's name), unread dots or counts, the claim-all control (or its absence), the close and back controls |
| `mail_tab_<tab>_native.png` | One per remaining tab (system, reports, alliance, ...), 1 each | the tab name highlighted, the list, any per-tab buttons |
| `mail_attachment_unclaimed_native.png` | One opened mail that carries an attachment, not yet claimed | the reward icons and quantities, the Claim button (exact label and colour), the close control |
| `mail_attachment_claimed_native.png` | The same mail after claiming by hand | the Claim button's new look (greyed or gone), "claimed" text if any |
| `mail_claim_all_native.png` | The inbox tab that has the claim-all control, with claimable mail | the control's exact label, colour, position |
| `mail_claim_all_popup_native.png` | Immediately after tapping it by hand (the Rewards popup, if any) | the popup title, "Tap anywhere to exit", reward icons |
| `mail_empty_native.png` | A tab with no mail | the empty text, whether the claim-all control is hidden or greyed |
| `mail_after_claim_native.png` | The inbox after claim-all | read marks, any remaining unread dot, the control's disabled look |

Total about 8 to 12 shots. Unknown today: the tabs and their names, where the icon is in the city, the exact
claim-all label, whether claim-all also marks mails read or deletes them (the bot never deletes), whether any
mail carries a link, invite or "choose one" reward, whether a claimed attachment looks different from an
unclaimed one, whether the unread dot is a reliable "something to claim" signal.

### (b) VIP
Entry: the VIP badge or button on the player-profile / top-left area (not captured). Closest existing
capture: none for VIP; the `home` frame shows the top bar, and the `Idle(HH:MM:SS Remaining)` VIP idle timer
parsed in `ksbot/screens.py` is a different thing. **Warning for the next step:** TapGate's deny regex in
`ksbot/safety.py` contains `\bvip`, so any token reading "VIP" fails the deny check. A VIP collector cannot
work until the User decides how to handle that (see Part 2).

| File | State | Must be visible |
|---|---|---|
| `vip_entry_native.png` | The city or profile screen showing the VIP entry point, with and without a red dot if possible | the entry's position and its badge |
| `vip_chest_claimable_native.png` | VIP screen with the daily chest ready | the VIP level, the points and the next-level bar, the chest and its exact Claim button, any price or gem button on the same screen (we need to see what is next to it) |
| `vip_chest_claimed_native.png` | The same screen after claiming by hand | the chest's claimed look, the countdown to the next one if shown |
| `vip_login_points_native.png` | The daily-login or "add VIP points" area, if the game has one | what a free daily point claim looks like, versus a paid or item-use button (never to be tapped) |
| `vip_rewards_popup_native.png` | The Rewards popup straight after the chest claim | same use as `rewards_popup_native` |

Total about 4 to 6 shots. Unknown: where the entry is, whether the chest is a Claim or a Collect button,
whether the screen shows gem or price buttons beside the free one, whether a points claim exists, the reset
time, whether the entry carries a red dot.

### (c) Quest activity chests (milestone chests on the Daily quests window)
Entry: the quest scroll in the city, Daily tab. Closest existing: the parser `parse_quest_window` in
`ksbot/rewards/parsers.py` and its chest thresholds (40, 80, 120, 160, 215, 270, 325), whose regions are
documented there as guesses because **no native capture of the quest window exists**. (`panel_daily_my_rewards_native`
is the side panel's My Rewards list, a different screen.) Today the chests are never tapped: claimable and
claimed cannot be told apart.

| File | State | Must be visible |
|---|---|---|
| `quest_daily_chests_none_native.png` | Daily tab, points below the first threshold, all chests locked | the points number, every threshold number, "Refreshes In" timer, every chest icon |
| `quest_daily_chest_claimable_native.png` | At least one threshold reached and not claimed | the same, with the claimable chest's glow or dot, its position |
| `quest_daily_chest_mixed_native.png` | Some claimed, one claimable, some locked (one shot with all three states) | all three looks side by side |
| `quest_daily_chests_claimed_native.png` | All reached chests claimed | the claimed look (open chest, tick, dim) |
| `quest_daily_chest_reward_popup_native.png` | The Rewards popup after claiming a chest by hand | the title and the reward icons |
| `quest_daily_chest_choose_native.png` | Only if any chest offers a choice | the selector |
| `quest_growth_native.png` | Growth tab, one shot | to confirm tab layout against the guessed regions |

Total about 5 to 8 shots (the mixed state matters most). Unknown: how a claimed chest differs from a locked
one, the exact tap target (the chest or a Claim button under it), whether a tapped chest opens a preview
first, the full list of thresholds (the parser lists seven), whether the points reset at the same moment as
"Refreshes In".

### (d) Intel deploy flow
Summary only; the exact list lives in `docs/CAPTURES_NEEDED_INTEL.md` (to be added by the Intel survey PR).
Existing captures: `intel_mission_claim_all_native`, `intel_mission_claim_all_locked_native`,
`intel_rewards_popup_native`, `city_watchtower_compass_native`. Needed: the screen after picking a mission,
the deploy screen (troop selector, heroes, capacity, the March button), the march list while out and
returning, the stamina counter, and a finished mission with its claim. Unknown: everything after the mission
is picked; stamina cost; whether a deployment can lose troops.

## Part 2: design notes (no code)

All three collectors follow `ksbot/tasks/reward_collector.py`. Build each as a `Collector` subclass of its own
(`name` is the `tasks.<name>` config key; `NAV` and `BUTTONS` list only its own tap names; `REQUIRED_TEMPLATES`
for any private template it needs; implement `collect(run)`). A shared rule from the base class stays: an
unrecognised screen, missing template, "choose one" (`Run.choose_one`) or refused claim means no claim tap,
`Run.skip(...)` with a raw shot, result "skipped", never red.

### Common pattern
1. `collect(run)`: open the surface with a helper on `Run` (like `open_daily` / `open_intel`, e.g. `open_mail`,
   `open_vip`; the quest chests reuse the existing quest-scroll opening in `rewards_quests`).
2. Positively recognise the screen first (a new `Screen` member plus a template or title anchor in
   `ksbot/screens.py`, and a `parse_*` function in `ksbot/rewards/parsers.py` that returns `None` when it is not
   that screen). Unknown means `run.skip(...)`.
3. Read, decide, tap one target per iteration through `run.claim(target, reason)` (this applies the per-day cap,
   counts in `state.bump`, and handles dry-run).
4. Verify with `run.after_claim(ok)`: it dismisses a Rewards popup with BACK (never a tap) and returns the first
   frame satisfying `ok`. If it returns `None`, call `run.verify_failed(what)` and stop the run (do not tap again).
5. Leave via the base class (`ensure_home` last). Add any new leaving nav name to `LEAVE` only if the User
   approves it.
6. Result text: a one-line note per claim, for example `claimed 3 mail attachments`, via `run.note`.

### Mail collector (`rewards_mail`)
- **Parser** `parse_mail(frame) -> MailScreen | None`: fields `tab` (name read), `unread` (bool or count, from
  the dot), `claim_all: Target | None` (only when its text is exactly the control's label and the colour check
  says enabled, like the Intel locked check), `rows` (each: `has_attachment`, `unread`, `claim: Target | None`
  only for an exact "Claim" button), `empty` (the empty-state text read), `close_x`, `back`.
- **Flow**: open mail, for each tab in a fixed configured list: if `claim_all` is enabled tap it once, else tap
  each row's exact "Claim" (one at a time, re-read between); never open a mail with a link, invite or
  "choose one" reward (`Run.choose_one`), never delete, never tap a mail body.
- **Tap targets to be PROPOSED (User's approval needed):** the mail icon (nav, `mail_icon`), tab selectors
  (nav, `mail_tab_<name>`), the claim-all control (button; its exact label is unknown until captured, and it
  must not be added as a looser label), and per-mail `Claim` (already allowlisted for `rewards_quests`; a second
  collector producing it needs the allowlist table in `docs/REWARDS.md` updated). Nothing else.
- **Verification**: the claim-all control reads disabled or absent, or the unread dot is gone, or the row's
  button changed from Claim; the Rewards popup may appear and is dismissed by BACK.
- **Cap**: `max_claims_per_day` (claim taps per UTC day, as the other collectors), and a hard per-run bound on
  rows tapped. Mail arrives all day, so `interval_hours` 6 or longer is enough.
- **Config (ship off)**: `rewards_mail: {enabled: false, interval_hours: 6, max_claims_per_day: 10}` in
  `config.yml` plus the dataclass in the config module; stays off until the User has watched a first run.
- **Checklist**: record "mail attachments" as done for the day when a run ends with the unread/claim state
  clear. The `ksbot/checklist.py` module comes from the pending `feature/daily-checklist` PR (not on main yet);
  hook into its API once merged, do not duplicate its state.
- **Tests (fixtures)**: parse each captured state (`mail_inbox_unread`, `mail_attachment_unclaimed/claimed`,
  `mail_claim_all`, `mail_empty`, `mail_after_claim`); add them to the tables in
  `tests/test_training_screens.py` and `tests/test_hand_dismiss.py`; unit tests with the fake device like
  `tests/test_reward_collectors.py`: claim happens once, nothing on empty, choose-one means no tap, cap stops,
  unrecognised screen skips with a shot, dry-run stops before the tap.

### VIP collector (`rewards_vip`)
- **Blocker to decide first**: `_DENY` in `ksbot/safety.py` matches `\bvip` against every token, so a target or
  screen text containing "VIP" is refused by TapGate. Options for the User (nothing is changed without the
  User's say-so): (1) the collector taps a nav target whose own OCR text does not contain the word (an icon
  template, as `storehouse_bubble` does) and only the chest button inside the VIP screen, accepting that the
  gate still scans every token on the frame (a VIP title on screen may refuse the tap, which fails closed);
  (2) a narrowly scoped exemption for this one collector. Option 2 loosens a deny rule and is the User's call.
- **Parser** `parse_vip(frame) -> VipScreen | None`: `level` (number), `points` and `next_level_points`,
  `chest_state` (`claimable` / `claimed` / `unknown`), `chest_claim: Target | None` (exact button label,
  only when no price, gem or digit-and-multiplier token sits in its body), `login_points: Target | None`
  (only if a free daily points claim exists), `close_x`.
- **Tap targets to be PROPOSED**: `vip_entry` (nav, an icon template), the chest claim button (label from the
  capture), and the free login-points claim if it exists. Never tap any item-use, upgrade, recharge or purchase
  control on this screen.
- **Verification**: the chest reads claimed (or the Claim label is gone) and the Rewards popup is dismissed
  with BACK; a second read confirms.
- **Cap**: the chest is once per day, so `max_claims_per_day: 2` (chest and login points), `interval_hours: 24`.
- **Config (ship off)**: `rewards_vip: {enabled: false, interval_hours: 24, max_claims_per_day: 2}`.
- **Checklist**: "VIP chest" (and "VIP login points" if present).
- **Tests**: parse the claimable and claimed states; assert `chest_claim` is `None` when a gem or price token
  is in the button body; collector tests as for mail; a test that the gate refuses a token read as VIP under
  the current deny rule, so the decision above is explicit.

### Quest chest collector (extend `rewards_quests`, no new task)
- **Parser**: extend `QuestWindow` in `ksbot/rewards/parsers.py` with `chest_states: tuple[ChestState, ...]`
  where each has `threshold`, `state` (`locked` / `claimable` / `claimed`), and `claim: Target | None` set only
  for `claimable` (decided by the pixel look recorded in the capture, plus `activity_points >= threshold` as a
  second signal; both must agree). If the two disagree, no tap and a shot. The regions in `parse_quest_window`
  are guesses today: first recalibrate them on the new native fixture.
- **Flow**: after the existing mission claims on the Daily tab, tap each claimable chest one at a time, re-read
  between (`run.after_claim`), highest threshold last. A preview popup that is not the Rewards popup is a skip
  with a shot, not a retry.
- **Tap target to be PROPOSED**: `quest_chest` (nav or button; `docs/REWARDS.md` records that it was
  deliberately NOT added, so this needs the User's approval). Never tap the "Go" buttons, a purchase of
  points, or any gem item.
- **Verification**: that chest's state reads claimed and `activity_points` is unchanged or the Rewards popup
  was shown.
- **Cap**: shares `rewards_quests` `max_claims_per_day` (raise it by at most the seven chests, only with the
  User's approval) or a separate counter key `rewards_quests_chests`; the daily maximum is the number of
  thresholds.
- **Config (ship off)**: a new flag `claim_chests: false` under `tasks.rewards_quests` (the task is already
  enabled, so the new behaviour must have its own off switch, as `recruit_free` does).
- **Checklist**: record the points reached and the chests claimed, so the checklist can show "activity 160 of 325".
- **Tests**: states from the four chest fixtures; a locked chest never produces a `claim` target; a chest whose
  pixel look and points disagree produces none; a claim is followed by a re-read; the cap holds; claimed
  state means no tap.

### Cross-cutting
- Order of build once captures arrive: quest chests (largest daily value, smallest new surface), then mail,
  then VIP (blocked by the deny-rule decision).
- Every new fixture is also listed in the private fixtures location; the PR states that the targeted tests were
  run with `KSBOT_REQUIRE_FIXTURES=1` on the machine that has them (`CONTRIBUTING.md` section 6), because CI
  skips image tests.
- A first live run of each collector is watched by the User before `enabled: true`; the PR carries the box
  "adds a task / adds or changes a tap target", so the merge waits for the User.
