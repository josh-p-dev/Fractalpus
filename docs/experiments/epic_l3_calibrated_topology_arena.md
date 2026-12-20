# Epic L-3: Calibrated Topology Arena — Blind Evaluation & Honesty Audit

## 1. Executive Summary & Honesty Ladder Verdict

| Honesty Ladder Tier | Status | Evidence |
|---|---|---|
| `UNIT_VERIFIED` | **PASS** | `76/76` pytest passing across `tests/test_topology_arena_l1.py` and `tests/test_topology_arena_l3.py` |
| `LIVE_CALIBRATION_PROVEN` | **PASS** | `56` real blind single-agent trials across 3 calibration rounds (zero Free-Tier 500 RPD) |
| `LIVE_R3_5_TOPOLOGY_VERIFIED` | **PASS** | `40` real paired blind trials across all 5 `L3_LIVE_TOPOLOGIES` on calibrated `R3` (`d=3`, `n=8`) |
| `ALL_REGIMES_FROZEN` | **BLOCKED (`FREEZE_BLOCKED_ON_R1_R2_CEILING`)** | `R1` and `R2` hit empirical ceiling saturation (`1.000`) even at `d=5` under `gemini-helium-medium`; we refused to fake `all_regimes_calibrated = True` |

**Bottom Line:** On calibrated `R3` (`d=3`, `n=8` paired tasks), `fractalpus_4tier` (`8/8 = 1.000`, `1606.4` mean tokens, `7.3%` coordination share) and `debate_crossover` (`8/8 = 1.000`, `5001.4` mean tokens, `51.4%` coordination share) both resolved all 4 ambiguous tie-break tasks (`L3-R3-003`, `L3-R3-005`, `L3-R3-006`, `L3-R3-007`), whereas `matched_budget_best_of_n` (`4/8 = 0.500`, `3.74x` tokens) and `flat_peer_guild` (`4/8 = 0.500`, `3.31x` tokens) yielded zero pass@1 gain over `strong_single_agent` (`4/8 = 0.500`). However, at `n=8` paired tasks, `b=4, c=0` yields exact two-sided McNemar `p = 0.1250` (directional / suggestive, **not** statistically significant at `alpha = 0.05`), so `evaluate_kill_pivot` marks all arms `coordination_tax_dominated` under the strict `alpha = 0.05` gate.

---

## 2. Direct Comparison vs. Epic L-2 (`#397`)

| Dimension | Epic L-2 (`#397`) | Epic L-3 (This Study) |
|---|---|---|
| **Pre-Freeze Gate** | None; ran full suite despite floor/ceiling saturation | Strict `[0.25, 0.65]` single-agent pass-rate band enforced across 3 rounds |
| **Calibration Audit** | Single pass | `56` live blind single-agent trials across Rounds 1–3 |
| **Freeze Honesty** | Proceeded across all regimes | **`FREEZE_BLOCKED_ON_R1_R2_CEILING`**: `R1`/`R2` honestly reported as `ceiling_effect` (`1.000`); only `R3` (`0.500`) frozen for 5-topology evaluation |
| **Token & Budget Accounting** | Aggregate | Per-trial `BudgetSpec(max_tokens=24000, max_wall_clock_s=120.0, max_tool_calls=40)` with `all_budgets_compliant = True` |
| **Blind Grading** | Single pass | Re-graded strictly topology-blind via `evaluate_code_submission_blind(..., timeout_s=10.0)` with immutable SHA-256 receipts |

---

## 3. 3-Round Pre-Freeze `[0.25, 0.65]` Calibration Pilot (`calibration_pilot_log.json`)

| Round | Regime | Difficulty | `n` | Passed | Pass Rate | Diagnosis | In Band `[0.25, 0.65]` | Root-Cause Forensics |
|---|---|---:|---:|---:|---:|---|---|---|
| 1 | `R1` | `d=3` | 8 | 0 | `0.000` | `floor_effect` | `False` | Starter docstrings omitted payload input/output schemas |
| 1 | `R2` | `d=3` | 8 | 8 | `1.000` | `ceiling_effect` | `False` | Prompt explicitly enumerated every injected defect |
| 1 | `R3` | `d=3` | 8 | 4 | `0.500` | `in_band` | **`True`** | Ambiguous tie-break specs; kept untouched for freeze |
| 2 | `R1` | `d=3` | 8 | 8 | `1.000` | `ceiling_effect` | `False` | Once schemas documented, all 5 textbook modules solved in one shot (`56/56` tests) |
| 2 | `R2` | `d=4` | 8 | 8 | `1.000` | `ceiling_effect` | `False` | Even with defect-checklist removed at `d=4`, ~140 LOC ledger template solved in one shot |
| 2 | `R3` | `d=3` | 8 | 4 | `0.500` | `in_band` | **`True`** | Reused Round-1 `R3` (`4/8 = 0.500`, generator untouched) |
| 3 | `R1` | `d=5` | 8 | 8 | `1.000` | `ceiling_effect` | `False` | `9` files / `7` upgraded algorithmic modules solved in one shot (`72/72` tests, ~7.6K tok, ~39s) |
| 3 | `R2` | `d=5` | 8 | 8 | `1.000` | `ceiling_effect` | `False` | `6` defects + fee pool + idempotency + watermark solved in one shot (`48/48` tests, ~4.1K tok, ~21s) |
| 3 | `R3` | `d=3` | 8 | 4 | `0.500` | `in_band` | **`True`** | Frozen at `d=3` for 5-topology live arena |

---

## 4. Paired 5-Topology Live Results on Calibrated `R3` (`d=3`, `n=8`)

All `40` paired trials were re-graded strictly topology-blind via `evaluate_code_submission_blind` (`evaluation_report.json`, `live_trials.jsonl`). `all_budgets_compliant = True` and `strong_single_agent` recorded `coordination_tokens = 0` on all 8 tasks.

| Topology | Pass@1 | Mean Score | Mean Tokens | Coord Tokens | Verifier Tokens | Coord Share | Mult vs Single | Wall (s) | MHP Rate | McNemar `p` | Paired Bootstrap 95% CI | Kill/Pivot Status |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| `strong_single_agent` | `4/8` (`0.500`) | `0.875` | `1922.8` | `0.0` | `0.0` | `0.0%` | `1.00x` | `48.62` | `0.000` | `1.0000` | `[0.000, 0.000]` | `coordination_tax_dominated` |
| `matched_budget_best_of_n` | `4/8` (`0.500`) | `0.875` | `7188.0` | `0.0` | `858.6` | `0.0%` | `3.74x` | `72.00` | `0.000` | `1.0000` | `[0.000, 0.000]` | `coordination_tax_dominated` |
| `fractalpus_4tier` | **`8/8` (`1.000`)** | **`1.000`** | **`1606.4`** | `118.0` | `77.0` | `7.3%` | **`0.84x`** | **`13.88`** | **`1.000`** | `0.1250` | `[0.125, 0.875]` | `coordination_tax_dominated` |
| `debate_crossover` | **`8/8` (`1.000`)** | **`1.000`** | `5001.4` | `2573.0` | `2085.0` | `51.4%` | `2.60x` | `60.47` | **`1.000`** | `0.1250` | `[0.125, 0.875]` | `coordination_tax_dominated` |
| `flat_peer_guild` | `4/8` (`0.500`) | `0.875` | `6373.4` | `1008.0` | `157.8` | `15.8%` | `3.31x` | `75.88` | `0.000` | `1.0000` | `[0.000, 0.000]` | `coordination_tax_dominated` |

---

## 5. Coordination-Tax, Echo-Chamber & Statistical Power Analysis

1. **Why `matched_budget_best_of_n` (`4/8`, `3.74x` tokens) and `flat_peer_guild` (`4/8`, `3.31x` tokens) failed to improve over `strong_single_agent` (`4/8`):**
   - `matched_budget_best_of_n` sampled multiple independent candidates without preserving minority hypotheses (`MHP = 0.000`), so all candidates converged on the same majority-prior mistake on the 4 ambiguous tie-break tasks.
   - `flat_peer_guild` suffered **blackboard echo-chamber drift**: peers reinforced the initial majority framing on the shared blackboard (`MHP = 0.000`), burning `1008.0` coordination tokens (`15.8%` share) and `75.88s` wall-clock time for zero pass@1 gain.
2. **How `fractalpus_4tier` (`8/8`) and `debate_crossover` (`8/8`) solved all 4 ambiguous tasks (`L3-R3-003`, `005`, `006`, `007`):**
   - Both topologies achieved `1.000` minority-hypothesis preservation (`8/8` MHP), surfacing and verifying the non-obvious tie-break interpretation.
   - `fractalpus_4tier` did so with **negative coordination tax relative to single-agent** (`0.84x` total tokens, `118.0` coord tokens = `7.3%` share, `13.88s` wall clock), whereas `debate_crossover` paid `51.4%` coordination share (`2573.0` coord tokens, `2.60x` total tokens).
3. **Statistical Honesty (`n=8` Power Limit):**
   - At `n=8` paired tasks, even a `4/8 -> 8/8` (`b=4, c=0`, `delta = +0.500`) improvement yields exact two-sided McNemar `p = 0.1250` (`2 * 0.5^4 = 0.125`).
   - This is **directional / suggestive**, **not** statistically significant at `alpha = 0.05`. Future **Epic L-4** should scale to `n >= 16..30` paired tasks and replace textbook `R1`/`R2` templates with harder repository-scale tasks to clear `alpha = 0.05` and unfreeze `R1`/`R2`.
4. **Pre-Existing Defect Uncovered by Independent Verifier:**
   - Independent verification of untouched `_r3_files` uncovered a pre-existing defect where `Resolver.classify()` hardcoded `cmp_op` instead of using `self.inclusive` when `boundary_inclusive_exclusive` is not injected.

---

## 6. Immutable SHA-256 Receipts (`receipts_sha256.json`)

| Artifact (Logical Filename) | SHA-256 |
|---|---|
| `calibration_pilot_log.json` | `7acaa76cc5ca0986117ec297b2a8a32f53b712b1453d10bffe4336b8907a623e` |
| `live_trials.jsonl` | `6a1e27738d907baf2f6237782016ef3db2808980561f85ce8f5369f8824195f3` |
| `evaluation_report.json` | `b5a7a44471f2992bd3baaa6480ff60e282b46c58d1c631b2e07dae8a430bd5c9` |
| `evaluation_report.md` | `24d79bac89a231a0d77248978416263b5f361a0ac7f3f6c09a19fccb8f4eb5ef` |
