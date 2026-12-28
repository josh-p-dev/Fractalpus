---
name: pcp
description: Inspect, pin, or render the DRY Role + LevelN Post-Compaction Prompt (PCP) matrix (discovered dynamically from pcp/levels/*.md x pcp/roles/*.md) auto-injected on CHECKPOINT compactions.
---

# `/pcp` — Dynamic DRY PCP Engine (`pcp/levels/*.md` × `pcp/roles/*.md`)

Compiled by `<PLUGIN_ROOT>/scripts/pcp_engine.py` with `fractalpus.config.json` placeholders: `{{MODEL_L0}}`, `{{MODEL_L1}}`, `{{MODEL_L2}}`, `{{MODEL_L3}}`, `{{MODEL_L3_SUBAGENT}}`, `{{MODEL_WORKER}}`, `{{MODEL_SUBAGENT}}`, `{{MODEL_PEER_SNIPER}}`, `{{MAX_PARALLEL_L3_PER_L2}}`, `{{MAX_SUBAGENTS_PER_L3}}`, `{{BANNED_MODELS}}`.

## 1. Rev-80 Helium-First Placeholders & Dynamic Role Discovery (Zero Hardcoded Allowlists)
- **Rev-80 Helium-First Lean Gearing (Zero-Carbon shipped defaults):** `{{MODEL_L0}}` resolves to `gemini-4-neon-xhigh` (zero Carbon recommendations); `L1` runs `gemini-helium-medium..gemini-4-neon-high` (default `gemini-helium-high`, highest `gemini-4-neon-high`); `L2` runs `gemini-helium-low..gemini-4-neon-low` (default `gemini-helium-medium`, ceiling `gemini-4-neon-medium`); `L3` runs `gemini-helium-low..gemini-helium-medium` (default `gemini-helium-medium`, ceiling `gemini-4-neon-low`); `L4`/workers/subagents default `gemini-helium-low`. Parallelism defaults to `#unlimited` (`null`) — zero invented slot caps.
- **Dynamic Composition Stack (`pcp/levels/*.md` × `pcp/roles/*.md`):**
  1. **Base (`pcp/base.md`):** Canonical 4-System Yin-Yang (Blood S0 + hosted `jev-1.16.0` S1 — never local/`$0` + OpenRouter `:floor` S2 + Agentic S2), Honesty Ladder, Bucket-A rails, Push-First Comms v2, and `DecisionEffectV1` rules.
  2. **Levels (`pcp/levels/{l0,l1,l2,l3,worker}.md`):**
     - `l0`: Executive (`gemini-4-neon-xhigh`); 3-substrate orchestration (`bus launch --manifest`, `astra-pool`, `SquadProcess`/`HyperSquadRunner`).
     - `l1`: Domain coordinator; AST-disjoint L2 fan-out; `<400K` rotation.
     - `l2`: Execution lead; Mode A L3 vs. `<=20`-file 1-hop `launch-sniper`; `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0` (zero direct product edits, native `/swarm`, or `invoke_subagent(research)` at L0/L1/L2).
     - `l3`: Deepest tier (**hard `L4+` ceiling**); ONLY tier spawning native `/swarm` workers & leaf subagents (`l3_subagents_count >= 1`).
     - `worker`: Disjoint `/swarm` leaf author/verifier spawned only by L3.
  3. **Roles (`pcp/roles/*.md` + `.ops/pcp/{levels,roles}/*.md`, discovered dynamically — ZERO hardcoded role allowlists or fixed matrix counts):** Automatically discovers every core role (`architect`, `blood_worker`, `builder`, `chief_of_staff`, `coordinator`, `integrator`, `mutation_verifier`, `researcher`, `skeptic`, `verifier`) AND specialist role (`showrunner`, `taste_critic`, `bounty_hunter`, `ghost_hands_operator`, `formal_prover`, `oss_diplomat`) plus repo-local overlays.
  4. **Project (`<repo>/.ops/pcp/project.md`)** + **Card (`pcp_card.json`):** Minted by `fractalpus bus launch`/`launch-one` in `<ops_runtime_dir>/shifts/<cid>.json` (override: `<artifactDirectoryPath>/scratch/pcp_card.json`).

## 2. Makino-Sakai `E+ A- C+ N- O+` Positional Overlays & Live `ACTIVE` BAI Racing
- **Positional Dyadic Chemistry (`fractalpus/squads/personality_chemistry.py`):**
  - **`a_2` Antagonistic Seats (`synthesis`, `review`, `ideation`, `audit`, `showrunner`):** Apply Makino-Sakai `E+ A- C+ N- O+` (`MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE`) for high-rigor falsification and anti-sycophancy critique.
  - **`a_1` Convergent Contract Seats (`convergent_leaf_edit`, `contract_implementation`):** Enforce `C+` frozen-interface obedience via `enforce_contract_safety_regime` (never inject `A-` antagonism onto convergent leaf edits).
- **Live `ACTIVE` Adaptive BAI Racing (Zero `SHADOW_EVAL`, Zero 400-Char Guillotines):**
  - Specialist selection (`fractalpus specialization select|scorecard`) and persona evolution (`.ops/specialization/personas.jsonl`, `AdaptiveBAIRacingEliminator`) run **live with `state="ACTIVE"`** — **NEVER** park overlays in dead `SHADOW_EVAL` mode.
  - Firewall-validated specialist overlays are **NOT** truncated by legacy 400-character guillotines (full boundary-firewall validation via `_check_overlay_boundary_firewall` preserves rich persona/contract deltas; `RoleOutcomeEventV1` updates posteriors automatically on `bus retire` and `bus close-wave`).

## 3. Bi-Temporal Cone Memory, C5 Arrival Tablets & `ShiftCapsuleV1` Hydration
PCP assembly hydrates live epistemic state alongside the static role/level layers:
- **Bi-Temporal Cone Memory & Scars:** `fractalpus memory query` + AST-scoped `.ops/graveyard.jsonl` scars (bounded by `graveyard.inject_max_scars` / `inject_max_chars`) + `fractalpus architect cones`.
- **C5 Arrival Tablets & Federated Packs:** Verified `Arrival Tablets` (`fractalpus epistemic`, `fractalpus genius-capsule inspect|verify`) and signed federated tablets hydrated fail-closed on hygiene/signatures.
- **`ShiftCapsuleV1` (5-Gate SHA-256 Freshness Proof):** Compact handoff capsule (`fractalpus/shift_capsule.py`) guaranteeing fresh git/file digests across `<400K` shift rotations.
- **Rev-82 Autonomic Brain (Zero Babysitting) & Cross-Organism Composition:** PCP layers instruct every tier (`L0..L3`) to autonomously engage Fractalpus's live organs on task triggers without waiting for human slash-command prompts — `/recover-intent`, SmartScripts (`fractalpus smartscripts run`, `fractalpus compose`), Jev S1 tuning + `SS-09..SS-11` (`fractalpus perturbation audit`), `reopen_radar`, blind-witness `DeliverableQAGate`, Ghost Hands (`fractalpus cul`), `<180s` `fractalpus upgrade --local-main --json`, and Push-First Comms v2 (`bus send|directory|inbox|done|rebind|retire|close-wave`; singleton `fractalpus autopilot` / `supervisor-daemon`; zero polling).

## 4. Pre-Compaction Hook (`<400K`) & CLI (`scripts/pcp_engine.py`)
- **`hooks/pcp_recovery_hook.py` & `hooks/shift_staleness_guard.py`:** `PreInvocation` O(1) offset check -> `{}` normally; injects compiled DRY PCP on `CHECKPOINT #1`; emits `[SHIFT_ROTATION_TRIGGER]` strictly below Antigravity's `~500K` compaction cliff (`0.32` yellow / `0.40` red context, `2.5/4.0 MB` transcript, `pcp_rotation_compactions=1`).
- **Verified CLI Commands:**
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" inspect --cwd "<repo>" --conversation-id "<CID>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" pin "<note>" --cwd "<repo>" --conversation-id "<CID>" --artifact-dir "<DIR>" # --remove N|--clear
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" init --level L3 --role builder --slot "<s>" --conversation-id "<CID>" --artifact-dir "<DIR>" --cwd "<repo>" --pin "<note>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" render --format codex --level worker --role skeptic --cwd "<repo>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" audit-sandbag --cwd "<repo>"
```
