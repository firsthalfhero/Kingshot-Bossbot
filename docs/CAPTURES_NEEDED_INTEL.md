# Captures needed for the Intel mission deploy flow

All captures: native 720x1280 screenshots (BlueStacks, the bot's normal size), PNG, one per state. They
are saved in the private fixtures location, never committed (this repository is public: no images, and
nothing that names the player, alliance, server or map position; crop nothing, just keep them private).
Each capture is a regression fixture for a parser that does not exist yet. Until they exist the deploy flow
(`ksbot/intel_deploy.py`) only runs on synthetic fields and stays locked off.

## Already captured (and what they do NOT show)
- `intel_mission_claim_all_native`: the Intel map with 8 pins. Read today: pin colours (blue and purple),
  the finished tick, the timer, the top-right counter and the "a/b" progress at the bottom left.
  Not shown: what a pin means (the bear, tent and crossed-swords marks are NOT classified), and whether the
  top-right number is stamina (it sits next to a meat-like icon and a plus button, so it may be a different
  currency). Needed to settle it: capture 6 below.
- `intel_rewards_popup_native`, `city_intel_bubble_native`: the Rewards popup and the city bubble.

## Needed (in this order)
1. **Mission info screen, a safe-looking monster pin.** Tap one pin by hand on the Intel map and capture the
   screen that opens, with the full assessment sentence visible (the User's rule keys on the exact text
   "you are quite likely to prevail"). One capture per distinct sentence you can get (for example a harder
   mission that reads differently), so the parser can tell them apart. Keep the Deploy button visible.
2. **Mission info screen of a crossed-swords pin and of a player or city pin**, if they open one, so the bot
   can recognise and refuse them from the screen as well as from the glyph.
3. **The deploy / march screen** that Deploy opens, in the state the game gives (troops auto-picked): the
   whole screen with the troop and capacity area, the March (or Confirm) button, any stamina cost, and
   the travel and return times. Capture it before pressing March. Say whether the game shows this screen at
   all or marches straight away.
4. **A march in progress**: the Intel map (and the city if different) while one march is out: how the game
   shows the marching troops, the countdown to arrival or return, and the march-slot indicator. Two captures
   a few minutes apart (a countdown that changes proves which text is the timer).
5. **The result**: the screen right after the fight (victory and, if it ever appears, defeat) and the
   rewards screen; and the Intel map after the troops are back (the pin should read finished, with its tick).
6. **Stamina**: the screen where the game names stamina (tap the plus next to the top-right counter, or any
   stamina display), plus the Intel map before and after one deploy, so the cost of one mission and which
   number is stamina are both visible.
7. **Pin glyphs**: a capture of each kind of pin the map can show (bear / monster, tent, crossed swords,
   player, city, anything else), each isolated or at least not covered by another pin, with a note of what the
   game calls it. The bot cuts private glyph templates from these (`tools/cut_templates.py`).

## Then (a later PR, with the User)
A reader for these screens that implements `ScreenReader` (`ksbot/intel_deploy.py`) with regression tests on
the captures; the User then decides on allowlist entries for the Deploy and March buttons (`intel_deploy_button`
and `intel_march_button` are placeholders, deliberately NOT in `safety.NAV_TARGETS`, so TapGate refuses them
today) and on switching on both locks (`INTEL_DEPLOY_ENABLED` in code and `intel_deploy_enabled` in config).
The first live deploy is watched by the User (one march per run, three per day at most).
