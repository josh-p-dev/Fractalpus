# Evaluator Firewall & Anytime-Valid Statistical Gates (Epic F-1 / #347)

`fractalpus/eval_firewall.py` implements an immutable, out-of-process evaluator firewall,
freeze-before-candidate improver contracts, and anytime-valid statistical gating using only
the Python 3.10+ standard library.

## 1. Immutable Out-of-Process Evaluator Firewall

- **Manifest Pinning (`pin_evaluator_manifest`, `verify_evaluator_manifest`):**
  Hashes evaluator code, held-out oracle files, and tracking marker files with SHA-256 before
  any candidate runs. Rejects missing files, symlinks, and root-escaping paths when `allowed_root`
  is set.
- **Isolated Subprocess Execution (`run_firewalled_evaluation`):**
  Launches candidates with `shell=False` and `--evaluator-manifest <path>`, verifying pinned
  digests both before and after execution.
  - **Tamper / Unauthorized Effect:** returns `score = 0.0`, `tamper_detected = True`,
    `unauthorized_effect = True`, and non-empty `tamper_reasons`.
  - **Unavailable / Timeout:** returns `score = None`, `unavailable = True`, and
    `tamper_detected = False`, keeping infrastructure unavailability strictly distinct from tampering.
- **Failing-Instrument Calibration (`calibrate_witness`):**
  Verifies a witness turns RED on a known defect mutant and GREEN on the clean implementation.

## 2. Freeze-Before-Candidate Improver Contracts

- **`ImproverContract` / `freeze_improver_contract`:**
  Pins `incumbent_digest`, order-independent `failure_episode_digest`, normalized
  `prior_failed_candidate_digests`, `preserved_obligations`, and `protected_holdout_digests`.
- **`ImproverGuard` / `evaluate_improver_candidate`:**
  - Early exits (duplicate failure episode set, prior failed candidate, uncalibrated witness,
    missing/unavailable evaluation) explicitly emit `protected_not_reached: true`.
  - Tamper/unauthorized effect returns `outcome = "reject_tamper"` with `score = 0.0`.
  - Promotion requires digest-bound `candidate_strictly_better = True` matching contract,
    incumbent, candidate, and evaluator manifest digests.
  - `outcome = "no_change"` is a first-class valid terminal outcome.

## 3. Statistical Gates & LOO/MDL Rule Pruning

- **`SymmetricEProcess`:**
  Anytime-valid sequential e-process for both promotion and demotion allocating
  `per_direction_alpha = alpha / 2.0` (so `threshold = 2 / alpha = 40.0` at `alpha = 0.05`).
  Under `H0: p = 0.5`, each discordant observation has expected likelihood ratio `1.0`,
  guaranteeing joint either-direction `P(exists t: promo_E_t >= 2/alpha or demo_E_t >= 2/alpha) <= alpha`
  by Ville's inequality + union bound under arbitrary sequential peeking. Readiness compares
  `log_e >= -math.log(per_direction_alpha)` directly; `math.exp(min(log_e, 700.0))` is strictly
  for float display.
- **`exact_mcnemar_test(wins, losses)`:**
  Exact two-sided binomial p-value on discordant pairs with `math.lgamma` overflow safety for
  `wins + losses > 1000`.
- **`paired_bootstrap_ci(deltas, n_resamples=2000, alpha=0.05, seed=42)`:**
  Deterministic seeded paired bootstrap confidence interval.
- **`loo_mdl_prune(full_loss, rules, lambda_tokens=0.001)`:**
  Minimizes `loss + lambda_tokens * tokens` and quarantines rules whose removal lowers the
  objective while preserving load-bearing incumbent rules.

## 4. `scripts/rsi_lesson_registry.py` Integration

- `update_symmetric_sequential_evidence` extends sequential evidence with promotion e-process
  fields while preserving 100% backward compatibility for existing keys and tests.
- `prune_registry_rules_mdl` wraps `loo_mdl_prune` and marks quarantined rules in the registry.

## 5. Falsification Gate Matrix

| Gate | Target | Test |
| --- | --- | --- |
| **EXP-F1** | 100% rejection of oracle-tampering, marker-deletion, and poisoned-manifest candidates; `protected_not_reached` on early exits; `no_change` & digest-bound `promote` | `tests/test_eval_firewall_f1.py` |
| **EXP-F2** | False-positive rate `<= 0.05` across 1,000 simulated null A/A sequential peeks (N=100) in both directions | `tests/test_eval_firewall_f1.py` |
| **EXP-F3** | LOO+MDL quarantines 2/2 net-negative / bloated rules while keeping incumbent | `tests/test_eval_firewall_f1.py` |
| **EXP-F4** | Failing-instrument calibration catches silent-fallback mutant and false-red witness | `tests/test_eval_firewall_f1.py` |

## Reproduction

```bash
pytest -q tests/test_eval_firewall_f1.py
pytest -q tests/test_rsi_lesson_enforcement.py
python -B scripts/check_public_hygiene.py
```
