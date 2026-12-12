"""Gather everything the status page shows. Read-only: it opens files and runs `Get-CimInstance`,
`gh pr list`; it never touches the device or writes anything. Every section is gathered in its own
try block so one broken source shows an error line instead of taking the page down."""
from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

from ksbot import control, heartbeat, watchdog_state
from ksbot.config import Config
from ksbot.procutil import NO_WINDOW
from ksbot.recovery_state import (COUNTERS, EMULATOR, GAME, LAUNCH_COUNTER, PREVENTIVE_COUNTER, RECONNECT,
                                  active_flags, next_preventive, parse_time)
from ksbot.state import State

LOG_TAIL_BYTES = 400_000
EVENT_WORDS = re.compile(
    r"ALERT|WARNING|ERROR|Traceback|REFUSED|aborted|started|reconnect|Reconnect|upgrade|"
    r"researching|training|promot|policy|disconnected|STOP|skipped|could not|held|holding",
    re.IGNORECASE)
NOISE = re.compile(r"\bTAP\b|\bSWIPE\b|\bBACK\b|saved screenshot|next wake|^\s*$")
LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\w+)\s+([\w.]+): (.*)$")

_cache: dict[str, tuple[float, Any]] = {}


def cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = fn()
    _cache[key] = (now, value)
    return value


def _safe(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except Exception as e:  # noqa: BLE001 - a section must never take the page down
        return {"error": f"{type(e).__name__}: {e}"}


# ------------------------------------------------------------------ formatting
def ago(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "never"
    s = int((now - then).total_seconds())
    if s < 0:
        return "in " + _dur(-s)
    return _dur(s) + " ago"


def _dur(s: int) -> str:
    h, rem = divmod(max(0, s), 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


def until(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "unknown"
    s = int((then - now).total_seconds())
    return "due now" if s <= 0 else "in " + _dur(s)


def _parse_dt(value) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(value))
        return d if d.tzinfo else d.astimezone()
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ processes
_PS = ("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
       "Select-Object ProcessId,ParentProcessId,CreationDate,CommandLine | ConvertTo-Json -Compress")


def _classify(cmd: str) -> str | None:
    c = cmd or ""
    if "supervisor.py" in c:
        return "supervisor"
    if "status_server.py" in c:
        return "status page"
    if re.search(r"-m\s+ksbot\b", c) or "kingshot.py" in c:
        return "bot"
    return None


def list_processes() -> list[dict]:
    out = subprocess.run(["powershell", "-NoProfile", "-Command", _PS], capture_output=True,
                         text=True, timeout=20, creationflags=NO_WINDOW).stdout.strip()
    if not out:
        return []
    raw = json.loads(out)
    raw = raw if isinstance(raw, list) else [raw]
    procs = []
    for p in raw:
        role = _classify(p.get("CommandLine") or "")
        if role is None:
            continue
        created = p.get("CreationDate")
        if isinstance(created, str):
            m = re.search(r"/Date\((\d+)\)/", created)
            created = datetime.fromtimestamp(int(m.group(1)) / 1000).astimezone() if m else None
        procs.append({"pid": p.get("ProcessId"), "ppid": p.get("ParentProcessId"), "role": role,
                      "started": created, "cmd": p.get("CommandLine") or ""})
    return procs


def process_report(procs: list[dict], root: Path, now: datetime) -> dict:
    """Group processes into logical instances. A venv python.exe is a launcher that starts the real
    interpreter, so a parent and child of the same role are ONE instance, not a duplicate."""
    by_pid = {p["pid"]: p for p in procs}
    roles: dict[str, list[dict]] = {"supervisor": [], "bot": [], "status page": []}
    for p in procs:
        parent = by_pid.get(p["ppid"])
        if parent is not None and parent["role"] == p["role"]:
            continue  # the child half of a launcher pair
        roles[p["role"]].append(p)
    problems = []
    if len(roles["supervisor"]) == 0:
        problems.append("no supervisor is running")
    if len(roles["supervisor"]) > 1:
        problems.append(f"{len(roles['supervisor'])} supervisors are running (should be 1)")
    if len(roles["bot"]) == 0 and not control.is_paused(root):  # stopped on request is not a fault
        problems.append("the bot process is not running")
    if len(roles["bot"]) > 1:
        problems.append(f"{len(roles['bot'])} bot processes are running (should be 1)")
    conflicted = sorted(p.name for p in root.glob("*conflicted*"))
    if conflicted:
        problems.append("conflict-copy files in the project folder: " + ", ".join(conflicted))
    started = min((p["started"] for p in roles["bot"] if p["started"]), default=None)
    return {
        "roles": {r: [{"pid": p["pid"], "started": p["started"], "up": ago(p["started"], now)}
                      for p in v] for r, v in roles.items()},
        "problems": problems,
        "bot_started": started,
        "paused": control.is_paused(root),
        "playing_until": control.playing_until(root, now.timestamp()),  # epoch s while "I'm playing" is on
        "pending": control.pending(root),
    }


# ------------------------------------------------------------------ log
def read_tail(path: Path, nbytes: int = LOG_TAIL_BYTES) -> list[str]:
    if not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - nbytes))
        data = f.read().decode("utf-8", errors="replace")
    lines = data.splitlines()
    return lines[1:] if size > nbytes else lines


NEXT_WAKE = re.compile(r"next wake at (\d\d):(\d\d):(\d\d) because")
SLEEP_GRACE = timedelta(minutes=10)  # past its announced wake time a silent bot is a stall again


def _asleep_until(parsed: list) -> datetime | None:
    """When the bot said it would wake, if its newest log line is that announcement (it logs nothing while it
    sleeps, and back-offs run up to 60 min). The line has only a time of day: a wake earlier than the line is
    after midnight."""
    if not parsed:
        return None
    ts, _, msg = parsed[-1]
    m = NEXT_WAKE.match(msg)
    if not m:
        return None
    wake = ts.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=int(m.group(3)), microsecond=0)
    return wake + timedelta(days=1) if wake < ts else wake


def log_report(lines: list[str], now: datetime, max_events: int = 30) -> dict:
    parsed = []
    for l in lines:
        m = LOG_LINE.match(l)
        if m:
            ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").astimezone()
            parsed.append((ts, m.group(2), m.group(4)))
    last = parsed[-1][0] if parsed else None
    mode = None
    for _, _, msg in parsed:
        if "starting in LIVE mode" in msg:
            mode = "LIVE"
        elif "starting in DRY-RUN" in msg or "starting in dry" in msg.lower():
            mode = "dry-run"
    hour_ago = now - timedelta(hours=1)
    taps = sum(1 for ts, _, msg in parsed if ts >= hour_ago and re.match(r"(TAP|SWIPE|BACK)\b", msg))
    events = [(ts, lvl, msg) for ts, lvl, msg in parsed
              if EVENT_WORDS.search(msg) and not NOISE.search(msg)]
    return {"last": last, "mode": mode, "taps_last_hour": taps, "asleep_until": _asleep_until(parsed),
            "events": [{"ts": ts, "level": lvl, "msg": msg[:260]} for ts, lvl, msg in events[-max_events:]][::-1]}


# ------------------------------------------------------------------ tasks and slots
def task_report(config: Config, state: State, now: datetime) -> dict:
    from ksbot.tasks import build_tasks

    rows = []
    for t in build_tasks(config):
        rec = state.tasks.get(t.name)
        due = t.next_due(state, now)
        rows.append({"name": t.name, "last_run": rec.last_run if rec else None,
                     "last_result": rec.last_result if rec else None,
                     "note": rec.last_note if rec else "",
                     "failures": rec.consecutive_failures if rec else 0, "next": due})
    running = None
    if state.running:
        since = _parse_dt(state.running.get("since"))
        stale = since is not None and (now - since) > timedelta(minutes=20)
        running = {"task": state.running.get("task"), "since": since, "stale": stale}
    upcoming = sorted((r for r in rows if r["next"] is not None), key=lambda r: r["next"])
    return {"rows": rows, "running": running, "next_up": upcoming[0] if upcoming else None}


def slot_report(state: State, now: datetime) -> list[dict]:
    def slot(label, key, end, idle, fallback_what):
        act = state.activity.get(key) or {}
        since = _parse_dt(act.get("since"))
        status = "idle" if idle else ("busy" if end is not None or act else "unknown")
        return {"label": label, "status": status, "what": act.get("what") or (fallback_what if status == "busy" else ""),
                "detail": act.get("detail", ""), "since": since, "end": end,
                "overdue": end is not None and end < now - timedelta(minutes=2)}

    # a troop camp being upgraded cannot train: say that instead of "unknown"
    camp_of = {"barracks": "infantry", "stable": "cavalry", "archeryrange": "archer", "range": "archer"}
    upgrading: dict[str, dict] = {}
    for i in ("0", "1"):
        act = state.activity.get(f"queue:{i}") or {}
        troop = camp_of.get(re.sub(r"\s+", "", (act.get("what") or "")).lower())
        if troop and (i in state.queue_end or act):
            upgrading[troop] = {"camp": act["what"], "end": state.queue_end.get(i)}

    out = []
    for i in ("0", "1"):
        out.append(slot(f"Building queue {int(i) + 1}", f"queue:{i}", state.queue_end.get(i),
                        i in state.queue_idle and i not in state.queue_end, "(building not read yet)"))
    for troop in ("infantry", "cavalry", "archer"):
        out.append(slot(troop.title(), f"troop:{troop}", state.training_end.get(troop),
                        troop in state.training_idle and troop not in state.training_end,
                        "(troop tier not read yet)"))
    for n, x in enumerate(out[:2]):
        why = state.construction_blocked.get(str(n))
        if why and x["status"] in ("idle", "unknown"):
            x.update(status="blocked", what=why, detail="waiting for a build to finish", overdue=False)
    for x in out:
        troop = x["label"].lower()
        if troop in upgrading and (x["status"] in ("unknown", "idle") or x["overdue"]
                                or (x["status"] == "busy" and x["what"].startswith("("))):
            u = upgrading[troop]
            x.update(status="blocked", what=f"{u['camp']} is being upgraded",
                     detail="cannot train until the upgrade finishes", end=u["end"],
                     overdue=False)
    out.append(slot("Tech research", "research", state.research_end, state.research_idle,
                    "(research not read yet)"))
    held = sorted(state.camps_held(now))
    return {"slots": out, "camps_held": held}


# ------------------------------------------------------------------ policy
def policy_report(config: Config, state: State, now: datetime) -> dict:
    out: dict[str, Any] = {"enforce": config.policy.enforce, "enabled": config.policy.enabled}
    try:
        from ksbot.policy.engine import load_policy

        pol = load_policy(config.policy_path)
        out["version"] = pol.version
        out["rules"] = [{"id": rid, "rationale": " ".join(str(body["rationale"]).split()),
                         "params": {k: v for k, v in body.items() if k != "rationale"}}
                        for rid, body in pol.rules.items()]
    except Exception as e:  # noqa: BLE001
        out["rules_error"] = f"{type(e).__name__}: {e}"
    day = now.date()
    t, c = config.tasks, config.tasks.construction
    out["caps"] = [
        {"kind": "furniture", "used": state.counter("furniture", day), "cap": c.max_furniture_per_day,
         "where": "tasks.construction.max_furniture_per_day"},
        {"kind": "replenish_all", "used": state.counter("replenish", day), "cap": c.max_replenish_per_day,
         "where": "tasks.construction.max_replenish_per_day"},
        {"kind": "research_replenish_all", "used": state.counter("research_replenish", day),
         "cap": t.tech_research.max_replenish_per_day, "where": "tasks.tech_research.max_replenish_per_day"},
        {"kind": "reconnect", "used": state.counter("reconnects", day),
         "cap": config.reconnect.max_reconnects_per_day, "where": "reconnect.max_reconnects_per_day"},
    ]
    decisions: list[dict] = []
    path = config.decisions_path
    for l in read_tail(path, 600_000):
        try:
            decisions.append(json.loads(l))
        except ValueError:
            continue
    midnight = datetime.combine(day, datetime.min.time()).astimezone()
    today = [d for d in decisions if (_parse_dt(d.get("ts")) or midnight) >= midnight]
    counts: dict[str, int] = {}
    for d in today:
        key = f"{d.get('verdict')} ({', '.join(d.get('rules') or [])})"
        counts[key] = counts.get(key, 0) + 1
    notable = [d for d in decisions if d.get("verdict") != "allow"
               or "DISAGREE" in str(d.get("tap_outcome"))]
    out["total_today"] = len(today)
    out["counts_today"] = dict(sorted(counts.items()))
    out["disagreements_today"] = sum(1 for d in today if "DISAGREE" in str(d.get("tap_outcome")))
    out["recent_blocks"] = [{
        "ts": _parse_dt(d.get("ts")), "verdict": d.get("verdict"), "rules": d.get("rules"),
        "reasons": d.get("reasons"), "outcome": d.get("tap_outcome"), "action": d.get("action"),
        "request": {k: v for k, v in (d.get("facts") or {}).items()} or None}
        for d in notable[-15:]][::-1]
    out["has_log"] = path.exists()
    return out


# ------------------------------------------------------------------ recovery
def recovery_report(config: Config, state: State, now: datetime) -> dict:
    """From state.json only: no adb or process calls."""
    cfg, data, health, day = config.recovery, state.recovery, state.device_health, now.date()
    secs = [float(s) for s in health.get("latencies", [])]
    hour_ago = now - timedelta(hours=1)
    due = next_preventive(cfg, data.get("preventive_day"), now) if cfg.enabled else None
    return {
        "enabled": cfg.enabled,
        "latency": median(secs) if secs else None,
        "latency_samples": len(secs),
        "latency_at": parse_time(health.get("at")),
        "slow_limit": cfg.slow_screencap_seconds,
        "timeouts_hour": sum(1 for t in health.get("timeouts", []) if (parse_time(t) or hour_ago) > hour_ago),
        "counts": [
            {"what": "ADB reconnects", "used": state.counter(COUNTERS[RECONNECT], day), "cap": None},
            {"what": "game restarts", "used": state.counter(COUNTERS[GAME], day),
             "cap": cfg.max_game_restarts_per_day},
            {"what": "BlueStacks restarts", "used": state.counter(COUNTERS[EMULATOR], day),
             "cap": cfg.max_emulator_restarts_per_day},
            {"what": "BlueStacks starts (was not running)", "used": state.counter(LAUNCH_COUNTER, day),
             "cap": cfg.max_emulator_launches_per_day},
            {"what": "daily preventive restarts", "used": state.counter(PREVENTIVE_COUNTER, day), "cap": None},
        ],
        "preventive_time": cfg.preventive_restart_time,
        "next_preventive": due[0] if due else None,
        "flags": active_flags(data, day) if cfg.enabled else [],
        "events": [{**x, "at": parse_time(x.get("at"))} for x in data.get("events", [])[-8:]][::-1],
    }


# ------------------------------------------------------------------ pull requests
def _gh(root: Path, *args: str) -> list[dict]:
    out = subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True, timeout=25,
                         creationflags=NO_WINDOW)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:200] or "gh failed")
    return json.loads(out.stdout or "[]")


def pr_report(root: Path, bot_started: datetime | None, now: datetime) -> dict:
    opened = _gh(root, "pr", "list", "--state", "open", "--json",
                 "number,title,mergeable,headRefName,url,createdAt,isDraft")
    merged = _gh(root, "pr", "list", "--state", "merged", "--limit", "8", "--json",
                 "number,title,mergedAt,url")
    for m in merged:
        at = _parse_dt(m.get("mergedAt"))
        m["merged_at"] = at
        m["live"] = bool(bot_started and at and at <= bot_started)
    return {"open": opened, "merged": merged}


# ------------------------------------------------------------------ health
def _stop_is_from_page(root: Path) -> bool:
    """The supervisor writes STOP with this text while it stops the bot for the Stop/Restart button."""
    try:
        return (root / "STOP").read_text(encoding="ascii", errors="replace").startswith("stopped from the status page")
    except OSError:
        return False


ERROR_CURRENT_WINDOW = timedelta(hours=1)


def _error_is_current(state: State, now: datetime) -> bool:
    """last_error is never cleared: it only counts while it is recent and its task has not run ok since."""
    at = state.last_error_at
    if at is None or now - at >= ERROR_CURRENT_WINDOW:
        return False
    rec = state.tasks.get(state.last_error.split(":", 1)[0])
    return not (rec and rec.last_result == "ok" and rec.last_run and rec.last_run > at)


def _heartbeat_health(root: Path, procs: dict, now: datetime, add, info: list[str]) -> None:
    """The bot writes its heartbeat while asleep as well as while working (ksbot/heartbeat.py), so one older
    than heartbeat.BOT_HEARTBEAT_STALE with a supervisor running and the bot not stopped on purpose means
    it may be hung or have stopped silently. No heartbeat file (code from before it existed) says nothing."""
    beat = heartbeat.read(root)
    if beat is None:
        return
    age = beat.age(now)
    info.append(f"bot heartbeat {_dur(int(age.total_seconds()))} ago ({beat.phase or 'no phase'})")
    supervisor_up = bool((procs.get("roles") or {}).get("supervisor"))
    if supervisor_up and not procs.get("paused") and age >= heartbeat.BOT_HEARTBEAT_STALE:
        add("red", f"the bot has not written its heartbeat for {int(age.total_seconds() // 60)} min while the "
            "supervisor is running: it may be hung or stopped silently (last: " + (beat.phase or "no phase")[:80] + ")")


def _watchdog_health(root: Path, now: datetime, add, info: list[str]) -> None:
    """The watchdog's supervisor starts from logs/watchdog.json (the list it writes; no other state). A first
    start in an hour is a one-off; RED at watchdog_state.LOOP_STARTS_PER_HOUR (2) starts within the last hour,
    because a second death in an hour is a restart loop; at MAX_STARTS_PER_HOUR (3) the watchdog also stops
    starting the supervisor until the oldest of those is an hour old. No file, an unreadable one or no recent
    start shows nothing. Never raises."""
    try:
        now = now.replace(tzinfo=None)  # the watchdog writes naive local times
        starts = sorted(watchdog_state.load_starts(root / "logs" / "watchdog.json"))
        starts = [t for t in starts if t <= now]  # a time in the future (clock set back) says nothing
        if not starts:
            return
        recent = watchdog_state.recent_starts(starts, now)
        info.append(f"watchdog started the supervisor {ago(starts[-1], now)}; "
                    f"{len(recent)} start(s) in the last hour")
        if len(recent) >= watchdog_state.MAX_STARTS_PER_HOUR:
            add("red", f"the watchdog has started the supervisor {len(recent)} times in the last hour: a restart "
                "loop. It has hit its limit and will not start the supervisor again this hour")
        elif len(recent) >= watchdog_state.LOOP_STARTS_PER_HOUR:
            add("red", f"the watchdog has started the supervisor {len(recent)} times in the last hour: the "
                "supervisor keeps dying (a restart loop)")
    except Exception:  # noqa: BLE001 - a status line must never take the page down
        return


def health_report(config: Config, state: State, procs: dict, log: dict, now: datetime,
                  tasks: dict | None = None, slots: dict | None = None) -> dict:
    """flags: what needs attention, worst first. Each is {"sev": "red"|"amber", "text": str}."""
    flags: list[dict] = [{"sev": "red" if ("not running" in p or "no supervisor" in p
                                          or "supervisors" in p or "bot processes" in p) else "amber",
                          "text": p} for p in procs.get("problems", [])]

    def add(sev, text):
        flags.append({"sev": sev, "text": text})

    root = config.root
    if procs.get("paused") and not procs.get("playing_until"):  # a playing pause is announced by the banner
        add("amber", "the bot is stopped (you stopped it from the status page): press Start to run it")
    if (root / "STOP").exists() and not _stop_is_from_page(root):
        add("red", "the STOP file exists: the bot will stop / not start")
    if config.no_reconnect_file.exists():
        add("amber", f"{config.no_reconnect_file.name} exists: the bot will not tap Reconnect")
    if state.disconnect_first_seen is not None:
        add("amber", "disconnected (logged in elsewhere): waiting to reconnect since "
            + ago(state.disconnect_first_seen, now))
    if config.recovery.enabled:
        for reason in active_flags(state.recovery, now.date()):
            add("red", "emulator recovery gave up for today: " + reason[:200])
    info: list[str] = []
    if state.last_error:
        if state.last_error_at is not None:  # an error with no time cannot be current: say nothing
            text = f"last error {ago(state.last_error_at, now)}: " + state.last_error[:200]
            if _error_is_current(state, now):
                add("red", text)
            else:
                info.append(text.replace("last error", "last error (cleared)", 1))
    _heartbeat_health(root, procs, now, add, info)
    _watchdog_health(root, now, add, info)
    if isinstance(tasks, dict) and "rows" in tasks:
        for r in tasks["rows"]:
            bad = r["last_result"] in ("failed", "aborted") or r["failures"] >= 2
            if bad:
                add("red" if r["failures"] >= 2 else "amber",
                    f"task {r['name']}: {r['last_result']} {ago(r['last_run'], now)}"
                    + (f" ({r['failures']} in a row)" if r["failures"] else "")
                    + (f" - {r['note']}" if r["note"] else ""))
    if isinstance(slots, dict) and "slots" in slots:
        held = set(slots.get("camps_held", []))
        for x in slots["slots"]:
            if x["status"] == "idle" and x["label"].lower() not in held:  # "blocked" = camp being upgraded
                add("amber", f"{x['label']} is idle")
            if x["overdue"]:
                add("amber", f"{x['label']} is past its end time and still not re-read")
    # a problem is over once a task has succeeded after it: only count lines newer than that
    ok_runs = [r["last_run"] for r in (tasks or {}).get("rows", [])
               if r.get("last_result") == "ok" and r.get("last_run")]
    since = max([now - timedelta(hours=1)] + ok_runs[-1:] + ([max(ok_runs)] if ok_runs else []))
    recent = [x for x in (log.get("events") or []) if x["level"] in ("WARNING", "ERROR")
              and re.search(r"abort|could not|refused|failed", x["msg"], re.IGNORECASE)
              and x["ts"] > since]
    if recent:
        add("amber", f"{len(recent)} abort/failure line(s) in the last hour; latest: "
            + recent[0]["ts"].strftime("%H:%M") + " " + recent[0]["msg"][:150])
    last = log.get("last")
    asleep_until = log.get("asleep_until")
    asleep = asleep_until is not None and now < asleep_until + SLEEP_GRACE
    if ((now - last) > timedelta(minutes=45) if last else True) and not asleep:
        if not any("not running" in f["text"] for f in flags):
            add("amber", "no log activity for "
                + (_dur(int((now - last).total_seconds())) if last else "ever"))
    flags.sort(key=lambda f: f["sev"] != "red")
    level = "red" if any(f["sev"] == "red" for f in flags) else ("amber" if flags else "green")
    return {"level": level, "flags": flags, "info": info}


# ------------------------------------------------------------------ everything
def collect(config: Config, now: datetime | None = None, *, with_gh: bool = True) -> dict:
    now = now or datetime.now().astimezone()
    root = config.root
    state = _safe(State.load, config.state_path)
    data: dict[str, Any] = {"now": now}
    if isinstance(state, dict):  # State.load failed
        return {"now": now, "fatal": f"cannot read state.json: {state['error']}"}
    procs = _safe(lambda: process_report(cached("procs", 8, list_processes), root, now))
    log = _safe(lambda: log_report(read_tail(config.logs_dir / "ksbot.log"), now))
    data["processes"] = procs
    data["log"] = log
    data["tasks"] = _safe(task_report, config, state, now)
    data["slots"] = _safe(slot_report, state, now)
    data["policy"] = _safe(policy_report, config, state, now)
    data["recovery"] = _safe(recovery_report, config, state, now)
    bot_started = procs.get("bot_started") if isinstance(procs, dict) else None
    data["prs"] = (_safe(lambda: cached("prs", 120, lambda: pr_report(root, bot_started, now)))
                   if with_gh else {"error": "disabled"})
    if isinstance(procs, dict) and isinstance(log, dict):
        data["health"] = _safe(health_report, config, state, procs, log, now, data["tasks"], data["slots"])
    else:
        data["health"] = {"level": "red", "flags": [{"sev": "red", "text": "could not read process or log information"}]}
    data["budget"] = {"taps_last_hour": log.get("taps_last_hour") if isinstance(log, dict) else None,
                      "max_per_hour": config.safety.max_taps_per_hour}
    return data
