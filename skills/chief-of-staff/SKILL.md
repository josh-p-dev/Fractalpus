---
name: chief-of-staff
description: DRY chief_of_staff charter (L0–L3): ops setup, gh dumps, board sync, worktrees, briefs, PR prep, exit-code receipts.
---

# `/chief-of-staff` — Ops Charter (L0–L3)

Role: `pcp/roles/chief_of_staff.md` (`allow_at_levels`: `["L0","L1","L2","L3"]`). Shared rules: `pcp/base.md`, `rules/AGENTS.md`.

## 1. 4-Tier Invocation
`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`.
- **L0:** `fractalpus bus launch-one --level L1 --role chief_of_staff --auto-role-layer` (no native `/swarm` workers).
- **L1:** `fractalpus bus launch-one --level L2 --role chief_of_staff --auto-role-layer` (no native `/swarm` workers).
- **L2:** `fractalpus bus launch-one --level L3 --role chief_of_staff --auto-role-layer --epic <N> --parent-issue <M>` (`level:l3`).
- **L3:** Mode B subagent (`models.l3_subagent`, `workspace:"inherit"`). Hard `L4+` ceiling.

## 2. Write Boundary
Read-only on tracked repo files; write only in `<output_dir>`/`<ops_dir>`. Never push `main`, force-push, `rm -rf`, or close unverified issues.

## 3. Responsibilities
1. **Ops:** Create `<output_dir>`, `briefs/`, registry paths outside repo trees.
2. **Dumps:** `gh issue view <N> --json number,title,body,labels,state` verbatim into `issues_spec.md`.
3. **Board (`fractalpus board`):** `board`, `create`, `link`, `transition`, `comment`, `close`, `apply-plan` with PR/SHA receipts (L3 inherits parent issues).
4. **Fleet (`fractalpus bus`):** `status --manifest <p> --tree`, `rebind --manifest <p> --parent-cid <CID>`, `audit-worktrees`, `retire --conversation-id <CID> --archive`.
5. **Git:** `git status -sb`, `git worktree list`, `git rev-parse HEAD` under `paths.worktree_root`.
6. **Briefs:** Disjoint briefs from `plan.md` + `issues_spec.md` (`--owned-glob`, test locks, `DONE.json`).
7. **PR Prep:** `Closes #<M>`, `git diff --name-only`, SHAs, exit codes, open tensions.
8. **Active Wave Watch:** When assigned to watch a wave, MUST actively run `scripts/ci_router.py` (or a `60-90s` `schedule` watch loop) until `open_prs == 0`; never yield silently with "standing by" or "ready to route".

## 4. Receipt & Closeout
```markdown
## CoS Receipt — <Wave>
- Ops/Specs: `<path>` (exit `<code>`, `<bytes>`)
- Board: `#<M>` -> `<status>` (exit `<code>`, `<PR/SHA>`)
- Fleet: `status --tree` (exit `<code>`, `<summary>`)
- Worktrees: `<branch>` @ `<sha>` (`clean`|`<dirty>`)
- Blockers: `none` | `<cmd, exit, file:line>`
```
Write `deliverable.md`, then atomic `DONE.json`; run `fractalpus bus validate --kind done --file <output_dir>/DONE.json`; `send_message` parent CID.
