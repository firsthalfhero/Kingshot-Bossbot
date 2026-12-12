"""state.json schema version and the migration chain. See docs/STATE_SCHEMA.md."""
from __future__ import annotations

import logging
from typing import Callable

log = logging.getLogger("ksbot.state")

SCHEMA_VERSION = 1

# MIGRATIONS[n] upgrades a version-n dict to version n+1 (in place or by returning a new dict).
# Add an entry here whenever SCHEMA_VERSION is raised.
MIGRATIONS: dict[int, Callable[[dict], dict]] = {}


def read_version(d: dict) -> int:
    """The file's schema_version; 0 for files written before versions existed (or a bad value)."""
    try:
        return max(0, int(d.get("schema_version", 0)))
    except (ValueError, TypeError):
        return 0


def migrate(d: dict) -> dict:
    """Bring a loaded dict up to SCHEMA_VERSION. A newer file is returned unchanged (best-effort load)."""
    version = read_version(d)
    if version > SCHEMA_VERSION:
        log.warning("state file has schema_version %d, newer than this bot's %d; loading best-effort "
                    "and keeping its unknown keys", version, SCHEMA_VERSION)
        return d
    while version < SCHEMA_VERSION:
        d = MIGRATIONS.get(version, lambda x: x)(d)  # version 0 -> 1 only adds keys: nothing to rewrite
        version += 1
    d["schema_version"] = SCHEMA_VERSION
    return d
