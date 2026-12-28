# Fractalpus `v5.4.0` — "Inline-6 -> V16: Getting the Sand Out" Live Benchmark & Dogfood Receipts

> **Honesty Ladder:** Every number below is **Verified Live** from real executions on Windows 11 (`Python 3.13.2`, `fractalpus 5.3.7`, Blood `0.0.23`, `origin/main` SHA `f7ed2dd44262dae21dd4166c4814fde7d45001a9`, captured `2026-12-28T21:50Z–21:53Z`). Failures, timeouts, and blocked paths are reported verbatim with exact exit codes—zero sandbagging, zero fabricated renders, zero silent CPU fallbacks.
>
> **Privacy & Hygiene:** Zero secrets, zero local usernames, zero absolute machine paths, and zero committed binary captures. Machine-readable raw receipts live locally under gitignored `<LOCAL_BENCH_DIR>/v16_core_crucible_receipts.json` and `<LOCAL_BENCH_DIR>/v16_bloodshot_receipts.json`.

---

## Executive Summary (Release Notes Ready — `v5.4.0`)

`v5.4.0` ("Inline-6 -> V16: Getting the Sand Out") pairs real-world latency wins with transparent, fail-closed live diagnostics across the full Fractalpus organism:

- **64.75x `SessionStart` Hook Speedup:** Median latency dropped from **59,000 ms** (pre-V16 baseline) to **911.246 ms** across 10 consecutive live runs (`min: 658.977 ms`, `p95: 1,570.096 ms`, `max: 1,986.562 ms`, 10/10 exit `0`). The `<100 ms` stretch target is honestly **not yet met** (`target_met: false`).
- **7.66x Native Blood `bloodshot` Speedup (`#3731`):** Compiled `fractalpus-native bloodshot` (`engine: native_blood`, `unsafe_free: true`, Blood `0.0.23`) executes `health --json` in **174 ms** vs **1,332 ms** for `python_fallback`, `audit --target portable` in **101 ms**, `parity --json` (24 rules) in **101 ms**, and `scaffold --kind 3d` in **357 ms**. GPU/WGSL frame rendering is honestly **blocked** in this repo checkout (`BLOCKED_UPSTREAM_VENDOR_ABSENT`) because upstream `vendor/bloodshot` is not staged.
- **Live Upstream `smartscript-depot` + Hosted `jev-1.16.0` + OpenRouter DeepSeek `:floor`:** `smartscript-depot 0.1.0` verified live; `SmartScriptAgenticEngine` completed a 2-turn tool-using run (`read_file`, `list_files`) in **6,169.535 ms** with hosted `jev-1.16.0` pre-gate (`jev_call_id: 01a2beb0-b43e-7000-a3e4-6c34467d8287`) and OpenRouter `deepseek/deepseek-v4.1-flash-1214:floor` routed via `Ionstream` (**565.822 ms** direct probe). Direct `ask_s1_pack` probe (`jev_call_id: 01a2beb0-ad9e-7000-927b-fdda79f1d920`, **816.958 ms**) returned `decision_status: "invalid"` and is logged as a live defect.
- **Living Founder Doctrine Engine (`#3747`) & Lossless Shift Handoff (`#3773`):** `doctrine show` (16 principles, 5/5 corpus records, 0 truncated bytes) and `doctrine render` passed live; `handoff-compress benchmark` (256 KiB, 3 iterations) passed within the `500 ms` budget (**274.972 ms** avg transcript, **165.565 ms** avg shift handoff, `4,069 B` avg <= `4,096 B` cap).
- **Live Defects Surfaced (Zero Cover-Ups):** Live dogfooding exposed 6 concrete defects—including `doctor`, `capabilities`, and `doctrine capture --dry-run` 60s timeouts (`exit 124`), Windows SQLite `WinError 32` cleanup locks, `fractalpus bloodshot` ignoring `fractalpus-native.exe` on `PATH` unless `FRACTALPUS_NATIVE_BIN` is set, and a mixed-slash Git Bash spawn error in `fractalpus-native bloodshot frame`.

---

## Before vs After V16 Comparison Table

| Subsystem / Benchmark | Pre-V16 Baseline | V16 Measured Live | Speedup / Delta | Honesty Ladder Status |
| :--- | :--- | :--- | :--- | :--- |
| `SessionStart` hook (10 runs) | `59,000.0 ms` | `911.246 ms` median (`658.977–1,986.562 ms`) | **64.75x faster** (`<100 ms` target: `false`) | **Verified Live** (pass, 10/10 exit `0`) |
| `fractalpus --help` (CLI) | — | `581.725 ms` cold / `412.861 ms` warm median | — | **Verified Live** (pass, 6/6 exit `0`) |
| `fractalpus status` (CLI) | — | `1,418.575 ms` cold / `1,334.803 ms` warm median | — | **Verified Live** (pass, 6/6 exit `0`) |
| `fractalpus doctor` (CLI) | — | `60,059.989 ms` cold / `60,053.661 ms` warm median | Timed out at `60.0 s` | **Failed Live** (`exit 124`, 6/6 timeouts) |
| `fractalpus capabilities` (CLI) | — | `60,059.872 ms` cold / `60,068.287 ms` warm median | Timed out at `60.0 s` | **Failed Live** (`exit 124`, 6/6 timeouts) |
| `smartscript-depot` + `SmartScriptAgenticEngine` | — | `6,169.535 ms` (2 turns, `read_file` + `list_files`, `jev-1.16.0` pre-gate) | Live S1+S2 loop verified | **Verified Live** (pass; `WinError 32` on temp SQLite cleanup) |
| OpenRouter `deepseek-v4.1-flash-1214:floor` | — | `565.822 ms` (`Ionstream`, `60 in / 29 out` tokens) | Sub-second `:floor` routing | **Verified Live** (pass; `cost_usd: null`, `WinError 32` cleanup) |
| Direct hosted `jev-1.16.0` (`ask_s1_pack`) | — | `816.958 ms` (`call_id: 01a2beb0-ad9e-7000-927b-fdda79f1d920`) | `decision_status: "invalid"` | **Failed Live** (S1 decision invalid) |
| `doctrine show` / `doctrine render` (`#3747`) | — | `8,865.486 ms` / `8,910.926 ms` (16 principles, 0 truncated bytes) | Live registry + render pass | **Verified Live** (pass, exit `0`) |
| `doctrine capture --dry-run` (`#3747`) | — | `60,068.240 ms` | Timed out at `60.0 s` | **Failed Live** (`exit 124`) |
| `handoff-compress benchmark` (`#3773`, 256 KiB) | `500.0 ms` budget | `274.972 ms` transcript avg / `165.565 ms` handoff avg (`4,069 B` avg) | **1.82x / 3.02x under budget** | **Verified Live** (pass, exit `0`) |
| `handoff-capsule verify --help` (`#3773`) | — | `8,440.683 ms` | CLI surface verified | **Verified Live** (pass, exit `0`) |
| Native Blood `bloodshot health --json` (`#3731`) | `1,332 ms` (`python_fallback`) | `174 ms` (`native_blood`, Blood `0.0.23`) | **7.66x faster** | **Verified Live** (pass, exit `0`) |
| Native Blood `bloodshot scaffold` / `audit` / `parity` | — | `357 ms` / `101 ms` / `101 ms` (24 parity rules, 0 audit errors) | Sub-400 ms native toolchain | **Verified Live** (pass, exit `0`) |
| Native Blood `bloodshot frame --require-gpu` | — | `147 ms` fail-closed (`exit 1`) | `0` frames rendered | **Blocked Live** (`BLOCKED_UPSTREAM_VENDOR_ABSENT`) |

---

## Reproducible Command Receipts

### 1. `SessionStart` Hook Latency (10-Run Distribution)
- **Status:** `pass` (10/10 exit code `0`, `has_current_md: false`)
- **Distribution (ms):**
  - `min`: **658.977 ms**
  - `median`: **911.246 ms**
  - `p95`: **1,570.096 ms**
  - `max`: **1,986.562 ms**
- **Raw 10 runs (ms):** `1986.562, 877.145, 945.646, 980.961, 1061.081, 945.348, 808.001, 720.635, 719.563, 658.977`
- **Baseline vs Target:** `59,000.0 ms` baseline -> **64.75x speedup**; `100.0 ms` stretch target -> `target_met: false`.

### 2. CLI Warp Speed (`python -m fractalpus`, 1 Cold + 5 Warm Runs)
- **Invocation Mode:** `python -m fractalpus (PYTHONPATH=<REPO_ROOT>)`, `console_entrypoint_present: true`, `fractalpus 5.3.7`
- **`fractalpus --help`:** `pass` (6/6 exit `0`) — cold `581.725 ms`, warm `min 342.601 ms` / `median 412.861 ms` / `p95 500.893 ms` / `max 508.685 ms`.
- **`fractalpus status`:** `pass` (6/6 exit `0`) — cold `1,418.575 ms`, warm `min 1,035.180 ms` / `median 1,334.803 ms` / `p95 1,763.674 ms` / `max 1,788.925 ms`.
- **`fractalpus doctor`:** `failed` (6/6 exit `124`, `timeout_after_60.0s`) — cold `60,059.989 ms`, warm `median 60,053.661 ms` (`60,045.783–60,091.819 ms`).
- **`fractalpus capabilities`:** `failed` (6/6 exit `124`, `timeout_after_60.0s`) — cold `60,059.872 ms`, warm `median 60,068.287 ms` (`60,041.222–60,141.023 ms`).

### 3. Upstream `smartscript-depot` + Hosted `jev-1.16.0` + OpenRouter DeepSeek `:floor`
- **`smartscript-depot`:** `pass` (`available: true`, `version: 0.1.0`, `smartscript_base_ok: true`).
- **Direct Hosted `jev-1.16.0` (`ask_s1_pack`):** `failed`
  - `jev_call_id`: `01a2beb0-ad9e-7000-927b-fdda79f1d920`
  - `latency_ms`: `816.958 ms`, `decision_status: "invalid"`, `answer: null`, `probability: null`, `cost_usd: null`.
- **OpenRouter DeepSeek `:floor` (`sort=price`):** `pass`
  - `requested_model`: `deepseek/deepseek-v4.1-flash-1214:floor` -> `served_model`: `deepseek/deepseek-v4.1-flash-1214` via provider **`Ionstream`**
  - `latency_ms`: `565.822 ms` (first call, `cache_hit_first: false`), `687.547 ms` (second call, `cache_hit_second: false`)
  - Tokens & cost: `input_tokens: 60`, `output_tokens: 29`, `cost_usd: null`
  - Cleanup friction: `PermissionError: [WinError 32]` deleting temporary SQLite probe file on Windows.
- **`SmartScriptAgenticEngine` (Live S1 + S2 Agentic Loop):** `pass`
  - `served_model`: `deepseek/deepseek-v4.1-flash-1214`
  - Live `jev-1.16.0` pre-gate `jev_call_id`: `01a2beb0-b43e-7000-a3e4-6c34467d8287`
  - `turns: 2`, `tools_invoked: ["read_file", "list_files"]`, `cache_hits: 0`, `latency_ms: 6,169.535 ms`
  - Answer verified accurately identifying `pyproject.toml` (`[build-system]` + `[project]`).
  - Cleanup friction: `PermissionError: [WinError 32]` deleting temporary SQLite cache file on Windows.

### 4. Living Founder Doctrine Engine (`#3747`) & Lossless Shift Handoff (`#3773`)
- `fractalpus doctrine show --repo <REPO_ROOT> --json`: `pass` (`exit 0`, `8,865.486 ms`, `DoctrineRegistryV1`, `16` principles, `5/5` corpus records read, `0` truncated bytes).
- `fractalpus doctrine render --repo <REPO_ROOT>`: `pass` (`exit 0`, `8,910.926 ms`, deterministic Markdown render from `docs/DOCTRINE.json`).
- `fractalpus doctrine capture --repo <REPO_ROOT> --dry-run --json`: `failed` (`exit 124`, `60,068.240 ms`, `timeout_after_60.0s`).
- `fractalpus handoff-compress benchmark --size-kb 256 --iterations 3 --json`: `pass` (`exit 0`, `3,180.619 ms` CLI total; `LosslessCompressionBenchmarkV1`, `budget_ms: 500.0`, `max_bytes: 4,096`; transcript `avg 274.972 ms` / `min 251.977 ms` / `max 294.557 ms` / `4,069 B` avg; shift handoff `avg 165.565 ms`; `benchmark_passed: true`).
- `fractalpus handoff-capsule verify --help`: `pass` (`exit 0`, `8,440.683 ms`).

### 5. Native Blood `bloodshot` (`#3731`) Live CLI & GPU/WGSL Proof
- **Host Hardware & Toolchain (`fractalpus bloodshot doctor --json`):**
  - Primary GPU: `NVIDIA GeForce RTX 4070 Laptop GPU` (Driver `32.0.16.2101`, `4,293,918,720` bytes VRAM) + integrated `AMD Radeon(TM) 610M`.
  - 5/5 host toolchain checks passed (`blood.exe`, `std-store`, `clang.exe`, `lld-link.exe`, `bash.exe`); Windows hazard guard enforced (`blood_doctor_blocked: true`).
  - `doctor --json` exited `1` (`ok: false`, `failures: 1`, `warnings: 8`) because upstream `vendor/bloodshot` (`scripts/bloodshot`, `wgpu_native.dll`, `target/win/env.ps1`, `pkg/abi/package.blood`, `ffmpeg.exe`) is not staged in this checkout.
- **Native Blood (`fractalpus-native` `0.0.23.0`) vs Python Fallback:**
  - `fractalpus-native bloodshot health --json`: `pass` (`exit 0`, **174 ms**, `engine: native_blood`, `unsafe_free: true`, `blood_doctor_blocked: true`).
  - `fractalpus bloodshot --engine python health --json`: `pass` (`exit 0`, **1,332 ms**, `engine: python_fallback`) -> **7.66x native speedup**.
  - `fractalpus-native bloodshot scaffold --name v540_proof --kind 3d --out <LOCAL_BENCH_DIR>/bloodshot_v540 --json`: `pass` (`exit 0`, **357 ms**).
  - `fractalpus-native bloodshot audit <LOCAL_BENCH_DIR>/bloodshot_v540/v540_proof.blood --target portable --json`: `pass` (`exit 0`, **101 ms**, `files_scanned: 1`, `errors: 0`, `warnings: 0`).
  - `fractalpus-native bloodshot parity --json`: `pass` (`exit 0`, **101 ms**, `count: 24` rules, `9,780` bytes).
- **GPU/WGSL Frame Render & Pixel Variance Receipt:**
  - `fractalpus-native bloodshot frame v540_proof 0 --require-gpu`: `exit 1` (`147 ms`), failed closed (`failed to spawn 'C:\Program Files/Git/bin/bash.exe'`).
  - `rendered_frames_count: 0`, `non_blank_verified: false`, `status: BLOCKED_UPSTREAM_VENDOR_ABSENT`. Zero binary captures generated or committed.

---

## Honest Defects / Friction Caught Live

1. **`CLI-LIVE-01` (`doctor` & `capabilities` 60s Timeouts):** Both `fractalpus doctor` and `fractalpus capabilities` timed out at `60.0 s` (`exit 124`) on all 6/6 cold+warm runs on Windows.
2. **`DOC-LIVE-01` (`doctrine capture --dry-run` 60s Timeout):** `fractalpus doctrine capture --repo <REPO_ROOT> --dry-run --json` timed out at `60.0 s` (`exit 124`).
3. **`JEV-LIVE-01` (Direct `ask_s1_pack` Returned `invalid`):** Direct hosted `jev-1.16.0` call (`01a2beb0-ad9e-7000-927b-fdda79f1d920`, `816.958 ms`) returned `decision_status: "invalid"` (whereas the `SmartScriptAgenticEngine` pre-gate call `01a2beb0-b43e-7000-a3e4-6c34467d8287` succeeded).
4. **`WIN-SQLITE-01` (Windows `WinError 32` Temp SQLite Cleanup):** Both the OpenRouter probe and `SmartScriptAgenticEngine` hit `PermissionError: [WinError 32]` when cleaning up temporary SQLite cache files on Windows because handles were still open.
5. **`BS-LIVE-01` (`fractalpus bloodshot` Ignores `fractalpus-native.exe` on `PATH`):** Even with `fractalpus-native.exe` (`0.0.23.0`) on `PATH`, `fractalpus bloodshot --engine native` exits `1` and `--engine auto` silently falls back to `python_fallback` (`1,332 ms` vs `174 ms`, 7.66x slower) unless `FRACTALPUS_NATIVE_BIN` is explicitly exported.
6. **`BS-LIVE-02` & `BS-LIVE-03` (Bloodshot Upstream Submodule Absent & Windows Slash Bug):** `vendor/bloodshot` is not staged in this repo checkout (`BLOCKED_UPSTREAM_VENDOR_ABSENT`), and `fractalpus-native bloodshot frame` attempts to spawn Git Bash using a mixed-slash path (`C:\Program Files/Git/bin/bash.exe`, `exit 1`, `147 ms`).
