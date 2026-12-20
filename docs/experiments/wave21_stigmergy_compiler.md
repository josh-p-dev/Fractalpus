# Experiment Report: W21-D Stigmergy Workflow Compiler (`#580`)

**Benchmark Module:** `benchmarks.stigmergy_compiler_w21d`  
**Command:** `python -m benchmarks.stigmergy_compiler_w21d`  
**Provenance:** `"simulated"`  
**Seed:** `20260420`  
**Receipt SHA-256:** `2006ba5973a2222623a41652281c96597a98431ed52a1717d1810e624963b32b`

---

## 1. Experimental Setup

- **Part A (SKILL-DISCO + $F$-Gate Selectivity & Zero-Token Replay):**
  - Paired corpus of `n_per_regime = 30` simulated workflows per regime (`max_freedom = 0.35`):
    1. **Low-freedom routine workflows:** 6 structurally diverse deterministic templates (2–4 steps, varied action verbs & param keys), mean $F = 0.0$
    2. **High-freedom creative workflows:** mean $F = 0.9431$ (`0.94306713874991`)
  - Confusion matrix: `tp = 30`, `fp = 0`, `tn = 30`, `fn = 0`
  - Arms: `system2_llm_baseline` vs. `compiled_fsm_workflow` (`execute_fsm`), evaluated by the same held-out output & step-count verifier.
- **Part B (Stigmergy `PheromoneBlackboard` vs. Direct Messaging):**
  - `n_scenarios = 30` paired multi-agent scenarios (`stall_timeout_ticks = 10.0`, shared task queue, injected stalls/failures/locked globs).
  - Arms: `direct_messaging_baseline` vs. `stigmergy_blackboard` (`statistical_comparison_valid = true`).

---

## 2. Part A Results: $F$-Gate Selectivity & Zero-Token Replay

| Metric | Value | Wilson 95% CI | Notes |
| --- | --- | --- | --- |
| $F$-Gate Precision (`f_gate_precision`) | `1.0` | `[0.8865, 1.0]` | `tp=30, fp=0` |
| $F$-Gate Recall (`f_gate_recall`) | `1.0` | `[0.8865, 1.0]` | `tp=30, fn=0` (`tn=30`) |
| $F$-Gate $F_1$ (`f_gate_f1`) | `1.0` | — | Combined precision/recall |
| FSM Replay Accuracy (`fsm_replay_accuracy`) | `1.0` | `[0.8865, 1.0]` | Held-out output & step-count verified |
| System-2 Baseline Accuracy (`system2_baseline_accuracy`) | `1.0` | `[0.8865, 1.0]` | Same held-out verifier |
| Token Reduction Ratio (`token_reduction_ratio`) | `1.0` | — | `0` vs. `16801` tokens |

---

## 3. Part B Results: `PheromoneBlackboard` vs. Direct Messaging

| Metric | Direct Messaging | Stigmergy Blackboard | Paired Sign-Flip Permutation $p$-value |
| --- | --- | --- | --- |
| Conflict Rate | `0.1356` (`51 / 376`, Wilson 95% `[0.1047, 0.1740]`) | `0.0` (`0 / 376`, Wilson 95% `[0.0, 0.0101]`) | — |
| Task Coverage Rate | `1.0` (`376 / 376`) | `1.0` (`376 / 376`) | — |
| Failed Recoveries | `0` | `0` | — |
| Mean Tokens / Scenario | `3459.53` (total `103786.0`) | `81.2` (total `2436.0`, sensing/deposit overhead included) | `9.999e-05` |
| Mean Stall Recovery (ticks) | `7.57` | `2.0` | `9.999e-05` |

*Permutation test:* `monte_carlo`, `n = 30`, `total_permutations = 10000`.  
*Validity gate:* `statistical_comparison_valid = true`, `stall_timeout_ticks = 10.0`.

---

## 4. Negative Controls Verified (Pass-1 Astra P1 #8 & #9)

- **P1 #8 (Broken Handlers):** Handlers returning wrong `status`/`target` yield `fsm_replay_accuracy = 0.0` and `system2_baseline_accuracy = 0.0`.
- **P1 #9 (Always-`None` `claim_task`):** Yields `task_coverage_rate = 0.0` (`0/376`), `failed_recoveries = 30`, `mean_stall_recovery_ticks = 10.0` (>= baseline `7.57`), `statistical_comparison_valid = false`, and permutation p-values `null`.

---

## 5. Verification & Receipt

- **Provenance Stamp:** `"provenance": "simulated"`
- **Seed:** `20260420`
- **Receipt SHA-256:** `2006ba5973a2222623a41652281c96597a98431ed52a1717d1810e624963b32b`
- **Self-Test:** `python -I -m fractalpus.stigmergy_compiler --self-test`
