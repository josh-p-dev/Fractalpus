---
name: megaswarm
description: Two-stage emergent parallel swarm orchestrator with a zero-overlap file ownership check, unbounded disjoint worktree fan-out, and stream-merging of green PRs.
---

# Megaswarm — Two-Stage Emergent Parallel Orchestrator

Universal, domain-agnostic parallel execution skill for any software, engineering, or creative repository. It eliminates static menus and arbitrary worker caps by grounding every wave in live repository context, a deterministic zero-overlap file ownership check, and live OS headroom.

## Non-Negotiable Invariants

1. **Plain English by Default:** Keep status updates, lane plans, and summaries in crisp, friendly, plain human English. Never leak internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) in user replies unless the user explicitly asks for verbose or debug details.
2. **Zero Static Menus:** Always calibrate scope, target areas, and merge cadence through the emergent interview flow backed by `fractalpus/skill_prefs/emergent_interview.py` and native `ask_question`.
3. **0% File Overlap Before Spawn:** No writer lane may spawn until the non-overlapping file ownership check proves zero overlapping file paths across all parallel lanes.
4. **Unbounded (`#unlimited`) Disjoint Parallelism:** Parallel lane count is governed strictly by disjoint file ownership, task coupling, and live OS RAM/CPU/rate-limit headroom — never by invented static worker, tab, or file-count caps.
5. **Honesty Ladder:** Distinguish *Intended*, *Implemented*, *Tested*, *Merged*, and *Verified Live* with real command receipts on every lane.

## Workflow

### Step 0: Live Context Inspection & Emergent Interview

Invoke `fractalpus/skill_prefs/emergent_interview.py` to inspect the active repository and generate a context-grounded interview:

1. Call `inspect_project_context(repo_root)` to gather active branches, worktrees, modified files, recent test signals, and subsystem layout.
2. Call `generate_emergent_interview(context, skill_name="megaswarm")` to synthesize tailored questions for the current repo state.
3. Call `render_ask_question_payload(interview)` and present it via native `ask_question` so the user selects target areas, depth, and verification criteria without static menus.
4. Call `build_parameterized_execution_spec(context, interview, answers)` to produce the structured execution spec for Stage 1 and Stage 2.

### Stage 1: Mini-Brainstorm & Zero-Overlap File Ownership Check

1. **Mini-Brainstorm Across User-Picked Areas:** For each area chosen in the emergent interview, decompose the work into concrete, verifiable deliverables and identify exact file touch sets (files to create, edit, or test).
2. **Non-Overlapping File Ownership Check:** Run deterministic path-set intersection across all proposed parallel lanes:
   - Verify **0% file overlap** across every pair of writer lanes.
   - If any two lanes share a file, either merge them into one lane, split the shared interface into a prerequisite wave, or serialize the dependent lane behind the prerequisite.
   - Record the zero-overlap file map (lane names, exact owned paths, zero-overlap proof) before moving to Stage 2.

### Stage 2: `#unlimited` Disjoint Worktree Fan-Out & Stream-Merge

1. **Disjoint Worktree Fan-Out:** Spawn one isolated worktree and branch per verified disjoint lane. Scale concurrency dynamically to match the number of disjoint lanes permitted by live OS RAM, CPU, and API rate-limit headroom.
2. **Independent Verification Per Lane:** Each lane runs its scoped tests, linters, and live checks, attaching command receipts to its PR or handoff report.
3. **Stream-Merge Green Disjoint PRs:** As lanes turn green, stream-merge them continuously via `fractalpus train run` so finished work lands without waiting for slower unrelated lanes. Re-verify integration after merges.

## 1-Tap Handoffs

Choose the next step when Stage 2 completes or when you want to tighten quality or raise the bar:

- Audit for hidden shortcuts, regressions, or unintended side effects: [anti-monkey-paw](slashCommand;anti-monkey-paw)
- Package, verify, and ship the landed changes: [ship](slashCommand;ship)
- Push the next wave to frontier quality and ambition: [ambitionmaxx](slashCommand;ambitionmaxx)

## Advanced / Power-User Options
- **Technical Disjointness Engine:** Under the hood, Stage 1 runs the deterministic Blood S0 conflict-cone disjointness map (`fractalpus architect cones . --json`) to guarantee 0% path intersection before spawning worktrees.
- **Custom Merge-Train Cadence:** Tune `fractalpus train run` flags or inspect per-lane receipts and OS headroom telemetry when orchestrating high-fan-out Tokenmaxxer waves.
