# Sleep Consolidation & Living Brain Engine

Wave 6 (`fractalpus.consolidation`) unifies Fractalpus's offline consolidation workflows into a single pure-stdlib engine that runs between waves or shifts. It converts raw execution history into verified antibodies, `$0`-token SmartScripts, bounded specialization overlays, compacted shift archives, measured cost receipts, and a disjoint next-wave plan—while staying **fail-closed** and **dry-run by default**.

> **Core Safety Principle:** Every consolidation command defaults to `--dry-run` with zero disk writes. State mutations occur only when `--apply` is passed explicitly, and every mutating loop enforces verifiable integrity or rollback invariants before retiring, promoting, or unlinking artifacts.

## 1. Architecture Overview (5 Autonomic Loops)

The Living Brain Engine coordinates five tightly scoped loops across three library modules (`reflex_harvester.py`, `overlay_evolver.py`, `shift_compactor.py`) and one orchestrator (`sleep_engine.py`):

| Loop | Name | Module / Entrypoint | Primary Outputs |
| --- | --- | --- | --- |
| **Loop 1** | Auto-Graveyard & Live Antibody Injection | `fractalpus/consolidation/reflex_harvester.py` | `.ops/graveyard.jsonl`, `.ops/graveyard_scars_index.json` |
| **Loop 2** | Cognitive-Trace to `$0`-Token SmartScripts Compiler | `fractalpus/consolidation/reflex_harvester.py` | SmartScript skill packages, `.ops/smartscripts/capability_index.json` |
| **Loop 3** | GEPA + Evolving Specialization Overlays | `fractalpus/consolidation/overlay_evolver.py` | `.ops/specialization/overlays.jsonl`, `.ops/negative_ledger.jsonl` |
| **Loop 4** | Signal-to-Noisemaxx Shift/Watch Compactor & Cost Receipt | `fractalpus/consolidation/shift_compactor.py`, `scripts/shift_compactor.py` | `archive/shifts_<YYYY-MM-DD>.tar.gz`, `archive/archive_index.jsonl`, pruned `.ops/bus_watches.json`, `cost_efficiency` receipt |
| **Loop 5** | Sleep Engine & Next-Wave Seeder | `fractalpus/consolidation/sleep_engine.py`, `scripts/sleep_consolidation.py` | Unified consolidation report, `next_wave_plan.json` |

```mermaid
flowchart TD
    subgraph Inputs["Raw Telemetry and State Inputs"]
        FRIC["Friction sources and bug issues"]
        TRACES[".ops/cognitive_traces.jsonl (v1.0 and v2.0)"]
        METRICS["Role slice metrics and Holdout Arena"]
        SHIFTS["shifts/*.json and .ops/bus_watches.json"]
        COST["budget_ledger.db (ro), jev_receipts.jsonl, exec_receipts.jsonl"]
    end

    subgraph Engine["fractalpus.consolidation (Pure Python 3.10+ Stdlib)"]
        L1["Loop 1: Graveyard Antibody Harvester (NC-RSI-1 gate)"]
        L2["Loop 2: Trace-to-SmartScripts Compiler (2x shadow parity)"]
        L3["Loop 3: Overlay Evolver (32/32 Rails exit 3 + Arena gate)"]
        L4["Loop 4: Shift/Watch Compactor (SHA-256 read-back + PID liveness)"]
        L5["Loop 5: Sleep Engine and Next-Wave Seeder"]
    end

    subgraph Outputs["Verified Living Brain Artifacts"]
        GRAVE[".ops/graveyard.jsonl and graveyard_scars_index.json"]
        SS[".ops/smartscripts/capability_index.json"]
        OVL[".ops/specialization/overlays.jsonl"]
        NEG[".ops/negative_ledger.jsonl"]
        ARC["archive/shifts_YYYY-MM-DD.tar.gz and archive_index.jsonl"]
        PLAN["next_wave_plan.json and cost_efficiency receipt"]
    end

    FRIC --> L1
    TRACES --> L2
    METRICS --> L3
    SHIFTS --> L4
    COST --> L4

    L1 --> GRAVE
    L2 --> SS
    L3 --> OVL
    L3 --> NEG
    L4 --> ARC

    L1 --> L5
    L2 --> L5
    L3 --> L5
    L4 --> L5
    L5 --> PLAN
```

All five loops share six hard invariants enforced in CI:

1. **Zero `sys.path` mutation:** Entrypoint scripts (`scripts/shift_compactor.py`, `scripts/sleep_consolidation.py`) use direct `import fractalpus...` with a guarded `importlib.util.spec_from_file_location` fallback that checks `sys.modules.get(...)` first (`tests/test_no_sys_path_mutations.py`).
2. **Zero anti-theater violations:** Never fabricate `"token_savings_pct": 100`, `"focus_theft_events": 0`, or stub ablation dicts (`scripts/anti_theater_guard.py --strict`).
3. **100% Borax `WIRED_LIVE`:** No `NotImplementedError` in production handlers, no placeholder handler dicts, and full AST reachability from real entrypoints (`scripts/borax_stub_audit.py --strict`).
4. **32/32 Immutable Rails fail-closed (`exit 3`):** Overlay evolution enforces `fractalpus.rsi.immutable_rails` (`IMMUTABLE_RAIL_EXIT_CODE == 3`) and self-check parity.
5. **Public hygiene zero-leak:** No machine-local user paths, no RFC1918 private IPs, no secrets/tokens, and strict overlay schema conformance (`scripts/check_public_hygiene.py`).
6. **Pure Python 3.10+ stdlib only:** Zero third-party runtime dependencies.

---

## 2. Module Contracts & Data Flows

### Loop 1 — Auto-Graveyard & Live Antibody Injection

- **Module:** `fractalpus/consolidation/reflex_harvester.py`
- **Constants:** `SCHEMA_VERSION = "1.0"`, `DEFAULT_SCAR_TTL_DAYS = 14`, `DEFAULT_SCAR_TTL_WAVES = 3`
- **Dataclasses (`.to_dict()`):** `HarvestedScar`, `GraveyardHarvestReport`
- **Public API:**
  - `harvest_graveyard_antibodies(ops_dir, *, repo_root=None, friction_sources=None, bug_issues=None, dry_run=True, ttl_days=14, ttl_waves=3, fetch_gh_bugs=False) -> GraveyardHarvestReport`
  - `run_reflex_harvest(ops_dir, *, repo_root=None, dry_run=True, friction_sources=None, bug_issues=None, fetch_gh_bugs=False) -> dict[str, Any]`

**Behavior & Safety Gates:**
1. **`NC-RSI-1` Receipt Gate:** Candidate scars from friction sources or bug issues are accepted only when backed by a verifiable receipt (SHA-256 digest plus `file:line` reference or command + exit code). Unverified claims are rejected rather than polluting memory.
2. **`14d / 3-wave` Auto-Decay TTL:** Harvested entries are emitted as graveyard schema `v2.0` events with explicit time- and wave-based decay bounds (`DEFAULT_SCAR_TTL_DAYS = 14`, `DEFAULT_SCAR_TTL_WAVES = 3`) so stale antibodies expire automatically instead of accumulating permanently.
3. **Dual Consumer Compatibility:** Writes append-only events to `.ops/graveyard.jsonl` and compiles `.ops/graveyard_scars_index.json` in a schema consumed directly by both:
   - `fractalpus.rsi.consult._collect_scars` (reads `graveyard_scars_index.json` `scars` map for live context injection), and
   - `scripts/graveyard_graph.py` (bi-temporal graveyard store, inverted lookup maps, and `query`/`compile-index` CLI).

### Loop 2 — Cognitive-Trace to `$0`-Token SmartScripts Compiler

- **Module:** `fractalpus/consolidation/reflex_harvester.py`
- **Dataclasses (`.to_dict()`):** `CompiledSmartScriptCandidate`, `TraceCompilerReport`
- **Public API:**
  - `compile_traces_to_smartscripts(ops_dir, *, repo_root=None, traces_path=None, smartscripts_dir=None, dry_run=True, min_occurrences=3, max_candidates=8) -> TraceCompilerReport`

**Behavior & Safety Gates:**
1. **Pure-Stdlib O(N) Streaming:** Streams `.ops/cognitive_traces.jsonl` line by line without loading the full file into memory (target `<500ms` on 31,640+ lines). Supports both trace schema `v1.0` and `v2.0`.
2. **Live Provenance & Normalized Hashing:** Candidate patterns meeting `min_occurrences` (default `3`, capped by `max_candidates = 8`) are stamped with `PROVENANCE_LIVE` (`"live_execution"`) and an LF-normalized SHA-256 content digest for cross-platform determinism (Windows CRLF vs. POSIX LF).
3. **2x Isolated Shadow Parity Check:** Before promotion, each candidate executes twice in isolated dry-run/read-only shadow mode and must pass `exit 0` with deterministic stdout and exit-code parity.
4. **Additive Index Update:** Under `--apply`, promoted skill packages are written and merged into `.ops/smartscripts/capability_index.json` while preserving existing verified skills (such as `pre-pr-verify`).

### Loop 3 — GEPA + Evolving Specialization Overlays

- **Module:** `fractalpus/consolidation/overlay_evolver.py`
- **Constants:**
  - `SCHEMA_VERSION = "1.0"`
  - `MIN_OVERLAY_INSTRUCTIONS_CHARS = 100`
  - `MAX_OVERLAY_INSTRUCTIONS_CHARS = 400`
  - `MAX_ACTIVE_OVERLAYS = 12`
  - `MAX_PINS_BLOCK_CHARS = 1600` (cumulative active overlay chars)
  - `MAX_PCP_CHARS = 8192` (total PCP prompt budget)
  - `OVERLAY_ID_RE` (`^[a-z0-9][a-z0-9_-]*$`)
  - `SHA256_HEX_RE` (`^[0-9a-f]{64}$`)
  - `ALLOWED_OVERLAY_STATES` (`PROPOSED`, `SHADOW_EVAL`, `QUALIFIED`, `ACTIVE`, `REFINED`, `MERGED`, `RETIRED`)
- **Dataclasses (`.to_dict()`):** `RoleSliceMetrics`, `OverlayProposal`, `GateEvaluationResult`, `OverlayEvolutionReport`
- **Public API:**
  - `mine_underperforming_slices(ops_dir, *, min_attempts=2) -> list[RoleSliceMetrics]`
  - `propose_bounded_overlays(slices, *, core_roles=None, ttl_days=14) -> list[OverlayProposal]`
  - `evaluate_and_gate_overlay(proposal, *, ops_dir, repo_root=None, existing_active_overlays=(), arena_evaluator=None, dry_run=True) -> GateEvaluationResult`
  - `evolve_specialization_overlays(ops_dir, *, repo_root=None, dry_run=True, arena_evaluator=None, extra_proposals=()) -> OverlayEvolutionReport`

**Note on Budget Tightness:** `pcp/roles/registry.json` permits hard overlay bounds of `[100, 1200]` chars (default max `800`). Wave 6 intentionally enforces a stricter bound of `100..400` chars per overlay and `<= 1600` cumulative active chars across at most `12` active overlays so evolved overlays cannot crowd out core PCP instructions (`<= 8192` total chars).

**Branch 2 Two-Speed Promotion Gate:**
1. **Immutable Rails Check (`exit 3`):** Hard-rejects any proposal touching protected governance/safety surfaces per `fractalpus.rsi.immutable_rails` (`IMMUTABLE_RAIL_EXIT_CODE == 3`) and verifies the `32/32` self-check.
2. **PCP Budget & Schema Hygiene:** Verifies `100 <= len(instructions) <= 400`, cumulative active chars `<= 1600`, active count `<= 12`, total PCP chars `<= 8192`, `base_role_affinity` membership in `core_roles`, regex validity for `overlay_id` and both SHA-256 digests, and state membership in `ALLOWED_OVERLAY_STATES`.
3. **Holdout Arena Zero-Regression:** Evaluates against `fractalpus.arena.singularity_arena` (or an injectable `arena_evaluator` in tests) and blocks any regression.
4. **Promotion vs. Auto-Revert:** Verified proposals advance through `PROPOSED -> SHADOW_EVAL -> QUALIFIED -> ACTIVE` and persist to `.ops/specialization/overlays.jsonl`. Every rejected or regressed overlay is auto-reverted and recorded in `.ops/negative_ledger.jsonl` so future runs do not retry known regressions.

### Loop 4 — Signal-to-Noisemaxx Shift/Watch Compactor & Cost Receipt

- **Modules:** `fractalpus/consolidation/shift_compactor.py`, `scripts/shift_compactor.py`
- **Constants:** `SCHEMA_VERSION = "1.0"`
- **Public API:**
  - `is_pid_alive(pid: int) -> bool`
  - `classify_shift_card(path: Path | str) -> tuple[bool, str, dict[str, Any]]`
  - `compact_retired_shifts(shifts_dir, *, archive_dir=None, dry_run=True) -> dict[str, Any]`
  - `prune_bus_watches(ops_dir, *, shifts_dir=None, dry_run=True, ttl_hours=12.0, pid_alive_fn=None) -> dict[str, Any]`
  - `compute_cost_efficiency_receipt(ops_dir) -> dict[str, Any]`
  - `run_shift_compaction(ops_dir, shifts_dir, *, archive_dir=None, dry_run=True, ttl_hours=12.0, pid_alive_fn=None) -> dict[str, Any]`
  - `main(argv=None) -> int`

**Fail-Closed Shift Classification & Verified Archival:**
- Scans immediate `*.json` regular files in `shifts_dir` (non-recursive so `archive/` and `.lock` files are untouched).
- `classify_shift_card()` returns `(True, reason, metadata)` **only** when all four conditions hold:
  1. Valid regular `.json` file parsing to a JSON `dict`.
  2. Non-empty `conversation_id` string (non-shift registries such as `l0_shifts_registry.json` return `(False, "non_shift_missing_conversation_id", metadata)` and are **never** compacted).
  3. Normalized `status` is **not** in `{"active", "running", "in_progress", "pending", "open"}`.
  4. At least one explicit terminal marker exists: `retired is True`, `archived is True`, `status` in `{"retired", "archived", "completed", "done"}`, or non-empty `retired_utc`.
- Cards with missing `status` and no terminal marker fail closed as `"active_or_unretired"`.
- Under `--apply`, retired cards are partitioned by UTC date (`retired_utc -> updated_utc -> created_utc -> mtime`) into `shifts_<YYYY-MM-DD>.tar.gz`. If that archive already exists, the compactor selects the first unused sequential suffix (`shifts_<YYYY-MM-DD>_001.tar.gz`, `_002`, ...) so existing archives are never overwritten.
- **Mandatory Read-Back Integrity Check:** Each archive is written to a `.tmp` file, flushed/`fsync`'d, and atomically replaced via `os.replace()`. The compactor then re-opens the final `.tar.gz` in `"r:gz"` mode and verifies exact member count plus SHA-256 equality for every member's read-back bytes against the source bytes. Any mismatch raises `RuntimeError` and unlinks **zero** source files.
- Only after read-back passes are entries appended and `fsync`'d to `<archive_dir>/archive_index.jsonl`, followed by unlinking the verified source `.json` files.

**Cross-Platform PID Liveness & Bus Watch Pruning:**
- `is_pid_alive(pid)` rejects booleans and non-positive integers immediately.
  - **Windows (`os.name == "nt"`):** Never calls `os.kill(pid, 0)`. Uses `ctypes.WinDLL("kernel32", use_last_error=True)` with `OpenProcess(0x1000, False, pid)` (`PROCESS_QUERY_LIMITED_INFORMATION`). A null handle with `ERROR_ACCESS_DENIED (5)` returns `True`; valid handles are closed in `finally` after calling `GetExitCodeProcess` and checking `STILL_ACTIVE (259)`.
  - **POSIX (`os.name != "nt"`):** Uses `os.kill(pid, 0)`, returning `True` on success or `PermissionError`, and `False` on `ProcessLookupError` / `OSError`.
- `prune_bus_watches()` inspects `<ops_dir>/bus_watches.json` and prunes a watch if any condition triggers:
  1. `status` in `{"completed", "done", "expired", "cancelled", "retired"}` (`completed_or_terminal_status`).
  2. Explicit numeric `pid` is present and `not pid_alive_fn(pid)` (`dead_pid`).
  3. `parent_cid` is set, `shifts_dir/<parent_cid>.json` exists, and `classify_shift_card()` marks it compactable (`retired_parent_shift`).
  4. No explicit `pid` field and either `manifest_path` is missing (`missing_manifest_no_live_pid`) or watch age exceeds `ttl_hours` (`ttl_expired_no_live_pid`).
- Under `--apply`, rewrites `bus_watches.json` atomically (`tmp -> flush -> fsync -> os.replace`) while preserving unrelated top-level keys.

**Strictly Read-Only Cost Efficiency Receipt:**
- Opens `<ops_dir>/budget_ledger.db` strictly read-only via SQLite URI `file:<path>?mode=ro` (`uri=True`) to aggregate `reservations` (counts by `state`, decimal sums of `estimated_usd` and `actual_usd`), `window_spend` (row count, summary, sum `spent_usd`), and `scope_caps` (row count). Missing tables degrade gracefully.
- Streams `<ops_dir>/jev_receipts.jsonl` and `<ops_dir>/smartscripts/exec_receipts.jsonl` line by line without creating or modifying files.
- Sets `evidence_class` honestly to `"measured_live_telemetry"`, `"telemetry_files_empty"`, or `"no_telemetry_files"`.

### Loop 5 — Sleep Engine & Next-Wave Seeder

- **Modules:** `fractalpus/consolidation/sleep_engine.py`, `scripts/sleep_consolidation.py`
- **Role:** Runs Loops 1–4 in sequence under a single `--dry-run` / `--apply` contract, consolidates their receipts into one report, and synthesizes a disjoint `next_wave_plan.json` seeding the next wave from:
  - Holdout Arena coverage/performance gaps,
  - Open Friction-to-PR specs,
  - Top active graveyard scars, and
  - Underperforming role slices needing attention.

---

## 3. CLI Usage Examples

### `scripts/shift_compactor.py`

Defaults to safe `--dry-run` (zero disk writes). If `--shifts-dir` is omitted, it resolves `paths.shifts_dir` from `<ops_dir>/fractalpus.json` when present, falling back to `<ops_dir>/shifts`.

```bash
# Safe dry-run inspection with structured JSON output
python -B scripts/shift_compactor.py \
  --ops-dir .ops \
  --shifts-dir ../Fractalpus-ops/shifts \
  --dry-run \
  --json

# Explicit apply with custom archive directory and watch TTL (hours)
python -B scripts/shift_compactor.py \
  --ops-dir .ops \
  --shifts-dir ../Fractalpus-ops/shifts \
  --archive-dir ../Fractalpus-ops/shifts/archive \
  --watch-ttl-hours 12.0 \
  --apply \
  --json
```

| Flag | Default | Description |
| --- | --- | --- |
| `--ops-dir` | `.ops` | Operations state directory containing `bus_watches.json`, `budget_ledger.db`, and telemetry JSONL files. |
| `--shifts-dir` | `paths.shifts_dir` or `<ops-dir>/shifts` | Directory containing shift card `*.json` files. |
| `--archive-dir` | `<shifts-dir>/archive` | Destination directory for `shifts_<YYYY-MM-DD>.tar.gz` and `archive_index.jsonl`. |
| `--dry-run` / `--apply` | `--dry-run` | Mutually exclusive execution mode. `--dry-run` performs zero writes. |
| `--watch-ttl-hours` | `12.0` | Age threshold for pruning watches without an explicit live PID. |
| `--json` | `false` | Emit machine-readable JSON receipt to stdout. |

### `scripts/sleep_consolidation.py`

Runs the full 5-loop Living Brain Engine and optionally writes the unified receipt (`--out`) and seeded next-wave plan (`--next-wave-out`).

```bash
# Full dry-run preview across all 5 loops (zero disk writes)
python -B scripts/sleep_consolidation.py \
  --ops-dir .ops \
  --shifts-dir ../Fractalpus-ops/shifts \
  --repo-root . \
  --arena-mode fast \
  --dry-run \
  --json

# Apply consolidation and persist unified receipt + next-wave plan
python -B scripts/sleep_consolidation.py \
  --ops-dir .ops \
  --shifts-dir ../Fractalpus-ops/shifts \
  --repo-root . \
  --arena-mode full \
  --apply \
  --out .ops/sleep_consolidation_receipt.json \
  --next-wave-out .ops/next_wave_plan.json \
  --json

# Skip Arena checks during offline compaction smoke tests
python -B scripts/sleep_consolidation.py \
  --ops-dir .ops \
  --shifts-dir ../Fractalpus-ops/shifts \
  --arena-mode skip \
  --dry-run \
  --json
```

| Flag | Default | Description |
| --- | --- | --- |
| `--ops-dir` | `.ops` | Operations state directory. |
| `--shifts-dir` | configured / `<ops-dir>/shifts` | Directory containing shift card JSON files. |
| `--repo-root` | `.` | Repository root used for graveyard/overlay/hygiene resolution. |
| `--dry-run` / `--apply` | `--dry-run` | Mutually exclusive mode switch. |
| `--arena-mode` | `fast` | Holdout Arena evaluation mode: `fast`, `full`, or `skip`. |
| `--archive-dir` | `<shifts-dir>/archive` | Optional archive directory for compacted shift tarballs. |
| `--fetch-gh-bugs` | `false` | Attempt to fetch closed GitHub `type:bug` issues for scar harvesting. |
| `--watch-ttl-hours` | `12.0` | Age threshold (hours) for pruning watches without an explicit live PID. |
| `--out` | none | Optional output path for the unified JSON consolidation report. |
| `--next-wave-out` | none | Optional output path for the generated `next_wave_plan.json`. |
| `--json` | `false` | Emit JSON receipt to stdout. |

---

## 4. Data Schemas

### 4.1 `archive_index.jsonl` (Loop 4)

Append-only manifest written **only after** `.tar.gz` read-back SHA-256 verification succeeds and **before** any source shift card is unlinked.

```json
{
  "conversation_id": "shift-conv-0001",
  "filename": "shift-conv-0001.json",
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "bytes": 2418,
  "archive_path": "../Fractalpus-ops/shifts/archive/shifts_2026-12-24.tar.gz",
  "date_partition": "2026-12-24",
  "retired_utc": "2026-12-24T18:10:00Z",
  "compacted_utc": "2026-12-24T21:30:00Z"
}
```

### 4.2 `cost_efficiency` Receipt (Loop 4)

Embedded inside the `run_shift_compaction()` output and unified sleep report. All counts and totals are strictly measured from read-only telemetry files.

```json
{
  "ops_dir": ".ops",
  "evidence_class": "measured_live_telemetry",
  "budget_ledger": {
    "path": ".ops/budget_ledger.db",
    "exists": true,
    "reservations": {
      "total": 12,
      "by_state": {
        "RESERVED": 1,
        "COMMITTED": 3,
        "ROLLED_BACK": 2,
        "EXPIRED": 6
      },
      "total_estimated_usd": 1.45,
      "total_actual_usd": 1.32
    },
    "window_spend": {
      "row_count": 1,
      "total_spent_usd": 1.32,
      "rows": [
        {
          "scope_key": "global",
          "window_id": "2026-12-24",
          "spent_usd": 1.32
        }
      ]
    },
    "scope_caps": { "row_count": 2 }
  },
  "jev_receipts": {
    "path": ".ops/jev_receipts.jsonl",
    "exists": true,
    "total_calls": 48,
    "cache_hits": 19,
    "cache_hit_rate": 0.395833,
    "total_cost_usd_est": 0.0412,
    "error_count": 0,
    "fallback_count": 1,
    "by_caller_scope": { "scout": 28, "verifier": 20 },
    "malformed_lines": 0
  },
  "smartscripts_exec_receipts": {
    "path": ".ops/smartscripts/exec_receipts.jsonl",
    "exists": true,
    "total_executions": 14,
    "live_hits": 11,
    "dry_run_count": 3,
    "fallback_count": 0,
    "baseline_tokens_saved_total": 9800,
    "mean_latency_ms": 42.5,
    "malformed_lines": 0
  }
}
```

### 4.3 `.ops/specialization/overlays.jsonl` (Loop 3)

Must conform to `pcp/roles/registry.json` (`emergent_overlay_schema.required_fields`) and `scripts/check_public_hygiene.py`.

```json
{
  "proposal_id": "prop-w6-verifier-001",
  "overlay_id": "verifier_diff_check_v1",
  "version": "1.0.0",
  "state": "ACTIVE",
  "base_role_affinity": "verifier",
  "applicability_task_families": ["diff_review", "regression_audit"],
  "non_applicability_bounds": ["release_signing", "immutable_rails"],
  "instructions": "Before marking any patch verified, confirm every modified public function has at least one direct assertion covering both its happy path and its fail-closed error branch in the targeted test suite.",
  "instructions_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "boundary_firewall_receipt_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "reason": "Reduce verifier escape rate observed on diff_review slices.",
  "expiry_utc": "2027-01-07T21:30:00Z"
}
```

Key validation rules:
- `overlay_id` matches `^[a-z0-9][a-z0-9_-]*$`.
- `base_role_affinity` is one of `core_roles`: `architect`, `builder`, `chief_of_staff`, `coordinator`, `integrator`, `mutation_verifier`, `researcher`, `skeptic`, `verifier`.
- `state` is one of `PROPOSED`, `SHADOW_EVAL`, `QUALIFIED`, `ACTIVE`, `REFINED`, `MERGED`, `RETIRED`.
- Both `instructions_sha256` and `boundary_firewall_receipt_sha256` are 64-character lowercase hex SHA-256 digests.
- `instructions` length is `100..400` chars under Wave 6 (`overlay_evolver.py`).

### 4.4 `.ops/negative_ledger.jsonl` (Loop 3)

Records every rejected, rail-blocked, budget-exceeding, or Holdout-regressed overlay candidate so the evolver avoids repeating falsified proposals.

```json
{
  "schema_version": "1.0",
  "recorded_utc": "2026-12-24T21:30:00Z",
  "proposal_id": "prop-w6-builder-002",
  "overlay_id": "builder_shortcut_v1",
  "base_role_affinity": "builder",
  "instructions_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "rejection_stage": "holdout_arena",
  "reason": "Holdout score regressed relative to baseline.",
  "rail_exit_code": 0,
  "auto_reverted": true
}
```

### 4.5 `next_wave_plan.json` (Loop 5)

Disjoint work-seeding artifact emitted by `sleep_engine.py` for the subsequent wave coordinator.

```json
{
  "schema_version": "1.0",
  "generated_utc": "2026-12-24T21:30:00Z",
  "dry_run": true,
  "arena_gaps": [],
  "open_friction_specs": [],
  "top_scars": [],
  "underperforming_role_slices": [],
  "proposed_lanes": [],
  "disjoint_verified": true,
  "plan_sha256": "0000000000000000000000000000000000000000000000000000000000000000"
}
```

---

## 5. Verification Gates & Rollback Runbook

### 5.1 Required Verification Gates

Run these exact checks before opening or merging any consolidation PR (all must exit `0`):

```bash
# 1. Targeted unit tests and AST zero-sys.path-mutation guard
pytest -q tests/test_shift_compactor.py tests/test_sleep_consolidation.py tests/test_no_sys_path_mutations.py

# 2. Borax zero-shelfware reachability and anti-stub gate
python -B scripts/borax_stub_audit.py --strict

# 3. Anti-theater telemetry integrity gate
python -B scripts/anti_theater_guard.py --strict

# 4. Public hygiene, overlay schema, and secret/path shield
python -B scripts/check_public_hygiene.py

# 5. Immutable safety rails self-check (must report 32/32 passed)
python -B -m fractalpus.rsi.immutable_rails --self-check
```

### 5.2 Rollback Procedure A — Restore a Retired Shift Card

Because Loop 4 writes `archive_index.jsonl` with SHA-256 digests and verifies every `.tar.gz` before unlinking, restoring any retired shift card is lossless and deterministic:

1. **Locate the card in `archive_index.jsonl`:**
   ```python
   import json
   from pathlib import Path

   target = "shift-conv-0001.json"
   index_path = Path("../Fractalpus-ops/shifts/archive/archive_index.jsonl")
   matches = [
       json.loads(line)
       for line in index_path.read_text(encoding="utf-8").splitlines()
       if line.strip() and json.loads(line).get("filename") == target
   ]
   entry = matches[-1]
   print(entry["archive_path"], entry["sha256"])
   ```
2. **Extract the member and verify its SHA-256 before restoring:**
   ```python
   import hashlib
   import tarfile
   from pathlib import Path

   shifts_dir = Path("../Fractalpus-ops/shifts")
   archive_path = Path(entry["archive_path"])
   with tarfile.open(archive_path, "r:gz") as tf:
       member = tf.getmember(entry["filename"])
       data = tf.extractfile(member).read()

   digest = hashlib.sha256(data).hexdigest()
   assert digest == entry["sha256"], f"SHA-256 mismatch: {digest} != {entry['sha256']}"

   dest = shifts_dir / entry["filename"]
   dest.write_bytes(data)
   print(f"Restored {dest} ({len(data)} bytes, sha256={digest})")
   ```
3. **Prevent immediate re-compaction (if returning the card to active use):** Update its JSON metadata so it no longer carries a terminal marker (`retired: false`, active `status`), or keep it in an isolated inspection path. Confirm with `python -B scripts/shift_compactor.py --ops-dir .ops --shifts-dir ../Fractalpus-ops/shifts --dry-run --json` that the restored file appears under preserved counts.

### 5.3 Rollback Procedure B — Revert an Active Specialization Overlay

To immediately deactivate an evolved overlay without deleting audit history:

1. **Retire the overlay entry in `.ops/specialization/overlays.jsonl`:**
   - Locate the record by `overlay_id` in `.ops/specialization/overlays.jsonl`.
   - Change its `state` from `"ACTIVE"` to `"RETIRED"` (a valid value in `ALLOWED_OVERLAY_STATES`). Keep `overlay_id`, `base_role_affinity`, `instructions_sha256`, and `boundary_firewall_receipt_sha256` intact so `check_public_hygiene.py` continues to pass.
2. **Record the revert in `.ops/negative_ledger.jsonl`:**
   - Append a JSONL entry with `overlay_id`, `base_role_affinity`, `instructions_sha256`, `rejection_stage: "operator_revert"`, `auto_reverted: false`, `recorded_utc`, and the specific `reason` so the evolver does not immediately re-propose the same overlay.
3. **Verify hygiene and rails:**
   ```bash
   python -B scripts/check_public_hygiene.py
   python -B -m fractalpus.rsi.immutable_rails --self-check
   ```
   Both commands must exit `0`.
4. **Confirm via dry-run:** Run `python -B scripts/sleep_consolidation.py --ops-dir .ops --shifts-dir ../Fractalpus-ops/shifts --arena-mode skip --dry-run --json` to verify the retired overlay is no longer counted against the `<= 12` active overlay cap or `<= 1600` cumulative active character budget.
