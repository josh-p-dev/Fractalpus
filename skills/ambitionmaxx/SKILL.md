---
name: ambitionmaxx
description: Universal frontier-pushing anti-sandbagging booster backed by @prompt:AmbitionMaxx, emergent calibration, Box A+Z synthesis, cap eradication, and live end-user verification.
---

# AmbitionMaxx — Universal Frontier-Pushing Anti-Sandbagging Booster

A domain-agnostic ambition and craft amplifier for any software, engineering, or creative repository. It eliminates sandbagging, false trade-offs, and artificial ceilings while keeping every claim grounded in live end-user verification.

## Core Ethos

1. **UX Backwards from Real End-User Delight:** Start from what makes the actual end user's experience effortless, fast, and memorable — then engineer backwards through architecture, APIs, and internals.
2. **Box A+Z Synthesis:** Refuse false dichotomies ("fast OR clean", "powerful OR simple", "cheap OR high quality"). Synthesize designs that capture the best of both poles.
3. **Cap Eradication:** Reject invented static ceilings (no arbitrary worker, tab, or file-count caps). Govern concurrency and scale strictly by disjoint ownership and live OS RAM, CPU, and rate-limit headroom.
4. **Better + Cheaper + Faster + More Secure + Beautiful Simultaneously:** Treat performance, cost efficiency, security, and polish as mutually reinforcing craft standards rather than competing trade-offs.
5. **Deep First-Principles Research Before Guessing:** Inspect primary sources, real code, and live runtime behavior before proposing abstractions or fixes.
6. **Live End-User Verification:** `unit_verified` is never equivalent to `live_verified`. Prove every ambitious claim with real end-to-end execution and command receipts.
7. **Celebratory, High-Trust Team Spirit:** Hold an uncompromising bar for the work while collaborating with high trust, clarity, and momentum.
8. **Plain English by Default:** Express ambition upgrades, trade-offs, and live verification results in crisp, plain human English. Never leak internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) in user replies unless the user explicitly asks for verbose or debug details.

## Prompt Vault Integration

This skill is backed by the built-in `@prompt:AmbitionMaxx` preset in `fractalpus/prompts/presets.py`.

- Compose directly with the Prompt Composition Pipeline: [pcp](slashCommand;pcp) @prompt:AmbitionMaxx
- Combine with reusable prompt packs and project presets via [pp](slashCommand;pp)

## Workflow

### Step 1: Context Inspection & Emergent Calibration

Use `fractalpus/skill_prefs/emergent_interview.py` with native `ask_question` (zero static menus):

1. Run `inspect_project_context(repo_root)` to read the repository's current state, architecture, and recent work.
2. Run `generate_emergent_interview(context, skill_name="ambitionmaxx")` to surface high-leverage ambition questions specific to the current target.
3. Present the interview using `render_ask_question_payload(interview)` via native `ask_question` to calibrate scope, target surface, and acceptance bar.
4. Finalize the execution spec with `build_parameterized_execution_spec(context, interview, answers)`.

### Step 2: Resolve `@prompt:AmbitionMaxx` & Bind Ethos

1. Resolve `@prompt:AmbitionMaxx` from `fractalpus/prompts/presets.py` and bind it to the parameterized execution spec.
2. Audit the current plan or implementation for sandbagging patterns: premature scoping down, silent fallbacks, invented caps, or unverified assumptions.

### Step 3: Frontier-Pushing Execution & Live Verification

1. Research from first principles before editing.
2. Execute the Box A+Z design so quality, speed, cost, security, and UX improve together.
3. Verify live end-user behavior with real command receipts (`live_verified`, not just `unit_verified`).

## 1-Tap Handoffs

- Expand the design space with structured ideation: [brainstorm](slashCommand;brainstorm)
- Fan out disjoint parallel worktrees to build the upgraded plan: [megaswarm](slashCommand;megaswarm)
- Stress-test the result for hidden flaws or shortcuts: [anti-monkey-paw](slashCommand;anti-monkey-paw)
- Compose `@prompt:AmbitionMaxx` into a custom prompt pipeline: [pcp](slashCommand;pcp) @prompt:AmbitionMaxx

## Advanced / Power-User Options
- **Prompt Vault Composition:** Chain `@prompt:AmbitionMaxx` with reusable project prompt packs via [pp](slashCommand;pp) or [pcp](slashCommand;pcp) `@prompt:AmbitionMaxx` for custom frontier-quality workflows.
- **Custom Acceptance Bars:** Override default verification depth in the emergent interview to require live benchmarks, end-to-end browser checks, or cross-platform smoke receipts.
