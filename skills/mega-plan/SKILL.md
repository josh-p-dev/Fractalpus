---
name: mega-plan
description: Ultra-planning swarm with an emergent repo interview. Parallel read-only scouts, cross-family skeptic falsification, and a frozen strictly disjoint GitHub Epic and Sub-Issue roadmap. (Fractalpus)
disable-slash-command: true
---

# Mega-Plan — Ultra-Planning & Disjoint Roadmap Swarm

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [plan](slashCommand;plan) instead. Kept for hook and agent references.

## Purpose
Transform a complex goal, feature, or architectural shift into a **frozen, strictly disjoint GitHub Epic + Sub-Issue roadmap** ready for high-throughput parallel execution. Planning depth and scout breadth adapt dynamically to live repository coupling and risk—never to arbitrary static file-count cutoffs.

## Core Invariants
- **Repo-Grounded Emergent Interview (Zero Static Menus):** Always inspect the live repository first via `fractalpus/skill_prefs/emergent_interview.py` (`inspect_project_context`, `generate_emergent_interview`, `render_ask_question_payload`, `build_parameterized_execution_spec`) paired with native `ask_question`. Adapt planning depth and scope to live repo coupling, blast radius, and user risk tolerance—never hardcoded file-count cutoffs.
- **Unbounded Disjoint Parallelism (Zero Invented Caps):** Fan out read-only codebase and architecture scouts across all relevant subsystems concurrently, governed strictly by real task coupling and live OS headroom.
- **Cross-Family `@skeptic` Falsification:** Before freezing any plan, run an independent adversarial `@skeptic` pass to challenge assumptions, surface hidden coupling, race conditions, and rollback hazards.
- **Plain English by Default:** Write roadmap summaries, trade-offs, and user replies in crisp, plain human English. Never leak internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) unless the user explicitly asks for verbose or debug details.
- **Strict Disjoint Ownership:** Every sub-issue in the frozen roadmap MUST declare explicit owned file globs, non-overlapping write boundaries, interface invariants, and objective verification contracts so parallel workers never collide.

## Execution Protocol

### Phase 1: Context Inspection & Emergent Interview
1. Inspect live repository state with `inspect_project_context` from `fractalpus/skill_prefs/emergent_interview.py` (topology, recent history, test harnesses, dependency graph signals, and `.ops/` scars).
2. Generate and present an adaptive interview via `generate_emergent_interview` + `render_ask_question_payload` + native `ask_question` to lock in:
   - Target outcome, acceptance criteria, and non-goals.
   - Risk tolerance, rollout/migration constraints, and verification bar.
   - Scope boundaries driven by actual coupling in this repository.
3. Produce the frozen parameterized execution spec via `build_parameterized_execution_spec`.

### Phase 2: Parallel Read-Only Codebase & Architecture Scouts
Launch parallel read-only scouts tailored to the repository's actual structure:
- **Prior Art & Conventions Scout:** Identify existing patterns, idioms, utilities, and tests to reuse rather than reinvent.
- **Scars & Regression Scout:** Inspect git history, `.ops/` scars, and fragile modules to flag known landmines and invariants.
- **Dependency & File-Overlap Scout:** Map module dependencies, shared types/schemas, and overlapping write boundaries so the plan can partition work into strictly non-overlapping ownership slices.
- **Verification & Contract Scout:** Identify exact build, lint, typecheck, and test commands required to prove each slice works end-to-end.

### Phase 3: Cross-Family `@skeptic` Falsification Pass
1. Feed the draft architecture and proposed work partitioning to an adversarial `@skeptic` reviewer (preferring a cross-family model when available).
2. Require `@skeptic` to attack:
   - Hidden shared-file or shared-state coupling between supposedly disjoint slices.
   - Race conditions, ordering dependencies, and partial-failure states.
   - Unverified assumptions, missing edge cases, or over-engineered abstractions.
   - Weak or gameable verification contracts.
3. Resolve every blocking finding by tightening interface contracts, adjusting slice boundaries, or adding explicit prerequisite stages before freezing.

### Phase 4: Frozen Disjoint GitHub Epic & Sub-Issue Roadmap
1. Create the parent Epic and linked Sub-Issues using `fractalpus board create` and `fractalpus board link`.
2. Every Sub-Issue MUST specify:
   - **Owned Globs:** Exact file paths/globs this slice exclusively owns (zero overlap with sibling sub-issues).
   - **Read-Only Dependencies:** Interfaces or upstream sub-issues it depends on.
   - **Invariants:** Non-negotiable behavioral, security, or compatibility rules.
   - **Verification Contract:** Exact commands and assertions that prove completion.
3. Verify the dependency graph across sub-issues is acyclic and that parallel waves have zero overlapping owned globs.

### Phase 5: Contextual 1-Tap Handoffs
Present the frozen Epic/Sub-Issue links and 1-tap next steps:
- Execute the frozen disjoint roadmap with parallel workers: [megaswarm](slashCommand;megaswarm)
- Run an adversarial spec & reward-hacking audit before or after execution: [anti-monkey-paw](slashCommand;anti-monkey-paw)
- Ship, verify, and merge completed work cleanly: [megaswarm](slashCommand;megaswarm)

## Advanced / Power-User Options
- **Cross-Family Skeptic Pinning:** Pin the Phase 3 `@skeptic` pass to an independent model family when evaluating high-risk architectural shifts.
- **Deep Conflict-Cone Inspection:** Run `fractalpus architect cones . --json` to inspect raw dependency graphs and write-overlap boundaries before freezing large multi-subsystem Epics.
