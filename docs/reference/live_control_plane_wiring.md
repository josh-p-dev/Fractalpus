# Live Control-Plane Wiring

This guide documents the live control-plane wiring integrated into `scripts/org_bus.py` and `scripts/org_bus_supervisor.py`. All additions are additive, backward-compatible, and designed to fail open on auxiliary telemetry/persistence errors while preserving explicit budget caps, contract checks, and existing error messages.

## Overview

The control-plane wiring spans three pillars:

1. **SQLite-WAL `BudgetLedger` & Cost Control** (`scripts/org_bus.py`)
2. **3-Class `CircuitRegistry` around `call_cs`** (`scripts/org_bus.py`)
3. **O(1) `MemoryRollup`, `BlindExcerpt`, `OrgPhysicsContract`, Typed `PivotController`, & `CalibrationStore` Supervisor Wiring** (`scripts/org_bus.py` & `scripts/org_bus_supervisor.py`)

---

## 1. SQLite-WAL `BudgetLedger` & Cost Control

`scripts/org_bus.py` imports `BudgetLedger` and `InsufficientBudgetError` from `fractalpus.budget.ledger` (falling back to `None` if unavailable).

### Helper Functions

- `resolve_budget_ledger_path(ops_runtime_dir=None) -> pathlib.Path`
  - Resolution order:
    1. `FRACTALPUS_BUDGET_LEDGER_DB` environment variable (if non-empty).
    2. `<ops_runtime_dir>/budget_ledger.db` (if provided and non-empty).
    3. `.ops/budget_ledger.db`.
- `get_budget_ledger(ops_runtime_dir=None, *, default_cap_usd=100.0) -> Any | None`
  - Opens or creates the SQLite-WAL `BudgetLedger`. Fails open and returns `None` if the module is unavailable or initialization raises.
- `budget_reserve_launch(agent_id, *, scope_key="org_bus", estimated_usd=0.05, lease_ttl_s=300.0, ops_runtime_dir=None, ledger=None) -> tuple[Any | None, Any | None]`
  - Reserves a budget lease before launching a conversation.
  - Fails open on infrastructure errors (returning `(ledger_or_None, None)`), **except** `InsufficientBudgetError`, which is re-raised when an explicit cap is exceeded.
- `budget_finalize_launch(ledger, handle, *, ok, actual_usd=None, reason="") -> dict[str, Any] | None`
  - Accepts a `ReservationHandle`, a raw `reservation_id` string, or `None`.
  - When `ok=True`, calls `ledger.commit(res_id, eff_actual)` (defaulting `eff_actual` to the handle's `estimated_usd` or `0.0`) and returns a JSON-safe receipt dict (`action: "commit"`, `reservation_id`, `scope_key`, `estimated_usd`, `actual_usd`, `overage_usd`, `refund_usd`, `spent_usd_after`, `window_id`).
  - When `ok=False`, calls `ledger.rollback(res_id, reason=...)` and returns `{action: "rollback", reservation_id, rolled_back, reason}`.
  - Fails open and returns `None` on unexpected errors.
- `get_budget_ledger_summary(ops_runtime_dir=None, *, scope_key="org_bus", ledger=None) -> dict[str, Any]`
  - Returns a JSON-safe snapshot dict containing `available`, `db_path`, `scope_key`, `window_id`, `cap_usd`, `spent_usd`, `active_reserved_usd`, and `available_usd` (or `available: False` with `error` on failure). Closes any ledger instance it opens itself.

### Command Integration

- **`launch` (`cmd_launch`)**: Reserves a budget lease per dispatch inside `_run_lane_rpc` via `budget_reserve_launch`. On `InsufficientBudgetError` (or any reservation error), removes the manifest reservation token and records the failure. On pre-create failure, rolls back the lease (`ok=False`). On successful launch (or post-create pin error quarantined as `failed_post_create` with its `conversation_id`), leaves the reservation lease **open** and persists `budget_reservation_id` so `retire` can settle actual spend or roll it back cleanly. Closes the ledger in a `finally` block.
- **`launch-one` (`cmd_launch_one`)**: Reserves a lease before `create_full_conversation`, rolls it back on failure, leaves the reservation lease **open** on success, persists `budget_reservation_id` on the registry record (settled later by `retire`), and closes the ledger in `finally`.
- **`retire` (`cmd_retire`)**: Resolves the reservation ID from `--budget-reservation-id` or, if omitted, from the conversation's shift card (`budget_reservation_id`). Settles the open lease via `budget_finalize_launch` (committing via `--actual-usd <X>` by default, or rolling back cleanly when `--rollback-budget` is set) and calls `budget_ledger.reap_expired()` before closing.
- **`status` (`cmd_status`)**: Adds an additive `"control_plane"` object to JSON outputs (both tree JSON and summary JSON) containing:
  - `"budget_ledger"`: output of `get_budget_ledger_summary()`
  - `"circuit_breakers"`: output of `get_cs_circuit_summary()`
  - ASCII output is unchanged.
- **`metrics` (`cmd_metrics`)**: New subcommand printing indented JSON with `"budget_ledger"` and `"circuit_breakers"` snapshots.

---

## 2. 3-Class `CircuitRegistry` around `call_cs`

`scripts/org_bus.py` registers a module-level `CircuitRegistry` (`_CS_CIRCUIT_REGISTRY`) for `"conversation_service"` when `fractalpus.infra.resilience` is available, configured via `CircuitConfig.for_operation`:

| Parameter | Default |
| --- | --- |
| `failure_threshold` | `5` |
| `timeout_s` | `30.0` |
| `half_open_max_calls` | `2` |
| `permanent_threshold` | `10` |
| `rate_limit_base_backoff_s` | `1.0` |
| `rate_limit_max_backoff_s` | `60.0` |

### Helper Functions

- `get_cs_circuit_registry() -> Any | None`: Returns `_CS_CIRCUIT_REGISTRY`.
- `reset_cs_circuit_registry() -> None`: Resets the `"conversation_service"` circuit back to `CLOSED`.
- `get_cs_circuit_summary() -> dict[str, Any]`: Returns a JSON-safe snapshot with `available`, `name`, `state`, `consecutive_failures`, `half_open_in_flight`, `permanently_failed`, `cooldown_remaining_s`, and `key_states` (or `state: "unavailable"` when the registry is not loaded).
- `_parse_retry_after_header(exc: urllib.error.HTTPError) -> float | None`: Parses a numeric, finite, non-negative `Retry-After` header in seconds when present.

### `call_cs` Wrapping & Error Preservation

Before sending the HTTP request, `call_cs` acquires a permit via `registry.acquire("conversation_service", key=method)` (which raises `CircuitOpenError` when the circuit is open).

- **Success**: Records `registry.record_success("conversation_service", key=method, permit=permit)` and returns the parsed JSON response.
- **`urllib.error.HTTPError`**:
  - Expected HTTP `404` responses (for example, `SendMessage` when a target conversation is already gone) release the circuit permit without recording a failure so they never trip the shared `"conversation_service"` circuit.
  - Other HTTP errors are classified with `classify_error(exc, status_code=exc.code)` across the 3 resilience classes:
    - `RATE_LIMIT` (e.g., HTTP `429`): applies cooldown with the parsed `Retry-After` value without permanently killing the method key.
    - `TRANSIENT`: counts toward transient failure thresholds and half-open recovery.
    - `PERMANENT`: tracked against `permanent_threshold`.
  - Records the failure with `registry.record_failure(..., retry_after_s=retry_after_s, permit=permit)` and then **re-raises the exact original `RuntimeError` format**: `ConversationService/{method} HTTP {exc.code}: {body}`.
- **`TimeoutError` / `urllib.error.URLError` / `OSError`**: Records `ErrorClass.TRANSIENT` and re-raises the original exception unchanged.
- **Unrecorded exit (`finally`)**: Calls `registry.release_without_outcome(permit)` if a permit was acquired and no outcome was recorded.

---

## 3. Memory Rollup, Blind Excerpt, Contracts, Pivot FSM, & Calibration Wiring

### O(1) `MemoryRollup` & `BlindExcerpt` (`scripts/org_bus.py`)

Imports `append_episode`, `compact_incremental`, and `recall_budgeted` from `scripts.memory_rollup` (or `memory_rollup`), and `create_blind_excerpt` from `scripts.blind_excerpt` (or `blind_excerpt`), failing open to `None` if unavailable.

- `_sanitize_rollup_scope_id(scope_id: str) -> str`: Normalizes scope identifiers to `[A-Za-z0-9._-]+`, strips leading/trailing `._-`, replaces `..` with `_`, and defaults empty or `.` values to `"shift"`.
- `emit_shift_memory_rollup(scope_id, episode, *, base_dir=None) -> dict[str, Any]`: Appends the episode and runs incremental compaction under `base_dir` (defaulting to `.ops/memory_rollups`). Returns `available: True` with `scope_id`, `bytes_read`, `new_records`, `byte_offset`, `daily_count`, `weekly_count`, and `rollup_bytes`, or `available: False` with `error` on failure.
- `recall_shift_memory(scope_id, query, *, max_chars=700, limit=5, base_dir=None) -> list[dict[str, Any]]`: Recalls budgeted entries for a sanitized scope; fails open returning `[]`.
- `export_blind_excerpt_packet(excerpt_text, *, queue_path, review_id=None, ttl_seconds=3600, max_chars=2000, metadata=None) -> dict[str, Any]`: Redacts and enqueues a blind excerpt review packet (returns `{"available": False, "error": "blind_excerpt unavailable"}` if the helper module is absent).
- **`rotate-shift` (`cmd_rotate_shift`)**: After a successful non-dry-run rotation (`rc == 0` and not `--dry-run`), builds a rotation summary (`Rotated shift <shift_id> | intent=... | reasons=... | next=...`), emits an O(1) memory rollup entry (using `--rollup-dir`, or `<ops_dir>/memory_rollups`, or `.ops/memory_rollups`), and—when `--blind-excerpt-queue` is supplied—exports a redacted blind excerpt packet. Both emissions are fail-open.
- **`blind-excerpt` (`cmd_blind_excerpt`)**: New subcommand to redact and enqueue excerpt text (inline via `--text` or read from `--file`) into `--queue-path`. Returns exit code `0` unless `available` is `False` (exit code `1`).

### `OrgPhysicsContract`, Typed `PivotController`, & `CalibrationStore` (`scripts/org_bus_supervisor.py`)

`scripts/org_bus_supervisor.py` imports:

- `OrgPhysicsContract`, `OrgRuntimeBounds` from `fractalpus.bus_contract`
- `CalibrationRecord`, `CalibrationStore`, `OutcomeLabel` from `fractalpus.evolve_calibration`
- `PivotController`, `PivotDecision`, `PivotEvent`, `PivotEventKind`, `PivotPlan`, `PivotSeverity`, `PivotState` from `fractalpus.pivot_controller`

#### Contract Validation & Depth Bounding

- `validate_supervisor_contract(entries, *, contract=None, bounds=None, repo_root=None, strict_layout=False) -> dict[str, Any]`
  - Validates `OrgRuntimeBounds` (`max_inflight_tasks`, `max_replan_passes`).
  - Raises `ValueError` if `len(entries) > bounds.max_inflight_tasks`.
  - Validates each entry's tier (`pcp_level` / `level`, skipping `"worker"`) via `contract.validate_tier(...)` and optional `depth` via `contract.validate_depth(...)`.
  - When `strict_layout=True`, fails closed (`ValueError`) if `repo_root` is missing, and otherwise verifies required repository layout directories via `contract.validate_layout(repo_root)`.
  - Returns `{valid: True, schema_version, max_depth, entry_count, bounds}`.
- `has_active_descendants(..., max_depth=3) -> list[str]`
  - Default `max_depth` is `3`, and effective depth is bounded by `min(max(0, int(max_depth)), OrgPhysicsContract().max_depth)`.
- In `cmd_watch`, contract validation runs on startup. On `ValueError`, it logs `[watch] Contract validation failed: ...` and returns exit code `1`. `--max-inflight-tasks` defaults to `None` (adaptive `min(max(16, len(entries)), 256)` when omitted).

#### Typed `PivotController` Routing

- `build_typed_pivot_event(event_type, *, source_id, evidence=None, reason="") -> PivotEvent`
  - Uses exact constant dispatch (`_PIVOT_EVENT_DISPATCH`, raising `ValueError` on unknown `event_type`):

| `event_type` | `PivotEventKind` | `PivotSeverity` |
| --- | --- | --- |
| `BLAST_QUARANTINE` | `SAFETY_VIOLATION` | `CRITICAL` |
| `LOOP_SIGNATURE` | `ASSUMPTION_FALSIFIED` | `HIGH` |
| `STALL_IDLE` | `DEPENDENCY_BLOCKED` | `MEDIUM` |
| `IDLE_NO_DONE` | `DEPENDENCY_BLOCKED` | `MEDIUM` |
| `CONTRACT_BREACH` | `CONTRACT_BREACH` | `HIGH` |
| `EXTERNAL_DIRECTIVE` | `EXTERNAL_DIRECTIVE` | `MEDIUM` |

  - Computes a SHA-256 `evidence_hash` from normalized JSON (if mapping) or string evidence.
- `route_supervisor_pivot(controller, event, *, restart_fn=None) -> PivotDecision`
  - **Per-controller serialization**: Acquires a per-controller `RLock` stored in a `WeakKeyDictionary` so concurrent dispatches against the same controller are serialized safely without leaking controller references.
  - **Immutability guard**: Once `controller.state` is `PivotState.COMMITTED` or `PivotState.ESCALATED`, no transition methods are called and the existing decision is returned intact.
  - Otherwise transitions `RUNNING -> request_pivot -> begin_replan` (or `PIVOT_REQUESTED`/`REPLANNING -> begin_replan`).
  - When `next_state == REPLANNING`, invokes `restart_fn()` if provided: on `(True, plan_id, steps)` commits a `PivotPlan`; on failure or missing `restart_fn`, calls `controller.escalate(...)`.
- In `cmd_watch`, one-for-one restarts triggered by `LOOP_SIGNATURE`, `BLAST_QUARANTINE`, or `IDLE_NO_DONE` are routed through a per-entry `PivotController` bounded by `effective_bounds`, allocating a **fresh `PivotController`** for each replacement conversation ID on restart.

#### `CalibrationStore` Outcome Telemetry

- `record_supervisor_outcome(store, *, evaluator_id, raw_output, confidence, outcome, metadata=None) -> CalibrationRecord | None`
  - **No-op when `store is None`** (returns `None`).
  - **Fail-open**: Catches exceptions during `store.record(...)` and returns `None` so telemetry never disrupts supervision.
- `cmd_watch` records outcomes (deduplicated for `DONE` and `IDLE_NO_DONE`) when `calibration_store` or `--calibration-out` is configured:
  - `DONE` -> `OutcomeLabel.TP` (confidence `1.0`)
  - `LOOP_SIGNATURE` -> `OutcomeLabel.TP` (confidence `0.95`)
  - `BLAST_QUARANTINE` -> `OutcomeLabel.TP` (confidence `0.95`)
  - `RESTART_TRIGGERED` -> `OutcomeLabel.TP` (confidence `0.85`)
  - `RESTART_EXHAUSTED` -> `OutcomeLabel.FP` (confidence `0.9`)
  - `IDLE_NO_DONE` -> `OutcomeLabel.FN` (confidence `0.8`)
  - `TIMEOUT` -> `OutcomeLabel.FN` (confidence `0.9`)

---

## 4. Additive CLI Flags & Subcommands Reference

### `scripts/org_bus.py`

#### New Flags on `retire`
| Flag | Default | Description |
| --- | --- | --- |
| `--budget-reservation-id` | `""` | Explicit `BudgetLedger` reservation ID to settle on retire (falls back to shift card value). |
| `--actual-usd` | `None` | Optional actual USD spend to commit on retire. |
| `--rollback-budget` | `False` | Roll back the budget reservation instead of committing. |
| `--ops-dir` | `""` | Optional `.ops` runtime directory for `BudgetLedger` resolution. |

#### New Flags on `rotate-shift`
| Flag | Default | Description |
| --- | --- | --- |
| `--blind-excerpt-queue` | `""` | Optional JSON queue path for emitting a redacted blind excerpt packet on rotation. |
| `--rollup-dir` | `""` | Optional override directory for O(1) memory rollup storage. |

#### New Subcommand: `metrics`
```text
org_bus.py metrics [--scope-key org_bus] [--ops-dir <dir>]
```
| Flag | Default | Description |
| --- | --- | --- |
| `--scope-key` | `"org_bus"` | `BudgetLedger` `scope_key` to snapshot. |
| `--ops-dir` | `""` | Optional `.ops` runtime directory for `BudgetLedger` resolution. |

#### New Subcommand: `blind-excerpt`
```text
org_bus.py blind-excerpt --queue-path <path> [--text <str>] [--file <path>] [--review-id <id>] [--ttl-seconds 3600] [--max-chars 2000]
```
| Flag | Default | Description |
| --- | --- | --- |
| `--queue-path` | *(required)* | JSON queue file path for the blind excerpt entry. |
| `--text` | `""` | Raw excerpt text to redact and enqueue. |
| `--file` | `""` | Optional file path whose text will be redacted and enqueued. |
| `--review-id` | `None` | Optional explicit `review_id`. |
| `--ttl-seconds` | `3600` | TTL in seconds before excerpt payload expiry. |
| `--max-chars` | `2000` | Maximum characters retained after redaction. |

### `scripts/org_bus_supervisor.py`

#### New Flags on `watch`
| Flag | Default | Description |
| --- | --- | --- |
| `--max-inflight-tasks` | `None` | `OrgRuntimeBounds` `max_inflight_tasks` ceiling (adaptive `min(max(16, len(entries)), 256)` when omitted). |
| `--max-replan-passes` | `3` | `OrgRuntimeBounds` `max_replan_passes` ceiling for `PivotController`. |
| `--calibration-out` | `""` | Optional JSONL path for `CalibrationStore` raw supervisor outcome logging. |
| `--strict-contract` | `False` | Validate repository layout directories against `OrgPhysicsContract` on startup. |

---

## 5. Fail-Open & Backward Compatibility Guarantees

- **Additive `status` payload**: Existing fields and ASCII tree output are unchanged; JSON outputs only gain a new `"control_plane"` key.
- **No-op telemetry**: `record_supervisor_outcome` is a no-op when `store=None`, and catches/ignores storage errors. Memory rollup emissions and blind excerpt exports during `rotate-shift` are similarly fail-open.
- **Optional dependencies**: Missing `BudgetLedger`, `CircuitRegistry`, `memory_rollup`, or `blind_excerpt` modules degrade cleanly to `None` / `available: False` without breaking core bus operations.
- **Exact error preservation**: `call_cs` re-raises the exact `RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {body}")` on HTTP errors and preserves `TimeoutError`, `URLError`, and `OSError`.
- **Explicit safety caps still fail closed**: `InsufficientBudgetError` during launch reservation and `ValueError` from `validate_supervisor_contract` are **not** swallowed.
