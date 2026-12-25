# v3.5.0 Live Dogfood Report — Layer-4 Sleep Autophagy & Ops Autopilot

- **Epic / Parent L1 / L2:** `#1992` / `#1993` (`W10-1A`: `#2009`, `W10-1B`: `#2010`, unified PR: `#2023`)
- **Branch:** `feat/w10-1-sleep-autophagy-ops-dogfood`
- **Target Version Audited:** `v3.5.0`
- **Scope:** Read-only & dry-run live dogfooding against `<repo_root>`, local-only antibody emission in `.ops/graveyard.jsonl`, hosted `jev-1.16.0` System-1 triage probe, and `<5s` Ops Autopilot benchmarking.

> **Public Hygiene Note:** All machine-local paths and usernames are replaced with canonical placeholders (`<repo_root>`, `<worktree>`, `<shifts_dir>`, `.ops/`). Raw captures and local graveyard logs remain strictly outside version control.

---

## 1. Layer-4 Sleep Autophagy (`W10-1A`, `#2009`) — Before / After Live `v3.5.0` Comparison

Commands exercised against `<repo_root>`:
- `python -B -m fractalpus.consolidation.autophagy` (baseline dry-run, fixed dry-run, Apply #1, Apply #2 idempotency check)
- `python -B -m fractalpus.consolidation.sleep_engine` (module import / `RuntimeWarning` check)

| Metric | Baseline `v3.5.0` | Fixed Dry-Run | Fixed Apply #1 | Fixed Apply #2 (Idempotent) | Delta |
|---|---:|---:|---:|---:|---|
| `wall_clock_ms` | `17,877.99` | `14,892.38` | `12,717.60` | `12,354.98` | **-28.9% to -30.9%** |
| `stderr_bytes` (`RuntimeWarning`) | `1,214` (1 warning) | `0` | `0` | `0` | **0 warnings (consolidation modules)** |
| `entropy_score` | `174.5` | `48.5` | `48.5` | `48.5` | **-72.2%** |
| `cement_tests` flagged | `129` (11 exist, 118 deleted ghosts) | `11` (all exist) | `11` | `11` | **-118 ghost FPs** |
| `deleted_test_files_skipped` | N/A | `476` | `476` | `476` | **Cleanly skipped** |
| `ssot_drift` total | `48` | `36` | `36` | `36` | **-25.0% noise** |
| `pricing_rate` drifts | `11` | `5` | `5` | `5` | **-54.5% FPs** |
| `model_slug` drifts | `16` | `14` | `14` | `14` | **-2 tool/dir FPs** |
| `url` drifts | `6` | `3` | `3` | `3` | **-3 root/backtick FPs** |
| `filename_tuple` drifts | `3` | `2` | `2` | `2` | **-1 `.codex` mirror FP** |
| `entropy_reaper_pr.safe_candidates` | `521` | `365` | `365` | `365` | **-156 ghost/FP refs** |
| `rejected_immutable_rail_candidates` | `3` | `1` (`.github/workflows/ci.yml`) | `1` | `1` | **Fail-closed preserved** |
| `auto_merge_safe_allowed` | `False` | `False` | `False` | `False` | **Fail-closed preserved** |

### Hot-Loop Profiling (`<repo_root>`)

| Function | Before | After | Speedup / Note |
|---|---:|---:|---|
| `detect_cement_tests` | `673.3 ms` | `800.8 ms` | git log bound + disk `.is_file()` filter (`476` deleted skipped) |
| `scan_ssot_literal_drift` | `11,534.1 ms` | `13,526.8 ms` (isolated run) / `<12s` (warm apply) | `io=90.4ms`, `nonpy=129.6ms`, `pure ast.parse=4,887.7ms` across 324 Python files |
| `build_entropy_reaper_pr_plan` | `636.0 ms` | `105.8 ms` | **6.0x faster** (unique-path `check_path_immutable` cache) |

### Root-Cause Fixes Shipped in `W10-1A`
1. **Ghost/Deleted Test Filtering (`detect_cement_tests`):** Added `include_deleted: bool = False`, filtering to currently existing files (`(root / test_path).is_file()`) and returning `deleted_test_files_skipped: 476` on `<repo_root>`.
2. **SSOT Literal Drift Precision (`scan_ssot_literal_drift`):** Excluded `.codex` mirror directory; prioritized `ledger`/`pricing`/`budget` in `_SSOT_OWNER_HINTS` so `fractalpus/budget/ledger.py` owns Jev pricing & endpoint constants; filtered non-model tool/dir slugs (`claude-plugin`, `claude-code`, `claude-cli`, `claude-desktop`, `claude-hooks`), backticked/bare-root URLs, and false-positive `rate`/`cost` identifiers while preserving explicit `$0.042/1M` matching.
3. **Hot-Loop Caching:** Cached `check_path_immutable` by unique path in `build_entropy_reaper_pr_plan` (**6.0x faster**: `636.0 ms -> 105.8 ms`).
4. **Zero `runpy` `RuntimeWarning` (`fractalpus/consolidation/__init__.py`):** Converted eager package imports to PEP 562 module-level `__getattr__` lazy loading. Verified `stderr_bytes=0` for both `python -B -m fractalpus.consolidation.autophagy` and `python -B -m fractalpus.consolidation.sleep_engine`.
5. **Immutable Safety Rails:** `.github/workflows/ci.yml` rejected with `auto_merge_safe_allowed = False` and `immutable_rails_ok = False`.

---

## 2. Local `v2.0` HarvestedScar Graveyard Antibody Receipts

Written strictly locally to `.ops/graveyard.jsonl` (git-ignored; never committed):

| Run | Exit Code | `stderr_bytes` | Candidates | Appended | Deduped | Lines After | Receipt ID |
|---|---:|---:|---:|---:|---:|---:|---|
| Baseline (pre-apply) | — | — | — | — | — | `0` (file absent) | — |
| Apply #1 | `0` | `0` | `47` | **`47`** | `0` | `47` | `41092bdf01e2239a` |
| Apply #2 (Idempotent) | `0` | `0` | `47` | **`0`** | **`47`** | `47` | `6270007e55565d02` |

Sample appended `v2.0` `HarvestedScar` records:
- `scar-autophagy-64ec760b0f81` (P2, 14d/3w): `Cement test churn: tests/test_anti_sandbag_and_intent_expansion.py`
- `scar-autophagy-27063a303911` (P2, 14d/3w): `Cement test churn: tests/test_wheel_smoke_gate.py`
- `scar-autophagy-6ee0cb249d4c` (P2, 14d/3w): `SSOT literal drift (model_slug): MODEL_SLUG_JEV_1_16_0`
- `scar-autophagy-e9a93e2930dc` (P2, 14d/3w): `SSOT literal drift (model_slug): MODEL_SLUG_GEMINI_HELIUM_LOW`
- `scar-autophagy-bf83d09ba001` (P2, 14d/3w): `SSOT literal drift (url): URL_HTTPS_SLSA_DEV_PROVENANCE_V1`

---

## 3. Live `<5s` Ops Autopilot Benchmarks (`W10-1B`, `#2010`)

Command exercised against `<repo_root>`:
- `python -B -m fractalpus.smartscripts.ops_autopilot --mode <mode> --repo-root <repo_root> --json`

| Mode | Exit | BEFORE `elapsed_ms` | AFTER `elapsed_ms` | `within_5s_budget` | `protected_active_cards` | `would_archive_cards` | `would_remove_wt` | `skipped_wt` | `stale_issues` | `RuntimeWarning` |
|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---|
| `merge-train` | `0` | `497.94` | `513.02` | `True` | n/a | n/a | n/a | n/a | n/a | Yes (see `#2024`) |
| `ci-triage` | `0` | `432.88` | `506.72` | `True` | n/a | n/a | n/a | n/a | n/a | Yes (see `#2024`) |
| `hygiene-reap` | `0` | `1513.83` | **`1138.17`** | `True` | `0` (pre-polish) | `1 -> 2603` | `2` | `7 -> 8`* | `2 -> 1` | Yes (see `#2024`) |
| `all` (W10-1B baseline) | `0` | `2607.39` | **`1331.20`** | `True` | `0` (pre-polish) | `1 -> 2603` | `2` | `7 -> 8`* | `2 -> 1` | Yes (see `#2024`) |
| `all --release-on-milestone` | `0` | `3849.28` | **`3509.88`** | `True` | `0` (pre-polish) | `1 -> 2603` | `1* -> 2` | `8`* | `2 -> 1` | Yes (see `#2024`) |
| `all` (post `@ops-polish` active bus-card fix) | `0` | `2607.39` | **`1835.82`** | `True` | **`17`** | **`2631`** | **`0`** | **`13`** | **`0`** | Yes (see `#2024`) |

- `all` dry-run improved **~1.96x** (`2607.39 ms -> 1331.20 ms`, well inside `<5s` budget).
- `hygiene-reap` now resolves `<shifts_dir>` from `.ops/fractalpus.json` (`paths.shifts_dir`) and excludes open `type:epic` issues from `stale_issues` (`2 -> 1`).
- \*A concurrent sibling worktree (`<worktree>/w10-3-l2-public-audit`) toggled clean/dirty during measurement.
- `all --release-on-milestone` correctly reported `ready_to_release=False`, `tag_exists=True`, `version=3.5.0`.

### Key Root-Cause Fixes Shipped in `W10-1B`
1. **Hosted `jev-1.16.0` wire schema fix (`ops_pack.py`):** Replaced invalid `question`/`choices` payload with `jev_adapter.py` / `jev_s1_adapter.py` `choice` schema (`instructions` + `criteria`), invoking `ask_s1_pack` with `caller_scope="fractalpus.smartscripts.ci_triage"`, surfacing explicit `error_reason` on fallback, and emitting per-PR `jev_receipt` plus `total_jev_cost_usd`.
2. **Configurable `paths.shifts_dir` resolution (`ops_pack.py`):** Added `_resolve_shifts_dir(repo_root, shifts_dir)` falling back to `<repo_root>/.ops/shifts`.
3. **Shift-card protection & stale-issue precision (`ops_pack.py`):** Protected active L0/L1 cards (including omitted-`"status"` bus cards where `retired` is not `True`) and pinned cards; excluded open `type:epic` issues from `stale_issues`.
4. **Parallel I/O & removed arbitrary threadpool caps (`ops_pack.py`, `ops_autopilot.py`):** Removed `min(len(...), 8)` / `min(len(...), 12)` caps; parallelized independent reads in `run_shift_hygiene_reaper` and dry-run steps in `run_autopilot_cycle(mode="all")` via `ThreadPoolExecutor` while keeping deterministic result ordering and mutations on the main thread.
5. **Empty `headRefOid` guard (`ops_pack.py`):** Only append `--match-head-commit <sha>` when `head_sha` is non-empty; immutable-rail fail-closed checks and `_assert_no_delete_branch` remain locked.

---

## 4. Hosted `jev-1.16.0` System-1 Triage Inference Receipt

Read-only synthetic failing-PR fixture calling the live hosted `ask_s1_pack` API (no mock `jev_fn`, zero GitHub mutation):

- **Billing Honesty:** This call executed against the **hosted `jev-1.16.0` API** and incurred metered API usage (never local-only or `$0`).
- `classification`: `"trivial_single_file_fix"`
- `jev_used`: `true`, `jev_fallback_used`: `false`
- `call_id`: `"01a2ad6c-021b-7000-b40f-96bdfbff4bbc"`
- `answered_model`: `"jev-1.16.0"`
- `latency_ms`: `166.0`
- `input_tokens`: `480`
- `output_tokens`: `62`
- `estimated_cost_usd`: `2.016e-05`
- `pricing_basis`: `"typesafe_std_2027_0.042_per_1M_in_0_out"`
- `status`: `"ok"`
- `error_reason`: `null`
- `total_jev_cost_usd`: `2.016e-05`
- `errors`: `[]`

---

## 5. Actionable Entropy-Reaper PR Plan (Strictly Outside Wave 10 Sibling Globs)

### A. Live Existing Cement Tests (11 total — audit for refactor decoupling)

| Severity | Ratio | Touches | Path |
|---|---|---:|---|
| P1 | `0.9091` | `10/11` | `tests/test_packaging_and_hygiene.py` |
| P1 | `0.8000` | `4/5` | `tests/test_config_validation.py` |
| P1 | `0.7500` | `3/4` | `tests/test_organ_activation_audit.py` |
| P2 | `1.0000` | `3/3` | `tests/test_anti_sandbag_and_intent_expansion.py` |
| P2 | `1.0000` | `3/3` | `tests/test_wheel_smoke_gate.py` |
| P2 | `0.6667` | `2/3` | `tests/test_ci_router.py` |
| P2 | `0.6667` | `2/3` | `tests/test_ops_config_override_isolation.py` |
| P2 | `0.6000` | `3/5` | `tests/test_gear_shifting.py` |
| P2 | `0.5000` | `2/4` | `tests/test_exorcist_brownfield_rescue.py` |
| P2 | `0.5000` | `2/4` | `tests/test_fractalpus_config_and_cli.py` |
| P2 | `0.5000` | `2/4` | `tests/test_hook_contract_parity.py` |

*(0 of these 11 tests reside inside Wave 10 sibling `owned_globs`.)*

### B. Top Cross-Repo SSOT Drift Clusters (Strictly Outside Wave 10 Sibling Globs)

1. **Hosted Jev Endpoint & Pricing (Owner: `fractalpus/budget/ledger.py`):**
   - `url` `'https://api.typesafe.ai/v1/systemone'` (4 files; outside refs: `fractalpus/polyglot_onboard.py`, `scripts/check_public_hygiene.py`, `scripts/quick_onboard.py`)
   - `pricing_rate` `'0.5'` (3 files; outside refs: `fractalpus/cul/dogfood_native_gui.py`, `scripts/jev_adapter.py`)
   - `pricing_rate` `'2.0'` (3 files; outside refs: `fractalpus/cul/dogfood_native_gui.py`, `scripts/jev_adapter.py`)
   - `pricing_rate` `'0.042'` (2 files; outside ref: `fractalpus/specialization_selector.py`)
2. **Model Tier Slugs (Owner: `scripts/config_loader.py`):**
   - `'jev-1.16.0'` (34 files, 29 outside sibling globs)
   - `'gemini-helium-low'` (18 files, 16 outside)
   - `'gemini-helium-medium'` (14 files, 12 outside)
   - `'gemini-4-neon-high'` (13 files, 10 outside)
   - `'gemini-helium-high'` (11 files, 9 outside)
   - `'gpt-6.3-astra'` (11 files, 9 outside)
   - `'gemini-4-neon-low'` (5 files, 4 outside)
3. **API / Provenance URLs & Filename Tuples:**
   - `url` `'https://api.github.com/repos/'` (2 files; outside ref: `fractalpus/cul/binary_installer.py`)
   - `url` `'https://slsa.dev/provenance/v1'` (2 files; outside ref: `fractalpus/release_train.py`)
   - `filename_tuple` `'CHANGELOG.md,README.md,llms.txt'` (owner: `fractalpus/incremental_ci.py`, outside ref: `scripts/ci_router.py`)
   - `filename_tuple` `'pyproject.toml,requirements.txt,setup.cfg,setup.py'` (owner: `fractalpus/capability_discovery.py`, outside ref: `fractalpus/polyglot_onboard.py`)
4. **Immutable Rail Boundary (Fail-Closed Rejection — Do NOT Auto-Reap):**
   - `.github/workflows/ci.yml` (`ssot_drift`) — correctly rejected by `check_path_immutable`; `auto_merge_safe_allowed = False`.

---

## 6. Filed Follow-Up P2 GitHub Issues

| Issue | Title | Reason |
|---|---|---|
| `#2024` | `[P2][SmartScripts] Eliminate runpy RuntimeWarning on python -m fractalpus.smartscripts.ops_autopilot via PEP 562 lazy __getattr__` | Running `python -B -m fractalpus.smartscripts.ops_autopilot` emits `<frozen runpy>:128: RuntimeWarning` because `fractalpus/smartscripts/__init__.py` eagerly imports `ops_autopilot`. Left untouched in `W10-1` to respect sibling `W10-4` ownership; fix should convert `fractalpus/smartscripts/__init__.py` to PEP 562 lazy `__getattr__` loading matching `fractalpus/consolidation/__init__.py`. |
| `#2025` | `[P2][Autophagy] Entropy-Reaper Follow-Up: Cross-Repo Jev/Model SSOT Drift & High-Churn Test Decoupling` | Tracks high-confidence non-rail Entropy-Reaper candidates strictly outside `W10-1` `owned_globs` (`entropy_score=48.5`, `47` local `v2.0` graveyard antibodies): hosted Jev endpoint/pricing SSOT consolidation to `fractalpus/budget/ledger.py`, model slug SSOT consolidation to `scripts/config_loader.py`, duplicate filename tuples in `scripts/ci_router.py` and `fractalpus/polyglot_onboard.py`, and decoupling the top 3 P1 high-churn tests (`tests/test_packaging_and_hygiene.py`, `tests/test_config_validation.py`, `tests/test_organ_activation_audit.py`). `.github/workflows/ci.yml` remains strictly excluded. |

---

## 7. Verification Receipts

### `W10-1A` (`<worktree>/w10-1a-sleep-autophagy`)
- `python -B -m pytest tests/test_sleep_autophagy.py -q` -> **exit 0** (`10 passed`)
- `python -B scripts/borax_stub_audit.py --strict` -> **exit 0** (`Modules: 182 (WIRED_LIVE=181, PARTIALLY_WIRED_STUB=0, MODULAR_LIBRARY_CELL=1, DEAD_SHELFWARE=0), Alarms: 0 (P0=0, P1=0)`)
- `python -B scripts/anti_theater_guard.py --strict` -> **exit 0** (`OK: scanned 323 files (+38 test files), 0 findings.`)
- `python -B scripts/check_public_hygiene.py` -> **exit 0** (`Public Hygiene & Parity Check: PASS`, `files_scanned: 735`)

### `W10-1B` (`<worktree>/w10-1b-ops-autopilot`)
- `python -B -m pytest tests/test_ops_autopilot_smartscripts.py` -> **exit 0** (`23 passed in 10.12s`)
- `python -B scripts/borax_stub_audit.py --strict` -> **exit 0** (`182 WIRED_LIVE, 0 alarms`)
- `python -B scripts/anti_theater_guard.py --strict` -> **exit 0** (`scanned 323 files (+38 test files), 0 findings`)
- `python -B scripts/check_public_hygiene.py` -> **exit 0** (`PASS`, `735` files scanned)

### Unified `ops-polish` Receipt (`<worktree>/w10-1-unified`)
- Commit: `927a976cfda575b9e2b4bbafe9c263e2eba70a84` (`fix(ops): protect active bus shift cards with omitted status in hygiene reaper (#2023)`)
- `python -B -m pytest tests/test_ops_autopilot_smartscripts.py -q` -> **exit 0** (`24 passed`)
- Live dry-run `python -B -m fractalpus.smartscripts.ops_autopilot --mode all --repo-root <repo_root> --json`:
```json
{
  "elapsed_ms": 1835.82,
  "within_5s_budget": true,
  "protected_active_cards": 17,
  "would_archive_cards": 2631,
  "stale_issues": 0,
  "would_remove_wt": 0,
  "skipped_wt": 13,
  "errors": 0,
  "exit_code": 0
}
```
- Sub-step latencies: `hygiene-reap`: `1830 ms`, `merge-train`: `1234 ms`, `ci-triage`: `991 ms` (`scanned_prs: 0`, `triaged: []`, `jev_used: false`).
