"""The bot's heartbeat file: written throttled, read back, never raises."""
import json
from datetime import datetime, timedelta

from ksbot import heartbeat

NOW = datetime(2026, 12, 7, 17, 20, 0).astimezone()


def test_write_then_read_round_trip(tmp_path):
    assert heartbeat.write(tmp_path, "sleeping until 17:30:32", now=NOW)
    beat = heartbeat.read(tmp_path)
    assert beat.phase == "sleeping until 17:30:32" and beat.pid is not None
    assert beat.at == NOW.replace(microsecond=0) and beat.age(NOW + timedelta(minutes=3)) == timedelta(minutes=3)


def test_the_file_is_outside_the_project_folder(tmp_path):
    assert tmp_path not in heartbeat.path(tmp_path).parents  # the local lock folder, not the synced project


def test_no_file_or_a_broken_file_reads_as_unknown(tmp_path):
    assert heartbeat.read(tmp_path) is None and heartbeat.stale(tmp_path, NOW) is None
    for junk in ("", "{", "null", '{"at": "yesterday"}', '{"pid": 1}'):
        heartbeat.path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        heartbeat.path(tmp_path).write_text(junk, encoding="utf-8")
        assert heartbeat.read(tmp_path) is None


def test_stale_only_after_the_threshold(tmp_path):
    heartbeat.write(tmp_path, "cycle", now=NOW)
    assert heartbeat.stale(tmp_path, NOW + heartbeat.BOT_HEARTBEAT_STALE - timedelta(seconds=5)) is None
    assert heartbeat.stale(tmp_path, NOW + heartbeat.BOT_HEARTBEAT_STALE).phase == "cycle"


def test_a_clock_set_back_is_not_a_negative_age(tmp_path):
    heartbeat.write(tmp_path, "cycle", now=NOW)
    assert heartbeat.read(tmp_path).age(NOW - timedelta(hours=1)) == timedelta(0)


def test_write_never_raises(tmp_path, monkeypatch):
    blocker = heartbeat.path(tmp_path)
    blocker.mkdir(parents=True)  # a folder where the file should be
    assert heartbeat.write(tmp_path, "x") is False
    monkeypatch.setattr(heartbeat, "path", lambda root: 1 / 0)
    assert heartbeat.write(tmp_path, "x") is False


def test_beater_writes_at_most_every_30_seconds_unless_forced(tmp_path):
    t = [100.0]
    b = heartbeat.Beater(tmp_path, clock=lambda: t[0])
    b.beat("one")
    t[0] += 10
    b.beat("two")  # throttled
    assert json.loads(heartbeat.path(tmp_path).read_text("utf-8"))["phase"] == "one"
    b.beat("three", force=True)
    assert heartbeat.read(tmp_path).phase == "three"
    t[0] += 10
    b.beat("four")  # 10 s after the forced one
    assert heartbeat.read(tmp_path).phase == "three"
    t[0] += heartbeat.BEAT_EVERY_SECONDS
    b.beat("five")
    assert heartbeat.read(tmp_path).phase == "five"
