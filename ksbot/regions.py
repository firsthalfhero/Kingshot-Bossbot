"""Screen regions (x, y, w, h) in native 720x1280 portrait pixels.

These constants only RESTRICT where vision.py / screens.py look. A Target must always
come from something detected in the frame (OCR text or template), never from these
numbers alone. Values were measured on tests/fixtures/*.png.
"""
from __future__ import annotations

from .model import Box

SCREEN_W, SCREEN_H = 720, 1280

# --- Home screen -----------------------------------------------------------------
HUD_TOP: Box = (0, 0, 720, 100)  # animated: timers, population, resources, gems
HUD_GEM: Box = (586, 4, 126, 52)  # orange cart + blue gem pile + balance (top right)
HUD_VIP: Box = (586, 58, 130, 46)  # "VIP 4" badge under the gem balance
BOTTOM_NAV: Box = (0, 1175, 720, 105)  # Conquest / Heroes / Backpack / Shop / Alliance / World
WORLD_BUTTON_LABEL: Box = (590, 1235, 130, 45)  # label slot of the bottom-right World button (city)
WORLD_BUTTON_ICON: Box = (600, 1175, 115, 62)  # the folded-map icon above that label
CHAT_TICKER: Box = (0, 1095, 720, 80)  # player chat: never trust text here
# Left-edge growth-panel tab. Closed: arrow points right at ~(15,548). Open: the tab sits
# on the panel's right edge at ~(463,550) and the arrow points left.
PANEL_TAB_CLOSED_SEARCH: Box = (0, 470, 60, 150)
PANEL_TAB_OPEN_SEARCH: Box = (430, 470, 60, 150)
PANEL_TAB_HALF_HEIGHT = 50  # the tab body extends this far above/below its arrow glyph

# --- Growth panel (open) ---------------------------------------------------------
PANEL_AREA: Box = (0, 235, 450, 630)
PANEL_TABS_ROW: Box = (10, 240, 430, 60)  # Town / Wilderness / Daily
PANEL_ARROW_COLUMN: Box = (370, 300, 70, 560)  # teal hex arrows sit at x ~ 384..426
PANEL_ROW_TEXT_X = (60, 380)  # x range of row labels/timers (excludes icon and arrow)
PANEL_HEADER_MAX_X = 110  # section headers are left aligned; row labels are centred

# --- Dialogs (Upgrade, Get More, Auto-Join) --------------------------------------
DIALOG_CLOSE_SEARCH: Box = (540, 40, 180, 420)  # white X in the tan title bar, top right
BACK_ARROW_SEARCH: Box = (0, 0, 120, 100)  # teal back arrow, top left of full screens
DIALOG_CENTRAL: Box = (60, 300, 600, 600)  # where "logged in elsewhere"-type messages sit
DISCONNECT_BUTTON_ROW: Box = (20, 700, 680, 200)  # Contact Us (left) / Reconnect (right), "Tips" dialog

AUTO_JOIN_TITLE: Box = (150, 100, 420, 90)
AUTO_JOIN_STATUS: Box = (30, 180, 660, 90)  # "time remaining" and "Current Position" lines
AUTO_JOIN_BUTTONS: Box = (40, 1030, 640, 130)  # grey/orange Stop (left), teal Enable/Restart (right)

UPGRADE_REQUIREMENTS_X = (30, 700)  # requirement rows span the dialog width
UPGRADE_TICK_X = (430, 130)  # (x, w) strip where the green tick sits on a requirement row
UPGRADE_FALLBACK_ROW: Box = (0, 1120, 720, 160)  # where Finish / Upgrade really sit (y ~1165-1250)
UPGRADE_BUTTON_ROW: Box = (0, 880, 720, 220)  # Finish (left, orange, gem) / Upgrade (right, teal)

# Building info sheet (bottom of screen after the queue arrow): its header line holds the
# "<Building> Lv. N" title and the teal Upgrade button at the right. Sheet height varies.
BUILDING_INFO_HEADER: Box = (380, 330, 340, 760)
BUILDING_INFO_TITLE: Box = (0, 330, 450, 760)  # the "<Building> Lv. N" title tokens (left of the button)
BUILDING_INFO_BUTTON_X0 = 440  # the header Upgrade button sits right of this x

GET_MORE_BOTTOM: Box = (0, 850, 720, 300)  # Replenish All

# --- Alliance / War --------------------------------------------------------------
HEADER_BAND: Box = (0, 0, 720, 90)  # screen title next to the back arrow
ALLIANCE_TILES: Box = (20, 610, 680, 540)  # War / Chests / Territory / Battle / ... grid
WAR_TILE_SEARCH: Box = (20, 610, 340, 140)  # first tile of the grid, top left
HELP_TILE_SEARCH: Box = (360, 1000, 340, 170)  # last tile of the grid (bottom right): "Help"
ALLIANCE_HELP_TITLE: Box = (60, 0, 260, 90)  # "Help" next to the back arrow
ALLIANCE_HELP_ROWS: Box = (0, 330, 720, 800)  # the request list: "Help me ..." lines (names are never read)
ALLIANCE_HELP_BUTTON: Box = (150, 1130, 420, 150)  # the teal "Help All" button at the bottom
WAR_TABS_ROW: Box = (0, 80, 720, 90)  # Rally / Solo / Events
WAR_AUTO_JOIN_BUTTON: Box = (200, 1170, 320, 100)  # big teal button at the bottom
WAR_AUTO_JOIN_TIME: Box = (200, 1100, 320, 90)  # HH:MM:SS (with clock icon) above the running button

# --- Troop training (NO native captures yet: validated only on tests/fixtures/derived/) ----
# Deliberately broad; every target is still located relative to OCR tokens detected in the frame.
# The building the game just moved the camera to (after a queue-arrow / tick tap) sits at the
# screen centre; measured on building_bubble_*_native.png (body y ~470-650, bubble + hand above y 500).
CAMERA_BUILDING_BOX: Box = (280, 510, 120, 110)
BUILDING_MENU_AREA: Box = (0, 150, 720, 1000)  # floating Details / Upgrade / Train hex menu (city)
TRAIN_HEADER: Box = (0, 0, 720, 110)  # training screen title ("Veteran Infantry") + back arrow
TRAIN_TABS_ROW: Box = (0, 1120, 720, 160)  # bottom tabs Barracks / Stable / Range
TRAIN_COSTS: Box = (0, 700, 720, 260)  # food / wood / stone / iron "have/need" cells
TRAIN_QTY_BOX: Box = (440, 900, 190, 90)  # quantity number next to the slider
TRAIN_BUTTON_ROW: Box = (0, 960, 720, 200)  # Finish (left, orange) / Train or Speedups (right, teal)
# Troop promotion (native 720x1280 captures, tests/fixtures/promotion/)
TIER_CENTRES_X = (97, 230, 363, 496, 629)  # the five visible tier hexes of the training screen
TIER_HEX_Y = 700  # hex centre
TIER_PITCH = 133  # distance between neighbouring tier hexes; the strip scrolls sideways
TIER_STRIP_BAND = (655, 735)  # rows used to find the hex columns (y0, y1)
TIER_GLOW_BAND = (622, 646)  # rows just above the hexes where the selected hex's glow shows
TIER_LOCK_AREA: Box = (0, 800, 720, 380)  # "Reach <building> Lv. N to unlock" + "Upgrade Now" replace costs/Train
TIER_TAP_X = (50, 690)  # hexes whose centre is outside this range are cut by the screen edge
TIER_ARROW_BOX_DY = (-78, -22)  # green "can promote" arrow: y offset range above the hex centre
TIER_COUNT_ROW: Box = (0, 765, 720, 45)  # troop counts under the hexes
PROMOTE_BUTTON: Box = (610, 515, 80, 80)  # orange up-arrow button right of the model (greyed while promoting)
PROMO_TITLE: Box = (0, 250, 720, 90)  # "Soldier Promotion" bar of the dialog
PROMO_COSTS: Box = (0, 570, 720, 130)  # food / wood / stone / iron have/need cells in the dialog
PROMO_QTY_BOX: Box = (480, 735, 190, 80)  # quantity next to the slider
PROMO_BUTTON_ROW: Box = (30, 845, 660, 120)  # Finish (left, orange, gems) / Promotion (right, teal)
# Infirmary "Heal Injured" screen (native 720x1280 capture, tests/fixtures/infirmary/)
HEAL_TITLE: Box = (0, 0, 720, 90)
HEAL_COUNT: Box = (280, 120, 420, 100)  # "Severely Injured  2/17,200"
HEAL_COSTS: Box = (30, 990, 660, 130)  # food / wood / stone / iron have/need
HEAL_BUTTON_ROW: Box = (0, 1150, 720, 130)  # Quick Select / Finish (gems) / Heal
TRAIN_PROGRESS_BAR: Box = (0, 820, 720, 170)  # "Training  01:27:33" bar + "Training 220 ..." line

# --- World map (bottom-right nav shows "Town" instead of "World") ----------------------
WORLD_NAV_TOWN: Box = (520, 1175, 200, 105)

# --- Tech Research (Academy tree) -- derived fixtures only (tests/fixtures/derived/tech_*.png) ---
# Scaled from the user's non-native screenshots: approximate until native captures exist.
TECH_TITLE_BAND: Box = (0, 0, 720, 90)  # "Tech Research" next to the back arrow
TECH_TABS_ROW: Box = (0, 85, 720, 70)  # Growth / Economy / Battle tabs (the selected one is cream)
TECH_TREE_TOP = 165  # the tree card starts below the tabs; nodes cut off above this are not offered
TECH_TREE_BOTTOM = 1205  # ... and below this (or above the in-progress bar when it shows)
TECH_BAR_AREA: Box = (0, 1060, 720, 220)  # research-in-progress bar: name, countdown, Help, red "-"
TECH_BAR_HELP_MIN_X = 400  # the Help button sits right of this x (the red "-" cancel is at the left)
TECH_POPUP_HEADER: Box = (0, 550, 720, 300)  # "Research Cost" caption of the node popup
TECH_POPUP_TITLE: Box = (110, 205, 470, 95)  # the node name in the popup's tan title bar (left of the X)
# Hex geometry relative to the level badge's text box (centre x, top y): the hex body spans
# 112 px and ends just below the badge; the tap box is its centre.
TECH_HEX_HALF_W = 48
TECH_HEX_ABOVE_BADGE = 102
TECH_HEX_BODY: Box = (-48, -102, 96, 90)  # offsets from (badge cx, badge top)
TECH_NODE_TAP: Box = (-32, -82, 64, 64)
# The one tree swipe: finger drags UP inside the tree card (x between nodes, well above the
# bottom bar and the bottom nav), which scrolls the tree to show lower nodes. The drag is slow so
# the list does not fling on past it (550 px in 450 ms skipped whole rows, live 2026-12-09).
TECH_SWIPE_FROM = (250, 1000)
TECH_SWIPE_TO = (250, 350)
TECH_SWIPE_JITTER = 18  # +-px applied to each coordinate (still inside the tree card)
TECH_SWIPE_MS = 2200  # for the full drag: about 300 px/s
TECH_SWIPE_MIN = 120  # shortest corrective drag, so it never reads as a tap
TECH_SWIPE_MIN_MS = 600
TECH_SETTLE_S = 1.0  # wait for the list to stop before the frame is captured
# Screen height one node needs to be read: hex top to the bottom of its caption. Two views that
# overlap by at least this much show every node whole in one of them.
TECH_NODE_SPAN = 200
# The one city drag (TapGate.pan): a slow finger drag centred here, kept inside the town part of
# the screen (clear of the HUD, the bottom bar and the right-hand icon column). The view moves by
# about the drag length; the caller re-locates the camera after every pan, so it need not be exact.
CITY_PAN_CENTRE = (320, 620)
CITY_PAN_MAX = 380  # px per axis, per drag
CITY_PAN_MIN = 80  # the longer axis must be at least this, so a drag never reads as a tap or long press
CITY_PAN_JITTER = 8
CITY_PAN_MS = 700
# The safe rectangle (x0, y0, x1, y1) every city drag must start AND end inside (jitter included); the gate
# refuses a drag that would leave it. Read off the native city captures: it clears the top bar and the
# builder card / upgrade button at the top left (to y ~320), the right-hand icon column (x >= ~625, down to
# y ~490, and the two buttons at y ~920-1085), the left growth-panel tab (x < ~35, search box to x 60), the quest scroll, chat
# strip and bottom bar (y >= ~1015). The widest drag allowed (CITY_PAN_MAX) lands at x 122..518, y 422..818.
CITY_PAN_SAFE = (60, 340, 600, 1000)

# --- Daily rewards (side-panel Daily tab, quest window, Intel Mission) -----------------------
# Only the Intel Mission screen and the quest scroll / compass / World icons have native captures;
# the Daily tab and the quest window regions are deliberately wide guesses (everything is still
# located by OCR text, never by these numbers alone).
QUEST_SCROLL_SEARCH: Box = (0, 1015, 100, 90)  # the quest scroll, bottom left of the city / world map
INTEL_COMPASS_WORLD_SEARCH: Box = (600, 880, 120, 160)  # grey compass button, right side of the world map
INTEL_BUBBLE_SEARCH: Box = (0, 150, 720, 900)  # compass bubble over the Watchtower (the camera moves)
INTEL_TITLE: Box = (0, 0, 720, 90)  # "Intel Mission" next to the back arrow
INTEL_CLAIM_ALL: Box = (100, 950, 520, 250)  # the Claim All button at the bottom
QUEST_HEADER: Box = (0, 100, 720, 500)  # tan title bar of the quest window ("Daily" / "Growth")
QUEST_TABS_ROW: Box = (0, 560, 720, 720)  # the Growth / Daily tabs under the window (guess)
QUEST_POINTS_AREA: Box = (0, 250, 720, 500)  # activity-point bar, its chests and thresholds (guess)
RECRUIT_TITLE: Box = (0, 0, 720, 260)  # title band of the hero recruit screen (guess: no capture)
STOREHOUSE_BUBBLE_SEARCH: Box = (0, 150, 720, 900)  # chest bubble over the Storehouse (the camera moves)
# Infirmary bubbles (green "+" = injured troops waiting; handshake = ask alliance help while healing). Same
# band as the other city bubbles: above the bottom bar, whose own Alliance handshake badge sits below y=1050.
INFIRMARY_BUBBLE_SEARCH: Box = (0, 150, 720, 900)
TOAST_AREA: Box = (0, 150, 720, 600)  # toasts such as "211 Soldiers healed!" float over the town
REWARD_TITLE: Box = (150, 200, 420, 220)  # "Rewards" ribbon of the reward popup
PANEL_DAILY_AREA: Box = (0, 290, 450, 580)  # the Daily tab's rows inside the open side panel

