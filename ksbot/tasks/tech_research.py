"""Tech Research task: keep the Academy's Growth tree researching.

Flow per cycle: open the growth panel and read the Tech Research row (recording a busy row's
end time). If it is Idle (or Completed: collect through the tick hex and the building at the
camera first, exactly like troop training): tap its arrow, which moves the camera to the Academy
and shows the floating Details / Upgrade / Research menu; tap the Research hex; on the Growth tree
pick the FIRST available node top to bottom (skip MAX, locked and cut-off nodes); tap it; on the
node popup check the cost (an unreadable cost or a missing teal Research button means: close
the popup and try the next node; never buy, never gems). A SHORT cost with the teal Research
button present goes through the same resource flow as construction: tap Research (it spends
nothing when short), expect the "Get More" dialog, tap "Replenish All" ONCE (never a per-item
"Use", never anything with a gem price), close the dialog and re-read the popup; if the cost is
now met tap Research once more, otherwise close the popup and try the next node. At most one
Replenish All per node, `tasks.tech_research.max_replenish_per_day` per day on research's OWN
counter (`research_replenish` in state, independent of construction's; 0 = never: a short node is
simply skipped and Research is not tapped), and after ONE Replenish All that did not make the
cost met, no more Replenish All that day (`research_replenish_failed`, cleared when one helps). Otherwise tap the teal Research
button; read the countdown on the in-progress bar as the end time and tap its teal Help button
once (if `tap_help`). When nothing is available on screen the task swipes down, at most
`max_swipes` times, only on the tree, then gives up with a log line.

Scanning a tree. The drags are slow (no fling), and after EVERY swipe the distance the tree really
moved is measured from the two frames (screens.tree_shift) and logged:
- a tab is first dragged back up, at most `scroll_to_top` times, until the top is confirmed: two
  swipes in a row that move nothing (one may have been dropped or captured late), or a swipe that
  moves clearly less than an earlier one (it ran into the top);
- on the way down every view's position in the tree is known, and every row must be whole in at
  least one view: when two views overlap by less than one node, or a cut-off (not MAX) node was
  left behind, or the distance could not be measured, the tree is scrolled back by a shorter drag
  (at most MAX_CORRECTIONS per tab) and later drags down are shortened to what was measured;
- a swipe down that did not move the tree is tried once more; twice ends the tab;
- up to MAX_VIEW_SHOTS views per run are saved to the screenshot folder (tech-view-...).

Swipes and taps share the cycle's tap budget with the other tasks, so:
- no further down once only locked nodes show (cut-off nodes are no evidence of that);
- a popup showing an unmet prerequisite ("Academy Lv. 16") is a game-imposed wait: the node is
  not opened again for PREREQUISITE_WAIT;
- a tree is left alone for PREREQUISITE_WAIT (SOFT_WAIT when a node was skipped for another
  reason, such as a short cost) only when the scan began at the confirmed top, every view was
  read, every swipe measured, no row or cut-off node was missed and it ended on locked-only rows.
  Any other run that starts nothing is tried again after
  `busy_recheck_minutes` instead of `fallback_recheck_minutes`;
- before every swipe, tab or node the remaining budget is checked, keeping EXIT_RESERVE actions
  to get back to the city; running low ends the run as "skipped", and the next one carries on,
  starting with the tab that was cut short (or the one after it, if it was the first tried).

Only the buttons named "Research" (the popup's) and, inside the shortfall flow only, "Replenish
All", plus navigation targets, are ever tapped. The orange Finish (gems), the red "-" cancel
button, Speedups, "Use", "Go" and every other button are refused by `_tap` even if a buggy
parser returned them. Anything unexpected (unknown screen, an unread
popup) backs out through navigation.ensure_home (bounded Android BACK on unknown screens,
never a tap).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from ksbot import navigation, screens
from ksbot import regions as R
from ksbot.model import Frame, Target
from ksbot.navigation import DryRunStop, NavigationError
from ksbot.screens import Screen
from ksbot.state import State
from ksbot.policy.gate import check_cap
from ksbot.tasks.base import Context, TaskResult

log = logging.getLogger("ksbot.tech_research")

ALLOWED_BUTTONS = frozenset({"Research"})
ALLOWED_NAV = frozenset({
    "panel_open_tab", "panel_close_tab", "panel_town_tab", "queue_arrow", "queue_check",
    "building_at_camera", "menu_research_hex", "tech_node", "research_help", "tech_growth_tab", "tech_economy_tab",
    "tech_battle_tab", "dialog_close_x",
    "back_arrow",
})
GRACE_SECONDS = 3.0
# Actions kept back to get to the city from the deepest screen: close the node popup, leave the
# tree, and one spare for something left open underneath. The same three cover Research + Help +
# leaving the tree when a node does start.
EXIT_RESERVE = 3
MAX_CORRECTIONS = 4  # shorter scrolls back per tab, so that no row is skipped
MAX_VIEW_SHOTS = 24  # diagnostic screenshots of scanned views per run
UNMOVED_PX = 3  # a measured shift this small means the tree did not move
TOP_STEP = 0.7  # a scroll up moving less than this share of an earlier one ran into the top
PREREQUISITE_WAIT = timedelta(hours=4)
SOFT_WAIT = timedelta(hours=1)
# the tier numeral at the end of a node name, as OCR garbles it ("IV", "Iv", "Il", "I!", "!")
# (after a space, or glued but starting like a numeral: a word such as "Tool" keeps its "l")
_TIER_TAIL = re.compile(r"(?:\s+|(?=[I!|]))[IVXivxl1!|]+$")

_AFTER_ARROW = {Screen.BUILDING_MENU, Screen.TECH_TREE, Screen.TECH_NODE_POPUP, Screen.HOME,
                Screen.HOME_PANEL_OPEN, Screen.UNKNOWN}
_AFTER_HEX = {Screen.TECH_TREE, Screen.BUILDING_MENU, Screen.HOME, Screen.UNKNOWN}
_AFTER_NODE = {Screen.TECH_NODE_POPUP, Screen.TECH_TREE, Screen.UNKNOWN}
_AFTER_RESEARCH = {Screen.TECH_TREE, Screen.TECH_NODE_POPUP, Screen.HOME, Screen.UNKNOWN}
_AFTER_SHORT_RESEARCH = _AFTER_RESEARCH | {Screen.GET_MORE}
_AFTER_REPLENISH = {Screen.GET_MORE, Screen.TECH_NODE_POPUP, Screen.TECH_TREE, Screen.UNKNOWN,
                    Screen.REPLENISH_CONFIRM}
_AFTER_CONFIRM = {Screen.GET_MORE, Screen.TECH_NODE_POPUP, Screen.TECH_TREE, Screen.UNKNOWN}
_AFTER_LEAVE_GET_MORE = {Screen.TECH_NODE_POPUP, Screen.TECH_TREE, Screen.UNKNOWN}


class _LowBudget(Exception):
    """Not enough tap budget left for the next step and the way home."""


def _node_key(tab: str, node) -> str | None:
    stem = re.sub(r"[^a-z0-9]", "", _TIER_TAIL.sub("", node.name.strip()).lower())
    return f"{tab}:{stem}:{node.level}/{node.max_level}" if stem else None


def _only_locked(nodes) -> bool:
    """Past the researchable part of the tree: every node read whole is locked, so everything
    further down is locked too. A cut-off node says nothing either way."""
    whole = [n for n in nodes if n.state != "partial"]
    return bool(whole) and all(n.state == "locked" for n in whole)


class _Coverage:
    """What of one tree has been seen whole, in tree coordinates (screen y + `offset`)."""

    def __init__(self) -> None:
        self.offset = 0  # how far down the tree the current view is
        self.covered_to: int | None = None  # every node above this was whole in some view
        self.whole: list = []  # (x, y) of nodes read whole
        self.cut: list = []  # (x, y) of cut-off nodes not read whole in any view

    @staticmethod
    def _same(a, b) -> bool:
        return abs(a[0] - b[0]) <= 40 and abs(a[1] - b[1]) <= 60

    def see(self, nodes, bottom: int) -> None:
        if not self.behind_gap():
            end = bottom + self.offset
            self.covered_to = end if self.covered_to is None else max(self.covered_to, end)
        for node in nodes:
            at = (node.box[0], node.box[1] + self.offset)
            if node.state != "partial":
                self.whole.append(at)
                self.cut = [c for c in self.cut if not self._same(c, at)]
            elif not any(self._same(w, at) for w in self.whole + self.cut):
                self.cut.append(at)

    def behind_gap(self) -> int:
        """px between the last row known to be covered and this view, 0 when they overlap."""
        if self.covered_to is None:
            return 0
        return max(0, R.TECH_TREE_TOP + self.offset - (self.covered_to - R.TECH_NODE_SPAN))

    def behind(self) -> int:
        """How far back up the view must go: over a gap, or to a cut-off node above it."""
        top = R.TECH_TREE_TOP + self.offset
        return max([self.behind_gap()] + [top - y for _, y in self.cut if y < top])

    def cut_before_end(self, nodes) -> bool:
        """A cut-off node never read whole, at or above the locked rows of this view. One below
        them belongs to the locked part of the tree, which is not scanned. For a view that
        _only_locked accepts (so it has locked nodes)."""
        locked = [n.box[1] + self.offset for n in nodes if n.state == "locked"]
        return any(y <= max(locked) + R.TECH_NODE_SPAN // 2 for _, y in self.cut)


class TechResearchTask:
    name = "tech_research"

    def __init__(self, config) -> None:
        self.config = config

    # ------------------------------------------------------------ scheduling
    def next_due(self, state: State, now: datetime) -> datetime | None:
        return self._due(state, state.task(self.name).last_run, now)

    def _due(self, state: State, last_run: datetime | None, now: datetime) -> datetime | None:
        if last_run is None:
            return now  # never ran: look at the row; an observed end time says nothing about idle
        candidates = []
        if state.research_end is not None:
            candidates.append(state.research_end)
        peek = self.config.scheduling.busy_recheck_minutes
        if not state.research_idle and peek > 0:
            # busy (timer read or not): alliance help shortens it, so the end time is only the
            # latest it can finish; look again soon
            candidates.append(last_run + timedelta(minutes=peek))
        if state.research_idle:
            delay = self.config.scheduling.fallback_recheck_minutes  # nothing to start: slow retry
            if state.research_retry_soon and peek > 0:
                delay = min(delay, peek)  # a tree was not fully scanned: it may hold research
            candidates.append(last_run + timedelta(minutes=delay))
        return min(candidates) if candidates else None

    # ------------------------------------------------------------ run
    def run(self, ctx: Context) -> TaskResult:
        try:
            try:
                return self._run(ctx)
            except _LowBudget as e:
                ctx.log.info("tech research: stopping early (%s); the next run carries on", e)
                self._close(ctx)
                done = ctx.now()
                return TaskResult("skipped", self._due(ctx.state, done, done), f"stopped early: {e}")
        except DryRunStop as e:
            return TaskResult("dry_run_stopped", None, str(e))
        except NavigationError as e:
            ctx.log.warning("tech research aborted: %s", e)
            self._save_shot(ctx, "tech-aborted")
            if not isinstance(e, navigation.GaveUp):
                try:
                    navigation.ensure_home(ctx)
                except (NavigationError, DryRunStop) as e2:
                    ctx.log.warning("tech research: could not get back home: %s", e2)
            return TaskResult("aborted", None, str(e))

    def _run(self, ctx: Context) -> TaskResult:
        self._require(ctx, 1, "to read the Tech Research row")
        frame = navigation.open_building_panel(ctx)
        row = screens.parse_tech_row(frame)
        if row is None:
            self._save_shot(ctx, "tech-no-row")
            self._close(ctx)
            return TaskResult("failed", None, "no Tech Research row read (screenshot saved)")
        self._record(ctx, row)
        if row.state == "busy":
            self._close(ctx)
            return TaskResult("ok", self._due(ctx.state, ctx.now(), ctx.now()), "research already running")
        if row.state not in ("idle", "completed"):
            self._close(ctx)
            return TaskResult("skipped", None, f"Tech Research row is {row.state}; not touching it")

        if row.state == "completed" and row.check is not None:
            row = self._collect(ctx, row)
            if row is None:
                return TaskResult("aborted", None, "could not collect the finished research")
        if self._all_waiting(ctx):
            ctx.log.info("tech research: every tree is waiting (nothing to start at the last scan)")
            ctx.state.research_idle = True
            ctx.state.research_retry_soon = False
            self._close(ctx)
            done = ctx.now()
            return TaskResult("skipped", self._due(ctx.state, done, done),
                              "every tree is waiting; no research to start yet")
        try:
            started = self._start(ctx, row)
        except _LowBudget:
            ctx.state.research_idle = True
            ctx.state.research_retry_soon = not self._all_waiting(ctx)
            raise
        ctx.state.research_idle = not started
        ctx.state.research_retry_soon = not started and not self._all_waiting(ctx)
        self._close(ctx)
        done = ctx.now()
        return TaskResult("ok" if started else "skipped", self._due(ctx.state, done, done),
                          "research started" if started else "no research started")

    # ------------------------------------------------------------ panel
    def _record(self, ctx: Context, row) -> None:
        st, now = ctx.state, ctx.now()
        if row.state == "busy":
            if row.remaining is not None:
                st.research_end = now + row.remaining
                ctx.log.info("tech research busy, ends %s", st.research_end.strftime("%H:%M:%S"))
            else:
                ctx.log.info("tech research busy, timer not read")
            st.research_idle = False
        elif row.state in ("idle", "completed"):
            st.research_end = None
            st.clear_note("research")
            ctx.log.info("tech research %s (%s)", row.state, row.label)
        else:
            ctx.log.info("tech research in an unknown state (%s); not touching it", row.label)

    def _close(self, ctx: Context) -> None:
        try:
            navigation.ensure_home(ctx)
        except DryRunStop as e:
            ctx.log.info("%s", e)  # reading finished; only the closing tap was simulated

    # ------------------------------------------------------------ completed row
    def _collect(self, ctx: Context, row):
        """Tick hex -> (city view: tap the building at the camera once) -> re-read the panel.
        Returns the fresh Idle row, or None when it is not Idle after collecting."""
        self._require(ctx, 3, "to collect the finished research")  # tick, building, panel again
        self._tap(ctx, row.check, "collect completed research")
        frame, screen = self._resolve(ctx, _AFTER_ARROW, {Screen.HOME_PANEL_OPEN, Screen.BUILDING_MENU,
                                                          Screen.TECH_TREE})
        if screen == Screen.HOME:  # camera moved to the Academy: a bubble may float over it
            frame, screen = navigation.screenshot_and_identify(ctx)  # fresh frame for the gate
            target = screens.parse_building_at_camera(frame, after_tap=True) \
                if screen == Screen.HOME else None
            if target is not None:
                ctx.log.info("tech research: city view after the tick; tapping the building once")
                self._tap(ctx, target, "collect research by tapping the building")
                self._resolve(ctx, _AFTER_ARROW, {Screen.HOME_PANEL_OPEN, Screen.BUILDING_MENU,
                                                  Screen.TECH_TREE})
        navigation.ensure_home(ctx)
        frame = navigation.open_building_panel(ctx)
        again = screens.parse_tech_row(frame)
        if again is not None:
            self._record(ctx, again)
        if again is None or again.state != "idle" or again.arrow is None:
            ctx.log.warning("tech research: row is not Idle after collecting (%s); not tapping again",
                            getattr(again, "state", "no row"))
            self._close(ctx)
            return None
        return again

    # ------------------------------------------------------------ start a research
    def _start(self, ctx: Context, row) -> bool:
        """arrow -> Academy menu -> Research hex -> tree -> node -> popup -> Research. True when
        the research was started (end time recorded)."""
        if row.arrow is None:
            ctx.log.warning("tech research: no arrow found; skipping")
            return False
        self._require(ctx, 3, "to open the tree")  # arrow, maybe the building, the Research hex
        self._tap(ctx, row.arrow, "queue arrow, tech research")
        frame, screen = self._resolve(ctx, _AFTER_ARROW, {Screen.BUILDING_MENU, Screen.TECH_TREE})
        if screen == Screen.HOME:  # no menu: a bubble may float over the Academy, tap it once
            frame, screen = navigation.screenshot_and_identify(ctx)
            target = screens.parse_building_at_camera(frame, after_tap=True) \
                if screen == Screen.HOME else None
            if target is not None:
                ctx.log.info("tech research: city view after the arrow; tapping the building once")
                self._tap(ctx, target, "tap the Academy at the camera")
                frame, screen = self._resolve(ctx, _AFTER_ARROW, {Screen.BUILDING_MENU, Screen.TECH_TREE})
        if screen == Screen.BUILDING_MENU:
            hexagon = screens.parse_research_hex(frame)
            if hexagon is None:
                return self._abort(ctx, "Academy menu without a usable Research hex")
            ctx.log.info("tech research: Academy menu, tapping its Research hex")
            self._tap(ctx, hexagon, "Research hex on the Academy menu")
            frame, screen = self._resolve(ctx, _AFTER_HEX, {Screen.TECH_TREE})
        if screen != Screen.TECH_TREE:
            return self._abort(ctx, f"expected the Tech Research tree, saw {screen.name}; "
                               "not touching anything unrecognised")
        return self._research_over_tabs(ctx, frame)

    def _research_over_tabs(self, ctx: Context, frame: Frame) -> bool:
        """Try each configured tab in order (select it, scan, bounded swipes, nodes) and stop at
        the first research that starts. The tree opens on the last viewed tab, so the selected
        tab is read first and tapped only when it is not the wanted one (once per tab)."""
        tabs = list(self.config.tasks.tech_research.tabs)
        if ctx.state.tech_resume in tabs:  # the last run ran out of budget there
            at = tabs.index(ctx.state.tech_resume)
            tabs = tabs[at:] + tabs[:at]
        ctx.state.tech_resume = None
        self._views = 0
        tried_tabs = 0
        for tab in tabs:
            if self._tab_waiting(ctx, tab):
                ctx.log.info("tech research: nothing to start on the %s tree before %s; skipping it",
                             tab, ctx.state.tech_tree_wait[tab].strftime("%H:%M"))
                continue
            if screens.selected_tab(frame.image, screens.ocr(frame.image)) != tab:
                target = screens.find_tech_tab(frame, tab)
                if target is None:
                    ctx.log.info("tech research: no %s tab to tap; skipping it", tab)
                    continue
                if ctx.gate.budget.remaining() < 1 + EXIT_RESERVE:
                    ctx.state.tech_resume = tab
                self._require(ctx, 1, f"to open the {tab} tab")
                ctx.log.info("tech research: opening the %s tab", tab)
                self._tap(ctx, target, f"{tab} tab")
                frame, screen = self._resolve(ctx, {Screen.TECH_TREE, Screen.UNKNOWN},
                                              {Screen.TECH_TREE})
                if screen != Screen.TECH_TREE:
                    return self._abort(ctx, f"expected the tree after the {tab} tab, saw "
                                       f"{screen.name}")
                if screens.selected_tab(frame.image, screens.ocr(frame.image)) != tab:
                    ctx.log.info("tech research: the %s tab did not open; not tapping it again", tab)
                    continue
            tried_tabs += 1
            try:
                outcome, frame = self._research_on_tab(ctx, frame, tab)
            except _LowBudget:
                # a tab that had the whole run to itself must not hold up the others
                ctx.state.tech_resume = tab if tried_tabs > 1 else tabs[(tabs.index(tab) + 1) % len(tabs)]
                raise
            if outcome == "started":
                return True
            if outcome == "abort":
                return False
        ctx.log.info("tech research: no research available on any tree (%s)",
                     ", ".join(self.config.tasks.tech_research.tabs))
        return False

    def _research_on_tab(self, ctx: Context, frame: Frame, tab: str):
        """First available node top to bottom, bounded swipes (budget per tab). Returns
        ("started" | "none" | "abort", last frame)."""
        cfg = self.config.tasks.tech_research
        full = R.TECH_SWIPE_FROM[1] - R.TECH_SWIPE_TO[1]
        top_reached = False
        measured = True  # every swipe's distance was read from the frames
        unmoved = 0
        longest = 0
        for n in range(cfg.scroll_to_top):  # the tab keeps the last scroll position
            before = frame
            frame = self._swipe(ctx, tab, f"scroll the {tab} tree back to the top, "
                                f"{n + 1}/{cfg.scroll_to_top}", up=True)
            if frame is None:
                return "abort", before
            shift = self._shift(ctx, tab, before, frame)
            if shift is None or shift > UNMOVED_PX:
                measured = False
                unmoved = 0 if screens.tree_moved(before, frame) else unmoved + 1
            elif shift >= -UNMOVED_PX:
                unmoved += 1
            else:
                unmoved = 0
                if -shift < TOP_STEP * longest:
                    top_reached = True
                    break
                longest = max(longest, -shift)
            if unmoved == 2:  # once can be a dropped swipe or a late capture
                top_reached = True
                break

        nodes = screens.find_tech_nodes(frame)  # targets must come from the latest frame
        cov = _Coverage()
        anchor = frame  # the last view whose place in the tree is known
        lost = False  # the current view's place is not known
        broken = False  # ... and could not be found again
        corrections = 0
        step = full  # drag length down, shortened when the tree moves too far
        gain = 1.0  # px of tree per px of drag, as measured
        tried: set = set()
        swipes = 0
        unmoved = 0
        all_read = True
        soft_skip = False  # a node was skipped for a reason that can pass soon
        new_view = True
        shift = 0
        while True:
            ctx.log.info("tech tree [%s]: %d node(s) %s", tab, len(nodes), [n.state for n in nodes])
            if new_view:
                self._view_shot(ctx, tab, swipes + corrections, shift)
                new_view = False
            all_read = all_read and bool(nodes)
            if not lost and not broken:
                cov.see(nodes, screens.tree_bottom(frame))
            cand = None
            for node in nodes:
                if node.state != "available" or node.target is None or (node.name, node.level) in tried:
                    continue
                if self._node_blocked(ctx, tab, node):
                    tried.add((node.name, node.level))
                    ctx.log.info("tech tree [%s]: %r still waits for its prerequisite; not opening it",
                                 tab, node.name)
                    continue
                cand = node
                break
            if cand is not None:
                tried.add((cand.name, cand.level))
                ctx.log.info("tech tree [%s]: trying %r (%s/%s)", tab, cand.name, cand.level,
                             cand.max_level)
                outcome = self._try_node(ctx, tab, cand)
                if outcome == "started":
                    return "started", frame
                if outcome == "abort":
                    return "abort", frame
                soft_skip = soft_skip or outcome == "skipped"
                frame, screen = navigation.screenshot_and_identify(ctx)  # back on the tree
                if screen != Screen.TECH_TREE:
                    self._abort(ctx, f"expected the tree after closing the popup, saw {screen.name}")
                    return "abort", frame
                nodes = screens.find_tech_nodes(frame)
                if not lost:  # the popup must not have scrolled the tree unnoticed
                    moved = screens.tree_shift(anchor, frame, screens.tree_bottom(frame))
                    if moved is not None:
                        cov.offset += moved
                        anchor = frame
                    elif screens.tree_moved(anchor, frame):
                        lost, measured = True, False
                continue

            behind = 0 if lost or broken else cov.behind()
            if (lost or behind) and not broken and cfg.max_swipes and corrections < MAX_CORRECTIONS:
                corrections += 1
                drag = step // 2 if lost else int((behind + 60) / gain)
                drag = max(R.TECH_SWIPE_MIN, min(full, drag))
                ctx.log.info("tech tree [%s]: %s; scrolling back %d px (correction %d/%d)", tab,
                             "position lost" if lost else f"{behind} px not seen whole", drag,
                             corrections, MAX_CORRECTIONS)
                before = frame
                frame = self._swipe(ctx, tab, f"scroll the {tab} tree back, correction "
                                    f"{corrections}/{MAX_CORRECTIONS}", up=True, distance=drag)
                if frame is None:
                    return "abort", before
                nodes = screens.find_tech_nodes(frame)
                shift = self._shift(ctx, tab, anchor, frame)
                if shift is not None:
                    cov.offset += shift
                    anchor, lost = frame, False
                elif screens.tree_moved(before, frame):
                    lost, measured = True, False
                else:
                    measured = False
                unmoved = 0
                new_view = True
                continue
            if lost:
                lost, broken = False, True
                ctx.log.info("tech tree [%s]: could not find the position again", tab)

            # a cut-off node still ahead at the end is looked at with the next drag down
            if _only_locked(nodes) and (broken or behind or not cov.cut_before_end(nodes)):
                ctx.log.info("tech research: only locked nodes from here down on the %s tree", tab)
                # the only evidence that puts a tree to rest: everything above was seen too
                if top_reached and all_read and measured and not (broken or behind):
                    ctx.state.tech_tree_wait[tab] = ctx.now() + (SOFT_WAIT if soft_skip
                                                                 else PREREQUISITE_WAIT)
                break
            if swipes >= cfg.max_swipes:
                ctx.log.info("tech research: no research available on the %s tree (%d node(s) "
                             "seen, %d swipe(s) used)", tab, len(nodes), swipes)
                break
            swipes += 1
            before = frame
            ctx.log.info("tech tree [%s]: nothing available on screen; swiping down (%d/%d)", tab,
                         swipes, cfg.max_swipes)
            frame = self._swipe(ctx, tab, f"scroll the {tab} tree, {swipes}/{cfg.max_swipes}",
                                distance=None if step == full else step)
            if frame is None:
                return "abort", before
            nodes = screens.find_tech_nodes(frame)
            shift = self._shift(ctx, tab, before, frame)
            new_view = True
            if shift is not None and shift < -UNMOVED_PX:
                shift = None  # backwards: not a believable match
            if shift is None:
                measured = False
                if screens.tree_moved(before, frame):
                    unmoved = 0
                    lost = not broken
                    step = max(R.TECH_SWIPE_MIN, step * 2 // 3)
                    continue
            if shift is None or shift <= UNMOVED_PX:
                unmoved += 1
            else:
                unmoved = 0
                cov.offset += shift
                anchor = frame
                gain = shift / step
                most = screens.tree_bottom(frame) - R.TECH_TREE_TOP - R.TECH_NODE_SPAN
                if shift > most:
                    step = max(R.TECH_SWIPE_MIN, int(step * 0.8 * most / shift))
            if unmoved == 2:
                ctx.log.info("tech research: the %s tree did not move after two swipes; leaving it "
                             "for now", tab)
                break
            if unmoved:
                ctx.log.info("tech research: the %s tree did not move after the swipe", tab)
        return "none", frame

    def _swipe(self, ctx: Context, tab: str, reason: str, up: bool = False,
               distance: int | None = None) -> Frame | None:
        """One drag of the tree and the frame after it; None after backing out of a surprise."""
        self._require(ctx, 1, f"to scroll the {tab} tree", swipe=True)
        navigation.swipe(ctx, reason, up=up, distance=distance)
        frame, screen = navigation.screenshot_and_identify(ctx)
        if screen != Screen.TECH_TREE:
            self._abort(ctx, f"expected the tree after a swipe{' up' if up else ''}, saw {screen.name}")
            return None
        return frame

    def _shift(self, ctx: Context, tab: str, before: Frame, after: Frame) -> int | None:
        shift = screens.tree_shift(before, after, screens.tree_bottom(after))
        ctx.log.info("tech tree [%s]: the tree moved %s", tab,
                     "an unmeasured distance" if shift is None else f"{shift} px")
        return shift

    def _view_shot(self, ctx: Context, tab: str, step: int, shift: int | None) -> None:
        if self._views < MAX_VIEW_SHOTS:
            self._views += 1
            self._save_shot(ctx, f"tech-view-{tab}-{step:02d}-shift{'unknown' if shift is None else shift}")

    def _try_node(self, ctx: Context, tab: str, node) -> str:
        """Tap a node, judge its popup. "started" | "blocked" (unmet prerequisite) | "skipped"
        (both: popup closed, tree again) | "abort" (backed out)."""
        self._require(ctx, 1, "to open a node")
        try:
            self._tap(ctx, node.target, f"tech node {node.name!r}")
        except NavigationError as e:
            if "refused" in str(e):  # e.g. the gem guard on an icon: the tap never happened
                ctx.log.info("tech tree: node %r not tappable (%s); trying the next", node.name, e)
                return "skipped"
            raise
        frame, screen = self._resolve(ctx, _AFTER_NODE, {Screen.TECH_NODE_POPUP, Screen.TECH_TREE})
        if screen == Screen.TECH_TREE:
            ctx.log.info("tech tree: node %r opened no popup; trying the next", node.name)
            return "skipped"
        if screen != Screen.TECH_NODE_POPUP:
            self._abort(ctx, f"unexpected screen {screen.name} after tapping a node")
            return "abort"
        popup = screens.parse_tech_popup(frame)
        if popup is not None and popup.research_button is None and popup.requirement:
            ctx.log.info("tech tree: %r is waiting for %s", node.name, popup.requirement)
            self._remember_blocked(ctx, tab, node)
            self._close_popup(ctx, popup)
            return "blocked"
        if self._can_replenish_for(ctx, popup):
            # Research, Replenish All, Confirm, close Get More (then the reserve)
            self._require(ctx, 4, "for Replenish All")
            return self._try_short_node(ctx, node, popup)
        problem = self._popup_problem(popup)
        if problem:
            ctx.log.info("tech tree: %r skipped: %s", node.name, problem)
            self._close_popup(ctx, popup)
            return "skipped"
        ctx.log.info("tech tree: researching %r, takes %s", popup.title, popup.duration)
        self._tap(ctx, popup.research_button, f"Research, {popup.title}")
        return self._after_research(ctx, popup)

    def _after_research(self, ctx: Context, popup) -> str:
        """Research was tapped on a popup whose cost is met: expect the tree with the bar."""
        frame, screen = self._resolve(ctx, _AFTER_RESEARCH, {Screen.TECH_TREE})
        if screen == Screen.TECH_NODE_POPUP:
            self._abort(ctx, "Research was tapped but the popup is still open; not tapping again")
            return "abort"
        if screen != Screen.TECH_TREE:
            self._abort(ctx, f"unexpected screen {screen.name} after Research")
            return "abort"
        bar = screens.parse_research_bar(frame)
        remaining = getattr(bar, "remaining", None) or popup.duration
        ctx.state.research_end = ctx.now() + remaining if remaining is not None else None
        if getattr(popup, "title", ""):
            ctx.state.note("research", str(popup.title), "researching", ctx.now())
        ctx.log.info("tech research started, ends %s",
                     ctx.state.research_end.strftime("%H:%M:%S") if remaining is not None
                     else "(time not read)")
        if self.config.tasks.tech_research.tap_help:
            help_btn = getattr(bar, "help_button", None)
            if help_btn is None:
                ctx.log.info("tech research: no Help button read on the bar; not tapping")
            else:
                try:
                    self._tap(ctx, help_btn, "Help on the research bar (once)")
                except NavigationError as e:
                    if "refused" not in str(e):
                        raise
                    ctx.log.info("tech research: Help not tapped (%s); the research is running", e)
        return "started"

    # ------------------------------------------------------------ short cost: Replenish All
    def _can_replenish_for(self, ctx: Context, popup) -> bool:
        """A readable popup with a SHORT cost and the teal Research button, while today's
        Replenish All budget is not used up. Anything else keeps the plain skip behaviour."""
        if popup is None or not popup.shortfall or not popup.costs or popup.research_button is None:
            return False
        cap = self.config.tasks.tech_research.max_replenish_per_day
        day = ctx.now().date()
        if ctx.state.counter("research_replenish_failed", day) > 0:
            ctx.log.info("tech tree: short cost; Replenish All did not help earlier today; "
                         "skipping the node without replenishing")
            return False
        used = ctx.state.counter("research_replenish", day)  # research's own, not construction's
        if cap <= 0 or not check_cap(ctx, "research_replenish_all", used, cap):
            ctx.log.info("tech tree: short cost, Replenish All not allowed (cap %d, used %d); "
                         "skipping the node", cap, used)
            return False
        return True

    def _try_short_node(self, ctx: Context, node, popup) -> str:
        """Short cost: Research (spends nothing) -> Get More -> Replenish All once -> close the
        dialog -> popup again -> Research once more if the cost is now met. Anything else closes
        the popup (skipped) or backs out (abort)."""
        ctx.log.info("tech tree: %r has a short cost; Research -> Get More -> Replenish All once",
                     node.name)
        self._tap(ctx, popup.research_button, f"Research (short cost), {popup.title}")
        frame, screen = self._resolve(ctx, _AFTER_SHORT_RESEARCH, {Screen.TECH_TREE, Screen.GET_MORE})
        if screen == Screen.TECH_NODE_POPUP:
            ctx.log.info("tech tree: %r: Research on a short cost showed no Get More; closing", node.name)
            frame, _ = navigation.screenshot_and_identify(ctx)  # fresh frame for the gate
            self._close_popup(ctx, screens.parse_tech_popup(frame))
            return "skipped"
        if screen == Screen.TECH_TREE:  # it started after all
            return self._after_research(ctx, popup)
        if screen != Screen.GET_MORE:
            self._abort(ctx, f"unexpected screen {screen.name} after Research on a short cost")
            return "abort"
        info = screens.parse_get_more(frame)
        if info is None or info.replenish_all is None:
            ctx.log.info("tech tree: %r: no Replenish All on Get More; leaving it", node.name)
            return self._leave_get_more(ctx, frame, node, retry=False)
        ctx.log.info("tech tree: %s have %s need %s", info.resource or "?", info.have, info.need)
        self._tap(ctx, info.replenish_all, f"Replenish All ({info.resource or 'resource'})",
                  allow_replenish=True)
        day = ctx.now().date()
        ctx.state.bump("research_replenish", day)
        # Pessimistic: counts as "did not help" until the cost is seen met (cleared in
        # _after_get_more), so every failure path (still short, unknown screen, abort) stops
        # further Replenish All for the rest of the day.
        ctx.state.bump("research_replenish_failed", day)
        frame, screen = self._resolve(ctx, _AFTER_REPLENISH, {Screen.TECH_NODE_POPUP, Screen.TECH_TREE,
                                                              Screen.UNKNOWN,
                                                              Screen.REPLENISH_CONFIRM})
        if screen == Screen.REPLENISH_CONFIRM:  # "Replenish All Resources": Confirm uses bag items
            frame, screen = self._confirm_replenish(ctx, frame)
        if screen == Screen.GET_MORE:  # the dialog stays open: close it (X, else bounded BACK)
            frame, screen = navigation.screenshot_and_identify(ctx)  # fresh frame for the gate
            if screen != Screen.GET_MORE:
                return self._after_get_more(ctx, frame, screen, node, retry=True)
            return self._leave_get_more(ctx, frame, node, retry=True)
        return self._after_get_more(ctx, frame, screen, node, retry=True)

    def _confirm_replenish(self, ctx: Context, frame: Frame) -> tuple[Frame, Screen]:
        """Tap Confirm on the Replenish All Resources dialog (bag items only; never when the
        dialog mentions gems or a purchase: then close it). Returns the next settled screen."""
        info = screens.parse_replenish_confirm(frame)
        if info is not None and info.confirm is not None:
            ctx.log.info("tech tree: confirming Replenish All Resources (bag items)")
            self._tap(ctx, info.confirm, "Confirm Replenish All Resources", allow_replenish=True)
        else:
            ctx.log.info("tech tree: Replenish All Resources dialog has no safe Confirm; closing it")
            if info is not None and info.close_x is not None:
                self._tap(ctx, info.close_x, "close Replenish All Resources dialog")
            else:
                navigation.back(ctx, "close Replenish All Resources dialog")
        return self._resolve(ctx, _AFTER_CONFIRM, {Screen.TECH_NODE_POPUP, Screen.TECH_TREE,
                                                   Screen.GET_MORE})

    def _leave_get_more(self, ctx: Context, frame: Frame, node, retry: bool) -> str:
        info = screens.parse_get_more(frame)
        x = getattr(info, "close_x", None)
        if x is not None:
            self._tap(ctx, x, "close Get More dialog")
        else:
            navigation.back(ctx, "close Get More dialog")
        frame, screen = self._resolve(ctx, _AFTER_LEAVE_GET_MORE, {Screen.TECH_NODE_POPUP,
                                                                    Screen.TECH_TREE})
        return self._after_get_more(ctx, frame, screen, node, retry)

    def _after_get_more(self, ctx: Context, frame: Frame, screen: Screen, node, retry: bool) -> str:
        """Back from the dialog: the popup (re-read it; Research once more if met and `retry`,
        else close it) or the tree. Never taps Replenish All again."""
        if screen == Screen.TECH_TREE:
            return "skipped"
        if screen != Screen.TECH_NODE_POPUP:
            self._abort(ctx, f"unexpected screen {screen.name} after the Get More dialog")
            return "abort"
        again = screens.parse_tech_popup(frame)
        problem = "no Replenish All taken" if not retry else self._popup_problem(again)
        if problem:
            ctx.log.info("tech tree: %r skipped: %s", node.name, problem)
            self._close_popup(ctx, again)
            return "skipped"
        ctx.log.info("tech tree: cost now met for %r; tapping Research once more", node.name)
        day = ctx.now().date()
        ctx.state.bump("research_replenish_failed", day,
                       -ctx.state.counter("research_replenish_failed", day))  # it helped
        self._tap(ctx, again.research_button, f"Research after Replenish All, {again.title}")
        return self._after_research(ctx, again)

    @staticmethod
    def _popup_problem(popup) -> str | None:
        if popup is None:
            return "popup not parsed"
        if popup.shortfall:
            return "resource shortfall (not buying)"
        if not popup.costs:
            return "no resource costs read (unreadable is unsafe)"
        if popup.research_button is None:
            return "no teal Research button"
        return None

    def _close_popup(self, ctx: Context, popup) -> None:
        """Close the node popup with its X (or BACK when there is none), via ensure_home's rules
        but stopping as soon as the tree shows."""
        x = getattr(popup, "close_x", None)
        if x is not None:
            self._tap(ctx, x, "close tech node popup")
        else:
            navigation.back(ctx, "close tech node popup")
        self._resolve(ctx, {Screen.TECH_TREE, Screen.TECH_NODE_POPUP, Screen.UNKNOWN},
                      {Screen.TECH_TREE})

    def _abort(self, ctx: Context, why: str) -> bool:
        ctx.log.warning("tech research aborted: %s", why)
        self._save_shot(ctx, "tech-abort")
        navigation.ensure_home(ctx)
        return False

    # ------------------------------------------------------------ budget and memory
    @staticmethod
    def _require(ctx: Context, actions: int, what: str, swipe: bool = False) -> None:
        """Stop the run before a step that would not leave EXIT_RESERVE actions to get home.
        Reads the budget only; the gate still enforces every limit itself."""
        budget = ctx.gate.budget
        left = budget.remaining()
        if left < actions + EXIT_RESERVE or (swipe and budget.swipes_remaining() < 1):
            raise _LowBudget(f"tap budget low, {left} action(s) left, not enough {what}")

    @staticmethod
    def _tab_waiting(ctx: Context, tab: str) -> bool:
        until = ctx.state.tech_tree_wait.get(tab)
        return until is not None and until > ctx.now()

    def _all_waiting(self, ctx: Context) -> bool:
        return all(self._tab_waiting(ctx, tab) for tab in self.config.tasks.tech_research.tabs)

    @staticmethod
    def _node_blocked(ctx: Context, tab: str, node) -> bool:
        until = ctx.state.tech_blocked.get(_node_key(tab, node))
        return until is not None and until > ctx.now()

    @staticmethod
    def _remember_blocked(ctx: Context, tab: str, node) -> None:
        now = ctx.now()
        blocked = {k: v for k, v in ctx.state.tech_blocked.items() if v > now}
        key = _node_key(tab, node)
        if key is not None:  # an unread name cannot be recognised next time
            blocked[key] = now + PREREQUISITE_WAIT
        ctx.state.tech_blocked = blocked

    # ------------------------------------------------------------ helpers
    def _tap(self, ctx: Context, target: Target | None, reason: str,
             allow_replenish: bool = False) -> None:
        """The only tap path of this task. Buttons other than Research never get through;
        "Replenish All" only when the shortfall flow asks for it (allow_replenish)."""
        if target is not None:
            if target.kind == "button":
                if target.name in ("Replenish All", "Confirm") and allow_replenish:
                    pass
                elif target.name not in ALLOWED_BUTTONS:
                    raise NavigationError(f"refused: tech research never taps button "
                                          f"{target.name!r} ({reason})")
            elif target.kind == "nav":
                if target.name not in ALLOWED_NAV:
                    raise NavigationError(f"refused: tech research never taps {target.name!r} "
                                          f"({reason})")
            else:
                raise NavigationError(f"refused: unknown target kind {target.kind!r} ({reason})")
        navigation.tap(ctx, target, reason)

    def _resolve(self, ctx: Context, expected: set, definitive: set) -> tuple[Frame, Screen]:
        """wait_for, plus one patient re-check when the settled screen is not a real answer yet."""
        frame, screen = navigation.wait_for(ctx, expected)
        if screen not in definitive:
            ctx.sleep(GRACE_SECONDS)
            frame2, screen2 = navigation.screenshot_and_identify(ctx)
            if screen2 in definitive:
                return frame2, screen2
        return frame, screen

    def _save_shot(self, ctx: Context, tag: str) -> None:
        try:
            import cv2

            frame = getattr(ctx.device, "last_frame", None)
            if frame is None:
                return
            d = self.config.shots_dir
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"{ctx.now().strftime('%Y%m%d-%H%M%S')}-{tag}.png"
            cv2.imwrite(str(path), frame.image)
            ctx.log.info("saved screenshot %s", path)
        except Exception:  # noqa: BLE001 - best effort
            ctx.log.debug("could not save screenshot", exc_info=True)
