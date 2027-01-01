---
name: submit-feedback
description: Verify a reviewed .ops/feedback/ draft is cleanly redacted and. Only after explicit verbatim typed consent, submit it publicly to josh-p-dev/Fractalpus. (Fractalpus)
disable-slash-command: true
---

# Submit Feedback (`submit-feedback`)

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run feedback-collect`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [feedback](slashCommand;feedback) instead. Kept for hook and agent references.

Publish a **user-reviewed**, **verified-redacted** feedback draft from `.ops/feedback/` to `josh-p-dev/Fractalpus` — gated behind a fail-closed leak check and a **hard verbatim typed-consent gate**.

## Step 1: Locate Draft & Run Fail-Closed Redaction Verification

Locate the latest (or user-specified) reviewed `.ops/feedback/<timestamp>_feedback.md` draft and re-run deterministic fail-closed `verify_redacted()`:

```bash
fractalpus feedback verify --file <path>
```

**Fail-closed rule:** If ANY leak is detected, **STOP immediately**. Report only the leak **category** and **line number** — NEVER echo raw secret values or matched sensitive text. Do not proceed to submission until the draft passes verification cleanly.

## Step 2: Public Visibility Disclosure

Clearly explain to the user that submitting will post this exact redacted report **publicly** on `josh-p-dev/Fractalpus`:

- Posted to **GitHub Discussions** when enabled, or as a **labeled GitHub Issue** if Discussions are disabled.
- Anyone on the internet can read, index, and comment on it.

## Step 3: HARD TYPED-CONSENT GATE (NOT a Button Click!)

Instruct the user to type the **exact verbatim phrase** in chat:

```
I consent to public submission of this feedback.
```

**Critical invariant:** NEVER use `ask_question` multiple-choice buttons to bypass or simulate typed consent. Do not accept paraphrases, `"yes"`, or partial matches.

## Step 4: Submit & Return Public URL Receipt

**Only after** the user types the exact verbatim phrase `I consent to public submission of this feedback.`, invoke:

```bash
fractalpus feedback submit --file <path> --consent-phrase "I consent to public submission of this feedback."
```

Return the clickable public URL receipt (Discussion or Issue URL) emitted by the command.
