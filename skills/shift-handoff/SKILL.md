---
name: shift-handoff
description: Detect shift staleness (shift_budgets) and run lossless Shift N -> Parent -> Shift N+1 rotations with SHIFT_HANDOFF.md/json.
autonomic_hooks: ["pre_invocation", "shift_rotation", "compaction_recovery"]
produces: ["SquadForgeManifestV1", "TrialBriefV1"]
consumes: ["ShatterSlicePlanV1", "TruthCheckReceiptV1"]
triggers: ["shift-handoff", "rotate-shift", "staleness-red", "handoff"]
cli_verb: "fractalpus bus rotate-shift"
---

# `/shift-handoff` — Autonomic 4-Tier (`L0..L3`) Pre-Compaction Shift Rotation

Shared rules (Honesty Ladder, Bucket-A safety, human supremacy): `pcp/base.md`, `rules/AGENTS.md`.

## 1. Pre-Compaction Watermarks (`<400K` Strictly Below `~500K` Compaction Cliff)
Thresholds live in `fractalpus.config.json` under `shift_budgets` (override in `.ops/fractalpus.json` or `fractalpus preset <name>`; per-tier overrides in `by_level` across all 4 tiers `L0..L3`):
- **Autonomic `<400K` Rotation Watermarks:**
  - **Context window:** **`0.32` YELLOW** (prep & write capsule) / **`0.40` RED** (mandatory rotation strictly below Antigravity's `~500K` cliff on a 1M context window).
  - **Transcript size:** **`2.5 MB` YELLOW** / **`4.0 MB` RED** (config SSOT keys: `yellow_context_pct`, `red_context_pct`, `yellow_transcript_mb`, `red_transcript_mb`, `yellow_turns`, `red_turns`, `yellow_steps`, `red_steps`).
  - **Compaction ceiling:** **`pcp_rotation_compactions=1`** (`hooks/pcp_recovery_hook.py` emits `[SHIFT_ROTATION_TRIGGER]` at compaction `#1`; `hooks/shift_staleness_guard.py` enforces pre-compaction rotation).
- **Qualitative Signals:**
  - `GREEN`: fresh and mid-task (**never** rotate in `GREEN` to fake-save quota or dodge a bug).
  - `YELLOW`: phase seam, repeated re-reads/retries, or `0.32` / `2.5 MB` watermark -> trigger automatic rotation cleanly.
  - `RED`: scope drift, re-arguing, `0.40` / `4.0 MB`, or `CHECKPOINT #1` -> rotate immediately.
- **Rev-80 & Rev-82 Autonomic Continuity (Zero-Carbon, Zero Babysitting):** **L0** always rotates onto **`gemini-4-neon-xhigh`** preserving `/goal` continuity (zero Carbon defaults); **L1** defaults `gemini-helium-high` (range `gemini-helium-medium..gemini-4-neon-high`); **L2** defaults `gemini-helium-medium` (range `gemini-helium-low..gemini-4-neon-low`, ceiling `gemini-4-neon-medium`); **L3** defaults `gemini-helium-medium` (range `gemini-helium-low..gemini-helium-medium`, ceiling `gemini-4-neon-low`); workers/subagents default `gemini-helium-low`. Under **Rev-82 Autonomic Brain**, Shift N+1 automatically resumes full-organism reflexes (intent recovery, SmartScript composition, Jev S1 tuning, live BAI evolution, `reopen_radar`, blind-witness QA, `<180s` self-upgrade) without waiting for the human to invoke slash commands or copy-paste a boot prompt.

## 2. Lossless Transfer Packet (`SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` + `ShiftCapsuleV1`)
Write BOTH `<shift_dir>/SHIFT_HANDOFF.md` and `SHIFT_HANDOFF.json` plus a SHA-256 verified **`ShiftCapsuleV1`** (`fractalpus/shift_capsule.py` / `fractalpus handoff-compress`, 5-gate freshness proof) hydrated with C5 Arrival Tablets (`fractalpus epistemic` / `fractalpus genius-capsule`) and bi-temporal cone memory (`fractalpus memory query`):
1. **Intent (Verbatim):** Exact human directive, `/goal` state, Standing Authority constraints, and Bucket-A invariants.
2. **Receipts:** File paths, SHAs/PRs, exit codes, Honesty Ladder rung (`unit_verified` != `live_verified`), `DeliverableQAReceiptV1` / `DecisionEffectV1` pointers, and unverified items.
3. **Active Work:** Exact numeric PIDs, ports/GPUs, branches/worktrees, child CIDs (`fractalpus bus status --manifest <m> --tree`), manifests, active `@cos-1..@cos-N` PR leases (`fractalpus ship-sharded status`), and `0` zombie `/swarm` workers.
4. **Rejected Paths:** Dead ends, gotchas, falsified hypotheses + WHY (prevents Shift N+1 re-litigation).
5. **Open Tensions (Never Sanitize):** Flaky tests, half-wired seams, rival hypotheses, pending `SS-09..SS-11` or `DeliverableQAGate` findings, unresolved decisions.
6. **First-3-Moves:** Move 1 = Cold-Start Verification (`git status`, SHAs/PIDs/`ShiftCapsuleV1` freshness, `fractalpus status`); Moves 2–3 = immediate high-leverage parallel dispatches (SmartScripts / `bus launch --manifest` / `astra-pool`).

## 3. 5-Step Lossless Handshake, Non-Recursive Retirement & Live BAI Update
1. **Sync, Package & Validate (`PUSH, NEVER POLL`):** Sync `fractalpus board`, kill any native `/swarm` workers (`swarm{action:"kill"}`), write `SHIFT_HANDOFF.{md,json}` + `ShiftCapsuleV1` (or run `fractalpus smartscripts run shift-rotate`), and validate:
   ```bash
   fractalpus bus validate --kind handoff --file "<shift_dir>/SHIFT_HANDOFF.json"
   ```
   Push reactively via `send_message` / `fractalpus bus send` (logical `@parent` / `@l0` / `@cos` via `fractalpus bus directory`; durable `.ops/bus_inbox/` via `fractalpus bus inbox`; `hooks/stop_push_hook.py`) with path, trigger (`yellow`/`red`/`phase_boundary`), and top 3 tensions. **ZERO polling background tasks or `schedule(DurationSeconds=...)` polling timers** (singleton `fractalpus autopilot` / `supervisor-daemon` rescues stalls).
2. **Parent Audits:** Verify raw receipts, verbatim intent, unsanitized tensions, `ShiftCapsuleV1` freshness, and `fractalpus bus status --manifest <m> --tree`.
3. **Spawn Shift N+1 (Auto-Pin Active `L0`/`L1`):**
   ```bash
   fractalpus bus rotate-shift --archive
   # or explicit tier spawn:
   fractalpus bus launch-one --level <L0|L1|L2|L3> --role <role> --auto-role-layer
   ```
   `L0` spawns on `gemini-4-neon-xhigh` with `/goal` continuity; `L0`/`L1` auto-pin (`annotations.pinned = true`); `L2`/`L3` remain unpinned; hard `L4+` ceiling. Dynamic `pcp/roles/*.md` + active `E+ A- C+ N- O+` / `C+` specialist overlays hydrate automatically (live `ACTIVE` BAI, zero `SHADOW_EVAL`). Move #1 is Cold-Start Audit.
4. **Ack, Live `bus rebind` & Logical Directory Transfer:** Shift N+1 sends `[HANDOFF_ACK]` (or `[HANDOFF_DISCREPANCY]`), then rebind live manifests and transfer logical `@l0` / `@cos` aliases (`fractalpus bus directory`):
   ```bash
   fractalpus bus rebind --manifest "<manifest.json>" --parent-cid "<SHIFT_N+1_CID>"
   ```
5. **Non-Recursive Retirement & Live `RoleOutcomeEventV1` / BAI Posterior Update:**
   ```bash
   fractalpus bus retire --conversation-id "<SHIFT_N_CID>" --archive
   ```
   - Retires and unpins **Shift N non-recursively** so active rebound children keep running uninterrupted (recursively archive completed descendant subtrees ONLY on wave completion via `fractalpus bus close-wave`).
   - Every `bus retire` and `bus close-wave` automatically emits `RoleOutcomeEventV1`, updates live `ACTIVE` BAI posteriors, and records `DecisionEffectV1` `behavioral_delta` telemetry (4-System Yin-Yang: Blood S0 + hosted `jev-1.16.0` S1 — never local/`$0` + OpenRouter `:floor` S2 + Agentic S2).
