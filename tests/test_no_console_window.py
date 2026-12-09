"""Nothing the bot stack starts may open a terminal window: under pythonw.exe (the watchdog's task) every
console program spawned without a creation flag gets a visible one."""
import ast
import subprocess
import sys
from pathlib import Path

import pytest

from ksbot import procutil

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = sorted([*ROOT.glob("*.py"), *(ROOT / "ksbot").rglob("*.py"), *(ROOT / "tools").rglob("*.py")])
FLAGS = {"NO_WINDOW", "HIDDEN_LAUNCH"}
SPAWNS = {"subprocess": {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"},
          "asyncio": {"create_subprocess_exec", "create_subprocess_shell"}}


def unflagged(source: str) -> list[int]:
    """Line numbers of process creations that do not pass one of the shared flags."""
    bad = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module in SPAWNS:
            if any(a.name in SPAWNS[node.module] for a in node.names):
                bad.append(node.lineno)  # a bare run(...) would slip past the check below
        elif isinstance(node, ast.Import):
            if any(a.name in SPAWNS and a.asname for a in node.names):
                bad.append(node.lineno)
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)):
            continue
        module, name = node.func.value.id, node.func.attr
        if module == "os" and (name in ("system", "popen", "startfile") or name.startswith("spawn")):
            bad.append(node.lineno)  # these cannot take creation flags at all
        elif name in SPAWNS.get(module, ()):
            names = {getattr(n, "id", getattr(n, "attr", None))
                     for k in node.keywords if k.arg == "creationflags" for n in ast.walk(k.value)}
            if not names & FLAGS:
                bad.append(node.lineno)
    return bad


def test_every_process_creation_passes_a_no_window_flag():
    scanned = {p.relative_to(ROOT).as_posix() for p in PRODUCTION}
    assert {"supervisor.py", "watchdog.py", "status_server.py", "kingshot.py", "ksbot/device.py",
            "ksbot/status/server.py", "ksbot/status/collect.py"} <= scanned
    found = [f"{p.relative_to(ROOT).as_posix()}:{line}"
             for p in PRODUCTION for line in unflagged(p.read_text(encoding="utf-8-sig"))]
    assert not found, f"process started without NO_WINDOW / HIDDEN_LAUNCH (ksbot/procutil.py): {found}"


@pytest.mark.parametrize("source", [
    "import subprocess\nsubprocess.run(['adb'])",
    "import subprocess\nsubprocess.Popen(['adb'], creationflags=0x08000000)",
    "from subprocess import run",
    "import subprocess as sp",
    "import os\nos.system('adb')",
])
def test_the_check_catches_unflagged_spawns(source):
    assert unflagged(source)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows creation flags")
@pytest.mark.parametrize("launcher_flags, expected", [
    (subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0, "0"),  # has a console: share it
    (0x00000008 if sys.platform == "win32" else 0, str(0x08000000)),  # DETACHED_PROCESS: no console
])
def test_no_window_depends_on_having_a_console(launcher_flags, expected):
    # the base interpreter: the venv python.exe is a launcher that would open a console of its own
    exe = getattr(sys, "_base_executable", sys.executable)
    out = subprocess.run([exe, "-c", "from ksbot import procutil; print(procutil.NO_WINDOW)"], cwd=ROOT,
                         capture_output=True, text=True, timeout=30, creationflags=launcher_flags)
    assert out.stdout.strip() == expected, out.stderr
    assert procutil.HIDDEN_LAUNCH == subprocess.CREATE_NO_WINDOW
