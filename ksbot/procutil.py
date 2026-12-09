"""Process creation flags so that nothing the bot stack starts opens a terminal window.

Every subprocess call in the production code passes one of these (tests/test_no_console_window.py).
Both are 0 outside Windows. Standard library only: supervisor.py and watchdog.py import it.
"""
import subprocess
import sys


def _has_console() -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    return ctypes.windll.kernel32.GetConsoleCP() != 0


# For a supervisor that must outlive whoever starts it: a hidden console of its own, never the parent's.
HIDDEN_LAUNCH = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# For every other child. With no console of our own (pythonw) Windows would give a console program a
# visible one, so ask for a hidden one. With a console, share it: a supervisor run by hand in a
# terminal must still show the bot's output there and pass Ctrl+C on to it.
NO_WINDOW = 0 if _has_console() else HIDDEN_LAUNCH
