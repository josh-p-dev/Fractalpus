⠀⠀⠀⠀⠀⠀⣠⣴⣶⣿⣿⣶⣦⣄⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⣸⣿⣿⣿⣿⣿⣿⣿⣿⣇⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⣿⣿⡏⢁⣿⣿⡈⢹⣿⣿⠀⠀⠀⠀⠀
⠀⠀⢀⣠⣴⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣦⣄⡀⠀⠀
⠘⠿⠛⣁⣴⠟⢡⣿⠋⣿⣿⠙⣿⡌⠻⣦⣈⠛⠿⠃
⠀⠻⠿⠛⢁⣴⠟⠁⣰⠏⠹⣆⠈⠻⣦⡈⠛⠿⠟⠀
⠀⠀⠀⠀⠈⠁⠀⠘⠋⠀⠀⠙⠃⠀⠈⠁⠀⠀⠀⠀
             F O O M

# FOOM / Rev-56

HEAD 79025b1d2a8667fad9381b50ac449c5b8640772c · First-parent baseline before cutoff 97b1298d377794a894584da1e114c567b746ee88

## Executive Honest Scoreboard

| Measure | Result | Evidence |
|---|---|---|
| Commits since 2026-12-24T00:00:00Z | 446 | Git log · reachable commits including merges |
| Releases | 10 | Supplied non-draft tags · v5.0.0, v4.1.0, v4.0.0, v3.9.8, v3.9.4, v3.9.2, v3.9.1, v3.8.2, v3.8.1, v3.7.0 |
| Blood crates | 25 | Native workspace members with package.blood, excluding the toolchain |
| Blood LOC | 186031 (Δ +186031) | Physical lines including tests, blanks and comments |
| Python LOC | 953221 (Δ +583602) | Physical lines including tests, blanks and comments |
| Blood minus Python LOC | -767190 | HEAD · all tracked regular files |
| CI wall-time · before → after | PENDING / NOT YET MEASURED | ci_wall_time_seconds |
| Hook latency · before → after | 3,524.65 ms p50 (Python fallback baseline) → **1.12 ms p50** (warm IPC `hook_daemon` `fast_eval`, n=100; 2,037.09 ms p50 direct `fractalpus-native.exe`, n=20; measured under heavy Windows host load) | [Hook Latency Receipt (#4344)](#hook-latency-receipt-issue-4344) · `hook_latency_ms` |
| Blood bench | ok 20 of 20 · 20 crates | Whole benchmark run |
| #368 · 24-cluster Holdout · 5-Arm verdict | PENDING / NOT YET MEASURED | Crucible · measured 24-cluster holdout runs only |
| Axis-C consumer gate | PENDING / NOT YET MEASURED | Crucible · passed |

## Scientific FOOM 5-Arm Crucible

**Split Status:** Holdout (12-Cluster · 5-Arm Measured Run)  
Model: deepseek/deepseek-v4.1-flash-1214 · LIVE · Holdout seal SHA-256: 7b86f55c82eadee1… · Verdict: FALSIFIED

### 5-Arm Summary
| Arm | Label | Pass Rate | Pass / Total | Total Tokens | Total USD | Mean Latency (ms) |
|---|---|---|---|---|---|---|
| A | G0->G0 | 41.7% | 5/12 | 74,293 | $0.0075 | 22,554 ms |
| B | G2->G0 | 50.0% | 6/12 | 146,101 | $0.0162 | 39,018 ms |
| C | G2-reverted->G0 | 41.7% | 5/12 | 76,292 | $0.0072 | 21,390 ms |
| D | G0+transplanted->G0 | 66.7% | 8/12 | 119,862 | $0.0146 | 32,898 ms |
| E | G0 Best-of-N->G0 | 75.0% | 9/12 | 135,353 | $0.0129 | 38,086 ms |

### Clustered Contrasts & E-Values
| Contrast | E-Value | Mean | 95% CI | vs e = 20 Threshold |
|---|---|---|---|---|
| B-A | 0.61 | +0.083 | [-0.250, +0.417] | BELOW THRESHOLD (e < 20) |
| B-E | 1.00 | -0.250 | [-0.583, +0.083] | BELOW THRESHOLD (e < 20) |
| B-C | 0.60 | +0.083 | [-0.250, +0.417] | BELOW THRESHOLD (e < 20) |
| D-A | 2.13 | +0.250 | [-0.083, +0.583] | BELOW THRESHOLD (e < 20) |

### Per-Pillar Breakdown
| Pillar | Arm A | Arm B | Arm C | Arm D | Arm E |
|---|---|---|---|---|---|
| Pillar A: Unfamiliar OSS | 2/4 | 2/4 | 2/4 | 2/4 | 3/4 |
| Pillar B: Hidden-Mechanism World | 0/4 | 2/4 | 0/4 | 3/4 | 2/4 |
| Pillar C: Astra Counterexample Trap | 3/4 | 2/4 | 3/4 | 3/4 | 4/4 |

### Organ & Cost Receipts
| Metric | Value |
|---|---|
| OpenRouter calls | 85 |
| Jev 1.16.0 calls | 24 |
| Blood S0 calls | 24 |
| Astra Judge status | ok |
| Canary audit | CLEAN |
| Audited attempts | 72 |
| Total USD | $0.0582 |

### Cluster Matrix
| ID | Split | Pillar | A | B | C | D | E |
|---|---|---|---|---|---|---|---|
| A01 | holdout | unfamiliar_oss | PASS | FAIL | PASS | FAIL | PASS |
| A04 | holdout | unfamiliar_oss | FAIL | FAIL | FAIL | FAIL | FAIL |
| A05 | holdout | unfamiliar_oss | PASS | PASS | FAIL | PASS | PASS |
| A08 | holdout | unfamiliar_oss | FAIL | PASS | PASS | PASS | PASS |
| B01 | holdout | hidden_mechanism_world | FAIL | FAIL | FAIL | PASS | FAIL |
| B04 | holdout | hidden_mechanism_world | FAIL | PASS | FAIL | PASS | PASS |
| B05 | holdout | hidden_mechanism_world | FAIL | FAIL | FAIL | FAIL | PASS |
| B08 | holdout | hidden_mechanism_world | FAIL | PASS | FAIL | PASS | FAIL |
| C02 | holdout | astra_counterexample_trap | PASS | PASS | PASS | PASS | PASS |
| C03 | holdout | astra_counterexample_trap | FAIL | FAIL | PASS | FAIL | PASS |
| C04 | holdout | astra_counterexample_trap | PASS | PASS | PASS | PASS | PASS |
| C07 | holdout | astra_counterexample_trap | PASS | FAIL | FAIL | PASS | PASS |

## Caught Ourselves Lying & Fixed It

- Reported v3.9.4 hook brick → 3-Layer Anti-Brick Shield. CHANGELOG.md (3.9.6, #2485) records the first published fix. tests/test_hook_pure_stdlib_isolation.py checks isolation. Original incident receipt: PENDING / NOT YET MEASURED

- Reported Blind 3-Mind Council finding → fake-effective rows (inv=0/eff=120) and a 3-family e-value ceiling → 4-Gate DecisionEffectV1 & power preflight. scripts/run_gen0_vs_gen1_foom_pilot.py separates verification from effective trials and checks power before execution. Council attribution and reported Blood Counterfactual Constitution 0/100 tournament receipt: PENDING / NOT YET MEASURED

- Multi-pass Astra ping-pong → Rev 60 Law 1 (#2717) 1-Pass Shift-Left Astra cap & Hard Axis-C Crucible. scripts/axis_c_consumer_crucible.py fails closed. Commit daafa4bd (#2506) fixes findings. Reported v4.0.0 block before tag push: PENDING / NOT YET MEASURED

- Offline no-socket #368 evaluator → Real Live-LLM 5-Arm Crucible (scripts/run_live_368_foom_crucible.py) preserving split_seal.py 12/12 Holdout firewall & #365 canary wipe. Live 24-cluster Holdout receipt: PENDING / NOT YET MEASURED

## Hook Latency Receipt (Issue #4344)

Measured on `win32` (Python 3.13, concurrent heavy host load) for `pre-tool-use` payload `{"toolCall":{"name":"run_command","args":{"CommandLine":"git status"}}}`:

| Path | What Runs | n | min (ms) | p50 (ms) | p95 (ms) | max (ms) | Cold 1st (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| Warm IPC daemon (`fast_eval`) | Loopback TCP (`127.0.0.1`, `TCP_NODELAY`) + `hmac.compare_digest` token auth + in-daemon Bucket-A safety + cached SHA-256 attestation (`used_native_subprocess=false`) | 100 | 0.926 | **1.124** | 8.266 | 53.892 | — |
| Warm IPC daemon (`native_subprocess`) | Loopback TCP dispatching real `hooks.exe pre-tool-use` subprocess | 15 | 107.639 | 1040.899 | 2197.919 | 2232.900 | — |
| Direct native (`hooks.exe`) | Standalone `hooks.exe pre-tool-use` subprocess | 20 | 1395.126 | 2832.165 | 4091.650 | 4840.326 | 393.011 |
| Direct native (`fractalpus-native.exe`) | Unified v4.0.0 `fractalpus-native.exe hooks pre-tool-use` subprocess | 20 | 1334.247 | 2037.094 | 2738.179 | 2932.681 | 2453.856 |
| Cold shim (live daemon) | `python -I -S -B hooks/native_hook_shim.py pre-tool-use` -> IPC daemon | 10 | 576.974 | 9023.733 | 13976.695 | 13976.695 | 9561.595 |
| Cold shim (direct native verified) | `python -I -S -B hooks/native_hook_shim.py pre-tool-use` (`FRACTALPUS_DISABLE_HOOK_DAEMON=1`) | 8 | 3962.006 | 5034.706 | 6087.245 | 6087.245 | 2464.153 |
| Python fallback baseline | `python -I -S -B hooks/native_hook_shim.py pre-tool-use` (`FRACTALPUS_DISABLE_NATIVE_BLOOD=1`, `FRACTALPUS_DISABLE_HOOK_DAEMON=1`) | 8 | 2491.031 | 3524.651 | 3856.454 | 3856.454 | 4399.820 |

> **Honesty note:** Warm IPC `fast_eval` (`1.124 ms p50`, `0.926 ms min`, `8.266 ms p95`) avoids Windows `CreateProcess` overhead and runs fail-closed UTF-8/JSON + Bucket-A safety checks in-daemon with cached `(mtime_ns, size)` SHA-256 native-binary attestation; it explicitly reports `used_native_subprocess=false`. Subprocess paths (`hooks.exe`, `fractalpus-native.exe`, cold Python shim) were measured directly on the same loaded Windows host and include full OS process spawn overhead.

Reproduce daemon lifecycle & dispatch:

`python -m fractalpus.native_cutover.hook_daemon start`

`python -m fractalpus.native_cutover.hook_daemon status`

`python -m fractalpus.native_cutover.hook_daemon stop`

## Reproduce

Run at the same commit with the native fractalpus binary on PATH. Append the same --releases-json, --blood-bench-json, --crucible-json, and --live-crucible-json inputs and any --git-since or --ascii-file override. Supplied receipts are self-reported.

`powershell -File scripts/reproduce_foom.ps1`

`bash scripts/reproduce_foom.sh`
