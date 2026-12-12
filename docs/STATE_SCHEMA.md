# state.json schema version and facts with provenance

TASKS.md section 4 ("State `schema_version` and facts with provenance"). Ships invisible: no task reads
or writes facts yet, and no existing state key changes meaning.

## Why
- `state.json` has grown by adding keys. Old files load because every key has a default, but nothing says
  which version wrote a file, so a future change that must rewrite data has nowhere to hook in.
- A number the bot read (a level, a stock, a countdown) is stored with no record of where, when or how
  sure. Decisions that depend on it (double-read numbers, daily checklist, advisor) need that.

## schema_version
- `ksbot/state_schema.py`: `SCHEMA_VERSION = 1`, `MIGRATIONS` (`{n: fn}` upgrades version n to n+1), `migrate()`.
- Files without the key are version 0. Version 0 to 1 only adds keys, so it needs no rewrite; the next
  save writes `"schema_version": 1`.
- To change the format later: raise `SCHEMA_VERSION`, add `MIGRATIONS[old] = fn`, add a test.
- A file with a NEWER version than the bot knows is never treated as corrupt: it loads best-effort, a
  warning is logged, unknown top-level keys are kept in `State.extra` and written back on save, and the
  higher version number is kept. Nothing is renamed to `.bad`, the bot does not crash.
- Corrupt JSON still goes to `state.json.bad` as before.

## Facts
`ksbot/facts.py`, held in `State.facts: dict[str, Fact]`, written as the top-level key `facts`:

    "facts": { "<name>": {"value": <any JSON>, "source": "<screen or parser>",
                          "read_at": "<ISO time with offset>", "confidence": 0.0-1.0} }

- `State.record_fact(name, value, source, now, confidence=1.0)`, `State.fact(name)`,
  `State.fresh_fact(name, now, max_age)` (None when missing or older than `max_age`).
- `Fact.age(now)` and `Fact.is_stale(now, max_age)` (stale means strictly older than `max_age`).
- Names are free-form dotted strings chosen by the caller (for example `tech.points`).
- Loading is tolerant: an entry that is not an object, lacks `value` or a parseable `read_at`, or has a
  non-numeric confidence is dropped with a warning; the rest of the state loads. A naive timestamp is
  assumed local time (as elsewhere in state.py); confidence is clamped to 0..1.

## Merge notes
Additive only: new modules plus thin hooks in `state.py` (three dataclass fields, three helper methods,
`to_dict` / `from_dict` lines). Unknown-key preservation means another branch's new state fields survive
a round trip through a bot that does not know them yet.
