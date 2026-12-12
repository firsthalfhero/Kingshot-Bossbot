# Policy enforcement

The policy engine (`ksbot/policy`, rules in `policy/f2p.yaml`) judges every capped action a task is
about to make (Replenish All for construction, research and training, furniture holds, reconnects).
`ksbot/policy/gate.py` is the bridge. This note says what the two modes do.

## The flag

`policy.mode` in `config.yml`:

- `shadow` (the default, and what ships): every decision is logged, the task keeps its own answer,
  and a WARNING is logged where the engine disagrees. Nothing is ever blocked by the policy.
- `enforce`: the answer is **the task's own cap AND the engine's verdict**. The policy can block an
  action; it can never allow one that the task's own cap (or any other gate) denies, and it never
  creates a tap. `TapGate`, the allowlist, the gem check and the tap budget are not touched and still
  run after the task decides to act.
- Any other value (a typo, `true`, a number) is read as `shadow`, with a WARNING at start-up.

The old `policy.enforce` boolean is gone; `PolicyConfig.enforce` is now a read-only property that is
true only when `mode` is `enforce`.

## What is blocked

Only `capped_action` checks go through the gate today, so enforce mode stops: Replenish All past the
daily cap (construction, research, training), furniture holds past the cap, and reconnects past the
cap. The engine also produces verdicts for speedups, stamina and gem spending, but no task calls it
for those yet; wiring them is separate work.

## Engine errors

`decide()` fails closed by itself (a malformed request is a deny). If it nevertheless raises, the gate
logs an ERROR, records the decision with outcome `error-engine-fallback-to-task-cap`, and uses the
**task's own cap** in both modes. Why not deny: a deny on a persistent engine bug would block
reconnects for good, a stuck bot. Why not allow: the task's cap is the gate the bot has always had,
so this adds no tap and no risk beyond today's behaviour. The status page shows engine errors in red.
If the policy file cannot be loaded: shadow runs without a gate (task caps only); enforce refuses to start.

## Decision log

`logs/decisions.jsonl`, append-only, one JSON object per decision (time, policy version, action,
facts, rules, verdict, reasons, `tap_outcome`). It is moved to `decisions.jsonl.1` when it passes
5 MB (replacing the previous `.1`), so at most two files exist. `tap_outcome` values:

| value | meaning |
|---|---|
| `shadow-agree` / `shadow-DISAGREE` | shadow mode; policy and task agree / differ |
| `enforce-agree` | enforce mode; both gave the same answer |
| `enforce-DISAGREE-policy-blocked` | the task would act, the policy blocked it |
| `enforce-DISAGREE-task-denied` | the policy would allow, the task's cap denied: stays denied |
| `error-engine-fallback-to-task-cap` | the engine raised; the task's cap decided |

## Status page

The "Policy decisions" section shows the mode, decisions today, disagreements (policy verdict vs what
the task did), actions blocked by the policy today (and, in shadow mode, how many would have been),
engine errors, the recent blocks and the daily caps.

## Switching on

Leave `mode: shadow` until the decision log shows no unexpected disagreements for a few days, then
the User sets `mode: enforce` and restarts. Not verified on the real game.
