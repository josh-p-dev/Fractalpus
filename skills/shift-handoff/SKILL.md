---
name: shift-handoff
description: Detect shift staleness (shift_budgets) and run lossless Shift N -> Parent -> Shift N+1 rotations with SHIFT_HANDOFF.md/json.
---

# `/shift-handoff` — Staleness & Rotation

Shared rules (Honesty Ladder, safety, human supremacy): `pcp/base.md`, `rules/AGENTS.md`.

## 1. Staleness (`shift_budgets` SSOT)
Thresholds are defined once in `fractalpus.config.json` under `shift_budgets` (override in `.ops/fractalpus.json` or `fractalpus preset <name>`):
- **Numeric thresholds (SSOT keys in `shift_budgets`):** `yellow_steps`, `red_steps`, `yellow_turns`, `red_turns`, `yellow_transcript_mb`, `red_transcript_mb`, `pcp_rotation_compactions`, and per-tier overrides in `by_level`.
- **Qualitative signals:**
  - `GREEN`: mid-task and fresh (never rotate in GREEN to save quota or dodge a bug).
  - `YELLOW` (Prep): phase seam or repeated re-reads/fix attempts.
  - `RED` (Rotate): scope mutated or re-arguing / repeated failures.

**Automatic Rotation Policy:** On the **yellow threshold** (`shift_budgets`), rotate shifts **automatically** via `fractalpus bus launch-one --level L0` (for L0 shifts) or the parent tier's `fractalpus bus launch-one`. Never ask the human to copy-paste a boot prompt to rotate shifts.

## 2. Packet (BOTH Files)
`<shift_dir>/SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` with 6 sections:
1. **Intent (Verbatim):** Exact directive + immutable constraints.
2. **Receipts:** Paths, SHAs/PRs, exit codes, Honesty Ladder rung (`pcp/base.md`), unverified items.
3. **Active Work:** PIDs, ports/GPUs, branches/worktrees, child CIDs (`status --tree`), manifests; `0` zombie `/swarm` workers.
4. **Rejected Paths:** Dead ends, gotchas, falsified hypotheses + WHY.
5. **Open Tensions (Never Sanitize):** Flaky tests, half-wired seams, rivals, decisions.
6. **First-3-Moves:** Move 1 = Cold-Start Verification (`git status`, SHAs/PIDs/tests); Moves 2–3 next actions.

## 3. 5-Step Handshake
1. **Sync & Write:** `fractalpus board board|transition|close`, kill `/swarm` workers (`swarm{action:"kill"}`), write packet, validate:
   `fractalpus bus validate --kind handoff --file "<shift_dir>/SHIFT_HANDOFF.json"`
   Push reactively via `send_message` / `fractalpus bus send` (logical `@parent` / `@l0` via `fractalpus bus directory`; durable `.ops/bus_inbox/` via `fractalpus bus inbox`) with path, trigger (`yellow`/`red`/`phase_boundary`), and top 3 tensions.
2. **Parent Audits:** Verify receipts, verbatim intent, tensions, `fractalpus bus status --tree`.
3. **Spawn N+1 (Auto-Pin `L0`/`L1`):** `fractalpus bus launch-one --level <L0|L1|L2|L3> --role <role> --auto-role-layer` (`L0`/`L1` auto-pinned `annotations.pinned = true`; `L2`/`L3` unpinned; hard `L4+` ceiling). Move #1: Cold-Start Audit.
4. **Ack & Rebind:** N+1 sends `[HANDOFF_ACK]`/`[HANDOFF_DISCREPANCY]`, then `fractalpus bus rebind --manifest "<m>" --parent-cid "<SHIFT_N+1_CID>"`.
5. **Retire N (Auto-Unpin & Recursive Archive):** `fractalpus bus retire --conversation-id "<SHIFT_N_CID>" --archive` — unpins and archives Shift N (and recursively archives any completed descendant `L2`/`L3`/trial chats so `0` stale conversations remain in the operator sidebar).
