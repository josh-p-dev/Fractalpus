---
name: gh-board
description: GitHub Epics, native Sub-Issues, labels (level:L0..L3). And ticket transitions via fractalpus board. (Fractalpus)
disable-slash-command: true
---

# `[gh-board](slashCommand;gh-board)` — Epics, Sub-Issues & Portfolio Tracking

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Single source of truth across `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native [swarm](slashCommand;swarm) Atomic Workers & Subagents` (plus 1-hop `fractalpus bus launch-sniper` for isolated single-subsystem or safe disjoint fixes). Shared rules: `pcp/base.md`, `rules/AGENTS.md`.
- **L0:** Milestones, decision gates (`type:decision`, `status:blocked-decision`), and portfolio Mega-Epics (`type:mega-epic`).
- **L1:** Epics (`type:epic`, `level:L1`) + native Sub-Issues (`addSubIssue`).
- **L2:** Tickets (`level:L2`, `priority:P0..P2`, `status:ready->in-progress->in-review`).
- **L3 (Mode A):** Inherits parent Epic/Issue (or scoped `level:L3` Sub-Issue); no redundant sub-sub-issues.

## Holistic Cross-Organism Composition
- **3-Gear Scrubbed Intake (`[gh-portal](slashCommand;gh-portal)`):** Never hand-author un-scrubbed bulk tickets. Pipe raw wave friction or sanitized `[recover-intent](slashCommand;recover-intent)` blueprints through `fractalpus gh-portal plan` (Blood S0 scrubber + hosted `jev-1.16.0` S1 dedup/atomicity + uncapped OpenRouter `:floor` S2 planner) and `fractalpus gh-portal mint-epic --dry-run --json` before mutating GitHub.
- **Disjoint AST Slicing (`fractalpus architect cones` + `wave_compile`):** Verify zero overlapping AST symbol cones across sibling sub-issues before launching `#unlimited` parallel lanes (governed strictly by AST disjointness and hardware/429 backpressure — never invented `MAX_WORKERS` or slot caps).
- **Autonomic Brain — Zero Babysitting (Rev 82) & Sharded `@cos-1..@cos-N` Merge-Train Closeout (`fractalpus ship-sharded`):** `fractalpus autopilot` + sharded `@cos-1..@cos-N` lanes autonomically route `#pr-ready` events across exclusive PR leases (`fractalpus ship-sharded route --pr <N> --json`), run shard verification (`fractalpus ship-sharded verify --pr <N> --shard @cos-1 --execute --json`), transition issues (`ready -> in-progress -> in-review -> closed` with verified PR URLs + exact head SHAs), and surface drift via `.ops/board_audit_cache.json` with zero manual babysitting.

## Portfolio Memory (`type:mega-epic`)
- **Container labels:** `CONTAINER_ISSUE_LABELS` (`type:epic`, `type:mega-epic`) are treated as container issues across board roll-ups, parent enrichment, and drift checks (case-insensitive).
- **Non-clobbering linking:** `addSubIssue` defaults to `replace_parent=False`; linking a child already attached to a different parent errors instead of silently re-parenting unless `--replace-parent` is passed. Linking to the same parent is idempotent.
- **GraphQL pagination:** `_fetch_audit_data` calls `gh issue list --limit 200` first, then switches to cursor-paginated GraphQL queries (`fetch_paginated_issues` / `fetch_paginated_subissues`) when `len(issues) >= 200` or `use_cursor_pagination=True` (with graceful fallback to `gh issue list` if GraphQL fails).
- **Maturity ladder (Honesty Ladder parity):** `CAPABILITY_MATURITY_STAGES` tracks `PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT`. `parse_maturity_stage` reads `Maturity: <STAGE>` or `<!-- fractalpus:maturity stage=<STAGE> -->`. Never conflate `UNIT_VERIFIED` with `LIVE_VERIFIED` or `ADOPTED`.
- **Living Issue Forms & SmartScripts (DRY contract):** Use the canonical forms in `.github/ISSUE_TEMPLATE/` as the single source of truth for issue structure and pair board operations with the 4 `$0` SmartScripts (`fractalpus smartscripts run <name>`): `living-issue-author` (drafting), `living-issue-auditor` (drift/rubric checks), `living-issue-memory-sync` (syncing verified outcomes to memory), and `living-issue-context-packer` (packing issue context for dispatch). Do not duplicate form YAML or rubric prose here.

## Commands (`fractalpus board` + Sharded CoS)
```bash
fractalpus board bootstrap                # alias: bootstrap-labels
fractalpus board board                    # executive roll-up
fractalpus board create --title "[MEGA] Core" --label "type:mega-epic,priority:P0,level:L0,status:ready" --body-file mega.md
fractalpus board create --title "[EPIC] Storage" --label "type:epic,priority:P0,level:L1,status:ready" --body-file epic.md
fractalpus board create --epic 101 --title "[STORE-1] WAL fence" --label "type:bug,priority:P0,level:L2,status:ready" --body-file t.md
fractalpus board link --epic 101 --issue 102 [--replace-parent]
fractalpus board relate [--repo REPO] --from <N> --to <M> --kind <depends_on|blocks|relates_to|portfolio_child> [--note TEXT] [--link]
fractalpus board apply-plan --file plan.json
fractalpus board transition --issue 102 --status in-progress --comment "Claimed <cid>."
fractalpus board transition --issue 102 --status in-review --comment "PR #<pr> (<sha>)."
fractalpus board comment --issue 102 --body "Receipt: ..."
fractalpus board close --issue 102 --comment "Merged PR #<pr> (<sha>)." [--allow-no-evidence] [--approve-mega-epic-close]

# Disjoint slicing & sharded @cos-1..@cos-N closeout:
fractalpus architect cones --files <path1> <path2> --json
fractalpus ship-sharded status --json
fractalpus ship-sharded route --pr <pr> --json
fractalpus ship-sharded verify --pr <pr> --shard @cos-1 --route-id <rid> --execute --json
```
- **Relations:** `relate` posts a machine-parseable `<!-- fractalpus:relation kind=<kind> target=#<num> -->` marker on `--from`. Pass `--link` with `--kind portfolio_child` to attach the native sub-issue link (`replace_parent=False`).

## Mega-Epic Audit Checks (`mega_epic_*`)
- **Finding kind constants:** `FINDING_KINDS` preserves the 5 base board-drift kinds; `MEGA_EPIC_FINDING_KINDS` defines the 8 `mega_epic_*` checks below; `ALL_FINDING_KINDS = FINDING_KINDS + MEGA_EPIC_FINDING_KINDS`.
- `mega_epic_orphan` (`P1`): Open `type:mega-epic` has zero linked children (`subIssues`, `portfolio_child`, or child `parent.number`).
- `mega_epic_unlinked_epic` (`P1`): When an open `type:mega-epic` exists, an open `type:epic` has no parent mega-epic link.
- `mega_epic_starvation` (`P1`): Open `type:mega-epic` with `>= 1` linked child has zero `status:in-progress`/`status:in-review` children and is older than `stale_hours`.
- `mega_epic_dormant_capability` (`P1`): Open `type:mega-epic` (or child `type:epic`) stuck in `IMPLEMENTED..LIVE_VERIFIED` past `stale_hours`.
- `mega_epic_missing_sections` (`P1`): Open `type:mega-epic` missing a `Strategic Objective`/`North Star` or `Adoption`/`Outcome`/`Success` criteria section.
- `mega_epic_label_mismatch` (`P1`): Open `type:mega-epic` mixed with `type:epic`, non-container types, or leaf levels (`level:L2`, `level:L3`).
- `mega_epic_relation_cycle` (`P0`): Directed cycle in `depends_on`, `blocks`, or `portfolio_child` relations.
- `mega_epic_close_readiness` (`P1`): All children `CLOSED` (ready for strategic-outcome review), or `status:in-review` while children remain `OPEN`.

## Bound Shifts (`fractalpus bus`)
```bash
fractalpus bus launch-one --slot <s> --title "<t>" --level L3 --role builder --auto-role-layer --epic 101 --issue 102 --brief-file b.md --output-dir <d>
fractalpus bus launch-sniper --slot <s> --title "<t>" --issue 102 --brief-file b.md --output-dir <d>
fractalpus bus status --manifest <m> --tree
fractalpus bus rebind --manifest <m> --parent-cid <new_cid>
fractalpus bus retire --conversation-id <cid> --archive
```

## Immutable Safety, Privacy & Verification Gates
- **Strict Public/Private Airlock (Bucket-A Rail):** NEVER leak personal prompts, private vaults, API secrets, host-local user-home paths, or raw Ghost Hands captures (`*.ghost-hands-capture.*`) into GitHub issue titles, bodies, or comments. Scrub all intake through `fractalpus gh-portal` Blood S0 first.
- **Pre-Launch:** `github.enforce_issue_binding: true` blocks unbound L1–L3 launches unless `--no-gh-issue`.
- **Pre-Closeout:** `fractalpus bus validate --kind done --file <DONE.json>` requires `"gh_issue_updated": true` + exact verified PR head SHA (never reuse receipts across PRs or skip explicit repo verification).
- **Peer-Swarm Co-Ownership:** `github.peer_swarms` flags `owner:<peer>` below `min_ready_feature_tickets` and blocks poaching/launches under threshold.
- **Close Evidence Gate:** `cmd_close` validates `--comment` via `validate_close_evidence` requiring a PR URL, `PR #<num>`, commit SHA, or verified receipt keyword. Use `--allow-no-evidence` only for duplicate/meta closes.
- **Mega-Epic Close Guard:** `cmd_close` runs `validate_mega_epic_close`, requiring strategic-outcome evidence (`ADOPTED`, `MEASURED_BENEFIT`, `strategic outcome`, `north star`, or `human-approved`) unless `--approve-mega-epic-close` is passed.

## Board Health
- **Cached Board-Health Check:** `python -B scripts/org_vitals.py --check-board` updates `.ops/board_audit_cache.json` (`board_audit_cache.v1`) and emits `BOARD_STALE_IN_PROGRESS` / `BOARD_MEGA_EPIC_STARVED` alarms. `hooks/session_start.py` reads `.ops/board_audit_cache.json` directly with zero subprocess/network calls.
