# Adaptive Velocity Spine (W22-V3)

This document summarizes the three W22-V3 runtime components that tighten Fractalpus delegation latency, parallel bus lifecycle operations, and context-load shift hygiene.

---

## 1. Adaptive Tier-S/M/L Topology Guard (`hooks/fractal_topology_guard.py`)

`hooks/fractal_topology_guard.py` enforces the `L0 -> L1 -> L2 -> L3 -> atomic subagents` delegation law across `PreToolUse` and `PreInvocation` hook payloads while adapting depth to task scope via `_resolve_velocity_tier(payload, ws_root)`.

- **Tier Resolution (`_resolve_velocity_tier`)**:
  - **`S` (Sniper)**: Selected when `tier == "S"` (in `payload` or the caller's shift card) or `_resolve_is_sniper(payload, ws_root)` is `True`.
  - **`M` (Single-Slice)**: Selected when `tier == "M"` or `single_slice is True` (in `payload` or the caller's shift card). Passes `allow_l1_to_l3=(velocity_tier == "M")` into `_detect_illegal_tier_launch` and `_is_legal_child_launch`, permitting `L1` to launch `L3` directly without an intermediate `L2`.
  - **`L` (Full 4-Tier, default)**: Enforces strict tier-adjacency (`L0 -> L1 -> L2 -> L3 -> atomic subagents`), forbids direct code edits at `L0`/`L1` (outside `allowed_coordinator_edit_globs`), and blocks `L4+` launches at all levels.

---

## 2. Parallel Async Bus RPC (`fractalpus/bus_parallel.py` + `scripts/org_bus_supervisor.py`)

`fractalpus/bus_parallel.py` provides pure-stdlib (`ThreadPoolExecutor` + `concurrent.futures.wait`, Python 3.10+, `python -I` compatible) concurrent RPC helpers that preserve input order and never drop partial results:

- **`RpcResult[R]`**: Frozen dataclass (`index`, `item`, `ok`, `value`, `error`, `timed_out`, `elapsed_s`) capturing per-item outcomes, exceptions, and timeouts.
- **`parallel_map_rpc(items, fn, max_workers=8, timeout_s=30.0)`**: Executes `fn(item)` concurrently, returning `list[RpcResult[R]]` aligned to the original input indices.
- **`parallel_retire_tree(cids, retire_fn, *, max_workers=8, timeout_s=30.0)`**: Concurrently retires a tree of conversation IDs.
- **`parallel_launch_slots(slots, launch_fn, *, max_workers=8, timeout_s=30.0)`**: Concurrently launches conversation slots.

In `scripts/org_bus_supervisor.py`, `parallel_map_rpc(pending_cids, state_fn)` fans out child state queries and `parallel_retire_tree(target_desc_cids, _retire_one_desc)` retires descendant conversation trees concurrently.

---

## 3. Real Turn/Token Shift Watchdog (`hooks/shift_staleness_guard.py`)

`hooks/shift_staleness_guard.py` is a `PreInvocation` watchdog that runs strictly at turn start (`invocationNum == 0`) via `handle_pre_invocation(payload, now=None)` and avoids double-nagging with `pcp_recovery_hook.py` (which owns `CHECKPOINT #1` and `CHECKPOINT #2+` `[SHIFT_ROTATION_TRIGGER]`):

- **Transcript Inspection (`_inspect_transcript`)**: Streams the JSONL transcript line-by-line to compute:
  - `real_turns`: Count of `PLANNER_RESPONSE` / `assistant` records (falling back to `USER_INPUT` / `user`), making the watchdog immune to micro-step inflation.
  - `approx_tokens` & `context_pct`: Uses `input_tokens + cache_read_tokens + output_tokens` from the latest planner response (or `total_text_bytes / 4.0` fallback) divided by `context_window_tokens` (default `1_000_000.0`).
  - `size_mb` and `compactions` (via `pcp_engine.scan_transcript_checkpoints`).
- **Staleness Evaluation (`evaluate_staleness`)**:
  - Evaluates `yellow_turns` (`60.0`) / `red_turns` (`120.0`), `yellow_context_pct` (`0.65`) / `red_context_pct` (`0.85`), `yellow_transcript_mb` / `red_transcript_mb`, and the hard Red `red_compactions` ceiling (`>= 4`).
  - Falls back to `yellow_steps` / `red_steps` only when no transcript is available.
  - Wall-clock `age_hours` never triggers Yellow or Red rotation.
- **Debounced State**: Persists per-conversation level (`green` -> `yellow` -> `red`) atomically via `_atomic_write(_state_path(payload), state)` so each escalation fires once.
