---
name: rsi-loop
description: >-
  Closed-loop operational RSI across waves/shifts: Observe MAST-tagged
  friction, Diagnose (Programs vs Intelligence), Patch with Reason+Expiry,
  and Verify compounding ROI.
---

# `/rsi-loop` — Operational RSI (Living RSI)

Convert wave friction into small upgrades in `pcp/roles/`, `skills/`, `hooks/`, and tests using **Living RSI** (Immutable Rails, Graveyard v2, SmartScripts JIT, Empirical GEPA/AutoPR). Canonical invariants: `pcp/base.md`, `rules/AGENTS.md`.
All claims require full **Jeverage hash-chained receipts** (`peer_sniper_enabled: false` default — strictly opt-in with 1-pass cap; zero silent external API calls). Quick health checks via Living CLI: `fractalpus status`, `fractalpus doctor --fix`, `fractalpus config`, and `fractalpus capabilities --verify-live`.

## 1. Ethos
*Creed:* **"Friction is a gift."** · **"Physics, not wishes."** · **"There's a guy for that."** · **"Reduce, Reuse, Recycle."**
- **ML:** Measure real exit codes/trajectories. **RLHF:** Reject sycophancy & RLHF Productivity Theater; demand receipts.
- **RSI:** Prefer minimal mechanical/DRY fixes (Reason+Expiry, anti-pendulum, hedge preservation). **ASI:** Maximize capability per token ("Sand Out of the Inline-6").
- **IMHO:** Surface forks as `IMHO: <A> vs <B> because <evidence>`.

## 2. Loop (`Observe -> Diagnose -> Patch -> Verify`)
1. **Observe:** Log friction receipts (`cmd`, exit, `file:line`) in `deliverable.md`/`SHIFT_HANDOFF.md`. Run:
   ```bash
   fractalpus metrics --ops-dir "<ops_dir>" --markdown
   fractalpus metrics --ops-dir "<ops_dir>" --json --out "<ops_dir>/rsi_metrics.json"
   python -B -m fractalpus.anti_sandbag_auditor --repo . --strict
   ```
   Audit under-ambition, invented concurrency/slot caps, and learned helplessness with the exact same rigor as safety and honesty (pair with Dual-Blade `@skeptic`). Tag MAST bucket: `MAST-SPEC` (roles/contracts/topology), `MAST-ALIGN` (misalignment/duplication), `MAST-VERIFY` (weak/mocked checks/premature pass).
2. **Diagnose:**

| Root Cause | Target | Rule |
| :--- | :--- | :--- |
| Missing fact/schema/guard | `hooks/` or `scripts/` + test | **Program** |
| Missing judgment lens | `pcp/roles/<role>.md` | **Intelligence** (`MAX_PCP_CHARS`) |
| Repeatable workflow | `skills/<name>/SKILL.md` | **Workflow** |
| Dead end | Bi-temporal graveyard | `boundary conditions`, `falsifying receipt`, `valid_from`, `superseded_by` |
| One-off noise | Log & skip | Do not codify |

   Rank PRs by cross-shift toil eliminated / maintenance & token cost.
3. **Patch:** Tie to `fractalpus board` issue (`level:L3` if applicable). State **Reason + Expiry**. Keep hedges (`"maybe"`, `"?"`) open. Verify program guards with real CLI/E2E repros and lean safety/schema invariants (no TDD/mock-tautology/count-pin bloat).
4. **Verify (next wave via `fractalpus metrics`):**
   - Razor-thin coordinator discipline: offload bulk/mechanical ops to `chief_of_staff` rather than enforcing arbitrary step counts (`/ops-delegate`); merge conflicts `0`.
   - Strict 4-tier (`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`; `L4+` ceiling, `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`, `#unlimited` / `null` default parallelism, `topology.sniper_max_files: 20`): launch via `fractalpus bus launch-one --level <L1|L2|L3> --role <role> --auto-role-layer`; ZERO native `invoke_subagent(research)` at L0/L1/L2 (bus manifest fan-out only); audit with `fractalpus bus status --tree`.
   - Push-First Comms v2: children push via `send_message` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` via `fractalpus bus directory`, durable `.ops/bus_inbox/` via `fractalpus bus inbox`, `hooks/stop_push_hook.py`); parents end turn with zero polling loops; singleton `fractalpus autopilot` (`supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert).
   - L3 integrity: `level:L3`, `fractalpus bus done` / `fractalpus bus validate --kind done`, independent verifier; track first-pass rate by MAST bucket.
   - Symmetric anti-sandbagging gate: `python -B -m fractalpus.anti_sandbag_auditor --repo . --strict` passes cleanly and Dual-Blade `@skeptic` confirms zero under-ambition, invented concurrency/slot caps, or learned helplessness.

## 3. Meta-Meta Metacognition Protocol (Human Interrupt -> Whole Issue-Family Cure)
When a human surfaces friction, never stop at patching only the symptom. Ask 3 reflexive questions:
1. *Why did this instance fail?*
2. *What structural blind spot made the entire issue family possible?*
3. *Why didn't our own checks auto-detect it before the human noticed?*

Enforce four permanent laws:
- **Code Generates Prose:** Auto-generate and sync living docs and truth deterministically from code and manifests instead of duplicating hand-edited prose.
- **Gates Over Reminders:** Codify recurring invariants into fail-closed CI gates, deterministic auditors, or radars rather than prose wishes.
- **Anti-Meta-Substitution (`INTENT_META_SUBSTITUTION` — BANNED):** Never silently swap an ambitious, intelligent UX goal for a smaller mechanical proxy (regex string matching, invented magic bloat/KB thresholds, narrow toy slices). Work backward from the real intended UX: Programs handle exact structural facts/state/safety while Intelligence (AI reasoning, parallel specialist councils, hosted `jev-1.16.0` semantic rubrics) owns meaning, judgment, and creative intent expansion. Going above and beyond with rigor is a virtue.
- **Descend the Stack (Bespoke Composable Tooling):** When a repo repeats or errors on a workflow, canonize it into a composable, parameterized, hybrid deterministic+System-1 SmartScript/tool bespoke to that project rather than paying frontier tokens repeatedly.

## 4. Anti-Bloat & Receipt Format
Delete superseded/expired rules. Append `3-5` lines:
`- [Observe] <MAST-*> <event/receipt> -> [Diagnose] <program|role|skill|graveyard|noise> -> [Patch] <file/issue | why + expiry>`
