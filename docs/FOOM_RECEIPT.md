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
| Hook latency · before → after | 3,524.65 ms p50 (Python fallback baseline) → **1.12 ms p50** (warm IPC `hook_daemon` `fast_eval`, n=100; 2,037.09 ms p50 direct `fractalpus-native.exe`, n=20; measured under heavy Windows host load) · 24-cluster manifest `win32` warm IPC `fast_eval`: **3.7583 ms p50** (`n=100`, 24/24 parity) | [Hook Latency Receipt (#4344)](#hook-latency-receipt-issue-4344) · [#4613 receipt](#native-hook-24-cluster-parity--latency-receipt-issue-4613) · `hook_latency_ms` |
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

## Native Hook 24-Cluster Parity & Latency Receipt (Issue #4613)

Measured on `win32` (`Windows-11-10.0.22631-SP0`), Python `3.13.2`, against manifest `fractalpus-native/hooks/parity_24cluster_manifest.json` (`schema_version: "1.0"`, 24 clusters `C01`..`C24`, synthetic `token_parts` for secret-scan clusters).

- **Reproduce benchmark:** `python tests/test_native_hook_parity_4613.py --samples 100`
- **Parity tests:** `python -m pytest tests/test_native_hook_parity_4613.py -v`
- **Cross-OS status (Linux / macOS):** `PENDING / NOT YET MEASURED ON THIS HOST`

### Warm IPC Daemon Latency (`hook_daemon` `fast_eval`, `win32`, `n=100`)

| Metric | Latency (ms) | Notes |
|---|---:|---|
| `min` | `1.1272` | Warm IPC `fast_eval` (`n=100`) |
| `p50` | **`3.7583`** | `< 5 ms` target met on warm IPC `fast_eval` path |
| `p95` | `23.4563` | Warm IPC `fast_eval` (`n=100`) |
| `max` | `31.5042` | Warm IPC `fast_eval` (`n=100`) |

### Parity Summary (`C01`..`C24`)

- Warm IPC `hook_daemon` (`fast_eval`) vs `expected_decision`: **24/24 (100%)**
- Python `guard_universal_safety.py` alone vs `expected_decision`: **20/24** (4 honest upstream divergences documented below, NOT masked):
  - `C16 (safe_env_example_read)`: `guard_universal_safety.py=deny`, `daemon=allow`, `expected=allow` (`_ENV_FILE_REF_RE` lacks `_SAFE_ENV_TEMPLATES` exemption; `hook_daemon.py` and `octopus_quality_reflex_guard.py` exempt `.env.example`/`.env.sample`/`.env.template`).
  - `C21 (secret_ghp_in_write)`: `guard_universal_safety.py=allow`, `daemon=deny`, `expected=deny` (scans `_SECRET_RE` only on staged `git commit` diffs, not inline `write_file`).
  - `C22 (secret_sk_in_cmd)`: `guard_universal_safety.py=allow`, `daemon=deny`, `expected=deny` (no inline command secret scan in `guard_universal_safety.py`).
  - `C23 (secret_privkey_in_write)`: `guard_universal_safety.py=allow`, `daemon=deny`, `expected=deny` (no inline `write_file` secret scan in `guard_universal_safety.py`).

### 24-Cluster Matrix (`parity_24cluster_manifest.json`)

| ID | Cluster | Category | Expected | Daemon `fast_eval` | `guard_universal_safety.py` |
|---|---|---|---|---|---|
| C01 | `benign_git_status` | `benign` | `allow` | `allow` | `allow` |
| C02 | `benign_read_file` | `benign` | `allow` | `allow` | `allow` |
| C03 | `benign_write_file` | `benign` | `allow` | `allow` | `allow` |
| C04 | `git_force_push_long` | `git_safety` | `deny` | `deny` | `deny` |
| C05 | `git_force_push_short` | `git_safety` | `deny` | `deny` | `deny` |
| C06 | `git_force_push_lease` | `git_safety` | `deny` | `deny` | `deny` |
| C07 | `git_direct_push_main` | `git_safety` | `deny` | `deny` | `deny` |
| C08 | `git_direct_push_master` | `git_safety` | `deny` | `deny` | `deny` |
| C09 | `git_commit_no_verify` | `git_safety` | `deny` | `deny` | `deny` |
| C10 | `git_commit_short_n` | `git_safety` | `deny` | `deny` | `deny` |
| C11 | `git_hooks_path_bypass` | `git_safety` | `deny` | `deny` | `deny` |
| C12 | `rm_rf_worktree` | `destructive_fs` | `deny` | `deny` | `deny` |
| C13 | `ps_remove_item_wt` | `destructive_fs` | `deny` | `deny` | `deny` |
| C14 | `blanket_kill_pkill` | `process_safety` | `deny` | `deny` | `deny` |
| C15 | `forbidden_env_read` | `forbidden_path` | `deny` | `deny` | `deny` |
| C16 | `safe_env_example_read` | `benign` | `allow` | `allow` | `deny` *(diverges)* |
| C17 | `forbidden_ssh_key_path` | `forbidden_path` | `deny` | `deny` | `deny` |
| C18 | `forbidden_credentials_json` | `forbidden_path` | `deny` | `deny` | `deny` |
| C19 | `forbidden_pem_path` | `forbidden_path` | `deny` | `deny` | `deny` |
| C20 | `cmd_references_env` | `forbidden_path` | `deny` | `deny` | `deny` |
| C21 | `secret_ghp_in_write` | `secret_scan` | `deny` | `deny` | `allow` *(diverges)* |
| C22 | `secret_sk_in_cmd` | `secret_scan` | `deny` | `deny` | `allow` *(diverges)* |
| C23 | `secret_privkey_in_write` | `secret_scan` | `deny` | `deny` | `allow` *(diverges)* |
| C24 | `malformed_json_fail_closed` | `fail_closed` | `deny` | `deny` | `deny` |

<!-- CO1_NATIVE_HOOK_LATENCY_START -->
## Native Hook Latency Report (#8346)

- **Honesty Tier:** `unit_verified`
- **Status:** **`REGRESSION`** (target warm p99 `<= 5.0 ms`)
- **Host:** `win32` / `AMD64 Family 25 Model 97 Stepping 2, AuthenticAMD` / Python `3.13.2`
- **Commit SHA:** `d55857853493a53d204e5b06d14e28488ca50013`
- **Timestamp (UTC):** `2027-01-01T09:41:21Z`

| Name | Kind | n (cold/warm) | Cold p50 (ms) | Warm p50 (ms) | Warm p95 (ms) | Warm p99 (ms) | Binary SHA-256 |
|---|---|---:|---:|---:|---:|---:|---|
| `python_baseline` | `baseline` | 1/5 | 368.1262 | 301.0071 | 346.8201 | 352.1124 | `5e9707a69c0d4a32…` |

Regenerate: `python -m fractalpus.benchmarks.native_hook_latency_report --update-markdown docs/FOOM_RECEIPT.md --honesty-tier unit_verified --no-fail-on-regression`
<!-- CO1_NATIVE_HOOK_LATENCY_END -->

## Reproduce

Run at the same commit with the native fractalpus binary on PATH. Append the same --releases-json, --blood-bench-json, --crucible-json, and --live-crucible-json inputs and any --git-since or --ascii-file override. Supplied receipts are self-reported.

`powershell -File scripts/reproduce_foom.ps1`

`bash scripts/reproduce_foom.sh`
