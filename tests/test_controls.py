"""Stop / Start / Restart from the status page: files, the POST endpoint, the supervisor's stop."""
import importlib.util
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from ksbot import control
from ksbot.config import config_from_dict
from ksbot.lock import InstanceLock, lock_file
from ksbot.state import State
from ksbot.status import collect as C
from ksbot.status import server as S
from ksbot.status.render import render

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("supervisor", ROOT / "supervisor.py")
sup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sup)
NOW = datetime(2026, 12, 7, 8, 0, tzinfo=timezone(timedelta(hours=10)))


def test_request_pending_clear_roundtrip(tmp_path):
    assert control.pending(tmp_path) is None
    control.request(tmp_path, "stop")
    assert control.pending(tmp_path) == "stop"
    control.clear(tmp_path)
    assert control.pending(tmp_path) is None
    with pytest.raises(ValueError):
        control.request(tmp_path, "format-c")
    (tmp_path / control.CONTROL_FILE).write_text("rm -rf")
    assert control.pending(tmp_path) is None  # junk is never an action


def test_paused_marker(tmp_path):
    assert not control.is_paused(tmp_path)
    control.set_paused(tmp_path, True)
    assert control.is_paused(tmp_path)
    control.set_paused(tmp_path, False)
    assert not control.is_paused(tmp_path)


@pytest.fixture
def web(tmp_path):
    config = config_from_dict({}, root=tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.make_handler(config))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", tmp_path
    srv.shutdown()
    srv.server_close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def post(url, **form):
    req = urllib.request.Request(url + "/control", urllib.parse.urlencode(form).encode(), method="POST")
    try:
        return urllib.request.build_opener(_NoRedirect).open(req, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


def test_post_writes_the_request_and_redirects_home(web):
    url, root = web
    assert post(url, action="restart") == 303
    assert control.pending(root) == "restart"


def test_post_rejects_unknown_actions_and_other_paths(web):
    url, root = web
    assert post(url, action="delete-everything") == 400
    assert control.pending(root) is None
    req = urllib.request.Request(url + "/elsewhere", b"action=stop", method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 404 and control.pending(root) is None


def test_stopped_bot_is_not_a_red_fault_and_says_start(tmp_path):
    control.set_paused(tmp_path, True)
    procs = [{"pid": 1, "ppid": 0, "role": "supervisor", "started": NOW, "cmd": ""}]
    rep = C.process_report(procs, tmp_path, NOW)
    assert rep["paused"] and "the bot process is not running" not in rep["problems"]
    cfg = config_from_dict({}, root=tmp_path)
    h = C.health_report(cfg, State(), rep, {"events": [], "last": NOW, "mode": "LIVE"}, NOW)
    assert any("press Start" in f["text"] for f in h["flags"])
    assert not any(f["sev"] == "red" for f in h["flags"])


def test_stop_from_the_page_does_not_raise_the_stop_file_alarm(tmp_path):
    (tmp_path / "STOP").write_text("stopped from the status page")
    assert C._stop_is_from_page(tmp_path)
    (tmp_path / "STOP").write_text("")
    assert not C._stop_is_from_page(tmp_path)


def _page(paused=False, pending=None):
    d = {"now": NOW, "processes": {"roles": {"supervisor": [], "bot": [], "status page": []}, "problems": [],
                                   "paused": paused, "pending": pending, "bot_started": None}}
    import ksbot.status.render as R
    return R._controls(d)


def test_controls_show_stop_when_running_and_start_when_stopped():
    running = _page()
    assert 'value="stop"' in running and 'value="start"' not in running and 'value="restart"' in running
    stopped = _page(paused=True)
    assert 'value="start"' in stopped and 'value="stop"' not in stopped and 'value="restart"' in stopped
    import ksbot.status.render as R
    d = {"processes": {"paused": False, "pending": "restart", "roles": {}, "problems": []}}
    assert "restart requested" in R._ctl_state(d)
    assert "bot stopped by you" in R._ctl_state({"processes": {"paused": True, "pending": None}})


class FakeProc:
    def __init__(self, exits_after_stop):
        self.exits_after_stop, self.terminated, self._rc = exits_after_stop, False, None

    def poll(self):
        if self.exits_after_stop and (sup.ROOT / "STOP").exists():
            self._rc = 0
        return self._rc

    def terminate(self):
        self.terminated, self._rc = True, 1

    def wait(self, timeout=None):
        return self._rc

    def kill(self):
        self._rc = 1


def test_stop_bot_uses_the_stop_file_then_removes_it(tmp_path, monkeypatch):
    monkeypatch.setattr(sup, "ROOT", tmp_path)
    p = FakeProc(exits_after_stop=True)
    sup.stop_bot(p)
    assert not p.terminated and not (tmp_path / "STOP").exists()


def test_stop_bot_terminates_a_bot_that_ignores_the_stop_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sup, "ROOT", tmp_path)
    monkeypatch.setattr(sup, "STOP_WAIT_SECONDS", 0)
    p = FakeProc(exits_after_stop=False)
    sup.stop_bot(p)
    assert p.terminated and not (tmp_path / "STOP").exists()


@pytest.mark.parametrize("exits", [True, False])
def test_stop_bot_never_removes_a_stop_file_that_was_already_there(tmp_path, monkeypatch, exits):
    monkeypatch.setattr(sup, "ROOT", tmp_path)
    monkeypatch.setattr(sup, "STOP_WAIT_SECONDS", 0)
    (tmp_path / "STOP").write_text("")
    sup.stop_bot(FakeProc(exits_after_stop=exits))
    assert (tmp_path / "STOP").read_text() == ""


def test_stop_bot_keeps_a_stop_file_replaced_while_it_waits(tmp_path, monkeypatch):
    monkeypatch.setattr(sup, "ROOT", tmp_path)

    class Replaced(FakeProc):
        def poll(self):
            (tmp_path / "STOP").write_text("")  # the User's, written over the supervisor's
            return 0

    sup.stop_bot(Replaced(exits_after_stop=True))
    assert (tmp_path / "STOP").exists()


def test_the_supervisors_stop_file_does_not_raise_the_alarm(tmp_path):
    control.write_own_stop(tmp_path)
    assert C._stop_is_from_page(tmp_path)


class Loop:
    """Runs sup.main() in tmp_path with fake processes. Each turn of the loop takes the next request."""

    def __init__(self, tmp_path, monkeypatch, requests):
        self.root, self.launched, self.sent, self.requests = tmp_path, [], [], list(requests)
        self.seen = []
        loop = self

        class Child:
            pid, returncode = 1, 0

            def __init__(self, cmd, **kw):
                self.kind = "bot" if "ksbot" in cmd else cmd[-1]
                loop.launched.append(self.kind)

            def poll(self):
                return 0 if (loop.root / "STOP").exists() else None

            def terminate(self):
                pass

        def turn(seconds):
            if not loop.requests:
                raise KeyboardInterrupt
            request = loop.requests.pop(0)
            loop.seen.append(control.is_paused(loop.root))
            if request:
                control.request(loop.root, request)

        monkeypatch.setattr(sup, "ROOT", tmp_path)
        monkeypatch.setattr(sup, "SUPERVISOR_LOCK", tmp_path / "ksbot.supervisor.lock")
        monkeypatch.setattr(sup, "LOG", tmp_path / "logs" / "ksbot.log")
        monkeypatch.setattr(sup, "STATE", tmp_path / "state.json")
        monkeypatch.setattr(sup, "ORPHAN_STOP_SECONDS", 0)
        monkeypatch.setattr(sup.subprocess, "Popen", Child)
        monkeypatch.setattr(sup, "start_status_page", lambda: None)
        monkeypatch.setattr(sup, "keep_awake", lambda: None)
        monkeypatch.setattr(sup, "restore_normal_priority", lambda: None)
        monkeypatch.setattr(sup, "notify", lambda msg: self.sent.append(msg) or True)
        monkeypatch.setattr(sup, "wait_or_control", turn)

    @property
    def bots(self):
        return self.launched.count("bot")


def test_a_supervisor_started_while_paused_does_not_start_the_bot(tmp_path, monkeypatch):
    control.set_paused(tmp_path, True)
    loop = Loop(tmp_path, monkeypatch, [None, None])
    assert sup.main() == 130
    assert loop.bots == 0 and control.is_paused(tmp_path) and not (tmp_path / "STOP").exists()
    assert "stays stopped" in loop.sent[0]
    assert (tmp_path / control.HEARTBEAT_FILE).exists()


def test_start_after_a_paused_start_runs_the_bot(tmp_path, monkeypatch):
    control.set_paused(tmp_path, True)
    loop = Loop(tmp_path, monkeypatch, ["start"])
    sup.main()
    assert loop.bots == 1 and not control.is_paused(tmp_path)


def test_a_stop_pressed_while_no_supervisor_was_running_is_honoured(tmp_path, monkeypatch):
    control.request(tmp_path, "stop")
    loop = Loop(tmp_path, monkeypatch, [None])
    sup.main()
    assert loop.bots == 0 and control.is_paused(tmp_path) and control.pending(tmp_path) is None


@pytest.mark.parametrize("stale", ["start", "restart"])
def test_other_leftover_requests_are_dropped(tmp_path, monkeypatch, stale):
    control.request(tmp_path, stale)
    loop = Loop(tmp_path, monkeypatch, [])
    sup.main()
    assert loop.bots == 1 and control.pending(tmp_path) is None


def test_stop_is_recorded_before_the_bot_is_asked_to_exit(tmp_path, monkeypatch):
    loop = Loop(tmp_path, monkeypatch, ["stop"])
    paused_during_stop = []
    monkeypatch.setattr(sup, "stop_bot", lambda p: paused_during_stop.append(control.is_paused(tmp_path)))
    sup.main()
    assert paused_during_stop == [True] and loop.bots == 1 and control.is_paused(tmp_path)


@pytest.mark.parametrize("requests", [["restart"], ["stop", "restart"]])
def test_restart_relaunches_and_ends_the_pause(tmp_path, monkeypatch, requests):
    loop = Loop(tmp_path, monkeypatch, requests)
    assert sup.main() == 0
    assert loop.launched[-1].endswith("supervisor.py")
    assert not control.is_paused(tmp_path) and not (tmp_path / "STOP").exists()


def test_a_paused_start_stops_a_leftover_bot_through_the_stop_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sup, "ROOT", tmp_path)
    monkeypatch.setattr(sup, "ORPHAN_STOP_SECONDS", 0)
    monkeypatch.setattr(sup, "notify", lambda msg: pytest.fail(msg))
    orphan = InstanceLock(lock_file(tmp_path, "ksbot.lock"), "live")
    assert orphan.try_acquire()
    seen = []

    def sleep(seconds):
        if control.is_own_stop(tmp_path):  # the orphan sees STOP and ends its cycle
            seen.append(True)
            orphan.release()

    monkeypatch.setattr(sup.time, "sleep", sleep)
    sup.stop_orphan_bot()
    assert seen and not (tmp_path / "STOP").exists()


def test_a_leftover_bot_that_will_not_stop_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(sup, "ROOT", tmp_path)
    monkeypatch.setattr(sup, "ORPHAN_STOP_SECONDS", 0)
    monkeypatch.setattr(sup, "STOP_WAIT_SECONDS", 0)
    sent = []
    monkeypatch.setattr(sup, "notify", lambda msg: sent.append(msg) or True)
    orphan = InstanceLock(lock_file(tmp_path, "ksbot.lock"), "live")
    assert orphan.try_acquire()
    sup.stop_orphan_bot()
    orphan.release()
    assert len(sent) == 1 and not (tmp_path / "STOP").exists()


# ------------------------------------------------------------------ "I'm playing" (timed pause)
T0 = 1_800_000_000.0  # a fake clock, epoch seconds


@pytest.mark.parametrize("value, minutes", [(0, 1), (-5, 1), (1, 1), (90, 90), ("90", 90), (240, 240), (241, 240),
                                            (99999, 240), ("abc", 60), ("", 60), (None, 60), ("1e3", 60)])
def test_minutes_are_clamped_and_garbage_gets_the_default(value, minutes):
    assert control.clamp_minutes(value) == minutes


@pytest.mark.parametrize("text, expected", [
    ("stop", ("stop", None)), ("START\n", ("start", None)), ("restart", ("restart", None)),
    ("resume", ("resume", None)), ("play", ("play", 60)), ("play 90", ("play", 90)),
    ("play 0", ("play", 1)), ("play 99999", ("play", 240)), ("play abc", ("play", 60)),
    ("stop now", (None, None)), ("rm -rf", (None, None)), ("", (None, None)), ("playing", (None, None))])
def test_parse_request(text, expected):
    assert control.parse_request(text) == expected


def test_request_writes_play_with_clamped_minutes(tmp_path):
    control.request(tmp_path, "play")
    assert control.pending_request(tmp_path) == ("play", 60)
    control.request(tmp_path, "play", 100000)
    assert control.pending_request(tmp_path) == ("play", control.MAX_PLAY_MINUTES)
    assert control.pending(tmp_path) == "play"
    control.request(tmp_path, "stop", 5)  # minutes only mean something for play
    assert control.pending_request(tmp_path) == ("stop", None)
    (tmp_path / control.CONTROL_FILE).write_bytes(b"play \xff\xfe")  # undecodable: still safe
    assert control.pending_request(tmp_path) == ("play", 60)


def test_playing_pause_expires_exactly_at_the_resume_time(tmp_path):
    resume = control.set_play_pause(tmp_path, T0, 30)
    assert resume == T0 + 1800 and control.is_paused(tmp_path) and control.is_play_pause(tmp_path)
    text = control.paused_text(tmp_path)
    assert not control.play_pause_expired(text, T0)
    assert not control.play_pause_expired(text, resume - 1)
    assert control.play_pause_expired(text, resume)
    assert control.play_pause_expired(text, resume + 1)
    assert control.playing_until(tmp_path, resume - 1) == resume
    assert control.playing_until(tmp_path, resume) is None
    assert control.resume_due(tmp_path, resume) and not control.resume_due(tmp_path, resume - 1)


def test_the_longest_pause_is_allowed_but_a_resume_time_further_out_is_treated_as_expired(tmp_path):
    resume = control.set_play_pause(tmp_path, T0, 10_000)  # clamped
    assert resume == T0 + control.MAX_PLAY_MINUTES * 60
    assert not control.resume_due(tmp_path, T0)
    assert control.resume_due(tmp_path, T0 - 3600)  # the clock went back: resume is now too far away
    assert control.playing_until(tmp_path, T0 - 3600) is None


@pytest.mark.parametrize("content", ["playing pause\n", "playing pause\nresume_at_epoch=\n",
                                     "playing pause\nresume_at_epoch=soon\n", "playing pause\nresume_at_epoch=-5\n"])
def test_an_unreadable_playing_pause_counts_as_expired(tmp_path, content):
    (tmp_path / control.PAUSED_FILE).write_text(content)
    assert control.resume_due(tmp_path, T0)


def test_a_plain_stop_never_expires(tmp_path):
    assert not control.resume_due(tmp_path, T0)  # no PAUSED at all
    control.set_paused(tmp_path, True)
    assert not control.is_play_pause(tmp_path)
    assert not control.resume_due(tmp_path, T0 * 10) and control.playing_until(tmp_path, T0) is None


def play_loop(tmp_path, monkeypatch, steps):
    """Like Loop, with a fake clock: each step is (request or None, seconds to advance before the turn)."""
    loop = Loop(tmp_path, monkeypatch, [])
    clock, steps, loop.snaps = [T0], list(steps), []

    def turn(seconds):
        if not steps:
            raise KeyboardInterrupt
        request, advance = steps.pop(0)
        clock[0] += advance
        loop.snaps.append((loop.bots, control.is_paused(tmp_path)))  # state the turn begins in (after startup)
        if request:
            control.request(tmp_path, *request.split())

    monkeypatch.setattr(sup, "wait_or_control", turn)
    monkeypatch.setattr(sup, "_now", lambda: clock[0])
    return loop


def test_play_stops_the_bot_and_it_starts_again_at_the_time(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("play 90", 0), (None, 89 * 60), (None, 60), (None, 5)])
    assert sup.main() == 130
    assert loop.snaps == [(1, False), (1, True), (1, True), (2, False)]  # still stopped a minute before, started at 90
    assert any("while you play" in m for m in loop.sent) and any("resumed" in m for m in loop.sent)
    assert not (tmp_path / "STOP").exists()


def test_play_with_no_minutes_is_an_hour(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("play", 0), (None, 59 * 60), (None, 60)])
    sup.main()
    assert loop.snaps[-2:] == [(1, True), (1, True)] and loop.bots == 2 and not control.is_paused(tmp_path)


@pytest.mark.parametrize("ending", ["resume", "start"])
def test_resume_and_start_end_a_playing_pause_early(tmp_path, monkeypatch, ending):
    loop = play_loop(tmp_path, monkeypatch, [("play 90", 0), (ending, 60), (None, 0)])
    sup.main()
    assert loop.bots == 2 and not control.is_paused(tmp_path)


def test_stop_during_a_playing_pause_makes_it_an_indefinite_stop(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("play 10", 0), ("stop", 60), (None, 3600), (None, 3600)])
    sup.main()
    assert loop.bots == 1 and control.is_paused(tmp_path) and not control.is_play_pause(tmp_path)


def test_resume_and_play_do_nothing_on_a_plain_stop(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("stop", 0), ("resume", 1), ("play 5", 1), (None, 7200), (None, 0)])
    sup.main()
    assert loop.bots == 1 and control.is_paused(tmp_path) and not control.is_play_pause(tmp_path)


def test_resume_while_the_bot_runs_does_nothing(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("resume", 0), (None, 0)])
    sup.main()
    assert loop.bots == 1 and not control.is_paused(tmp_path)


def test_play_again_during_a_playing_pause_moves_the_resume_time(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("play 10", 0), ("play 100", 60), (None, 20 * 60), (None, 0)])
    sup.main()
    assert loop.bots == 1 and control.playing_until(tmp_path, T0 + 21 * 60) == T0 + 60 + 6000


def test_restart_ends_a_playing_pause(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("play 90", 0), ("restart", 60)])
    assert sup.main() == 0
    assert not control.is_paused(tmp_path) and loop.launched[-1].endswith("supervisor.py")


def test_a_supervisor_starting_after_the_pause_ended_runs_the_bot(tmp_path, monkeypatch):
    control.set_play_pause(tmp_path, T0 - 11 * 60, 10)
    loop = play_loop(tmp_path, monkeypatch, [(None, 0)])
    sup.main()
    assert loop.bots == 1 and not control.is_paused(tmp_path) and "started live" in loop.sent[0]


def test_a_supervisor_starting_inside_the_pause_waits_and_resumes_by_itself(tmp_path, monkeypatch):
    control.set_play_pause(tmp_path, T0 - 5 * 60, 10)  # five minutes left
    loop = play_loop(tmp_path, monkeypatch, [(None, 0), (None, 4 * 60), (None, 2 * 60), (None, 0)])
    sup.main()
    assert loop.snaps == [(0, True), (0, True), (0, True), (1, False)]  # the bot starts in the 3rd turn
    assert "starts again at" in loop.sent[0] and not (tmp_path / "STOP").exists()


def test_a_garbage_playing_pause_at_supervisor_start_does_not_keep_the_bot_down(tmp_path, monkeypatch):
    (tmp_path / control.PAUSED_FILE).write_text("playing pause\nresume_at_epoch=9" + "9" * 20 + "\n")
    loop = play_loop(tmp_path, monkeypatch, [(None, 0)])
    sup.main()
    assert loop.bots == 1 and not control.is_paused(tmp_path)


def test_post_accepts_play_with_minutes_and_resume(web):
    url, root = web
    assert post(url, action="play", minutes="90") == 303
    assert control.pending_request(root) == ("play", 90)
    assert post(url, action="play", minutes="99999") == 303 and control.pending_request(root) == ("play", 240)
    assert post(url, action="play", minutes="abc") == 303 and control.pending_request(root) == ("play", 60)
    assert post(url, action="play") == 303 and control.pending_request(root) == ("play", 60)
    assert post(url, action="resume") == 303 and control.pending_request(root) == ("resume", None)


def test_post_still_rejects_other_actions_and_caps_the_body(web):
    url, root = web
    control.clear(root)
    assert post(url, action="pause", minutes="5") == 400 and post(url, action="play now") == 400
    assert control.pending(root) is None
    assert post(url, action="play", minutes="5", pad="x" * 5000) == 303  # only the first 200 bytes are read
    assert control.pending_request(root) == ("play", 5)


def _procs(**kw):
    return {"roles": {"supervisor": [], "bot": [], "status page": []}, "problems": [], "paused": False,
            "playing_until": None, "pending": None, "bot_started": None, **kw}


def test_page_offers_im_playing_next_to_stop_while_running():
    import ksbot.status.render as R
    html = R._controls({"now": NOW, "processes": _procs()})
    assert 'value="stop"' in html and 'value="play"' in html and 'name="minutes"' in html
    assert 'value="60"' in html and 'max="240"' in html and 'value="resume"' not in html


def test_page_shows_the_countdown_and_resume_now_during_a_playing_pause():
    import ksbot.status.render as R
    d = {"now": NOW, "processes": _procs(paused=True, playing_until=NOW.timestamp() + 30 * 60)}
    html = R._controls(d)
    assert 'value="resume"' in html and 'value="stop"' not in html and 'value="play"' not in html
    assert 'value="restart"' in html
    assert "Paused while you play: resumes at 08:30 (in 30 min)" in R._ctl_state(d)
    d["processes"]["playing_until"] = NOW.timestamp() + 20  # seconds left count as a minute
    assert "(in 1 min)" in R._ctl_state(d)


def test_a_playing_pause_is_not_a_fault_or_a_flag(tmp_path):
    control.set_play_pause(tmp_path, NOW.timestamp(), 60)
    procs = [{"pid": 1, "ppid": 0, "role": "supervisor", "started": NOW, "cmd": ""}]
    rep = C.process_report(procs, tmp_path, NOW)
    assert rep["paused"] and rep["playing_until"] == NOW.timestamp() + 3600 // 1
    assert "the bot process is not running" not in rep["problems"]
    h = C.health_report(config_from_dict({}, root=tmp_path), State(), rep,
                        {"events": [], "last": NOW, "mode": "LIVE"}, NOW)
    assert not h["flags"]


def test_an_expired_playing_pause_does_not_start_the_bot_under_the_users_stop_file(tmp_path, monkeypatch):
    loop = play_loop(tmp_path, monkeypatch, [("play 10", 0), (None, 11 * 60), (None, 20), (None, 0), (None, 0)])
    orig = sup.wait_or_control
    turns = []

    def turn(seconds):
        turns.append(1)
        if len(turns) == 2:  # the User's kill switch appears while the pause runs out
            (tmp_path / "STOP").write_text("")
        if len(turns) == 4:
            (tmp_path / "STOP").unlink()
        orig(seconds)

    monkeypatch.setattr(sup, "wait_or_control", turn)
    log = tmp_path / "events.log"
    monkeypatch.setenv(sup.SUPERVISOR_LOG_ENV, str(log))
    sup.main()
    assert loop.snaps[1:5] == [(1, True)] * 3 + [(2, False)]  # held while STOP exists, then started
    assert loop.bots == 2 and not control.is_paused(tmp_path)  # started once STOP was gone
    assert log.read_text().count("resume is held") == 1
