# Kingshot bot: plan and task list

Updated 2026-12-07. Tick a box when its PR is merged and the change is running. Source of truth for
"what are we doing next"; the long-form design is in the "KingShot Bot: Updated Development Plan" doc.

## Goal
Run the account so that the User does not have to babysit it: the bot completes the **daily goals**
(the things you must do every day to earn rewards and stay competitive on the server) and collects
rewards, so a second account becomes possible. Gems are never spent by the bot.

## Order of work
1. Keep it running by itself (reliability).
2. Fix the troop army (8,000 T1 troops that should be promoted to the top tier).
3. Daily goals and reward collection (the main value).
4. Foundation uplift (policy engine out of shadow mode, double-read numbers, events, advisor).
5. Second account.

## 1. Reliability
- [x] Watchdog: Task Scheduler runs `watchdog.py` every 5 min and at logon; starts the supervisor if
      it is not running (never when `STOP` exists; max 3 starts an hour). (PR: supervisor-watchdog)
- [ ] Find out why everything stopped silently at 17:17 on 2026-12-07 (no error logged). Working theory:
      the processes were children of a tool session that ended. The watchdog launches from outside it.
      Investigation and observe-only detection (bot heartbeat, supervisor.log, watchdog evidence line):
      `docs/INCIDENT_2026-12-07.md`. Cause still unproven; tick this when a silent stop has been explained.
- [ ] Status page shows the watchdog: last start, starts in the last hour, and a red flag when it
      refused to restart (crash loop).
- [ ] Alerts out of the supervisor into `ksbot/alerts.py`; phone alert when the stack was down.
- [ ] Per-account paths in the supervisor (needed before account 2).
- [ ] Run `.\tools\install_watchdog.ps1` (sets the Kingshot watchdog scheduled task to normal priority so it can
      restart the bot); the User must do this when they have access to the PC.

## 2. Troops
- [x] How the T1 troops built up: the game remembers the last selected tier, so a plain Train trained
      whatever was selected (Rookie). #19 now selects the top tier first.
- [x] Reviewed the promotion code (#14) against the real fixtures (tier selector, orange arrow, Soldier
      Promotion dialog, in-progress bar): it is complete; the game caps each batch (about 300-400).
- [x] Promotion rule (the User): a camp visit either promotes or trains, never both. While tiers 1-3 hold
      troops, promote the lowest tier first (1, then 2, then 3); once tiers 1-3 are empty, train new
      troops and leave tier 4+ alone. Priority: construction, then promotion, then new training.
      (`promote_max_tier: 3`)
- [x] Turn promotion on (`promote: true`, PR enable-promotion); watch the first runs live.
- [x] Training and promotion with a resource shortfall: Replenish All from the bag, once, capped per day (PR training-replenish; first live run still to watch).

## 3. Daily goals and rewards
- [ ] `reward_survey` is on (`visit_recruit` off) for the first watched run (the User approved 2026-12-10). After that
      run, its native captures (kept outside git, in `logs/shots`) are used to write regression tests, and the four
      reward collectors are enabled one at a time with the User's approval.
- [ ] Capture the Daily tab, the daily-reward chest and the mail/mission screens so we know the real
      checklist (the User: send screenshots, or tell me which dailies matter most).
- [ ] Daily checklist model in `state.json`: each goal, progress, reset time (server day).
- [ ] Collect rewards: mail, claimable missions, VIP daily chest, free daily items.
- [ ] Storehouse: collect on its 1-4 h timer, record the countdown, return then.
- [ ] Alliance help: give (single tap in the Alliance menu) and ask after each build starts.
- [ ] City camera (`docs/CITY_CAMERA.md`): drag to a corner, then calibrated drags to reach off-screen buildings (Infirmary,
      Watchtower bubble, Storehouse). Look-first: the module and the survey task are in; the survey is ON since 2026-12-12 (the User approved).
      After it runs, its captures (`logs/shots/camera-<stamp>*.png` and `.json`) are turned into private offsets with
      `tools/city_offsets.py` (`docs/CITY_CAMERA.md`, "Turning a survey into private offsets"); then the infirmary / storehouse / intel tasks use them.
- [ ] Heal troops in the infirmary (code exists, #15: confirm it runs live and enable it).
- [ ] Daily missions that need action (kill X, gather Y): needs the world map and the stamina rule (STA-001).
- [ ] Daily intel missions (kill specific monsters).
- [ ] Hero shards and other goals the User cares about: list them here.

## 4. Foundation uplift
- [ ] Double-read every number that drives a decision (RapidOCR and glm-ocr must agree). Construction
      levels first (PR #35 added a sanity check on levels).
- [ ] Policy engine out of shadow mode: enforce the daily caps, keep the decision log.
- [ ] State `schema_version` and facts with provenance (where and when a value was read).
- [ ] Stamina and speedup observers; `events.yaml` and event-window reading.
- [ ] LLM advisor (qwen3:8b), validated against what the rules allow.
- [ ] Self-description of unknown screens on the status page (LLM) to help with stuck states.

## 5. Known bugs and small fixes
- [x] Building queue 2: the Town Center sheet ("Lv.15Q", the (!) icon read as a letter, tutorial hand over
      Upgrade) was UNKNOWN; now recognised as the building sheet (#39). Watch it live.
- [x] Tech research idle: Growth/Economy nodes really were short of resources, but the Battle tree (the User's screenshots: Shield Upgrade I, Close Combat I, Lance Upgrade I, Targeted Sniping I, all affordable) was never reached: a tab keeps the last scroll position and the scan only swiped down, so the top nodes were never seen. Now scrolls back to the top first (PR tech-scroll-top). Watch it live.
- [ ] A trainable tier scrolled off the right edge is invisible to the probe.
- [ ] Construction level on the status page: menu path (Range, Infirmary) may still show only "Upgrading".

## Done
- [x] Construction, tech research, troop training, auto-join, reconnect, safety layer
- [x] Status page, Stop/Start/Restart buttons, supervisor owning the page (#23-#34)
- [x] Replenish All confirm for tech research (#29) and construction (#34)
- [x] Target level on the status page and OCR level sanity check (#35)
- [x] Policy engine (#11), HUD observers and glm-ocr (#17), shadow wiring (#21)
