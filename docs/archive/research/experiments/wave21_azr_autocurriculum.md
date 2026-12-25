# Wave 21-C: Blind Held-Out Multi-Generation AZR Ratchet Benchmark (`#579`, `#588`)

## Overview

This document describes the experimental design, statistical methodology, and reproduction procedure for the **Wave 21-C** Blind Held-Out Multi-Generation Absolute Zero Reasoner (AZR) Ratchet Benchmark.

## Experimental Design

- **Paired Arms (3):**
  1. `static_no_curriculum` — baseline without curriculum progression.
  2. `random_task_curriculum` — curriculum with uniformly/randomly sampled tasks.
  3. `azr_zpd_ratchet` — AZR Zone of Proximal Development (ZPD) ratchet curriculum.
- **Task Suite (`n_tasks=30`):**
  - 10 `deduction` tasks
  - 10 `abduction` tasks
  - 10 `induction` tasks
  - Spanning difficulty levels `3..5`.
- **Generations:** `n_generations=5`
- **Random Seed:** `seed=20261220`
- **Zero-Overlap Held-Out Split:**
  - Enforced via `excluded_program_hashes` and verified with `zero_overlap: true` to guarantee no training/curriculum leakage into the blind held-out evaluation set.

## Statistical Methodology

- **Confidence Intervals:** Wilson 95% confidence intervals for per-arm pass rates.
- **Paired Hypothesis Testing:**
  - McNemar exact test for paired binary outcomes.
  - Paired sign-flip permutation test.
- **Verdict Determination:** `determine_verdict(..., alpha=0.05)` yielding one of `CONFIRMED`, `REJECTED`, or `INCONCLUSIVE`.
- **Integrity Receipt:** Canonical SHA-256 receipt recorded as `manifest.receipt_sha256`.

## Reproduction

Run the benchmark from the repository root with isolated Python mode:

```bash
python -I -m benchmarks.azr_autocurriculum_w21c --n-tasks 30 --n-generations 5 --seed 20261220
```

## Results

- **Zero-Overlap Held-Out Verification:** `zero_overlap: true`, `heldout_hash_count: 30`
- **Integrity Receipt (`manifest.receipt_sha256`):** `3fbf80c4c82168c2e46a76389707785253ffb273e9c30c14b534239a955d41f0`
- **Verdict:** `INCONCLUSIVE`

### Per-Arm Summary (`n_tasks=30`, `n_generations=5`, `seed=20261220`)

| Arm | Passed / Total | Pass Rate | Wilson 95% CI | Mean Accuracy | Mean Steps | Deduction | Abduction | Induction |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `static_no_curriculum` | 26 / 30 | 0.866667 | [0.703187, 0.946903] | 0.987879 | 4.3333 | 10/10 (1.0) | 10/10 (1.0) | 6/10 (0.6, CI [0.312674, 0.83182]) |
| `random_task_curriculum` | 26 / 30 | 0.866667 | [0.703187, 0.946903] | 0.987879 | 4.3333 | 10/10 (1.0) | 10/10 (1.0) | 6/10 (0.6, CI [0.312674, 0.83182]) |
| `azr_zpd_ratchet` | 26 / 30 | 0.866667 | [0.703187, 0.946903] | 0.987879 | 4.3333 | 10/10 (1.0) | 10/10 (1.0) | 6/10 (0.6, CI [0.312674, 0.83182]) |

### Paired Comparisons

| Comparison | `n_pairs` | Baseline-Only Pass | Treatment-Only Pass | McNemar Exact `p` | Accuracy Diff Mean | Sign-Flip Permutation `p` (10,000 MC) |
| --- | --- | --- | --- | --- | --- | --- |
| `azr_vs_static` | 30 | 0 | 0 | 1.0 | 0.0 | 1.0 |
| `azr_vs_random` | 30 | 0 | 0 | 1.0 | 0.0 | 1.0 |

### `azr_zpd_ratchet` Generation Trajectory (`generation 0..4`)

| Generation | Tasks Proposed | Tasks Solved | Solve Rate | Mean Difficulty | Mean Reward | Capsules Archived |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 6 | 4 | 0.666667 | 1.0 | 0.666667 | 0 |
| 1 | 6 | 4 | 0.666667 | 1.0 | 0.734848 | 0 |
| 2 | 6 | 5 | 0.833333 | 1.0 | 0.901515 | 1 |
| 3 | 6 | 4 | 0.666667 | 2.0 | 0.666667 | 0 |
| 4 | 6 | 5 | 0.833333 | 2.0 | 0.909091 | 1 |

### Scientific Note

All three arms achieved identical held-out performance (26/30, `0.866667`), yielding `INCONCLUSIVE` (`mcnemar_exact_p = 1.0`, `sign_flip_permutation.p_value = 1.0`). While `azr_zpd_ratchet` ratcheted mean curriculum difficulty from `1.0` to `2.0` and archived 2 invention capsules across generations 2 and 4, `CEGISSynthesizer(max_depth=4)` solves 10/10 deduction, 10/10 abduction, and 6/10 induction tasks regardless of curriculum, while the remaining 4/10 induction tasks exceed single-pass depth-4 synthesis.
