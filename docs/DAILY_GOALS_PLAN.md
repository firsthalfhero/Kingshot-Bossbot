# Goal 3: daily goals and reward collection (scope and plan)

Status: proposal, 2026-12-08. Nothing here is built yet. Owner of each step is a PR through the
`software-orchestrator` agent (see `CLAUDE.md`). Gems are never spent.

## Why this is the hard one
Goals 1 and 2 (stay running, fix the troops) work on screens we already know. This goal has four
difficulties that the earlier work did not:
1. **We do not yet know the checklist.** The real list of dailies, their reset time and what each one
   pays is not captured anywhere. Building before we know it would be guessing.
2. **Screens that change.** Events rotate, red-dot badges move, pop-ups appear only on some days. Fixtures go
   stale, so every collector must tolerate "nothing to claim" and "an unexpected window".
3. **Real actions, not just taps.** Kill monsters, gather resources and intel missions need the world map,
   marches, stamina and a decision about what is safe to attack. That is a different class of risk
   (lost troops, stamina drained) from tapping a Claim button.
4. **Verification.** There is no test account. Each new collector can only be proven on the live account, so
   each one ships off by default, is watched once with the User, and only then is left on.

## Principles
- Reward collection is a **list of small declarative recipes** (open this screen, claim these buttons, verify
  the red dot cleared), run by one generic task, not one hand-written task per surface.
- Every claim tap goes through `TapGate`; targets are allowlisted by label ("Claim", "Claim All", "Collect",
  "Help"). Anything with a gem, price, "Buy", "Purchase" or "Finish" is refused. "Choose one" reward
  selectors are never decided by the bot: it stops and raises an alert (dependency D6).
- Nothing in bags is consumed by a collector (speedups, resource packs, stamina items) unless the policy says
  so (dependency D7).
- A game-imposed wait is not a failure and is shown as waiting, not red.
- Each phase ends with an observe-only run (screens read, nothing tapped) before taps are switched on.

## Phase 0: discovery (blocks everything else) [needs the User: D1, D2]
Capture and catalogue, before any code:
- The Daily tab (all sub-tabs), the activity-points chest thresholds, mail (system, reports, alliance),
  VIP page, events list, alliance menu (Help, Gifts, Tech donation), Storehouse, any "free" shop slots.
- Output: `docs/DAILIES.md`, one row per goal: where it lives, how it is completed, cost (stamina, items,
  time), reward, whether the bot can do it (yes / yes after Phase 4 / no), and the server reset time.
- Tooling help: a `capture` helper so the User can record a flow with one command per screen (the intel-mission
  captures were made by hand; this makes it faster and names the files consistently).
Size: small code, mostly the User's time.

## Phase 1: reward collectors (no stamina, no risk beyond mis-taps) [after Phase 0]
One PR each, each off by default until watched live once:
1. Generic recipe runner + red-dot reader (the badge on an icon is the cheapest "something to claim" signal).
2. Mail: claim attachments, never delete, never open links or invites.
3. Daily chest / activity-points chests and claimable missions on the Daily tab.
4. VIP daily claim.
5. Free event claims (only events whose claim button is free; listed explicitly in config).
6. Storehouse: collect when ready, read the countdown, come back then (a timer-driven task).
7. Alliance gifts / chest.
Each recipe: precondition screen, tap list with allowlisted labels, verification (badge gone or button greyed),
daily cap, and a log line with what was claimed (read by OCR, shown on the status page).
Size: medium; recipes 2 to 7 are small once 1 exists.

## Phase 2: the daily checklist model [parallel with Phase 1]
- `state.json` gets a `dailies` section (with `schema_version`): per goal, progress, target, last read, reset
  time. Reset is a server-day boundary (dependency D3), not local midnight.
- A reader for the Daily tab progress (RapidOCR, and glm-ocr as a second reading for any number that
  drives a decision).
- Status page panel: "Dailies 7/12", what is outstanding, what the bot cannot do, time left to reset.
- Alert when a goal is at risk: remaining work cannot fit in the time left (feeds Phase 5).
Size: medium.

## Phase 3: alliance loops [after Phase 1.1]
- Give help: Alliance menu Help, a single tap, repeated when the badge shows.
- Ask for help after a build or research starts (tech already taps Help on its bar; construction needs the
  floating icon over the building, which is tricky because the building moves with the camera).
- Optional: alliance tech donation, only under a resource-floor policy (dependency D7).
Size: small to medium.

## Phase 4: world-map actions [hard; needs the foundation pieces below]
Covers daily kill / gather goals and Intel missions.
1. **Foundation first:** stamina observer (reads the stamina counter; STA-001 keeps a floor), march-slot reader
   (how many marches are free, their return times), world-map navigation that is already half there
   (`citymap`, `pan`), policy enforcement for the new caps (out of shadow mode for these rules).
2. **Gather:** use the world-map search for the resource node type and level, send one march with a set troop
   count, record the return time, collect on return. Safest world action (nothing to fight).
3. **Kill monsters:** search for the monster, check the level is at or below the User's cap (D5), deploy, wait,
   claim. Needs a rule for troop loss and for never attacking players, cities or rally targets.
4. **Intel missions:** screens are captured; flow = Watchtower, pick a mission, deploy, claim rewards.
5. The decision of *which* action to take (and how many troops) is a rule table first. The qwen3:8b advisor is
   only for suggesting among rule-allowed options; it never taps (see the plan doc).
Hard parts: marches are slow and asynchronous (the bot must keep track across restarts), the T1-heavy army makes
capacity and survival unlike a normal account, and mistakes cost real troops, not just time.
Size: large; split into at least five PRs; gather before kill.

## Phase 5: deadline-aware scheduling
At the server reset the bot builds the day's plan from the checklist: cheap collectors first, then actions by
reward value per stamina, with a deadline (reset time minus a margin). Construction, tech and training keep
priority for their own queues; world actions use whatever stamina policy allows.
Size: medium.

## Order and sizes
0 Discovery, then 1 and 2 together, then 3, then 5 (partial: scheduling of collectors), then 4 in the order
gather, kill, intel. Phases 1 to 3 should make a visible dent (most reward collection) before the risky
world-map work starts.

## Risks and how they are contained
| Risk | Containment |
|---|---|
| Wrong screen, stray tap | Every tap through `TapGate`, label allowlist, verify-after-tap, STOP file |
| Gem or price button | Existing gem guard; recipes list only free labels |
| Reward needs a choice | Bot stops and alerts; the User chooses |
| Bag items consumed | Off unless policy says so |
| Account in use by the User | Disconnect is waited out; the status page's "I'm playing" pause (D8) stops the bot for up to 4 hours |
| Troop loss on marches | Level cap, troop-count cap, no player targets, observe-only first |
| New collector wrong on the real game | Off by default; first live run watched; one PR per collector |
| Rotating events break a recipe | Recipes tolerate "nothing to claim"; unknown screen is a skip plus a screenshot, not a retry loop |

## Dependency list for the User
See the table in the conversation / PR description: D1 to D10.

## Appendix: dependencies (what the bot needs from the User)

### Captures (screenshots or short screen recordings)
- **D1** Daily tab: every sub-tab, the activity-points bar and its chests, a claimable mission, and a completed
  one. Mail: each tab, a mail with attachments, the claim-all button. VIP page (daily claim, points). Events
  list: which events are on now, and one example free-claim flow. Alliance menu: Help, Gifts / Chest, Tech
  donation. Storehouse: ready state, claimed state, countdown. Any free shop slot or free chest you collect
  by hand.
- **D2** World map flows: the Search button and its dialog (monster and resource node, level selector), the
  march deploy screen (troop selector, heroes, capacity, the March button), the march list or panel while
  marching and returning, the stamina counter, a finished gather, a finished monster kill with the reward.
  Intel missions are already captured.

### Decisions
- **D3** The daily reset time and timezone as the game shows it (server time), and the weekly reset if there
  is one.
- **D4** Which dailies and rewards matter most (hero shards, which heroes, resources, speedups), so the
  collectors are built in that order.
- **D5** World-action limits: highest monster level to attack, troop count per march, which resource type to
  gather, how much stamina may be used per day and the reserve to keep (STA-001 floor is 10 today).
- **D6** What to do at a "choose one" reward: stop and alert (recommended), or a fixed preference you list.
- **D7** Bag items and resources: may the bot use free items from the bag (stamina, resource packs), and may
  it donate to alliance tech (and how much, with a floor)? Default is no to both.

### Account facts
- **D8** Built: an "I'm playing" pause. The status page has an "I'm playing" button with a minutes field
  (default 60, most 240) next to Stop; `play 90` in `CONTROL` does the same. The bot stops (no taps), the page
  shows when it resumes and a "Resume now" button, and it starts again by itself at that time. It ships
  available but only acts when pressed. The disconnect wait (5 minutes) is unchanged for when you forget.
- **D9** VIP level, number of march slots, which heroes and troops should be used for marches, and whether
  the game's own auto-gather or auto-hunt features are unlocked on the account.

### Process
- **D10** Time to watch each first live run (about 10 minutes each) and a go-ahead per collector before it is
  left on, as with troop promotion. A second emulator instance is needed only for goal 5 (more accounts),
  not for this goal.
