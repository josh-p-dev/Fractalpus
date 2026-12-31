---
name: fractalpus-feedback
description: Run an adaptive project-context feedback interview, gather read-only evidence via the downstream-feedback SmartScript, redact sensitive data locally, and save a reviewable draft under .ops/feedback/.
disable-slash-command: true
---

# Fractalpus Feedback (`fractalpus-feedback`)

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run feedback-collect`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [feedback](slashCommand;feedback) instead. Kept for hook and agent references.

Collect structured, actionable feedback from this project to help improve Fractalpus — **100% locally first, zero automatic external submission**.

## Step 1: Inspect Real Project Context First

Before asking a single question, inspect the user's real project state:

```bash
fractalpus feedback interview --json
```

Use the returned context (recent `.ops/` scars, friction/hook telemetry, SmartScripts usage, upgrade/CLI version, and repo signals) to ground your interview in what actually happened in this repository.

## Step 2: Emergent Multi-Round Adaptive Interview (`ask_question`)

Drive an **emergent multi-round adaptive** `ask_question` interview — **NOT** a static menu. Tailor follow-up questions to the user's answers and the real signals found in Step 1. Across your rounds, cover:

1. **Audit depth**: `quick` pulse vs. `standard` audit vs. `deep` multi-shift archaeology.
2. **Gearing / model tier** for parallel fan-out across read-only investigators.
3. **Focus areas**: friction, bugs/issues, UX suggestions, and **"what would make your life easier and more powerful?"**
4. **Redaction strictness**: `standard` | `strict` | `paranoid`, plus any optional custom terms, client names, hostnames, or identifiers to redact.
5. **Explicit OS & system specs consent**: `none` | `os_only` | `full_specs` — make this effortless and clearly opt-in.

## Step 3: Fan Out Read-Only Feedback Gathering (`downstream-feedback` SmartScript)

Execute the modular `downstream-feedback` SmartScript (`smartscripts/packs/downstream-feedback.smartscript.json`) using the user's chosen gearing/models and depth to gather read-only evidence across:

- `.ops/` scars and incident patterns
- Friction and hook telemetry
- SmartScripts ergonomics and reliability
- Upgrade and CLI ergonomics
- Project-specific pain points and "what would make your life easier" opportunities

Keep all gathering strictly read-only.

## Step 4: Deterministic Redaction, Local Draft & Review Preview

Generate and save the redacted draft locally under the gitignored `.ops/feedback/` directory:

```bash
fractalpus feedback draft --depth <depth> --redaction <standard|strict|paranoid> --specs <none|os_only|full_specs> --output .ops/feedback/<timestamp>_feedback.md
```

(Include any custom redaction terms and focus areas captured during the interview.)

Display BOTH of the following for the user to inspect:

1. **Full Redaction Audit Receipt** (categories scrubbed, counts, strictness level, and specs level included).
2. **Full Report Preview** (the exact redacted contents saved at `.ops/feedback/<timestamp>_feedback.md`).

Then explicitly tell the user:

> "Review the redacted report carefully (and edit it if you'd like). Nothing has been sent externally. If you're happy with it and want to share it publicly to help improve Fractalpus for everyone, run [feedback](slashCommand;feedback)."
