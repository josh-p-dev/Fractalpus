---
name: gh-portal
description: Composable 3-gear GitHub Issues & Mega-Epics organ (Blood S0 scrubber/validator + Jev 1.16 S1 dedup/atomicity + DeepSeek V4.1-1214 S2 planner).
---

# `/gh-portal` — Composable GitHub Issues & Mega-Epics Organ

Pipe wave friction, agent notes, or structured plans straight into `fractalpus gh-portal` with fail-closed secret/path scrubbing, duplicate screening, and `--dry-run` safety.

## 3-Gear Architecture
- **Gear 0 (Blood / Stdlib S0 — `$0`, fail-closed):** `scrub_issue_payload` strips secrets (`sk-`, `AIza`, `ghp_`, `github_pat_`, `xox`, `Bearer `) and Windows/macOS/Linux user-home paths; `compute_dedup_candidates` narrows open issues via token-Jaccard + exact title; `validate_mega_epic_plan` enforces schema, zero duplicate titles, disjoint file ownership, and allowlisted labels.
- **Gear 1 (Jev 1.16.0 S1 — fail-open):** Single-request `Noul` fan-out for duplicate screening + cyclically-permuted `Choice` priority (`p0`/`p1`/`p2`) and `Noul` atomicity scoring.
- **Gear 2A (DeepSeek V4.1-1214 S2 — fail-open):** `plan_mega_epic` turns messy intent into a validated `MegaEpicPlanV1` JSON (with deterministic S0 fallback when `OPENROUTER_API_KEY` is unset).

## Pipeable CLI Examples

```bash
# 1. Plan a Mega-Epic from stdin and preview minting with --dry-run
echo "Harden CI cache keys and split flaky integration tests" \
  | fractalpus gh-portal plan --input - --json \
  | fractalpus gh-portal mint-epic --input - --dry-run --json

# 2. Screen a candidate issue for duplicates, priority, and atomicity
fractalpus gh-portal screen \
  --title "Fix race in merge train lock" \
  --body "Adds atomic lockfile check and unit tests." \
  --repo owner/repo --json

# 3. File a single scrubbed issue linked to an epic (dry-run first!)
fractalpus gh-portal file-issue \
  --title "Add S0 secret scrubber" \
  --body "Strips tokens before GitHub API calls." \
  --epic 42 --dry-run --json
```

## Safety Rails
- Always run `--dry-run --json` first in SmartScripts or automated pipelines to inspect scrubbed payloads and argv before mutating GitHub.
- Never bypass `validate_mega_epic_plan` or `scrub_issue_payload`.
