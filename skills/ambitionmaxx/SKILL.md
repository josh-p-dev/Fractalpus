---
name: ambitionmaxx
description: Crush sandbagging, push frontier ambition, and verify results live. (Fractalpus)
---

# [ambitionmaxx](slashCommand;ambitionmaxx) — Universal Frontier-Pushing Anti-Sandbagging Booster

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

A domain-agnostic ambition and craft amplifier for any software, engineering, or creative repository. It eliminates sandbagging, false trade-offs, and artificial ceilings while keeping every claim grounded in live end-user verification.

## Core Ethos

1. **UX Backwards from Real End-User Delight:** Start from what makes the actual end user's experience effortless, fast, and memorable — then engineer backwards through architecture, APIs, and internals.
2. **Box A+Z Synthesis:** Refuse false dichotomies ("fast OR clean", "powerful OR simple", "cheap OR high quality"). Synthesize designs that capture the best of both poles.
3. **Cap Eradication:** Reject invented static ceilings (no arbitrary worker, tab, or file-count caps). Govern concurrency and scale strictly by disjoint ownership and live OS RAM, CPU, and rate-limit headroom.
4. **Better + Cheaper + Faster + More Secure + Beautiful Simultaneously:** Treat performance, cost efficiency, security, and polish as mutually reinforcing craft standards rather than competing trade-offs.
5. **Deep First-Principles Research Before Guessing:** Inspect primary sources, real code, and live runtime behavior before proposing abstractions or fixes.
6. **Live End-User Verification:** `unit_verified` is never equivalent to `live_verified`. Prove every ambitious claim with real end-to-end execution and command receipts.
7. **Plain English by Default:** Express ambition upgrades, trade-offs, and live verification results in crisp, plain human English without leaking internal jargon.

## Native SmartScripts & Prompt Vault Interop

This skill is backed by `@prompt:AmbitionMaxx` in `fractalpus/prompts/presets.py` and integrates cleanly with Fractalpus org primitives and SmartScripts.
- Compose directly via [prompts](slashCommand;prompts) `@prompt:AmbitionMaxx`.

## Workflow

### Step 1: Live Repo & Learned Preferences Inspection First

Before asking questions or modifying code, inspect live workspace signals and `.ops/skill_prefs.json` via `fractalpus.skill_prefs.emergent_interview` and `fractalpus.skill_prefs.preference_learner`:

1. Run `inspect_project_context(repo_root)` to read repository state, architecture, and recent work.
2. Load `.ops/skill_prefs.json` for saved ambition depth and verification preferences.
3. Run `generate_emergent_interview(context, skill_name="ambitionmaxx")` and `render_ask_question_payload(interview)` via native `ask_question`, marking `(Recommended)` defaults derived from live repo signals and learned preferences.
4. Finalize the execution spec with `build_parameterized_execution_spec(context, interview, answers)`.

### Step 2: Dry-Run Audit & Standing-Authority Execution

1. Resolve `@prompt:AmbitionMaxx` from `fractalpus/prompts/presets.py` and bind it to the parameterized execution spec.
2. Perform a dry-run audit for sandbagging patterns: premature scoping down, silent fallbacks, invented caps, or unverified assumptions.
3. In standing-authority repos, execute the Box A+Z upgrade plan directly without timid stop-and-ask consent gates — pausing ONLY on the **5 Hard Immutable Walls** (secrets/credentials, destructive external/prod mutations, unapproved external billable spend, login/MFA/CAPTCHA/payments, external public posts/messages) and the **Stage B `#5610` visual gate**.

### Step 3: Frontier-Pushing Execution & Live Verification

1. Research from first principles before editing.
2. Execute the Box A+Z design so quality, speed, cost, security, and UX improve together.
3. Verify live end-user behavior with real command receipts (`live_verified`, not just `unit_verified`).

## Advanced / Power-User Options

- **Saved Ambition Defaults:** Persist repo- or user-scoped preferences in `.ops/skill_prefs.json` via `fractalpus skill-config set ambitionmaxx --scope repo --set key=value`.
- **Direct Prompt Composition:** Compose `@prompt:AmbitionMaxx` directly into custom prompts or SmartScripts via [prompts](slashCommand;prompts).

## 1-Tap Handoffs

- Expand the design space with structured planning: [plan](slashCommand;plan)
- Fan out disjoint parallel worktrees to build the upgraded plan: [megaswarm](slashCommand;megaswarm)
- Stress-test the result for hidden flaws or shortcuts: [anti-monkey-paw](slashCommand;anti-monkey-paw)
- Compose `@prompt:AmbitionMaxx` into a custom prompt or SmartScript: [prompts](slashCommand;prompts)
- Check live repo and wave status: [swarm-status](slashCommand;swarm-status)
