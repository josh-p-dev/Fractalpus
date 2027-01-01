---
name: brainstorm
description: Divergent Box A+Z brainstorming swarm grounded in an emergent repo interview. 5 parallel scout lenses, adversarial falsification, and 1-tap handoffs to planning and execution. (Fractalpus)
disable-slash-command: true
---

# Brainstorm — Divergent Box A+Z Synthesis Swarm

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [plan](slashCommand;plan) instead. Kept for hook and agent references.

## Purpose
Run a repo-grounded, unconstrained divergent ideation swarm that surfaces high-leverage **Box A+Z** breakthroughs (combining seemingly opposing strengths without compromise) across any software, engineering, or creative repository. Every breakthrough is stress-tested against falsification criteria and paired with concrete trade-offs and 1-tap handoffs.

## Core Invariants
- **Repo-Grounded Emergent Interview (Zero Static Menus):** Always inspect the live repository first and synthesize tailored questions dynamically via `fractalpus/skill_prefs/emergent_interview.py` (`inspect_project_context`, `generate_emergent_interview`, `render_ask_question_payload`, `build_parameterized_execution_spec`) paired with native `ask_question`. Never fall back to canned static menus.
- **Unbounded Disjoint Parallelism (Zero Invented Caps):** Fan out all 5 divergent scout lenses concurrently (and sub-scouts if the problem spans multiple subsystems) bounded only by live OS headroom and read-only disjoint focus. Never invent arbitrary static cutoffs.
- **Universal & Domain-Agnostic:** Works identically on compilers, web apps, data pipelines, CLIs, hardware/firmware, docs, or creative studios.
- **Plain English by Default:** Present breakthroughs, trade-offs, and falsification criteria in crisp, friendly, plain human English. Never leak internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) in user replies unless the user explicitly asks for verbose or debug details.
- **Evidence & Falsification:** Every proposed breakthrough must cite grounded repo context, concrete trade-offs, and explicit falsification criteria that would disprove it.

## Execution Protocol

### Phase 1: Context Inspection & Emergent Interview
1. Inspect live project context using `inspect_project_context` from `fractalpus/skill_prefs/emergent_interview.py` (reading recent commits, directory topology, architecture docs, and `.ops/` scars if present).
2. Generate a concise, repo-grounded adaptive interview with `generate_emergent_interview` and render it via `render_ask_question_payload` into native `ask_question` to clarify:
   - The core problem, opportunity, or user pain to unlock.
   - Non-negotiable constraints vs. sacred cows the user is willing to question.
   - Desired ambition horizon (incremental win, architectural leap, or paradigm shift).
3. Freeze the user's answers into a parameterized execution spec via `build_parameterized_execution_spec`.

### Phase 2: Parallel 5-Lens Divergent Scouts
Launch 5 parallel read-only scouts simultaneously, each given the parameterized execution spec and a distinct analytical lens:

1. **First-Principles Scout:** Decompose the problem to root invariants, strip away accidental complexity and inherited assumptions, and propose minimal, cleaner foundations.
2. **Box A+Z Synthesis Scout:** Identify the dominant false dichotomy ("we must trade X for Y") and engineer a synthesis that captures both Box A and Box Z strengths simultaneously without compromise.
3. **10x UX Backwards Scout:** Start from the ideal, effortless end-user or developer delight (1-tap, zero-friction, instant feedback) and work backward to the architecture required to deliver it.
4. **Hostile Skeptic Scout:** Run adversarial falsification on naive solutions—surface hidden failure modes, race conditions, migration traps, edge cases, and incentives that would break the design in production.
5. **Cost/Speed Collapse Scout:** Hunt for order-of-magnitude collapses in latency, token/compute cost, build/test time, or operational overhead via caching, batching, algorithmic shifts, or structural simplification.

### Phase 3: Box A+Z Synthesis & Ranking
1. Merge all 5 scout reports into a ranked portfolio of **Box A+Z Breakthroughs** (typically 3–5 distinct directions, ranked by leverage-to-effort ratio and falsification resilience).
2. For each breakthrough, present:
   - **Core Synthesis:** How it achieves both Box A and Box Z without compromise.
   - **Repo Grounding:** Specific modules, interfaces, or workflows in this repository it touches or replaces.
   - **Concrete Trade-Offs:** Honest costs, migration complexity, and second-order effects.
   - **Falsification Criteria:** The exact experiment, benchmark, or counterexample that would invalidate the idea before heavy investment.
3. Highlight any high-severity risks flagged by the Hostile Skeptic Scout and how the top-ranked option mitigates them.

### Phase 4: Contextual 1-Tap Handoffs
End every session with concrete, clickable 1-tap next steps tailored to the user's chosen breakthrough:
- Turn the winning breakthrough into a frozen, disjoint GitHub Epic & Sub-Issue roadmap: [plan](slashCommand;plan)
- Launch parallel multi-agent execution immediately on a well-scoped breakthrough: [megaswarm](slashCommand;megaswarm)
- Push the top idea even further into an unconstrained frontier-ambition wave: [ambitionmaxx](slashCommand;ambitionmaxx)

## Advanced / Power-User Options
- **Multi-Subsystem Sub-Scouts:** For large monorepos, fan out per-subsystem sub-scouts under each of the 5 lenses to surface cross-boundary synthesis opportunities.
- **Custom Falsification Matrices:** Request a full side-by-side trade-off and falsification table across all 5 scouts before locking in a winning direction.
