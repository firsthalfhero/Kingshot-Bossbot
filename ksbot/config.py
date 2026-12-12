"""Typed configuration loaded from YAML. Unknown keys are errors.

There is deliberately no dry-run/live key: live mode comes only from the --live CLI flag.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from ksbot.lock import lock_dir


class ConfigError(ValueError):
    pass


def _check(section: str, name: str, value: Any, default: Any) -> Any:
    """Validate `value` against the type of `default`; return the normalised value."""
    where = f"{section}.{name}"
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: expected true/false, got {value!r}")
    elif isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}: expected an integer, got {value!r}")
    elif isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}: expected a number, got {value!r}")
        value = float(value)
    elif isinstance(default, str):
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{where}: expected a non-empty string, got {value!r}")
    elif isinstance(default, tuple) and default and isinstance(default[0], str):
        if not (isinstance(value, (list, tuple)) and value and all(isinstance(v, str) for v in value)):
            raise ConfigError(f"{where}: expected a non-empty list of names, got {value!r}")
        value = tuple(value)
    elif isinstance(default, tuple):
        ok = (
            isinstance(value, (list, tuple))
            and (len(value) >= 1 if where.endswith("backoff_minutes") else len(value) == len(default))
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
        )
        if not ok:
            raise ConfigError(f"{where}: expected a list of {len(default)} numbers, got {value!r}")
        value = tuple(value)
    return value


def _section(cls: type, raw: Any, name: str):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{name}: expected a mapping, got {type(raw).__name__}")
    known = {f.name: f for f in fields(cls)}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ConfigError(f"{name}: unknown key(s) {', '.join(unknown)}")
    defaults = cls()
    kwargs = {k: _check(name, k, v, getattr(defaults, k)) for k, v in raw.items()}
    return cls(**kwargs)


@dataclass
class AdbConfig:
    path: str = r"C:\Program Files\BlueStacks_nxt\HD-Adb.exe"
    serial: str = "127.0.0.1:5575"


@dataclass
class GameConfig:
    package: str = "com.run.tower.defense"


@dataclass
class SafetyConfig:
    max_taps_per_cycle: int = 50
    max_taps_per_hour: int = 200
    stop_file: str = "STOP"

    def __post_init__(self) -> None:
        if self.max_taps_per_cycle < 1 or self.max_taps_per_hour < 1:
            raise ConfigError("safety: tap limits must be >= 1")


@dataclass
class SchedulingConfig:
    fallback_recheck_minutes: int = 30
    # While a queue or research is busy, look again at least this often: alliance help shortens
    # timers, so the real finish is earlier than the recorded end time. 0 = trust the end time.
    busy_recheck_minutes: int = 15
    # After failing to get back to the city (someone is using the emulator, an unknown screen): look
    # again after this many minutes, doubling each consecutive failure up to fallback_recheck_minutes.
    not_home_retry_minutes: int = 5
    wake_jitter_seconds: tuple = (20, 90)
    min_sleep_seconds: int = 60
    disconnected_backoff_minutes: int = 60
    observe_interval_minutes: int = 5
    # Queue for the single-instance tap lock (ksbot.lock) at most this long, then exit (code 4).
    lock_wait_minutes: int = 20

    def __post_init__(self) -> None:
        lo, hi = self.wake_jitter_seconds
        if lo < 0 or hi < lo:
            raise ConfigError("scheduling.wake_jitter_seconds: need 0 <= low <= high")
        if self.fallback_recheck_minutes < 1 or self.disconnected_backoff_minutes < 1:
            raise ConfigError("scheduling: minute values must be >= 1")
        if self.not_home_retry_minutes < 1:
            raise ConfigError("scheduling.not_home_retry_minutes must be >= 1")
        if self.busy_recheck_minutes < 0:
            raise ConfigError("scheduling.busy_recheck_minutes must be >= 0")
        if self.min_sleep_seconds < 0 or self.observe_interval_minutes < 1:
            raise ConfigError("scheduling: min_sleep_seconds >= 0 and observe_interval_minutes >= 1")
        if self.lock_wait_minutes < 0:
            raise ConfigError("scheduling.lock_wait_minutes must be >= 0")


@dataclass
class ReconnectConfig:
    """Rules for the "logged in on another device" screen (see ksbot/reconnect.py)."""
    wait_minutes: int = 5  # first sight: do nothing this long, then tap Reconnect if still there
    kick_window_minutes: int = 5  # seen again this soon after a reconnect = kicked straight back
    backoff_minutes: tuple = (15, 30, 60)  # waits after each kick; the last value repeats
    stable_minutes: int = 30  # connected this long without a kick resets the ladder
    max_reconnects_per_day: int = 12  # Reconnect taps per local day (0 = never tap)
    no_reconnect_file: str = "NO_RECONNECT"  # while this file exists Reconnect is never tapped
    load_wait_seconds: int = 90  # after tapping, wait up to this long for the game to load

    def __post_init__(self) -> None:
        if self.wait_minutes < 1 or self.kick_window_minutes < 0 or self.stable_minutes < 0:
            raise ConfigError("reconnect: wait_minutes >= 1, kick_window_minutes/stable_minutes >= 0")
        if any(m < 1 for m in self.backoff_minutes):
            raise ConfigError("reconnect.backoff_minutes: every step must be >= 1")
        if self.max_reconnects_per_day < 0 or self.load_wait_seconds < 0:
            raise ConfigError("reconnect: max_reconnects_per_day and load_wait_seconds must be >= 0")


@dataclass
class RecoveryConfig:
    """Automated emulator recovery and the daily preventive restart (see ksbot/recovery.py)."""
    enabled: bool = True
    # triggers: sustained trouble only, never a single slow screencap or timeout
    slow_screencap_seconds: float = 5.0
    slow_samples: int = 6  # ... this many of the last `sample_window` screencaps are slower
    sample_window: int = 10
    timeouts_to_trigger: int = 3  # adb timeouts within timeout_window_minutes
    timeout_window_minutes: int = 30
    errors_to_trigger: int = 3  # adb commands failing in a row (device offline)
    # the ladder and its limits
    cooldown_minutes: int = 20
    healthy_minutes: int = 60
    max_game_restarts_per_day: int = 4
    max_emulator_restarts_per_day: int = 2
    max_emulator_launches_per_day: int = 3  # starting it when it is not running (closes nothing)
    preventive_restart_time: str = "04:30"  # local HH:MM, or "off"
    preventive_grace_minutes: int = 120
    boot_timeout_seconds: int = 180
    game_start_timeout_seconds: int = 60
    load_timeout_seconds: int = 180
    # the bot's own BlueStacks instance (the ADB port comes from adb.serial)
    player_path: str = r"C:\Program Files\BlueStacks_nxt\HD-Player.exe"
    instance: str = "Pie64_2"
    window_title: str = ""  # no default: the title comes from local.yml (recovery.window_title); empty = refuse
    conf_path: str = r"C:\ProgramData\BlueStacks_nxt\bluestacks.conf"

    def __post_init__(self) -> None:
        if not self.slow_screencap_seconds > 0:
            raise ConfigError("recovery.slow_screencap_seconds must be > 0")
        if not 2 <= self.slow_samples <= self.sample_window <= 50:
            raise ConfigError("recovery: need 2 <= slow_samples <= sample_window <= 50")
        if not 2 <= self.timeouts_to_trigger <= 50 or self.errors_to_trigger < 2:
            raise ConfigError("recovery: timeouts_to_trigger must be 2..50 and errors_to_trigger >= 2")
        for key in ("timeout_window_minutes", "cooldown_minutes", "healthy_minutes", "boot_timeout_seconds",
                    "game_start_timeout_seconds", "load_timeout_seconds"):
            if getattr(self, key) < 1:
                raise ConfigError(f"recovery.{key} must be >= 1")
        for key in ("max_game_restarts_per_day", "max_emulator_restarts_per_day",
                    "max_emulator_launches_per_day"):
            if getattr(self, key) < 0:
                raise ConfigError(f"recovery.{key} must be >= 0")
        if not 0 <= self.preventive_grace_minutes <= 720:
            raise ConfigError("recovery.preventive_grace_minutes must be between 0 and 720")
        if self.preventive_restart_time != "off" and not re.fullmatch(
                r"([01]\d|2[0-3]):[0-5]\d", self.preventive_restart_time):
            raise ConfigError('recovery.preventive_restart_time must be "HH:MM" (quoted) or "off", '
                              f"got {self.preventive_restart_time!r}")


@dataclass
class ConstructionConfig:
    enabled: bool = True
    max_attempts_per_slot: int = 2
    replenish: bool = True
    max_replenish_per_day: int = 10
    # taps on a furniture "Upgrade" (House-style sheets with no header Upgrade) per local day
    # hard brake: furniture holds + fallback taps per local day (each counts as one action)
    max_furniture_per_day: int = 100
    # furniture holds + fallback taps in one construction run
    max_furniture_holds_per_run: int = 6

    def __post_init__(self) -> None:
        if self.max_furniture_holds_per_run < 0:
            raise ConfigError("tasks.construction.max_furniture_holds_per_run must be >= 0")
        if self.max_replenish_per_day < 0:
            raise ConfigError("tasks.construction.max_replenish_per_day must be >= 0")
        if self.max_furniture_per_day < 0:
            raise ConfigError("tasks.construction.max_furniture_per_day must be >= 0")


@dataclass
class AutoJoinConfig:
    enabled: bool = True
    rearm_threshold_minutes: int = 60
    expected_full_hours: int = 8
    # after Enable/Restart the countdown must read at least expected_full_hours minus this
    verify_tolerance_minutes: int = 15


@dataclass
class TroopTrainingConfig:
    enabled: bool = True  # verified live; set false in config.yml to turn it off
    infantry: bool = True
    cavalry: bool = True
    archer: bool = True
    max_attempts_per_type: int = 1
    promote: bool = True  # promote the lowest promotable tier instead of training new troops
    promote_min_troops: int = 1  # only promote a tier holding at least this many troops
    # Replenish All (bag items, never gems) when Train / Promotion is short of resources: the button
    # is pressed, the Get More dialog's Replenish All once, then Confirm. Own daily counter
    # ('training_replenish'); 0 = never, a short cost then just skips the camp as before
    replenish: bool = True
    max_replenish_per_day: int = 5
    promote_max_tier: int = 3  # only tiers up to this one are promoted; above it, train new troops
    train_top_tier: bool = True  # before Train, select the highest tier that can be trained

    def __post_init__(self) -> None:
        if self.promote_min_troops < 1:
            raise ConfigError("tasks.troop_training.promote_min_troops must be >= 1")
        if self.max_replenish_per_day < 0:
            raise ConfigError("tasks.troop_training.max_replenish_per_day must be >= 0")
        if not 1 <= self.promote_max_tier <= 20:
            raise ConfigError("tasks.troop_training.promote_max_tier must be between 1 and 20")
        if self.max_attempts_per_type < 1:
            raise ConfigError("tasks.troop_training.max_attempts_per_type must be >= 1")


@dataclass
class TechResearchConfig:
    enabled: bool = True  # first live run still pending (see README); set false in config.yml to turn it off
    max_swipes: int = 12  # bounded downward drags PER TAB when no node is available on screen
    # Before scanning a tab, drag back up (at most this many times, stops when the tree stops moving):
    # a tab keeps the scroll position of the last one, and the researchable nodes sit near the top.
    scroll_to_top: int = 12
    tap_help: bool = True  # tap the teal Help button once after a research starts
    # Replenish All taps per local day on a short research cost, on research's OWN state counter
    # ('research_replenish'; construction's budget is separate). 0 = never replenish
    max_replenish_per_day: int = 3
    # trees to try, in order, until one research starts ("battle" is the third tab, the War tree)
    tabs: tuple = ("growth", "economy", "battle")

    def __post_init__(self) -> None:
        # per tab; the gate's own cap of 30 swipes per cycle and the tap budget still apply
        for key in ("max_swipes", "scroll_to_top"):
            if not 0 <= getattr(self, key) <= 14:
                raise ConfigError(f"tasks.tech_research.{key} must be between 0 and 14")
        if self.max_replenish_per_day < 0:
            raise ConfigError("tasks.tech_research.max_replenish_per_day must be >= 0")
        bad = [t for t in self.tabs if t not in ("growth", "economy", "battle")]
        if bad or len(set(self.tabs)) != len(self.tabs):
            raise ConfigError("tasks.tech_research.tabs: use growth / economy / battle, each once "
                              f"(got {list(self.tabs)})")


@dataclass
class RewardSurveyConfig:
    """Look-first survey of the reward screens: navigation and screenshots only, never a claim."""
    enabled: bool = False  # never run on the real game yet: off until the User approves
    interval_hours: int = 24
    visit_recruit: bool = False  # also open the Advanced / Epic recruit screens from the Daily tab

    def __post_init__(self) -> None:
        if self.interval_hours < 1:
            raise ConfigError("tasks.reward_survey.interval_hours must be >= 1")


@dataclass
class CityCameraSurveyConfig:
    """Look-first survey of the city camera: drags to a corner, sweeps the town, screenshots; taps nothing."""
    enabled: bool = False  # never run on the real game yet: off until the User approves
    interval_hours: int = 24
    max_drags: int = 28  # every drag of the run (to the corner, the sweep and the way back); the gate's cap is 30

    def __post_init__(self) -> None:
        if self.interval_hours < 1:
            raise ConfigError("tasks.city_camera_survey.interval_hours must be >= 1")
        if not 1 <= self.max_drags <= 30:
            raise ConfigError("tasks.city_camera_survey.max_drags must be between 1 and 30")


@dataclass
class RewardCollectorConfig:
    """A reward collector (goal 3, Stage 2). All are off: none has run on the real game yet."""
    enabled: bool = False
    interval_hours: int = 24
    # claim taps per UTC day (the daily reset is 00:00 UTC); 0 = never claim, only look
    max_claims_per_day: int = 5

    def __post_init__(self) -> None:
        if self.interval_hours < 1:
            raise ConfigError("tasks.rewards_*.interval_hours must be >= 1")
        if self.max_claims_per_day < 0:
            raise ConfigError("tasks.rewards_*.max_claims_per_day must be >= 0")


@dataclass
class RewardsDailyPanelConfig(RewardCollectorConfig):
    # open the Advanced / Epic recruit rows and tap the button that reads exactly Free; enabled
    # separately from the task itself, so it stays off even when the Online Rewards claim is on
    recruit_free: bool = False


@dataclass
class RewardsQuestsConfig(RewardCollectorConfig):
    max_claims_per_day: int = 12  # mission rows on the Daily and Growth tabs


@dataclass
class AllianceHelpConfig(RewardCollectorConfig):
    """alliance_help: Help All on the Alliance Help screen. Ships OFF (never run on the real game)."""
    interval_hours: int = 3
    max_claims_per_day: int = 6  # Help All taps per UTC day (at most one per run)


@dataclass
class IntelSurveyConfig(RewardCollectorConfig):
    """intel_survey / intel_pin_look: read-only looks at the Intel Mission screen. Ship OFF (never run)."""
    max_claims_per_day: int = 0  # never claims: unused


@dataclass
class IntelDeployConfig(IntelSurveyConfig):
    """intel_deploy: the one-march-at-a-time deploy flow. Ships OFF and, on top of `enabled`, behind the hard
    flag `intel_deploy_enabled` AND the code constant ksbot.intel_deploy.INTEL_DEPLOY_ENABLED (False): the
    deploy tap is unreachable unless both are switched on by a reviewed change (the User decides)."""
    interval_hours: int = 1       # the flow sets its own wake-up (a march's return); this is the fallback
    intel_deploy_enabled: bool = False
    stamina_floor: int = 50        # never deploy when the counter minus stamina_cost would fall below this
    stamina_cost: int = 10         # assumed cost of one mission (not visible on any capture yet)
    max_deploys_per_day: int = 3
    march_unknown_wait_minutes: int = 30  # re-check spacing while a march's return time is not known

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.stamina_floor < 0 or self.stamina_cost < 0 or self.max_deploys_per_day < 0:
            raise ConfigError("tasks.intel_deploy: stamina_floor, stamina_cost, max_deploys_per_day must be >= 0")
        if self.march_unknown_wait_minutes < 1:
            raise ConfigError("tasks.intel_deploy.march_unknown_wait_minutes must be >= 1")


@dataclass
class TasksConfig:
    construction: ConstructionConfig = field(default_factory=ConstructionConfig)
    troop_training: TroopTrainingConfig = field(default_factory=TroopTrainingConfig)
    tech_research: TechResearchConfig = field(default_factory=TechResearchConfig)
    auto_join: AutoJoinConfig = field(default_factory=AutoJoinConfig)
    reward_survey: RewardSurveyConfig = field(default_factory=RewardSurveyConfig)
    city_camera_survey: CityCameraSurveyConfig = field(default_factory=CityCameraSurveyConfig)
    rewards_daily_panel: RewardsDailyPanelConfig = field(default_factory=RewardsDailyPanelConfig)
    rewards_quests: RewardsQuestsConfig = field(default_factory=RewardsQuestsConfig)
    rewards_intel: RewardCollectorConfig = field(default_factory=RewardCollectorConfig)
    rewards_storehouse: RewardCollectorConfig = field(default_factory=RewardCollectorConfig)
    alliance_help: AllianceHelpConfig = field(default_factory=AllianceHelpConfig)
    intel_survey: IntelSurveyConfig = field(default_factory=IntelSurveyConfig)
    intel_pin_look: IntelSurveyConfig = field(default_factory=IntelSurveyConfig)
    intel_deploy: IntelDeployConfig = field(default_factory=IntelDeployConfig)


@dataclass
class PathsConfig:
    logs: str = "logs"
    state: str = "state.json"
    shots: str = "logs/shots"
    lock: str = "ksbot.lock"


@dataclass
class PolicyConfig:
    enabled: bool = True  # load policy/f2p.yaml and record every capped-action decision
    enforce: bool = False  # False = shadow: log only, tasks keep their own answer; True = obey the policy
    file: str = "policy/f2p.yaml"
    decisions: str = "logs/decisions.jsonl"


@dataclass
class Config:
    adb: AdbConfig = field(default_factory=AdbConfig)
    game: GameConfig = field(default_factory=GameConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    scheduling: SchedulingConfig = field(default_factory=SchedulingConfig)
    tasks: TasksConfig = field(default_factory=TasksConfig)
    reconnect: ReconnectConfig = field(default_factory=ReconnectConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    recovery: RecoveryConfig = field(default_factory=RecoveryConfig)
    root: Path = field(default_factory=lambda: Path.cwd())

    def _p(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else self.root / p

    @property
    def logs_dir(self) -> Path:
        return self._p(self.paths.logs)

    @property
    def state_path(self) -> Path:
        return self._p(self.paths.state)

    @property
    def shots_dir(self) -> Path:
        return self._p(self.paths.shots)

    @property
    def lock_path(self) -> Path:
        """In the local lock folder (ksbot.lock.lock_dir), not the project folder; absolute paths.lock as is."""
        p = Path(self.paths.lock)
        return p if p.is_absolute() else lock_dir(self.root) / p

    @property
    def legacy_lock_path(self) -> Path | None:
        """Where the lock used to be (transitional guard in InstanceLock); None for an absolute paths.lock."""
        p = Path(self.paths.lock)
        return None if p.is_absolute() else self.root / p

    @property
    def policy_path(self) -> Path:
        return self._p(self.policy.file)

    @property
    def decisions_path(self) -> Path:
        return self._p(self.policy.decisions)

    @property
    def stop_file(self) -> Path:
        return self._p(self.safety.stop_file)

    @property
    def no_reconnect_file(self) -> Path:
        return self._p(self.reconnect.no_reconnect_file)


def config_from_dict(raw: Any, root: Path | None = None) -> Config:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("config: top level must be a mapping")
    top = {"adb", "game", "safety", "scheduling", "tasks", "reconnect", "paths", "policy", "recovery"}
    unknown = sorted(set(raw) - top)
    if unknown:
        raise ConfigError(f"config: unknown key(s) {', '.join(unknown)}")
    tasks_raw = raw.get("tasks") or {}
    if not isinstance(tasks_raw, dict):
        raise ConfigError("tasks: expected a mapping")
    unknown = sorted(set(tasks_raw) - {f.name for f in fields(TasksConfig)})
    if unknown:
        raise ConfigError(f"tasks: unknown key(s) {', '.join(unknown)}")
    recovery_raw = raw.get("recovery")
    if isinstance(recovery_raw, dict) and recovery_raw.get("preventive_restart_time") is False:
        recovery_raw = {**recovery_raw, "preventive_restart_time": "off"}  # YAML reads a bare off as false
    cfg = Config(
        adb=_section(AdbConfig, raw.get("adb"), "adb"),
        game=_section(GameConfig, raw.get("game"), "game"),
        safety=_section(SafetyConfig, raw.get("safety"), "safety"),
        scheduling=_section(SchedulingConfig, raw.get("scheduling"), "scheduling"),
        tasks=TasksConfig(
            construction=_section(ConstructionConfig, tasks_raw.get("construction"), "tasks.construction"),
            troop_training=_section(TroopTrainingConfig, tasks_raw.get("troop_training"),
                                    "tasks.troop_training"),
            tech_research=_section(TechResearchConfig, tasks_raw.get("tech_research"),
                                   "tasks.tech_research"),
            auto_join=_section(AutoJoinConfig, tasks_raw.get("auto_join"), "tasks.auto_join"),
            reward_survey=_section(RewardSurveyConfig, tasks_raw.get("reward_survey"),
                                   "tasks.reward_survey"),
            city_camera_survey=_section(CityCameraSurveyConfig, tasks_raw.get("city_camera_survey"),
                                        "tasks.city_camera_survey"),
            rewards_daily_panel=_section(RewardsDailyPanelConfig, tasks_raw.get("rewards_daily_panel"),
                                         "tasks.rewards_daily_panel"),
            rewards_quests=_section(RewardsQuestsConfig, tasks_raw.get("rewards_quests"),
                                    "tasks.rewards_quests"),
            **{name: _section(RewardCollectorConfig, tasks_raw.get(name), f"tasks.{name}")
               for name in ("rewards_intel", "rewards_storehouse")},
            alliance_help=_section(AllianceHelpConfig, tasks_raw.get("alliance_help"),
                                   "tasks.alliance_help"),
            intel_survey=_section(IntelSurveyConfig, tasks_raw.get("intel_survey"), "tasks.intel_survey"),
            intel_pin_look=_section(IntelSurveyConfig, tasks_raw.get("intel_pin_look"),
                                    "tasks.intel_pin_look"),
            intel_deploy=_section(IntelDeployConfig, tasks_raw.get("intel_deploy"), "tasks.intel_deploy"),
        ),
        reconnect=_section(ReconnectConfig, raw.get("reconnect"), "reconnect"),
        paths=_section(PathsConfig, raw.get("paths"), "paths"),
        policy=_section(PolicyConfig, raw.get("policy"), "policy"),
        recovery=_section(RecoveryConfig, recovery_raw, "recovery"),
    )
    if root is not None:
        cfg.root = Path(root)
    return cfg


def load_config(path: str | Path) -> Config:
    """Load YAML config; relative paths inside it resolve against the config file's folder."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {path}: {e}") from None
    return config_from_dict(raw, root=path.resolve().parent)
