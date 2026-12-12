import importlib.util
import textwrap
from pathlib import Path

from ksbot.localsettings import load_local, notify_settings, recovery_window_title

ROOT = Path(__file__).parent.parent


def write(tmp_path, text):
    p = tmp_path / "local.yml"
    p.write_text(textwrap.dedent(text), encoding="utf-8")
    return p


def test_present_file_gives_host_and_command(tmp_path):
    p = write(tmp_path, '''
        notify:
          ssh_host: some-host
          command: "run-it --text {msg}"
        ''')
    assert notify_settings(p) == ("some-host", "run-it --text {msg}")


def test_missing_file_disables_notifications(tmp_path):
    assert load_local(tmp_path / "nope.yml") == {}
    assert notify_settings(tmp_path / "nope.yml") is None


def test_missing_key_or_bad_values_disable_notifications(tmp_path):
    for body in ("notify:\n  ssh_host: h\n", "notify:\n  command: 'x {msg}'\n", "other: 1\n",
                 "notify:\n  ssh_host: h\n  command: no-placeholder\n", "just a string\n", "notify: [1]\n", ": : bad\n"):
        assert notify_settings(write(tmp_path, body)) is None, body


def test_notify_sends_nothing_without_settings_and_logs_once(monkeypatch, capsys):
    from ksbot import alerts
    calls = []
    monkeypatch.setattr(alerts, "_notify_off_logged", False)
    monkeypatch.setattr(alerts, "notify_settings", lambda: None)
    monkeypatch.setattr(alerts.subprocess, "run", lambda *a, **k: calls.append(a))
    alerts.notify("one")
    alerts.notify("two")
    assert calls == []
    assert capsys.readouterr().out.count("notifications are off") == 1


def test_notify_runs_ssh_with_the_configured_host_and_command(monkeypatch):
    from ksbot import alerts
    calls = []
    monkeypatch.setattr(alerts, "notify_settings", lambda: ("h", "say {msg}"))
    monkeypatch.setattr(alerts.subprocess, "run", lambda argv, **k: calls.append(argv))
    alerts.notify("hello")
    assert calls == [["ssh", "h", "say Kingshot bot: hello"]]


def test_the_supervisor_sends_through_ksbot_alerts():
    from ksbot import alerts
    spec = importlib.util.spec_from_file_location("supervisor_ls", ROOT / "supervisor.py")
    sup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sup)
    assert sup.notify is alerts.notify


def test_recovery_window_title_present_and_missing(tmp_path):
    assert recovery_window_title(write(tmp_path, """
        recovery:
          window_title: some-title
        """)) == "some-title"
    assert recovery_window_title(tmp_path / "nope.yml") is None
    for body in ("""
        recovery:
          other: 1
        """, """
        recovery:
          window_title: ''
        """, "recovery: x", "a: 1"):
        assert recovery_window_title(write(tmp_path, body)) is None, body
