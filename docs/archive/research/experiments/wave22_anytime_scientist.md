# Wave 22-B: AnytimeScientist Sequential Testing & Closed-Loop Mutation Report

## 1. Experimental Setup

- **Implementation**: Pure Python 3.10+ standard library (`fractalpus.anytime_scientist`), `python -I` compatible.
- **Benchmark Script**: `benchmarks/anytime_scientist_w22b.py`
- **Command**:
  ```bash
  python -I benchmarks/anytime_scientist_w22b.py
  ```
- **Exit Code**: `0` (`status: "PASS"`)
- **Part A (Adversarial Optional-Stopping Calibration)**:
  - `n_null_streams = 1000` peeking at every step `t = 1..200` under $H_0$.
  - `n_ebh_trials = 100` concurrent `M = 10`-arm `StoppedEBHController` trials.
- **Part B (Closed-Loop `EVOLVE-BLOCK` `PolicySurface` Mutations)**:
  - Split-isolation verification via `verify_split_isolation`.
  - Three `PolicySurface` mutation arms (`watch_backoff:mutant_pos`, `budget_pacing:mutant_regressing`, `gear_hysteresis:mutant_ceiling`) plus strict `null`-coercion rejection check.

## 2. Part A: Adversarial Optional-Stopping Calibration

| Metric | Value | Threshold | Status |
| :--- | :--- | :--- | :--- |
| Empirical Type-I Error (`1000` null streams, `t=1..200`) | `0.023` | `<= 0.05` | `PASS` |
| Empirical `se-BH` FDR (`100` trials, `M=10` arms) | `0.0` | `<= 0.05` | `PASS` |

Continuous peeking at every step `t = 1..200` remains well below the `0.05` Type-I error bound, and `StoppedEBHController` achieves `0.0` empirical FDR across `100` 10-arm trials.

## 3. Part B: Closed-Loop `PolicySurface` Mutation Receipts

| Arm / Check | Verdict / Result | Key Observed Metrics |
| :--- | :--- | :--- |
| `verify_split_isolation` | `True` | Split isolation verified |
| `watch_backoff:mutant_pos` | `CONFIRMED` | `e_value = 23.4702`, `cs_low = 0.01288` |
| `budget_pacing:mutant_regressing` | `GRAVEYARDED` | `steps_executed = 10/100` (`< 50%`), `graveyard_entries = 1` |
| `gear_hysteresis:mutant_ceiling` | `CEILING_ABORT` | `steps_executed = 5/100` (`< 50%`) |
| `null_coercion_blocked` | `True` | Zero `null`-to-`0.0` coercions |

## 4. Honesty Ladder

| Stage | Status | Evidence / Receipt |
| :--- | :--- | :--- |
| **Intended** | Complete | Anytime-valid ONS betting e-process, MEL-OPE CS, `se-BH` online FDR, and closed-loop `PolicySurface` mutation evaluation. |
| **Implemented** | Complete | `fractalpus/anytime_scientist.py`, `fractalpus/experiment_scientist.py` wiring, `benchmarks/anytime_scientist_w22b.py`, and docs. |
| **Tested** | Complete | `python -I benchmarks/anytime_scientist_w22b.py` exited `0` (`status: "PASS"`, Part A Type-I `0.023`, FDR `0.0`, Part B all assertions passed). |
| **Merged** | Pending | On feature branch `feat/w22b-anytime-scientist` awaiting PR review and merge. |
| **Verified Live** | Pending | Post-merge live verification pending. |
