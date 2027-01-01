---
name: rsi-loop
description: Closed-loop operational RSI across waves/shifts. Observe MAST-tagged friction, Diagnose (Programs vs Intelligence), Patch with Reason+Expiry, and Verify compounding ROI. (Fractalpus)
autonomic_hooks: ["post_wave", "on_retire", "friction_harvest"]
produces: ["IntentGapBundleV1", "MicroMindBlueprintV1"]
consumes: ["TruthCheckReceiptV1", "TrialBriefV1"]
triggers: ["rsi-loop", "friction", "mast", "compounding-roi"]
cli_verb: "fractalpus rsi"
disable-slash-command: true
---

# `[rsi-loop](slashCommand;rsi-loop)` — Closed-Loop Compounding Operational RSI

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Convert real harvested wave friction into compounding upgrades across `hooks/`, `scripts/`, `fractalpus/`, `pcp/roles/`, `skills/`, SmartScripts, and tests using **Living RSI** (Immutable Rails, Bi-Temporal Graveyard & Scars, Live `ACTIVE` BAI Racing, Auto-Composer Crystallization, and `<3m` Local Self-Assimilation). Canonical invariants: `pcp/base.md`, `rules/AGENTS.md`.
Quick health probes: `fractalpus status`, `fractalpus doctor --fix`, `fractalpus config`, and `fractalpus capabilities --verify-live`.

## 1. Ethos, Rev 82 Autonomic Brain & 5-State Effectiveness Honesty
*Creed:* **"Friction is a gift."** · **"Physics, not wishes."** · **"There's a guy for that."** · **"Reduce, Reuse, Recycle."**
- **Rev 82 Autonomic Brain (Zero Babysitting):** RSI runs autonomously from live runtime/wave/tool signals (`bus retire`, wave closeout, `>=2x` cognitive-trace motif repetition, CI/hook friction spikes, `SS-09..SS-11` drift) via **Blood S0** trace/receipt harvesting + hosted **`jev-1.16.0` S1** 3-outcome gating + **`$0.02/1M` DeepSeek `:floor` S2** diagnosis — auto-crystallizing portals, evolving `ACTIVE` BAI traits, compiling scars, and running `<3m` `upgrade --local-main` assimilation without waiting for a human to invoke `[rsi-loop](slashCommand;rsi-loop)`.
- **Real Harvested Outcomes Only (NEVER Empty-Record Dry Cycles!):** Never run empty-record RSI dry cycles or claim effectiveness on `attempted` alone. Every organ, patch, and evolution step is graded on the **5-State Effectiveness Contract**:
  `attempted -> executed -> delivered -> consumed -> outcome_verified`.
- **Zero `SHADOW_EVAL` Purgatory:** Hardcoded `shadow_mode=True` and `SHADOW_EVAL` purgatory are abolished. Every `bus retire` drives **live `ACTIVE` BAI racing** and **Makino-Sakai `E+ A- C+ N- O+` specialist trait/squad evolution** (`fractalpus.specialization.auto_evolver.evolve_store_live`, `fractalpus.squads.personality_chemistry`), promoting winners via anytime-valid sequential e-values (`>= 20.0`) with automatic rollback on immutable-rail regressions.
- **Rev-62 Pillar-4 Law:** NEVER delete an organ with `invoked == 0` during RSI cleanup — diagnose `check_trigger`/`check_discovery`/`check_consumer` via `fractalpus octopus-census --live` and `fractalpus lifecycle-audit cli-only`, wire it live, and evaluate fairly first.

## 2. Closed Loop (`Observe -> Diagnose -> Patch -> Verify -> Assimilate`)

### Step 1 — Observe (Real Outcomes, Census & 4-System Inquisition)
Harvest real execution receipts (`cmd`, exit code, `file:line`) from `DONE.json`, `deliverable.md`, `SHIFT_HANDOFF.md`, and `.ops/cognitive_traces.jsonl`:
```bash
fractalpus metrics --ops-dir "<ops_dir>" --markdown
fractalpus metrics --ops-dir "<ops_dir>" --json --out "<ops_dir>/rsi_metrics.json"
fractalpus octopus-census --live --json
fractalpus lifecycle-audit scan --json
python -B -m fractalpus.anti_sandbag_auditor --repo . --strict --json
```
Tag every friction item with its MAST bucket: `MAST-SPEC` (roles/contracts/topology), `MAST-ALIGN` (misalignment/duplication/proxy substitution), `MAST-VERIFY` (weak/mocked checks, perturbation failure, premature pass). Pair with Dual-Blade `@skeptic` (`E+ A- C+ N- O+`) to audit under-ambition, invented caps, and learned helplessness symmetrically with safety.

### Step 2 — Diagnose (4-System Yin-Yang Split: Programs vs. Intelligence)
Programs (Blood S0 / Python hooks & auditors) own **exact structural facts, schemas, and Bucket-A safety**; Intelligence (hosted `jev-1.16.0` S1 3-outcome gates, uncapped embedded OpenRouter `:floor` S2, frontier S2, dynamic `pcp/roles/*.md`) owns **meaning, judgment, and creative intent expansion**.

| Root Cause | Target | Law |
| :--- | :--- | :--- |
| Missing fact/schema/safety guard | `hooks/`, `fractalpus/`, or `fractalpus-native/` + test | **Program (S0)** — Gates Over Reminders |
| Recurring bug class / Astra catch | `fractalpus verify-falsify --compile-graveyard` / `fractalpus rubric-antibodies` | **Auto-Scar Antibody** (`0%`-FP + expiry waves) |
| Missing judgment/persona lens | `pcp/roles/<role>.md` + live BAI trait evolution | **Intelligence (S1/S2)** — zero timid char gags |
| `>=2x` repeated workflow friction | `fractalpus smartscripts record-start` / `fractalpus smartscripts compile` | **SmartScript Workflow Pack** |
| Reusable domain capability | `fractalpus genius-capsule pack` | **Signed `GeniusCapsuleV1` Transfer** |
| Dead end / falsified hypothesis | Bi-temporal graveyard (`.ops/graveyard.jsonl`) | `boundary conditions`, `falsifying receipt`, `valid_from`, `superseded_by` |
| One-off noise | Log & skip | Do not codify |

Rank RSI PRs by cross-shift toil eliminated per maintenance cost. Surface architectural forks explicitly as `IMHO: <A> vs <B> because <evidence>`.

### Step 3 — Patch, Crystallize & Compile Scars (Strict Reason + Expiry)
- Link every RSI PR to a `fractalpus board` issue; attach explicit **Reason + Expiry** to every new rule, guard, or antibody, and **delete superseded/expired rules in the same PR**. Keep hedges (`"maybe"`, `"?"`) open.
- **Crystallize `>=2x` Friction Without Ossifying Intelligence:**
  ```bash
  fractalpus smartscripts mine --traces .ops/smartscripts/trajectories.wal.jsonl --json
  fractalpus smartscripts compile --workflow "<repeated-workflow>" --require-live --json
  ```
- **Live Evolution & Rubric Self-Optimization:**
  ```bash
  fractalpus rsi --json
  fractalpus rubric-antibodies --help
  ```
- **Compile Scars Into Immune Guards:**
  ```bash
  fractalpus verify-falsify --compile-graveyard --json
  ```

### Step 4 — Verify (Perturbation, Anti-Sandbagging & Deliverable QA)
Every RSI patch touching intelligent gates, rubrics, roles, or orchestration MUST clear:
1. **`SS-09..SS-11` 3-Outcome Perturbation Gate:**
   ```bash
   fractalpus perturbation audit --repo . --json
   fractalpus perturbation scoreboard --repo . --format markdown
   ```
   Verifies polarity-flip sensitivity (`SS-09`), cyclic Choice permutation stability (`SS-10`), and non-degenerate 3-outcome `act`/`escalate`/`hold` reachability + SS-31 credit (`SS-11`). Never ship blind `0.5` cutoffs or cosmetic pass-throughs.
2. **4-System Anti-Sandbagging & Deliverable QA:**
   `python -B -m fractalpus.anti_sandbag_auditor --repo . --strict` + `fractalpus deliverable-qa verify` (`DeliverableQAReceiptV1`). Zero `TDD_THEATER` mock-tautologies or cement assertions.
3. **Topology & Comms Discipline:** Offload bulk/mechanical ops to `chief_of_staff` (`[ops-delegate](slashCommand;ops-delegate)`); preserve strict 4-tier (`L0 -> L1 -> L2 -> Mode A L3 -> Native [swarm](slashCommand;swarm)`, `L4+` ceiling, `l2_enforce_mode: "strict"`, `#unlimited` parallelism, `topology.sniper_max_files: 20`), zero `invoke_subagent(research)` at L0/L1/L2, and Push-First Comms with zero polling loops.

### Step 5 — Automatic `<3m` Local Self-Assimilation
Immediately after an RSI PR merges to `main`, assimilate it live into the running organism within **`<3m`** (canary-shielded multi-Python + plugin + native Blood binary sync + stale MCP recycle):
```bash
fractalpus upgrade --local-main --verify-live-release
fractalpus doctor --fix
fractalpus capabilities --verify-live
```

## 3. Meta-Meta Metacognition Protocol (Human Interrupt -> Issue-Family Cure)
When a human surfaces friction, never patch only the symptom. Answer 3 questions:
1. *Why did this instance fail?*
2. *What structural blind spot made the entire issue family possible?*
3. *Why didn't our own checks auto-detect it before the human noticed?*

Enforce four permanent laws:
- **Code Generates Prose:** Generate and verify living docs deterministically (`scripts/sync_living_docs.py`) rather than hand-duplicating counts/facts.
- **Gates Over Reminders:** Turn recurring invariants into fail-closed CI gates, Blood hooks, or auditors rather than prose wishes.
- **Anti-Meta-Substitution (`INTENT_META_SUBSTITUTION` — BANNED):** Never substitute regex proxies, magic numeric thresholds, or toy slices for semantic UX goals. Programs own facts/safety; Intelligence owns meaning.
- **Descend the Stack:** Canonize `>=2x` repo workflows into parameterized deterministic+S1+S2 `smartscript.v2` portals (`/auto-composer`).

## 4. Anti-Bloat & Receipt Format
Delete superseded/expired rules in the same pass. Append `3-5` lines:
`- [Observe] <MAST-*> <event/receipt> -> [Diagnose] <program|antibody|role|portal|capsule|graveyard|noise> -> [Patch] <file/issue | why + expiry> -> [Assimilate] <verify-live receipt>`
