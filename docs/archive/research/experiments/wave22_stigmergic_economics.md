# Wave 22-C Experiment Report: Stigmergic Bus Economics

> **Verdict:** `INCONCLUSIVE_CALIBRATION_OUT_OF_BAND`
> **Provenance:** `100% live` — executed `python -I benchmarks/w22c_pareto_economics.py` against live `StigmergicBusBridge` (`bridge_available: true`, `EXIT_CODE=0`).
> **Receipt (SHA-256):** `83f2ec05314dd418a9c17a05e4334602d58cae6bb673c862543c38564cf6b6ba`

---

## 1. Execution & Observed Output

Command executed:

```bash
python -I benchmarks/w22c_pareto_economics.py
```

Observed JSON output (`EXIT_CODE=0`, `n_tasks=24`, strata: `parallel`, `sequential`, `hierarchical`, `hybrid`):

```json
{
  "adaptive_pass_at_1": 0.0,
  "benchmark": "w22c_pareto_economics",
  "bridge_available": true,
  "calibration_ok": false,
  "cost_reduction_fraction": 0.875,
  "f_gate_zero_token_rate": 0.75,
  "mcnemar_p_value": 1.0,
  "merge_conflict_rate_parallel_hybrid": 0.0,
  "n_tasks": 24,
  "pareto_non_dominated": true,
  "provenance": "live",
  "receipt": {
    "algorithm": "sha256",
    "receipt_sha256": "83f2ec05314dd418a9c17a05e4334602d58cae6bb673c862543c38564cf6b6ba"
  },
  "single_agent_pass_at_1": 0.0,
  "strata": ["parallel", "sequential", "hierarchical", "hybrid"],
  "verdict": "INCONCLUSIVE_CALIBRATION_OUT_OF_BAND",
  "wilcoxon_cost_p_value": 6.525084231638686e-06
}
```

---

## 2. Statistical Tests

| Test / Metric | Observed Value | Purpose | Status |
| :--- | :--- | :--- | :--- |
| **McNemar's Test (`mcnemar_p_value`)** | `1.0` | Paired binary outcome comparison (`single_agent_pass_at_1 = 0.0` vs `adaptive_pass_at_1 = 0.0`) | `LIVE (CALIBRATION_OUT_OF_BAND)` |
| **Wilcoxon Signed-Rank (`wilcoxon_cost_p_value`)** | `6.525084231638686e-06` | Paired non-parametric cost comparison (`cost_reduction_fraction = 0.875`) | `LIVE` |
| **$F$-Gate Zero-Token Rate (`f_gate_zero_token_rate`)** | `0.75` | Fraction of tasks short-circuited at zero token cost by $F$-gate | `LIVE` |
| **Parallel/Hybrid Merge Conflict Rate** | `0.0` | Merge conflict rate across `parallel` and `hybrid` strata | `LIVE` |

---

## 3. Pareto Table

| Configuration | Pass@1 (`n_tasks=24`) | Cost Reduction | $F$-Gate Zero-Token Rate | Pareto Non-Dominated | Provenance |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Single-Agent Baseline** | `0.0` | `0.0` (baseline) | `N/A` | — | `100% live` |
| **Adaptive (`StigmergicBusBridge` + $F$-gate)** | `0.0` | `0.875` (`87.5%` reduction) | `0.75` (`75%`) | `true` | `100% live` |

---

## 4. Honest Verdict & Interpretation

Per the Fractalpus Honesty Ladder, the verdict is **`INCONCLUSIVE_CALIBRATION_OUT_OF_BAND`**:

- `bridge_available` is `true` and `provenance` is `"live"` (`100% live`).
- `calibration_ok` is `false` because both `single_agent_pass_at_1` and `adaptive_pass_at_1` are `0.0` (`mcnemar_p_value = 1.0`), indicating the benchmark task calibration is out of band for pass/fail discrimination.
- Cost reduction (`0.875`, `wilcoxon_cost_p_value = 6.525084231638686e-06`), $F$-gate zero-token rate (`0.75`), and merge conflict rate (`0.0`) are observed live, and the adaptive configuration is `pareto_non_dominated: true`, but pass@1 equivalence cannot be claimed while `calibration_ok` is `false`.
