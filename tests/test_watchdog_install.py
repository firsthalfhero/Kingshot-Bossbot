"""The watchdog's scheduled task must run at normal priority: the supervisor, bot and status page inherit it."""
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "install_watchdog.ps1"


def test_the_task_is_registered_at_normal_priority():
    text = SCRIPT.read_text(encoding="utf-8-sig")
    # join PowerShell's backtick line continuations so the whole call is one line
    lines = text.replace("`\n", " ").splitlines()
    calls = [l for l in lines if "New-ScheduledTaskSettingsSet" in l and not l.lstrip().startswith("#")]
    assert len(calls) == 1 and " -Priority 4 " in calls[0] + " "
