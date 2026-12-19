# Error Recovery Contract (`v1.5.0`)

This contract defines the deterministic escalation rules for repeated CI failures, stateful impulse-gate nudges, and primary-receipt escalation (`FM-2.4`).

## 1. `ci_failed` 2-Strike Fast-Fail Loop Guard (`scripts/rsi_propose.py`)

Repeated identical CI failure signatures (`ci_failed`, `17x` historical scar) must never spin in open-ended retry loops.

- **Function:** `evaluate_ci_fail_loop_guard(error_history, threshold=2)`
- **1st occurrence (`count < 2`):** Returns `action="retry"`, `fast_fail=False`, preserving the initial receipt so the agent can fix the root cause before re-running CI.
- **2nd+ identical occurrence (`count >= 2`):** Returns `action="escalate"`, `fast_fail=True`, `mast_code="FM-1.3"`, and includes the exact `primary_receipt` so the escalation does not withhold failure evidence (`FM-2.4`).

## 2. Stateful Impulse-Gate Escalation (`hooks/fractal_topology_guard.py`)

`evaluate_impulse_gate` and `impulse_gate_decision` track per-session, per-signature hits and escalate through a 3-step ladder:

1. **`whisper` (1st hit):** Concise, helpful-peer nudge explaining the failure family prevented and the exact next action.
2. **`yell` (2nd hit):** Strong warning noting that the same signature fired again and that a third hit triggers a block.
3. **`block` (3rd+ hit):** Sets `block=True` and stops repeated bypasses until the root cause is fixed.

Every message uses helpful-peer coaching voice:
- **What failure family** it prevents
- **Why it matters**
- **Exact better action/command** to run next

## 3. `FM-2.4` Primary-Receipt Escalation

Escalations must always attach the **first observed primary receipt** (exact command, exit code, or failing file/line). Never summarize away the original error or emit a bare "CI failed" message without the receipt.

## 4. `PreInvocation` Token Footprint (`build_compact_preinvocation_reminder`)

Normal turns emit a single concise 1-line reminder. Verbose guidance is only emitted on state change (`state_changed=True`) or active escalation (`whisper`, `yell`, `block`).
