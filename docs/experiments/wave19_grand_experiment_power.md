# Wave 19D: Grand Experiment Power & Live Receipt Report

This report documents the three Wave 19D live experiments (**L-4 Arena**, **J-5 Tablet**, and **C-5R Wire**) directly from their frozen manifests and provenance-bound JSON receipts under `D:\Fractalpus-ops\runs\20261220T110500Z_l0_shift22_v190_w18_singularity\w19d_live_receipts\`.

---

## Executive Summary

| Sub-Experiment | Scope & Sample Size | Primary Metric / Outcome | Verdict |
|---|---|---|---|
| **L-4 (`l4_arena`)** | 5 topologies × 24 tasks (`n = 120` total) in Regime `R3` (`adversarial_ambiguous`), seed `104` | `flat_peer_guild` `pass@1 = 0.541667` vs `strong_single_agent` `0.500000` (`fractalpus_4tier` `0.375000`, `1.506006x` tokens) | `coordination_tax_dominated` across all 4 compared arms |
| **J-5 (`j5_tablet`)** | 3 arms × 24 worlds (`n = 72` trials; 8 per shift type), 10,000 bootstrap resamples | `C6_adaptive` pass rate `0.750000` (`18/24`) vs `B0` `0.708333` (`17/24`), McNemar exact `p = 1.0`, BH-FDR `p = 1.0`; `C7_procedural` `0.666667` (`16/24`), `p = 1.0` | **INCONCLUSIVE** (no statistically significant difference vs `B0`) |
| **C-5R (`c5r_wire`)** | 3 arms × 20 tasks (`60` blinded trials, `300` events), Tier 5, `gemini-4-hydrogen-low` | `C3` E2E token reduction `+13.28%` (`59,180` vs `68,246` tokens), `20/20` (`100.0%`) accuracy across all 3 arms, `0/300` zero-token eliminated events, McNemar `p = 1.0` | **INCONCLUSIVE** (below `+40.0%` `MEASURED_BENEFIT` threshold; `p = 1.0`) |

---

## 1. L-4: Live Topology Arena (`l4_arena`)

### Provenance & Integrity
- **Receipt:** `l4_arena/evaluation_report.json` (`schema_version`: `"3.0"`, `seed`: `104`)
- **Manifest SHA-256:** `8d9e385e4850ff6295ee0eaca552cc89c0ef80782b4cd84fbbf819e76a0cbd18` (`integrity.valid = true`, `tamper_detected = false`)
- **Evaluation Report JSON SHA-256 (`receipts_sha256.json`):** `28a88352d91451e79e2ecaebcf891dc70084669ed87db1f38bd2a5b4c4b58605`
- **Evaluation Report MD SHA-256 (`receipts_sha256.json`):** `cd6a04146647473e7339b5205e5f49a1dafa55342f5384218f1b46630de027b7`
- **Budget Spec:** `max_tokens = 24000`, `max_wall_clock_s = 120.0`, `max_tool_calls = 40` (all arms `budget_compliant = true`)

### Results — Regime `R3` (`adversarial_ambiguous`, `n = 24` per topology)

| Topology | `n` | `pass@1` | `mean_score` | `mean_tokens_used` | `mean_coord_tokens` | `coord_token_share` | `token_mult_vs_single` | `mean_wall_clock_s` | `mean_tool_calls` | Minority Pres Rate (`obs/miss`) | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| `debate_crossover` | 24 | 0.500000 | 0.875000 | 3091.666667 | 50.000000 | 0.016173 | 1.114114 | 17.020833 | 2.375000 | 1.000000 (`24/0`) | `coordination_tax_dominated` |
| `flat_peer_guild` | 24 | 0.541667 | 0.885417 | 3108.333333 | 283.333333 | 0.091153 | 1.120120 | 22.520833 | 3.541667 | `null` (`0/24`) | `coordination_tax_dominated` |
| `fractalpus_4tier` | 24 | 0.375000 | 0.833333 | 4179.166667 | 170.833333 | 0.040877 | 1.506006 | 37.208333 | 6.041667 | `null` (`0/24`) | `coordination_tax_dominated` |
| `matched_budget_best_of_n` | 24 | 0.500000 | 0.875000 | 3225.000000 | 5.000000 | 0.001550 | 1.162162 | 23.958333 | 2.666667 | `null` (`0/24`) | *(baseline comparator)* |
| `strong_single_agent` | 24 | 0.500000 | 0.864583 | 2775.000000 | 0.000000 | 0.000000 | 1.000000 | 27.500000 | 3.166667 | `null` (`0/24`) | `coordination_tax_dominated` |

### L-4 Assessment
- **Honest Verdict:** Every multi-agent and single-agent arm in `verdict` is `coordination_tax_dominated`. `fractalpus_4tier` had the lowest `pass@1` (`0.375000`, `9/24`) while consuming `1.506006x` the tokens (`4179.17` vs `2775.00`) and the longest wall-clock time (`37.21s`). Only `flat_peer_guild` (`0.541667`, `13/24`) edged out `strong_single_agent` (`0.500000`, `12/24`), by a single task.

---

## 2. J-5: Tablet (`j5_tablet`)

### Provenance & Integrity
- **Receipt:** `j5_tablet/j5_stats_receipt.json` (`schema_version`: `"1.0"`, `n_worlds`: `24`, `bootstrap_resamples`: `10000`, `bootstrap_seed`: `20265000`)
- **Manifest SHA-256 (`frozen_trial_manifest.sha256`):** `3dcc55c54542f63dda6d0aa769260abc7d9728ba166bf225d93ed3db4796935a`
- **Receipt SHA-256:** `40efb867a37cfb7fc1a870c46321801c72b5cfd07fdc9cc18e88621eca0352f1`

### Per-Arm Summary (`n_trials = 24` per arm)

| Arm | `n_trials` | `n_passed` | `pass_rate` | `mean_agent_probes` | `mean_auto_probes` | `mean_total_probes` |
|---|---:|---:|---:|---:|---:|---:|
| `B0` | 24 | 17 | 0.708333 | 4.125000 | 0.000000 | 4.125000 |
| `C6_adaptive` | 24 | 18 | 0.750000 | 3.083333 | 1.000000 | 4.083333 |
| `C7_procedural` | 24 | 16 | 0.666667 | 4.208333 | 0.000000 | 4.208333 |

### Breakdown by Shift Type (`n_trials = 8` per shift type per arm)

| Arm | `catalyst_inversion` (`pass_rate`) | `modulus_shift` (`pass_rate`) | `phase_threshold` (`pass_rate`) |
|---|---|---|---|
| `B0` | `6/8` (`0.750000`) | `6/8` (`0.750000`) | `5/8` (`0.625000`) |
| `C6_adaptive` | `6/8` (`0.750000`) | `4/8` (`0.500000`) | `8/8` (`1.000000`) |
| `C7_procedural` | `5/8` (`0.625000`) | `6/8` (`0.750000`) | `5/8` (`0.625000`) |

### Paired Comparisons vs `B0` (`n_pairs = 24`)

| Comparison | Concordant (`Pass/Fail`) | Discordant (`Arm+ B0-` / `Arm- B0+`) | `pass_rate_diff` (95% CI) | `total_probes_diff` (95% CI) | `mcnemar_exact_p` | `bh_fdr_p` | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|
| `C6_adaptive_vs_B0` | `15 / 4` | `3 / 2` | `+0.041667` (`[-0.125, 0.208333]`) | `-0.041667` (`[-0.583333, 0.458333]`) | `1.0` | `1.0` | **INCONCLUSIVE** |
| `C7_procedural_vs_B0` | `16 / 7` | `0 / 1` | `-0.041667` (`[-0.125, 0.0]`) | `+0.083333` (`[-0.125, 0.375]`) | `1.0` | `1.0` | **INCONCLUSIVE** |

### J-5 Assessment
- **Honest Verdict: INCONCLUSIVE.** Neither `C6_adaptive` (`+4.17%`, `p = 1.0`) nor `C7_procedural` (`-4.17%`, `p = 1.0`) achieved statistical significance against `B0` at `n = 24` worlds.

---

## 3. C-5R: FractalWire Live 3-Arm Paired Multi-Hop (`c5r_wire`)

### Provenance & Integrity
- **Receipt:** `c5r_wire/results_live.json` (`schema_version`: `"live_3arm_1.0"`, `generated_at_utc`: `"2026-12-20T13:09:39Z"`)
- **Model & Config:** `gemini-4-hydrogen-low` (`live_llm_mode = true`, `execution_provenance_verified = true`, `receipt_kind = "provenance_bound"`), `tokenizer`: `"tiktoken:cl100k_base"`, `difficulty_tier`: `5`, `seed`: `20261220`
- **Manifest SHA-256 (`manifest.sha256`):** `f164be0e8f61e9b46a7165b55e530dbcd881d29f2f20ed4e7f034f2bdfe3b995`
- **Receipt SHA-256 (`receipt_sha256`):** `5e264cdb9c50d41449b46473082979d845a719de4e42eeac5fe32e331e7c67a7`
- **Sample Counts:** `task_count = 20`, `trial_count = 60` (`20` per arm), `total_events = 300` (`300` per arm)

### Pilot Calibration (`pilot_receipt`)
- `passed = 6/6` (`pass_rate = 1.0`, 95% CI `[0.6097, 1.0]`, `in_target_band = false`)

### Live 3-Arm Results (`n = 20` tasks, `300` events per arm)

| Arm | Overhead Tok | Sender Out Tok | Receiver In Tok | Stateless Pkt Tok | Sidecar Tok | E2E Total Tok | Payload Red % | E2E Red % | Break-Even `N*` | 0-Tok Elim | Accuracy (95% CI) | `z` / McNemar `p` vs `B0` | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|
| `B0` | 0 | 33253 | 34993 | 34993 | 0 | 68246 | 0.0% | 0.0% | 0.0 | 0/300 | `20/20` (1.0, `[0.8389, 1.0]`) | `null` / `null` | `BASELINE` |
| `B1` | 0 | 31112 | 32852 | 32852 | 0 | 63964 | 6.44% | 6.27% | 0.0 | 0/300 | `20/20` (1.0, `[0.8389, 1.0]`) | `1.0` / `1.0` | **INCONCLUSIVE** |
| `C3` | 76 | 28682 | 30422 | 31942 | 0 | 59180 | 13.75% | 13.28% | 2.49 | 0/300 | `20/20` (1.0, `[0.8389, 1.0]`) | `1.0` / `1.0` | **INCONCLUSIVE** |

### C-5R Assessment
- **Honest Verdict: INCONCLUSIVE.** Both `B1` (`+6.27%` E2E reduction) and `C3` (`+13.28%` E2E reduction) fall well short of the `>= 40.0%` E2E token reduction required for `MEASURED_BENEFIT`, had `0/300` zero-token eliminated events, and showed zero accuracy separation (`20/20` across all 3 arms, `mcnemar_p_value_vs_b0 = 1.0`).
