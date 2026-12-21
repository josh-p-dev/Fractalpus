# Multi-Manifest Bus DX & Field-Test Ergonomics (`W22-F`)

This guide covers the Wave 22-F ergonomics and multi-manifest `org_bus` improvements for Windows PowerShell 5.1 and multi-repo consumers.

## 1. Multi-Manifest & Standalone Sniper Tracking (`--manifest`, `--all-active`)
`fractalpus bus watch`, `fractalpus bus status`, and `fractalpus bus rebind` now support:
- **Repeatable `--manifest` / `--registry-json`:** Pass multiple manifest/registry files in a single command (e.g. `--manifest wave1.json --manifest wave2.json`).
- **`--all-active`:** Automatically discovers all active, non-retired shift cards in `shifts_dir` — including standalone `fractalpus bus launch-sniper` conversations — giving coordinators a single pane of glass and a single `bus rebind --all-active --to-parent <cid>` call during shift handoff.

## 2. Built-In Watch Heartbeat & Deduplicated `STALL_IDLE`
- **`--heartbeat-sec <N>` on `bus watch`:** Emits a lightweight `[HEARTBEAT]` wakeup line/event if no child settles within `N` seconds, eliminating manual timer re-arming churn.
- **One-shot `STALL_IDLE`:** `STALL_IDLE` is emitted once per idle episode (resetting only when the child resumes progress) rather than spamming every poll interval.

## 3. Unified CLI Flag Aliases & Standalone Issues
- **Flag parity:** `--manifest` <-> `--registry-json`, `--parent-id` <-> `--parent-cid`, and `--epic`/`--issue` <-> `epic_issue`/`ticket_issue` in both CLI and manifest JSON.
- **`--standalone-issue <N>` on `bus launch-one`:** Binds single-issue org/meta tasks without requiring a synthetic `--epic N --issue N` pair.
- **`--registry-out <path>` on `bus launch --manifest`:** Writes/updates a clean registry JSON at `<path>`.
- **Child-writable `DONE.json` default:** When `--output-dir` (or manifest `output_dir`) is omitted, `org_bus` defaults to repo-local `.ops/shifts/<slot>/` (never parent `brain/<cid>/scratch/`).

## 4. PowerShell 5.1-Safe `topology` & `doctor` Parity Checks
- **`fractalpus topology --use-jev --task-file <path>` (or `--task-json -`):** Reads task specs from file or `stdin` to avoid Windows PowerShell 5.1 quote-stripping `JSONDecodeError`, and extracts differentiating features via `fractalpus.jev_features`.
- **`fractalpus doctor`:** Verifies `fractalpus.jev_features` importability, checks installed wheel version vs. plugin `pyproject.toml`/`plugin.json` version parity, and flags leftover `~-*` temp debris.
