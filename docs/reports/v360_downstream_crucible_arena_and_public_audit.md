# Fractalpus `v3.6.0` Downstream Crucibles, Paired Arena & Public-Surface Audit Report

> **Epic:** `#2053` · **Parent Ticket:** `#2054` · **L2 Sub-Lanes:** `#2054` (L2-A Crucibles), `#2060` (L2-B Paired Arena), `#2061` (L2-C Public-Surface Audit) · **Release:** `v3.6.0` (`23cb2455dae67df859882c1714fc7f95719933e7`, tag `052feb85272a5935cbbd00f2f9cc3b0325e9e15c`)
> **Privacy & Hygiene Rail:** All local user paths, usernames, hostnames, and operator state directories are scrubbed to `<USERPROFILE>`, `<REPO>`, `<OPS_DIR>`, `<WORKTREE>`, and `<SANDBOX_REPO>`. Zero secrets, API keys, tokens, or real desktop captures are included.
> **Previous Baseline:** [v350_downstream_crucible_and_arena.md](./v350_downstream_crucible_and_arena.md)

---

## Executive Summary

| Workstream | Target / Scope | Verdict | Key Verified Finding |
| :--- | :--- | :---: | :--- |
| **L2-A: Clean-Machine `v3.6.0` Crucibles (`#2054`)** | Published `v3.6.0` wheel (`e8feb16f...`) in fresh isolated `.venv`s (`PYTHONPATH=""`, `PYTHONNOUSERSITE=1`) across Fresh Polyglot & Traumatized Brownfield repos | **`PASS_WITH_GAPS`** | `#2024`, `#2027`, `#2028`, and `#2031` (`plan`) **CURED**; `#2030` & `#2032` **PARTIALLY CURED**. Live hosted `jev-1.16.0` (`call_id=01a2ade1-cc83-7000-9907-03154d335e31`), `organ_activation_audit --strict` (`9/9`), `downstream_transfer_gate` (`4/4`), `capabilities --verify-live` (`24/24`), and Zero-Rust Ghost Hands CUL (`windows_live=true`) all **PASS**. `architect plan` splits `MonolithRouter` (`630` LOC) into **3 disjoint method-group cells**. |
| **L2-B: Paired `v3.5.0 vs v3.6.0` 3-Axis Arena (`#2060`)** | Real git tags (`v3.5.0` @ `c8e0383` vs `v3.6.0` @ `23cb245`), paired published wheels, & controlled synthetic `AUTO_REVERT` guard | **`AUTO_REVERT` (`exit 2`)** / **`IMPROVED` (wheel)** | **`#2029` CURED** (`d1_capabilities_live` passed **`24/24`** in both git-archive tarballs), **BUT** `v3.6.0` introduced a **NEW P1 Axis 3 SSOT regression (`#2066`)**: duplicate pricing constants inside `except ImportError:` fallback blocks in `fractalpus/specialization/{constants.py,jev_scorer.py}` dropped `anti_fossilization_cellular` from `0.928645` (`ssot_ok=true`) to **`0.680010`** (`ssot_ok=false`), triggering `AUTO_REVERT` (`exit 2`, standalone `e_value=22.42712 >= 20.0`). |
| **L2-C: First-Time Visitor Public-Surface Audit (`#2061`)** | GitHub Release `v3.6.0` 7 assets, Actions run `51807931916`, 6 living docs, 398 links, 13 Hosted-Jev mentions, & deterministic gates | **`PARTIAL_PASS_WITH_FILED_ISSUES`** | **7/7 release assets PASS** (HTTP `200`, exact byte sizes, SHA-256, `SHA256SUMS.txt` `5/5`, valid SLSA v1 provenance). **398/398 links PASS** (`0` broken), **13/13 Hosted-Jev mentions PASS** (`0` violations), `#2016` **PASS**. Residual doc drift in `README.md` (`#2015` -> `#2062`), `docs/AGENT-SETUP.md` (`#2063`), and `llms.txt:34` / `check_public_hygiene.py` CLI count (`#2017` -> `#2064`). |
| **Filed GitHub Bug Issues** | `josh-p-dev/Fractalpus` (Epic `#2053`, Refs `#2054`) | **`9 FILED` (`5 P1, 4 P2`)** | `#2062`–`#2064`, `#2066`–`#2071` filed with exact reproductions; `architect scan .` (`C1-F3`) already tracked in Wave 11 `#2058` (no duplicate filed). |

> **Brutal Honesty Highlight — `#2029` Cured vs. New `v3.6.0` Axis 3 SSOT Regression (`#2066`):**
> `v3.6.0` genuinely cured `#2029` (`d1_capabilities_live` now passes **`24/24`** in the `v3.6.0` git-archive source tarball sandbox, `-637.64 ms` faster than `v3.5.0`) and improved Axis 1 (`+0.005736`) and Axis 2 (`+0.000003`). However, `singularity_arena --frontier` still returned **`AUTO_REVERT` (`exit 2`)** because `v3.6.0` introduced duplicate `HOSTED_JEV_PRICING_BASIS` / `TYPESAFE_STD_2027_*` constants inside `except ImportError:` fallback blocks in `fractalpus/specialization/constants.py:21-23` and `fractalpus/specialization/jev_scorer.py:39-41`, breaking Axis 3 SSOT (`0.928645 -> 0.680010`, `ssot_ok=false`, standalone `e_value=22.42712`).

---

## Honesty Ladder

Every claim in this report is classified explicitly so live downstream execution, git-archive sandboxes, unit/static checks, and synthetic regression guards are never conflated:

| Tier | Label | Scope & Evidence in This Report |
| :---: | :--- | :--- |
| 1 | **`LIVE_VERIFIED`** | Published `fractalpus-3.6.0-py3-none-any.whl` and `fractalpus-3.5.0-py3-none-any.whl` installed `--no-deps` in fresh `.venv`s (`PYTHONPATH=""`, `PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`), live hosted `jev-1.16.0` API calls with unique `call_id`s and TypeSafe Std 2027 receipts, real `cul_cli.exe`/`culd.exe` release binaries (`windows_live=true`), Crucibles 1 & 2 (L2-A), Paired Published-Wheel Arena Part B (L2-B), and GitHub Release `v3.6.0` 7-asset HTTP/SHA-256/SLSA v1 verification (L2-C). |
| 2 | **`SANDBOX_VERIFIED`** | Arena Part A (`python -B -m fractalpus.arena.singularity_arena --frontier`) running against materialized git-archive source tarballs of tags `v3.5.0` (`c8e0383dd0ad17b63427014e45d1d9359abfab4a`) and `v3.6.0` (`23cb2455dae67df859882c1714fc7f95719933e7`). |
| 3 | **`UNIT_VERIFIED`** | Living-docs audits across 6 markdown/text surfaces, 398 link/anchor checks, 13 Hosted-Jev honesty checks, `scripts/check_release_parity.py`, `scripts/check_public_hygiene.py`, ColMAD independent verifier reproductions, and `capabilities --verify-live` sub-probes reported as `UNIT_VERIFIED`. |
| 4 | **`SYNTHETIC_REGRESSION_GUARD_TEST_ONLY`** | Arena Part C controlled regression injection verifying `compare_frontier_receipts` and `compare_release_receipts` `AUTO_REVERT` e-value gates and isolated SHA-256 negative ledger append. Never mixed with real release/wheel metrics. |

---

## Section 1: `v3.5.0` -> `v3.6.0` Full 10-Issue Cure Verification Matrix

| Issue | Target Defect (`v3.5.0`) | `v3.6.0` Verified Result | Tier | Verdict | Follow-Up |
| :---: | :--- | :--- | :---: | :---: | :---: |
| `#2015` | `README.md` drift & stale refs | `0` broken relative links and "Latest" heading updated to `v3.6.0` (`README.md:145`), **but** residual drift remains in `shift_budgets`, `gear_state`, active-surface `v3.4.1` refs, `17` vs `18` skills, `56` vs `68` scripts, and `pcp_rotation_compactions=2` vs `1`. | `UNIT_VERIFIED` | **PARTIAL_FAIL** | `#2062` (P1) |
| `#2016` | `docs/CAPABILITIES-AND-ROADMAP.md` roadmap drift | Planned Roadmap lists only `v3.7.0+` items; all shipped `v3.4.0`/`v3.5.0`/`v3.6.0` capabilities are under Live Today (`v3.6.0`). | `UNIT_VERIFIED` | **CURED** | None |
| `#2017` | `llms.txt` version/count drift | Version `3.6.0`, skills (`18`), roles (`9`), levels (`5`), scripts (`68`), `pcp_rotation_compactions=1`, `#unlimited` (`null`), and gear default (`cruise`) all **PASS**; `llms.txt:34` outside autogen block still reads `## 59 Top-Level CLI Commands` vs `62` live/AUTOGEN, and `check_public_hygiene.py` AST counter under-counts `cli=51` vs `62`. | `UNIT_VERIFIED` | **PARTIAL_FAIL** | `#2064` (P2) |
| `#2024` | `smartscripts` PEP 562 lazy import `RuntimeWarning` | `python.exe -W error::RuntimeWarning -m fractalpus.smartscripts.ops_autopilot --help` exits `0` in `203.45ms` (L2-A) / `182.97ms` (L2-B) with `0` warnings. | `LIVE_VERIFIED` | **CURED** | None |
| `#2027` | `fractalpus architect` CLI dispatch (`exit 2`) | `architect scan` exits `0` (`276.70ms` wall / `45.63ms` internal); `architect plan` exits `0` (`281.70ms`). **Note:** `architect scan .` (`C1-F3`) still exits `2` (`unrecognized arguments: .`). | `LIVE_VERIFIED` | **CURED** *(P2 UX friction)* | `#2058` *(existing)* |
| `#2028` | `fractalpus init` `<5s` Amdahl Contention Scan | Both `init` (`561.62ms` wall / `41.30ms` internal) and `init --auto` (`703.19ms` wall / `37.16ms` internal) emit `[Amdahl Contention Scan]` to stdout well under `<5s`. | `LIVE_VERIFIED` | **CURED** | None |
| `#2029` | `d1_capabilities_live` `22/24` in git-archive tarball | `d1_capabilities_live` passed **`24/24`** (`18` live, `6` unit, `0` fail, `3,307.99ms`, `-637.64ms` vs `v3.5.0`) in git-archive sandbox. **Blocked** from `PROMOTE` by **new** Axis 3 SSOT regression. | `SANDBOX_VERIFIED` | **CURED** *(blocked by new `#2066`)* | `#2066` (P1) |
| `#2030` | `exorcise` README/VISION Bucket B & `CLAUDE.md` H1 | `README.md` & `docs/VISION.md` absent from Bucket B and **100% untouched**. `CLAUDE.md` distilled `635B (18L) -> 180B (6L)` with line 1 `b'# Project Engineering Rules\n'` (zero leading blank line), all 3 invariants preserved, lossless archive SHA-256 exact match, `.ops/` not rescanned. **Gaps:** no persisted JSON receipt/`call_id`s; `.cursorrules` lines 2–6 merged into one Bucket A unit. | `LIVE_VERIFIED` | **PARTIALLY CURED** | `#2070` (P2) |
| `#2031` | `architect plan` single-class method-group splits | `architect plan --json` splits `src/monolith_router.py` (`630` LOC, 9 `_handle_*` methods) into **3 disjoint method-group cells** (`155` / `192` / `256` LOC). **Gap:** `architect scan --json` still recommends 1 giant `618`-LOC cell. | `LIVE_VERIFIED` | **CURED IN `plan`** *(P2 `scan` lag)* | `#2071` (P2) |
| `#2032` | `doctor` `<1s` target & deduplicated output | `--fix --dry-run`: **median `972.86ms` wall** (`701.8ms` internal), `22` unique checks (`-219.98ms` vs `v3.5.0`, `<1000ms` met). Plain `doctor`: **median `1724.48ms` wall** (`>1000ms`), `40` unique checks (`45 -> 40`, `0` duplicates). | `LIVE_VERIFIED` | **PARTIALLY CURED** | `#2069` (P2) |

---

## Section 2: Clean-Machine `v3.6.0` Downstream Crucibles (`LIVE_VERIFIED`)

> **Lane:** L2-A (`6de46922-e935-4ad1-99ae-b27cbfc3a9d3`) · **Overall Verdict:** **`PASS_WITH_GAPS`** · **Independent ColMAD Verification:** `PASS` across both crucibles (`l3-a1-verifier`, `l3-a2-verifier`)
> **Isolation Contract:** Published `fractalpus-3.6.0-py3-none-any.whl` (`5,997,035` B, SHA-256 `e8feb16fa51b7f9a3b3381926a8d6652a26dacd3f8da070189bccce35995eb86`, exact match to `SHA256SUMS.txt`) installed via `pip install --no-deps` into fresh isolated `.venv`s under `PYTHONPATH=""`, `PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`. Verified `fractalpus.__file__` resolves inside `<SANDBOX_REPO>/.venv/Lib/site-packages/fractalpus/__init__.py`, `source_repo_on_sys_path == false`, and `fractalpus.exe --version` prints `fractalpus 3.6.0` (exit `0`).

### 2.1 Crucible 1 — Fresh Polyglot Consumer & Live Organism (`l3_a1_fresh_polyglot`)

Two identical git-committed polyglot repositories (`repo_a`, `repo_b`, 9 tracked files each, Python + TypeScript) were initialized and exercised in isolation:

| Check | Exit | Wall-Clock | Key Verified Receipt (`LIVE_VERIFIED`) |
| :--- | :---: | :---: | :--- |
| `fractalpus.exe init` (`repo_a`) | `0` | `561.62ms` | `41.30ms` internal; `[Amdahl Contention Scan]` on stdout (`73/100`) |
| `fractalpus.exe init --auto` (`repo_b`) | `0` | `703.19ms` | `37.16ms` internal; `[Amdahl Contention Scan]` on stdout |
| `fractalpus.exe doctor --fix --dry-run` (3-run median) | `0` | `972.86ms` | Runs `[945.97, 987.88, 972.86]` ms; internal median `701.8ms`; `22` unique checks (`0` dups; `-219.98ms` vs `v3.5.0`) |
| `fractalpus.exe doctor` (3-run median) | `0` | `1724.48ms` | Runs `[1849.18, 1724.48, 1630.21]` ms; `40` unique checks (`0` dups; `5` overlapping `--fix` checks removed from `45 -> 40`) |
| `python -W error::RuntimeWarning -m fractalpus.smartscripts.ops_autopilot --help` | `0` | `203.45ms` | `0` `RuntimeWarning`s (`#2024` cured) |
| Live Hosted `jev-1.16.0` (`jev probe`) | `0` | `543.90ms` | Hosted `latency_ms=162`, `source=jev_hosted`, `model=jev-1.16.0`, `call_id=01a2ade1-cc83-7000-9907-03154d335e31`, `323` in / `21` out tokens, `$1.3566e-05`, `receipt_verified=true` |
| `organ_activation_audit --strict` | `0` | `1280.05ms` | `1064.38ms` internal; `9/9` `active_default`, `0` failing/dormant/half-wired |
| `downstream_transfer_gate` | `0` | `1439.76ms` | `1239.94ms` internal; `PASS 4/4` |
| `capabilities --verify-live` | `0` | `1662.97ms` | JSON `862.71ms` (`budget_ms=1950`, `ok`); `24` probes (`18 LIVE_VERIFIED`, `6 UNIT_VERIFIED`, `0 FAILED`) |
| Zero-Rust Ghost Hands CUL (`v3.6.0` zip) | `0` | `13.44ms` / `636.0ms` | Zero Rust/cargo; `cul_cli.exe --help` (`14.07ms`), `culd.exe --help` (`14.09ms`), `status --json`: `ok=true, windows_live=true` |

- **Live Jev Receipt SHA-256 Digests:**
  - Internal `receipt_sha256`: `e0507cfe699f904aaef22a0da7d36be0dda1a337466538672bde9f2b34cf7504`
  - `.ops/jev_receipts.jsonl` file SHA-256: `deda9f98b41403b6cd0fb2d8cedfd7ec91bcbd1ff94ce076333b4f267751bd5c`
- **Zero-Rust Ghost Hands CUL Digests (`v3.6.0`, `rust_or_cargo_invoked=false`):**
  - `fractalpus-cul-windows-x86_64.zip`: `772,473` B · SHA-256 `02cd4b6f5f9d5a565438e259f1a832c62ba053483dcc05945e8f877b1190658a`
  - `cul_cli.exe`: `804,864` B · SHA-256 `b343e6085bdc435aa92d35ddcceedb32bc89d2223512d94813bf995e96e06bb9`
  - `culd.exe`: `1,047,040` B · SHA-256 `b4f719031d701e0e1ef0751cea6c63cc6fa017b1f4bb88f4445734e45061c498`

### 2.2 Crucible 2 — Traumatized Brownfield `exorcise` + Monolith `architect` (`l3_a2_brownfield_exorcise`)

A 12-file git-committed brownfield repository containing normal user docs (`README.md`, `docs/VISION.md`), traumatized agent rules (`CLAUDE.md`, `.cursorrules`), and a `630`-LOC single-class monolith (`src/monolith_router.py`, 1 class `MonolithRouter`, 9 `_handle_*` methods, 11 symbols) was exercised:

- **`exorcise` Dry-Run / Live Apply (`--live-jev --apply-compost --yes-all-bucket-b`) / Idempotent Re-Run:** All exited `0`. Live hosted Jev executed `27` `COMMITTED` calls/scope (`fractalpus.exorcist.semantic`, `$0.001215228`, `0.0843s–0.1559s` in `.ops/budget_ledger.db`). `README.md` and `docs/VISION.md` were absent from Bucket B and **100% untouched**. `CLAUDE.md` distilled cleanly from `635B (18L)` to `180B (6L)` preserving line 1 `b'# Project Engineering Rules\n'` with zero leading blank line and all 3 genuine safety invariants; `.ops/exorcism_archive/20261225T154525Z/CLAUDE.md` matched pre-compost SHA-256 `8e91fd5e558962186b18bf8e9903c3dabb537e724304d25198d9610e06785027` exactly. Idempotent re-run scanned `12` files (`.ops/` not rescanned; candidate units `27 -> 23`, TODOs `2 -> 0`).
- **`architect plan --json` on `src/monolith_router.py` (`630` LOC):** Split `MonolithRouter` into **3 disjoint method-group cells** (`disjoint_cell_globs=true`, `non_destructive_plan=true`, `preserves_facade_path=true`):
  1. `cell_01_monolithrouter_init` (lines `18–175`, est `155` LOC, `4` symbols): `__init__`, `dispatch`, `_handle_auth`, `_handle_billing`
  2. `cell_02_monolithrouter_handle_search` (lines `177–370`, est `192` LOC, `3` symbols): `_handle_search`, `_handle_analytics`, `_handle_notifications`
  3. `cell_03_monolithrouter_handle_export` (lines `372–630`, est `256` LOC, `4` symbols): `_handle_export`, `_handle_webhooks`, `_handle_admin`, `_handle_health`

### 2.3 L2-A Residual / New Friction Logged
- **P2 (`#2058`):** `C1-F3-ARCHITECT-SCAN-DOT` — `fractalpus architect scan .` exits `2` (`unrecognized arguments: .`).
- **P2 (`#2069`):** `DOCTOR-PLAIN-OVER-1000MS` — Plain `fractalpus doctor` wall median is `1724.48ms` (`>1000ms` target) across `40` unique checks.
- **P2 (`#2071`):** `ARCHITECT-SCAN-JSON-SINGLE-CELL` — `architect scan --json` still recommends 1 giant `618`-LOC `monolithrouter_cell` while `architect plan` splits into 3 cells.
- **P2 (`#2070`):** `EXORCISE-NO-JSON-RECEIPT-OR-CALL-IDS` — `exorcise --live-jev` does not persist an `exorcism*.json` receipt file with explicit `call_id`s, `jev-1.16.0` string, TypeSafe Std 2027 receipt, or `ops_path_hits`.
- **P2 (`#2070`):** `EXORCISE-CURSORRULES-CHUNKING` — Adjacent lines 2–6 without blank separators in `.cursorrules` merged genuine invariants with `MAX_TABS=3` / 7-step ritual into one Bucket A unit.
- **P3 (cosmetic/telemetry):** `EXORCISE-JEV-H1-FLAGGED` (H1 guard preserved line 1 cleanly), `EXORCISE-README-INTENT-EROSION-NOISE` (`README.md:20` rating `1.32`, untouched), `JEV-PROBE-NO-ROUTING-LEDGER` (`jev probe` wrote `.ops/jev_receipts.jsonl` but not `.ops/routing_ledger.jsonl`).

---

## Section 3: Paired `v3.5.0 vs v3.6.0` 3-Axis Frontier Eval Arena

> **Lane:** L2-B (`b8d45ca7-4545-42d3-92fc-1fbc327cf9ad`) · **Independent ColMAD Verification:** `PASS` across both L3 children (`l3_b1_git_tag_and_guard`, `l3_b2_paired_wheels`)
> **Honesty Ladder:** Part A = **`SANDBOX_VERIFIED`** · Part B = **`LIVE_VERIFIED`** · Part C = **`SYNTHETIC_REGRESSION_GUARD_TEST_ONLY`**.

### Part A — Real Git-Tag `singularity_arena --frontier` (`v3.5.0` vs `v3.6.0`) — `SANDBOX_VERIFIED`

- **Command:** `python -B -m fractalpus.arena.singularity_arena --frontier --repo-root <REPO> --baseline-ref v3.5.0 --ref v3.6.0`
- **Baseline:** `v3.5.0` (tag `f4d90e1da68923ad6bd5b32084eee4a6972e20a4` -> commit `c8e0383dd0ad17b63427014e45d1d9359abfab4a`)
- **Candidate:** `v3.6.0` (tag `052feb85272a5935cbbd00f2f9cc3b0325e9e15c` -> commit `23cb2455dae67df859882c1714fc7f95719933e7`)
- **Verdict:** **`AUTO_REVERT` (`exit 2`)** · `regressed: true` · `pareto_dominates: false` · `monotonic_improvement: false` · `e_value: 1.0` (top-level) / **`22.42712`** (standalone `compare_frontier_receipts`, `alpha=0.05`, threshold `20.0`) · Total subprocess wall-clock: `118,747 ms`
- **Raw Receipt SHA-256:** `550d7f7466e49033d24f6dee61942da60570fe029f6ceaa9ad251cd1c7dfbd90`

| Metric | `v3.5.0` Git-Archive | `v3.6.0` Git-Archive | Delta / Status |
| :--- | :---: | :---: | :--- |
| **Domains 1–3 Aggregate Pass Rate** | `1.000` (`13/13`, `50,206.507 ms`) | `1.000` (`13/13`, `40,186.577 ms`) | `0.0` (`-10,019.93 ms` faster) |
| **`d1_capabilities_live` (`#2029`)** | **`24/24`** (`18` live, `6` unit, `0` fail, `3,945.633 ms`) | **`24/24`** (`18` live, `6` unit, `0` fail, `3,307.993 ms`) | **`24/24` PASS** (`-637.64 ms`) |
| **Axis 1: `polyglot_swe`** | `0.958117` (`5,130.424 ms`, `$0.000105`, `PASS`) | `0.963853` (`4,413.392 ms`, `$0.000105`, `PASS`) | `+0.005736` (`-717.032 ms`) |
| **Axis 2: `ghost_hands_smartscripts`** | `0.999982` (`1,695.968 ms`, `$0.0`, `PASS`) | `0.999985` (`1,290.680 ms`, `$0.0`, `PASS`) | `+0.000003` (`-405.288 ms`) |
| **Axis 3: `anti_fossilization_cellular`** | `0.928645` (`2,760.864 ms`, `ssot_ok=true`, `PASS`) | **`0.680010`** (`3,460.196 ms`, **`ssot_ok=false`**, **`FAIL`**) | **`-0.248635` (NEW REGRESSION `#2066`)** |

- **Root Cause of `AUTO_REVERT` (`#2066`):** `d1_capabilities_live` (`#2029`) passed `24/24` in both tarballs, **but `v3.6.0` introduced a new P1 Axis 3 SSOT regression**: duplicate pricing constants (`HOSTED_JEV_PRICING_BASIS`, `TYPESAFE_STD_2027_INPUT_USD_PER_1M`, `TYPESAFE_STD_2027_OUTPUT_USD_PER_1M`) inside `except ImportError:` fallback blocks in `fractalpus/specialization/constants.py:21-23` and `fractalpus/specialization/jev_scorer.py:39-41` (flagged by `_DUP_PRICING_RE` in `fractalpus/arena/frontier_tasks.py:52-54,756`).

### Part B — Paired Published-Wheel Clean-Machine Arena (`v3.5.0` vs `v3.6.0`) — `LIVE_VERIFIED`

- **Wheels Verified against `SHA256SUMS.txt`:**
  - `fractalpus-3.5.0-py3-none-any.whl`: `a53d640ba4838777b5cfbb966c8612bfaaf66d31214948255294d24f86c91bc4` (`match=true`)
  - `fractalpus-3.6.0-py3-none-any.whl`: `e8feb16fa51b7f9a3b3381926a8d6652a26dacd3f8da070189bccce35995eb86` (`match=true`)
- **Isolation:** Fresh `.venv`s (`pip install --no-deps`), `PYTHONPATH=""`, `PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`, `source_repo_on_sys_path=false` in both.
- **Frozen Polyglot Fixture:** Commit `bdb647227149cf2b7c618030090acc9baddeb4ff` (Python + TypeScript + `src/monolith.py` `1,015`-LOC `GiantOrderProcessor`).

| Benchmark | `v3.5.0` Wheel | `v3.6.0` Wheel | Delta / Verdict |
| :--- | :--- | :--- | :--- |
| **`doctor --json` (3-run median)** | `1348.08 ms` · `44` checks · exit `0` | `1084.58 ms` · `39` checks · exit `0` | **`+19.55%` faster** (`-263.50 ms`) |
| **`doctor --fix --dry-run --json` (3-run median)** | `532.61 ms` · `22` checks · exit `1` | `512.35 ms` · `22` checks · exit `1` | **`+3.80%` faster** (warn-only exit `1` persists -> `#2069`) |
| **`init` Amdahl scan** | Exit `0` · `482.92 ms` · **omitted** | Exit `0` · `607.58 ms` · **emitted** (`64/100`) | **NEW in `v3.6.0`** (`#2028` cured) |
| **`architect scan` & `architect plan`** | **Exit `2`** (absent) | **Exit `0`** (`271.61ms` / `272.37ms`, detects `GiantOrderProcessor`) | **NEW in `v3.6.0`** (`#2027` cured) |
| **PEP 562 `ops_autopilot --help` (`-W error`)** | **Exit `1`** (`452.17ms`, `RuntimeWarning`) | **Exit `0`** (`182.97 ms`, clean) | **FIXED in `v3.6.0`** (`#2024` cured) |
| **`capabilities --verify-live`** | Exit `1` (`1877.85ms`, `23/24`, `organ.runtime_activation=FAILED`) | Exit `1` (`1770.91ms`, `23/24`, `organ.runtime_activation=FAILED`) | Remaining on fresh uninitialized clone (`#2068`) |
| **`organ_activation_audit --strict`** | Exit `1` (`1205.43ms`, `8/9`, `budget_ledger_privacy=HALF_WIRED`) | Exit `1` (`1229.35ms`, `8/9`, `budget_ledger_privacy=HALF_WIRED`) | Remaining on fresh uninitialized clone (`#2068`) |
| **Live Hosted `jev-1.16.0` Probe** | `PASS` (`152 ms`, `call_id=01a2ade2-d854-7000-9854-d42336d426b8`) | `PASS` (`236 ms`, `call_id=01a2ade2-ba67-7000-93ad-8b90d38f5348`) | **BOTH PASS** (`source=jev_hosted`) |
| **Wheel `compare_frontier_receipts`** | Axis 1 `0.0` · Axis 2 `0.999985` · Axis 3 `0.630040` | Axis 1 `0.0` · Axis 2 `0.999988` · Axis 3 `0.631375` | **`AUTO_REVERT`** (`e_value=1.369046`, `pareto_dominates=false`; Axis 1 missing `scripts/fractalpus_cli.py` -> `#2067`) |

### Part C — Controlled Synthetic `AUTO_REVERT` Guard — `SYNTHETIC_REGRESSION_GUARD_TEST_ONLY`

- **`compare_frontier_receipts`:** **`AUTO_REVERT`** (`e_value = 729,416.369848 >= 20.0`, `pareto_dominates: false`, `passed: true`).
- **`compare_release_receipts`:** **`AUTO_REVERT`** (`exit 2`, `e_value = 38.443359 >= 20.0`, `pareto_dominates: false`, `passed: true`).
- **Isolated Negative Ledger:** `1` JSONL line (`1,729` bytes), file SHA-256 `d14e05ed010a9407ca08819f9d56b5e6ed9cacc1cc2ce537ee96caecb425d244`, internal `entry_sha256` `4da574adf5a11e1e6179da70861a96c92c1702f2190da7e6d958f64069f7c54d` (verified). `<REPO>/.ops/negative_ledger.jsonl` untouched (`exists=False`).

---

## Section 4: First-Time Visitor `v3.6.0` Public-Surface & 7-Asset Audit

> **Lane:** L2-C (`d8e496b5-c53d-44db-9fe0-fd507079244e`) · **Target:** `josh-p-dev/Fractalpus` `v3.6.0` (`origin/main` @ `23cb2455dae67df859882c1714fc7f95719933e7`) · **Overall Verdict:** **`PARTIAL_PASS_WITH_FILED_ISSUES`**

### 4.1 GitHub Release `v3.6.0` 7-Asset Integrity Audit (`LIVE_VERIFIED` — **PASS**)

- **Release:** `v3.6.0` (`published_at: 2026-12-25T15:36:55Z`, HTTP `200`)
- **Tag & Provenance Chain:** Annotated tag `052feb85272a5935cbbd00f2f9cc3b0325e9e15c` dereferences to `23cb2455dae67df859882c1714fc7f95719933e7`, matching `git rev-parse v3.6.0^{}` and Actions run `51807931916` (`status=completed`, `conclusion=success`).

| # | Asset | HTTP | Bytes (Exact API Match) | SHA-256 (Verified Local + API) | `SHA256SUMS.txt` | Provenance `subject[]` |
| :---: | :--- | :---: | :---: | :--- | :---: | :---: |
| 1 | `culd-windows-x86_64.exe` | `200` | `1,047,040` | `b4f719031d701e0e1ef0751cea6c63cc6fa017b1f4bb88f4445734e45061c498` | Match | Match |
| 2 | `cul_cli-windows-x86_64.exe` | `200` | `804,864` | `b343e6085bdc435aa92d35ddcceedb32bc89d2223512d94813bf995e96e06bb9` | Match | Match |
| 3 | `fractalpus-3.6.0-provenance.json` | `200` | `2,212` | `9febf243a807880879794423efa4a43fe6081425492807db5b1d8c17edeea805` | Sidecar (API OK) | Self (API OK) |
| 4 | `fractalpus-3.6.0-py3-none-any.whl` | `200` | `5,997,035` | `e8feb16fa51b7f9a3b3381926a8d6652a26dacd3f8da070189bccce35995eb86` | Match | Match |
| 5 | `fractalpus-3.6.0.tar.gz` | `200` | `4,677,979` | `b2ef5bc156e1d2c999d7ec2a02ef51cf010b07e1be8e46980683da7ddbafb6a5` | Match | Match |
| 6 | `fractalpus-cul-windows-x86_64.zip` | `200` | `772,473` | `02cd4b6f5f9d5a565438e259f1a832c62ba053483dcc05945e8f877b1190658a` | Match | Match |
| 7 | `SHA256SUMS.txt` | `200` | `473` | `d2814c6d399d25420e6e17847dceab6bfa912b15d4b36e610d0ccc46a28660ba` | Self (API OK) | Sidecar (API OK) |

- **Deep Archive Integrity (`l3-skeptic`):** Wheel `testzip() is None` (`Version: 3.6.0`), sdist `472` members (`Version: 3.6.0`), Windows zip `testzip() is None` (`cul_cli.exe` `804,864` B & `culd.exe` `1,047,040` B byte-for-byte identical to standalone `.exe` assets).
- **Provenance & Release Notes:** Valid in-toto v1 / SLSA v1 statement (`version=3.6.0`, `tag=v3.6.0`), **0** broken URLs, **0** Hosted-Jev honesty violations, **0** privacy/path leaks.

### 4.2 Living Docs, Links, Hosted-Jev Honesty & Deterministic Gates (`UNIT_VERIFIED`)

Audited all 6 public living documents (`README.md`, `llms.txt`, `docs/CAPABILITIES-AND-ROADMAP.md`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md`, `docs/AGENT-SETUP.md`):

- **Links & Anchors:** **`PASS`** — **398 links checked** across all 6 docs, **0 broken links**, **0 anchor warnings**.
- **Hosted-Jev Honesty:** **`PASS`** — **13 mentions checked** across all 6 docs, **0 violations** (hosted `jev-1.16.0` clearly distinguished from `$0` local deterministic tiers).
- **Document Drift Findings:**
  - `README.md` (`#2015` -> `#2062`): stale `shift_budgets` (`300/450` & `150/240` vs `50/60` & `15/20`), stale `gear_state.default` (`eco`/`high` vs `cruise`/`overdrive`), non-null `fanout_cap`, active-surface `v3.4.1` refs, `17` vs `18` skills, `56` vs `68` scripts, `pcp_rotation_compactions=2` vs `1`.
  - `docs/AGENT-SETUP.md` (`#2063`): stale `v3.3.0` diagnostic labels (`:292-293`), `17 Bundled Skills` vs `18` (`:376,394`), stale config schema defaults (`models.l1/l3`, `shift_budgets`, `adaptive_routing.mode=shadow`, `cul.enabled=false`).
  - `llms.txt` & `scripts/check_public_hygiene.py` (`#2017` -> `#2064`): `llms.txt:34` reads `## 59 Top-Level CLI Commands` vs `62` live/AUTOGEN; AST counter under-counts `cli=51` vs `62`.
- **Deterministic Gates (`<WORKTREE>`):**
  - `python -B scripts/check_release_parity.py` -> exit `0` (`expected=3.6.0; Matches (285); Status: ok`)
  - `python -B scripts/check_public_hygiene.py` -> exit `0` (`PASS; files_scanned=762; version plugin.json=3.6.0 pyproject.toml=3.6.0`)

---

## Section 5: All 9 Filed GitHub Bug Issues & Wave 11 / `v3.7.0` Recommendations

All 9 deduplicated issues are filed on `josh-p-dev/Fractalpus` with `type:bug`, linked to Epic `#2053` (Refs `#2054`). *(Note: `architect scan .` / `C1-F3` is already tracked in Wave 11 `#2058`, so no duplicate issue was filed.)*

| Issue | Priority | Lane | Summary |
| :---: | :---: | :---: | :--- |
| [#2062](https://github.com/josh-p-dev/Fractalpus/issues/2062) | **P1** | Public Audit (L2-C) | `README.md` stale `v3.4.1` active-surface refs, config defaults drift & count drift (residual `#2015`) |
| [#2063](https://github.com/josh-p-dev/Fractalpus/issues/2063) | **P1** | Public Audit (L2-C) | `docs/AGENT-SETUP.md` stale `v3.3.0` labels, 17-skill drift & config schema table drift |
| [#2064](https://github.com/josh-p-dev/Fractalpus/issues/2064) | **P2** | Public Audit (L2-C) | CLI command count SSOT drift: `llms.txt:34` (`59` vs `62`) & `check_public_hygiene.py` AST under-count (`51` vs `62`) |
| [#2066](https://github.com/josh-p-dev/Fractalpus/issues/2066) | **P1** | Arena (L2-B) | **NEW `v3.6.0` REGRESSION:** Duplicate pricing constants in `fractalpus/specialization/{constants.py,jev_scorer.py}` (`except ImportError:` fallback blocks) break Axis 3 SSOT (`0.928645 -> 0.680010`, `ssot_ok=false`), causing `singularity_arena --frontier` to return `AUTO_REVERT` (`exit 2`, standalone `e_value=22.42712`) despite `#2029` passing `24/24` |
| [#2067](https://github.com/josh-p-dev/Fractalpus/issues/2067) | **P1** | Arena (L2-B) | `run_frontier_suite(site_packages)` fails Axis 1 (`polyglot_swe=0.0`) in installed wheel due to missing `scripts/fractalpus_cli.py` |
| [#2068](https://github.com/josh-p-dev/Fractalpus/issues/2068) | **P1** | Crucible (L2-B) | `capabilities --verify-live` (`23/24`) & `organ_activation_audit --strict` (`8/9`, `budget_ledger_privacy=HALF_WIRED`) exit `1` on fresh uninitialized clone (whereas `init`-ed repos pass `24/24` & `9/9`) |
| [#2069](https://github.com/josh-p-dev/Fractalpus/issues/2069) | **P2** | Crucible (L2-A+B) | `doctor --fix --dry-run` exits `1` on warn-only repo & plain `doctor` median (`1724.48ms`) still exceeds `<1s` target (follow-up to `#2032`) |
| [#2070](https://github.com/josh-p-dev/Fractalpus/issues/2070) | **P2** | Crucible (L2-A) | `exorcise --live-jev` omits persisted JSON receipt/`call_id`s & merges adjacent `.cursorrules` lines into one Bucket A unit (follow-up to `#2030`) |
| [#2071](https://github.com/josh-p-dev/Fractalpus/issues/2071) | **P2** | Crucible (L2-A) | `architect scan --json` still recommends single `618`-LOC cell while `architect plan` splits into 3 method-group cells (follow-up to `#2031`) |

### Actionable Wave 11 / `v3.7.0` Recommendations
1. **Unblock `singularity_arena --frontier` `PROMOTE` first (`#2066`, P1):** Remove the duplicate `except ImportError:` pricing fallback blocks in `fractalpus/specialization/constants.py:21-23` and `fractalpus/specialization/jev_scorer.py:39-41` so Axis 3 SSOT returns to `ssot_ok=true` (`>=0.928`).
2. **Fix Installed-Wheel Arena & Fresh-Clone Parity (`#2067`, `#2068`, P1):** Resolve `polyglot_swe` CLI lookup in `site-packages` without requiring `scripts/fractalpus_cli.py`, and handle uninitialized repos cleanly in `capabilities --verify-live` / `organ_activation_audit --strict`.
3. **Eliminate Public-Doc Drift at Source (`#2062`, `#2063`, `#2064`, P1/P2):** Sync `README.md`, `docs/AGENT-SETUP.md`, and `llms.txt:34` from SSOT generators and fix `check_public_hygiene.py` AST CLI command counting (`51 -> 62`).
4. **Close Remaining P2 Crucible Polish (`#2069`, `#2070`, `#2071`, `#2058`):** Return exit `0` on warn-only `doctor --fix --dry-run` and bring plain `doctor` under `<1s`; persist `exorcise` JSON receipts with explicit `call_id`s and line-level `.cursorrules` chunking; align `architect scan --json` with `architect plan` method-group splits and accept positional `.`.
