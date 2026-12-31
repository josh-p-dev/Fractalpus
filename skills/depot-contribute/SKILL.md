---
name: depot-contribute
description: Prepare consent-gated SmartScript contributions with full diff review. (Fractalpus)
---

# [depot-contribute](slashCommand;depot-contribute) — Consent-Gated SmartScript Contribution Workflow

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Package local SmartScripts and public `depot://` packs into a verified, review-ready local PR bundle with **explicit verbatim typed consent**. Nothing is ever pushed or merged automatically.

## 1. Create / Recombine

Combine local SmartScripts with cached public `depot://` packs into a modular `smartscript.v2.1` manifest:

- Keep each step single-purpose, deterministic where possible, and schema-valid.
- Record source provenance (`source_repo_name`, pack identifiers, and version pins) in the manifest.
- Do not modify existing repository skills or unrelated files while assembling the draft bundle.

## 2. Anti-Slop Quality & Bucket-A Scrub Gate

Before any diff preview or consent prompt, run strict quality and privacy checks:

- **Behavioral tests:** Verify real behavioral tests exist (no mock-tautologies or empty stubs).
- **Schema compliance:** Confirm the assembled `smartscript.v2.1` manifest passes schema validation.
- **Bucket-A scrub:** Confirm **zero secrets**, **zero credentials**, **zero machine-local paths**, and **zero private-repo IP leakage**.
- **Fail-closed:** If any check fails, **stop immediately** and fix the source before re-running. Report only leak categories and line numbers—never echo raw secret values.

## 3. Full Diff Preview + Verbatim Typed Repo-Name Consent

Display the **full diff preview** of every file and line in the proposed contribution bundle so the human can inspect everything before consenting.

**HARD VERBATIM TYPED-CONSENT GATE:**
Require the user to type this **exact** phrase in chat:

```text
I CONSENT TO SHARE SMARTSCRIPTS FROM <source_repo_name> TO <target_repo>
```

- **Zero bypasses:** There are **NO `--yes`, `--force`, environment variable, or boolean bypasses**.
- Do not accept paraphrases, `"yes"`, button clicks, or partial matches.
- Do not simulate or substitute consent on behalf of the user.

## 4. Signed Local PR Package Prep

After the exact verbatim typed consent phrase is verified, emit a **signed, review-ready local PR bundle directory** for human inspection:

- Include the `smartscript.v2.1` manifest, behavioral tests, full diff, scrub receipt, and signature/checksum metadata.
- **Never auto-push or auto-merge:** Submitting, pushing, opening a remote PR, or merging stays strictly a manual human action.

## 1-Tap Handoffs

- [guide](slashCommand;guide) — Inspect your repo and pick the best next workflow.
- [feedback](slashCommand;feedback) — Draft redacted feedback locally and publish only with consent.
- [anti-monkey-paw](slashCommand;anti-monkey-paw) — Red-team code for fake tests, silent fallbacks, and side effects.
- [swarm-status](slashCommand;swarm-status) — Check live health, open PRs, blockers, and disk status.
