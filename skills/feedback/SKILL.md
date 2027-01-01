---
name: feedback
description: Draft redacted feedback locally and publish only with consent. (Fractalpus)
---

# [feedback](slashCommand;feedback) — Local Redacted Feedback Draft & Consent-Gated Submit

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run feedback-collect`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Collect structured, actionable Fractalpus feedback from this repository **100% locally first** in `.ops/feedback/`, run deterministic fail-closed redaction verification, and publish publicly to `josh-p-dev/Fractalpus` **only after** you type the exact verbatim consent phrase.

## 0. Live Repo & Learned Prefs Inspection First

Before asking a single question, inspect real project state and `.ops/skill_prefs.json`:

```bash
fractalpus feedback interview --json
fractalpus skill-config get feedback --repo-root . --json
```

Use the returned context (recent `.ops/` scars, friction/hook telemetry, SmartScripts usage, upgrade/CLI version, and repo signals) to ground every follow-up question in what actually happened in this repository.

## 1. Emergent Adaptive Interview (`ask_question`)

Drive an emergent multi-round adaptive **`ask_question`** interview via `fractalpus/skill_prefs/emergent_interview.py` and `preference_learner` with `(Recommended)` defaults derived from live repo signals:
1. **Audit depth:** `quick` pulse vs. `standard` audit `(Recommended)` vs. `deep` multi-shift archaeology.
2. **Gearing / model tier** for parallel read-only investigators.
3. **Focus areas:** friction, bugs/issues, UX suggestions, and *"what would make your life easier and more powerful?"*
4. **Redaction strictness:** `standard` | `strict` `(Recommended)` | `paranoid`, plus any optional custom terms, client names, or hostnames to scrub.
5. **Explicit OS & system specs consent:** `none` `(Recommended)` | `os_only` | `full_specs`.

Persist non-secret preferences if desired:
```bash
fractalpus skill-config set feedback --scope repo --mark-onboarded --set key=value
```

## 2. Gather Evidence Read-Only (`downstream-feedback` SmartScript)

Execute the modular `downstream-feedback` SmartScript (`smartscripts/packs/downstream-feedback.smartscript.json`) read-only across `.ops/` scars, friction/hook telemetry, SmartScripts ergonomics, upgrade/CLI ergonomics, and project pain points.

### Parallel Read-Only Specialist Fan-Out Contract (`gearing=swarm` or Multi-Area `focus_areas`)
When the user selects `gearing=swarm` **or** chooses multiple `focus_areas`:
- Dispatch parallel read-only specialist lanes **before** assembling the draft:
  - `.ops/` scars & incident patterns
  - Friction & hook telemetry
  - SmartScripts ergonomics & reliability
  - CLI / upgrade ergonomics
  - Any additional user-selected `focus_areas`
- **Never** silently collapse `gearing=swarm` to a single bare `fractalpus feedback draft` call.
- Synthesize the specialist lane findings into `--notes` / structured evidence before generating the local draft.

## 3. Redact, Save Draft Locally & Preview (Zero External Sends)

Generate and save the redacted draft under the gitignored `.ops/feedback/` directory:

```bash
fractalpus feedback draft --depth <depth> --gearing <gearing> --focus <area> --redaction <standard|strict|paranoid> --specs <none|os_only|full_specs> --notes "<optional user notes>" --output .ops/feedback/<timestamp>_feedback.md
```

(Pass `--swarm` as shorthand for `--gearing swarm`, and repeatable `--focus <area>` or `--focus-areas <comma-separated>` so user selections are never dropped.)

**Rich 3-gear synthesis & finding-grounded titles:**
- Rich 3-gear synthesis runs by default on both `standard` and `deep` depths, scanning scars, `graveyard_scars_index.json`, `graveyard.jsonl`, `rsi/events.jsonl`, `runtime/friction_candidates.jsonl`, `memory_cone/`, degraded organ names & causes, plugin-root SmartScripts, and capability ledger `outcome_breakdown`.
- Drafts auto-generate finding-grounded titles summarizing the top degraded organ, scar family, or UX issue (bare `"Fractalpus Feedback Draft"` is banned).

Display BOTH for the user to inspect:
1. **Full Redaction Audit Receipt** (categories scrubbed, counts, strictness level, and specs level included).
2. **Full Report Preview** (the exact redacted contents saved at `.ops/feedback/<timestamp>_feedback.md`).

Nothing has been sent externally yet.

## 4. Fail-Closed Redaction Verification

When the user is ready to publish a reviewed draft from `.ops/feedback/`, re-run deterministic fail-closed verification:

```bash
fractalpus feedback verify --file <path>
```

`fractalpus feedback verify --file <path>` honors the draft's embedded `redaction_tier` (`strict`/`paranoid`) by default. Pass `--redaction <standard|strict|paranoid>` only to override it explicitly.

**Fail-closed rule:** If ANY leak is detected, **STOP immediately**. Report only the leak **category** and **line number** — NEVER echo raw secret values or matched sensitive text. Do not proceed until verification passes cleanly.

## 5. Public Visibility Disclosure & HARD Typed-Consent Gate

Explain clearly that submitting posts this exact redacted report **publicly** on `josh-p-dev/Fractalpus` (GitHub Discussions when enabled, or a labeled GitHub Issue otherwise). Anyone on the internet can read, index, and comment on it.

**HARD VERBATIM TYPED-CONSENT GATE (NOT a button click!):**
Instruct the user to type the **exact verbatim phrase** in chat:

```text
I consent to public submission of this feedback.
```

- **Critical invariant:** NEVER use `ask_question` multiple-choice buttons to bypass or simulate typed consent. Do not accept paraphrases, `"yes"`, or partial matches.

## 6. Submit & Return Public URL Receipt

**Only after** the user types the exact verbatim phrase `I consent to public submission of this feedback.`, invoke:

```bash
fractalpus feedback submit --file <path> --consent-phrase "I consent to public submission of this feedback."
```

`submit` runs an **S0 + S1 (Jev) + S2 (DeepSeek) anti-sparsity & title-specificity gate** composed with `github_airlock_gate`: generic banned titles (such as `"Fractalpus Feedback Draft"`), empty/heading-only bodies, and sparse counter-only telemetry stubs are blocked with actionable enrichment hints. When S1/S2 API keys are absent, the receipt honestly reports `gear_used="s0_deterministic"` with `s1_status="skipped_unkeyed"` and `s2_status="skipped_unkeyed"`.

Return the clickable public URL receipt (Discussion or Issue URL) emitted by the command.

## 1-Tap Handoffs

- [swarm-status](slashCommand;swarm-status) — Check live health, open PRs, blockers, and disk status.
- [update](slashCommand;update) — Upgrade to the latest release or repair an installation.
- [setup](slashCommand;setup) — Adjust repo config, API keys, model presets, or gear limits.
- [guide](slashCommand;guide) — Explore all available Fractalpus workflows.
