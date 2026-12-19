# Fractalpus Release Notes — `v1.5.0`

**Release Focus:** Wave 8 — Strict 4-Tier Default Enforcement, Reliability & Canary Verification

## Highlights (Wave 8 Epics A–D)

- **Epic A — Strict 4-Tier Org Bus & Topology Hardening:** Tightened parent-child delegation boundaries so coordination tiers (`L0`–`L2`) route execution cleanly through `org_bus` with deterministic handoffs and receipts.
- **Epic B — Reliability, Supervisor & Contract Integrity:** Strengthened runtime guardrails, contract lock verification, and transcript stall/loop detection across multi-turn shifts.
- **Epic C — RSI & Operational Hygiene:** Added PowerShell 5.1-safe command batching rules, canonical `DONE.json` keys, and streamlined closeout validation.
- **Epic D — Strict 4-Tier Defaults & Canary Comparison (`v1.5.0`):**
  - Updated `fractalpus.config.json` defaults to strict 4-tier:
    - `topology.l2_enforce_mode: "strict"`
    - `topology.l2_direct_edit_soft_limit: 0`
    - `topology.fanout_law.L2: "org_bus:L3"`
    - `topology.fanout_law.L3: "swarm:subagent"`
  - Verified `benchmarks/canary_harness.py compare` against the `v1.4.0` baseline scorecard (`5/5 PASS`, `2274.79 ms`), reporting `pass_rate_delta`, `passed_delta`, `wall_clock_ms_delta`, regressions, and improvements.
  - Added regression tests in `tests/test_strict_4tier_defaults.py`.

## Upgrade Checklist (`v1.4.0` → `v1.5.0`)

1. Pull `origin/main` (or the `v1.5.0` release tag) and reinstall/refresh the Fractalpus plugin if applicable.
2. Audit any repository-level `.ops/fractalpus.json` overrides for:
   - `topology.l2_enforce_mode`: confirm `"strict"` (or explicitly document any temporary exception).
   - `topology.l2_direct_edit_soft_limit`: set to `0` for strict L2 delegation.
   - `topology.fanout_law.L2`: `"org_bus:L3"`.
   - `topology.fanout_law.L3`: `"swarm:subagent"`.
3. Ensure L2 briefs delegate implementation to Mode A `L3` conversations (`fractalpus bus launch-one --level L3 --role <role> --auto-role-layer`).
4. Ensure L3 agents delegate atomic slices to subagents and record `l3_subagents_count >= 1` and `independent_verifier_used: true` in `DONE.json`.
5. Run verification gates:
   ```powershell
   pytest tests/test_strict_4tier_defaults.py
   python -B benchmarks/canary_harness.py --self-test
   ```
6. Compare your release candidate scorecard against the `v1.4.0` baseline:
   ```powershell
   python -B benchmarks/canary_harness.py compare --baseline D:\Fractalpus-ops\canary_v140\scorecard_v1.4.0.json --candidate <candidate.json> --json
   ```
