"""ksbot.alerts.notify: no real ssh or process; the command and the settings are faked."""
import pytest

from ksbot import alerts


class Done:
    def __init__(self, code=0):
        self.returncode = code


@pytest.fixture
def ssh(monkeypatch):
    calls = []
    monkeypatch.setattr(alerts, "_notify_off_logged", False)
    monkeypatch.setattr(alerts, "notify_settings", lambda: ("some-host", "say {msg}"))
    monkeypatch.setattr(alerts.subprocess, "run", lambda argv, **kw: calls.append((argv, kw)) or Done())
    return calls


def test_off_when_unset_sends_nothing_and_says_so_once(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(alerts, "_notify_off_logged", False)
    monkeypatch.setattr(alerts, "notify_settings", lambda: None)
    monkeypatch.setattr(alerts.subprocess, "run", lambda *a, **k: calls.append(a))
    assert alerts.notify("one") is False and alerts.notify("two") is False
    assert calls == [] and capsys.readouterr().out.count("notifications are off") == 1


def test_the_message_is_sanitised_to_plain_ascii(ssh):
    assert alerts.notify("café 'quoted' $(rm -rf x);\n  next | line") is True
    argv = ssh[0][0]
    assert argv[:2] == ["ssh", "some-host"]
    assert argv[2] == "say Kingshot bot: caf quoted (rm -rf x); next line"


def test_the_message_is_truncated(ssh):
    alerts.notify("a" * 5000)
    assert len(ssh[0][0][2]) == len("say Kingshot bot: ") + alerts.MAX_NOTIFY_CHARS


def test_a_failing_command_returns_false_and_a_timeout_is_set(monkeypatch, ssh):
    monkeypatch.setattr(alerts.subprocess, "run", lambda argv, **kw: Done(255))
    assert alerts.notify("x") is False
    monkeypatch.setattr(alerts.subprocess, "run", lambda argv, **kw: ssh.append(kw) or Done())
    alerts.notify("x")
    assert ssh[-1]["timeout"] < 120


def test_an_exception_returns_false_and_never_raises(monkeypatch, ssh, capsys):
    def boom(*a, **k):
        raise OSError("no ssh")
    monkeypatch.setattr(alerts.subprocess, "run", boom)
    assert alerts.notify("x") is False
    assert "could not notify" in capsys.readouterr().out
