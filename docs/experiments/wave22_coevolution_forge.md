# Wave 22-D Experiment Report: Coevolution Forge (`benchmarks/coevolution_forge_w22d.py`)

## 1. Experiment Design

- **Target Benchmark:** `benchmarks/coevolution_forge_w22d.py`
- **Sample Size & Power:** `N = 30` seed-matched paired tasks (`alpha = 0.05`, effect size `d = 0.55`, `80%` statistical power).
- **Statistical Tests:** Two-sided paired evaluation using `exact_mcnemar_test` and `paired_bootstrap_ci` from `fractalpus.eval_firewall`.
- **Comparison:** Baseline (control) vs. Coevolution Forge (treatment) across identical task seeds.

## 2. Holdout Isolation Invariants

All benchmark runs must enforce strict evaluation firewall invariants:

- `visible_hidden_overlap_count == 0` (zero leakage between visible training/evolution tasks and hidden holdout evaluation tasks).
- `tamper_detected == False` (integrity of holdout suites and evaluation receipts verified).

## 3. Kill / Honesty Gate

The experiment outcome is governed by a strict pre-registered gate:

- **`CONFIRMED`** **ONLY** if ALL of the following hold:
  1. `p < 0.05` (two-sided `exact_mcnemar_test`)
  2. `delta_pass >= +0.05` (treatment pass-rate improvement over baseline)
  3. Zero verifier collapse (`>= 2` consecutive generations of verifier collapse)
- **`INCONCLUSIVE` or `REJECTED`** otherwise.

## 4. Results

Rerun using real `forge.evaluate_holdout(tasks)` evaluation (replacing the prior synthetic `task_score < forge_result.holdout_pass_rate` proxy).

- **Command:** `python -I benchmarks/coevolution_forge_w22d.py` -> `exit=0`
- **Seed / Tasks:** `seed: 20261220`, `n_tasks: 30`
- **Baseline:** `AutocurriculumEngine(static AdversarialTestVerifier)`, `passed: 26/30` (`pass_rate: 0.866667`)
- **Treatment:** `CoevolutionForge`, `status: "killed_verifier_collapse"`, `consecutive_verifier_collapse: true`, `generations_run: 4`, `holdout_pass_rate: 0.333333`, `paired_pass_rate: 0.566667`, `passed: 17/30`, `best_solver_id: "solver-0"`, `best_verifier_id: "verifier-0"`
- **Paired Stats:** `delta_pass: -0.3`, `wins: 0`, `losses: 9`, `exact_mcnemar_p: 0.003906`, `paired_bootstrap_ci: [-0.4666666666666667, -0.13333333333333333]` (`mean_delta: -0.3`, `n_resamples: 2000`, `alpha: 0.05`, `seed: 20261220`)
- **Firewall Receipt:** `holdout_manifest_sha256: 6c5f90b1ab6ff529fbc8b76a0ba81dedec64da49c86596774de42308f10ee6ba`, `tamper_detected: false`, `visible_hidden_overlap_count: 0`
- **Verdict:** **`REJECTED`** (`failure_forensics`: `verifier_collapse_detected(consecutive=True, status=killed_verifier_collapse)`, `delta_pass=-0.3000 < +0.05`)
- **Checks:** `python -m py_compile benchmarks/coevolution_forge_w22d.py` (`exit=0`), `python -I scripts/check_public_hygiene.py` (`PASS`, `exit=0`, `502` files scanned)

### Per-Generation Receipts

| Gen | `solver_pass_rate` | `adversarial_kill_rate` | `verifier_collapsed` | `causal_replays_used` | `proof_verified_count` |
| --- | --- | --- | --- | --- | --- |
| 0 | `0.0` | `0.0` | `true` | `32` | `32` |
| 1 | `0.5` | `0.0` | `false` | `32` | `32` |
| 2 | `0.0` | `0.0` | `true` | `32` | `32` |
| 3 | `0.0` | `0.0` | `true` | `32` | `32` |
