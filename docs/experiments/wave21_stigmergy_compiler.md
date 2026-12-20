# Experiment Report: W21-D Stigmergy Workflow Compiler (`#580`)

**Benchmark Module:** `benchmarks.stigmergy_compiler_w21d`  
**Command:** `python -m benchmarks.stigmergy_compiler_w21d`  
**Provenance:** `"simulated"`  
**Receipt SHA-256:** `4258317aa21285ef9359673468122a034ea2c4142f63f035db0077f3faffa3d1`

---

## 1. Experimental Setup

- **Part A (SKILL-DISCO + $F$-Gate Selectivity & Zero-Token Replay):**
  - Paired corpus of $n = 30$ simulated workflows per regime:
    1. **Low-freedom routine workflows** ($F \le 0.35$, mean $F = 0.0$)
    2. **High-freedom creative workflows** ($F > 0.35$, mean $F = 0.9431$)
  - Arms: `system2_llm_baseline` vs. `compiled_fsm_workflow` (`execute_fsm`).
- **Part B (Stigmergy `PheromoneBlackboard` vs. Direct Messaging):**
  - $n = 30$ paired multi-agent scenarios (shared task queue, injected stalls/failures/locked globs).
  - Arms: `direct_messaging_baseline` vs. `stigmergy_blackboard`.

---

## 2. Part A Results: $F$-Gate Selectivity & Zero-Token Replay

| Metric | Value | Wilson 95% CI | Notes |
| --- | --- | --- | --- |
| $F$-Gate Precision (Low-Freedom Compiled) | `1.0` | `[0.8865, 1.0]` | $n = 30$ low-freedom workflows (mean $F = 0.0$) |
| $F$-Gate Recall / High-Entropy Rejection | `1.0` | `[0.8865, 1.0]` | $n = 30$ high-freedom workflows (mean $F = 0.9431$) |
| $F$-Gate $F_1$ | `1.0` | — | Combined precision/recall |
| FSM Replay Accuracy | `1.0` | — | $n = 30$ low-freedom workflows |
| Token Reduction Ratio ($1 - \text{FSM}/\text{Sys2}$) | `1.0` | — | `0` vs. `16801` tokens |

---

## 3. Part B Results: `PheromoneBlackboard` vs. Direct Messaging

| Metric | Direct Messaging | Stigmergy Blackboard | Paired Sign-Flip Permutation $p$-value |
| --- | --- | --- | --- |
| Conflict Rate | `0.1356` (`51 / 376`) | `0.0` (`0 / 376`) | — |
| Mean Coordination Tokens / Scenario | `3459.53` | `0.0` | `9.999e-05` |
| Mean Stall Recovery Speed (ticks) | `7.57` | `2.0` | `9.999e-05` |

---

## 4. Verification & Receipt

- **Provenance Stamp:** `"provenance": "simulated"`
- **Receipt SHA-256:** `4258317aa21285ef9359673468122a034ea2c4142f63f035db0077f3faffa3d1`
- **Self-Test:** `python -I -m fractalpus.stigmergy_compiler --self-test`
