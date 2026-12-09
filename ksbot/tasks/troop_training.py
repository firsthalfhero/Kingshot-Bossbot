"""Troop training task: keep the Infantry / Cavalry / Archer training queues busy.

Flow per cycle: open the growth panel and read the Troops Training rows (recording each busy
row's end time). For each enabled type, in order infantry, cavalry, archer, whose row is
Idle or Completed (Completed only shows the last finished batch, so it is treated exactly
like Idle): tap its arrow, which moves the camera to the building and shows a floating
Details / Upgrade / Train menu; tap its Train hex; on the training screen check the costs
(a shortfall: Replenish All from the bag once, else skip; never buy) and tap the teal Train button; then read the countdown
on the in-progress screen as the end time. Each attempt starts from a freshly read panel
because targets are only valid for the frame they were found in.

Only the button named "Train" (the hex and the training screen's button) is ever tapped,
plus navigation targets. Upgrade, Details, Finish, Speedups and Use are refused by `_tap` even if a buggy parser
returned them, before the gate is asked; Replenish All and Confirm only inside the shortfall flow. Anything
unexpected after a tap (unknown screen, a dialog, the wrong troop type, unreadable costs)
aborts that type touching nothing but navigation.ensure_home.

The screens module owns the new Screen members and parsers; they are looked up lazily so
this module imports before they exist.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from ksbot import navigation, screens
from ksbot.activity import camp_upgrade_end
from ksbot.model import Frame, Target
from ksbot.navigation import DryRunStop, NavigationError
from ksbot.policy.gate import check_cap
from ksbot.state import State
from ksbot.tasks.base import Context, TaskResult

log = logging.getLogger("ksbot.troop_training")

TROOP_TYPES = ("infantry", "cavalry", "archer")
SHORT = "resource shortfall (Replenish All not allowed, not possible or did not help)"
FILLABLE = ("idle", "completed")
ALLOWED_BUTTONS = frozenset({"Train", "Promotion"})
PROMOTE_NAV = frozenset({"troop_tier", "troop_promote_arrow"})
# construction-only (Upgrade hex of the same menu, tutorial-hand dismissal) or reconnect-only targets
FORBIDDEN_NAV = frozenset({"menu_upgrade_hex", "dismiss_hand", "reconnect_button",
                           "menu_research_hex", "tech_node", "research_help", "tech_growth_tab",
                           "tech_economy_tab", "tech_battle_tab", "furniture_upgrade"})  # (troop_tier / troop_promote_arrow are ours)
GRACE_SECONDS = 3.0
TOP_TIER_TTL = timedelta(hours=12)  # how long a camp's chosen top tier is trusted before re-probing
MAX_TIER_PROBES = 5  # tier hexes tapped (right to left) before giving up; each is one selection tap

_AFTER_ARROW = ("BUILDING_MENU", "TRAINING", "TRAINING_IN_PROGRESS", "GET_MORE", "HOME",
                "HOME_PANEL_OPEN", "UNKNOWN")
_AFTER_TRAIN = ("TRAINING", "TRAINING_IN_PROGRESS", "BUILDING_MENU", "GET_MORE", "HOME",
                "HOME_PANEL_OPEN", "UNKNOWN")
_AFTER_SHORT_TAP = ("GET_MORE", "TRAINING", "PROMOTION", "TRAINING_IN_PROGRESS", "BUILDING_MENU",
                    "HOME", "HOME_PANEL_OPEN", "UNKNOWN")
_AFTER_REPLENISH = ("GET_MORE", "TRAINING", "PROMOTION", "REPLENISH_CONFIRM", "UNKNOWN")
_AFTER_CONFIRM = ("GET_MORE", "TRAINING", "PROMOTION", "UNKNOWN")
_AFTER_PROMOTE = ("PROMOTION", "TRAINING", "TRAINING_IN_PROGRESS", "HOME", "HOME_PANEL_OPEN",
                  "UNKNOWN")


def _screens(*names: str) -> set:
    """Screen members by name; names the screens module does not have yet are dropped."""
    found = (getattr(screens.Screen, n, None) for n in names)
    return {s for s in found if s is not None}


class TroopTrainingTask:
    name = "troop_training"

    def __init__(self, config) -> None:
        self.config = config
        self._top_tier: dict[str, tuple[str, datetime]] = {}  # troop -> (title, chosen at)

    # ------------------------------------------------------------ config
    def _enabled_types(self) -> list[str]:
        cfg = self.config.tasks.troop_training
        return [t for t in TROOP_TYPES if getattr(cfg, t)]

    # ------------------------------------------------------------ scheduling
    def next_due(self, state: State, now: datetime) -> datetime | None:
        return self._due(state, state.task(self.name).last_run, now)

    def _due(self, state: State, last_run: datetime | None, now: datetime) -> datetime | None:
        if last_run is None:
            return now  # never ran: look at the panel; observed end times say nothing about idle rows
        enabled = set(self._enabled_types())
        candidates = [end for troop, end in state.training_end.items() if troop in enabled]
        if any(t in enabled for t in state.training_idle):
            fallback = timedelta(minutes=self.config.scheduling.fallback_recheck_minutes)
            candidates.append(last_run + fallback)  # idle but unfillable: slow retry, no hammering
        return min(candidates) if candidates else None

    # ------------------------------------------------------------ run
    def run(self, ctx: Context) -> TaskResult:
        progress = _Progress()
        try:
            return self._run(ctx, progress)
        except DryRunStop as e:
            return TaskResult("dry_run_stopped", None, str(e))
        except NavigationError as e:
            ctx.log.warning("troop training aborted: %s", e)
            self._save_shot(ctx, "training-aborted")
            if not isinstance(e, navigation.GaveUp):
                try:
                    navigation.ensure_home(ctx)
                except (NavigationError, DryRunStop) as e2:
                    ctx.log.warning("troop training: could not get back home: %s", e2)
            return TaskResult("aborted", None, f"{e}; {progress.notes()}".strip("; "))

    def _run(self, ctx: Context, progress: "_Progress") -> TaskResult:
        enabled = self._enabled_types()
        if not enabled:
            return TaskResult("skipped", None, "no troop types enabled")
        rows = self._read_panel(ctx, progress)
        if not rows:
            self._save_shot(ctx, "training-no-rows")
            self._close(ctx)
            return TaskResult("failed", None, "no Troops Training rows read (screenshot saved)")

        held = ctx.state.camps_held(ctx.now()) & set(enabled)  # construction wants these camps
        fresh = True  # `rows` was read after the last navigation, so its targets are usable
        attempts = max(1, self.config.tasks.troop_training.max_attempts_per_type)
        for troop in enabled:
            for attempt in range(1, attempts + 1):
                row = progress.rows.get(troop)
                if row is None or row.state not in FILLABLE:
                    ctx.log.info("%s: %s; nothing to do", troop,
                                 "no row read" if row is None else f"row is {row.state}")
                    break
                if not fresh:
                    self._read_panel(ctx, progress)
                    row = progress.rows.get(troop)
                    if row is None or row.state not in FILLABLE:
                        ctx.log.info("%s: no longer idle after re-reading the panel", troop)
                        break
                if troop in held:
                    ctx.log.info("%s: camp is held for construction; not training it", troop)
                    if row.state == "completed" and row.check is not None:
                        if self._collect_only(ctx, troop, row, progress):
                            fresh = False  # the screen changed; the next type re-reads the panel
                    break
                fresh = False
                if self._train_type(ctx, troop, row, progress):
                    progress.filled.append(troop)
                    break

        left = [t for t in enabled
                if t not in progress.filled and t not in held and progress.rows.get(t) is not None
                and progress.rows[t].state in FILLABLE]
        ctx.state.training_idle = left
        self._close(ctx)
        done = ctx.now()
        status = "ok" if not left else "skipped"
        return TaskResult(status, self._due(ctx.state, done, done), progress.notes(left))

    # ------------------------------------------------------------ panel
    def _read_panel(self, ctx: Context, progress: "_Progress") -> list:
        frame = navigation.open_building_panel(ctx)
        rows = screens.parse_troop_rows(frame) or []
        progress.rows = {r.troop: r for r in rows if r.troop in TROOP_TYPES}
        for t in list(progress.filled):  # the fresh read confirms (or not) each earlier fill
            if t in progress.rows and progress.rows[t].state in FILLABLE:
                ctx.log.warning("%s: Train was tapped but the panel does not show it busy", t)
                progress.filled.remove(t)
        self._record(ctx, rows)
        return rows

    def _record(self, ctx: Context, rows: list) -> None:
        st, now = ctx.state, ctx.now()
        for row in rows:
            if row.troop not in TROOP_TYPES:
                ctx.log.info("troop row %s: unknown type (%s); not touching it", row.index, row.label)
            elif row.state == "busy":
                if row.remaining is not None:
                    st.training_end[row.troop] = now + row.remaining
                    ctx.log.info("%s busy, ends %s", row.troop,
                                 st.training_end[row.troop].strftime("%H:%M:%S"))
                else:
                    ctx.log.info("%s busy, timer not read", row.troop)
                    self._busy_without_timer(ctx, row.troop)
            elif row.state in FILLABLE:
                st.training_end.pop(row.troop, None)
                st.clear_note(f"troop:{row.troop}")
                ctx.log.info("%s %s (%s)", row.troop, row.state, row.label)
            else:
                ctx.log.info("%s in an unknown state (%s); not touching it", row.troop, row.label)

    def _busy_without_timer(self, ctx: Context, troop: str) -> None:
        """A camp being upgraded is 'busy' with no timer. Look again when that upgrade ends (or
        after the normal busy re-check), instead of every minute off a stale training end."""
        st, now = ctx.state, ctx.now()
        up = camp_upgrade_end(st, troop)
        if up is False:  # not being upgraded: a stale past end would wake the task every cycle
            recheck = timedelta(minutes=max(1, self.config.scheduling.busy_recheck_minutes or 15))
            wake = now + recheck
        elif up is None or up <= now:
            wake = now + timedelta(minutes=max(1, self.config.scheduling.busy_recheck_minutes or 15))
        else:
            wake = up
            ctx.log.info("%s: camp is being upgraded until %s; not looking again before then",
                         troop, up.strftime("%H:%M:%S"))
        st.training_end[troop] = wake

    def _close(self, ctx: Context) -> None:
        try:
            navigation.ensure_home(ctx)
        except DryRunStop as e:
            ctx.log.info("%s", e)  # reading finished; only the closing tap was simulated

    # ------------------------------------------------------------ one troop type
    def _train_type(self, ctx: Context, troop: str, row, progress: "_Progress | None" = None
                    ) -> bool:
        """[Completed: tick -> collect] -> arrow -> floating menu -> Train -> training screen ->
        Train. True = training started (or was already running) and its end time recorded;
        always ends back home."""
        progress = progress or _Progress()
        check = getattr(row, "check", None)
        if row.state == "completed" and check is not None:
            if troop in progress.collected:
                ctx.log.info("%s: already collected once this cycle; not tapping again", troop)
                return False
            progress.collected.add(troop)
            self._tap(ctx, check, f"collect completed troops, {troop}")
            frame, screen = self._resolve(ctx, _AFTER_ARROW + ("TRAINING_IN_PROGRESS",),
                                          ("BUILDING_MENU", "TRAINING", "TRAINING_IN_PROGRESS",
                                           "HOME_PANEL_OPEN"))
            if screen in _screens("HOME"):  # camera moved to the building: a bubble may float over it
                frame, screen = self._collect_at_building(ctx, troop, frame, progress)
            if screen in _screens("HOME_PANEL_OPEN", "HOME"):
                self._read_panel(ctx, progress)  # re-opens the panel if the screen changed
                row = progress.rows.get(troop)
                if row is None or row.state != "idle" or row.arrow is None:
                    return self._abort(ctx, troop, "row is not Idle after collecting "
                                       f"({getattr(row, 'state', 'no row')}); not tapping again")
                return self._from_arrow(ctx, troop, row)
            if screen not in _screens("BUILDING_MENU", "TRAINING", "TRAINING_IN_PROGRESS"):
                return self._abort(ctx, troop, f"unexpected screen {getattr(screen, 'name', screen)}"
                                   " after collecting; not touching anything unrecognised")
            return self._continue(ctx, troop, frame, screen)
        return self._from_arrow(ctx, troop, row)

    def _collect_only(self, ctx: Context, troop: str, row, progress: "_Progress") -> bool:
        """Collect finished troops from a camp construction wants to upgrade: tick, then tap the
        building once if the camera lands on the plain city. Never trains. True = a collect was
        tapped (the screen has changed, so the panel must be re-read)."""
        if troop in progress.collected:
            return False
        progress.collected.add(troop)
        self._tap(ctx, row.check, f"collect completed troops, {troop} (camp held)")
        frame, screen = self._resolve(ctx, _AFTER_ARROW + ("TRAINING_IN_PROGRESS",),
                                      ("BUILDING_MENU", "TRAINING", "TRAINING_IN_PROGRESS",
                                       "HOME_PANEL_OPEN"))
        if screen in _screens("HOME"):
            self._collect_at_building(ctx, troop, frame, progress)
        try:
            navigation.ensure_home(ctx)
        except DryRunStop as e:
            ctx.log.info("%s", e)
        return True

    def _collect_at_building(self, ctx: Context, troop: str, frame: Frame, progress: "_Progress"):
        """Plain city after the tick tap: tap the building at the camera centre ONCE (collects the
        finished troops, may open the floating menu), then return the re-read (frame, screen).
        A menu that opens is handled by _continue, which only ever taps Train."""
        if troop in progress.building_tapped:
            return frame, screens.Screen.HOME
        frame, screen = navigation.screenshot_and_identify(ctx)  # fresh frame for the gate
        if screen != screens.Screen.HOME:
            return frame, screen
        target = screens.parse_building_at_camera(frame, after_tap=True)
        if target is None:
            return frame, screen
        progress.building_tapped.add(troop)
        ctx.log.info("%s: city view after the tick; tapping the building once to collect", troop)
        self._tap(ctx, target, f"collect troops by tapping the building, {troop}")
        return self._resolve(ctx, _AFTER_ARROW + ("TRAINING_IN_PROGRESS",),
                             ("BUILDING_MENU", "TRAINING", "TRAINING_IN_PROGRESS",
                              "HOME_PANEL_OPEN"))

    def _from_arrow(self, ctx: Context, troop: str, row) -> bool:
        if row.arrow is None:
            ctx.log.warning("%s: no arrow found; skipping", troop)
            return False
        self._tap(ctx, row.arrow, f"queue arrow, {troop}")
        frame, screen = self._resolve(ctx, _AFTER_ARROW, ("BUILDING_MENU", "TRAINING",
                                                          "TRAINING_IN_PROGRESS"))
        return self._continue(ctx, troop, frame, screen)

    def _continue(self, ctx: Context, troop: str, frame: Frame, screen) -> bool:
        if screen in _screens("BUILDING_MENU"):
            menu = screens.parse_building_menu(frame)
            if menu is None or menu.train_button is None:
                return self._abort(ctx, troop, "building menu without a usable Train button")
            ctx.log.info("%s: building menu %r, tapping Train", troop, getattr(menu, "title", ""))
            self._tap(ctx, menu.train_button, f"Train hex, {troop}")
            frame, screen = self._resolve(ctx, _AFTER_TRAIN, ("TRAINING", "TRAINING_IN_PROGRESS"))

        tapped = False
        duration: timedelta | None = None
        if screen in _screens("TRAINING") and self.config.tasks.troop_training.promote:
            promoted = self._try_promote(ctx, troop, frame)
            if promoted is not None:
                return promoted
        if screen in _screens("TRAINING") and self.config.tasks.troop_training.train_top_tier:
            picked = self._ensure_top_tier(ctx, troop, frame, screen)
            if picked is None:
                return False  # aborted (already back home)
            frame, screen = picked
        if screen in _screens("TRAINING") and screens.tier_locked(frame):
            return self._abort(ctx, troop, "the selected tier is locked (Upgrade Now, no Train); "
                               "not tapping anything on it")
        if screen in _screens("TRAINING"):
            info = screens.parse_training_screen(frame)
            problem = self._training_problem(troop, info)
            if problem == SHORT and info is not None and info.train_button is not None:
                again = self._replenish_for(ctx, troop, info.train_button, "Train", ("TRAINING",))
                if again is not None:
                    frame, screen = again
                    info = screens.parse_training_screen(frame)
                    problem = self._training_problem(troop, info)
            if problem:
                return self._abort(ctx, troop, problem)
            duration = info.train_duration
            ctx.log.info("%s: training %r, takes %s, quantity %s, label seen %s", troop, info.title,
                         duration, info.quantity, info.label_seen)
            self._tap(ctx, info.train_button, f"Train, {troop}")
            tapped = True
            frame, screen = self._resolve(ctx, _AFTER_TRAIN, ("TRAINING_IN_PROGRESS",))

        if screen in _screens("TRAINING_IN_PROGRESS"):
            prog = screens.parse_training_in_progress(frame)
            remaining = getattr(prog, "remaining", None)
            if remaining is None and tapped:
                remaining = duration  # countdown unreadable: the button's duration is the estimate
            if remaining is not None:
                ctx.state.training_end[troop] = ctx.now() + remaining
            if tapped and info is not None and getattr(info, "title", ""):
                qty = getattr(info, "quantity", None)
                ctx.state.note(f"troop:{troop}", info.title, f"{qty} troops" if qty else "training",
                               ctx.now())
            ctx.log.info("%s: training %s, ends %s", troop,
                         "started" if tapped else "was already running",
                         ctx.state.training_end[troop].strftime("%H:%M:%S")
                         if remaining is not None else "(time not read)")
            self._close(ctx)
            return True
        return self._abort(ctx, troop, f"unexpected screen {getattr(screen, 'name', screen)} "
                           f"({'after Train' if tapped else 'on the way to Train'}); "
                           "not touching anything unrecognised")

    # ------------------------------------------------------------ highest tier
    def _ensure_top_tier(self, ctx: Context, troop: str, frame: Frame, screen):
        """Rule: always train the highest tier that can be trained. The game REMEMBERS the tier
        last selected (after a promotion, or by hand), so a plain Train can silently train
        Rookie troops. Working from the rightmost visible tier hex leftwards, select each in turn:
        a tier that is still locked ("Reach Barracks Lv. 16 to unlock", no Train button) is
        skipped, and the first one that shows costs and a Train button is the highest trainable
        (the originally selected tier is reached at the latest, so the screen is never left on a
        locked tier). The result is cached per camp for TOP_TIER_TTL. Returns (frame, screen) to
        train from, or None after aborting. Only tier hexes are tapped here; selecting a tier
        never spends anything."""
        now = ctx.now()
        info = screens.parse_training_screen(frame)
        title = getattr(info, "title", "") or ""
        slots = screens.parse_tier_strip(frame)
        if not slots or not any(s.selected for s in slots):
            self._abort(ctx, troop, "cannot read which tier is selected; not training an unknown tier")
            return None
        cached = self._top_tier.get(troop)
        if cached and cached[0] == title and now - cached[1] < TOP_TIER_TTL and                 not screens.tier_locked(frame):
            return frame, screen

        def trainable(f: Frame, i) -> bool:
            return (i is not None and getattr(i, "train_button", None) is not None
                    and bool(getattr(i, "costs", None)) and not screens.tier_locked(f))

        probes = 0
        k = 0  # how many hexes from the right have been passed over
        while True:
            idx = len(slots) - 1 - k
            if idx < 0:
                self._abort(ctx, troop, "no trainable tier found among the visible hexes")
                return None
            slot = slots[idx]
            if slot.selected:  # already showing this hex: is it trainable?
                if trainable(frame, info):
                    break
                k += 1
                continue
            if probes >= MAX_TIER_PROBES:
                self._abort(ctx, troop, f"no trainable tier found after {MAX_TIER_PROBES} tries; "
                            "not training a lower tier")
                return None
            probes += 1
            ctx.log.info("%s: %r is showing; trying the tier hex at x=%d", troop, title, slot.centre)
            self._tap(ctx, slot.hex, f"select a higher tier, {troop}")
            frame, screen = self._resolve(ctx, ("TRAINING", "TRAINING_IN_PROGRESS", "UNKNOWN"),
                                          ("TRAINING", "TRAINING_IN_PROGRESS"))
            if screen not in _screens("TRAINING"):
                self._abort(ctx, troop, "tier tap did not leave the training screen as expected")
                return None
            info = screens.parse_training_screen(frame)
            title = getattr(info, "title", "") or ""
            slots = screens.parse_tier_strip(frame)
            if not slots:
                self._abort(ctx, troop, "lost track of the tier hexes while probing")
                return None
            if trainable(frame, info):
                break
            ctx.log.info("%s: %r cannot be trained yet (locked); trying the next hex down",
                         troop, title)
            k += 1
        ctx.log.info("%s: training tier %r", troop, title)
        self._top_tier[troop] = (title, now)
        return frame, screen

    # ------------------------------------------------------------ promotion
    def _try_promote(self, ctx: Context, troop: str, frame: Frame) -> bool | None:
        """Promote the lowest promotable tier on this training screen: tap its tier hex, the
        orange up-arrow, then the dialog's teal Promotion button. Returns True when a promotion
        started, None when there is nothing to promote (the caller trains as before, and nothing
        was tapped), False when the flow was aborted after tapping (already back home)."""
        cfg = self.config.tasks.troop_training
        tiers = screens.parse_troop_tiers(frame)
        # One or the other per visit: promote while tiers 1..promote_max_tier still hold troops
        # (lowest first), otherwise train new ones. Tiers above the limit are never promoted.
        pick = next((t for t in tiers if t.promotable and t.tier <= cfg.promote_max_tier
                     and (t.count or 0) >= cfg.promote_min_troops), None)
        if pick is None:
            ctx.log.info("%s: no troops left in tiers 1-%d to promote; training new troops", troop,
                         cfg.promote_max_tier)
            return None
        info = screens.parse_training_screen(frame)
        if info is not None and info.troop in TROOP_TYPES and info.troop != troop:
            return self._abort(ctx, troop, f"training screen is for {info.troop}, not {troop}")
        ctx.log.info("%s: promoting tier %d (%s troops)", troop, pick.tier, pick.count)
        self._tap(ctx, pick.hex, f"select tier {pick.tier}, {troop}")
        frame, screen = self._resolve(ctx, ("TRAINING", "TRAINING_IN_PROGRESS", "UNKNOWN"),
                                      ("TRAINING", "TRAINING_IN_PROGRESS"))
        if screen not in _screens("TRAINING"):
            return self._abort(ctx, troop, "tier tap did not leave the training screen as expected")
        arrow = screens.find_promote_button(frame)
        if arrow is None:
            return self._abort(ctx, troop, "no enabled promote button after selecting the tier")
        self._tap(ctx, arrow, f"promote button, {troop}")
        frame, screen = self._resolve(ctx, _AFTER_PROMOTE, ("PROMOTION",))
        if screen not in _screens("PROMOTION"):
            return self._abort(ctx, troop, f"expected the promotion dialog, saw "
                               f"{getattr(screen, 'name', screen)}")
        dialog = screens.parse_promotion_dialog(frame)
        if dialog is not None and dialog.shortfall and dialog.promote_button is not None:
            again = self._replenish_for(ctx, troop, dialog.promote_button, "Promotion",
                                        ("PROMOTION",))
            if again is not None:
                frame, screen = again
                dialog = screens.parse_promotion_dialog(frame)
        problem = self._promotion_problem(dialog)
        if problem:
            return self._abort(ctx, troop, problem)
        ctx.log.info("%s: promotion %s troops, takes %s", troop, dialog.quantity, dialog.duration)
        self._tap(ctx, dialog.promote_button, f"Promotion, {troop}")
        frame, screen = self._resolve(ctx, _AFTER_TRAIN, ("TRAINING_IN_PROGRESS",))
        if screen not in _screens("TRAINING_IN_PROGRESS"):
            return self._abort(ctx, troop, f"unexpected screen {getattr(screen, 'name', screen)} "
                               "after Promotion; not touching anything unrecognised")
        prog = screens.parse_training_in_progress(frame)
        remaining = getattr(prog, "remaining", None) or dialog.duration
        if remaining is not None:
            ctx.state.training_end[troop] = ctx.now() + remaining
        ctx.log.info("%s: promotion started, ends %s", troop,
                     ctx.state.training_end[troop].strftime("%H:%M:%S") if remaining else "(time not read)")
        self._close(ctx)
        return True

    @staticmethod
    def _promotion_problem(dialog) -> str | None:
        if dialog is None:
            return "promotion dialog not parsed"
        if dialog.shortfall:
            return "promotion resource shortfall (not buying or replenishing)"
        if not dialog.costs:
            return "no promotion costs read (unreadable is unsafe)"
        if not dialog.quantity:
            return "promotion quantity is 0 or unread"
        if dialog.promote_button is None:
            return "no usable Promotion button"
        return None

    @staticmethod
    def _training_problem(troop: str, info) -> str | None:
        """Why we must not press Train on this training screen, or None when it is fine."""
        if info is None:
            return "training screen not parsed"
        if info.troop in TROOP_TYPES and info.troop != troop:
            return f"training screen is for {info.troop}, not {troop}"
        if info.shortfall:
            return SHORT
        if not info.costs:
            return "no resource costs read (unreadable is unsafe)"
        if info.quantity == 0:
            return "quantity is 0"
        if info.train_button is None:
            return "no usable Train button"
        return None

    def _replenish_for(self, ctx: Context, troop: str, button: Target, label: str,
                       back: tuple) -> tuple[Frame, object] | None:
        """Short of resources: press `button` (Train / Promotion: it spends nothing when short),
        expect the Get More dialog, Replenish All ONCE, Confirm (bag items only), and return the
        (frame, screen) back on `back`. None = not allowed or it did not work (the caller aborts and
        goes home). One failed attempt stops further tries for the day, like tech research."""
        cfg = self.config.tasks.troop_training
        day = ctx.now().date()
        if not cfg.replenish or cfg.max_replenish_per_day <= 0:
            return None
        if ctx.state.counter("training_replenish_failed", day) > 0:
            ctx.log.info("%s: short of resources; Replenish All did not help earlier today", troop)
            return None
        used = ctx.state.counter("training_replenish", day)
        if not check_cap(ctx, "training_replenish_all", used, cfg.max_replenish_per_day):
            ctx.log.warning("%s: short of resources; Replenish All cap reached (%d)", troop,
                            cfg.max_replenish_per_day)
            return None
        ctx.log.info("%s: short of resources; %s -> Get More -> Replenish All once", troop, label)
        self._tap(ctx, button, f"{label} (short: expect Get More), {troop}")
        frame, screen = self._resolve(ctx, _AFTER_SHORT_TAP, ("GET_MORE",) + back)
        if screen not in _screens("GET_MORE"):
            ctx.log.info("%s: no Get More dialog after %s; leaving it", troop, label)
            return None
        more = screens.parse_get_more(frame)
        if more is None or more.replenish_all is None:
            ctx.log.warning("%s: no Replenish All on Get More", troop)
            return None
        ctx.log.info("%s: shortfall: %s have %s need %s", troop, more.resource or "?", more.have,
                     more.need)
        self._tap(ctx, more.replenish_all, f"Replenish All ({more.resource or 'resource'}), {troop}",
                  allow_replenish=True)
        ctx.state.bump("training_replenish", day)
        ctx.state.bump("training_replenish_failed", day)  # cleared below when it worked
        frame, screen = self._resolve(ctx, _AFTER_REPLENISH, ("REPLENISH_CONFIRM",) + back)
        if screen in _screens("REPLENISH_CONFIRM"):  # "Replenish All Resources": Confirm uses bag items
            confirm = screens.parse_replenish_confirm(frame)
            if confirm is None or confirm.confirm is None:
                ctx.log.warning("%s: Replenish All Resources dialog has no safe Confirm", troop)
                return None
            ctx.log.info("%s: confirming Replenish All Resources (bag items)", troop)
            self._tap(ctx, confirm.confirm, f"Confirm Replenish All Resources, {troop}",
                      allow_replenish=True)
            frame, screen = self._resolve(ctx, _AFTER_CONFIRM, back)
        if screen in _screens(*back):
            ctx.state.bump("training_replenish_failed", day,
                           -ctx.state.counter("training_replenish_failed", day))  # it helped
            return frame, screen
        ctx.log.warning("%s: still short or unexpected screen after Replenish All", troop)
        return None

    def _abort(self, ctx: Context, troop: str, why: str) -> bool:
        ctx.log.warning("%s aborted: %s", troop, why)
        self._save_shot(ctx, f"training-{troop}-abort")
        navigation.ensure_home(ctx)
        return False

    # ------------------------------------------------------------ helpers
    def _tap(self, ctx: Context, target: Target | None, reason: str,
             allow_replenish: bool = False) -> None:
        """The only tap path of this task. Buttons other than Train never get through
        (Replenish All / Confirm only inside the shortfall flow)."""
        if target is not None:
            if target.kind == "button":
                if target.name not in ALLOWED_BUTTONS and not (
                        allow_replenish and target.name in ("Replenish All", "Confirm")):
                    raise NavigationError(f"refused: troop training never taps button "
                                          f"{target.name!r} ({reason})")
            elif target.kind == "nav" and target.name in FORBIDDEN_NAV:
                raise NavigationError(f"refused: troop training never taps {target.name!r} "
                                      f"({reason})")
            elif target.kind != "nav":
                raise NavigationError(f"refused: unknown target kind {target.kind!r} ({reason})")
        navigation.tap(ctx, target, reason)

    def _resolve(self, ctx: Context, expected: tuple, definitive: tuple) -> tuple[Frame, object]:
        """wait_for, plus one patient re-check when the settled screen is not a real answer yet."""
        exp, defn = _screens(*expected), _screens(*definitive)
        frame, screen = navigation.wait_for(ctx, exp)
        if screen not in defn:
            ctx.sleep(GRACE_SECONDS)
            frame2, screen2 = navigation.screenshot_and_identify(ctx)
            if screen2 in defn:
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


class _Progress:
    def __init__(self) -> None:
        self.filled: list[str] = []
        self.building_tapped: set[str] = set()  # types whose building was tapped this cycle
        self.collected: set[str] = set()  # types whose Completed tick was tapped this cycle
        self.rows: dict[str, object] = {}

    def notes(self, left: list[str] | None = None) -> str:
        parts = []
        if self.filled:
            parts.append(f"started training {self.filled}")
        if left:
            parts.append(f"could not fill {left}")
        return "; ".join(parts)
