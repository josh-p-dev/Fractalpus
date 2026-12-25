---
name: ops-delegate
description: Razor-thin coordinator delegation offloading bulk/mechanical ops, board sync, dumps, briefs, and PR prep to chief_of_staff.
---

# `/ops-delegate` — Coordinator Delegation

Keep coordinators razor-thin by offloading bulk/mechanical ops to `chief_of_staff` across `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`. Shared rules: `pcp/base.md`, `rules/AGENTS.md`.

## 1. Delegate vs. Keep
| Delegate (`chief_of_staff`) | Keep (`L0`–`L3`) |
| :--- | :--- |
| `fractalpus board` sync, tickets, transitions | Wave architecture, Epic splits |
| Verbatim `gh issue view` (`issues_spec.md`) | Disjoint `plan.md` boundaries |
| Ops dirs, `git status`, `audit-worktrees` | Conflict arbitration & ship calls |
| Disjoint brief drafting | Synthesis & human SNR |
| PR body, SHA rollups, hygiene | Human alignment & rotations |

## 2. Level-Matched Launch (Adaptive 4-Tier)
- **Multi-Subsystem Epics (`> topology.sniper_max_files` files, default `20` in `fractalpus.config.json`):** Keep strict 4-tier (`L0 -> L1 -> L2 -> Mode A L3 -> native /swarm`; `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`), zero native `/swarm` workers and zero native `invoke_subagent(research)` at L0/L1/L2 (bus manifest fan-out only), `#unlimited` (`null`) default parallelism, and hard `L4+` ceiling.
- **Isolated / Focused Single-Subsystem Tasks (`<= topology.sniper_max_files` files, default `20` in `fractalpus.config.json`):** May use 1-hop `fractalpus bus launch-sniper`.
- **Direct `L1 chief_of_staff` Ops:** Unblocked for direct repo ops (merge/tag/release/upgrade/hook-sync/hygiene: `gh pr merge`, `git pull --ff-only`, `git tag`, `git push origin v*`, `git worktree remove/prune`, `fractalpus upgrade`, `borax_stub_audit`, `anti_theater_guard`, `check_public_hygiene`) without `L1-EXEC GUARD`; direct source code edits remain blocked at L1 and L0 stays razor-thin.

`pcp/roles/chief_of_staff.md` (`allow_at_levels`: `["L0","L1","L2","L3"]`):
- **L0->L1** (`fractalpus bus launch-one --level L1 --role chief_of_staff --auto-role-layer`; no native `/swarm` workers) / **L1->L2** (`--level L2 --role chief_of_staff --auto-role-layer`):
  ```powershell
  fractalpus bus launch-one --slot "l<1|2>_cos" --title "[L<1|2>-CoS] <Epic>" `
    --level <L1|L2> --role chief_of_staff --auto-role-layer --epic <N> --issue <M> `
    --parent-cid "<PARENT_CID>" --brief-file "<ops>/briefs/cos.md" --output-dir "<ops>/cos"
  ```
- **L2->Mode A L3** (strict 4-tier; zero native `/swarm` workers at L2):
  ```powershell
  fractalpus bus launch-one --slot "l3_cos" --title "[L3-CoS] <Slice>" `
    --level L3 --role chief_of_staff --auto-role-layer --epic <N> --parent-issue <M> `
    --parent-cid "<L2_CID>" --brief-file "<ops>/briefs/cos.md" --output-dir "<ops>/l3_cos"
  ```
- **L3:** Mode B subagent (`models.l3_subagent`, `workspace:"inherit"`). Hard `L4+` ceiling.

## 3. Pointer Brief (`<=20` lines)
```markdown
/swarm
Follow `/chief-of-staff`. Parent: `<PARENT_CID>`.
- Repo: `<owner/repo>` | Epic: `#<N>` | Issue: `#<M>`
- Worktree root: `<root>` | Output: `<ops>/cos`
- Tasks: <dumps | board | briefs | PR prep>
- Boundary: Read-only on source code (ops dir only; L1 `chief_of_staff` repo ops unblocked without `L1-EXEC GUARD`).
```

## 4. Push-First Comms v2 (Rev 43), Tree & Rebind
Children MUST push reactively via `send_message(Recipient=parent_cid)` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` directory via `fractalpus bus directory`, durable `.ops/bus_inbox/` via `fractalpus bus inbox`, and `hooks/stop_push_hook.py`) on completion, error, or blocker. Parents end their turn cleanly with **zero polling background tasks or watch loops**; ONE singleton `autopilot` heartbeat supervisor (`fractalpus autopilot` / `supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert). NEVER use blind `schedule(DurationSeconds=...)` timers to poll children or `DONE.json` (blocked at L0/L1/L2 by `hooks/guards/schedule_guard.py`).

```powershell
fractalpus bus status --manifest <m> --tree
fractalpus bus rebind --manifest <m> --parent-cid <NEW_CID>
```
Spot-check receipts before merges, closes, or rotations.
