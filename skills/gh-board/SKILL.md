---
name: gh-board
description: Manage Jira-style GitHub Epics, native Sub-Issues, priority/status/level labels (level:L0..L3), and multi-swarm ticket transitions via fractalpus board. Activate when planning a wave, claiming an L1 Epic or L2/L3 Ticket, rotating shifts, or reporting executive backlog status.
---

# `/gh-board` — Jira-Style GitHub Epics, Sub-Issues & Swarm Tracking

Every mission in a **Fractalpus** organization is tracked in GitHub Issues so humans and shifts share one durable source of truth across the full **4-tier hierarchy (`L0 -> L1 -> L2 -> L3 -> Atomic Subagents`)**:
- **L0** owns Milestones, Board Decision Gates (`type:decision`, `status:blocked-decision`), and cross-Epic prioritization.
- **L1 Coordinators** own an **Epic** (`type:epic`, `level:L1`) with native GitHub Sub-Issues (`addSubIssue`) rendering live completion bars (`3 / 5`).
- **L2 Conversations & PRs** own an atomic **Ticket** (`level:L2`, `priority:P0..P2`, `status:ready -> status:in-progress -> status:in-review`) with verified `file:line` context, non-overlapping file ownership, and testable acceptance criteria.
- **L3 Scoped Execution Leads** (`level:L3`) inherit their parent L2's Epic/Issue binding (or hold a scoped `level:L3` Sub-Issue) and coordinate atomic subagents for strictly disjoint slices without minting redundant sub-sub-issues.

## Core Commands (`fractalpus board`)

1. **Bootstrap Jira Labels on a Repo (Idempotent, Run During `/init-org`):**
   ```bash
   fractalpus board bootstrap
   ```
   *(Alias: `fractalpus board bootstrap-labels`.)*
2. **View High-SNR Executive Backlog Roll-Up:**
   ```bash
   fractalpus board board
   ```
3. **Create an Epic or Linked Child Ticket (`--epic <N>` wires native GitHub `addSubIssue`):**
   ```bash
   fractalpus board create --title "[EPIC] Core Storage Cutover" --label "type:epic,priority:P0,level:L1,status:ready" --body-file epic.md
   fractalpus board create --epic 101 --title "[STORE-1] Atomic WAL fsync fence" --label "type:bug,priority:P0,level:L2,status:ready" --body-file ticket.md
   ```
   Or batch-create Epics, native Sub-Issues, labels, and status transitions declaratively:
   ```bash
   fractalpus board apply-plan --file plan.json
   ```
4. **Spawn & Manage `L1` / `L2` / `L3` Shifts Bound to Their Epic & Ticket (Survives Compaction via `/pcp`!):**
   Pass `--epic <N> --issue <M>` to `fractalpus bus launch-one` (including `--level L3 --role <role> --auto-role-layer` for L3 Mode A leads, or `"epic_issue"` / `"ticket_issue"` in a manifest) so the active GitHub Epic and Ticket are automatically embedded inside the shift's Post-Compaction Prompt (`PCP`) card:
   ```bash
   fractalpus bus launch-one --slot <slot> --title "<title>" --level L3 --role builder --auto-role-layer --epic 101 --issue 102 --brief-file brief.md --output-dir <dir>
   fractalpus bus status --manifest <manifest> --tree
   fractalpus bus rebind --manifest <manifest> --parent-cid <new_cid>
   fractalpus bus retire --conversation-id <cid> --archive
   ```
5. **Transition or Close Ticket on Claim, PR Open, Merge, or Shift Handoff:**
   ```bash
   fractalpus board transition --issue 102 --status in-progress --comment "Claimed by shift <conversation_id>."
   fractalpus board transition --issue 102 --status in-review --comment "PR #<pr> (<head_sha>) opened; tests green."
   fractalpus board comment --issue 102 --body "Verification receipt: ..."
   fractalpus board close --issue 102 --comment "Merged in PR #<pr> (<merge_sha>); verified on main."
   ```

## Hard Mechanical Discipline (`fractalpus bus` + `fractalpus board`)
- **Pre-Launch Gate:** When `github.repo` is configured in `fractalpus.config.json` / `.ops/fractalpus.json` (and `github.enforce_issue_binding` is `true`), `fractalpus bus launch` / `launch-one` blocks L1/L2/L3 launches lacking `--epic` and `--issue` unless `--no-gh-issue` is explicitly set for repo-meta chores.
- **Pre-Closeout Gate:** `fractalpus bus validate --kind done --file <DONE.json>` rejects `DONE.json` unless `"gh_issue_updated": true` is set (plus SHA citation when a PR was opened) whenever the shift's `pcp_card.json` binds an Epic or Ticket.
- **Peer-Swarm Anti-Hogging & Anti-Poaching Gate (Opt-In `github.peer_swarms`):** When `github.peer_swarms` is non-empty in config, `fractalpus board board` highlights peer-swarm lanes (`owner:<peer>`) and flags any deficit below `min_ready_feature_tickets`. `fractalpus bus` blocks poaching `owner:<peer>` tickets and blocks local launches when a peer swarm's ready feature queue drops below the configured threshold.
- Never mark an issue closed without a merged PR SHA and verified test receipt.
