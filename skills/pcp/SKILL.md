---
name: pcp
description: Human-facing /pcp Post-Compaction Prompt armer & drawer (inline text. @prompt:<Name> anchors, bare /pcp manage drawer with compactions_survived) plus the DRY Role + LevelN PCP engine (pcp/levels/*.md x pcp/roles/*.md) auto-injected on CHECKPOINT compactions. (Fractalpus)
disable-slash-command: true
---

# `pcp` — Post-Compaction Prompt Armer & Drawer

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [prompts](slashCommand;prompts) instead. Kept for hook and agent references.

Arm persistent human instructions that survive `compact` and shift rollovers automatically, **with zero manual hook-juggling**. Right after compaction or shift rollover, `hooks/pcp_recovery_hook.py` deterministically re-injects your armed anchor alongside the compiled DRY PCP matrix.

> **Encoding:** Store all anchor notes, prompt files, and skill docs as **BOM-less UTF-8 with `\n` (LF) line endings** (no `\r\n`, no UTF-8 BOM).

## 1. Human-Facing `[pcp](slashCommand;pcp)` Workflows

### A. Arm an Inline Post-Compaction Anchor: `[pcp](slashCommand;pcp) <inline text>`
Immediately arms a persistent human post-compaction anchor for the active conversation (or repo default when switched in the drawer):
```text
[pcp](slashCommand;pcp) Keep all changes strictly scoped to the parser fix and verify with pytest before replying.
```
- Survives [compact](slashCommand;compact) and shift rollover automatically via `hooks/pcp_recovery_hook.py`.
- Zero manual hook editing, zero copy-pasting after compaction.

### B. Arm a Prompt Vault Anchor: `[pcp](slashCommand;pcp) @prompt:<Name> [optional mission anchor]`
References a reusable Prompt Vault entry created with [pp](slashCommand;pp) (or built-in presets like `AmbitionMaxx`, `AntiMonkeyPaw`, `StrictVerifier`), optionally paired with a short mission anchor:
```text
[pcp](slashCommand;pcp) @prompt:AmbitionMaxx Keep pushing until verified live
```
- Resolves `@prompt:<Name>` from the Prompt Vault and keeps the mission anchor pinned right behind it across compactions.

### C. Open the Inspect & Manage Drawer: Bare `[pcp](slashCommand;pcp)`
Invoking [pcp](slashCommand;pcp) with no arguments opens an emergent **Inspect & Manage** drawer via native `ask_question`, displaying:
- The currently armed anchor (inline text or `@prompt:<Name>` + optional mission anchor)
- Active scope (`conversation` vs. `repo-default`)
- Status (`active` / `paused`)
- Live **`compactions_survived`** count

From the drawer you can choose:
1. **`Edit`** — Update the inline anchor text or mission anchor.
2. **`Swap @prompt:`** — Point the anchor at a different Prompt Vault entry (e.g., `@prompt:StrictVerifier`).
3. **`Pause/Resume`** — Temporarily suspend or re-enable auto-injection without deleting the anchor.
4. **`Clear`** — Remove the armed anchor.
5. **`Switch Scope: conversation vs repo-default`** — Toggle between conversation-scoped persistence and the repository-wide default anchor.

### D. Zero Manual Hook-Juggling
Once armed via [pcp](slashCommand;pcp), you do **not** need to touch hooks or re-paste prompts after context compaction: `hooks/pcp_recovery_hook.py` deterministically auto-injects the active anchor immediately after [compact](slashCommand;compact) or shift rollover.

### E. Antigravity-Native Prompt Craft & Prompt Vault Save Idioms
When authoring anchors or reusable `@prompt:<Name>` entries to arm with [pcp](slashCommand;pcp):
- **Auto-Invoke Slash Links (Mandatory):** Use `[<cmd>](slashCommand;<cmd>)` everywhere an anchor or saved prompt intends to invoke a slash command (never prefix the target with a leading slash). **Never** write dead backticked `` `/<cmd>` `` or bare `/<cmd>` inside saved prompts or anchors.
- **Modular Composition:** Compose anchors with `@prompt:<Name>` references instead of duplicating boilerplate.
- **Dense, Sharp, Executable:** Ban bloated corporate stage-by-stage filler; require crisp triggers, Box A+Z ambition, and objective live-verification bars (exact command receipts and exit codes).
- **Clean CLI Save Idioms (Zero Inline `python -c` Hacks):**
  ```bash
  fractalpus prompt save "<Name>" --file "<temp.md>" [--raw]
  fractalpus prompt save "<Name>" --stdin [--raw]
  fractalpus prompt save "<Name>" --file - [--raw]
  fractalpus prompt save "<Name>" --text "<text>" [--raw]
  fractalpus prompt save "<Name>" "<text>" [--raw]
  ```
  Use `--raw` only when opting out of automatic slash-command link normalization.

---

## 2. Developer / Internal: Dynamic DRY PCP Engine (`pcp/levels/*.md` × `pcp/roles/*.md`)

Compiled by `<PLUGIN_ROOT>/scripts/pcp_engine.py` with `fractalpus.config.json` placeholders: `{{MODEL_L0}}`, `{{MODEL_L1}}`, `{{MODEL_L2}}`, `{{MODEL_L3}}`, `{{MODEL_L3_SUBAGENT}}`, `{{MODEL_WORKER}}`, `{{MODEL_SUBAGENT}}`, `{{MODEL_PEER_SNIPER}}`, `{{MAX_PARALLEL_L3_PER_L2}}`, `{{MAX_SUBAGENTS_PER_L3}}`, `{{BANNED_MODELS}}`.

### 2.1 Model Placeholders & Dynamic Role Discovery (Zero Hardcoded Allowlists)
- **Model & Topology SSOT:** Model defaults, gear ranges/ceilings, parallelism caps (`#unlimited` / `null` default), and `banned_models` are resolved from `fractalpus.config.json` / `.ops/fractalpus.json` (`models.*`, `gears.*`, `topology.*`, `banned_models`).
- **Dynamic Composition Stack (`pcp/levels/*.md` × `pcp/roles/*.md`):**
  1. **Base (`pcp/base.md`):** Canonical 4-System Yin-Yang (Blood S0 + hosted `jev-1.16.0` S1 — never local/`$0` + OpenRouter `:floor` S2 + Agentic S2), Honesty Ladder, Bucket-A rails, Push-First Comms v2, and `DecisionEffectV1` rules.
  2. **Levels (`pcp/levels/{l0,l1,l2,l3,worker}.md`):**
     - `l0`: Executive (`{{MODEL_L0}}`); 3-substrate orchestration (`bus launch --manifest`, `astra-pool`, `SquadProcess`/`HyperSquadRunner`).
     - `l1`: Domain coordinator; AST-disjoint L2 fan-out; `shift_budgets.*` rotation.
     - `l2`: Execution lead; Mode A L3 vs. `<=20`-file 1-hop `launch-sniper`; `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0` (zero direct product edits, native [swarm](slashCommand;swarm), or `invoke_subagent(research)` at L0/L1/L2).
     - `l3`: Deepest tier (**hard `L4+` ceiling**); ONLY tier spawning native [swarm](slashCommand;swarm) workers & leaf subagents (`l3_subagents_count >= 1`).
     - `worker`: Disjoint [swarm](slashCommand;swarm) leaf author/verifier spawned only by L3.
  3. **Roles (`pcp/roles/*.md` + `.ops/pcp/{levels,roles}/*.md`, discovered dynamically — ZERO hardcoded role allowlists or fixed matrix counts):** Automatically discovers every core role (`architect`, `blood_worker`, `builder`, `chief_of_staff`, `coordinator`, `integrator`, `mutation_verifier`, `researcher`, `skeptic`, `verifier`) AND specialist role (`showrunner`, `taste_critic`, `bounty_hunter`, `ghost_hands_operator`, `formal_prover`, `oss_diplomat`) plus repo-local overlays.
  4. **Project (`<repo>/.ops/pcp/project.md`)** + **Card (`pcp_card.json`):** Minted by `fractalpus bus launch`/`launch-one` in `<ops_runtime_dir>/shifts/<cid>.json` (override: `<artifactDirectoryPath>/scratch/pcp_card.json`).

### 2.2 Makino-Sakai `E+ A- C+ N- O+` Positional Overlays & Live `ACTIVE` BAI Racing
- **Positional Dyadic Chemistry (`fractalpus/squads/personality_chemistry.py`):**
  - **`a_2` Antagonistic Seats (`synthesis`, `review`, `ideation`, `audit`, `showrunner`):** Apply Makino-Sakai `E+ A- C+ N- O+` (`MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE`) for high-rigor falsification and anti-sycophancy critique.
  - **`a_1` Convergent Contract Seats (`convergent_leaf_edit`, `contract_implementation`):** Enforce `C+` frozen-interface obedience via `enforce_contract_safety_regime` (never inject `A-` antagonism onto convergent leaf edits).
- **Live `ACTIVE` Adaptive BAI Racing (Zero `SHADOW_EVAL`, Zero 400-Char Guillotines):**
  - Specialist selection (`fractalpus specialization select|scorecard`) and persona evolution (`.ops/specialization/personas.jsonl`, `AdaptiveBAIRacingEliminator`) run **live with `state="ACTIVE"`** — **NEVER** park overlays in dead `SHADOW_EVAL` mode.
  - Firewall-validated specialist overlays are **NOT** truncated by legacy 400-character guillotines (full boundary-firewall validation via `_check_overlay_boundary_firewall` preserves rich persona/contract deltas; `RoleOutcomeEventV1` updates posteriors automatically on `bus retire` and `bus close-wave`).

### 2.3 Bi-Temporal Cone Memory, C5 Arrival Tablets & `ShiftCapsuleV1` Hydration
PCP assembly hydrates live epistemic state alongside the static role/level layers:
- **Bi-Temporal Cone Memory & Scars:** `fractalpus memory query` + AST-scoped `.ops/graveyard.jsonl` scars (bounded by `graveyard.inject_max_scars` / `inject_max_chars`) + `fractalpus architect cones`.
- **C5 Arrival Tablets & Federated Packs:** Verified `Arrival Tablets` (`fractalpus epistemic`, `fractalpus genius-capsule inspect|verify`) and signed federated tablets hydrated fail-closed on hygiene/signatures.
- **`ShiftCapsuleV1` (5-Gate SHA-256 Freshness Proof):** Compact handoff capsule (`fractalpus/shift_capsule.py`) guaranteeing fresh git/file digests across `shift_budgets.*` shift rotations.
- **Autonomic Brain (Zero Babysitting) & Cross-Organism Composition:** PCP layers instruct every tier (`L0..L3`) to autonomously engage Fractalpus's live organs on task triggers without waiting for human slash-command prompts — [recover-intent](slashCommand;recover-intent), SmartScripts (`fractalpus smartscripts run`, `fractalpus compose`), Jev S1 tuning + `SS-09..SS-11` (`fractalpus perturbation audit`), `reopen_radar`, blind-witness `DeliverableQAGate`, Ghost Hands (`fractalpus hands`), `<180s` `fractalpus upgrade --local-main --json`, and Push-First Comms v2 (`bus send|directory|inbox|done|rebind|retire|close-wave`; singleton `fractalpus autopilot` / `supervisor-daemon`; zero polling).

### 2.4 Pre-Compaction Hook (`shift_budgets.*`) & CLI (`scripts/pcp_engine.py`)
- **`hooks/pcp_recovery_hook.py` & `hooks/shift_staleness_guard.py`:** `PreInvocation` O(1) offset check -> `{}` normally; injects compiled DRY PCP and any armed human [pcp](slashCommand;pcp) anchor on `CHECKPOINT #1`; emits `[SHIFT_ROTATION_TRIGGER]` based on the `shift_budgets.*` SSOT thresholds in `fractalpus.config.json` / `.ops/fractalpus.json`.
- **Verified CLI Commands:**
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" inspect --cwd "<repo>" --conversation-id "<CID>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" pin "<note>" --cwd "<repo>" --conversation-id "<CID>" --artifact-dir "<DIR>" # --remove N|--clear
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" init --level L3 --role builder --slot "<s>" --conversation-id "<CID>" --artifact-dir "<DIR>" --cwd "<repo>" --pin "<note>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" render --format codex --level worker --role skeptic --cwd "<repo>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" audit-sandbag --cwd "<repo>"
```
