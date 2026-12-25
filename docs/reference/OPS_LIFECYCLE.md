# Ops Lifecycle, L0 Guard & CI Router

Wave 8.5 / Epic F (`#183`) adds three focused operational guardrails:

## 1. L0 Ops-Surface Guard (`hooks/fractal_topology_guard.py`)
- Prevents L0 coordinator sessions from mutating operational control surfaces directly; delegates code edits and worker fan-out down the org tree.
- Covered by `tests/test_l0_ops_guard.py`.

## 2. Autonomous Lifecycle Plumbing (`scripts/org_bus.py`, `scripts/org_bus_supervisor.py`)
- **Bounded `bus status`:** Uses per-call and total wall-clock budgets (`FRACTALPUS_CS_STATUS_TIMEOUT_S`, `FRACTALPUS_STATUS_TIMEOUT_S`) and skips RPC calls when a shift card already records a terminal status, preventing hangs with many unreachable conversations (`rc=0 elapsed=2.256s`).
- **Compact `bus status --summary`:** Emits a single-line JSON summary (`< 2KB`) with `total`, `active`, `done`, `failed`, `retired`, `unresolved`, `by_level`, and `elapsed_ms`; default `bus status` output remains unchanged. Covered by `tests/test_org_bus_summary.py`.
- **Active-only `bus status --only-active`:** Hides retired/archived entries in both JSON and table modes (even if combined with `--include-retired` or `--all`); default output when omitted is unchanged.
- **`[DONE]` push & auto-retire:** `notify_and_maybe_retire_on_done` sends a `[DONE]` message to the parent on terminal `DONE.json` statuses and runs `retire --archive` only when the conversation has no active child shifts.
- **Idle-stall alerts:** `evaluate_stall_idle` and `format_idle_stall_alert` emit `[IDLE-STALL]` events when a conversation remains `IDLE` without progress past `stall_seconds`.
- Covered by `tests/test_org_bus_lifecycle.py` and `tests/test_done_schema_rsi.py`.

## 3. CI Router (`scripts/ci_router.py`)
- Classifies changed files and routes pull requests to the appropriate test and check lanes so focused edits do not wait on unrelated suites.
- Covered by `tests/test_ci_router.py`.

## 4. Wave 15 RSI Hygiene (`#371`, Epic `#326`)
- **Sniper L2 exemption (`hooks/fractal_topology_guard.py`, `scripts/org_bus.py`):** `_resolve_sniper_context` recognizes `sniper: true`, `role == "sniper"`, and `composable_role == "sniper"` (case-insensitive) from payload or shift card while preserving an explicit `payload["sniper"] is False` override. Sniper L2 sessions are exempted from the L2 child-launch / 8-shell-command escalation hard-block while retaining `sniper_files`, critical-governance, and `sniper_max_files: 10` cap rails. `org_bus.cmd_launch` and `org_bus.cmd_launch_one` also propagate `sniper: true` and `sniper_files` onto minted shift cards.
- **Bus control command recognition & exemptions (`hooks/fractal_topology_guard.py`):** `_ORG_BUS_CMD_RE` recognizes `fractalpus_cli.py bus` (including quoted/unquoted absolute paths with forward or back slashes), ensuring both control exemptions (`retire`, `status`, `watch`, `validate`, `rotate-shift`, `rebind`, `prune-cards`, `audit-worktrees`) and illegal tier-skip / `L4+` launch blocks apply uniformly. Per-segment checking in `_is_exempt_bus_control_cmd` remains strict so chained non-bus commands are not exempted.
- **`bus launch --manifest` structured JSON summary (`scripts/org_bus.py`):** `cmd_launch` emits and flushes a structured JSON summary line on stdout (`ok`, `manifest`, `launched_count`, `skipped_count`, `failed_count`, `launched`, `skipped`, `failed`) covering all launched, idempotently skipped, and failed slots (with `conversation_id` whenever created) — including before raising on partial failure.
- **`board transition --status done` hint (`scripts/gh_board.py`):** `done` remains invalid for `transition`; `compute_status_label_delta` and `cmd_transition` include an explicit `fractalpus board close --issue <N>` hint in the `ValueError` message.
- **Physics-bounded `max_parallel_*` fan-out (`hooks/fractal_topology_guard.py`):** `max_parallel_l1`, `max_parallel_l2_per_l1`, `max_parallel_l3_per_l2`, `max_workers_per_l2`, and `max_subagents_per_l3` default to `null` (unlimited — `null` or `0` is treated as unbounded, physics-bounded by disjointness & host/budget backpressure, and rendered cleanly without `max 0` / `max None`). Explicit positive integers remain supported for backward-compatible custom caps.
- **Self-deadlock fix for `launch-one` / `launch --manifest` / multiline PS (`hooks/fractal_topology_guard.py`):** `_normalize_line_continuations` joins PowerShell/POSIX line continuations before bus parsing; `_is_legal_child_launch` recognizes `bus launch --manifest <path>`; and `track_unbranched` excludes legal `is_child_launch` commands so launching a child can never be blocked by the `unbranched_cmd_steps >= 8` "zero child launches" guard.
- Covered by `tests/test_w15_rsi_hygiene.py`.
