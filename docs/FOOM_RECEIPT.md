⠀⠀⠀⠀⠀⠀⣠⣴⣶⣿⣿⣶⣦⣄⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⣸⣿⣿⣿⣿⣿⣿⣿⣿⣇⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⣿⣿⡏⢁⣿⣿⡈⢹⣿⣿⠀⠀⠀⠀⠀
⠀⠀⢀⣠⣴⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣦⣄⡀⠀⠀
⠘⠿⠛⣁⣴⠟⢡⣿⠋⣿⣿⠙⣿⡌⠻⣦⣈⠛⠿⠃
⠀⠻⠿⠛⢁⣴⠟⠁⣰⠏⠹⣆⠈⠻⣦⡈⠛⠿⠟⠀
⠀⠀⠀⠀⠈⠁⠀⠘⠋⠀⠀⠙⠃⠀⠈⠁⠀⠀⠀⠀
             F O O M

# FOOM / Rev-56

HEAD 483c32fd7c742b216883565012b1a355d72a3f07 · First-parent baseline before cutoff 97b1298d377794a894584da1e114c567b746ee88

## Executive Honest Scoreboard

| Measure | Result | Evidence |
|---|---|---|
| Commits since 2026-12-24T00:00:00Z | 367 | Git log · reachable commits including merges |
| Releases | PENDING / NOT YET MEASURED | Supplied non-draft tags |
| Blood crates | 24 | Native workspace members with package.blood, excluding the toolchain |
| Blood LOC | 178769 (Δ +178769) | Physical lines including tests, blanks and comments |
| Python LOC | 820123 (Δ +450504) | Physical lines including tests, blanks and comments |
| Blood minus Python LOC | -641354 | HEAD · all tracked regular files |
| CI wall-time · before → after | PENDING / NOT YET MEASURED | ci_wall_time_seconds |
| Hook latency · before → after | PENDING / NOT YET MEASURED | hook_latency_ms |
| Blood bench | PENDING / NOT YET MEASURED | Whole benchmark run |
| #368 · 24-cluster Holdout · 5-Arm verdict | PENDING / NOT YET MEASURED | Crucible · measured 24-cluster holdout runs only |
| #368 · 12-Cluster Train Split (Live Exploratory) | TRAIN_EXPLORATORY_ONLY · 12 clusters · 5 arms | Train (Live-Verified Exploratory) · Holdout (12-Cluster Cryptographically Sealed — Ready) |
| Axis-C consumer gate | PENDING / NOT YET MEASURED | Crucible · passed |

## Scientific FOOM 5-Arm Crucible

**Split Status:** Train (Live-Verified Exploratory) · Holdout (12-Cluster Cryptographically Sealed — Ready)  
Model: deepseek/deepseek-v4.1-flash-1214 · LIVE · Holdout seal SHA-256: 7b86f55c82eadee1… · Train status: TRAIN_EXPLORATORY_ONLY

### 5-Arm Summary
| Arm | Label | Pass Rate | Pass / Total | Total Tokens | Total USD | Mean Latency (ms) |
|---|---|---|---|---|---|---|
| A | G0->G0 | 25.0% | 3/12 | 88,701 | $0.0087 | 20,089 ms |
| B | G2->G0 | 33.3% | 4/12 | 92,291 | $0.0093 | 19,082 ms |
| C | G2-reverted->G0 | 33.3% | 4/12 | 95,378 | $0.0085 | 20,944 ms |
| D | G0+transplanted->G0 | 33.3% | 4/12 | 89,409 | $0.0085 | 20,915 ms |
| E | G0 Best-of-N->G0 | 25.0% | 3/12 | 104,776 | $0.0095 | 22,609 ms |

### Clustered Contrasts & E-Values
| Contrast | E-Value | Mean | 95% CI | vs e = 20 Threshold |
|---|---|---|---|---|
| B-A | 1.00 | +0.083 | [+0.000, +0.250] | BELOW THRESHOLD (e < 20) |
| B-E | 1.00 | +0.083 | [+0.000, +0.250] | BELOW THRESHOLD (e < 20) |
| B-C | 1.00 | +0.000 | [-0.250, +0.250] | BELOW THRESHOLD (e < 20) |
| D-A | 0.10 | +0.083 | [-0.167, +0.333] | BELOW THRESHOLD (e < 20) |

### Per-Pillar Breakdown
| Pillar | Arm A | Arm B | Arm C | Arm D | Arm E |
|---|---|---|---|---|---|
| Pillar A: Unfamiliar OSS | 0/4 | 0/4 | 1/4 | 1/4 | 0/4 |
| Pillar B: Hidden-Mechanism World | 0/4 | 1/4 | 1/4 | 1/4 | 0/4 |
| Pillar C: Astra Counterexample Trap | 3/4 | 3/4 | 2/4 | 2/4 | 3/4 |

### Organ & Cost Receipts
| Metric | Value |
|---|---|
| OpenRouter calls | 72 |
| Jev 1.16.0 calls | 24 |
| Blood S0 calls | 24 |
| Astra Judge status | unavailable |
| Canary audit | CLEAN |
| Audited attempts | 72 |
| Total USD | $0.0442 |

### Cluster Matrix
| ID | Split | Pillar | A | B | C | D | E |
|---|---|---|---|---|---|---|---|
| A02 | train | unfamiliar_oss | FAIL | FAIL | FAIL | FAIL | FAIL |
| A03 | train | unfamiliar_oss | FAIL | FAIL | FAIL | FAIL | FAIL |
| A06 | train | unfamiliar_oss | FAIL | FAIL | FAIL | PASS | FAIL |
| A07 | train | unfamiliar_oss | FAIL | FAIL | PASS | FAIL | FAIL |
| B02 | train | hidden_mechanism_world | FAIL | FAIL | FAIL | FAIL | FAIL |
| B03 | train | hidden_mechanism_world | FAIL | FAIL | FAIL | FAIL | FAIL |
| B06 | train | hidden_mechanism_world | FAIL | PASS | PASS | PASS | FAIL |
| B07 | train | hidden_mechanism_world | FAIL | FAIL | FAIL | FAIL | FAIL |
| C01 | train | astra_counterexample_trap | FAIL | FAIL | FAIL | FAIL | FAIL |
| C05 | train | astra_counterexample_trap | PASS | PASS | PASS | PASS | PASS |
| C06 | train | astra_counterexample_trap | PASS | PASS | PASS | PASS | PASS |
| C08 | train | astra_counterexample_trap | PASS | PASS | FAIL | FAIL | PASS |

## Caught Ourselves Lying & Fixed It

- Reported v3.9.4 hook brick → 3-Layer Anti-Brick Shield. CHANGELOG.md (3.9.6, #2485) records the first published fix. tests/test_hook_pure_stdlib_isolation.py checks isolation. Original incident receipt: PENDING / NOT YET MEASURED

- Reported Blind 3-Mind Council finding → fake-effective rows (inv=0/eff=120) and a 3-family e-value ceiling → 4-Gate DecisionEffectV1 & power preflight. scripts/run_gen0_vs_gen1_foom_pilot.py separates verification from effective trials and checks power before execution. Council attribution and reported Blood Counterfactual Constitution 0/100 tournament receipt: PENDING / NOT YET MEASURED

- Multi-pass Astra ping-pong → Rev 60 Law 1 (#2717) 1-Pass Shift-Left Astra cap & Hard Axis-C Crucible. scripts/axis_c_consumer_crucible.py fails closed. Commit daafa4bd (#2506) fixes findings. Reported v4.0.0 block before tag push: PENDING / NOT YET MEASURED

- Offline no-socket #368 runner → Real Live-LLM 5-Arm Crucible (scripts/run_live_368_foom_crucible.py) preserving split_seal.py 12/12 Holdout firewall & #365 canary wipe. Live 24-cluster Holdout receipt: PENDING / NOT YET MEASURED

## Reproduce

Run at the same commit with the native fractalpus binary on PATH. Append the same --releases-json, --blood-bench-json, --crucible-json, and --live-crucible-json inputs and any --git-since or --ascii-file override. Supplied receipts are self-reported.

`powershell -File scripts/reproduce_foom.ps1`

`bash scripts/reproduce_foom.sh`
