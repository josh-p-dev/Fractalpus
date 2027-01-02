---
name: megaswarm
description: Unleash unbounded parallel worktrees and stream-merge green PRs. (Fractalpus)
---

# [megaswarm](slashCommand;megaswarm) — Two-Stage Emergent Parallel Orchestrator

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Universal, domain-agnostic parallel execution skill for any software, engineering, or creative repository. It eliminates static menus and arbitrary worker caps by grounding every wave in live repository context, a deterministic zero-overlap file ownership check, and live OS headroom.

## Non-Negotiable Invariants

1. **Plain English by Default:** Keep status updates, lane plans, and summaries in crisp, friendly, plain human English. Never leak internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) unless the user explicitly asks for debug details.
2. **Zero Static Menus:** Calibrate scope, target areas, and merge cadence through `emergent_interview` + `preference_learner` and native `ask_question`.
3. **0% File Overlap Before Spawn:** No writer lane may spawn until the non-overlapping file ownership check proves zero overlapping file paths across all parallel lanes.
4. **Unbounded (`#unlimited`) Disjoint Parallelism:** Parallel lane count is governed strictly by disjoint file ownership, task coupling, and live OS RAM/CPU/rate-limit headroom — never by invented static worker, tab, or file-count caps.
5. **Honesty Ladder:** Distinguish *Intended*, *Implemented*, *Tested*, *Merged*, and *Verified Live* with real command receipts on every lane.

## Workflow

### Step 0: Live Repo & Learned Preferences Inspection First

Invoke `fractalpus.skill_prefs.emergent_interview` and `fractalpus.skill_prefs.preference_learner` before asking anything:

1. Call `inspect_project_context(repo_root)` to gather active branches, worktrees, modified files, recent test signals, and subsystem layout.
2. Load `.ops/skill_prefs.json` for previously saved megaswarm preferences and defaults.
3. Call `generate_emergent_interview(context, skill_name="megaswarm")` and `render_ask_question_payload(interview)`, presenting tailored questions via native `ask_question` with `(Recommended)` defaults derived from live repo signals and learned preferences.
4. Call `build_parameterized_execution_spec(context, interview, answers)` to lock the Stage 1 and Stage 2 spec.

### Stage 1: Mini-Brainstorm & Zero-Overlap File Ownership Check (Dry-Run Gate)

1. **Mini-Brainstorm Across User-Picked Areas:** Decompose chosen areas into concrete, verifiable deliverables and exact file touch sets.
2. **Non-Overlapping File Ownership Check:** Run deterministic path-set intersection (`fractalpus architect cones . --json`):
   - Verify **0% file overlap** across every pair of writer lanes.
   - If two lanes share a file, merge them, split the shared interface into a prerequisite wave, or serialize the dependent lane.
3. **Standing-Authority Launch Gate:** Present the dry-run lane map (lane names, exact owned paths, zero-overlap proof, and expected verification commands). In standing-authority repos, proceed directly with disjoint Megaswarm fan-outs, releases, and local upgrades without timid stop-and-ask consent gates — pausing ONLY on the **5 Hard Immutable Walls** (secrets/credentials, destructive external/prod mutations, unapproved external billable spend, login/MFA/CAPTCHA/payments, external public posts/messages) and the **Stage B `#5610` visual gate**.

### Stage 2: `#unlimited` Disjoint Worktree Fan-Out & Stream-Merge

1. **Disjoint Worktree Fan-Out:** Spawn one isolated worktree and branch per verified disjoint lane using Fractalpus 4-system org primitives (`fractalpus bus` / SmartScripts) scaled to live OS RAM, CPU, and rate-limit headroom.
2. **Independent Verification Per Lane:** Each lane runs its scoped tests, linters, and live checks, attaching command receipts to its PR or handoff report.
3. **Stream-Merge Green Disjoint PRs:** As lanes turn green, stream-merge continuously via `fractalpus train run` so finished work lands without waiting for slower unrelated lanes. Re-verify integration after merges.

## Advanced / Power-User Options

- **Dry-Run Ownership Inspection:** Inspect file-ownership cones directly with `fractalpus architect cones . --json` before launching parallel lanes.
- **Stream-Merge Control:** Trigger or inspect continuous disjoint PR merges with `fractalpus train run`.

## 1-Tap Handoffs

- Monitor active lanes, branches, and merge trains: [swarm-status](slashCommand;swarm-status)
- Audit for hidden shortcuts, regressions, or unintended side effects: [anti-monkey-paw](slashCommand;anti-monkey-paw)
- Push the next wave to frontier quality and ambition: [ambitionmaxx](slashCommand;ambitionmaxx)
- Plan the next disjoint Epic or Sub-Issue roadmap: [plan](slashCommand;plan)
- Report workflow friction or suggestions: [feedback](slashCommand;feedback)
