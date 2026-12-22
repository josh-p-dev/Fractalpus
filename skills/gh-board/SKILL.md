---
name: gh-board
description: GitHub Epics, native Sub-Issues, labels (level:L0..L3), and ticket transitions via fractalpus board.
---

# `/gh-board` — Epics, Sub-Issues & Tracking

Single source of truth across `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`. Shared rules: `pcp/base.md`, `rules/AGENTS.md`.
- **L0:** Milestones, decision gates (`type:decision`, `status:blocked-decision`), and portfolio Mega-Epics (`type:mega-epic`).
- **L1:** Epics (`type:epic`, `level:L1`) + native Sub-Issues (`addSubIssue`).
- **L2:** Tickets (`level:L2`, `priority:P0..P2`, `status:ready->in-progress->in-review`).
- **L3 (Mode A):** Inherits parent Epic/Issue (or scoped `level:L3` Sub-Issue); no redundant sub-sub-issues.

## Portfolio Memory (`type:mega-epic`)
- **Container labels:** `CONTAINER_ISSUE_LABELS` (`type:epic`, `type:mega-epic`) are treated as container issues across board roll-ups, parent enrichment, and drift checks (case-insensitive).
- **Non-clobbering linking:** `addSubIssue` defaults to `replace_parent=False`; linking a child already attached to a different parent errors instead of silently re-parenting unless `--replace-parent` is passed. If already linked to the same parent, it succeeds idempotently.
- **GraphQL pagination:** `_fetch_audit_data` calls `gh issue list --limit 200` first, then automatically switches to cursor-paginated GraphQL queries (`fetch_paginated_issues` and `fetch_paginated_subissues`) when `len(issues) >= 200` or `use_cursor_pagination=True` (with graceful fallback to `gh issue list` if GraphQL fails).
- **Maturity ladder:** `CAPABILITY_MATURITY_STAGES` tracks `PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT`. `parse_maturity_stage` reads `Maturity: <STAGE>` or `<!-- fractalpus:maturity stage=<STAGE> -->` (case-insensitive, normalized to uppercase).

## Commands (`fractalpus board`)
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
```
- **Relations:** `relate` posts a machine-parseable `<!-- fractalpus:relation kind=<kind> target=#<num> -->` comment marker (plus human-readable line) on `--from`. Pass `--link` with `--kind portfolio_child` to also attach the native sub-issue link (non-clobbering, `replace_parent=False`).

## Mega-Epic Audit Checks (`mega_epic_*`)
- **Finding kind constants:** `FINDING_KINDS` preserves the 5 base board-drift kinds; `MEGA_EPIC_FINDING_KINDS` defines the 8 `mega_epic_*` checks below; `ALL_FINDING_KINDS = FINDING_KINDS + MEGA_EPIC_FINDING_KINDS` (all populated in `report["summary"]["by_kind"]`).
- `mega_epic_orphan` (`P1`): Open `type:mega-epic` has zero linked children (no `subIssues`, `portfolio_child` relation, or child `parent.number`).
- `mega_epic_unlinked_epic` (`P1`): When an open `type:mega-epic` exists, an open `type:epic` has no parent mega-epic link or `portfolio_child` / `subIssues` parent.
- `mega_epic_starvation` (`P1`): Open `type:mega-epic` with >=1 linked child, yet zero children are `status:in-progress` or `status:in-review` and the mega-epic has not been updated within `stale_hours`.
- `mega_epic_dormant_capability` (`P1`): Open `type:mega-epic` (or child `type:epic`) declaring a maturity stage in `IMPLEMENTED`, `UNIT_VERIFIED`, `INTEGRATION_VERIFIED`, or `LIVE_VERIFIED` whose last update is older than `stale_hours`.
- `mega_epic_missing_sections` (`P1`): Open `type:mega-epic` whose body is missing a `Strategic Objective` / `North Star` heading or marker, or missing an `Adoption` / `Outcome` / `Success` criteria heading or marker.
- `mega_epic_label_mismatch` (`P1`): Open `type:mega-epic` also has `type:epic`, a non-container type (`type:feature`, `type:bug`, `type:hygiene`, `type:spike`), or a leaf level (`level:L2`, `level:L3`).
- `mega_epic_relation_cycle` (`P0`): Directed cycle in `depends_on`, `blocks`, or `portfolio_child` relations (reported once per cycle on the lowest-numbered issue).
- `mega_epic_close_readiness` (`P1`): Open `type:mega-epic` has >=1 linked child and all children are `CLOSED` (ready for strategic-outcome review), or is `status:in-review` while >=1 linked child is still `OPEN`.

## Bound Shifts (`fractalpus bus`)
```bash
fractalpus bus launch-one --slot <s> --title "<t>" --level L3 --role builder --auto-role-layer --epic 101 --issue 102 --brief-file b.md --output-dir <d>
fractalpus bus status --manifest <m> --tree
fractalpus bus rebind --manifest <m> --parent-cid <new_cid>
fractalpus bus retire --conversation-id <cid> --archive
```

## Gates
- **Pre-Launch:** `github.enforce_issue_binding: true` blocks unbound L1–L3 launches unless `--no-gh-issue`.
- **Pre-Closeout:** `fractalpus bus validate --kind done --file <DONE.json>` requires `"gh_issue_updated": true` (+ PR SHA) when bound.
- **Peer-Swarm:** `github.peer_swarms` flags `owner:<peer>` below `min_ready_feature_tickets` and blocks poaching/launches under threshold.
- **Close Evidence Gate:** `cmd_close` validates `--comment` via `validate_close_evidence` before mutating GitHub, requiring a PR URL, `PR #<num>`, commit SHA, or receipt keyword (`pytest`, `self-test`, `verified`, `receipt`, `merged`). Use `--allow-no-evidence` only for meta/duplicate closes.
- **Mega-Epic Close Guard:** For `type:mega-epic` issues, `cmd_close` also runs `validate_mega_epic_close`, requiring strategic-outcome evidence (`ADOPTED`, `MEASURED_BENEFIT`, `strategic outcome`, `north star`, or `human-approved`) in `--comment` unless `--approve-mega-epic-close` is passed.

## Board Health & Scar Sync
- **Cached Board-Health Check:** `python scripts/org_vitals.py --check-board` updates `.ops/board_audit_cache.json` (`board_audit_cache.v1`) and emits `BOARD_STALE_IN_PROGRESS` / `BOARD_MEGA_EPIC_STARVED` alarms. `hooks/session_start.py` reads `.ops/board_audit_cache.json` directly with zero subprocess/network calls.
- **Astra Failure-to-Gate Scar Sync:** `python scripts/invoke_astra_portable.py --gh-issue <N> [--rsi-epic <M>]` posts a concise structured receipt comment (`verdict`, `effort`, session ID, top findings) to the bound GitHub Issue (auto-detects `ticket_issue` from active shift card; fail-open offline).
