---
name: exorcise
description: Purge outdated cruft while protecting real safety invariants. (Fractalpus)
autonomic_hooks: ["session_start", "brownfield_detect"]
triggers: ["exorcise", "brownfield-rescue", "compost-cruft", "unhollow"]
cli_verb: "fractalpus exorcise"
---

# [exorcise](slashCommand;exorcise) — Brownfield Repository Audit & Safe Cleanup

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run exorcise-fast`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Audit any existing repository (Python, Blood, JS/TS, Rust, Go) to separate real engineering/safety invariants from stale AI-generated rules, dead caps, or unused scaffolding — always archiving originals safely before changing anything.

## 0. Live Repo & Learned Preferences Inspection First + Adaptive Interview

> **Zero Static Menus Rule:** Inspect the repository's actual instruction docs, language stack, cruft signals, and `.ops/skill_prefs.json` first, then ask only the high-signal questions needed to calibrate the audit.

1. Check saved preferences (`.ops/skill_prefs.json`) and parse any natural-language request:
   ```bash
   fractalpus skill-config get exorcise --repo-root . --json
   fractalpus skill-config parse-nl exorcise --prompt "<user text>" --repo-root . --json
   ```
2. Run the emergent adaptive interview via `fractalpus.skill_prefs.emergent_interview` and `fractalpus.skill_prefs.preference_learner`:
   - Call `inspect_project_context` to gather live repo stack, instruction files (`CLAUDE.md`, `.cursorrules`, `GEMINI.md`, `AGENTS.md`), oversized modules, and `.ops/exorcism/` state.
   - Call `generate_emergent_interview` and `render_ask_question_payload`, presenting choices via native `ask_question` with `(Recommended)` defaults derived from live repo signals and learned preferences.
   - Call `build_parameterized_execution_spec` to lock audit scope, intensity, and archive strategy.
3. Persist choices durably:
   ```bash
   fractalpus skill-config set exorcise --scope repo --mark-onboarded --set key=value
   ```

## Core Safety Rules

- **Plain English by Default:** Present audit findings, protected rules, and cleanup plans in crisp, plain human English without leaking internal jargon.
- **Bucket A (`KEEP_REAL_INVARIANT`) — Protected:** Real security, authentication, secret redaction, capture privacy (`.ops/captures/` outside git), banned-model policy, and data-integrity rules. It is fail-closed — never deleted automatically.
- **Bucket B (`CHALLENGE_SUSPECT_DEMON`) — Review With Human:** Unnecessary rules, invented caps (`HARD_CAP_*`, `MAX_WORKERS`), shadow-mode leftovers, and test theater flagged with exact `file:line` citations.
- **Bucket C (`DISJOINT_RESCUE_PLAN`) — Safe Cleanup Plan:** Disjoint, parallelizable follow-up edits with clear verification steps.
- **Archive Before Pruning:** Every edit made during cleanup first saves byte-for-byte originals plus a SHA-256 manifest under `.ops/exorcism_archive/<timestamp>/`, and rolls back automatically if any Bucket A invariant is lost.
- **No Blind Deletion:** Unused code (`invoked == 0`) is treated as an integration candidate to evaluate first — never deleted automatically.

## Workflow (Dry-Run & Fail-Closed Consent Gate)

### 1. Recover Original Goals First (Optional)
Run [plan](slashCommand;plan) first if this repository has prior agent rules or prompt history so cleanup decisions stay anchored to original project goals.

### 2. Harvest Facts & Inspect Code Structure (Dry-Run)
```bash
fractalpus exorcise --repo . --harvest --json-out .ops/exorcism/evidence_packet.json --council-manifest-out .ops/exorcism/council_manifest.json
fractalpus architect scan . --json
fractalpus architect cones . --json
fractalpus octopus-census --live --json
fractalpus lifecycle-audit scan --json
python -B -m fractalpus.anti_sandbag_auditor --repo . --strict --json
```

### 3. Review Findings With Parallel Blind Reviewers (4-System Org Interop)
```bash
fractalpus bus launch --manifest .ops/exorcism/council_manifest.json --parent-cid <CID>
# Wait reactively for completion messages (no polling loops)
fractalpus bus retire --manifest .ops/exorcism/council_manifest.json --archive
fractalpus exorcise --repo . --council-verdicts .ops/exorcism/council_verdicts.json --report-out EXORCISM_REPORT.md
```

### 4. Confirm With the Human (Standing-Authority Fast Path vs. 5 Hard Immutable Walls)
In standing-authority repos, proceed directly with approved engineering plans, Bucket B cap removals, local upgrades, and releases without timid stop-and-ask consent gates. Pause ONLY on the **5 Hard Immutable Walls** (secrets/credentials, destructive external/prod mutations, unapproved external billable spend, login/MFA/CAPTCHA/payments, external public posts/messages) and the **Stage B `#5610` visual gate**. Present `EXORCISM_REPORT.md` showing:
1. Protected **Bucket A** rules that stay untouched.
2. Specific **Bucket B** candidates with `file:line` references applied or pending review.
3. Proposed **Bucket C** follow-up cleanup lanes.

### 5. Archive Safely & Apply Approved Cleanups
Cleanup fails closed (exit `2`) unless explicit confirmation is passed:
```bash
fractalpus exorcise --repo . --council-verdicts .ops/exorcism/council_verdicts.json --apply-compost --confirmed-id <judgment-id> --report-out EXORCISM_REPORT.md
# Or when every Bucket B candidate has been explicitly approved:
fractalpus exorcise --repo . --council-verdicts .ops/exorcism/council_verdicts.json --apply-compost --yes-all-bucket-b --report-out EXORCISM_REPORT.md
```

### 6. Execute Follow-Up Cleanup Lanes
Launch approved disjoint cleanup work via `fractalpus bus launch` (or SmartScripts) and verify with targeted tests and `python -B -m fractalpus.anti_sandbag_auditor --repo . --strict`.

## Advanced / Power-User Options
- **Modularization Dry-Run Plan:** `fractalpus exorcise --repo . --modularize --dry-run --json` (`--modularize-top-n N`, `--modularize-target <path>`).
- **Optional Live Hosted Jev Pass:** Add `--live-jev --jev-model jev-1.16.0 --receipts-path .ops/exorcism/jev_receipts.jsonl` when generating `EXORCISM_REPORT.md`.

## 1-Tap Contextual Handoffs
- [plan](slashCommand;plan) — Anchor cleanup decisions against repo intent and turn Bucket C into a roadmap.
- [anti-monkey-paw](slashCommand;anti-monkey-paw) — Deep-audit suspect test theater or silent mocks flagged in Bucket B.
- [megaswarm](slashCommand;megaswarm) — Execute approved disjoint Bucket C cleanup lanes in parallel.
- [swarm-status](slashCommand;swarm-status) — Check active cleanup PRs, branches, and verification state.
- [feedback](slashCommand;feedback) — Report exorcise accuracy or workflow suggestions.
