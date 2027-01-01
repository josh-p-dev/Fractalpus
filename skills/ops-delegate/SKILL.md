---
name: ops-delegate
description: Razor-thin coordinator delegation offloading bulk/mechanical ops, board sync. Dumps, briefs, and PR prep to chief_of_staff. (Fractalpus)
disable-slash-command: true
---

# `[ops-delegate](slashCommand;ops-delegate)` — Coordinator Delegation to Sharded CoS Pool

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Keep `L0`–`L2` coordinators razor-thin by **autonomously** offloading bulk/mechanical ops (**Rev-82 Autonomic Brain — Zero Babysitting**: trigger CoS delegation, `<180s` self-upgrade, SmartScripts, `reopen_radar`, blind-witness QA handoffs, and BAI closeout automatically without waiting for human slash-command prompts) to the **sharded multi-LLM `chief_of_staff` pool (`@cos-1..@cos-N`, `#unlimited` / zero slot caps)** across `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native [swarm](slashCommand;swarm) Atomic Workers & Subagents`. Shared rules: `pcp/base.md`, `rules/AGENTS.md`, `[chief-of-staff](slashCommand;chief-of-staff)`.

## 1. Delegate vs. Keep
| Delegate (`chief_of_staff` / `@cos-1..@cos-N`) | Keep (`L0`–`L3`) |
| :--- | :--- |
| `fractalpus board` + `fractalpus gh-portal` sync, transitions, zero-leak hygiene | Wave architecture, Epic splits, `[recover-intent](slashCommand;recover-intent)`, `[research-plan](slashCommand;research-plan)` |
| Atomic PR leases (`fractalpus ship-sharded`), `fractalpus ship`, streaming `fractalpus train run` | AST-disjoint `fractalpus architect cones` / `wave_compile` / `reopen_radar` boundaries |
| `<180s` `fractalpus upgrade --local-main --json`, 3x Python/native refresh, stale MCP recycle | Specialist / `a_1 -> a_2` dyad & BAI strategy, conflict arbitration |
| Verbatim `gh issue view` (`issues_spec.md`), ops dirs, `audit-worktrees` / worktree prune | Ship calls, blind-witness `DeliverableQAGate` / `SS-09..SS-11` quality bar |
| `fractalpus bus close-wave` live consolidation (BAI posteriors + `RoleOutcomeEventV1`) | Synthesis, human SNR, Standing Authority alignment, `<400K` rotations |

## 2. Adaptive Level-Matched Launch & Rev-80 Gearing
- **Rev-80 Helium-First Lean Gearing (Zero-Carbon shipped defaults):** `L0` = `gemini-4-neon-xhigh`, `L1` default `gemini-helium-high` (up to `gemini-4-neon-high`), `L2` default `gemini-helium-medium` (ceiling `gemini-4-neon-medium`), `L3` default `gemini-helium-medium` (ceiling `gemini-4-neon-low`), workers/subagents default `gemini-helium-low`.
- **Multi-Subsystem Epics (`> topology.sniper_max_files`, default `20`):** Keep strict 4-tier (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`), zero native `[swarm](slashCommand;swarm)` workers and zero native `invoke_subagent(research)` at L0/L1/L2 (bus manifest fan-out only), `#unlimited` (`null`) default parallelism, and hard `L4+` ceiling.
- **Isolated Single-Subsystem Tasks (`<= topology.sniper_max_files`, default `20`):** May route via 1-hop `fractalpus bus launch-sniper`.
- **Direct `L1 chief_of_staff` Ops:** Unblocked without `L1-EXEC GUARD` (`gh pr merge`, `git pull --ff-only`, `git tag`, `git push origin v*`, `git worktree remove/prune`, `fractalpus upgrade`, `borax_stub_audit`, `anti_theater_guard`, `check_public_hygiene`); source code edits remain blocked at L1 and L0 stays razor-thin.
- **SmartScripts First (`$0`):** Delegate execution of `fractalpus smartscripts run merge-closeout|retire-and-prune|ci-unblock|pre-pr-verify` and compile `>=2x` repeated ops via `fractalpus compose` (composing Blood S0 + hosted `jev-1.16.0` S1 — never local/`$0` + OpenRouter `:floor` S2).

`pcp/roles/chief_of_staff.md` (`allow_at_levels`: `["L0","L1","L2","L3"]`):
- **L0 -> Parallel CoS Shards (`@cos-1..@cos-N`):** Use `fractalpus bus launch --manifest <ops>/MANIFEST_COS.json` for `>=2` shards (never serial launch loops), or `launch-one` for a single shard:
  ```powershell
  fractalpus bus launch-one --slot "l<1|2>_cos" --title "[L<1|2>-CoS] <Epic>" `
    --level <L1|L2> --role chief_of_staff --auto-role-layer --epic <N> --issue <M> `
    --parent-cid "<PARENT_CID>" --brief-file "<ops>/briefs/cos.md" --output-dir "<ops>/cos"
  ```
- **L2 -> Mode A L3:** `--level L3 --role chief_of_staff --auto-role-layer --epic <N> --parent-issue <M>`.
- **L3 -> Mode B Subagent:** `models.l3_subagent`, `workspace:"inherit"`. Hard `L4+` ceiling.

## 3. Pointer Brief
```markdown
[swarm](slashCommand;swarm)
Follow `[chief-of-staff](slashCommand;chief-of-staff)`. Parent: `<PARENT_CID>`.
- Repo: `<owner/repo>` | Epic: `#<N>` | Issue: `#<M>` | Shard: `@cos-<K>`
- Worktree root: `<root>` | Output: `<ops>/cos`
- Tasks: <ship-sharded leases | streaming train run | gh-portal/board | upgrade --local-main | worktree prune | bus close-wave>
- Boundary: Read-only on source code (ops dir only; L1 `chief_of_staff` repo ops unblocked without `L1-EXEC GUARD`).
```

## 4. Push-First Comms v2 (`PUSH, NEVER POLL`), Rebind & `<400K` Continuity
- Children push reactively via `send_message(Recipient=parent_cid)` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` via `fractalpus bus directory`, durable `.ops/bus_inbox/` via `fractalpus bus inbox`, `hooks/stop_push_hook.py`, `fractalpus bus done`).
- Parents end turns cleanly with **ZERO polling background tasks** and **ZERO blind `schedule(DurationSeconds=...)` polling timers** (blocked at L0/L1/L2 by `hooks/guards/schedule_guard.py`); singleton `fractalpus autopilot` / `supervisor-daemon` rescues stalls (`120s` nudge -> `240s` parent alert).
- Rebind live CoS shards across `<400K` shift rotations (`0.32/0.40`, `ShiftCapsuleV1`) and spot-check receipts + Bucket-A rails before merges, closes, or waves:
```powershell
fractalpus bus status --manifest <m> --tree
fractalpus bus rebind --manifest <m> --parent-cid <NEW_CID>
fractalpus bus close-wave --repo-root <repo>
```
