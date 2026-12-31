---
name: exorcise
description: >-
  Audit an existing repository to separate real safety invariants from outdated
  cruft or unnecessary rules, archive safely before pruning, and plan cleanups.
autonomic_hooks: ["session_start", "brownfield_detect"]
triggers: ["exorcise", "brownfield-rescue", "compost-cruft", "unhollow"]
cli_verb: "fractalpus exorcise"
---

# `[exorcise](slashCommand;exorcise)` — Brownfield Repository Audit & Safe Cleanup

Audit any existing repository (Python, Blood, JS/TS, Rust, Go) to separate real engineering/safety invariants from stale AI-generated rules, dead caps, or unused scaffolding — always archiving originals safely before changing anything.

## 0. First-Run Mini-Onboarding & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get exorcise --repo-root . --json
   fractalpus skill-config parse-nl exorcise --prompt "<user text>" --repo-root . --json
   ```
2. On first run (`onboarded == false`), when key choices aren't specified, or when the user asks to reconfigure, run **1–2 crisp rounds** of Antigravity's native **`ask_question`** multiple-choice UI (write-ins supported via Antigravity's built-in `"Other"` option):
   - **Audit intensity:** `(Recommended) Safe audit & Bucket A/B/C report (confirm every cleanup)` | `Hyper-aggressive de-sandbagging (flag all invented caps, mock-tautologies & dead scaffolding)` | `Non-destructive modularization plan only (--modularize --dry-run)`
   - **Archive tag:** `(Recommended) Auto-timestamped archive under .ops/exorcism_archive/` | `Custom archive label (use Other write-in)`
3. Persist choices durably:
   ```bash
   fractalpus skill-config set exorcise --scope repo --mark-onboarded --json-patch '<json>'
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## Core Safety Rules

- **Bucket A (`KEEP_REAL_INVARIANT`) — Protected:** Real security, authentication, secret redaction, capture privacy (`.ops/captures/` outside git), banned-model policy, and data-integrity rules. Fails closed — never deleted automatically.
- **Bucket B (`CHALLENGE_SUSPECT_DEMON`) — Review With Human:** Unnecessary rules, invented caps (`HARD_CAP_*`, `MAX_WORKERS`), shadow-mode leftovers, and test theater flagged with exact `file:line` citations.
- **Bucket C (`DISJOINT_RESCUE_PLAN`) — Safe Cleanup Plan:** Disjoint, parallelizable follow-up edits with clear verification steps.
- **Archive Before Pruning:** Every edit made during cleanup first saves byte-for-byte originals plus a SHA-256 manifest under `.ops/exorcism_archive/<timestamp>/`, and rolls back automatically if any Bucket A invariant is lost.
- **No Blind Deletion:** Unused code (`invoked == 0`) is treated as an integration candidate to evaluate first — never deleted automatically without checking whether it should be wired in or archived.

## Workflow

### 1. Recover Original Goals First (Optional)

Run **`[recover-intent](slashCommand;recover-intent)`** first if this repository has prior agent rules or prompt history (`CLAUDE.md`, `.cursorrules`, `GEMINI.md`), so cleanup decisions stay anchored to original project goals.

### 2. Harvest Facts & Inspect Code Structure

```bash
fractalpus exorcise --repo . --harvest --json-out .ops/exorcism/evidence_packet.json --council-manifest-out .ops/exorcism/council_manifest.json
fractalpus architect scan . --json
fractalpus architect cones . --json
fractalpus octopus-census --live --json
fractalpus lifecycle-audit scan --json
python -B -m fractalpus.anti_sandbag_auditor --repo . --strict --json
```

This collects instruction docs, git history, AST facts, unused-module signals, and potential artificial caps without fabricating a score.

### 3. Review Findings With Parallel Blind Reviewers

Launch the generated review manifest to split Bucket A invariants from Bucket B cleanup candidates with exact `file:line` citations:

```bash
fractalpus bus launch --manifest .ops/exorcism/council_manifest.json --parent-cid <CID>
# Wait reactively for completion messages (no polling loops)
fractalpus bus retire --manifest .ops/exorcism/council_manifest.json --archive
```

Generate the human-readable report:

```bash
fractalpus exorcise --repo . --council-verdicts .ops/exorcism/council_verdicts.json --report-out EXORCISM_REPORT.md
```

(Optional live hosted Jev pass: add `--live-jev --jev-model jev-1.16.0 --receipts-path .ops/exorcism/jev_receipts.jsonl`.)

### 4. Confirm With the Human (Fail-Closed Gate)

Present `EXORCISM_REPORT.md` showing:
1. Protected **Bucket A** rules that stay untouched.
2. Specific **Bucket B** candidates with `file:line` references for approval.
3. Proposed **Bucket C** follow-up cleanup lanes.

### 5. Archive Safely & Apply Approved Cleanups

Cleanup fails closed (exit `2`) unless you pass explicit confirmation:

```bash
fractalpus exorcise --repo . --council-verdicts .ops/exorcism/council_verdicts.json --apply-compost --confirmed-id <judgment-id> --report-out EXORCISM_REPORT.md
# Or when every Bucket B candidate has been explicitly approved:
fractalpus exorcise --repo . --council-verdicts .ops/exorcism/council_verdicts.json --apply-compost --yes-all-bucket-b --report-out EXORCISM_REPORT.md
```

### 6. Execute Follow-Up Cleanup Lanes

Launch approved disjoint cleanup work via `fractalpus bus launch --manifest <rescue_manifest.json> --parent-cid <CID>` (or `fractalpus astra-pool run` for Codex worktrees) and verify with targeted tests and `python -B -m fractalpus.anti_sandbag_auditor --repo . --strict`.

## Optional: Modularization Plan (`--modularize`)

Generate a non-destructive split plan for oversized files (always dry-run here):

```bash
fractalpus exorcise --repo . --modularize --dry-run --json
```

Optional flags: `--modularize-top-n N` (default `3`), `--modularize-target <path>`.
