"""The bridge between the tasks and the policy engine.

Shadow mode (the default, `policy.mode: shadow`): every capped-action check a task makes is also
put to the engine and written to the decision log; the task keeps its own answer, and a WARNING is
logged if the engine disagrees. Enforce mode (`policy.mode: enforce`): the answer is the task's own
cap AND the engine's verdict, so the policy can only block, never allow what the task denies.
If the engine itself raises, the task's own cap is used in both modes (an error is logged and shown
on the status page): blocking on a bug could leave the bot stuck, and the task's cap is the same
gate it has always had. If the policy cannot be loaded the gate does not exist (`load_gate` returns
None) and tasks fall back to their own caps, unless enforce is on, in which case the bot refuses to start.
Docs: docs/POLICY_ENFORCEMENT.md.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from ksbot.policy.decisionlog import DecisionLog
from ksbot.policy.engine import Policy, PolicyError, Verdict, decide, load_policy

log = logging.getLogger("ksbot.policy")


class PolicyGate:
    def __init__(self, policy: Policy, decisions: DecisionLog, *, enforce: bool = False) -> None:
        self.policy, self.decisions, self.enforce = policy, decisions, enforce

    def capped(self, kind: str, used: int, cap: int, now: datetime) -> bool:
        """May one more `kind` action be made, given `used` of `cap` today? Always recorded."""
        legacy = used < cap
        request = {"action": "capped_action", "kind": kind, "used": used, "cap": cap}
        try:
            verdict = decide(self.policy, request, now)
        except Exception as e:  # noqa: BLE001  decide() is meant not to raise; if it does, the task's cap rules
            log.error("policy engine error for %s (%r): using the task's own cap (%s)", kind, e,
                      "allow" if legacy else "deny")
            self._record(now, request, Verdict("capped_action", "deny", (), (f"engine error: {e!r}",),
                                               self.policy.version),
                         "error-engine-fallback-to-task-cap")
            return legacy
        allowed = verdict.verdict == "allow"
        agree = allowed == legacy
        if not self.enforce:
            outcome = "shadow-agree" if agree else "shadow-DISAGREE"
        elif agree:
            outcome = "enforce-agree"
        else:  # the policy may only block: allowed-but-task-denied stays denied
            outcome = "enforce-DISAGREE-policy-blocked" if legacy else "enforce-DISAGREE-task-denied"
        self._record(now, request, verdict, outcome)
        if not agree:
            log.warning("policy disagrees with the task's own cap for %s: policy %s, task %s",
                        kind, verdict.verdict, "allow" if legacy else "deny")
        return (legacy and allowed) if self.enforce else legacy

    def _record(self, now: datetime, request: dict, verdict, outcome: str) -> None:
        try:
            self.decisions.record(now, request, verdict, tap_outcome=outcome)
        except OSError as e:  # a full disk must not stop the bot; the decision is still returned
            log.warning("could not write the decision log: %s", e)


def check_cap(ctx, kind: str, used: int, cap: int) -> bool:
    """The one call tasks make. Without a gate this is the task's own `used < cap`."""
    gate = getattr(ctx, "policy", None)
    if gate is None:
        return used < cap
    return gate.capped(kind, used, cap, ctx.now())


def load_gate(config) -> PolicyGate | None:
    cfg = config.policy
    if not cfg.enabled:
        return None
    try:
        policy = load_policy(config.policy_path)
    except PolicyError as e:
        if cfg.enforce:
            raise
        log.error("policy not loaded (%s); tasks use their own caps and nothing is logged", e)
        return None
    log.info("policy v%d loaded from %s (%s)", policy.version, config.policy_path,
             "ENFORCING" if cfg.enforce else "shadow mode: logging only")
    return PolicyGate(policy, DecisionLog(config.decisions_path), enforce=cfg.enforce)
