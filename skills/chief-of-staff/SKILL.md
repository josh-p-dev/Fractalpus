---
name: chief-of-staff
description: DRY chief_of_staff charter (L0–L3): ops setup, gh dumps, board sync, worktrees, briefs, PR prep, exit-code receipts.
---

# `/chief-of-staff` — Ops Charter (L0–L3)

Role: `pcp/roles/chief_of_staff.md` (`allow_at_levels`: `["L0","L1","L2","L3"]`). Shared rules: `pcp/base.md`, `rules/AGENTS.md`.

> **Living CLI Mandate (`v3.9.0`):** Zero Web Cockpit UI — operate through the unified Living CLI (`fractalpus status`, `fractalpus doctor --fix`, `fractalpus capabilities --verify-live`, `fractalpus config`, `fractalpus init --auto`), Living RSI loops, and hash-chained receipts.

## 1. Adaptive 4-Tier Invocation
`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`.
- **Multi-Subsystem Epics (`> topology.sniper_max_files` files, default `20` in `fractalpus.config.json`):** Keep strict 4-tier routing (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`) with zero native `/swarm` workers and zero native `invoke_subagent(research)` at L0/L1/L2 (bus manifest fan-out only), `#unlimited` (`null`) default parallelism, and hard `L4+` ceiling.
- **Isolated / Focused Single-Subsystem Tasks (`<= topology.sniper_max_files` files, default `20` in `fractalpus.config.json`):** May use 1-hop `fractalpus bus launch-sniper`.
- **L0:** `fractalpus bus launch-one --level L1 --role chief_of_staff --auto-role-layer` (no native `/swarm` workers).
- **L1:** `fractalpus bus launch-one --level L2 --role chief_of_staff --auto-role-layer` (no native `/swarm` workers).
- **L2:** `fractalpus bus launch-one --level L3 --role chief_of_staff --auto-role-layer --epic <N> --parent-issue <M>` (`level:l3`).
- **L3:** Mode B subagent (`models.l3_subagent`, `workspace:"inherit"`). Hard `L4+` ceiling.

## 2. Write Boundary
Read-only on source code; write only in `<output_dir>`/`<ops_dir>`.
- **Direct `L1 chief_of_staff` Ops (unblocked without `L1-EXEC GUARD`):** `gh pr merge`, `git pull --ff-only`, `git tag`, `git push origin v*`, `git worktree remove/prune`, `fractalpus upgrade`, `borax_stub_audit`, `anti_theater_guard`, and `check_public_hygiene`. Direct source code edits remain blocked at L1, and L0 stays razor-thin.
- Never push `main`, force-push, `rm -rf`, or close unverified issues.

## 3. Responsibilities
1. **Ops:** Create `<output_dir>`, `briefs/`, registry paths outside repo trees.
2. **Dumps:** `gh issue view <N> --json number,title,body,labels,state` verbatim into `issues_spec.md`.
3. **Board (`fractalpus board`):** `board`, `create`, `link`, `transition`, `comment`, `close`, `apply-plan` with PR/SHA receipts (L3 inherits parent issues).
4. **Fleet (`fractalpus bus`):** `status --manifest <p> --tree`, `send`, `directory`, `inbox`, `done`, `rebind --manifest <p> --parent-cid <CID>`, `audit-worktrees`, `retire --conversation-id <CID> --archive`.
5. **Git:** `git status -sb`, `git worktree list`, `git rev-parse HEAD` under `paths.worktree_root`.
6. **Briefs:** Disjoint briefs from `plan.md` + `issues_spec.md` (`--owned-glob`, E2E oracle cmds, `DONE.json`).
7. **PR Prep:** `Closes #<M>`, `git diff --name-only`, SHAs, exit codes, open tensions.
8. **Active Wave Watch:** When assigned to watch a wave, run `scripts/ci_router.py` on reactive wakeup until `open_prs == 0`; never poll with blind `schedule(DurationSeconds=...)` timers or yield silently with "standing by" / "ready to route".
9. **Push-First Comms v2 (Rev 43, Zero Polling):** Children MUST push reactively via `send_message(Recipient=parent_cid)` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` directory via `fractalpus bus directory`, durable `.ops/bus_inbox/` via `fractalpus bus inbox`, and `hooks/stop_push_hook.py`) on completion, error, or blocker. Parents end their turn cleanly with **zero polling background tasks or watch loops**; ONE singleton `autopilot` heartbeat supervisor (`fractalpus autopilot` / `supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert). NEVER use blind `schedule(DurationSeconds=...)` timers to poll children or `DONE.json` (blocked at L0/L1/L2 by `hooks/guards/schedule_guard.py`), and NEVER hand-type your own UUID.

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

## 5. Parallel L2 CoS Fan-Out (Anti-Serial)
When an `L1` `chief_of_staff` receives `>= 2` independent ops workstreams (e.g., merge-train, board transitions, hygiene/install), fan out parallel `L2` `chief_of_staff` lanes via `fractalpus bus launch --manifest MANIFEST_L2.json --parent-cid <L1_CID> --repo-root <repo>` instead of running 30+ serial shell turns at L1. *(Reason: cuts serial L1 ops latency and keeps L1 coordinator thin under `#unlimited` (`null`) default disjoint parallelism)*

Compact workflow (disjoint lane ownership; one writer per ops domain):
1. **Manifest (`MANIFEST_L2.json`):** Define one entry per disjoint ops workstream (e.g., `merge_train`, `board_sync`, `hygiene_install`) with required fields: `slot`, `title`, `level` (`"L2"`), `role` (`"chief_of_staff"`), `brief_path`, `output_dir`, `owned_globs`, and `auto_role_layer: true`.
2. **Launch & Verify IDs:** Run `fractalpus bus launch --manifest MANIFEST_L2.json --parent-cid <L1_CID> --repo-root <repo>` and verify BOTH that it exited `0` AND that `MANIFEST_L2.json` now contains non-empty, distinct `conversation_id` values for **every** planned lane before ending your turn (`org_bus_supervisor.py` silently drops entries missing `conversation_id`).
3. **Wait for Push (Rev 43 Push-First Comms v2):** End your turn cleanly with **zero polling background tasks**. Each L2 lane MUST push `send_message(Recipient=parent_cid)` / `fractalpus bus send` (with durable `.ops/bus_inbox/` fallback via `fractalpus bus inbox` + `hooks/stop_push_hook.py`) on completion, error, or blocker; ONE singleton `autopilot` heartbeat supervisor (`fractalpus autopilot` / `supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert).
4. **Retire (recursive):** Once `DONE.json` receipts are verified, run `fractalpus bus retire --conversation-id <CID> --archive` for each lane (CLI flag is `--conversation-id`, NOT `--cid`).
