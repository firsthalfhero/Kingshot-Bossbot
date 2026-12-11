"""Machine-specific settings, read from the untracked `local.yml` at the repo root.

Nothing private lives in the repository: the notification host and command, the status page address and
local paths are kept in `local.yml` (see `local.example.yml`). A missing file or a missing key is not an
error; the feature that needs the value is simply off.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

LOCAL_FILE = Path(__file__).resolve().parent.parent / "local.yml"


def load_local(path: Path | None = None) -> dict[str, Any]:
    """The parsed local.yml, or {} when it is missing, unreadable or not a mapping."""
    path = LOCAL_FILE if path is None else path
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing file, bad YAML, no PyYAML: all mean "no local settings"
        return {}
    return data if isinstance(data, dict) else {}


def recovery_window_title(path: Path | None = None) -> str | None:
    """The BlueStacks window title from `recovery.window_title`, or None when it is not set (recovery then refuses)."""
    section = load_local(path).get("recovery")
    title = section.get("window_title") if isinstance(section, dict) else None
    return title.strip() if isinstance(title, str) and title.strip() else None


def lock_dir_override(path: Path | None = None) -> Path | None:
    """The base folder for the lock files from `locks.dir`, or None for the default (%LOCALAPPDATA%)."""
    section = load_local(path).get("locks")
    folder = section.get("dir") if isinstance(section, dict) else None
    return Path(folder.strip()) if isinstance(folder, str) and folder.strip() else None


def notify_settings(path: Path | None = None) -> tuple[str, str] | None:
    """(ssh_host, command_template) when both are set under `notify:`, else None (notifications off).
    The command template contains `{msg}`, where the report text goes."""
    section = load_local(path).get("notify")
    if not isinstance(section, dict):
        return None
    host, command = section.get("ssh_host"), section.get("command")
    if not (isinstance(host, str) and host.strip() and isinstance(command, str) and "{msg}" in command):
        return None
    return host.strip(), command
