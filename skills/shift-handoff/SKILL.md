---
name: shift-handoff
description: Detect shift staleness (shift_budgets) and run lossless Shift N -> Parent ->. Shift N+1 rotations with SHIFT_HANDOFF.md/json. (Fractalpus)
autonomic_hooks: ["pre_invocation", "shift_rotation", "compaction_recovery"]
produces: ["SquadForgeManifestV1", "TrialBriefV1"]
consumes: ["ShatterSlicePlanV1", "TruthCheckReceiptV1"]
triggers: ["shift-handoff", "rotate-shift", "staleness-red", "handoff"]
cli_verb: "fractalpus bus rotate-shift"
disable-slash-command: true
---

# `[shift-handoff](slashCommand;shift-handoff)` — Autonomic 4-Tier (`L0..L3`) Pre-Compaction Shift Rotation

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Shared rules (Honesty Ladder, Bucket-A safety, human supremacy): `pcp/base.md`, `rules/AGENTS.md`.

## 1. Pre-Compaction Watermarks (`shift_budgets.*` SSOT)
Thresholds live exclusively in `fractalpus.config.json` under `shift_budgets.*` (override in `.ops/fractalpus.json` or `fractalpus preset <name>`; per-tier overrides in `shift_budgets.by_level` across `L0..L3`):
- **Rotation Watermarks:** Governed by `shift_budgets.{yellow_context_pct,red_context_pct,yellow_transcript_mb,red_transcript_mb,yellow_turns,red_turns,yellow_steps,red_steps}` and `shift_budgets.pcp_rotation_compactions` (`hooks/pcp_recovery_hook.py` emits `[SHIFT_ROTATION_TRIGGER]`; `hooks/shift_staleness_guard.py` enforces pre-compaction rotation).
- **Qualitative Signals (Context-First Policy):**
  - `GREEN` (`<75%` context): fresh and mid-task (**never** rotate in `GREEN` to fake-save quota or dodge a bug).
  - `YELLOW` (`75%` context): trigger detached, zero-window, idempotent pre-warm via `fractalpus handoff prewarm --cid <cid>` (runs at most once per 10% context milestone, writing verified `SHIFT_HANDOFF.{md,json}` + SHA-256 `SHIFT_HANDOFF_INDEX.json` to `.ops/shifts/handoff_cache/<cid>/`), and inspect with `fractalpus handoff inspect --cid <cid>`. Rotate cleanly at the next phase seam.
  - `RED` (`85%` context): scope drift, re-arguing, `shift_budgets` red watermark, or `[SHIFT_ROTATION_TRIGGER]` -> rotate immediately using the pre-warmed 3-Gear lossless handoff packet.
- **Autonomic Continuity (`models.*` & `gears.*` SSOT):** **L0** rotates onto `models.l0` preserving `[goal](slashCommand;goal)` continuity; `L1..L3` and workers resolve from `models.*` / `gears.*` in `fractalpus.config.json`. Shift N+1 automatically resumes full-organism reflexes (intent recovery, SmartScript composition, Jev S1 tuning, live BAI evolution, `reopen_radar`, blind-witness QA, `<180s` self-upgrade) without waiting for the human to invoke slash commands or copy-paste a boot prompt.

## 2. Lossless Transfer Packet (`SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` + `ShiftCapsuleV1`)
Every rotating shift (`L0`/`L1`/`L2`/`L3`) **MUST** generate `<shift_dir>/SHIFT_HANDOFF.md` and `SHIFT_HANDOFF.json` via the **3-Gear Full-Session Lossless Handoff & Behavioral Self-Improvement SmartScript** (`fractalpus.consolidation.full_session_handoff_organ.synthesize_lossless_shift_handoff`, invoked automatically by `fractalpus bus launch-one --handoff-from-cid <outgoing_cid>`, with graceful fallback to `lossless_handoff_compressor`) instead of hand-writing lossy summaries. There are **zero 60-line handoff truncation cliffs**, and **verbatim Founder directives are preserved intact**. Pair with a SHA-256 verified **`ShiftCapsuleV1`** (`fractalpus/shift_capsule.py` / `fractalpus handoff-compress`, 5-gate freshness proof) hydrated with C5 Arrival Tablets (`fractalpus epistemic` / `fractalpus genius-capsule`) and bi-temporal cone memory (`fractalpus memory query`):
1. **Intent (Verbatim):** Exact human directive, `[goal](slashCommand;goal)` state, Standing Authority constraints, and Bucket-A invariants.
2. **Receipts:** File paths, SHAs/PRs, exit codes, Honesty Ladder rung (`unit_verified` != `live_verified`), `DeliverableQAReceiptV1` / `DecisionEffectV1` pointers, and unverified items.
3. **Active Work:** Exact numeric PIDs, ports/GPUs, branches/worktrees, child CIDs (`fractalpus bus status --manifest <m> --tree`), manifests, lights-out `fractalpus autopilot` status (`heartbeat`, `release_train`, `ci_triage`), live GitHub Board health from `.ops/board_audit_cache.json` (`stale_in_progress`, `starved_mega_epics`, `total_findings`, cache age/freshness), and `0` zombie `[swarm](slashCommand;swarm)` workers. **Do NOT propagate manual multi-CoS merge-babysitter farms across shifts; `fractalpus autopilot` is the default merge/release/rescue engine.**
4. **Rejected Paths:** Dead ends, gotchas, falsified hypotheses + WHY (prevents Shift N+1 re-litigation).
5. **Open Tensions (Never Sanitize):** Flaky tests, half-wired seams, rival hypotheses, pending `SS-09..SS-11` or `DeliverableQAGate` findings, unresolved decisions.
6. **First-3-Moves:** Move 1 = Cold-Start Verification (`git status`, SHAs/PIDs/`ShiftCapsuleV1` freshness, `fractalpus status`); Moves 2–3 = immediate high-leverage parallel dispatches (SmartScripts / `bus launch --manifest` / `astra-pool`).

## 3. 5-Step Lossless Handshake, Non-Recursive Retirement & Live BAI Update
1. **Sync, Package & Validate (`PUSH, NEVER POLL`):** Sync `fractalpus board`, kill any native `[swarm](slashCommand;swarm)` workers (`swarm{action:"kill"}`), write `SHIFT_HANDOFF.{md,json}` + `ShiftCapsuleV1` (or run `fractalpus smartscripts run shift-rotate`), and validate:
   ```bash
   fractalpus bus validate --kind handoff --file "<shift_dir>/SHIFT_HANDOFF.json"
   ```
   Push reactively via `send_message` / `fractalpus bus send` (logical `@parent` / `@l0` via `fractalpus bus directory`; durable `.ops/bus_inbox/` via `fractalpus bus inbox`; `hooks/stop_push_hook.py`) with path, trigger (`yellow`/`red`/`phase_boundary`), and top 3 tensions. **ZERO polling background tasks or `schedule(DurationSeconds=...)` polling timers** (singleton `fractalpus autopilot` / `supervisor-daemon` rescues stalls).
2. **Parent Audits:** Verify raw receipts, verbatim intent, unsanitized tensions, `ShiftCapsuleV1` freshness, and `fractalpus bus status --manifest <m> --tree`.
3. **Spawn Shift N+1 (Auto-Pin Active `L0`/`L1` & Full-Session Handoff):**
   ```bash
   fractalpus bus rotate-shift --archive --no-recursive
   # or explicit tier spawn with 3-Gear lossless full-session handoff:
   fractalpus bus launch-one --level <L0|L1|L2|L3> --role <role> --auto-role-layer --handoff-from-cid <outgoing_cid>
   ```
   Passing `--handoff-from-cid <outgoing_cid>` runs `fractalpus.consolidation.full_session_handoff_organ.synthesize_lossless_shift_handoff` (graceful fallback to `lossless_handoff_compressor`) so Shift N+1 receives full `SHIFT_HANDOFF.{md,json}` with zero 60-line truncation cliffs and verbatim Founder directives intact.
   Rotation defaults to **non-recursive** (`recursive=False` / `--no-recursive`) so active children keep running uninterrupted; recursive retirement runs ONLY when `--recursive` is explicitly passed or via `fractalpus bus close-wave`. `L0` spawns on `models.l0` with `[goal](slashCommand;goal)` continuity; `L0`/`L1` auto-pin (`annotations.pinned = true`); `L2`/`L3` remain unpinned; hard `L4+` ceiling. Dynamic `pcp/roles/*.md` + active `E+ A- C+ N- O+` / `C+` specialist overlays hydrate automatically (live `ACTIVE` BAI, zero `SHADOW_EVAL`). Move #1 is Cold-Start Audit.
4. **Ack, Live `bus rebind` & Logical Directory Transfer:** Shift N+1 sends `[HANDOFF_ACK]` (or `[HANDOFF_DISCREPANCY]`), then rebind live manifests and transfer logical `@l0` / lights-out `autopilot` directory bindings (`fractalpus bus directory`):
   ```bash
   fractalpus bus rebind --manifest "<manifest.json>" --parent-cid "<SHIFT_N+1_CID>"
   ```
5. **Non-Recursive Retirement & Live `RoleOutcomeEventV1` / BAI Posterior Update:**
   ```bash
   fractalpus bus retire --conversation-id "<SHIFT_N_CID>" --archive
   ```
   - Retires and unpins **Shift N non-recursively** so active rebound children keep running uninterrupted (recursively archive completed descendant subtrees ONLY on wave completion via `fractalpus bus close-wave`).
   - Every `bus retire` and `bus close-wave` automatically emits `RoleOutcomeEventV1`, updates live `ACTIVE` BAI posteriors, and records `DecisionEffectV1` `behavioral_delta` telemetry (4-System Yin-Yang: Blood S0 + hosted `jev-1.16.0` S1 — never local/`$0` + OpenRouter `:floor` S2 + Agentic S2).
