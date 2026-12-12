"""Run the Kingshot bot live and call a read-only `claude -p` when it needs attention.

    .\\.venv\\Scripts\\python.exe supervisor.py

Triggers (checked every 20 s): the bot process exits, a task has failed twice in a row,
state.json has last_error set, or the log gains an ERROR/ALERT/Traceback line.
On a trigger it runs `claude -p` limited to Read/Grep/Glob (cannot tap, run commands or edit
anything) and saves the diagnosis to logs/diagnosis-<time>.txt. At most one diagnosis per hour.
The supervisor never restarts a bot that crashed; to stop everything create the STOP file (or Ctrl+C).
The status page's buttons write a CONTROL file (ksbot/control.py): stop = stop the bot but keep the
supervisor and page up (PAUSED file), start = run the bot again, restart = stop the bot and the page and
launch a fresh supervisor (picks up merged code). "play <minutes>" is Stop with an expiry (the User is playing
the account): PAUSED records the resume time, and this loop starts the bot again then (control.resume_due),
or earlier on "resume" / Start. See ksbot/control.py.
PAUSED survives a supervisor that dies: the next one (started by watchdog.py or by hand) brings up the page
but no bot until Start is pressed. Restart ends the pause. The STOP file the supervisor writes to stop its
bot carries control.OWN_STOP_TEXT; it never overwrites or removes any other STOP.
Reports to the User's assistant go through ksbot.alerts.notify (also used by the watchdog).
The loop rewrites logs/supervisor.heartbeat so watchdog.py can report a supervisor that is alive but hung.
logs/supervisor.log is an append-only evidence log (never raises): a line when it starts (pid, parent pid and
the names of its ancestor processes, to show what launched it), when the bot starts and exits, and an
"ending: <reason>" line on every way out of main(). A last line that is not an "ending" line means the
supervisor was killed from outside without a trace (a "silent stop"); watchdog.py reads that. Observe only.
Only one supervisor may run: it holds ksbot.supervisor.lock (in the local lock folder, see ksbot.lock.lock_dir) for its whole life,
and a second one refuses to start (exit code 4) without launching a bot. The bot itself queues on ksbot.lock.
"""
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).parent
sys.path.insert(0, str(ROOT))  # run as a script from anywhere: `ksbot` must be importable
from ksbot import control  # noqa: E402 - stdlib-only module
from ksbot.alerts import notify  # noqa: E402 - stdlib-only module; the watchdog sends through it too
from ksbot.lock import InstanceLock, lock_file  # noqa: E402 - stdlib-only module
from ksbot.procutil import HIDDEN_LAUNCH, NO_WINDOW  # noqa: E402 - stdlib-only module

SUPERVISOR_LOCK = lock_file(ROOT, "ksbot.supervisor.lock")
EXIT_ALREADY_RUNNING = 4
LOG = ROOT / "logs" / "ksbot.log"
STATE = ROOT / "state.json"
COOLDOWN = datetime.timedelta(hours=1)
BAD_LINE = re.compile(r"\b(ERROR|ALERT)\b|Traceback")

SUPERVISOR_LOG = ROOT / "logs" / "supervisor.log"
SUPERVISOR_LOG_ENV = "KSBOT_SUPERVISOR_LOG"  # tests point this at a temporary file (tests/conftest.py)
HEARTBEAT = datetime.timedelta(hours=4)

PROMPT = """You are diagnosing the Kingshot bot in {root}. Trigger: {reason}.
Read-only investigation: read README.md, PLAN.md, logs/ksbot.log (last ~100 lines), state.json and the newest images in logs/shots/.
Say what went wrong, whether the game or the bot is at fault, whether the account is at risk (any gem spend or an unexpected tap), and what the user should do next. Under 200 words. Do not suggest running anything that taps unless it is a plain restart of supervisor.py.

Last log lines:
{tail}
"""


def log_event(msg: str) -> None:
    """Append one timestamped line to logs/supervisor.log. Never raises: evidence must not be able to stop us."""
    try:
        path = pathlib.Path(os.environ.get(SUPERVISOR_LOG_ENV) or SUPERVISOR_LOG)
        path.parent.mkdir(exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def ancestry(pid: int, levels: int = 4) -> str:
    """'pid name <- pid name ...' for process `pid` and its parents, to show what launched us (a terminal, the
    Task Scheduler, a tool session). Windows only, best effort, bounded by a timeout; never raises."""
    if sys.platform != "win32":
        return "unknown (not Windows)"
    ps = (f"$p={int(pid)}; 1..{int(levels)} | ForEach-Object {{ $c = Get-CimInstance Win32_Process -Filter "
          "\"ProcessId=$p\"; if ($c) { \"$($c.ProcessId) $($c.Name)\"; $p = $c.ParentProcessId } }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=20, creationflags=NO_WINDOW).stdout.splitlines()
        names = [" ".join(line.split()) for line in out if line.strip()]
        return " <- ".join(names) if names else f"{pid} (no longer running)"
    except Exception as e:  # noqa: BLE001
        return f"unknown ({type(e).__name__})"


def end(reason: str, code: int) -> int:
    """Record why main() is returning `code`, and return it."""
    log_event(f"ending: {reason} (exit code {code})")
    return code


def tail(n: int = 60) -> str:
    try:
        return "\n".join(LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return "(no log)"


def state_trigger() -> str | None:
    try:
        s = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if s.get("last_error"):
        return f"state.last_error = {s['last_error']}"
    for name, rec in (s.get("tasks") or {}).items():
        if rec.get("consecutive_failures", 0) >= 2:
            return f"task {name} failed {rec['consecutive_failures']} times in a row"
    return None


def keep_awake() -> None:
    """Stop Windows sleeping while this process lives (not a permanent setting)."""
    try:
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)  # CONTINUOUS|SYSTEM
    except Exception:  # noqa: BLE001 - non-Windows or blocked: carry on
        pass


IDLE_PRIORITY_CLASS, BELOW_NORMAL_PRIORITY_CLASS, NORMAL_PRIORITY_CLASS = 0x40, 0x4000, 0x20
MEMORY_PRIORITY_CLASS_INFO, NORMAL_MEMORY_PRIORITY = 0, 5  # ProcessMemoryPriority, MEMORY_PRIORITY_NORMAL
IO_PRIORITY_CLASS_INFO, NORMAL_IO_PRIORITY = 33, 2  # ProcessIoPriority (ntdll), IoPriorityNormal


def _win_dlls():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    handle, dword, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
    for fn, restype, argtypes in (
        (kernel32.GetCurrentProcess, handle, []),
        (kernel32.GetPriorityClass, dword, [handle]),
        (kernel32.SetPriorityClass, wintypes.BOOL, [handle, dword]),
        (kernel32.GetProcessInformation, wintypes.BOOL, [handle, ctypes.c_int, pointer, dword]),
        (kernel32.SetProcessInformation, wintypes.BOOL, [handle, ctypes.c_int, pointer, dword]),
        (ntdll.NtQueryInformationProcess, wintypes.LONG, [handle, ctypes.c_int, pointer, wintypes.ULONG, pointer]),
        (ntdll.NtSetInformationProcess, wintypes.LONG, [handle, ctypes.c_int, pointer, wintypes.ULONG]),
    ):
        fn.restype, fn.argtypes = restype, argtypes
    return kernel32, ntdll


def restore_normal_priority() -> None:
    """Raise this process to normal CPU, memory and I/O priority where it is below (a scheduled task at the
    default priority 7 starts us that way); the bot and status page started afterwards inherit it. Never
    lowers anything. Best effort: never raises."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32, ntdll = _win_dlls()
        me = kernel32.GetCurrentProcess()
    except Exception as e:  # noqa: BLE001
        print(f"[supervisor] warning: could not check process priority: {e}", file=sys.stderr)
        return

    def cpu() -> None:
        current = kernel32.GetPriorityClass(me)
        if not current:
            raise OSError("GetPriorityClass failed")
        if current in (IDLE_PRIORITY_CLASS, BELOW_NORMAL_PRIORITY_CLASS):
            if not kernel32.SetPriorityClass(me, NORMAL_PRIORITY_CLASS):
                raise OSError("SetPriorityClass failed")
            print("[supervisor] raised CPU priority to normal")

    def memory() -> None:
        value = wintypes.ULONG()
        args = (me, MEMORY_PRIORITY_CLASS_INFO, ctypes.byref(value), ctypes.sizeof(value))
        if not kernel32.GetProcessInformation(*args):
            raise OSError("GetProcessInformation failed")
        if value.value < NORMAL_MEMORY_PRIORITY:
            value.value = NORMAL_MEMORY_PRIORITY
            if not kernel32.SetProcessInformation(*args):
                raise OSError("SetProcessInformation failed")
            print("[supervisor] raised memory priority to normal")

    def io() -> None:
        value = wintypes.ULONG()
        args = (me, IO_PRIORITY_CLASS_INFO, ctypes.byref(value), ctypes.sizeof(value))
        status = ntdll.NtQueryInformationProcess(*args, None)
        if status:
            raise OSError(f"NtQueryInformationProcess status {status & 0xFFFFFFFF:#x}")
        if value.value < NORMAL_IO_PRIORITY:
            value.value = NORMAL_IO_PRIORITY
            status = ntdll.NtSetInformationProcess(*args)
            if status:
                raise OSError(f"NtSetInformationProcess status {status & 0xFFFFFFFF:#x}")
            print("[supervisor] raised I/O priority to normal")

    for name, step in (("CPU", cpu), ("memory", memory), ("I/O", io)):
        try:
            step()
        except Exception as e:  # noqa: BLE001
            print(f"[supervisor] warning: could not raise {name} priority: {e}", file=sys.stderr)


def _when(iso: str | None) -> str:
    """'15:04' for a time today, '12-07 15:04' for another day, '?' when unknown."""
    try:
        t = datetime.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return "?"
    return t.strftime("%H:%M") if t.date() == datetime.date.today() else t.strftime("%m-%d %H:%M")


def status_line() -> str:
    """What the bot is keeping alive, in words a reader who has never seen the code can follow."""
    try:
        s = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "state unreadable"
    bits = []
    for k, v in sorted((s.get("queue_end") or {}).items()):
        bits.append(f"building queue {int(k) + 1} finishes {_when(v)}")
    for name, v in (s.get("training_end") or {}).items():
        bits.append(f"{name} training finishes {_when(v)}")
    if s.get("research_end"):
        bits.append(f"tech research finishes {_when(s['research_end'])}")
    elif s.get("research_idle"):
        bits.append("no tech research running")
    bits.append(f"alliance auto-join expires {_when(s.get('auto_join_expiry'))}")
    results = ", ".join(f"{n} {r.get('last_result')}" for n, r in (s.get("tasks") or {}).items())
    if results:
        bits.append("last task results: " + results)
    return "; ".join(bits)


RESTART_STEPS = ("To resume: on the Windows PC, in the kingshot project folder, delete the file STOP if it "
                 "exists, then run .venv/Scripts/python.exe supervisor.py (it starts the bot live).")


def describe_exit(returncode: int, stop_present: bool, last_log_line: str, status: str) -> str:
    """The message sent when the bot exits. The reader (an assistant that has not seen this code)
    needs to know: was it deliberate, what is the bot, what is at stake, and how to resume."""
    what = ("The bot is the automation that plays Kingshot on the Windows PC; supervisor.py runs it "
            "and has also stopped, so nothing restarts it by itself.")
    if stop_present:
        return (f"Planned stop, not a fault: the STOP file was present, so the bot was stopped on purpose. "
                f"{what} {RESTART_STEPS} While it is down these lapse: {status}")
    return (f"Unexpected stop: the bot exited with code {returncode}. Last log line: {last_log_line}. "
            f"{what} {RESTART_STEPS} While it is down these lapse: {status}")


def diagnose(reason: str) -> None:
    claude = shutil.which("claude")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ROOT / "logs" / f"diagnosis-{stamp}.txt"
    if not claude:
        out.write_text(f"trigger: {reason}\n(claude CLI not found)\n\n{tail()}", encoding="utf-8")
        print(f"[supervisor] {reason}; claude not found, log tail saved to {out}")
        return
    prompt = PROMPT.format(root=ROOT, reason=reason, tail=tail())
    try:
        res = subprocess.run(
            [claude, "-p", prompt, "--allowedTools", "Read", "Grep", "Glob", "--max-turns", "8"],
            cwd=ROOT, capture_output=True, text=True, timeout=300, creationflags=NO_WINDOW,
        )
        text = res.stdout.strip() or res.stderr.strip()
    except Exception as e:  # noqa: BLE001
        text = f"claude -p failed: {e}"
    out.write_text(f"trigger: {reason}\n\n{text}\n", encoding="utf-8")
    print(f"[supervisor] diagnosis saved: {out}")


STATUS_PORT = 8765
STATUS_RESTART_COOLDOWN = datetime.timedelta(minutes=1)


def kill_orphan_status_pages() -> int:
    """Stop any status_server.py that this supervisor does not own (left over from a previous
    supervisor, or started by hand): nothing may run unmanaged, and an old copy would keep serving
    old code. Returns how many were stopped. Never fatal."""
    try:
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'status_server[.]py' } "
              "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                             text=True, timeout=30, creationflags=NO_WINDOW).stdout.split()
        if out:
            print(f"[supervisor] stopped {len(out)} unmanaged status page process(es): {' '.join(out)}")
        return len(out)
    except Exception as e:  # noqa: BLE001
        print(f"[supervisor] could not look for unmanaged status pages: {e}", file=sys.stderr)
        return 0


def start_status_page():
    """Own the read-only status page: stop any unmanaged copy, then start our own child. Never fatal:
    it is a convenience and must not be able to stop the supervisor or the bot."""
    try:
        kill_orphan_status_pages()
        p = subprocess.Popen([sys.executable, str(ROOT / "status_server.py"), "--port",
                              str(STATUS_PORT)], cwd=ROOT, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        print(f"[supervisor] status page started (pid {p.pid}) on port {STATUS_PORT}")
        return p
    except Exception as e:  # noqa: BLE001
        print(f"[supervisor] status page not started: {e}", file=sys.stderr)
        return None


def stop_status_page(p) -> None:
    try:
        if p is not None and p.poll() is None:
            p.terminate()
    except Exception:  # noqa: BLE001
        pass


STOP_WAIT_SECONDS = 90


def stop_bot(proc) -> None:
    """Ask the bot to finish its step and exit (STOP file), then clear the file. Last resort: terminate."""
    control.write_own_stop(ROOT)
    try:
        deadline = time.time() + STOP_WAIT_SECONDS
        while proc.poll() is None and time.time() < deadline:
            time.sleep(1)
        if proc.poll() is None:
            print("[supervisor] bot did not stop in time; terminating it")
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
    finally:
        control.clear_own_stop(ROOT)
        log_event(f"bot stopped on request (exit code {proc.poll()})")


ORPHAN_STOP_SECONDS = 15  # a sleeping bot looks for STOP every 5 s


def stop_orphan_bot() -> None:
    """Called when starting paused: a bot whose supervisor died may still be playing, and Stop must reach
    it. STOP file only: it is not our child, so nothing is terminated."""
    lock = InstanceLock(lock_file(ROOT, "ksbot.lock"), "supervisor stop", legacy=ROOT / "ksbot.lock")  # held by a bot while it acts on the game
    control.write_own_stop(ROOT)
    try:
        time.sleep(ORPHAN_STOP_SECONDS)
        deadline = time.time() + STOP_WAIT_SECONDS
        while not lock.try_acquire() and time.time() < deadline:
            time.sleep(1)
        if not lock.held:
            print("[supervisor] a leftover bot is still running after Stop", file=sys.stderr)
            notify("Stop was requested but a leftover bot process is still acting on the game. "
                   "Create the STOP file in the kingshot folder and check the PC.")
    finally:
        lock.release()
        control.clear_own_stop(ROOT)


def _now() -> float:
    return time.time()  # one place to fake in tests


def start_bot(py: str, why: str):
    """Start the bot live and end any pause (Start, and a playing pause's resume, both come here)."""
    control.set_paused(ROOT, False)
    proc = subprocess.Popen([py, "-m", "ksbot", "--live"], cwd=ROOT, creationflags=NO_WINDOW)
    print(f"[supervisor] bot started (pid {proc.pid})")
    log_event(f"bot started pid {proc.pid} ({why})")
    return proc


def _clock(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch).strftime("%H:%M")


def beat() -> None:
    try:
        (ROOT / control.HEARTBEAT_FILE).write_text(datetime.datetime.now().isoformat(), encoding="ascii")
    except OSError as e:
        print(f"[supervisor] could not write the heartbeat: {e}", file=sys.stderr)


def wait_or_control(seconds: int) -> None:
    """Sleep, but wake early (within 2 s) when the status page has asked for something."""
    end = time.time() + seconds
    while time.time() < end and control.pending(ROOT) is None:
        time.sleep(2)


def relaunch_supervisor() -> None:
    """Start a fresh supervisor (new code) detached from this one. Call after releasing the lock."""
    subprocess.Popen([sys.executable, str(ROOT / "supervisor.py")], cwd=ROOT, creationflags=HIDDEN_LAUNCH,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> int:
    try:
        return _main()
    except BaseException as e:  # noqa: BLE001 - leave a trace of any way out, then let it propagate
        log_event(f"ending: uncaught {type(e).__name__}: {str(e)[:200]}")
        raise


def _main() -> int:
    lock = InstanceLock(SUPERVISOR_LOCK, "supervisor", legacy=ROOT / "ksbot.supervisor.lock")
    if not lock.try_acquire():  # held until this process exits; the OS frees it if we die
        holder = lock.holder()
        print(f"[supervisor] another supervisor is already running "
              f"({holder.describe() if holder else 'holder unknown'}); not starting a second one "
              "and not launching a bot", file=sys.stderr)
        log_event(f"refused: another supervisor is already running ({holder.describe() if holder else 'holder unknown'})")
        return EXIT_ALREADY_RUNNING
    (ROOT / "logs").mkdir(exist_ok=True)
    log_event(f"start pid {os.getpid()} parent pid {os.getppid()}")
    log_event("start ancestors: " + ancestry(os.getppid()))
    beat()
    py = sys.executable
    keep_awake()
    restore_normal_priority()  # before any child is started, so they inherit it
    if control.pending(ROOT) == "stop":  # pressed while no supervisor was there to act on it
        control.set_paused(ROOT, True)
    control.clear(ROOT)  # any other request left from before this start is stale
    if control.resume_due(ROOT, _now()):  # a playing pause that ended (or cannot be trusted) while we were away
        log_event("playing pause over at supervisor start: the bot starts normally")
        control.set_paused(ROOT, False)
    paused = control.is_paused(ROOT)
    proc = None
    if not paused:
        proc = subprocess.Popen([py, "-m", "ksbot", "--live"], cwd=ROOT, creationflags=NO_WINDOW)
        print(f"[supervisor] bot started (pid {proc.pid}); STOP file or Ctrl+C to end")
        log_event(f"bot started pid {proc.pid}")
    status_proc = start_status_page()
    last_status_try = datetime.datetime.now()
    if paused:
        print("[supervisor] PAUSED: not starting the bot until Start is pressed on the status page")
        stop_orphan_bot()
        until = control.playing_until(ROOT, _now())
        if until is not None:
            notify(f"supervisor started; the bot stays stopped while you play and starts again at {_clock(until)}. "
                   + status_line())
        else:
            notify("supervisor started; the bot stays stopped because Stop was pressed on the status page. "
                   "Press Start there to run it. " + status_line())
    else:
        notify("started live under the supervisor. " + status_line())
    last_beat = datetime.datetime.now()
    last_diag = datetime.datetime.min
    log_pos = LOG.stat().st_size if LOG.exists() else 0
    resume_held = False
    try:
        while True:
            beat()
            wait_or_control(20)
            action, minutes = control.pending_request(ROOT)
            if action:
                control.clear(ROOT)
                print(f"[supervisor] status page asked for: {action}")
                if action == "resume" and not (proc is None and control.is_play_pause(ROOT)):
                    log_event("resume ignored: not in a playing pause (a plain Stop needs Start)")
                    continue
                if action in ("start", "resume"):
                    if proc is None:
                        proc = start_bot(py, "Start pressed" if action == "start" else "resume pressed")
                        log_pos = LOG.stat().st_size if LOG.exists() else 0
                        if action == "resume":
                            notify("resumed: the playing pause was ended from the status page. " + status_line())
                    continue
                if action == "play":
                    if proc is None and not control.is_play_pause(ROOT):
                        log_event("play ignored: the bot is stopped with Stop (needs Start first)")
                        continue
                    resume_at = control.set_play_pause(ROOT, _now(), minutes)  # first, like Stop: dying mid-stop keeps it
                    log_event(f"playing pause until {_clock(resume_at)} ({minutes} min)")
                    if proc is not None:
                        stop_bot(proc)
                        proc = None
                    notify(f"paused while you play: the bot is stopped and starts again at {_clock(resume_at)} "
                           f"(in {minutes} min). The supervisor and page are still running.")
                    continue
                if action == "stop":
                    control.set_paused(ROOT, True)  # first: dying mid-stop must not undo the User's Stop
                if proc is not None:
                    stop_bot(proc)
                    proc = None
                if action == "stop":
                    notify("stopped from the status page; the supervisor and page are still running. " + status_line())
                    continue
                # restart: everything, so merged code is picked up (supervisor, bot, status page)
                control.set_paused(ROOT, False)  # Restart runs the whole stack, bot included
                stop_status_page(status_proc)
                lock.release()
                code = end("restart requested; a fresh supervisor is being launched", 0)  # before it starts
                relaunch_supervisor()
                return code
            if proc is None and control.resume_due(ROOT, _now()):  # a playing pause has run out
                if (ROOT / "STOP").exists() and not control.is_own_stop(ROOT):
                    if not resume_held:  # the User's kill switch wins; say so once, not every turn
                        resume_held = True
                        log_event("playing pause is over but the resume is held: a STOP file exists")
                else:
                    resume_held = False
                    proc = start_bot(py, "playing pause over")
                    log_pos = LOG.stat().st_size if LOG.exists() else 0
                    notify("resumed: your playing pause is over, the bot is running again. " + status_line())
                    continue
            if proc is None:  # stopped on request: keep the page up, nothing else to do
                if (status_proc is None or status_proc.poll() is not None) and \
                        datetime.datetime.now() - last_status_try >= STATUS_RESTART_COOLDOWN:
                    last_status_try = datetime.datetime.now()
                    status_proc = start_status_page()
                continue
            if (status_proc is None or status_proc.poll() is not None) and                     datetime.datetime.now() - last_status_try >= STATUS_RESTART_COOLDOWN:
                last_status_try = datetime.datetime.now()
                status_proc = start_status_page()  # the page died (or never started): bring it back
            if datetime.datetime.now() - last_beat >= HEARTBEAT and proc.poll() is None:
                last_beat = datetime.datetime.now()
                notify("still running. " + status_line())
            reason = None
            if proc.poll() is not None:
                reason = f"bot exited with code {proc.returncode}"
            if reason is None:
                if LOG.exists() and LOG.stat().st_size > log_pos:
                    with open(LOG, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(log_pos)
                        new = f.read()
                        log_pos = f.tell()
                    bad = [l for l in new.splitlines() if BAD_LINE.search(l)]
                    if bad:
                        reason = f"log: {bad[0][:200]}"
                reason = reason or state_trigger()
            if reason and datetime.datetime.now() - last_diag >= COOLDOWN:
                last_diag = datetime.datetime.now()
                print(f"[supervisor] trigger: {reason}")
                diagnose(reason)
            if proc.poll() is not None:
                print("[supervisor] bot has exited; supervisor ending (no auto-restart)")
                log_event(f"bot exited with code {proc.returncode}")
                last_line = (tail(1) or "").strip()[:200]
                stop_present = (ROOT / "STOP").exists() or "STOP file present" in tail(5)
                notify(describe_exit(proc.returncode, stop_present, last_line, status_line()))
                stop_status_page(status_proc)
                return end("the bot exited; no auto-restart", proc.returncode or 0)
    except KeyboardInterrupt:
        if proc is not None:
            proc.terminate()
        stop_status_page(status_proc)
        notify("supervisor interrupted by Ctrl+C; bot stopped.")
        return end("interrupted by Ctrl+C", 130)


if __name__ == "__main__":
    sys.exit(main())
