# Jev System-1 Router & Bounded Visual Self-Repair

This document describes the three System-1 routing and self-repair components in Fractalpus, their verified CLI interfaces, Honesty Ladder separation, and fail-closed safety invariants.

---

## 1. System-1 Components

### 1.1 `scripts/jev_gates.py` — Ticket Router & Pre-CI / Receipt Gates
`scripts/jev_gates.py` provides pure-stdlib System-1 evaluation gates that default to dry-run mode (zero network calls, zero key reads) unless `--live` is passed (`scripts/jev_gates.py:1-6, 324-353`):
- **Pre-CI / Pre-Astra PR Gate** (`evaluate_pr_gate`, `scripts/jev_gates.py:303-430`): Evaluates `has_secret_or_leak`, `matches_issue_contract`, `slop_or_bloat_score`, and `needs_astra_sniper` over a bounded evidence slice (`build_evidence_slice`, `scripts/jev_gates.py:94-140`).
- **Proportional Astra Effort Router** (`resolve_proportional_sniper_effort`, `scripts/jev_gates.py:541-700`): Maps PR-gate verdicts, blast radius (`diff_loc`, `file_count`, `RISK_GLOBS`, `MECHANICAL_GLOBS`), audit pass decay (`pass_index >= 2`), and active org gear (`_GEAR_MAX_EFFORT`) to a concrete Codex effort (`skip`, `low`, `medium`, `high`, `xhigh`).
- **DONE.json Receipt Auditor** (`audit_done_receipt`, `scripts/jev_gates.py:740-800`): Verifies that completion claims match attached command/test receipts and flags `unit_only_claiming_live`.
- **Ticket Topology Router** (`classify_ticket_topology`, `scripts/jev_gates.py:1013` & `benchmark_ticket_routing`, `scripts/jev_gates.py:1197`): Classifies tickets into topology (`sniper_1hop`, `l2_l3_single`, `multi_l1_epic`), tier, gear, and Astra effort.

### 1.2 `scripts/ci_router.py` — `<5s` Deterministic CI Triage
`scripts/ci_router.py` is a stdlib-only deterministic CI router for wave pull requests (`scripts/ci_router.py:1-12`):
- **Wave PR Routing** (`route_wave_ci`, `scripts/ci_router.py:500-666`): Fetches failing job logs only when a check fails (never for passing or pending PRs, `scripts/ci_router.py:558-577`), extracts a compact failure excerpt (`extract_failure_excerpt`, `scripts/ci_router.py:81-108`), and routes it to the owning L1 slot.
- **L0 Wake Policy** (`scripts/ci_router.py:8-10, 620-658`): Wakes L0 only on `wave_merged` (all wave PRs merged) or `two_strike_escalation` (`STRIKE_ESCALATION_THRESHOLD = 2`).
- **Deterministic `<5s` Triage** (`classify_ci_failure`, `scripts/ci_router.py:302-341`; `_deterministic_classify`, `scripts/ci_router.py:208-299`): Classifies logs into `CI_FAILURE_CATEGORIES` (`flake_runner_latency`, `public_hygiene`, `borax_p0_stub`, `python_unit_regression`, `rust_compile_or_test`, `dependency_env`), extracts file/line/symbol/test_id pinpoints (`_extract_pinpoint`, `scripts/ci_router.py:128-172`), and builds structured remediation (`_build_remediation`, `scripts/ci_router.py:175-205`). `run_benchmark_triage` (`scripts/ci_router.py:367-387`) enforces `elapsed < 5.0` and `accuracy >= 0.90`.

### 1.3 `fractalpus/ghost_hands/visual_repair.py` + `fractalpus/ghost_hands/visual_qa_engine.py` — Closed-Loop Visual Self-Repair
`VisualRepairEngine` (`fractalpus/ghost_hands/visual_repair.py:189-328`) implements a bounded Tier-3 visual repair loop (`detect -> propose_fix -> apply_in_sandbox -> reverify`) wired to `JevVisualPyramid` and `visual_qa_engine.py` safety primitives:
- **Detection & Reverification**: Renders HTML/SVG fixtures deterministically (`_render_ui_fixture_png`, `fractalpus/ghost_hands/visual_repair.py:79-128`) and inspects defects via `JevVisualPyramid.inspect_visual_defects`.
- **Sandbox Isolation**: Writes repaired HTML only to `sandbox_dir` (`<stem>.repaired.html`), never mutating the source target (`fractalpus/ghost_hands/visual_repair.py:267-293`).
- **DOM & Visual QA Engine** (`VisualQaEngine`, `fractalpus/ghost_hands/visual_qa_engine.py:1104`, `run_visual_qa`, `fractalpus/ghost_hands/visual_qa_engine.py:1505`): Provides local HTML/SVG parsing, loopback-only HTTP/HTTPS fetching, tile hashing via `scripts.jev_tile_search`, and `verify_kill_switch_fail_closed` (`fractalpus/ghost_hands/visual_qa_engine.py:1046`).

---

## 2. CLI Flags (Verified from Source)

### 2.1 `scripts/jev_gates.py` (`_build_arg_parser`, `scripts/jev_gates.py:1290-1320`)
- **Top-level flags**:
  - `--live`: Invoke the live hosted Typesafe AI Jev API (`https://api.typesafe.ai`, model `jev-1.16.0`; defaults to dry-run offline heuristics with zero network).
  - `--model`: Model identifier (default: `jev_adapter.DEFAULT_MODEL`).
  - `--base-url`: API base URL (default: `jev_adapter.DEFAULT_BASE_URL`).
- **Subcommands**:
  - `pr-gate`: `--files` (`nargs="*"`), `--diff-file`, `--issue-contract`
  - `audit-done`: `--file` (required, path to `DONE.json`)
  - `route-ticket`: `--title` (required), `--body`, `--files` (`nargs="*"`), `--labels` (`nargs="*"`)
  - `benchmark-tickets`: `--tickets-file`, `--min-accuracy` (float, default `0.85`)
  - `smoke`: (no subcommand flags; runs minimal non-secret gate smoke check)

### 2.2 `scripts/ci_router.py` (`build_parser`, `scripts/ci_router.py:1146-1194`)
- `--manifest`: Path to JSON wave manifest.
- `--wave`: Wave identifier when not using `--manifest` (default: `default-wave`).
- `--pr`: PR mapping as `<number>:<owner_l1>` or `<number>:<branch>:<owner_l1>` (repeatable).
- `--repo`: Optional `owner/repo` slug passed to `gh`.
- `--state`: Optional JSON file to persist strike counts.
- `--timeout`: Subprocess timeout in seconds for `gh` calls (default: `30`).
- `--notify-cmd`: Optional command to invoke with JSON payload on stdin.
- `--select-tests`: Run diff-impact test selector and exit.
- `--base`: Base git ref for `--select-tests`.
- `--head`: Head git ref for `--select-tests` (default: `HEAD`).
- `--repo-root`: Repository root for `--select-tests` (default: `.`).
- `--changed-files`: Explicit list of changed repo-relative paths for `--select-tests`.
- `--github-output`: Optional GitHub Actions output file to append `full_matrix_required` and `pytest_targets`.
- `--triage-log`: Path to raw CI failure log file (or `-` for stdin) to classify and exit.
- `--benchmark-triage`: Run deterministic multi-category CI triage benchmark and exit.

### 2.3 `fractalpus/ghost_hands/visual_repair.py` (`_build_cli_parser`, `fractalpus/ghost_hands/visual_repair.py:494-507`)
- `--demo`: Run visual repair demo.
- `--out-dir`: Output directory for demo artifacts (default: `artifacts/visual_repair_demo`).
- `--offline`: Use deterministic offline heuristic simulator instead of the live hosted `https://api.typesafe.ai` `jev-1.16.0` API endpoint.

*(Note: `fractalpus/ghost_hands/visual_qa_engine.py` is a library module and exposes no `argparse` CLI.)*

---

## 3. Honesty Ladder Separation (`unit_verified` vs `live_verified`)

- `scripts/jev_gates.py` enforces separation between unit/dry-run verification and live verification in `_local_done_audit_heuristic` (`scripts/jev_gates.py:722-737`) and `build_done_audit_questions` (`scripts/jev_gates.py:708-719`):
  - `claims_live = bool(done_payload.get("live_verified") is True)`
  - `has_live_receipt = bool(done_payload.get("live_smoke_receipt"))`
  - `unit_only_claiming_live = claims_live and not has_live_receipt` (`scripts/jev_gates.py:731-733`)
- When `live_verified: true` is claimed without a `live_smoke_receipt`, `unit_only_claiming_live` is flagged (`0.90` in offline heuristic, `>= 0.70` threshold at `scripts/jev_gates.py:772`).
- Similarly, `evaluate_pr_gate` and `audit_done_receipt` record `mode` (`"dry_run"`, `"transport"`, or `"live"`) and `jev_invoked` (`False` in dry-run) in `.ops/routing_ledger.jsonl` (`scripts/jev_gates.py:325-353, 758-786`).

---

## 4. Safety Invariants

1. **Bounded Loops & Timeouts**:
   - `VisualRepairEngine.repair` clamps `max_iterations` to `[MIN_ITERATIONS=1, MAX_ITERATIONS=5]` with `DEFAULT_MAX_ITERATIONS=3` (`fractalpus/ghost_hands/visual_repair.py:35-44, 227`).
   - `ci_router.py` bounds every `gh` subprocess call with `DEFAULT_GH_TIMEOUT_SECONDS = 30` (`scripts/ci_router.py:27, 35-43`).
2. **Clean-Frame Abstention**:
   - If `detect_res.abstained or not detect_res.matches`, `VisualRepairEngine.repair` returns immediately with `abstained=True`, `iterations=0`, `sandbox_path=None`, `applied_fixes=[]`—performing 0 sandbox writes and 0 source mutations (`fractalpus/ghost_hands/visual_repair.py:247-265`).
3. **`KillSwitchError` Fail-Closed**:
   - `_assert_kill_switch_clear` (`fractalpus/ghost_hands/visual_qa_engine.py:161-172`) raises `KillSwitchError` (`code="KILL_SWITCH_ACTIVE"`) if `FRACTALPUS_GHOST_HANDS_KILL_SWITCH` is truthy or `.ops/ghost_hands_kill_switch` exists.
   - `VisualRepairEngine._assert_stage_clear` (`fractalpus/ghost_hands/visual_repair.py:205-213`) enforces this before every stage (`detect`, `propose_fix`, `apply_in_sandbox`, `reverify`) with 0 retries (`fractalpus/ghost_hands/visual_repair.py:4, 239, 282, 290, 296`).
4. **`BlockedOriginError`**:
   - `_validate_target_and_origin` (`fractalpus/ghost_hands/visual_qa_engine.py:277-332`) and `_LoopbackOnlyRedirectHandler` (`fractalpus/ghost_hands/visual_qa_engine.py:260-274`) raise `BlockedOriginError` before any network or filesystem call for UNC/device paths, unsupported schemes, or non-loopback hosts (only `127.0.0.1`, `localhost`, `::1` allowed).
   - `VisualRepairEngine.repair` additionally requires `local_path is not None`, raising `BlockedOriginError` otherwise (`fractalpus/ghost_hands/visual_repair.py:228-233`).
5. **Offline Deterministic Fallback**:
   - `jev_gates.py` defaults to dry-run heuristics (`_local_pr_gate_heuristic`, `_local_done_audit_heuristic`) with zero network calls.
   - `ci_router.py` runs `_deterministic_classify` (`live=False` default) and only optionally queries `jev_adapter.ask_pack` when `live=True and confidence < 0.75` (`scripts/ci_router.py:315-330`).
   - `visual_repair.py` provides `--offline` (`_demo_ask_pack_factory`, `fractalpus/ghost_hands/visual_repair.py:357-405`) and automatically falls back to deterministic offline heuristics if the live hosted Typesafe AI API endpoint is unavailable during `run_visual_repair_demo` (`fractalpus/ghost_hands/visual_repair.py:452-463`).
