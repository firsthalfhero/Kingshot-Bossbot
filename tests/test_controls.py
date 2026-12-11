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
