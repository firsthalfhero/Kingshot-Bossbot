"""Facts with provenance: a value the bot read, plus where, when and how sure.

Stored in `State.facts` (state.json key "facts"). Nothing in the bot reads or writes facts yet; this
is the model that later work (double-read numbers, the daily checklist, the advisor) builds on.
See docs/STATE_SCHEMA.md.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

log = logging.getLogger("ksbot.facts")


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    d = datetime.fromisoformat(value)
    return d if d.tzinfo else d.astimezone()  # naive -> assume local, as state.py does


@dataclass
class Fact:
    value: object  # any JSON value
    source: str  # screen / parser name that produced it, e.g. "construction_sheet"
    read_at: datetime
    confidence: float = 1.0  # 0.0 .. 1.0; 1.0 = trusted (for example two reads agreed)

    def age(self, now: datetime) -> timedelta:
        return now - self.read_at

    def is_stale(self, now: datetime, max_age: timedelta) -> bool:
        return self.age(now) > max_age

    def to_dict(self) -> dict:
        return {"value": self.value, "source": self.source, "read_at": self.read_at.isoformat(),
                "confidence": self.confidence}

    @classmethod
    def from_dict(cls, d: object) -> "Fact | None":
        """None when the entry is unusable (not a dict, no value key, bad timestamp or confidence)."""
        if not isinstance(d, dict) or "value" not in d:
            return None
        try:
            read_at = _parse_dt(d.get("read_at"))
            if read_at is None:
                return None
            conf = min(1.0, max(0.0, float(d.get("confidence", 1.0))))
        except (ValueError, TypeError):
            return None
        return cls(d["value"], str(d.get("source") or ""), read_at, conf)


def facts_to_dict(facts: dict[str, Fact]) -> dict:
    return {k: f.to_dict() for k, f in facts.items()}


def facts_from_dict(raw: object) -> dict[str, Fact]:
    """Load facts, dropping (and logging) entries that are corrupt rather than failing the whole load."""
    out: dict[str, Fact] = {}
    if not isinstance(raw, dict):
        if raw is not None:
            log.warning("state facts is not an object (%s); ignoring it", type(raw).__name__)
        return out
    for key, entry in raw.items():
        fact = Fact.from_dict(entry)
        if fact is None:
            log.warning("dropping unreadable fact %r", key)
        else:
            out[str(key)] = fact
    return out
