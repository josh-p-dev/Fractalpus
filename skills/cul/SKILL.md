---
name: cul
description: >-
  Safely adopt Fractalpus Computer Use Layer (fractalpus cul) for owned-window
  desktop perception, transactional input, atomic kill-switch control, and
  outcome telemetry.
---

# `/cul` — Computer Use Layer (`fractalpus cul`)

Safe operational workflow for the Rust-backed **Fractalpus Computer Use Layer** (`crates/fractalpus-cul`), exposed via the native `fractalpus cul` CLI. All live actions are opt-in, lease-bounded, owned-window scoped, and fail-closed.

## 1. Build Prerequisite

Build the native `cul_cli` binary with live Windows support when running against owned desktop windows:

```bash
cargo build --manifest-path crates/fractalpus-cul/Cargo.toml --release --features windows_live --bin cul_cli
```

If `cul_cli` is missing or unbuilt, `fractalpus cul` fails closed instead of falling back to unguarded input paths.

## 2. Owned-Window Workflow

Run perception and transactional input strictly through `fractalpus cul` targeting an owned demo window or an explicitly allowlisted handle:

```bash
# Inspect runtime availability, active config, and kill-switch state
fractalpus cul status

# Inspect display and window topology
fractalpus cul topology

# Launch/run the owned-window transactional operator demo
fractalpus cul operator --owned-window-demo

# Capture the owned demo window surface
fractalpus cul capture --hwnd owned-demo

# Probe UI/text state inside the authorized window
fractalpus cul probe --text <query>

# Replay recent outcome receipts and summary stats from .ops/cul_outcomes.jsonl
fractalpus cul replay

# Check authorization boundaries and lease eligibility
fractalpus cul auth
```

See [`docs/cul/README.md`](../../docs/cul/README.md) for offline `trace-v1` / `predict-v1` verification and replay parity tooling.

## 3. Authorization Boundaries (`fractalpus.config.json`)

Configure `cul` explicitly in `.ops/fractalpus.json` (or machine-local `.ops/fractalpus.local.json`). Defaults are disabled and restrictive:

| Key | Default | Role |
| :--- | :--- | :--- |
| `cul.enabled` | `false` | Master opt-in switch; live actions are denied when `false`. |
| `cul.allowed_tiers` | `["L0", "L1", "L2", "L3"]` | Org tiers authorized to invoke `fractalpus cul`. |
| `cul.hwnd_allowlist` | `[]` | Explicit allowlist of target window handles permitted for live access. |
| `cul.process_allowlist` | `[]` | Explicit allowlist of target process names permitted for live access. |
| `cul.max_lease_ttl_sec` | `120` | Hard upper bound (seconds) on any single control lease. |
| `cul.kill_switch_path` | `".ops/cul_kill_switch"` | Path to the atomic kill-switch sentinel file. |
| `cul.outcomes_log_path` | `".ops/cul_outcomes.jsonl"` | Append-only JSONL telemetry log for CUL outcomes. |

## 4. Atomic Kill-Switch

Use the atomic kill-switch to halt all `fractalpus cul` actions immediately across concurrent agents:

```bash
# Engage the kill-switch atomically (blocks all subsequent CUL actions)
fractalpus cul kill-switch engage

# Inspect current kill-switch state
fractalpus cul kill-switch status

# Clear the kill-switch once the operator has verified safety
fractalpus cul kill-switch clear
```

## 5. Fail-Closed Behavior

- **Missing binary:** If `cul_cli` is not built or found, commands fail closed with an explicit build instruction (`cargo build --manifest-path crates/fractalpus-cul/Cargo.toml --release --features windows_live --bin cul_cli`).
- **Kill-switch pre-check:** When `.ops/cul_kill_switch` is engaged, `fractalpus cul` aborts before dispatching any action, returning exit code **`2`** with structured JSON containing `"abstained": true`.
- **PreToolUse safety hook:** Direct raw `SendInput` invocations and unguarded `cul_cli operator` calls bypassing the native `fractalpus cul` wrapper are blocked by `hooks/guard_universal_safety.py`.

## 6. Outcome Telemetry

Every invocation appends a structured JSONL record to `cul.outcomes_log_path` (default `.ops/cul_outcomes.jsonl`) capturing:

- `timestamp_utc` — ISO-8601 UTC timestamp ending in `Z`
- `command` — CUL subcommand executed (e.g., `topology`, `operator`, `capture`, `probe`)
- `backend` — execution backend (e.g., `windows_live`, `stub`, or `python_gate`)
- `task_success` — boolean indicating whether the task completed successfully
- `action_latency_ms` — numeric action latency in milliseconds
- `dirty_rect_hit` — boolean indicating dirty-rect cache hit
- `preempted` — boolean indicating preemption during execution
- `abstained` — boolean indicating fail-closed abstention (e.g., kill-switch engaged or `cul_cli_not_found`)
- `reason` — optional concise reason code or message

`fractalpus vitals` (backed by `scripts/org_vitals.py`) reads `.ops/cul_outcomes.jsonl` to surface CUL adoption, abstention rate, and health signals without requiring live desktop access.
