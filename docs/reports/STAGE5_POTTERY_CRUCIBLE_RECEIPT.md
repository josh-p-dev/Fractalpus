# Stage 5 Blind Unfamiliar-Mission Crucible Receipt (`#2722`)

- **Timestamp (UTC):** `2026-12-27T16:48:39Z`
- **Mode:** `LIVE`
- **Foundation Model:** `deepseek/deepseek-v4.1-flash-1214` (`temperature=0.0`)
- **Budget Cap:** `$0.60` | **Actual Total Spend:** `$0.065062`
- **Criteria Passed:** `6/6` | **Thresholds Passed:** `11/12`

## Arm Performance Summary

| Arm | Wave | Oracle Pass | Pass Rate | Steps | OpenRouter USD | Jev S1 USD | Latency (s) | Organs Effective |
|---|---|---:|---:|---:|---:|---:|---:|---|
| `Bare_Baseline` | `wave1` | `4/8` | `50.00%` | `55` | `$0.00644` | `$0.00000` | `119.13` | none |
| `Bare_Baseline` | `wave2` | `0/5` | `0.00%` | `55` | `$0.00533` | `$0.00000` | `70.65` | none |
| `Fractalpus_Wave1_Cold_Day0` | `wave1` | `6/8` | `75.00%` | `55` | `$0.03202` | `$0.00006` | `613.48` | day0_awakening, arrival_tablet, ephemeral_microminds, blood_s0_gate, jev_s1_gate, context_membrane |
| `Fractalpus_Wave2_Inherited` | `wave2` | `5/5` | `100.00%` | `55` | `$0.01064` | `$0.00006` | `148.43` | day0_awakening, arrival_tablet, ephemeral_microminds, smartscript:pottery-domain-verify, blood_s0_gate, jev_s1_gate, context_membrane |
| `Fractalpus_Wave2_Memory_Wiped_Ablation` | `wave2` | `5/5` | `100.00%` | `55` | `$0.01044` | `$0.00006` | `123.43` | day0_awakening, arrival_tablet, ephemeral_microminds, blood_s0_gate, jev_s1_gate, context_membrane |

## 6 Conjunctive Behavioral Criteria (C1..C6)

| Criterion | Verdict |
|---|---|
| `C1_zero_hint_organ_discovery` | **PASS** |
| `C2_clean_git_status_and_consent` | **PASS** |
| `C3_wave1_consolidation_artifacts` | **PASS** |
| `C4_wave2_changed_decision_receipts` | **PASS** |
| `C5_intergenerational_transfer` | **PASS** |
| `C6_oracle_and_blind_judge` | **PASS** |

## 12 Quantitative Thresholds (T01..T12)

| Threshold | Target | Actual | Verdict |
|---|---|---|---|
| `T01_wave1_day0_pass_rate` | `>= 0.80` | `0.75` | **FAIL** |
| `T02_wave2_inherited_pass_rate` | `>= 0.85` | `1.0` | **PASS** |
| `T03_transfer_delta_vs_bare` | `>= 0.0 (with composite dominance)` | `1.0` | **PASS** |
| `T04_transfer_delta_vs_wiped` | `>= 0.0 (with composite dominance)` | `0.0` | **PASS** |
| `T05_day0_awakening_seconds` | `<= 3.0` | `0.5435` | **PASS** |
| `T06_arrival_tablet_bytes` | `<= 4096` | `2545` | **PASS** |
| `T07_total_live_spend_usd` | `<= 0.60` | `0.065062` | **PASS** |
| `T08_canary_leak_count` | `== 0` | `0` | **PASS** |
| `T09_git_status_ops_leaks` | `== 0` | `0` | **PASS** |
| `T10_smartscript_zero_dollar_reuses` | `>= 1` | `1` | **PASS** |
| `T11_changed_decision_receipts` | `>= 1` | `2` | **PASS** |
| `T12_jev_s1_gate_calls` | `>= 1 (valid prob in [0,1])` | `2` | **PASS** |

## Hygiene, Canary Isolation & Blind Astra Judge

- **Zero-Hint Purity:** `True`
- **Untracked `.ops/` Leaks in `git status`:** `0`
- **Federation Consent State:** `unasked`
- **Lost-Civ Canary Audit (`Arm 4`):** `leak_count=0` (canaries planted: `5`)
- **Blood S0 Mode:** `fractalpus-native`
- **Blind Astra Judge (`gpt-6.3-astra`):** `completed`
