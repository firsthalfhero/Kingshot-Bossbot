"""The shadow/enforce bridge between tasks and the policy engine."""
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ksbot.config import config_from_dict
from ksbot.policy.decisionlog import DecisionLog
from ksbot.policy.engine import PolicyError, load_policy
from ksbot.policy.gate import PolicyGate, check_cap, load_gate

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 7, 6, 0, tzinfo=timezone(timedelta(hours=10)))


def gate(tmp_path, enforce=False):
    return PolicyGate(load_policy(ROOT / "policy" / "f2p.yaml"), DecisionLog(tmp_path / "d.jsonl"),
                      enforce=enforce)


def lines(tmp_path):
    return [json.loads(l) for l in (tmp_path / "d.jsonl").read_text().splitlines()]


def test_under_the_cap_is_allowed_and_logged(tmp_path):
    g = gate(tmp_path)
    assert g.capped("replenish_all", 2, 5, NOW) is True
    (entry,) = lines(tmp_path)
    assert entry["verdict"] == "allow" and entry["rules"] == ["RES-001"]
    assert entry["tap_outcome"] == "shadow-agree"


def test_at_the_cap_is_denied_by_both(tmp_path):
    g = gate(tmp_path)
    assert g.capped("furniture", 5, 5, NOW) is False
    assert lines(tmp_path)[0]["verdict"] == "deny"


def test_shadow_keeps_the_tasks_answer_and_warns_on_disagreement(tmp_path, caplog, monkeypatch):
    g = gate(tmp_path)
    from ksbot.policy import gate as gate_mod
    monkeypatch.setattr(gate_mod, "decide", lambda p, r, n: SimpleNamespace(
        verdict="deny", rules=("RES-001",), reasons=("x",), policy_version=1, plan=None,
        facts_used=(), action="capped_action"))
    with caplog.at_level(logging.WARNING, logger="ksbot.policy"):
        assert g.capped("furniture", 1, 5, NOW) is True  # the task would allow: shadow keeps that
    assert "disagrees" in caplog.text


def test_enforce_uses_the_policys_answer(tmp_path, monkeypatch):
    g = gate(tmp_path, enforce=True)
    from ksbot.policy import gate as gate_mod
    monkeypatch.setattr(gate_mod, "decide", lambda p, r, n: SimpleNamespace(
        verdict="deny", rules=("RES-001",), reasons=("x",), policy_version=1, plan=None,
        facts_used=(), action="capped_action"))
    assert g.capped("furniture", 1, 5, NOW) is False
    assert lines(tmp_path)[0]["tap_outcome"] == "enforced"


def test_a_malformed_cap_is_denied_in_enforce_mode(tmp_path):
    g = gate(tmp_path, enforce=True)
    assert g.capped("furniture", float("nan"), 5, NOW) is False


def test_an_unwritable_log_does_not_stop_the_bot(tmp_path):
    bad = tmp_path / "d.jsonl"
    bad.mkdir()  # a directory where the file should be
    g = PolicyGate(load_policy(ROOT / "policy" / "f2p.yaml"), DecisionLog(bad))
    assert g.capped("furniture", 1, 5, NOW) is True


def test_check_cap_without_a_gate_is_the_tasks_own_rule():
    ctx = SimpleNamespace(policy=None, now=lambda: NOW)
    assert check_cap(ctx, "x", 4, 5) is True and check_cap(ctx, "x", 5, 5) is False


def test_load_gate_defaults_to_shadow_and_loads_the_real_policy(tmp_path):
    cfg = config_from_dict({}, root=ROOT)
    g = load_gate(cfg)
    assert g is not None and g.enforce is False
    assert cfg.decisions_path == ROOT / "logs" / "decisions.jsonl"


def test_load_gate_disabled_returns_none(tmp_path):
    assert load_gate(config_from_dict({"policy": {"enabled": False}}, root=tmp_path)) is None


def test_a_missing_policy_file_falls_back_in_shadow_but_refuses_in_enforce(tmp_path):
    assert load_gate(config_from_dict({}, root=tmp_path)) is None  # no policy/f2p.yaml under tmp
    with pytest.raises(PolicyError):
        load_gate(config_from_dict({"policy": {"enforce": True}}, root=tmp_path))
