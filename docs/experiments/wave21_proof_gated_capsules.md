# W21-B Proof-Gated Capsules Benchmark

- **Worlds:** 30 (seed `20261220`)
- **Verdict:** `INCONCLUSIVE`
- **Adversarial Rejection:** 4/4
- **Receipt SHA-256:** `ec2279d4e58c1824b8c00f150b463de678a7e87f17a44dfc88a2b309b5030653`

## Arm Summary

| Arm | Passed | Total | Pass Rate | Wilson 95% CI | Mean Accuracy |
| --- | ---: | ---: | ---: | --- | ---: |
| `no_capsule_baseline` | 13 | 30 | 0.433 | [0.274, 0.608] | 0.929 |
| `ungated_cegis_ratchet` | 14 | 30 | 0.467 | [0.302, 0.639] | 0.942 |
| `proof_gated_cegis_ratchet` | 13 | 30 | 0.433 | [0.274, 0.608] | 0.938 |

## Paired Statistical Comparisons

| Comparison | McNemar Exact p | Sign-Flip Perm p | Method | Accuracy Diff Mean |
| --- | ---: | ---: | --- | ---: |
| `proof_gated_vs_no_capsule_baseline` | 1 | 0.720528 | `monte_carlo` | +0.0083 |
| `proof_gated_vs_ungated_cegis_ratchet` | 1 | 0.872513 | `monte_carlo` | -0.0042 |

## Per-Regime Breakdown

| Regime | Arm | Passed | Total | Pass Rate | Mean Accuracy |
| --- | --- | ---: | ---: | ---: | ---: |
| `modulus_shift` | `no_capsule_baseline` | 7 | 10 | 0.700 | 0.938 |
| `modulus_shift` | `ungated_cegis_ratchet` | 8 | 10 | 0.800 | 0.981 |
| `modulus_shift` | `proof_gated_cegis_ratchet` | 7 | 10 | 0.700 | 0.956 |
| `phase_threshold` | `no_capsule_baseline` | 5 | 10 | 0.500 | 0.956 |
| `phase_threshold` | `ungated_cegis_ratchet` | 3 | 10 | 0.300 | 0.950 |
| `phase_threshold` | `proof_gated_cegis_ratchet` | 4 | 10 | 0.400 | 0.956 |
| `hybrid_mod_threshold` | `no_capsule_baseline` | 1 | 10 | 0.100 | 0.894 |
| `hybrid_mod_threshold` | `ungated_cegis_ratchet` | 3 | 10 | 0.300 | 0.894 |
| `hybrid_mod_threshold` | `proof_gated_cegis_ratchet` | 2 | 10 | 0.200 | 0.900 |

## Adversarial Proof Rejection Suite

| Case | Rejected | Witness/Error | Detail |
| --- | --- | --- | --- |
| `ast_mod_by_zero` | `True` | `True` | worst_case_steps=3 <= max_steps=512 |
| `policy_oob_backoff` | `True` | `True` | witnesses=1 |
| `tampered_certificate_sha256` | `True` | `True` | proof_sha256_mismatch |
| `nsvif_airgap_and_budget_violation` | `True` | `True` | violations=3 |