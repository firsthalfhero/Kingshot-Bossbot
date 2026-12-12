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
    assert lines(tmp_path)[0]["tap_outcome"] == "enforce-DISAGREE-policy-blocked"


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
        load_gate(config_from_dict({"policy": {"mode": "enforce"}}, root=tmp_path))


def _fake(verdict):
    return lambda p, r, n: SimpleNamespace(verdict=verdict, rules=("RES-001",), reasons=("x",),
                                           policy_version=1, plan=None, facts_used=(),
                                           action="capped_action")


# ---- (a) shadow is the default and never blocks
def test_shadow_is_the_default_mode():
    cfg = config_from_dict({}, root=ROOT)
    assert cfg.policy.mode == "shadow" and cfg.policy.enforce is False
    assert PolicyGate.__init__.__kwdefaults__["enforce"] is False


def test_the_shipped_config_yml_is_shadow():
    import yaml
    raw = yaml.safe_load((ROOT / "config.yml").read_text(encoding="utf-8-sig"))
    assert raw["policy"]["mode"] == "shadow"
    assert config_from_dict(raw, root=ROOT).policy.enforce is False


def test_shadow_never_blocks_even_when_the_policy_denies(tmp_path, monkeypatch):
    from ksbot.policy import gate as gate_mod
    monkeypatch.setattr(gate_mod, "decide", _fake("deny"))
    g = gate(tmp_path)
    assert g.capped("furniture", 0, 5, NOW) is True
    assert lines(tmp_path)[0]["tap_outcome"] == "shadow-DISAGREE"


# ---- (b) enforce blocks over-cap actions
def test_enforce_blocks_when_the_policy_denies_what_the_task_would_do(tmp_path, monkeypatch):
    from ksbot.policy import gate as gate_mod
    monkeypatch.setattr(gate_mod, "decide", _fake("deny"))
    assert gate(tmp_path, enforce=True).capped("furniture", 0, 5, NOW) is False


def test_enforce_blocks_at_the_cap_with_the_real_engine(tmp_path):
    g = gate(tmp_path, enforce=True)
    assert g.capped("replenish_all", 5, 5, NOW) is False
    assert g.capped("replenish_all", 4, 5, NOW) is True
    assert [e["tap_outcome"] for e in lines(tmp_path)] == ["enforce-agree", "enforce-agree"]


# ---- (c) enforce never permits what the task's own gate denies
@pytest.mark.parametrize("verdict", ["allow", "deny", "hold", "defer", "garbage"])
@pytest.mark.parametrize("enforce", [False, True])
def test_the_policy_can_never_allow_what_the_task_denies(tmp_path, monkeypatch, verdict, enforce):
    from ksbot.policy import gate as gate_mod
    monkeypatch.setattr(gate_mod, "decide", _fake(verdict))
    assert gate(tmp_path, enforce=enforce).capped("reconnect", 5, 5, NOW) is False
    if enforce and verdict == "allow":
        assert lines(tmp_path)[0]["tap_outcome"] == "enforce-DISAGREE-task-denied"


def test_every_non_allow_verdict_blocks_in_enforce(tmp_path, monkeypatch):
    from ksbot.policy import gate as gate_mod
    for verdict in ("deny", "hold", "defer"):
        monkeypatch.setattr(gate_mod, "decide", _fake(verdict))
        assert gate(tmp_path, enforce=True).capped("x", 0, 5, NOW) is False


# ---- engine errors
@pytest.mark.parametrize("enforce", [False, True])
def test_an_engine_error_uses_the_tasks_own_cap_and_is_logged(tmp_path, monkeypatch, caplog, enforce):
    from ksbot.policy import gate as gate_mod

    def boom(p, r, n):
        raise RuntimeError("bug")
    monkeypatch.setattr(gate_mod, "decide", boom)
    g = gate(tmp_path, enforce=enforce)
    with caplog.at_level(logging.ERROR, logger="ksbot.policy"):
        assert g.capped("furniture", 1, 5, NOW) is True   # never invents a block or an allow
        assert g.capped("furniture", 5, 5, NOW) is False  # and never loosens the task's cap
    assert "engine error" in caplog.text
    assert [e["tap_outcome"] for e in lines(tmp_path)] == ["error-engine-fallback-to-task-cap"] * 2


# ---- (d) a bad flag value falls back to shadow
@pytest.mark.parametrize("bad", ["enforced", "ENFORCE ", "true", True, 1, None, [], "off", ""])
def test_a_bad_mode_value_falls_back_to_shadow(bad, caplog):
    got = config_from_dict({"policy": {"mode": bad}}, root=ROOT).policy
    if bad == "ENFORCE ":
        assert got.mode == "enforce"  # only case and spaces are forgiven
    else:
        assert got.mode == "shadow" and got.enforce is False


def test_mode_enforce_is_read_from_config():
    assert config_from_dict({"policy": {"mode": "enforce"}}, root=ROOT).policy.enforce is True


# ---- (e) decision log and counters
def test_the_decision_log_is_bounded(tmp_path):
    log_ = DecisionLog(tmp_path / "d.jsonl", max_bytes=2000)
    g = PolicyGate(load_policy(ROOT / "policy" / "f2p.yaml"), log_)
    for i in range(40):
        g.capped("furniture", i % 5, 5, NOW)
    assert (tmp_path / "d.jsonl.1").exists()
    assert (tmp_path / "d.jsonl").stat().st_size < 4000
    assert not (tmp_path / "d.jsonl.2").exists()


def test_status_report_counts_blocks_disagreements_and_errors(tmp_path, monkeypatch):
    import shutil
    from ksbot.state import State
    from ksbot.status import collect as C
    from ksbot.policy import gate as gate_mod
    (tmp_path / "policy").mkdir()
    shutil.copy(ROOT / "policy" / "f2p.yaml", tmp_path / "policy" / "f2p.yaml")
    cfg = config_from_dict({"policy": {"mode": "enforce"}}, root=tmp_path)
    g = load_gate(cfg)
    assert g.enforce is True
    g.capped("furniture", 5, 5, NOW)  # agree (deny)
    monkeypatch.setattr(gate_mod, "decide", _fake("deny"))
    g.capped("furniture", 1, 5, NOW)  # policy blocks
    monkeypatch.setattr(gate_mod, "decide", _fake("allow"))
    g.capped("furniture", 5, 5, NOW)  # task denies

    def boom(p, r, n):
        raise RuntimeError("bug")
    monkeypatch.setattr(gate_mod, "decide", boom)
    g.capped("furniture", 1, 5, NOW)
    rep = C.policy_report(cfg, State(), NOW)
    assert rep["mode"] == "enforce" and rep["enforce"] is True
    assert rep["total_today"] == 4
    assert rep["disagreements_today"] == 2
    assert rep["blocked_today"] == 1 and rep["errors_today"] == 1
    from ksbot.status import render
    html = render._policy({"policy": rep})
    assert "ENFORCING" in html and "1 action(s) blocked by the policy" in html and "engine error" in html
