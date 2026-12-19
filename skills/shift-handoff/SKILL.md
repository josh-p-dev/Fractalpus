---
name: shift-handoff
description: >-
  Detect shift staleness objectively (Green/Yellow/Red rubric driven by
  fractalpus.config.json shift_budgets) and execute a lossless Shift N ->
  Parent -> Shift N+1 conversation rotation using SHIFT_HANDOFF.md +
  SHIFT_HANDOFF.json, cold-start verification, and clean fractalpus bus retirement.
---

# `/shift-handoff` — Shift-Staleness Detection & Lossless Shift Transfer

Long-running conversations accumulate hidden context rot, compaction summaries that erase nuances, and tunnel vision. Rotating cleanly to **Shift N+1** preserves velocity and forest-level clarity — **without** falling into fake "quota-conservation" stopping.

---

## 1. Shift-Staleness Rubric (Green / Yellow / Red)

Thresholds are read dynamically from `shift_budgets` in `fractalpus.config.json` (override per repo in `.ops/fractalpus.json` or with `fractalpus preset <name>`). Balanced defaults are shown below:

| Signal | GREEN (Keep Executing) | YELLOW (Finish Step, Prepare Handoff) | RED (Rotate at Next Safe Boundary) |
| :--- | :--- | :--- | :--- |
| **Trajectory Steps** | `< yellow_steps` (`160`) | `160-279` steps | `>= red_steps` (`280`) |
| **Compaction Cycles** | `< pcp_rotation_compactions` (`2`) | `2-3` compactions | `>= red_compactions` (`4`) |
| **Transcript Size** | `< yellow_transcript_mb` (`4 MB`) | `4-10 MB` | `>= red_transcript_mb` (`10 MB`) |
| **Phase Boundary** | Mid-atomic task | Natural phase seam reached (e.g., Recon -> Build) | Scope/mission mutated cleanly |
| **Mental Model / Error Loop** | Clean progress, fresh reads | Re-reading the same unmodified file `>= 2x`, or `>= 3` consecutive micro-fixes on one symptom | Re-arguing a resolved decision, contradicting earlier receipts, or `>= 4` failed fix loops |

### Anti-Premature-Stop Guardrail
- **NEVER** trigger `/shift-handoff` in GREEN solely to "conserve quota", dodge a hard bug, or avoid running a ready verification test.
- **DO** trigger `/shift-handoff` cleanly on YELLOW at a natural phase boundary or immediately on RED — handoff transfers momentum to a fresh Shift N+1; it never abandons the mission.

---

## 2. Lossless Shift Handoff Packet (Write BOTH Files!)

Write BOTH `<shift_dir>/SHIFT_HANDOFF.md` (narrative) AND `<shift_dir>/SHIFT_HANDOFF.json` (validated via `fractalpus bus validate --kind handoff --file "<shift_dir>/SHIFT_HANDOFF.json"`). Every packet MUST contain **all 6 mandatory sections**:

1. **Original Founder / Parent Intent (Verbatim Anchor + Immutable Constraints):** Quote the exact directive verbatim and list non-negotiable constraints.
2. **Verified Receipts & Ground Truth Ledger (Honesty Ladder Tagged):** Exact paths, commit SHAs / PR numbers, command exit codes, and SHA-256 hashes where relevant, tagged with Honesty Ladder rung (`intended` | `implemented` | `unit_verified` | `integrated` | `live_run` | `experientially_evaluated` | `founder_accepted`). Explicitly list what was **NOT** verified yet.
3. **Active Work, Live Processes & Ownership Map:** Exact numeric PIDs of background services, active remote GPUs/ports, open git branches/worktrees, active child conversation IDs (`fractalpus bus status --tree`, including any `level:L3` Mode A leaves), and watch manifest paths. Confirm intra-shift `/swarm` workers are retired (`0` zombies).
4. **Reasoning Trace & Rejected-Path Mini-Graveyard:** Dead ends, falsified hypotheses, CLI gotchas, and rejected designs **and WHY they failed**.
5. **Unresolved Contradictions, Design Tensions & Open Risks (NEVER SANITIZE!):** Disagreements, flaky tests, half-wired seams, rival hypotheses, and decisions needing parent or Founder input.
6. **Concrete First-3-Moves Entry Sequence for Shift N+1:**
   - **Move 1 MUST be a Cold-Start Verification Check** (`git status`, verify cited SHAs/files/PIDs/tests directly).
   - **Move 2 & Move 3:** Highest-leverage immediate actions.

---

## 3. Exact 5-Step Handshake Protocol (`Shift N -> Parent -> Shift N+1`)

1. **Shift N Stabilizes, Syncs GitHub Board & Writes Packet:**
   - Sync GitHub Issues (`fractalpus board board` + `fractalpus board transition` / `fractalpus board close`).
   - Finish or pause atomic writes, retire intra-shift `/swarm` workers (`swarm{action:"kill"}`), write `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json`.
   - Validate mechanically:
     ```bash
     fractalpus bus validate --kind handoff --file "<shift_dir>/SHIFT_HANDOFF.json"
     ```
   - `send_message` Parent (`L0`, `L1`, or `L2`) with packet path, trigger level (`yellow`/`red`/`phase_boundary`), and top 3 unresolved tensions.
2. **Parent Audits Completeness:** Checks for missing receipts, paraphrased intent, or hidden unresolved tensions; verifies live hierarchy via `fractalpus bus status --tree`.
3. **Parent Spawns Shift N+1 (`fractalpus bus launch-one`):** Uses the `5x8` PCP matrix (`--level <L1|L2|L3> --role <role> --auto-role-layer`; `level:L3` capped at leaf atomic subagents, L4+ forbidden). Points directly at `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` with Move #1 mandating Cold-Start Verification.
4. **Shift N+1 Performs Cold-Start Audit, Rebinds & Acks:** Sends `[HANDOFF_ACK]` if verified, or `[HANDOFF_DISCREPANCY]` citing exact diffs while Shift N is still unretired. Once verified, rebind any active child conversations and shift cards to the new parent:
   ```bash
   fractalpus bus rebind --manifest "<manifest>" --parent-cid "<SHIFT_N+1_CID>"
   ```
5. **Parent Retires Shift N Cleanly:**
   ```bash
   fractalpus bus retire --conversation-id "<SHIFT_N_CID>" --archive
   ```
   *(Never delete completed shift transcripts; `retire --archive` preserves the forensic record.)*
