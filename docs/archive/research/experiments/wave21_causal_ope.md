# Wave 21-A: Causal Off-Policy Evaluation (OPE) Benchmark & Experiment Report

## 1. Experimental Setup

- **Implementation**: Pure Python 3.10+ standard library (`fractalpus.causal_replay`), deterministic seed `42`.
- **Benchmark Script**: `benchmarks/causal_ope_w21a.py`
- **Part A (Synthetic Confounded Multi-Agent DAG)**:
  - `n_episodes = 250`
  - Confounding mechanism: hard tasks are routed to `4tier` more often than `flat`/`2tier` (`p(4tier | hard) = 0.80`, `p(4tier | easy) = 0.20`), creating negative confounding bias in naive correlational estimates.
- **Part B (Anonymized Wave 18-20 Telemetry Traces)**:
  - `n_traces_mined = 154`
  - Traces sanitized via `sanitize_text` prior to replay.
  - Interventions evaluated: `do(topology=adaptive_router)` and `do(watchdog_armed=True)`.

## 2. Part A: Ground-Truth SCM Recovery

| Metric | Value |
| :--- | :--- |
| `true_causal_lift` | `0.18` |
| `naive_correlational_lift` | `-0.11101` |
| `naive_bias` | `-0.29101` |
| `dr_estimated_lift` | `0.164682` |
| 95% Confidence Interval | `[0.138288, 0.193551]` |
| `recovered_within_ci` | `true` |
| `verdict` | `CONFIRMED` |
| `ESS` (Effective Sample Size) | `77.142857` |
| `clipping_rate` | `0.0` |

Doubly-robust (DR) estimation successfully corrects the `-0.29101` negative confounding bias and recovers the ground-truth causal lift (`0.18`) within the 95% confidence interval.

## 3. Part B: Anonymized Wave 18-20 Telemetry Intervention

| Intervention | Verdict | `dr` | 95% CI | `ESS` | `clipping_rate` | `reason` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `do(topology=adaptive_router)` | `CONFIRMED` | `0.396104` | `[0.318182, 0.493506]` | `50.0` | `0.0` | `ci_above_baseline` |
| `do(watchdog_armed=True)` | `INCONCLUSIVE` | `0.0` | `[0.0, 0.0]` | `0.0` | `0.0` | `weights_collapsed` |

- `do(topology=adaptive_router)` shows a statistically significant positive lift with `ESS = 50.0` and zero weight clipping.
- `do(watchdog_armed=True)` is conservatively flagged `INCONCLUSIVE` due to `weights_collapsed` (`ESS = 0.0`), preventing false-positive causal claims when support is insufficient.

## 4. Vouch Calibration Metrics

- **Contract**: `VouchContract` (`w21a-part-a-scm-recovery`)
- **`status`**: `VERIFIED`
- **`hash_verified`**: `true`
- **`brier_score`**: `0.00023464112399999994`
- **`calibration_error`**: `0.005105999999999999`
