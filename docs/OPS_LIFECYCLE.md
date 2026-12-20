# Ops Lifecycle, L0 Guard & CI Router

Wave 8.5 / Epic F (`#183`) adds three focused operational guardrails:

## 1. L0 Ops-Surface Guard (`hooks/fractal_topology_guard.py`)
- Prevents L0 coordinator sessions from mutating operational control surfaces directly; delegates code edits and worker fan-out down the org tree.
- Covered by `tests/test_l0_ops_guard.py`.

## 2. Autonomous Lifecycle Plumbing (`scripts/org_bus.py`, `scripts/org_bus_supervisor.py`)
- **Bounded `bus status`:** Uses per-call and total wall-clock budgets (`FRACTALPUS_CS_STATUS_TIMEOUT_S`, `FRACTALPUS_STATUS_TIMEOUT_S`) and skips RPC calls when a shift card already records a terminal status, preventing hangs with many unreachable conversations (`rc=0 elapsed=2.256s`).
- **Compact `bus status --summary`:** Emits a single-line JSON summary (`< 2KB`) with `total`, `active`, `done`, `failed`, `retired`, `unresolved`, `by_level`, and `elapsed_ms`; default `bus status` output remains unchanged. Covered by `tests/test_org_bus_summary.py`.
- **`[DONE]` push & auto-retire:** `notify_and_maybe_retire_on_done` sends a `[DONE]` message to the parent on terminal `DONE.json` statuses and runs `retire --archive` only when the conversation has no active child shifts.
- **Idle-stall alerts:** `evaluate_stall_idle` and `format_idle_stall_alert` emit `[IDLE-STALL]` events when a conversation remains `IDLE` without progress past `stall_seconds`.
- Covered by `tests/test_org_bus_lifecycle.py` and `tests/test_done_schema_rsi.py`.

## 3. CI Router (`scripts/ci_router.py`)
- Classifies changed files and routes pull requests to the appropriate test and check lanes so focused edits do not wait on unrelated suites.
- Covered by `tests/test_ci_router.py`.
