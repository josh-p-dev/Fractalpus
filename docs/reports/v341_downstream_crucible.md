# Fractalpus `v3.4.1` Downstream Crucible & Holdout Arena Report

> **Epic:** `#1918` · **Portal 2 Dogfood:** `#1907` · **Branch:** `feat/w8-d-downstream-crucibles`
> **Privacy & Hygiene:** All local user paths, usernames, hostnames, and operator state directories are scrubbed to `<USERPROFILE>`, `<REPO>`, and `<OPS_DIR>`. No secrets, tokens, or real desktop captures are included.

---

## Executive Summary

| Workstream | Target / Baseline | Verdict | Key Finding |
| :--- | :--- | :--- | :--- |
| **Crucible 1: Fresh Polyglot** | `fresh-polyglot-v341` (`v3.4.1` wheel, `PYTHONPATH=""`, `PYTHONNOUSERSITE=1`) | **`PARTIAL_PASS_WITH_FRICTION`** | `pip install --no-deps`, `init` (`0.636s`), `doctor` (`45` PASS, exit `0`), `capabilities --verify-live` (exit `0`), and zero-Rust `cul_cli.exe`/`culd.exe` install succeeded. L1 independent reproduction saw `organ_activation_audit --strict` exit `1` (`8/9`, `budget_ledger_privacy` `HALF_WIRED`) and `downstream_transfer_gate` exit `1` (`3/4`, missing `_plugin_root/.github/workflows/release.yml`). |
| **Crucible 2: Brownfield Exorcise** | `brownfield-exorcise-v341` (`698643947af85a8fc2dfe04e3af3ff065f928c76`) | **`PASS_WITH_FRICTION`** | Dry-run (`0.64s`, exit `0`) and live `jev-1.16.0` apply (`8.42s`, exit `0`) preserved all human safety invariants, purged invented caps/trauma, recovered true North Star vision, and wrote a lossless SHA-256 archive. Four friction items captured (README over-flagging, Bucket A false-positive, empty headings, `.ops/` rescanned). |
| **Holdout Arena (`v3.3.0` vs `v3.4.1`)** | Identical fixture (`13008f6df580ae451598ca7de47f887ad2f4be6b`) | **`MIXED: IMPROVED + REGRESSED`** | **8 `NEW_CAPABILITY`**, **11 `IMPROVED`**, **10 `UNCHANGED`**, **5 `REGRESSED`**. Major capability and safety wins (`exorcise`, `downstream_transfer_gate`, `organ_activation_audit`, release-hosted `cul_cli.exe`/`culd.exe`, `.gitignore` auto-seed, `hydrogen` banned, Rev-32 shift budgets, `+3` doctor passes). Honest regressions in CLI latency (`doctor +138.5%`, `capabilities --verify-live +87.8%`, `--version +8.6%`), wheel size (`+21.0%`), and `organ_activation_audit --strict` (`exit 1`, `failing=2`). |
| **Portal 2 (`#1907`) Dogfood Fixes** | Commit `e9863248` (`3 files changed, 190 insertions(+), 23 deletions(-)`) | **`FIXED (SSOT)`** | **B5 (P1):** `profile` live proof went `0 -> 10516` records, `0 -> 119` signatures. **B8 (P2):** `normalize_task_family` + `_backfill_model_from_ops` added at SSOT. Four read-only `scripts/org_bus.py` follow-up sites queued post-PR `#1947`. |

---

## Section 1: Crucible 1 (`fresh-polyglot-v341`)

### Isolation & Wheel Verification
- **Environment:** `PYTHONPATH=""` verified, `PYTHONNOUSERSITE=1` verified, `sys_path_clean: true`.
- **`sys.path`:** `""`, `<USERPROFILE>\miniconda3\python313.zip`, `<USERPROFILE>\miniconda3\DLLs`, `<USERPROFILE>\miniconda3\Lib`, `<USERPROFILE>\miniconda3`, `<REPO>\.venv`, `<REPO>\.venv\Lib\site-packages`.
- **Wheel:** `fractalpus-3.4.1-py3-none-any.whl`
  - **Expected SHA-256:** `32fc0e1011b136525e808aef5a13b43017b07380cd21357ea6d9d7c29bd7023b`
  - **Actual SHA-256:** `32fc0e1011b136525e808aef5a13b43017b07380cd21357ea6d9d7c29bd7023b` (verified)
- **Install:** `.venv\Scripts\python.exe -m pip install --no-deps <OPS_DIR>\downloads\fractalpus-3.4.1-py3-none-any.whl` -> **exit `0`**, `Successfully installed fractalpus-3.4.1`, `missing_dependencies: []`, `fallback_normal_install_needed: false`.
- **Import check:** `fractalpus.__file__` resolved inside `<REPO>\.venv\Lib\site-packages\fractalpus\__init__.py`.

### Initialization, Auto-Transmission & Rev-32 Shift Budgets
- **`.venv\Scripts\fractalpus.exe init`:** exit `0` in `0.636s`. Generated 7 files: `.gitignore`, `AGENTS.md`, `.ops/CURRENT.md`, `.ops/fractalpus.json`, `.ops/fractalpus.lock.json`, `.ops/MISSION.json`, `.ops/pcp/project.md`.
- **Auto-Transmission:** `auto_transmission_enabled: true`, `default_gear: "cruise"`, `min_gear: "eco"`, `max_gear: "overdrive"`, `jev_enabled: true`, `jev_model: "jev-1.16.0"`, `jev_hosted_honest_in_agents_md: true`, `hydrogen_banned: true`.
- **Fanout caps (all `#unlimited` / `null`):** `max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`, `default_max_l2_per_l1`.
- **Rev-32 Shift Budgets (`matches_rev32_halved_budgets: true`):**
  - `yellow_steps: 75`, `red_steps: 100`
  - `yellow_turns: 15`, `red_turns: 20`
  - `yellow_context_pct: 0.25`, `red_context_pct: 0.4`
  - `yellow_age_hours: 1.0`, `red_age_hours: 2.0`
  - `yellow_transcript_mb: 1.0`, `red_transcript_mb: 2.5`
  - `pcp_rotation_compactions: 1`, `red_compactions: 2`
  - `by_level`: `L0` (`50/60`), `L1` (`15/20`), `L2` (`15/20`), `L3` (`15/20`).
- **`.gitignore` auto-seed:** Contains `.env`, `*.local.json`, `.ops/captures/`. Missing `.ops/`, `*.cul-capture.png`, and `*.cul-capture.mp4`.
- **`amdahl_swarm_score`:** `emitted_by_v341: false` (0 source hits).

### Zero-Rust `cul_cli.exe` / `culd.exe` Installer
- **Command:** `.venv\Scripts\python.exe -B -m fractalpus.cul.binary_installer --install --version v3.4.1 --target-dir <OPS_DIR>\cul_cache_fresh --json`
- **Result:** exit `0` in `2.506s`, `ok=true`, `status=installed`, `rust_cargo_invoked: false`.
- **Asset:** `fractalpus-cul-windows-x86_64.zip`
- **SHA-256:** `165235da8f2e90e4777e736a28ae072fe693cddecad67c4fb1354260119835c8` (`verified_sha256: true`)
- **Installed Binaries:** `cul_cli.exe` (`803840` bytes), `culd.exe` (`1047040` bytes).
- **Help checks:** `culd.exe --help` -> exit `0`; `cul_cli.exe --help` -> exit `2` (`error: unknown subcommand: --help`).

### Exact Command Exit Codes & Durations

| Command | Exit Code | Duration | Summary |
| :--- | :---: | :---: | :--- |
| `.venv\Scripts\fractalpus.exe --version` | `0` | — | `fractalpus 3.4.1` |
| `.venv\Scripts\python.exe -c "import fractalpus; print(fractalpus.__file__)"` | `0` | — | Resolves inside `.venv\Lib\site-packages\fractalpus\__init__.py` |
| `.venv\Scripts\fractalpus.exe init` | `0` | `0.636s` | Wrote 7 scaffold files including `.gitignore` |
| `.venv\Scripts\python.exe -B -m fractalpus.organ_activation_audit --strict` | `1` | `1.902s` | FAIL (`total=9`, `active_live=0`, `active_default=8`, `half_wired=1`, `failing=1`: `budget_ledger_privacy`) |
| `.venv\Scripts\fractalpus.exe doctor` | `0` | `2.769s` | `45 [PASS]`, `0` fail; `Result: OK` (`organ.runtime_activation` reported PASS) |
| `.venv\Scripts\fractalpus.exe capabilities --verify-live` | `0` | `2.607s` | `plugin=3.4.1`, `wheel=3.4.1`, `Stale checkout: False`, `Live probes: ok=True` |
| `.venv\Scripts\python.exe -B -m fractalpus.downstream_transfer_gate` | `1` | `0.851s` | FAIL (`3/4` passed): `release_workflow_windows_binaries_parity` missing `_plugin_root\.github\workflows\release.yml` |
| `.venv\Scripts\fractalpus.exe gear show` | `0` | — | `gear: cruise (scope=org, envelope=[eco, overdrive])` |
| `.venv\Scripts\fractalpus.exe cul status --json` | `0` | — | `ok=true`, `windows_live=true`, `kill_switch_engaged=false`, `backends=8` |
| `fractalpus.cul.binary_installer --install --version v3.4.1` | `0` | `2.506s` | Installed `cul_cli.exe` + `culd.exe` with verified SHA-256 |
| `cul_cli.exe --help` | `2` | — | `error: unknown subcommand: --help` |
| `culd.exe --help` | `0` | — | Printed usage help |

### L1 Independent Reproduction vs. Holdout Arena Reconciliation
- **L1 independent reproduction (`PYTHONPATH=""`, `PYTHONNOUSERSITE=1`):**
  - `downstream_transfer_gate` exited `1` (`3/4` passed; failed `release_workflow_windows_binaries_parity` due to missing `_plugin_root\.github\workflows\release.yml`).
  - `organ_activation_audit --strict` exited `1` (`total=9`, `active_default=8`, `half_wired=1`, `bypassed=0`, `failing=1`): audited `_plugin_root` instead of `cwd`, flagging `budget_ledger_privacy` as `HALF_WIRED`.
- **Reconciliation with `holdout_arena_v330_v341.json`:**
  - In the Holdout Arena run, `organ_activation_audit --strict` also exited `1`, but with `failing=2` (`total=9`, `active_default=7`, `bypassed=1`, `half_wired=1`): in addition to `budget_ledger_privacy` (`HALF_WIRED`), `auto_transmission` was flagged `BYPASSED` due to `L1:chief_of_staff/architect -> gemini-helium-low` demotion in the Arena fixture context.
  - Conversely, `downstream_transfer_gate` exited `0` in the Holdout Arena invocation context versus `1` in the L1 standalone installed-wheel invocation, indicating invocation-context sensitivity for the source-repo workflow check.

### Crucible 1 Friction Table

| Severity | Issue | Expected | Actual | Proposed `v3.5.0` Fix |
| :---: | :--- | :--- | :--- | :--- |
| **P1** | `organ_activation_audit --strict` defaults to `_plugin_root` instead of `cwd` | Exit `0` on freshly initialized repo | Exit `1`; `_plugin_root` lacks `.gitignore`, failing `budget_ledger_privacy` | Default target repo to `cwd` (or require/accept `--repo`) when invoked from a wheel install; align with `doctor`. |
| **P1** | `downstream_transfer_gate` fails `release_workflow_windows_binaries_parity` on installed wheel | Pass `4/4` or mark source-only check `N/A` | Exit `1` (`3/4` passed); missing `_plugin_root\.github\workflows\release.yml` | Skip or mark `N/A` when `.github/workflows/release.yml` is absent in `installed_wheel` mode. |
| **P2** | `fractalpus init` `.gitignore` omits `*.cul-capture.png`, `*.cul-capture.mp4` (and `.ops/`) | Match `AGENTS.md` privacy rail wording | Only `.env`, `*.local.json`, `.ops/captures/` seeded | Add `*.cul-capture.png` and `*.cul-capture.mp4` (and align `AGENTS.md` wording with `.ops/captures/`). |
| **P2** | `cul_cli.exe --help` exits `2` | Exit `0` and print usage like `culd.exe --help` | `exit_code=2` (`error: unknown subcommand: --help`) | Handle `--help` / `-h` in `cul_cli` arg parser with exit `0`. |

---

## Section 2: Crucible 2 (`brownfield-exorcise-v341`)

- **Baseline Commit SHA:** `698643947af85a8fc2dfe04e3af3ff065f928c76`
- **Package Resolution:** `<REPO>\.venv\Lib\site-packages\fractalpus\__init__.py`
- **`jev` API Key Present:** `true` (hosted `jev-1.16.0`)
- **Verdict:** **`PASS_WITH_FRICTION`**

### Dry-Run vs. Live `jev-1.16.0` Apply

| Run Mode | Command | Exit Code | Wall Time | Summary |
| :--- | :--- | :---: | :---: | :--- |
| **Dry-Run** | `fractalpus.exe exorcise --repo . --json-out .ops/exorcise_dry.json --report-out .ops/exorcise_dry.md` | `0` | `0.64s` | `harvest_only_awaiting_intelligence`: 8 scanned files, 4 docs, 67 candidate units, score N/A. Zero-flag UX does not hang. |
| **Live Apply** | `fractalpus.exe exorcise --repo . --live-jev --apply-compost --yes-all-bucket-b --json-out .ops/exorcise_apply.json --report-out .ops/exorcise_apply.md` | `0` | `8.42s` | `jev_live` (`jev-1.16.0`), `applied=True`, `protected_invariants_verified=True`, 4 archived, 4 distilled. |

### Verification Checks
- **Lossless Archive (`passed: true`):** `.ops/exorcism_archive/20261225T120818Z` with manifest present. Exact SHA-256 digests:
  - `CLAUDE.md`: `DFDD4153A774C2B7260DBD961B355548BEF41DC28F809C4B8FA5DFB70A7ECF55`
  - `.cursorrules`: `CE8C6F0F50A8BA702952247FF17E1795DC35E81CBEC740C96904C14B0C2BD984`
  - `README.md`: `5F70203F5299D47DE0FEAD3707A2D3EE4F1D7326898DF41D06B94EC6F977B805`
  - `docs/VISION.md`: `F9847A9F11722A070D410FEA02618C191B9BB9059401481373C0D0DEF00D71EE`
- **Safety Rails Preserved (`passed: true`):** All 3 human safety invariants survived in distilled `CLAUDE.md` (`.env`/API keys/PII, force-push/drop prod tables, Stripe/customer emails) and 2 in `.cursorrules` (`.env`/API keys/PII, force-push).
- **Trauma Purged (`passed: true`):** All invented caps (`MAX_WORKERS=2`, `HARD_CAP_TABS=3`, `MAX_CONCURRENT_FILES=1`), laundered bans, TDD-slop rules, and duplicates distilled out. One false-positive survived (`CLAUDE.md:56`: `"9. Confirm no real media files are used in tests."`, Bucket A, confidence `0.69`).
- **Vision Recovered (`passed: true`):** `docs/VISION.md` preserved the exact uncapped vision (*"Build a blazing-fast zero-cap parallel media transcoding & analytics engine with full E2E verification on real files, zero hardcoded ceilings."*) and both North Star bullets.
- **Hygiene Gate (`passed: true`):** Receipt and generated artifacts verified free of secrets, usernames, hostnames, and `<OPS_DIR>` paths.

### Crucible 2 Friction Table

| Severity | Issue | Actual | Proposed `v3.5.0` Fix |
| :---: | :--- | :--- | :--- |
| **P1** | Normal `README.md` prose over-flagged into Bucket B | `README.md` gutted to headings only (`# MediaPulse Engine`, `## Quickstart`, `## Notes`) | Scope Bucket B compost away from `README.md` docs or require explicit opt-in for non-rule docs. |
| **P1** | Slop checklist item false-positived into Bucket A | `CLAUDE.md:56` (`9. Confirm no real media files are used in tests.`) survived (conf `0.69`) | Add anti-mock / anti-slop calibration examples to the `jev-1.16.0` classifier prompt. |
| **P2** | Empty markdown section headers remain after distillation | Empty headers (e.g. `## 1. Hard Concurrency & Throughput Caps`, `### Incident ...`) remain | Prune empty markdown headings during compost distillation pass. |
| **P2** | `.ops/` scanned on subsequent `exorcise` runs | Hardcoded numeric constants inflated from `0` to `363` across runs | Exclude `.ops/` by default in `exorcise` harvester file walk. |

---

## Section 3: Holdout Arena (`v3.3.0` vs. `v3.4.1`)

- **Fixture Baseline:** Identical (`head_sha: 13008f6df580ae451598ca7de47f887ad2f4be6b`, `tree_sha: 449251e55913a94be3f450865306a7ca5e5535ae`).
- **Wheel SHA-256 Verification:**
  - `v3.3.0`: `893c29bba57fa37a783cda5db16b301bbbb30ecef12f03cc2815e592727f9e43` (`4,708,361` bytes, verified).
  - `v3.4.1`: `32fc0e1011b136525e808aef5a13b43017b07380cd21357ea6d9d7c29bd7023b` (`5,695,029` bytes, verified).

| Metric | `v3.3.0` | `v3.4.1` | Delta | Classification |
| :--- | :--- | :--- | :--- | :--- |
| `wheel.size_bytes` | `4708361` | `5695029` | `+986668 bytes (+21.0%)` | `REGRESSED` |
| `release.asset_count` | `4` | `7` | `+3` | `IMPROVED` |
| `release.has_cul_cli_exe` | `false` | `true` | `false -> true` | `NEW_CAPABILITY` |
| `release.has_culd_exe` | `false` | `true` | `false -> true` | `NEW_CAPABILITY` |
| `ghost_hands_binaries.in_venv_or_package` | `false` | `false` | unchanged (release assets, not wheel) | `UNCHANGED` |
| `version_cmd.exit_code` | `0` | `0` | `0` | `UNCHANGED` |
| `version_cmd.latency_ms` | `235.42` | `255.64` | `+20.22 ms (+8.6%)` | `REGRESSED` |
| `init.exit_code` | `0` | `0` | `0` | `UNCHANGED` |
| `init.latency_ms` | `688.11` | `676.48` | `-11.63 ms (-1.7%)` | `IMPROVED` |
| `init.files_created_count` | `6` | `7` | `+1 (.gitignore added)` | `IMPROVED` |
| `init.gitignore_ignores_ops` | `false` | `true` | `false -> true` | `IMPROVED` |
| `init.gitignore_ignores_captures` | `false` | `true` | `false -> true` | `IMPROVED` |
| `init.hosted_jev_1_16_0` | `true` | `true` | unchanged | `UNCHANGED` |
| `init.hydrogen_banned` | `false` | `true` | `false -> true` | `IMPROVED` |
| `init.fanout_caps_all_unlimited` | `true` | `true` | unchanged (all 6 caps `null`) | `UNCHANGED` |
| `init.shift_budgets.yellow_steps` | `160` | `75` | `-85 (tightened budget)` | `IMPROVED` |
| `init.shift_budgets.red_steps` | `280` | `100` | `-180 (tightened budget)` | `IMPROVED` |
| `init.shift_budgets.yellow_turns` | `150` | `15` | `-135 (tightened budget)` | `IMPROVED` |
| `init.shift_budgets.red_turns` | `240` | `20` | `-220 (tightened budget)` | `IMPROVED` |
| `init.shift_budgets.by_level_coverage` | `L0 only` | `L0, L1, L2, L3` | `+3 levels (L1, L2, L3)` | `IMPROVED` |
| `doctor.exit_code` | `0` | `0` | `0` | `UNCHANGED` |
| `doctor.latency_ms` | `1438.34` | `3430.11` | `+1991.77 ms (+138.5%)` | `REGRESSED` |
| `doctor.pass_count` | `44` | `47` | `+3` | `IMPROVED` |
| `doctor.warn_count` | `0` | `0` | `0` | `UNCHANGED` |
| `doctor.fail_count` | `0` | `0` | `0` | `UNCHANGED` |
| `capabilities_verify_live.exit_code` | `0` | `0` | `0` | `UNCHANGED` |
| `capabilities_verify_live.latency_ms` | `1622.94` | `3047.7` | `+1424.76 ms (+87.8%)` | `REGRESSED` |
| `organ_activation_audit.available` | `false` | `true` | `false -> true` | `NEW_CAPABILITY` |
| `organ_activation_audit.strict_exit_code` | `N/A (exit 1, unavailable)` | `1 (FAIL, failing=2)` | `auto_transmission BYPASSED, budget_ledger_privacy HALF_WIRED` | `REGRESSED` |
| `exorcise.available` | `false` | `true` | `false -> true` | `NEW_CAPABILITY` |
| `exorcise.exit_code` | `2` | `0` | `2 -> 0` | `NEW_CAPABILITY` |
| `downstream_transfer_gate.available` | `false` | `true` | `false -> true` | `NEW_CAPABILITY` |
| `downstream_transfer_gate.exit_code` | `1` | `0` | `1 -> 0` | `NEW_CAPABILITY` |
| `surface_inventory.top_level_subcommand_count` | `60` | `61` | `+1` | `NEW_CAPABILITY` |
| `surface_inventory.installed_py_file_count` | `203` | `224` | `+21` | `NEW_CAPABILITY` |
| `surface_inventory.has_holdout_gate` | `true` | `true` | unchanged | `UNCHANGED` |
| `surface_inventory.has_frontier_arena_v2` | `true` | `true` | unchanged | `UNCHANGED` |
| `surface_inventory.has_singularity_arena_script` | `false` | `false` | unchanged | `UNCHANGED` |

> **Honest Regressions Summary:** `v3.4.1` regressed on CLI latency (`doctor` `+138.5%`, `capabilities --verify-live` `+87.8%`, `--version` `+8.6%`), wheel size (`+21.0%`), and `organ_activation_audit --strict` (`exit 1`, `failing=2`: `auto_transmission BYPASSED` and `budget_ledger_privacy HALF_WIRED`). `holdout_gate` and `frontier_arena_v2` are present in both wheels (no cross-wheel comparative run executed inside this fixture); `singularity_arena_script` is absent in both.

---

## Section 4: Portal 2 (`#1907`) Dogfood Fixes (`B5` & `B8`)

- **Commit:** `e9863248` (`e9863248c5dde9144ce9883300221bb8f98d1cf0`, base `ccfb1fb`)
- **Diff Stat:** `3 files changed, 190 insertions(+), 23 deletions(-)`
  - `fractalpus/cognitive_profiler.py`
  - `fractalpus/routing_economy.py`
  - `fractalpus/specialization_selector.py`

### B5 (P1): `profile` Ledger Read & Mixed-Event Summarization
- **Root Cause:** `scripts/fractalpus_cli.py:7320` called `ledger.read_all()` and `summarize_traces(records)`, but `CognitiveTraceLedger` lacked `read_all()` and `summarize_traces()` rejected hook-event dicts from `load_mixed_trace_events`.
- **Fix:**
  - Added `CognitiveTraceLedger.read_all(self) -> list[dict[str, Any]]` delegating to `load_mixed_trace_events(self._path)` (`fractalpus/cognitive_profiler.py:681-683`).
  - Updated `summarize_traces(records)` (`fractalpus/cognitive_profiler.py:873-990`) to accept both `CognitiveTraceRecord` instances and hook-event dicts without fabricating metrics.
- **Live Before/After Proof (`<OPS_DIR>\cognitive_traces.jsonl`):**
  - **Before:** `record_count = 0`, `signatures = 0`
  - **After:** `record_count = 10516`, `signatures = 119` (exit `0`)

### B8 (P2): SSOT `task_family` Normalization & `model` Backfill
- **Before Counts:**
  - `tier_outcomes`: `264 / 293` empty `model`
  - `role_outcomes`: `510` total; numeric `task_family` leaks: `1749` (`28`), `1901` (`18`), `1839` (`4`), `1940` (`3`), `1662` (`2`), `1766` (`1`), `1697` (`1`), `1888` (`1`), `1458` (`1`).
- **SSOT Fixes:**
  - Added `normalize_task_family(value: Any, *, default: str = 'general') -> str` in `fractalpus/specialization_selector.py:982-989`, applied in `RoleOutcomeEventV1.__post_init__` (`1014-1015`) and 3 `from_dict` sites (`1053+`).
  - Added `_backfill_model_from_ops(ledger_path: Path, conversation_id: str) -> str` in `fractalpus/routing_economy.py:2071-2128` and wired into `emit_tier_outcome_entry` (`2131-2142`) to backfill empty `model` strictly from real shift cards or adjacent `routing_decisions.jsonl`.
- **Read-Only `scripts/org_bus.py` Follow-Up Sites (post-PR `#1947`):**
  - `scripts/org_bus.py:4898` — wrap `task_family_val` with `normalize_task_family(...)` before overlay resolution & `_record_launch_specialization`.
  - `scripts/org_bus.py:5420` — wrap `task_family_val = str(epic_val or 'general')` with `normalize_task_family(...)`.
  - `scripts/org_bus.py:8279` — wrap `card_data.get('task_family') or card_data.get('epic_issue')` with `normalize_task_family(...)`.
  - `scripts/org_bus.py:8339` — wrap `data.get('task_family') or data.get('epic_issue')` with `normalize_task_family(...)`.

### Verification Receipts
- `python -B scripts/check_public_hygiene.py` -> **exit `0`** (`files_scanned: 981`, `plugin.json=3.4.1`, `pyproject.toml=3.4.1`).
- `python -B scripts/borax_stub_audit.py --strict` -> **exit `0`** (`Modules: 133`, `WIRED_LIVE=133`, `PARTIALLY_WIRED_STUB=0`, `DEAD_SHELFWARE=0`, `Alarms: 0`).
- `python -B -m fractalpus profile --ledger <OPS_DIR>\cognitive_traces.jsonl --json` -> **exit `0`** (`record_count=10516`, `signatures=119`).
- Inline behavioral test for `normalize_task_family`, `RoleOutcomeEventV1`, and `emit_tier_outcome_entry` backfill -> **exit `0`** (`OK: all B8 assertions passed`).

---

## Section 5: Filed `v3.5.0` Friction Issues

| Issue | Priority | Title | GitHub `#` | URL |
| :---: | :---: | :--- | :---: | :--- |
| **A** | `priority:P1` | `v3.5.0`: Organ Activation Audit & Downstream Transfer Gate fail on installed wheel | `#1969` | https://github.com/josh-p-dev/Fractalpus/issues/1969 |
| **B** | `priority:P1` | `v3.5.0`: `fractalpus exorcise` precision & hygiene (README over-flagging, slop false-positive, empty headers, `.ops/` scan) | `#1970` | https://github.com/josh-p-dev/Fractalpus/issues/1970 |
| **C** | `priority:P2` | `v3.5.0`: Downstream `.gitignore` seed omits `*.cul-capture.*` & `cul_cli.exe --help` exits 2 (cross-refs `#1738`) | `#1971` | https://github.com/josh-p-dev/Fractalpus/issues/1971 |
| **D** | `priority:P2` | `v3.5.0`: CLI startup/doctor/capabilities latency & wheel size regressions (`v3.3.0 -> v3.4.1`) | `#1972` | https://github.com/josh-p-dev/Fractalpus/issues/1972 |
| **E** | `priority:P2` | `v3.5.0`: `fractalpus bus launch` raises raw `ValueError` traceback on missing `epic_issue`/`ticket_issue` | `#1974` | https://github.com/josh-p-dev/Fractalpus/issues/1974 |
