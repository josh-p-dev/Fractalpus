# H4/J6 Invention Transfer Benchmark

- **Worlds:** 30 (seed `20261220`)
- **Verdict:** `INCONCLUSIVE`
- **Receipt SHA-256:** `402176340f3fddcfb584c7e67266b9abd61622fc23ac5e4e7c0d607817ad2478`

## Arm Summary

| Arm | Passed | Total | Pass Rate | Wilson 95% CI | Mean Accuracy |
| --- | ---: | ---: | ---: | --- | ---: |
| `no_capsule_baseline` | 13 | 30 | 0.433 | [0.274, 0.608] | 0.929 |
| `prompt_only_archive` | 13 | 30 | 0.433 | [0.274, 0.608] | 0.929 |
| `cegis_capsule_ratchet` | 14 | 30 | 0.467 | [0.302, 0.639] | 0.948 |

## Paired Statistical Comparisons

| Comparison | McNemar Exact p | Sign-Flip Perm p | Method | Accuracy Diff Mean |
| --- | ---: | ---: | --- | ---: |
| `cegis_vs_no_capsule_baseline` | 1 | 0.371263 | `monte_carlo` | +0.0187 |
| `cegis_vs_prompt_only_archive` | 1 | 0.371263 | `monte_carlo` | +0.0187 |

## Per-Regime Breakdown

### `modulus_shift`
- `no_capsule_baseline`: 7/10 (0.700), mean_acc=0.938
- `prompt_only_archive`: 7/10 (0.700), mean_acc=0.938
- `cegis_capsule_ratchet`: 8/10 (0.800), mean_acc=0.981

### `phase_threshold`
- `no_capsule_baseline`: 5/10 (0.500), mean_acc=0.956
- `prompt_only_archive`: 5/10 (0.500), mean_acc=0.956
- `cegis_capsule_ratchet`: 3/10 (0.300), mean_acc=0.950

### `hybrid_mod_threshold`
- `no_capsule_baseline`: 1/10 (0.100), mean_acc=0.894
- `prompt_only_archive`: 1/10 (0.100), mean_acc=0.894
- `cegis_capsule_ratchet`: 3/10 (0.300), mean_acc=0.912
