---
name: gh-board
description: GitHub Epics, native Sub-Issues, labels (level:L0..L3), and ticket transitions via fractalpus board.
---

# `/gh-board` — Epics, Sub-Issues & Tracking

Single source of truth across `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`. Shared rules: `pcp/base.md`, `rules/AGENTS.md`.
- **L0:** Milestones, decision gates (`type:decision`, `status:blocked-decision`).
- **L1:** Epics (`type:epic`, `level:L1`) + native Sub-Issues (`addSubIssue`).
- **L2:** Tickets (`level:L2`, `priority:P0..P2`, `status:ready->in-progress->in-review`).
- **L3 (Mode A):** Inherits parent Epic/Issue (or scoped `level:L3` Sub-Issue); no redundant sub-sub-issues.

## Commands (`fractalpus board`)
```bash
fractalpus board bootstrap                # alias: bootstrap-labels
fractalpus board board                    # executive roll-up
fractalpus board create --title "[EPIC] Storage" --label "type:epic,priority:P0,level:L1,status:ready" --body-file epic.md
fractalpus board create --epic 101 --title "[STORE-1] WAL fence" --label "type:bug,priority:P0,level:L2,status:ready" --body-file t.md
fractalpus board link --epic 101 --issue 102
fractalpus board apply-plan --file plan.json
fractalpus board transition --issue 102 --status in-progress --comment "Claimed <cid>."
fractalpus board transition --issue 102 --status in-review --comment "PR #<pr> (<sha>)."
fractalpus board comment --issue 102 --body "Receipt: ..."
fractalpus board close --issue 102 --comment "Merged PR #<pr> (<sha>)."
```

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
- Never close without a merged PR SHA and verified receipt.
