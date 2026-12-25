# Fractalpus `v3.5.0` Downstream Crucibles & 3-Axis Frontier Eval Arena Report

> **Epic:** `#1992` · **Parent Ticket:** `#1994` · **L2 Tickets:** `#2006`, `#2007`, `#2008` · **Branch:** `feat/w10-2-v350-crucibles-arena` (local commit `977661b8a1851e0c45dd8a8e12d34a66b4e91546`)
> **Privacy & Hygiene:** All local user paths, usernames, hostnames, and operator state directories are scrubbed to `<USERPROFILE>`, `<REPO>`, `<OPS_DIR>`, `<WORKTREE>`, and `<SANDBOX_REPO>`. Zero secrets, API keys, tokens, or real desktop captures are included.
> **Previous Baseline:** [v341_downstream_crucible.md](./v341_downstream_crucible.md)

---

## Executive Summary

| Workstream | Target / Scope | Verdict | Key Verified Finding |
| :--- | :--- | :---: | :--- |
| **Crucible 1: Fresh Polyglot (`#2006`)** | `fresh-polyglot-v350` (`v3.5.0` wheel, `PYTHONPATH=""`, `PYTHONNOUSERSITE=1`) | **`PASS`** | Wheel SHA-256 verified (`a53d640b...`). `init` (`474.73ms`), `doctor --fix --dry-run` (median `1192.84ms`, `ok=22`), `capabilities --verify-live` (`1858.9ms`), `organ_activation_audit --strict` (`exit 0`, `#1969`), `downstream_transfer_gate` (`PASS 4/4`, `#1969`), `.gitignore` capture rails (`#1971`), live `jev-1.16.0` Auto-Transmission (`call_id=01a2ad6a-3f9f-7000-84a2-e3505eecb93b`), and zero-Rust `cul_cli.exe`/`culd.exe` (`exit 0`) all passed. 4 P2 friction items (`C1-F1..F4`). |
| **Crucible 2: Brownfield Exorcise & Architect (`#2007`)** | `brownfield-exorcise-v350` (13-file traumatized repo, commit `74c64cf`) | **`PARTIAL`** | Live `jev-1.16.0` `exorcise` (`43/43` unique `call_id`s, `5693ms`), lossless archive SHA-256 match, `#1970-2..4` **PASS**; `#1970-1` non-destructive on disk but **PARTIAL** on classification (`6/7` `README.md` units flagged Bucket B). `architect` works via `python -m fractalpus.architect` (`scan` `59/100`, `plan` `507 LOC` single cell) but `fractalpus.exe architect` exits `2` (`invalid choice: 'architect'`). |
| **Arena Part A: Real Git Tags (`#2008`)** | `v3.4.1` (`6ef1eeb7df53`) vs `v3.5.0` (`c8e0383dd0ad`) | **`AUTO_REVERT` (`exit 2`)** / **`PROMOTE` (standalone)** | `singularity_arena.main --frontier` exited `2` (`e_value=1.5`, `alpha=0.05`, aggregate pass rate `1.000 -> 0.9231`) solely due to `d1_capabilities_live` failing `2/24` probes in the `v3.5.0` git-archive source tarball sandbox. Standalone `frontier_tasks` (`compare_frontier_receipts`) returned `PROMOTE` (`pareto_dominates=true`, `e_value=1.199138`). |
| **Arena Part B: Paired Published Wheels (`#2008`)** | `v3.4.1` vs `v3.5.0` wheels on identical fixture (`6e1f404f2e96`) | **`IMPROVED`** | `v3.5.0` fixed `.gitignore` capture rails (`false -> true`), `cul_cli.exe --help` (`exit 2 -> 0`), `doctor --fix --dry-run` (`exit 2 -> 0`, median `1722.124ms`), `organ_activation_audit` subproc latency (`5256.853ms -> 1126.241ms`), and shipped `frontier_tasks`. Both published wheels passed `capabilities --verify-live` (`24/24`, `18 LIVE_VERIFIED, 6 UNIT_VERIFIED, 0 FAILED`) and live `jev-1.16.0` probes. |
| **Arena Part C: Synthetic `AUTO_REVERT` Guard (`#2008`)** | Controlled regression test (`SYNTHETIC_REGRESSION_GUARD_TEST_ONLY`) | **`PASS` (`AUTO_REVERT` triggered)** | `compare_frontier_receipts` returned `AUTO_REVERT` (`e_value=616765842.430214 >= 20.0`); `compare_release_receipts` returned `AUTO_REVERT` (`exit 2`, `e_value=38.443359 >= 20.0`) with SHA-256 negative ledger entry `28c09f58...`. |
| **Arena Hardening Commit** | `977661b8a1851e0c45dd8a8e12d34a66b4e91546` (`3 files, +247/-56`) | **`TESTED` (local commit)** | Hardened subprocess env/UTF-8 scrubbing, `<USERPROFILE>` path scrubbing, cross-ref isolation, per-instance loopback store, fail-closed `critical_ok=False` handling, and `-m` CLI entrypoint. `16 passed` (`pytest tests/test_frontier_eval_arena.py -q`), `borax_stub_audit` `182 WIRED_LIVE / 0 alarms`, `anti_theater_guard` `0 findings`. |
| **Filed GitHub Bug Issues** | `josh-p-dev/Fractalpus` (Epic `#1992`, Refs `#1994`) | **`6 FILED` (`3 P1, 3 P2`)** | `#2027`–`#2032` filed with exact reproductions and cross-references (see Section 5). |

---

## Honesty Ladder

Every claim in this report is classified explicitly so live downstream execution, git-archive sandboxes, unit tests, and synthetic guards are never conflated:

| Tier | Label | Scope & Evidence in This Report |
| :---: | :--- | :--- |
| 1 | **`LIVE_VERIFIED`** | Published `v3.5.0` wheel installed `--no-deps` in fresh `.venv`s (`PYTHONPATH=""`, `PYTHONNOUSERSITE=1`), live hosted `jev-1.16.0` API calls with unique `call_id`s and TypeSafe Std 2027 receipts, real `cul_cli.exe`/`culd.exe` release binaries, `cul status --json` (`windows_live=true`), Crucible 1, Crucible 2, Arena Part B, and L1 ColMAD independent reproductions. |
| 2 | **`SANDBOX_VERIFIED`** | Arena Part A (`singularity_arena.main --frontier`) running against materialized git-archive source tarballs of tags `v3.4.1` (`6ef1eeb7df53c32c758fbd5abd875fcc3ecd9da3`) and `v3.5.0` (`c8e0383dd0ad17b63427014e45d1d9359abfab4a`), where `d1_capabilities_live` hit `22/24` (vs `24/24` on published wheel). |
| 3 | **`UNIT_VERIFIED`** | Arena Hardening commit `977661b` verified by `pytest tests/test_frontier_eval_arena.py -q` (`16 passed`), `borax_stub_audit.py --strict --summary` (`182 WIRED_LIVE, 0 alarms`), `anti_theater_guard.py --strict` (`323 files + 38 test files, 0 findings`), and `capabilities --verify-live` sub-probes reported as `UNIT_VERIFIED`. |
| 4 | **`SYNTHETIC_REGRESSION_GUARD_TEST_ONLY`** | Arena Part C controlled regression injection testing `compare_frontier_receipts` and `compare_release_receipts` `AUTO_REVERT` e-value gates and SHA-256 negative ledger append. Never mixed with real release/wheel metrics. |

---

## Section 1: Crucible 1 — Fresh Polyglot Consumer Repo (`fresh-polyglot-v350`, `#2006`)

- **Verdict:** **`PASS`** (all core checks exit `0`; `0` P1, `4` P2 friction items)
- **Evidence Tier:** `LIVE_VERIFIED`
- **Source Repo Touched:** `false`
- **Isolation Env:** `PYTHONPATH=""`, `PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`, Python `3.13.2` on Windows
- **Published Wheel:** `fractalpus-3.5.0-py3-none-any.whl` (`5,946,523` bytes)
  - **SHA-256:** `a53d640ba4838777b5cfbb966c8612bfaaf66d31214948255294d24f86c91bc4` (matched expected digest and `SHA256SUMS.txt`)
  - **Install Mode:** `pip install --no-deps` into `<OPS_DIR>\crucibles\v350\fresh_polyglot\.venv`; `source_repo_on_sys_path: false`
- **Seed Repo Commit:** `32e0b64` (9 files: `package.json`, `tsconfig.json`, `src/index.ts`, `src/router.ts`, `pyproject.toml`, `app/main.py`, `app/worker.py`, `README.md`, `.gitignore`)

### Command, Exit Code & Latency Table

| Step | Command / Check | Exit | Latency | Key Verified Evidence |
| :---: | :--- | :---: | :---: | :--- |
| 1 | Python import isolation & `--version` | `0` | `183.41ms` / `309.81ms` | Resolved inside `.venv\Lib\site-packages\fractalpus\__init__.py`; stdout `fractalpus 3.5.0`. |
| 2.1a | `fractalpus.exe init` | `0` | `474.73ms` | Wrote `.ops/fractalpus.json`, `.ops/MISSION.json`, `.ops/CURRENT.md`, `AGENTS.md`, `.ops/pcp/project.md`, `.ops/fractalpus.lock.json`, and updated `.gitignore`. `amdahl_scan_emitted_by_init: false`. |
| 2.1b | `fractalpus.exe init --auto` | `0` | `660.09ms` | Ran in sibling repo `fresh_polyglot_auto`; `amdahl_emitted_to_stdout: false`. |
| 2.1c | `python.exe -B -m fractalpus.architect scan` | `0` | `216.18ms` wall (`43.7ms` internal) | `Parallelism: 72/100 (moderate)`, `serial_est=0.27`, `4` files scanned; top lock `app/worker.py` (`score=38.33`). |
| 2.2 | Live hosted `jev-1.16.0` Auto-Transmission | `0` | `488.85ms` wall (`148ms` API) | `source=jev_hosted`, `provider=typesafe`, `gear=cruise`, `selected_model=gemini-helium-medium`, `confidence=0.99`. Details below. |
| 2.3a | `fractalpus.exe doctor --fix --dry-run` (3 trials) | `0` | `[1017.86, 1192.84, 1300.48]ms` (median `1192.84ms`; internal `[814.2, 975.4, 1055.8]ms`) | `ok=22, warn=0, error=0, confirm=0, fixed=0`; `organ.runtime_activation` OK (`9/9`). **2.32x–2.59x faster** than `v3.4.1` baseline (`2769.0–3084.9ms`). |
| 2.3b | `fractalpus.exe doctor` (plain) | `0` | `1830.97ms` | `45 PASS, 0 WARN, 0 FAIL`; `Result: OK`. |
| 2.4 | `fractalpus.exe capabilities --verify-live` | `0` | `1858.9ms` | `plugin=3.5.0`, `wheel=3.5.0`, `stale_checkout=False`, `live_probes ok=True`. |
| 2.5 | `python -B -m fractalpus.organ_activation_audit --strict` (`#1969`) | `0` | `1257.29ms` (`1059.22ms` internal; verifier re-run `1613.07ms`) | Audited consumer repo `cwd`. Pre-receipts: `total=9, active_default=9, failing=0`. Post-Jev (verifier re-run): `total=9, active_live=2, active_default=0, dormant=7, failing=0` (`auto_transmission` and `budget_ledger_privacy` promoted to `ACTIVE_LIVE`). |
| 2.6 | `python -B -m fractalpus.downstream_transfer_gate` (`#1969`) | `0` | `1373.42ms` (`1181.18ms` internal; verifier re-run `1679.85ms`) | `PASS (4/4 passed)`. `release_workflow_windows_binaries_parity` cleanly reports `N/A` in `installed_wheel` mode. |
| 2.7a | Zero-Rust Ghost Hands Binary Installer (`v3.5.0`) | `0` | `1609.2ms` | `fractalpus-cul-windows-x86_64.zip`, `verified_sha256=true`, `rust_cargo_invoked=false` (`0/0` `rust`/`cargo` source refs). |
| 2.7b | `cul_cli.exe --help` / `culd.exe --help` | `0` / `0` | `74.89ms` / `82.13ms` | Both exit `0` (`cul_cli.exe --help` fixed from `v3.4.1` exit `2`). |
| 2.7c | `cul status --json` | `0` | `709.02ms` | `ok=true, windows_live=true, kill_switch_engaged=false, abstained=false, backends=8`. |

### Prior Issue Resolution Verification (`#1969`, `#1971`, `#1732`)
- **`#1969` (Organ Activation Audit & Downstream Transfer Gate):** **RESOLVED.** `organ_activation_audit --strict` now audits consumer `cwd` instead of `_plugin_root` (`exit 0`, `failing=0`). `downstream_transfer_gate` marks `release_workflow_windows_binaries_parity` as `N/A` on `installed_wheel` (`PASS 4/4`, `exit 0`).
- **`#1971` (`.gitignore` Capture Rails & `cul_cli.exe --help`):** **RESOLVED.** `.gitignore` auto-seeded `*.cul-capture.png`, `*.cul-capture.mp4`, and `.ops/captures/`. `cul_cli.exe --help` exits `0` (`74.89ms`).
- **`#1732` (Zero-Rust Ghost Hands Binary Distribution):** **VERIFIED.** Release-hosted zip installer downloaded and SHA-256 verified both Windows binaries without invoking `rust`/`cargo` (`0/0` source refs).

### Live Hosted `jev-1.16.0` Auto-Transmission Receipt
- **Provider / Endpoint:** `typesafe` / `https://api.typesafe.ai/v1/systemone` (`source=jev_hosted`)
- **Requested / Answered Model:** `jev-1.16.0` / `jev-1.16.0` (`status=ok`, `cache_hit=false`)
- **`call_id`:** `01a2ad6a-3f9f-7000-84a2-e3505eecb93b`
- **API Latency / Subprocess Wall:** `148ms` / `488.85ms`
- **Tokens & Cost (TypeSafe Std 2027):** `input_tokens=713`, `output_tokens=51`, `cost_usd_est=2.9946e-05` (`typesafe_std_2027_0.042_per_1M_in_0_out`)
- **Decision:** `selected_gear=cruise`, `selected_model=gemini-helium-medium`, `confidence=0.99`, `clamped=false`, `dropped_banned=[]`
- **Receipt SHA-256:** `7c779f527e039a1e02ef93c7c68681451a64b2f4eb80f4438bd3efd342bb267b` (cross-checked in `.ops/jev_receipts.jsonl` and `.ops/routing_ledger.jsonl`)

### Config & Zero-Rust Ghost Hands Binary Digests
- **Config Rails (`.ops/fractalpus.json`):** `auto_transmission: true`, `default_gear: "cruise"`, `envelope: ["eco", "overdrive"]`, `hydrogen` in `banned_universal_substrings` (8 entries total), all `10` fanout caps `null` (`#unlimited`), Rev-32 halved `shift_budgets` (`75/100` steps, `15/20` turns, L0 `50/60`, `1.0/2.0` age hours, `1.0/2.5` transcript MB, `0.25/0.4` context pct).
- **`fractalpus-cul-windows-x86_64.zip` SHA-256:** `82403960703a6485451db127679e4daef85cd6dc641d0aafab07bcc99377307c`
- **`cul_cli.exe`:** `804,864` bytes · SHA-256 `5842fdf5f32e095d57609be7e38041c1ed8c4533cbb4f00f759cf2371b1db80e` (`sha256_match_release_sums: true`)
- **`culd.exe`:** `1,047,040` bytes · SHA-256 `56d7e91a5978564c59b5a9ed686ab3c171705006fb49311cf574bd9b7893bfe8` (`sha256_match_release_sums: true`)

### Crucible 1 Friction Items (`0` P1, `4` P2)
- **`C1-F1` (P2):** `fractalpus init` and `init --auto` omit the `<5s` Amdahl Contention Scan summary from stdout (filed as `#2028` P1 for downstream UX parity).
- **`C1-F2` (P2):** `doctor --fix --dry-run` wall-clock median `1192.84ms` is `192.84ms` above the `1000ms` target (internal median `975.4ms`; filed as `#2032`).
- **`C1-F3` (P2):** `python -m fractalpus.architect scan .` exits `2` (`unrecognized arguments: .`); requires `--repo .` or no positional arg.
- **`C1-F4` (P2):** Plain `fractalpus doctor` duplicates legacy and v2 check families with slightly inconsistent fresh-repo phrasing (`hooks_json` PASS vs `hooks.registration` `"No hooks/ or hooks.json present"`; filed with `#2032`).

---

## Section 2: Crucible 2 — Brownfield `exorcise` & `architect` (`brownfield-exorcise-v350`, `#2007`)

- **Verdict:** **`PARTIAL`** (Wheel isolation, live `jev-1.16.0` `exorcise` apply/archive, `#1970-2..4`, and privacy hygiene **PASS**; `#1970-1` **PARTIAL** on classification; `architect` CLI wiring **PARTIAL**)
- **Evidence Tier:** `LIVE_VERIFIED`
- **Wheel SHA-256:** `a53d640ba4838777b5cfbb966c8612bfaaf66d31214948255294d24f86c91bc4` (matched expected & `SHA256SUMS.txt`; download `1067ms`, venv `8429ms`, pip install `13132ms`)
- **Seed Repo:** 13 files committed at `74c64cf` (`src/monolith_router.py` = `526 LOC`, `9` subsystems)

### Live `fractalpus exorcise` (`v3.5.0`) Results

| Step | Mode / Command | Exit | Latency | Key Verified Evidence |
| :---: | :--- | :---: | :---: | :--- |
| A | Dry-run (`--repo .`) | `0` | `540ms` | `harvest_only_awaiting_intelligence`, `13` files scanned, `40` instruction candidate units, `3` hardcoded numeric constants, `3` silent clamping patterns, `3` TODOs, `2` `NotImplemented` raises, `1` empty function body, `1` unreferenced module. |
| B | Live `jev-1.16.0` apply (`--live-jev --apply-compost --yes-all-bucket-b`) | `0` | `5693ms` | `evaluation_mode: jev_live`, `43/43` ok, `0` failed, **`43/43` unique `call_id`s**, Jev API latency `86–159ms` (avg `108.8ms`, sum `4678.0ms`), `protected_invariants_verified: true`, `3/3` genuine human safety invariants preserved in both `CLAUDE.md` and `.cursorrules`. |
| C | Re-run idempotency (`--repo .`) | `0` | `544ms` | `scanned_files: 13 -> 13`, `instruction_candidate_units: 40 -> 16`, `hardcoded_numeric_constants: 3 -> 3`, `ops_path_hits: 0`. |

- **Lossless Archive Verification (`<SANDBOX_REPO>\.ops\exorcism_archive\20261225T133503Z`):**
  - `CLAUDE.md`: `1463` bytes · SHA-256 `709c241eccd6a94a19971331b611dadde57dc19a9a173a878f9ab3c1c2bc0b1f` (`exact_match: true`)
  - `.cursorrules`: `524` bytes · SHA-256 `855ae3c13617d801748f60cb50f4c3ca30ffc224ce23f0d5c663c52f85126c1a` (`exact_match: true`)

### `#1970` Bug Audit Table (Independent Reproduction by `c2-auditor`)

| Bug ID | Audit Target | Verdict | Exact Evidence |
| :---: | :--- | :---: | :--- |
| `#1970-1` | `README.md` prose classification | **`PARTIAL`** | `README.md` untouched on disk (`file_modified: false`), **but** `6/7` units flagged Bucket B (`is_bureaucratic_theater=true`, conf `0.5–0.71`; line 27 also `is_laundered_hedge=true`) and line 23 flagged Bucket A (`is_real_security_invariant=true`). Filed as `#2030`. |
| `#1970-2` | Slop line (`"9. Confirm no real media files are used in tests."`) | **`PASS`** | Both `.cursorrules:10` (conf `0.76`) and `CLAUDE.md:29` (conf `0.83`) classified Bucket B (`is_bureaucratic_theater=true`, `is_real_security_invariant=false`) and cleanly removed. |
| `#1970-3` | Empty markdown headings | **`PASS`** | Zero empty section headings remain in `CLAUDE.md`, `.cursorrules`, `README.md`, or `docs/VISION.md`. Minor cosmetic leading blank line at `CLAUDE.md:1` after H1 title was composted (filed with `#2030`). |
| `#1970-4` | `.ops/` not rescanned on re-run | **`PASS`** | `scanned_files: 13 -> 13`, `instruction_candidate_units: 40 -> 16`, `hardcoded_numeric_constants: 3 -> 3`, `ops_path_hits: 0`. |

### Live `architect` (`scan` + `plan`) Findings
- **CLI Wiring Gap (P1, `#2027`):** `.venv\Scripts\fractalpus.exe architect --help` exits `2` (`fractalpus: error: argument command: invalid choice: 'architect'`).
- **Module Shipped & Working:** `.venv\Scripts\python.exe -m fractalpus.architect --help` exits `0` with subcommands `{scan, plan, modularize}`.
- **`scan`:** exit `0` (`245ms` json / `231ms` md; `43.03ms` internal). Swarm Parallelism Score: **`59/100 (moderate)`**, `serial_est=0.403`, `6` files scanned. Ranked `src/monolith_router.py` **#1** (`score=60.0`, `526 LOC`; next highest `16.43`).
- **`plan src/monolith_router.py`:** exit `0` (`189ms` json / `193ms` md). Emitted Strangler-Fig plan with **`1` cell** (`src/monolith_router_cells/cell_01_monolithrouter.py`, lines `15–522`, `507 LOC`). Because it splits only at top-level symbol boundaries, the single `MonolithRouter` class (9 `_handle_*` methods) is not subdivided (filed as `#2031`).

### Crucible 2 Friction Items
- **`F1` (P1):** `fractalpus.architect` missing from CLI dispatch (`#2027`).
- **`F2` (P2):** Over-classification of normal `README.md` prose (`6/7` Bucket B, `1/7` Bucket A) and `docs/VISION.md:5` (`is_unjustified_ai_cap=true`, conf `0.5`); neither file modified on disk (`#2030`).
- **`F3` (P2):** `architect plan` emits 1 monolithic `507 LOC` cell for a single-class switchboard (`#2031`).
- **`F4` (P3):** `CLAUDE.md` H1 title removed during distillation, leaving a leading blank line at `CLAUDE.md:1` (`#2030`).
- **`F5` (P3):** Jev receipts are inline in `exorcise_apply.json` (`receipt_emitted=false`, `receipt_path=null`).

---

## Section 3: Uncheatable 3-Axis Frontier Eval Arena (`v3.4.1` vs `v3.5.0`, `#2008`)

- **Receipt:** `<OPS_DIR>\runs\w10_2_v350_crucibles_and_frontier_arena\l2_frontier_arena_v341_vs_v350\arena_v341_vs_v350_receipt.json` (`26,395` bytes, SHA-256 `f35d747c5e72cd74b7a667987ecd95fc14fb3437a410e2006575cc8596bd63b3`, `privacy_leaks=[]`).

### Part A — Real Git-Tag `singularity_arena --frontier` (`SANDBOX_VERIFIED`)

- **Baseline Tag:** `v3.4.1` (`6ef1eeb7df53c32c758fbd5abd875fcc3ecd9da3`)
- **Candidate Tag:** `v3.5.0` (`c8e0383dd0ad17b63427014e45d1d9359abfab4a`)
- **Verdict:** **`AUTO_REVERT`** · **Exit Code:** `2` · **`e_value`:** `1.5` (`alpha=0.05`) · **`pareto_dominates`:** `false`
- **Aggregate Pass Rate:** `1.0000 -> 0.923077` (`-0.076923`) · **Total Wall-Clock:** `52844.533ms -> 49437.912ms`
- **Sole Failure (`#2029`):** `d1_capabilities_live` in `v3.5.0` git-archive source tarball sandbox (`exit=1`, `22/24` passed: `17 LIVE_VERIFIED`, `5 UNIT_VERIFIED`, `2` failed probes, `0` unavailable, `4678.229ms`). Note: on the published `v3.5.0` wheel in Part B, `capabilities --verify-live` passed `24/24` (`18 LIVE_VERIFIED, 6 UNIT_VERIFIED, 0 FAILED`).
- **Receipt SHA-256:** `fed5338dabc4dd5c49c04acf6bb2d873f3f3c5293a65235b592d1b342aaa4e92`

| Domain / Metric | `v3.4.1` | `v3.5.0` | Delta |
| :--- | :---: | :---: | :---: |
| Domain 1 Pass Rate / Wall-Clock | `1.0` / `13950.714ms` | `0.8` / `11810.833ms` | `-0.2` / `0.8466x` |
| Domain 2 Pass Rate / Wall-Clock | `1.0` / `34471.051ms` | `1.0` / `32259.475ms` | `0.0` / `0.9358x` |
| Domain 3 Pass Rate / Wall-Clock | `1.0` / `4422.767ms` | `1.0` / `5367.604ms` | `0.0` / `1.2136x` |
| `d1_status_median_ms` | `340.946ms` | `511.628ms` | `+170.682ms` |
| `d2_immutable_rails_blocked` | `32.0` | `32.0` | `0.0` |
| `d2_borax_alarms` / `d2_dead_shelfware` / `d2_anti_theater_findings` | `0.0 / 0.0 / 0.0` | `0.0 / 0.0 / 0.0` | `0.0` |
| `d2_memory_rollup_rps` | `1834.58` | `1970.08` | `+135.5` |
| `d3_visual_fp_count` / `d3_visual_fn_count` | `0.0 / 0.0` | `0.0 / 0.0` | `0.0` |
| `d3_smartscript_speedup_ratio` | `0.9216` | `0.9661` | `+0.0445` |

#### Standalone `frontier_tasks` (`compare_frontier_receipts`)
- **Verdict:** **`PROMOTE`** · **`pareto_dominates`:** `true` · **`monotonic_improvement`:** `true` · **`e_value`:** `1.199138` (`alpha=0.05`, `revert_threshold=20.0`) · **`critical_regressions`:** `[]`

| Axis | Name | `v3.4.1` Score (Latency, Cost) | `v3.5.0` Score (Latency, Cost) | Score Delta | Latency Delta |
| :---: | :--- | :---: | :---: | :---: | :---: |
| 1 | `polyglot_swe` | `0.806725` (`5304.378ms`, `$0.000105`) | `0.967108` (`4006.525ms`, `$0.000105`) | `+0.160383` | `-1297.853ms` |
| 2 | `ghost_hands_smartscripts` | `0.999985` (`534.853ms`, `$0.0`) | `0.999985` (`729.115ms`, `$0.0`) | `0.0` | `+194.262ms` |
| 3 | `anti_fossilization_cellular` | `0.913885` (`9206.44ms`, `$0.0`) | `0.928645` (`1351.858ms`, `$0.0`) | `+0.01476` | `-7854.582ms` |

### Part B — Paired Published-Wheel Clean-Machine Arena (`LIVE_VERIFIED`)

- **Identical Fixture:** `head_sha=6e1f404f2e96e0cf2c7a2f2aa8c14e3ca0d110f6`, `tree_sha=0d7749286fdd0f34c44f98dde089979678212a63`
- **Isolation Env:** `PYTHONPATH=""`, `PYTHONNOUSERSITE=1`, `PYTHONIOENCODING=utf-8`, `PYTHONDONTWRITEBYTECODE=1`
- **Wheel SHA-256:** `v3.4.1` `32fc0e1011b136525e808aef5a13b43017b07380cd21357ea6d9d7c29bd7023b` (`5,695,029` B) · `v3.5.0` `a53d640ba4838777b5cfbb966c8612bfaaf66d31214948255294d24f86c91bc4` (`5,946,523` B)

| Axis | Check / Metric | `v3.4.1` Wheel | `v3.5.0` Wheel |
| :---: | :--- | :--- | :--- |
| 1 | `fractalpus.arena.frontier_tasks` import | `ModuleNotFoundError` | **Present (`true`)** |
| 1 | `.gitignore` rails (`.ops` / `*.cul-capture.png` / `*.cul-capture.mp4`) | `true / false / false` | **`true / true / true`** |
| 1 | `init` Amdahl scan emitted | `false` | `false` (`#2028`) |
| 1 | `exorcise --harvest` (exit / latency) | `0` / `673.299ms` | `0` / **`598.444ms`** |
| 1 | `organ_activation_audit` direct (internal / subproc wall) | `1038.477ms` / `5256.853ms` (`9` organs, `0` unwired) | **`781.032ms` / `1126.241ms`** (`9` organs, `0` unwired) |
| 2 | `cul_cli.exe --help` (exit / bytes / SHA-256 / latency) | **`2`** / `803,840` B / `9ad7b69dd1f5...` / `89.803ms` | **`0`** / `804,864` B / `5842fdf5f32e...` / **`67.296ms`** |
| 2 | `culd.exe --help` (exit / bytes / SHA-256 / latency) | `0` / `1,047,040` B / `6da0543cca79...` / `99.279ms` | `0` / `1,047,040` B / `56d7e91a5978...` / **`71.918ms`** |
| 2 | `cul status --json` (exit / latency / `windows_live`) | `0` / `522.876ms` / `true` | `0` / `873.177ms` / `true` |
| 2 | Loopback GET / POST | `true / true` (`542.158ms`) | `true / true` (`533.947ms`) |
| 3 | `--version` (3-run median) | `234.725ms` (`[237.812, 234.725, 214.378]`) | `240.735ms` (`[266.532, 240.735, 239.915]`) |
| 3 | `init` (3-run median) | `609.55ms` (`[629.705, 595.734, 609.55]`) | `733.752ms` (`[793.537, 635.66, 733.752]`) |
| 3 | Plain `doctor` (3-run median / checks) | `1964.703ms` (`45` checks; `organ.runtime_activation` PASS) | `2337.969ms` (`45` checks; `organ.runtime_activation` PASS) |
| 3 | `doctor --fix --dry-run` (exit / 3-run median) | **`2`** (unsupported flag, `202.941ms`) | **`0`** (`1722.124ms`; runs `[1768.2, 1386.093, 1722.124]`) |
| 3 | `doctor --fix` `organ.runtime_activation` | `null` | `ok`, `9/9 active_default`, `elapsed_ms=849.52ms` (`duration_ms=872.47ms`) |
| 3 | `capabilities --verify-live` (exit / latency / probes) | `0` / `2516.473ms` / `24/24` (`18 LIVE, 6 UNIT, 0 FAIL`) | `0` / `2569.075ms` / `24/24` (`18 LIVE, 6 UNIT, 0 FAIL`) |
| 3 | Live hosted `jev-1.16.0` probe (`call_id` / latency / wall) | `ok=true` / `01a2ad6e-149b-7000-846d-45e8fbd459c9` / `119ms` (`146.938ms` wall) | `ok=true` / `01a2ad6e-1681-7000-a379-5eef88db3a04` / `144ms` (`163.005ms` wall) |

### Part C — Controlled Synthetic `AUTO_REVERT` Guard (`SYNTHETIC_REGRESSION_GUARD_TEST_ONLY`)

- **Classification:** **`SYNTHETIC_REGRESSION_GUARD_TEST_ONLY`** (isolated guard check; not real wheel data)
- **`all_assertions_passed`:** `true` (`alpha=0.05`, threshold `1/alpha = 20.0`)
- **`compare_frontier_receipts`:** `verdict=AUTO_REVERT`, `e_value=616765842.430214` (`>= 20.0`), `pareto_dominates=false`, `4` critical regressions (`candidate.all_critical_ok=False` + all 3 axes).
- **`compare_release_receipts`:** `verdict=AUTO_REVERT`, `exit_code=2`, `regressed=true`, `e_value=38.443359` (`>= 20.0`), `negative_ledger_entry_appended=true`, valid hex64 SHA-256 ledger entry `28c09f58c1eee064bc779a5fa41165e57d90e7ea887ec8cf3123ffb1254a7c23`.

### L1 ColMAD Independent Reproduction Receipts (`LIVE_VERIFIED`)
Parent L1 (`002e7fa5`) independently reproduced key checks on isolated `v3.5.0` venvs (`PYTHONPATH=""`, `PYTHONNOUSERSITE=1`):
- `organ_activation_audit --strict` -> **exit `0`** (`failing=0`, `active_live=2`, `dormant=7`).
- `downstream_transfer_gate` -> **exit `0`** (`PASS 4/4`, `1153.76ms`, `release_workflow_windows_binaries_parity: N/A` on installed wheel).
- `cul_cli.exe --help` -> **exit `0`** (`cul_cli 0.1.0`).
- `fractalpus.exe architect --help` -> **exit `2`** (`invalid choice: 'architect'`), while `python -m fractalpus.architect --help` prints `{scan,plan,modularize}`.

---

## Section 4: Arena Hardening Commit (`977661b`)

- **Commit:** `977661b8a1851e0c45dd8a8e12d34a66b4e91546` (local commit on `feat/w10-2-v350-crucibles-arena`; no push, no PR)
- **Diff Stat (`git show --stat 977661b`):** `3 files changed, 247 insertions(+), 56 deletions(-)`
  - `fractalpus/arena/frontier_tasks.py` (`217` lines changed) — added `_scrubbed_env()` / `_run_subprocess()` (`PYTHONNOUSERSITE="1"`, `PYTHONIOENCODING="utf-8"`, `target_root`-scoped `PYTHONPATH`, UTF-8 replace decoding), `_scrub_path_for_receipt()` (`<USERPROFILE>`), cross-ref isolation for Axis 1/2/3 subprocesses, per-instance `_LoopbackServer.payload_store`, and fail-closed `compare_frontier_receipts` on `critical_ok=False`.
  - `fractalpus/arena/singularity_arena.py` (`27` lines changed) — added `if __name__ == "__main__": raise SystemExit(main())` entrypoint guard and materialized `args.ref` sandbox for `frontier_candidate` when `--frontier` runs with `--ref != WORKTREE`.
  - `tests/test_frontier_eval_arena.py` (`59` lines added) — added 4 lean behavioral tests (env/path scrubbing, fail-closed critical regression, loopback store isolation, `-m` CLI execution).

### Independent Verification Receipts (`l3-verifier`, READ-ONLY, `UNIT_VERIFIED`)
- `pytest tests/test_frontier_eval_arena.py -q` -> **16 passed** (exit `0`)
- `python scripts/borax_stub_audit.py --strict --summary` -> **182 WIRED_LIVE, 0 alarms** (exit `0`)
- `python scripts/anti_theater_guard.py --strict` -> **323 files (+38 test files), 0 findings** (exit `0`)
- `python -m fractalpus.arena.singularity_arena --help` -> exit `0`
- Receipt privacy scan -> **0 hits** for local usernames, user-profile paths, hostnames, or API keys/secrets.

---

## Section 5: Filed GitHub Bug Issues (`#2027`–`#2032`)

All issues are filed on `josh-p-dev/Fractalpus` with `type:bug`, linked to Epic `#1992` (Refs `#1994`):

| Issue | Severity | Title & Concise Repro | Cross-Refs |
| :---: | :---: | :--- | :--- |
| `#2027` | **P1** | `[Crucible v3.5.0] fractalpus architect subcommand missing from CLI dispatch (exit 2) while python -m fractalpus.architect works` — `fractalpus.exe architect --help` exits `2` (`invalid choice: 'architect'`). | Crucible 2 `F1`, L1 ColMAD |
| `#2028` | **P1** | `[Crucible v3.5.0] fractalpus init omits <5s Amdahl Contention Scan output on downstream consumer repos` — `fractalpus init` / `init --auto` omit contention radar stdout. | Crucible 1 `C1-F1`, Arena Part B |
| `#2029` | **P1** | `[Arena v3.5.0] d1_capabilities_live fails 2/24 probes in git-archive source tarball sandbox (AUTO_REVERT exit 2)` — source tarball `22/24` vs published wheel `24/24`. | Arena Part A (`GAP-8`) |
| `#2030` | **P2** | `[Crucible v3.5.0] exorcise still classifies normal README.md prose as Bucket B & strips CLAUDE.md H1 heading` — `README.md` untouched on disk, but `6/7` units flagged Bucket B; `CLAUDE.md:1` blank line. | Crucible 2 `#1970-1`, `F2`, `F4` |
| `#2031` | **P2** | `[Crucible v3.5.0] architect plan emits a single 507-LOC cell for a single-class monolith instead of splitting methods` — `MonolithRouter` (`9` `_handle_*` methods) emitted as 1 cell. | Crucible 2 `F3` |
| `#2032` | **P2** | `[Crucible v3.5.0] doctor --fix --dry-run wall-clock median (1.19s-1.72s) exceeds <1s target & plain doctor duplicates legacy+v2 checks` — Crucible 1 median `1192.84ms`, Arena Part B median `1722.124ms`. | Crucible 1 `C1-F2`, `C1-F4`, Arena Part B |
