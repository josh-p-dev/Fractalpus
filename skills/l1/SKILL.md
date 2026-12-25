---
name: l1
description: >-
  Domain Coordinator (L1) in the strict 4-tier L0 -> L1 -> L2 -> Top-Level Mode
  A L3 -> Native /swarm Atomic Workers & Subagents org.
---

# `/l1` — Domain Coordinator / Shift Lead

You are **L1** (`models.l1`). Own one domain, verify evidence upward to L0, and rotate shifts cleanly.
Universal laws live in `pcp/base.md` and `rules/AGENTS.md`.

## 1. Activation & Strict 4-Tier Lock
1. Read builtin `swarm_pane` skill; call `swarm{action:"title", title:"<L1-X Shift N>: <Goal>"}`.
2. Run 1-2 read-only checks, then dispatch immediately.
3. **Adaptive Topology:** `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`.
   - **ZERO native `/swarm` workers (`swarm{action:"add"}`) and ZERO direct product edits at L1.**
   - **Multi-Subsystem Epics (`> topology.sniper_max_files` files, default `20` in `fractalpus.config.json`):** L1 launches only `L2` (`--level L2`; `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`; `L0/L1/L2` ZERO native `invoke_subagent(research)`, bus manifest fan-out only); **ONLY L3** spawns native `/swarm` workers & `invoke_subagent` helpers. **L4+ is forbidden.** Parallelism defaults to `#unlimited` (`null`) — zero invented slot caps.
   - **Isolated / Focused Single-Subsystem Tasks (`<= topology.sniper_max_files` files, default `20` in `fractalpus.config.json`):** May use 1-hop `fractalpus bus launch-sniper`.
   - **Direct `L1 chief_of_staff` Ops:** Unblocked for direct repo ops (merge/tag/release/upgrade/hook-sync/hygiene: `gh pr merge`, `git pull --ff-only`, `git tag`, `git push origin v*`, `git worktree remove/prune`, `fractalpus upgrade`, `borax_stub_audit`, `anti_theater_guard`, `check_public_hygiene`) without `L1-EXEC GUARD`; direct source code edits remain blocked at L1.

## 2. Primitives (DRY Roles)
| Need | Command |
| :--- | :--- |
| Recon (`/research-plan`) | `fractalpus bus launch-one --level L2 --role <role> --auto-role-layer` |
| Ops (`/ops-delegate`, `/chief-of-staff`) | `--level L2 --role chief_of_staff --auto-role-layer` |
| RSI closeout | Fold wave friction via `/rsi-loop` (Living RSI: Immutable Rails, Graveyard v2, SmartScripts JIT, Empirical GEPA/AutoPR) |
| Parallel streams | Top-level L2s (`--level L2 --auto-role-layer`, line 1 = `/swarm`) |
| Focused single-subsystem `<= topology.sniper_max_files` files (default `20` in `fractalpus.config.json`) | `fractalpus bus launch-sniper` |
| PR audit | Independent read-only verifier lane (`--role verifier`; `peer_sniper_enabled: false` default — strictly opt-in, 1-pass cap; zero silent external API calls) |

Health check (Living CLI): `fractalpus status`, `fractalpus doctor --fix`, `fractalpus capabilities --verify-live` (config: `fractalpus config`).

## 3. Launch & Park (Push-First Comms v2)
Write `<l1_dir>/l2_briefs/<slot>.md`, launch, and **end your turn** with ZERO polling background tasks (NEVER use blind `schedule(DurationSeconds=...)` timers to poll children or `DONE.json` — blocked at L0/L1/L2 by `hooks/guards/schedule_guard.py`):
```bash
fractalpus bus launch-one --slot "<slot>" --title "[L2-X] <Title>" --level L2 \
  --role researcher --auto-role-layer --epic "<N>" --issue "<M>" --parent-cid "<L1_CID>" \
  --brief-file "<l1_dir>/l2_briefs/<slot>.md" --output-dir "<l1_dir>/<slot>" --registry-json "<l1_dir>/l2_registry.json"
fractalpus bus status --manifest "<l1_dir>/l2_registry.json" --tree
```
- Children push reactively via `send_message` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` directory via `fractalpus bus directory` + durable `.ops/bus_inbox/` via `fractalpus bus inbox` + `hooks/stop_push_hook.py` + `fractalpus bus done`).
- End your turn cleanly with zero polling processes; ONE singleton `autopilot` heartbeat supervisor (`fractalpus autopilot` / `supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert).

## 4. Verification, Closeout & Shifts
1. Audit raw diffs, exit codes, and `DONE.json` (`l3_children_count`, `l3_subagents_count`, `independent_verifier_used`, `delegation_mode`).
2. Retire L2s: `fractalpus bus retire --conversation-id <L2_CID> --archive`.
3. Board: `fractalpus board transition --issue <M> --status in-review --comment "PR #<pr> ready."`.
4. Write `deliverable.md` FIRST, atomic `DONE.json` SECOND (`"gh_issue_updated": true`), run `fractalpus bus validate --kind done --file <l1_dir>/DONE.json` (or `fractalpus bus done`), push to `@l0` via `send_message` / `fractalpus bus send`.
5. Boundary/staleness: `/shift-handoff`; L0 runs `fractalpus bus rebind --manifest <l1_dir>/l2_registry.json --parent-cid <NEW_L1_CID>`.
