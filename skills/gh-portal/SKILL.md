---
name: gh-portal
description: Composable 3-gear GitHub Issues & Mega-Epics organ (Blood S0 scrubber/validator. + Jev 1.16 S1 dedup/atomicity + DeepSeek V4.1-1214 S2 planner). (Fractalpus)
disable-slash-command: true
---

# `[gh-portal](slashCommand;gh-portal)` — Composable 3-Gear GitHub Issues & Mega-Epics Organ

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Pipe wave friction, sanitized `[recover-intent](slashCommand;recover-intent)` blueprints, `[exorcise](slashCommand;exorcise)` rescue plans, or structured architecture notes straight into `fractalpus gh-portal` with fail-closed public/private airlock scrubbing, calibrated S1 duplicate/atomicity screening, and `--dry-run` preview safety.

## Composable 3-Gear Yin-Yang Architecture
- **Gear 0 (Blood / Stdlib S0 — `$0`, fail-closed):**
  - `scrub_issue_payload`: fail-closed public/private airlock stripping API secrets (`sk-`, `sk-or-v1-`, `AIza`, `ghp_`, `github_pat_`, `xox`, `Bearer `), Windows/macOS/Linux user-home paths (`<USER_HOME>`), and private vault pointers before any GitHub API call.
  - `compute_dedup_candidates`: fast deterministic token-Jaccard + normalized exact-title candidate narrowing against open GitHub issues.
  - `validate_mega_epic_plan`: enforces `MegaEpicPlanV1` schema, zero duplicate titles, strictly disjoint `disjoint_files` ownership, and `SAFE_LABEL_ALLOWLIST`.
- **Gear 1 (Hosted `jev-1.16.0` S1 — `JEV_API_BASE` from `fractalpus.config.json`, fail-open):**
  - `screen_duplicates_jev`: single-request `Noul` fan-out across top candidates (3-outcome `act` / `escalate` / `hold` discipline + `SS-09..SS-11` perturbation awareness).
  - `score_atomicity_and_priority_jev`: cyclically-permuted `Choice` priority (`p0`/`p1`/`p2`, position-bias immune) + `Noul` atomicity scoring.
  - Hosted-Jev honesty: calls Typesafe's hosted HTTPS API with verifiable receipts; fails open to explicit `gear_used="S0_fallback"` when offline or unkeyed.
- **Gear 2A (Embedded S2 — Uncapped OpenRouter `deepseek/deepseek-v4.1-flash-1214:floor`, fail-open):**
  - `plan_mega_epic`: decomposes messy intent or sanitized `[recover-intent](slashCommand;recover-intent)` blueprints into a validated `MegaEpicPlanV1` JSON tree with native sub-issues and disjoint file slices.
  - Uses `deepseek/deepseek-v4.1-flash-1214:floor` (`provider.sort="price"`, **ZERO `max_tokens`**, **ZERO `effort="none"` reasoning caps**, **ZERO artificial `$1`/`$25` USD caps** — never `:nitro`/`sort="throughput"` cost sabotage). Offline deterministic `S0_fallback` is always honestly labeled and never misrepresented as S2 synthesis.

## End-to-End Autonomic Cross-Organism Pipeline (Rev 82 — Zero Babysitting)
`gh-portal` self-triggers across wave friction, CI bottleneck sensors (`ci_bottleneck_sensor`), `[exorcise](slashCommand;exorcise)` rescue plans, and sanitized `[recover-intent](slashCommand;recover-intent)` blueprints so the user never babysits manual ticket grooming:
1. **Sanitized Intake:** Feed `[recover-intent](slashCommand;recover-intent)` sanitized blueprints, `[exorcise](slashCommand;exorcise)` rescue slices, or raw wave friction into `fractalpus gh-portal plan --input - --repo <owner/repo> --json`.
2. **AST Disjointness Check:** Run `fractalpus architect cones` on planned `disjoint_files` to guarantee `#unlimited` conflict-free parallel execution (zero invented `MAX_WORKERS` caps).
3. **Dry-Run Airlock Preview & Mint:** Inspect scrubbed JSON and argv via `fractalpus gh-portal mint-epic --input - --dry-run --json`, then mint live native GitHub Epics & Sub-Issues (`fractalpus board link` semantics, non-clobbering `replace_parent=False`).
4. **Dispatch & Sharded Closeout:** Launch lanes via `fractalpus bus launch --manifest` / `wave_compile` (`fractalpus bus launch-sniper` for isolated `<= 20`-file fixes) and close out through sharded `@cos-1..@cos-N` merge trains (`fractalpus ship-sharded route` / `verify` -> `fractalpus board close`).

## Pipeable CLI Examples

```bash
# 1. Plan a Mega-Epic from stdin (or sanitized [recover-intent](slashCommand;recover-intent) blueprint) & preview minting
cat sanitized_blueprint.md \
  | fractalpus gh-portal plan --input - --repo owner/repo --json \
  | fractalpus gh-portal mint-epic --input - --repo owner/repo --dry-run --json

# 2. Screen a candidate issue for duplicates (Jev S1 Noul), priority (Choice), and atomicity
fractalpus gh-portal screen \
  --title "Fix race in merge train lock" \
  --body "Adds atomic lockfile check and unit tests." \
  --repo owner/repo --json

# 3. File a single scrubbed issue linked to a parent epic (dry-run first!)
fractalpus gh-portal file-issue \
  --title "Add S0 secret scrubber" \
  --body "Strips tokens and local paths before GitHub API calls." \
  --label type:bug --label priority:P1 --label level:L2 --label status:ready \
  --epic 42 --repo owner/repo --dry-run --json

# 4. Verify disjoint AST conflict cones before fanning out minted sub-issues
fractalpus architect cones --files fractalpus/board/gh_portal.py fractalpus/commands/gh_portal_cmd.py --json
```

## Immutable Safety & Public/Private Airlock Rails
- **Living Issue Forms & SmartScripts (DRY contract):** Route minted payloads through the canonical `.github/ISSUE_TEMPLATE/` living forms and invoke `living-issue-author`, `living-issue-auditor`, `living-issue-memory-sync`, and `living-issue-context-packer` (`fractalpus smartscripts run <name>`) rather than duplicating YAML templates or rubric prose inline.
- **Zero Personal/Private Leaks:** Raw personal prompts, local vault files, credentials, and raw Ghost Hands captures (`*.ghost-hands-capture.*`) MUST NEVER cross into public GitHub issues. Only sanitized blueprints and scrubbed engineering specs may enter `gh-portal`.
- **Dry-Run First:** Always run `--dry-run --json` first in SmartScripts (`smartscript.v2`) and automated pipelines to verify scrubbed payloads and exact `gh` argv before mutating GitHub.
- **Fail-Closed Validation:** Never bypass `scrub_issue_payload` or `validate_mega_epic_plan`; never mint overlapping file ownership or unallowlisted labels.
