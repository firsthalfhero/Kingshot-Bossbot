"""HTML for the status page. Phone first: one column, the status, what needs attention, the tasks and
what is being built up top; everything else folded away below, each with a one-line summary."""
from __future__ import annotations

from datetime import datetime
from html import escape as e

from ksbot.status.collect import ago, until

CSS = """
*{box-sizing:border-box}
body{font:16px/1.45 system-ui,Segoe UI,sans-serif;margin:0;background:#12161c;color:#dde3ea}
.wrap{max-width:760px;margin:0 auto;padding:10px 12px 40px}
.banner{border-radius:12px;padding:16px 18px;margin:6px 0 12px;display:flex;align-items:center;gap:14px}
.banner.green{background:#12351f;border:1px solid #2ea043}.banner.amber{background:#3a2c0b;border:1px solid #d29922}
.banner.red{background:#3d1417;border:1px solid #f85149}
.banner .big{font-size:24px;font-weight:700;line-height:1.15}.banner .sub{font-size:14px;color:#b6c2d0;margin-top:3px}
.dot{width:22px;height:22px;border-radius:50%;flex:none}
.green .dot{background:#3fb950}.amber .dot{background:#d29922}.red .dot{background:#f85149}
.box{background:#1b222b;border:1px solid #2a3441;border-radius:12px;padding:14px;margin-bottom:12px}
h2{font-size:14px;margin:0 0 10px;color:#9fb0c3;text-transform:uppercase;letter-spacing:.06em}
.attn{border-color:#d29922}.attn.redbox{border-color:#f85149}
.flag{padding:8px 10px;border-radius:8px;margin:6px 0;font-size:15px}
.flag.red{background:#3d1417}.flag.amber{background:#3a2c0b}
textarea{width:100%;height:150px;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:8px;
 padding:8px;font:12.5px/1.4 ui-monospace,Consolas,monospace}
button{background:#238636;color:#fff;border:0;border-radius:8px;padding:11px 16px;font-size:16px;margin:6px 0}
.danger{background:#b62324}
.ctl{display:flex;flex-direction:column;gap:6px;margin-left:auto;align-self:flex-start}
.ctl form{margin:0}.mini{padding:6px 12px;font-size:13px;margin:0;width:100%}
.card{border-top:1px solid #263040;padding:12px 0}.card:first-of-type{border-top:0;padding-top:0}
.slot{margin:8px 0 0 10px;padding:8px 0 0 10px;border-left:3px solid #263040}
.row{display:flex;justify-content:space-between;gap:10px;align-items:baseline}
.title{font-size:18px;font-weight:650}.muted{color:#8b9bb0}.small{font-size:13.5px}
.pill{border-radius:999px;padding:2px 11px;font-size:13px;font-weight:600}
.p-busy,.p-ok{background:#12351f;color:#56d364}.p-idle,.p-skipped{background:#3a2c0b;color:#e3b341}
.p-bad,.p-failed,.p-aborted{background:#3d1417;color:#ff7b72}.p-unknown{background:#2a3441;color:#9fb0c3}
.what{font-size:20px;font-weight:650;margin:2px 0}
.bad{color:#f85149}.warn{color:#d29922}.ok{color:#3fb950}
details{background:#1b222b;border:1px solid #2a3441;border-radius:12px;margin-bottom:10px}
summary{padding:13px 14px;cursor:pointer;font-weight:600;list-style:none}
summary::-webkit-details-marker{display:none}summary:after{content:"+";float:right;color:#8b9bb0}
details[open] summary:after{content:"-"}summary .muted{font-weight:400;display:block;font-size:13.5px}
.inner{padding:0 14px 14px;overflow-x:auto}
table{border-collapse:collapse;width:100%}td,th{padding:5px 8px 5px 0;text-align:left;vertical-align:top;border-bottom:1px solid #263040;font-size:14px}
th{color:#8b9bb0;font-weight:600;font-size:12.5px}code{background:#12161c;padding:1px 5px;border-radius:4px;font-size:12.5px}
img{max-width:100%;border-radius:8px;border:1px solid #2a3441}a{color:#58a6ff}
"""

JS = """
function copyReport(){var t=document.getElementById('report');t.focus();t.select();t.setSelectionRange(0,999999);
var ok=false;try{ok=document.execCommand('copy')}catch(e){}
document.getElementById('copied').textContent=ok?'Copied. Paste it to Claude.':'Select all and copy (long-press the text).'}
setInterval(function(){var a=document.activeElement;
if(document.querySelector('details[open]')||(a&&a.tagName==='TEXTAREA'))return;location.reload()},60000);
"""


def _t(d: datetime | None) -> str:
    return d.strftime("%H:%M") if d else "-"


def _ts(d: datetime | None) -> str:
    return d.strftime("%H:%M:%S") if d else "-"


def _pill(text, kind: str | None = None) -> str:
    kind = kind or str(text).lower()
    return f'<span class="pill p-{e(kind)}">{e(str(text))}</span>'


def _err(sec) -> str | None:
    if isinstance(sec, dict) and "error" in sec:
        return f'<p class="bad">could not gather this: {e(sec["error"])}</p>'
    return None


# ------------------------------------------------------------------ the copy-paste report
def attention_report(d: dict) -> str:
    """Plain text for pasting to Claude: what is wrong and the evidence, nothing to look up."""
    now = d["now"]
    h = d.get("health", {})
    lines = [f"Kingshot bot status {now.strftime('%Y-%m-%d %H:%M:%S')} - {h.get('level', '?').upper()}"]
    log = d.get("log") if isinstance(d.get("log"), dict) else {}
    b = d.get("budget", {})
    lines.append(f"mode {log.get('mode') or '?'}; last log line {ago(log.get('last'), now)}; "
                 f"taps last hour {b.get('taps_last_hour')}/{b.get('max_per_hour')}")
    lines.append("")
    lines.append("NEEDS ATTENTION:" if h.get("flags") else "Nothing flagged.")
    for f in h.get("flags", []):
        lines.append(f"- [{f['sev']}] {f['text']}")
    lines += [f"({x})" for x in h.get("info", [])]
    t = d.get("tasks")
    if isinstance(t, dict) and "rows" in t:
        lines += ["", "Tasks:"]
        run = t.get("running")
        lines.append(f"- running now: {run['task'] if run else 'nothing'}")
        for r in t["rows"]:
            lines.append(f"- {r['name']}: last {r['last_result']} {ago(r['last_run'], now)}"
                         f"{' - ' + r['note'] if r['note'] else ''}; next {until(r['next'], now)}")
    s = d.get("slots")
    if isinstance(s, dict) and "slots" in s:
        lines += ["", "Slots:"]
        for x in s["slots"]:
            end = f", ends {_ts(x['end'])}" if x["end"] else ""
            lines.append(f"- {x['label']}: {x['status']} {x['what']} {x['detail']}{end}".rstrip())
        if s["camps_held"]:
            lines.append(f"- camps held for construction: {', '.join(s['camps_held'])}")
    p = d.get("policy")
    if isinstance(p, dict) and "caps" in p:
        lines += ["", f"Policy: {'ENFORCING' if p['enforce'] else 'shadow'}, {p.get('total_today', 0)} decision(s) today, "
                      f"{p.get('disagreements_today', 0)} disagreement(s)"]
        for x in p.get("recent_blocks", [])[:5]:
            lines.append(f"- {_ts(x['ts'])} {x['verdict']} {x['rules']}: {'; '.join(x['reasons'] or [])} [{x['outcome']}]")
    if isinstance(log, dict) and log.get("events"):
        bad = [x for x in log["events"] if x["level"] in ("WARNING", "ERROR")][:12]
        if bad:
            lines += ["", "Recent warnings/errors (newest first):"]
            lines += [f"- {_ts(x['ts'])} {x['level']} {x['msg']}" for x in bad]
    pr = d.get("processes")
    if isinstance(pr, dict) and "roles" in pr:
        lines += ["", "Processes: " + "; ".join(
            f"{r}: {', '.join('pid ' + str(i['pid']) for i in v) or 'NONE'}" for r, v in pr["roles"].items())]
    lines += ["", "Logs are in logs/ksbot.log; screenshots of aborts in logs/shots/."]
    return "\n".join(lines)


# ------------------------------------------------------------------ main sections
def _banner(d: dict) -> str:
    h = d.get("health", {})
    lvl = h.get("level", "amber")
    big = {"green": "All good", "amber": "Needs attention", "red": "NOT HEALTHY"}.get(lvl, "Unknown")
    n = len(h.get("flags", []))
    log = d.get("log") if isinstance(d.get("log"), dict) else {}
    sub = (f"{n} thing{'s' if n != 1 else ''} to look at &middot; " if n else "") + \
          f"{e(log.get('mode') or '?')} mode &middot; last activity {e(ago(log.get('last'), d['now']))}" + \
          "".join(f" &middot; {e(x)}" for x in h.get("info", []))
    return (f'<div class="banner {lvl}"><span class="dot"></span><div style="flex:1;min-width:0"><div class="big">{big}</div>'
            f'<div class="sub">{sub}{_ctl_state(d)}</div></div>{_controls(d)}</div>')


def _attention(d: dict) -> str:
    h = d.get("health", {})
    flags = h.get("flags", [])
    if not flags:
        return ""
    items = "".join(f'<div class="flag {f["sev"]}">{e(f["text"])}</div>' for f in flags)
    red = " redbox" if h.get("level") == "red" else ""
    return (f'<div class="box attn{red}"><h2>What needs attention</h2>{items}'
            f'<div class="muted small" style="margin-top:8px">Tap the button, then paste into the chat:</div>'
            f'<button type="button" onclick="copyReport()">Copy details for Claude</button> <span id="copied" class="small ok"></span>'
            f'<textarea id="report" readonly onclick="this.select()">{e(attention_report(d))}</textarea></div>')


# which slots each task works on (by slot label prefix)
_TASK_SLOTS = {"construction": ("Building queue",), "troop_training": ("Infantry", "Cavalry", "Archer"),
               "tech_research": ("Tech research",)}


def _slot_row(x: dict, now: datetime) -> str:
    kind = {"busy": "busy", "idle": "idle", "blocked": "idle"}.get(x["status"], "unknown")
    what = x["what"] or {"idle": "Idle", "unknown": "State not read yet"}.get(x["status"], "")
    det = f' <span class="muted">{e(x["detail"])}</span>' if x["detail"] else ""
    if x["end"]:
        od = ' <span class="bad">(past its end: re-checking)</span>' if x["overdue"] else ""
        end = f'<div class="small">finishes <b>{_t(x["end"])}</b> ({e(until(x["end"], now))}){od}</div>'
    else:
        end = '<div class="small muted">finish time not known</div>' if x["status"] == "busy" else ""
    since = (f'<div class="muted small">started {e(ago(x["since"], now))}</div>'
             if x["since"] and x["status"] == "busy" else "")
    return (f'<div class="slot"><div class="row"><span class="muted">{e(x["label"])}</span>{_pill(x["status"], kind)}</div>'
            f'<div class="what">{e(what)}</div>{det}{end}{since}</div>')


def _doing(d: dict) -> str:
    """Tasks and what each is building/training/researching, as one section."""
    t, s = d["tasks"], d["slots"]
    if (x := _err(t)):
        return f'<div class="box"><h2>Tasks</h2>{x}</div>'
    run = t["running"]
    if run:
        stale = ' <span class="warn">(stale: may have stopped mid-task)</span>' if run["stale"] else ""
        now_line = f'<span class="what">{e(run["task"])}</span> <span class="muted small">since {_t(run["since"])}{stale}</span>'
    else:
        now_line = '<span class="muted">Nothing: between tasks</span>'
    nxt = t["next_up"]
    next_line = (f'<span class="what">{e(nxt["name"])}</span> <span class="muted small">{e(until(nxt["next"], d["now"]))} ({_t(nxt["next"])})</span>'
                 if nxt else '<span class="muted">Nothing scheduled (rechecks on the fallback timer)</span>')
    slots = s["slots"] if not _err(s) else []
    used: set[int] = set()
    cards = []
    for r in t["rows"]:
        res = r["last_result"] or "never run"
        kind = {"ok": "ok", "skipped": "skipped", "failed": "bad", "aborted": "bad"}.get(res, "unknown")
        fails = f' <span class="bad small">{r["failures"]} in a row</span>' if r["failures"] else ""
        note = f'<div class="small" style="margin-top:3px">{e(r["note"])}</div>' if r["note"] else ""
        mine = [x for x in slots if x["label"].startswith(_TASK_SLOTS.get(r["name"], ("(no slots)",)))]
        used.update(id(x) for x in mine)
        rows = "".join(_slot_row(x, d["now"]) for x in mine)
        cards.append(
            f'<div class="card"><div class="row"><span class="title">{e(r["name"])}</span>{_pill(res, kind)}</div>'
            f'<div class="muted small">last ran {e(ago(r["last_run"], d["now"]))}{fails}'
            f' &middot; next: <b>{e(until(r["next"], d["now"]))}</b> ({_t(r["next"])})</div>{note}{rows}</div>')
    rest = [x for x in slots if id(x) not in used]
    if rest:
        cards.append(f'<div class="card"><div class="title">Other</div>{"".join(_slot_row(x, d["now"]) for x in rest)}</div>')
    if _err(s):
        cards.append(f'<div class="card">{_err(s)}</div>')
    held = (f'<div class="flag amber small">Held back from training for construction: {e(", ".join(s["camps_held"]))}</div>'
            if not _err(s) and s["camps_held"] else "")
    return (f'<div class="box"><h2>Tasks and what they are doing</h2><div class="muted small">Running now</div>{now_line}'
            f'<div class="muted small" style="margin-top:8px">Running next</div>{next_line}'
            f'<div style="margin-top:14px">{"".join(cards)}</div>{held}</div>')


# ------------------------------------------------------------------ folded sections
def _controls(d: dict) -> str:
    """Stop / Start / Restart, small, for the top right of the banner. They only write a request
    file; the supervisor does the work."""
    p = d.get("processes")
    if not isinstance(p, dict) or _err(p):
        return ""

    def btn(action: str, label: str, ask: str, cls: str = "") -> str:
        return (f'<form method="post" action="/control" onsubmit="return confirm(\'{ask}\')">'
                f'<input type="hidden" name="action" value="{action}">'
                f'<button type="submit" class="mini {cls}">{label}</button></form>')

    first = (btn("start", "Start", "Start the bot?") if p.get("paused")
             else btn("stop", "Stop", "Stop the bot? It finishes its current step, then stays stopped until you press Start.", "danger"))
    return (f'<div class="ctl">{first}'
            + btn("restart", "Restart", "Restart the supervisor, bot and this page? The page is unavailable for about half a minute.")
            + '</div>')


def _ctl_state(d: dict) -> str:
    p = d.get("processes")
    if not isinstance(p, dict):
        return ""
    if p.get("pending"):
        return f' &middot; <b>{e(p["pending"])} requested</b>'
    if p.get("paused"):
        return " &middot; <b>bot stopped by you</b>"
    return ""


def _fold(title: str, summary: str, inner: str) -> str:
    return (f'<details><summary>{e(title)}<span class="muted">{summary}</span></summary>'
            f'<div class="inner">{inner}</div></details>')


_CHECK_CLASS = {"done": "ok", "partial": "warn", "pending": "warn", "waiting": "muted",
                "unknown": "muted", "not automated": "muted"}


def _checklist(d: dict) -> str:
    c = d.get("checklist")
    if c is None:
        return ""
    if (x := _err(c)):
        return f'<div class="box"><h2>Daily checklist</h2>{x}</div>'
    now = d["now"]
    rows = []
    for r in c["rows"]:
        count = ""
        if r["progress"] is not None:
            count = f'{r["progress"]}' + (f' / {r["target"]}' if r["target"] is not None else "")
        if r["claimed"]:
            count += (" &middot; " if count else "") + f'claimed {r["claimed"]}'
        when = ago(_parse(r["updated"]), now) if r["updated"] else ""
        rows.append(f'<tr><td>{e(r["label"])}</td><td class="{_CHECK_CLASS.get(r["status"], "muted")}">'
                    f'{e(r["status"])}</td><td>{count}</td><td class="muted small">{e(when)}'
                    + (f'<br>{e(r["note"])}' if r["note"] else "") + "</td></tr>")
    y = c.get("yesterday")
    yline = (f'<div class="muted small">last day tracked ({e(str(y["day"]))}): {y["done"]} of {y["tracked"]} done</div>'
             if y and y.get("day") else "")
    left = until(c["resets_at"], now)
    return (f'<div class="box"><h2>Daily checklist: {c["done"]} / {c["total"]} done</h2>'
            f'<div class="muted small">resets at 00:00 UTC ({e(left)}); an unseen goal is "unknown", not a failure</div>'
            f'<table style="margin-top:6px"><tr><th>goal</th><th>status</th><th>count</th><th>last seen</th></tr>'
            f'{"".join(rows)}</table>{yline}</div>')


def _parse(value):
    try:
        d = datetime.fromisoformat(str(value))
        return d if d.tzinfo else d.astimezone()
    except ValueError:
        return None


def _policy(d: dict) -> str:
    p = d["policy"]
    if (x := _err(p)):
        return _fold("Policy decisions", "unavailable", x)
    mode = ("ENFORCING: the policy's answer is used" if p["enforce"]
            else "SHADOW: logged only, the tasks keep their own caps")
    if not p["enabled"]:
        mode = "DISABLED"
    blocked = len(p["recent_blocks"])
    summary = (f'{e("enforcing" if p["enforce"] else "shadow")} &middot; {p["total_today"]} today &middot; '
               f'{blocked} blocked/deferred/disagreed &middot; {p["disagreements_today"]} disagreement(s)')
    if "rules" in p:
        rules = "".join(
            f'<tr><td><b>{e(r["id"])}</b></td><td>{e(r["rationale"])}'
            + (f'<br><code>{e(", ".join(f"{k} = {v}" for k, v in r["params"].items()))}</code>' if r["params"] else "")
            + "</td></tr>" for r in p["rules"])
        rules = f'<h2 style="margin-top:14px">The rules (policy v{p["version"]})</h2><table>{rules}</table>'
    else:
        rules = f'<p class="bad">rules not loaded: {e(p.get("rules_error", ""))}</p>'
    caps = "".join(
        f'<tr><td>{e(c["kind"])}</td><td>{c["used"]} / {c["cap"]}</td><td class="muted"><code>{e(c["where"])}</code></td></tr>'
        for c in p["caps"])
    counts = "".join(f"<tr><td>{e(k)}</td><td>{v}</td></tr>" for k, v in p["counts_today"].items()) \
        or '<tr><td class="muted" colspan="2">no decisions logged today' + ('' if p["has_log"] else " (log not created yet: restart the bot on the new code)") + "</td></tr>"
    dis = p["disagreements_today"]
    dis_html = (f'<div class="bad">{dis} decision(s) today where the policy disagreed with the task\'s own cap</div>' if dis else
                '<div class="muted small">no decisions yet today, so there is nothing to compare</div>' if not p["total_today"] else
                '<div class="ok small">the policy and the tasks agree on every decision so far today</div>')
    blocks = "".join(
        f'<tr><td>{_ts(b["ts"])}</td><td>{e(str(b["verdict"]))}<br><span class="muted">{e(", ".join(b["rules"] or []))}</span></td>'
        f'<td>{e("; ".join(b["reasons"] or []))}<div class="muted">{e(str(b["outcome"]))}</div></td></tr>'
        for b in p["recent_blocks"]) or '<tr><td class="muted" colspan="3">nothing has been blocked, deferred or disagreed with</td></tr>'
    inner = (f'<div><b>Mode:</b> {e(mode)}</div>{dis_html}<table style="margin-top:8px">{counts}</table>'
             f'<h2 style="margin-top:14px">Recently blocked / deferred / disagreed</h2><table><tr><th>time</th><th>verdict</th><th>why</th></tr>{blocks}</table>'
             f'<h2 style="margin-top:14px">Daily caps</h2><table><tr><th>action</th><th>used / cap</th><th>set in</th></tr>{caps}</table>{rules}')
    return _fold("Policy decisions", summary, inner)


def _recovery(d: dict) -> str:
    r = d["recovery"]
    if (x := _err(r)):
        return _fold("Recovery", "unavailable", x)
    latency = "not measured yet" if r["latency"] is None else f'{r["latency"]:.1f} s'
    summary = (f'{"on" if r["enabled"] else "OFF"} &middot; screencap {latency} &middot; '
               f'{r["timeouts_hour"]} timeout(s) in the last hour')
    if r["flags"]:
        summary += ' &middot; <span class="bad">needs you</span>'
    flags = "".join(f'<div class="flag red">{e(x)}</div>' for x in r["flags"])
    seen = (f' (median of the last {r["latency_samples"]}, {e(ago(r["latency_at"], d["now"]))}; '
            f'slow is over {r["slow_limit"]:g} s)' if r["latency"] is not None else "")
    if not r["enabled"] or r["preventive_time"] == "off":
        nxt = "off"
    elif r["next_preventive"] is None:
        nxt = "-"
    elif r["next_preventive"] <= d["now"]:
        nxt = "due now"
    else:
        nxt = f'{r["next_preventive"].strftime("%a %H:%M")} ({e(until(r["next_preventive"], d["now"]))})'
    counts = "".join(
        f'<tr><td>{e(c["what"])}</td><td>{c["used"]}{"" if c["cap"] is None else " / " + str(c["cap"])}</td></tr>'
        for c in r["counts"])
    events = "".join(
        f'<tr><td>{x["at"].strftime("%d %b %H:%M") if x["at"] else "-"}</td>'
        f'<td>{e(str(x.get("action", "")))}<div class="muted">{e(str(x.get("trigger", "")))}</div></td>'
        f'<td>{e(str(x.get("outcome", "")))}<div class="muted">{e(str(x.get("detail", "")))}</div></td></tr>'
        for x in r["events"]) or '<tr><td class="muted" colspan="3">nothing yet</td></tr>'
    inner = (f'{flags}<div><b>Screencap:</b> {latency}{seen}</div><div><b>Next daily restart:</b> {nxt}</div>'
             f'<h2 style="margin-top:14px">Today</h2><table>{counts}</table>'
             f'<h2 style="margin-top:14px">Recent actions</h2><table><tr><th>time</th><th>action</th><th>outcome</th></tr>{events}</table>')
    return _fold("Recovery", summary, inner)


def _processes(d: dict) -> str:
    p = d["processes"]
    if (x := _err(p)):
        return _fold("Processes", "unavailable", x)
    rows = []
    for role, items in p["roles"].items():
        cell = ('<span class="muted">none</span>' if not items else
                "; ".join(f'pid {i["pid"]}, up {e(i["up"].replace(" ago", ""))}' for i in items))
        rows.append(f"<tr><td>{role}</td><td>{cell}</td></tr>")
    probs = "".join(f'<div class="flag amber">{e(x)}</div>' for x in p["problems"]) or '<div class="ok">one of each, no duplicates</div>'
    summary = f'{len(p["problems"])} problem(s)' if p["problems"] else "one supervisor, one bot, no duplicates"
    note = '<div class="muted small" style="margin-top:6px">A venv python.exe plus the interpreter it launches counts as one instance.</div>'
    return _fold("Processes", e(summary), f'<table>{"".join(rows)}</table>{probs}{note}')


def _prs(d: dict) -> str:
    p = d["prs"]
    if (x := _err(p)):
        return _fold("Features ready to merge", "unavailable", f'<p class="muted">{e(p.get("error", ""))}</p>')
    notlive = sum(1 for m in p["merged"] if not m["live"])
    summary = f'{len(p["open"])} open &middot; {notlive} merged but not running yet'
    op = "".join(
        f'<tr><td><a href="{e(x["url"])}">#{x["number"]}</a></td><td>{e(x["title"])}'
        f'<div class="muted">{e(x["headRefName"])} &middot; {e(str(x["mergeable"]).lower())}</div></td></tr>'
        for x in p["open"]) or '<tr><td class="muted">no open pull requests</td></tr>'
    mg = "".join(
        f'<tr><td>#{x["number"]}</td><td>{e(x["title"])}<div class="{"ok" if x["live"] else "warn"}">'
        f'{"live: merged before the bot last started" if x["live"] else "merged but NOT running yet: restart the bot"} '
        f'({_t(x["merged_at"])})</div></td></tr>' for x in p["merged"])
    return _fold("Features ready to merge", summary,
                 f'<table>{op}</table><h2 style="margin-top:14px">Recently merged</h2><table>{mg}</table>')


def _events(d: dict) -> str:
    l = d["log"]
    if (x := _err(l)):
        return _fold("Recent events", "unavailable", x)
    rows = "".join(
        f'<tr><td>{_ts(x["ts"])}</td><td class="{ {"WARNING":"warn","ERROR":"bad"}.get(x["level"], "muted") }">{e(x["level"])}</td><td>{e(x["msg"])}</td></tr>'
        for x in l["events"])
    return _fold("Recent events", f'{len(l["events"])} meaningful log lines, newest first', f"<table>{rows}</table>")


def _screen() -> str:
    return _fold("Screen now", "a read-only capture of the emulator",
                 '<img src="/screen.png" loading="lazy" alt="live screen">'
                 '<div class="muted small">refreshed with the page, at most every 10 s</div>')


def render(d: dict) -> str:
    if "fatal" in d:
        body = f'<div class="banner red"><span class="dot"></span><div class="big">{e(d["fatal"])}</div></div>'
    else:
        built = d["now"].strftime("%H:%M:%S")
        body = (_banner(d) + _attention(d) + _doing(d) + _checklist(d)
                + _policy(d) + _recovery(d) + _processes(d) + _prs(d) + _events(d) + _screen()
                + f'<div class="muted small" style="text-align:center">page built {built}; refreshes itself every minute when nothing is open</div>')
    return (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<noscript><meta http-equiv="refresh" content="60"></noscript><title>Kingshot bot status</title><style>{CSS}</style></head>'
            f'<body><div class="wrap">{body}</div><script>{JS}</script></body></html>')
