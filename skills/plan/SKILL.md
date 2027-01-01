---
name: plan
description: Brainstorm ideas, recover intent, or build a GitHub roadmap. (Fractalpus)
---

# [plan](slashCommand;plan) — Brainstorm, Recover Intent & Build Disjoint Roadmaps

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

One unified planning hub that adapts to where your project is right now:
- **Brainstorm (Box A+Z):** Divergent 5-lens ideation swarm with adversarial falsification.
- **Recover Intent (Brownfield):** Mine local repo-scoped prompt history against live code to surface dropped goals, hollowed-out stubs, and repeated friction.
- **Mega-Plan (Roadmap):** Convert a goal or breakthrough into a frozen, strictly disjoint GitHub Epic & Sub-Issue roadmap ready for parallel execution.

## 0. Live Repo & Learned Prefs Inspection First

Inspect live repository context, `.ops/` artifacts, git history, and `.ops/skill_prefs.json` before asking any questions:

```bash
fractalpus skill-config get plan --repo-root . --json
fractalpus skill-config parse-nl plan --prompt "<user text>" --repo-root . --json
fractalpus recover-intent detect --repo-root . --json
```

Use `fractalpus/skill_prefs/emergent_interview.py` and `preference_learner` (`inspect_project_context` -> `generate_emergent_interview` -> `render_ask_question_payload`) to run one crisp, adaptive **`ask_question`** interview with `(Recommended)` defaults derived from live repo signals and learned preferences:
- Select mode: **Brainstorm** (new ideas/breakthroughs), **Recover Intent** (brownfield prompt archaeology), or **Mega-Plan** (frozen disjoint GitHub roadmap).
- Clarify core outcome, non-negotiable constraints, and desired ambition horizon.
- Lock answers with `build_parameterized_execution_spec` and persist durable preferences:
  ```bash
  fractalpus skill-config set plan --scope repo --mark-onboarded --set key=value
  ```

---

## Mode A: Brainstorm — 5-Lens Divergent Box A+Z Swarm

Fan out 5 parallel read-only scouts simultaneously (bounded only by live OS headroom — zero invented caps):
1. **First-Principles Scout:** Strip accidental complexity and inherited assumptions.
2. **Box A+Z Synthesis Scout:** Resolve false dichotomies by capturing both strengths simultaneously.
3. **10x UX Backwards Scout:** Start from effortless end-user delight and work backward.
4. **Hostile Skeptic Scout:** Surface hidden failure modes, race conditions, and migration traps.
5. **Cost/Speed Collapse Scout:** Find order-of-magnitude latency, cost, or complexity collapses.

Synthesize into 3–5 ranked **Box A+Z Breakthroughs** in plain English, each citing repo grounding, concrete trade-offs, and explicit falsification criteria.

---

## Mode B: Recover Intent — Brownfield Prompt Archaeology

Keep raw prompts strictly private and local inside `.ops/intent_archaeology/` (excluded via `.git/info/exclude`, verified with `git check-ignore -q`). Secrets, tokens, and home paths are scrubbed before storage.

```bash
# Harvest full repo-scoped history (zero arbitrary slicing)
fractalpus recover-intent harvest --repo-root . --sources auto --json

# Audit recovered intent against live code (file:line evidence required)
fractalpus recover-intent audit --repo-root . --mode auto --parent-cid <CID> --json

# Inspect epistemic tablets and reusable SmartScripts for repeated friction
fractalpus epistemic tablets --json
fractalpus smartscripts list --json
```

Classify every item as `REALIZED_LIVE`, `HOLLOWED_OUT`, `DROPPED`, or `REPEATED_FRICTION`, then review `.ops/intent_archaeology/INTENT_GAP_REPORT.md`.

---

## Mode C: Mega-Plan — Frozen Disjoint GitHub Epic & Sub-Issue Roadmap

1. **Parallel Read-Only Scouts:** Prior Art & Conventions, Scars & Regressions, Dependency & File-Overlap, and Verification & Contract scouts.
2. **Cross-Family `@skeptic` Falsification:** Attack hidden shared-file coupling, race conditions, ordering dependencies, and gameable verification contracts. Resolve all blocking findings before freezing.
3. **Freeze Disjoint Roadmap:** Every Sub-Issue MUST specify:
   - **Owned Globs:** Exact exclusive file paths/globs (zero overlap with sibling sub-issues).
   - **Read-Only Dependencies:** Upstream interfaces or prerequisites.
   - **Invariants:** Non-negotiable behavioral, security, or compatibility rules.
   - **Verification Contract:** Exact commands and assertions proving completion.
   - **Living Issue Contract (DRY pointer):** Author and audit Epics/Sub-Issues against `.github/ISSUE_TEMPLATE/` living forms via `fractalpus smartscripts run <name>` (`living-issue-author`, `living-issue-auditor`, `living-issue-memory-sync`, `living-issue-context-packer`); do not duplicate YAML templates or rubric prose here.

```bash
fractalpus architect cones . --json
fractalpus board create --help
fractalpus board link --help
```

## Dry-Run & Consent Gate (Before External or Mutating Writes)

- Before creating GitHub Epics/Sub-Issues, running `fractalpus recover-intent run --execute`, or publishing any plan externally, verify `verify_public_plan_airgap` passes (zero raw prompts, secrets, or local paths) and show the user the proposed plan summary for explicit approval.

## 1-Tap Handoffs

- [megaswarm](slashCommand;megaswarm) — Execute the frozen disjoint roadmap or winning breakthrough with parallel workers.
- [ambitionmaxx](slashCommand;ambitionmaxx) — Push the top idea into an unconstrained frontier-ambition wave.
- [anti-monkey-paw](slashCommand;anti-monkey-paw) — Verify plans and `HOLLOWED_OUT` items aren't masked by reward-hacking or weak contracts.
- [exorcise](slashCommand;exorcise) — Audit stale rules, invented caps, and dead scaffolding surfaced during planning.
- [ghost-hands](slashCommand;ghost-hands) — Verify interactive browser or desktop user flows live.
- [guide](slashCommand;guide) — Explore other Fractalpus workflows.
