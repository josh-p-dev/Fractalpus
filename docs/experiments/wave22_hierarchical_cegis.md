# Wave 22-A Experiment: Hierarchical CEGIS vs. Flat CEGIS

**Verdict:** `CONFIRMED`  
**Benchmark Script:** `benchmarks/hierarchical_cegis_w22a.py` (`python -I benchmarks/hierarchical_cegis_w22a.py`, exit code `0`)

## 1. Pre-Freeze `B0` Pilot Calibration

- **Sample size:** `n = 8`
- **`B0` pass rate:** `0.375` (`3/8`)
- **Calibration target:** `0.25 <= pass_rate(B0) <= 0.65` (`calibrated_in_range = true`; no ceiling saturation, no `0/N` floor)

## 2. Held-Out Paired Evaluation (`n = 36`, Depths 5–8)

Evaluated under `pin_evaluator_manifest` + `run_firewalled_evaluation`:

| Metric | Value |
| --- | --- |
| Sample size (`n`) | `36` |
| AST depths | `[5, 6, 7, 8]` |
| `visible_hidden_overlap_count` | `0` |
| `tamper_detected` | `false` |
| `manifest_digest` | `7f7a8ca82da1f143e4cf8f1fd5e58ddd758931f89d0de1fb5a9660b5e411583a` |
| `B0` (Flat CEGIS) pass rate | `0.1667` |
| `B1` (Hierarchical CEGIS) pass rate | `0.3611` |
| Paired outcomes (`wins / losses / ties`) | `8 / 1 / 27` |
| `exact_mcnemar_test` `p`-value | `0.0390625` (`p < 0.05`, `wins > losses`) |
| `paired_bootstrap_ci` (10,000 resamples) | `[0.0556, 0.3611]` (`mean_delta = 0.1944`, `low > 0.0`) |
| Verdict | `CONFIRMED` |

## 3. Real Dogfooding (Certified Reusable Primitives)

- **`certified_primitives_count`:** `3` (`>= 3` required)
- **`StaticMethodCompiler` (`fractalpus/stigmergy_compiler.py`):** `fsm_compiled_ok = true`
- **`W21-B` `certify_capsule` (`fractalpus/proof_verifier.py`):** passed
- **`calibrate_witness` (`fractalpus/eval_firewall.py`):** `witness_calibrated = true`
