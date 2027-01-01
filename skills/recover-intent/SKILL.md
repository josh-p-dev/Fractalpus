---
name: recover-intent
description: Harvest repo-scoped prompt history and compare it against live code to recover. Original project goals, gaps, and repeated friction points — tailored via emergent_interview and ask_question. (Fractalpus)
autonomic_hooks: ["session_start", "brownfield_detect", "pre_dispatch"]
triggers: ["recover-intent", "brownfield", "prompt-archaeology", "intent-audit"]
cli_verb: "fractalpus recover-intent"
disable-slash-command: true
---

# `recover-intent` — Recover Original Project Goals

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [plan](slashCommand;plan) instead. Kept for hook and agent references.

Mine repo-scoped prompt history from local coding tools (Antigravity, Claude Code, Codex CLI) and check it against live wired code to find dropped goals, stubbed features, and recurring friction — while keeping raw prompts strictly private and local.

## 0. Context Inspection, Emergent Interview & Durable Preferences

> **Zero Static Menus Rule:** Never present a static audit menu. Inspect the live repository and local history signals first, then ask only the high-signal questions needed to scope the recovery run.

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get recover-intent --repo-root . --json
   fractalpus skill-config parse-nl recover-intent --prompt "<user text>" --repo-root . --json
   ```
2. Run the emergent adaptive interview via `fractalpus/skill_prefs/emergent_interview.py`:
   - Call `inspect_project_context` to detect live repo topology, existing `.ops/intent_archaeology/` artifacts, git history, and prior agent rule files.
   - On first run (`onboarded == false`), when scope or depth is ambiguous, or when the user asks to reconfigure, call `generate_emergent_interview` with the inspected context to produce only the relevant questions (for example: local coding tool sources vs. docs/git-only, detect-only vs. full audit + gap report vs. audit + execution plan).
   - Call `render_ask_question_payload` and present the choices via native `ask_question` (with `"Other"` write-in support).
   - Call `build_parameterized_execution_spec` to freeze the selected harvest and audit parameters into an executable spec.
3. Persist choices durably:
   ```bash
   fractalpus skill-config set recover-intent --scope repo --mark-onboarded --set key=value
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## Safety & Privacy Rules

1. **Plain English by Default:** Present recovered goals, gaps, and recurring friction in crisp, friendly, plain human English. Never leak internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) in user replies unless the user explicitly asks for verbose or debug details.
2. **Local Private Storage Only:** Raw prompt history lives exclusively in `.ops/intent_archaeology/`, excluded via `.git/info/exclude` (never dirtying tracked `.gitignore`). `git check-ignore -q .ops/intent_archaeology/prompts_corpus.jsonl` must pass before any raw write.
3. **Pre-Storage Scrubbing:** API keys, tokens, PEM blocks, passwords, and home-directory paths are scrubbed before storage.
4. **Public Airgap Gate:** `verify_public_plan_airgap` must pass before emitting shareable plans, opening PRs, or creating GitHub issues — zero raw prompts, secrets, or local paths leave the machine.
5. **Full Coverage:** Reads the full repo-scoped corpus (`records_read == total_records`, `truncated_bytes == 0`) with no arbitrary slicing or skimming.
6. **Code Truth Over Prose:** Every verdict requires concrete `file:line` or test/live evidence — never rely on README claims or mock-only tests alone.

## Workflow

### 1. Check for Unmined Repo History

```bash
fractalpus recover-intent detect --repo-root . --json
```

### 2. Harvest Repo-Scoped History

```bash
fractalpus recover-intent harvest --repo-root . --sources auto --json
```

Confirm in the JSON output that `airgap_lock.git_check_ignore_passed == true`, `truncated_bytes == 0`, and unrelated repos were skipped.

### 3. Audit Against Live Code

```bash
fractalpus recover-intent audit --repo-root . --mode auto --parent-cid <CID> --json
```

In multi-agent mode, launch the generated read-only verifier manifest (one pass reads the full corpus; the second verifies claims against live code):

```bash
fractalpus bus launch --manifest .ops/intent_archaeology/MANIFEST_RECOVER_INTENT_DYAD.json --parent-cid <CID>
```

Each item is classified with exact `file:line` evidence as:
- `REALIZED_LIVE` — wired and working in live code.
- `HOLLOWED_OUT` — stubbed, dead-wired, mocked, or silently capped.
- `DROPPED` — requested in history, missing from the codebase.
- `REPEATED_FRICTION` — recurring failure or correction loop worth fixing permanently.

When OpenRouter is configured, `--mode s2` (or `--mode auto`) uses `deepseek/deepseek-v4.1-flash-1214:floor` with `provider.sort="price"` and no artificial `max_tokens` cap. Subtle ambiguities can also use hosted `jev-1.16.0` (paid HTTPS API, never local-only).

### 4. Review the Gap Report

Share `.ops/intent_archaeology/INTENT_GAP_REPORT.md` covering:
- Prompt coverage receipt (`records_read == total_records`, airgap lock status)
- Top repeated friction points
- Realized vs. hollowed vs. dropped items with `file:line` citations
- Previously rejected approaches (so they are not re-proposed)
- Ready-to-run execution plan once confirmed

### 5. Turn Findings Into a Safe Plan & Run

```bash
fractalpus epistemic tablets --json
fractalpus recover-intent plan --repo-root . --audit-json .ops/intent_archaeology/audit_report.json --parent-cid <CID> --json
```

Planning runs the public airgap gate before writing `.ops/intent_archaeology/ACTION_PLAN.json` and `.ops/intent_archaeology/MANIFEST_EXECUTION_WAVE.json`. Once confirmed:

- **Inspect reusable workflows for repeated friction:**
  ```bash
  fractalpus smartscripts list --json
  ```
- **Execute disjoint lanes:**
  ```bash
  fractalpus recover-intent run --repo-root . --audit-json .ops/intent_archaeology/audit_report.json --parent-cid <CID> --execute --json
  ```
- **Verify live behavior:** Use [ghost-hands](slashCommand;ghost-hands) for interactive UI/browser flows (captures stay private under `.ops/captures/`), run `fractalpus deliverable-qa verify` when sealing deliverables, and re-run `fractalpus recover-intent audit` to confirm targeted gaps are now `REALIZED_LIVE`.

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the gap report using native auto-invoke syntax:
- [exorcise](slashCommand;exorcise) — Audit stale rules, invented caps, and dead scaffolding surfaced alongside the recovered intent.
- [plan](slashCommand;plan) — Convert confirmed `DROPPED` and `HOLLOWED_OUT` gaps into a frozen, disjoint GitHub Epic & Sub-Issue roadmap.
- [megaswarm](slashCommand;megaswarm) — Launch parallel disjoint lanes immediately to close the highest-leverage gaps.
- [anti-monkey-paw](slashCommand;anti-monkey-paw) — Verify that `HOLLOWED_OUT` items aren't masked by reward-hacking or silent mocks.
- [ghost-hands](slashCommand;ghost-hands) — Run live browser or desktop verification on recovered interactive user flows.

## Advanced / Power-User Options
- **Synthesis Model Routing:** When OpenRouter is configured, `--mode s2` (or `--mode auto`) uses `deepseek/deepseek-v4.1-flash-1214:floor` with `provider.sort="price"` and no artificial `max_tokens` cap. Subtle ambiguities can also use hosted `jev-1.16.0` (paid HTTPS API, never local-only).
- **Epistemic Tablets & SmartScripts:** Run `fractalpus epistemic tablets --json` to inspect distilled project tablets, or `fractalpus smartscripts list --json` to map repeated friction points onto reusable workflows.
