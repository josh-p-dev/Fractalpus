---
name: chief-of-staff
description: "DRY chief_of_staff charter (L0–L3): ops setup, gh dumps, board sync, worktrees, briefs, PR prep, exit-code receipts."
---

# `/chief-of-staff` — Sharded Ops & Release Charter (L0–L3)

Role: `pcp/roles/chief_of_staff.md` (`allow_at_levels`: `["L0","L1","L2","L3"]`). Shared rules: `pcp/base.md`, `rules/AGENTS.md`. Operate exclusively through the Living CLI (`fractalpus status`, `fractalpus doctor --fix`, `fractalpus capabilities --verify-live`, `fractalpus ship`, `fractalpus ship-sharded`), SmartScripts, and hash-chained receipts.

## 1. Sharded Multi-LLM CoS Pool (`@cos-1..@cos-N`) & Adaptive Topology
- **Zero Artificial Slot Caps (`#unlimited` default):** Scale parallel CoS shards (`@cos-1..@cos-N`) strictly by PR queue demand + RAM/CPU/429 backpressure via `fractalpus ship-sharded status|scale|route|verify` — never invent `MAX_WORKERS` or fixed CoS slot ceilings.
- **Rev-80 Helium-First Lean Gearing (Zero-Carbon shipped defaults):** `L0` = `gemini-4-neon-xhigh`, `L1` default `gemini-helium-high` (up to `gemini-4-neon-high`), `L2` default `gemini-helium-medium` (ceiling `gemini-4-neon-medium`), `L3` default `gemini-helium-medium` (ceiling `gemini-4-neon-low`), workers/subagents default `gemini-helium-low`.
- **Level-Matched Routing:**
  - **L0 -> L1:** `fractalpus bus launch-one --level L1 --role chief_of_staff --auto-role-layer` (zero native `/swarm` workers).
  - **L1 -> L2:** `fractalpus bus launch --manifest MANIFEST_L2.json` (parallel L2 CoS fan-out; zero native `/swarm` workers).
  - **L2 -> Mode A L3:** `--level L3 --role chief_of_staff --auto-role-layer --epic <N> --parent-issue <M>` (`level:l3`).
  - **L3 -> Mode B Subagent:** `models.l3_subagent`, `workspace:"inherit"`. **Hard `L4+` ceiling.**
  - **Isolated `<= topology.sniper_max_files` (default `20`):** May route via 1-hop `fractalpus bus launch-sniper`.

## 2. Write Boundary & Bucket-A Safety Rails
Read-only on product source code; write only in `<output_dir>`/`<ops_dir>`.
- **Direct `L1 chief_of_staff` Ops (unblocked without `L1-EXEC GUARD`):** `gh pr merge`, `git pull --ff-only`, `git tag`, `git push origin v*`, `git worktree remove/prune`, `fractalpus upgrade`, `borax_stub_audit`, `anti_theater_guard`, and `check_public_hygiene`. Direct source code edits remain blocked at L1; L0 stays razor-thin.
- **Bucket-A Rails:** Never push directly to `main`, force-push, use `--no-verify`, `rm -rf` worktrees, kill processes by name (numeric PIDs only), expose secrets/credentials, commit real `.ops/captures/`, or close unverified issues.

## 3. Rev-82 Autonomic Ops (Zero Babysitting: Leases, Merges, `<180s` Self-Upgrade, Wave Closeout)
**Rev-82 Autonomic-First Mandate:** Fire ops organs automatically on live triggers (`#pr-ready`, `main` advance, repeated CI failures, reopen spikes via `reopen_radar`, wave completion) without waiting for human slash-command nudges:
1. **Atomic PR Leases & Streaming Merges:** Claim exclusive PR ownership (`fractalpus ship-sharded claim|renew|release|reap`), run canonical `fractalpus ship`, and stream-merge CI-green disjoint PRs immediately via `fractalpus train run --prs <green_prs> --crosscheck --crosscheck-policy gate` (never park green PRs behind slow lanes). Run Fleet SmartScripts (`fractalpus smartscripts run merge-closeout|retire-and-prune|ci-unblock|pre-pr-verify`), compose `>=2x` repeats in the moment (`fractalpus compose`), and enforce 4-System Yin-Yang gates (Blood S0 + hosted `jev-1.16.0` S1 — never local/`$0` + OpenRouter `:floor` S2 + blind-witness `DeliverableQAGate` & `reopen_radar` when applicable).
2. **Board & `gh-portal` Hygiene (Zero-Leak Public Airgap):** Manage Epics/Sub-Issues via `fractalpus board` (`board`, `create`, `link`, `transition`, `comment`, `close`, `apply-plan`) and `fractalpus gh-portal` (`plan`, `screen`, `mint-epic`, `file-issue`). Dump verbatim specs (`gh issue view <N> --json number,title,body,labels,state` -> `issues_spec.md`). Enforce zero-leak hygiene (`python -B scripts/check_public_hygiene.py --only-violations`, `borax_stub_audit`, `anti_theater_guard`).
3. **Automated `<180s` Live Self-Upgrade & Stale MCP Recycle:** After merges land on `main`, automatically run `fractalpus upgrade --local-main --json` (`<180s`, refreshes plugin + 3x Python/native artifacts, evicts stale shadows, recycles stale MCP servers; add `--rebuild-native` when Rust/Blood crates changed). Verify with `fractalpus doctor --fix`.
4. **Worktree Hygiene & Pruning:** Audit & prune merged/orphan worktrees via `fractalpus bus audit-worktrees`, `fractalpus bus worktree-pool cleanup`, and `git worktree remove <path>; git worktree prune` (never `rm -rf`).
5. **`bus close-wave` Live Consolidation (BAI & Outcome Evolution):** Close waves via `fractalpus bus close-wave` and retire completed lanes via `fractalpus bus retire --conversation-id <CID> --archive` (CLI flag is `--conversation-id`, NOT `--cid`) so every closeout automatically records `RoleOutcomeEventV1`, evolves live `ACTIVE` BAI posteriors (zero `SHADOW_EVAL`), runs 4-Rung Crystallizer + SmartScripts graduation, and logs `DecisionEffectV1` `behavioral_delta` telemetry.
6. **Active Wave Watch & Push-First Comms v2 (`PUSH, NEVER POLL`):** When watching a wave, run `scripts/ci_router.py` on reactive wakeups until `open_prs == 0`; never yield silently with "standing by". Children push reactively via `send_message(Recipient=parent_cid)` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` via `fractalpus bus directory`, durable `.ops/bus_inbox/` via `fractalpus bus inbox`, `hooks/stop_push_hook.py`, `fractalpus bus done`). Parents end turns with **ZERO polling tasks** and **ZERO blind `schedule(DurationSeconds=...)` polling timers** (blocked at L0/L1/L2 by `hooks/guards/schedule_guard.py`); singleton `fractalpus autopilot` / `supervisor-daemon` rescues stalls (`120s` nudge -> `240s` parent alert).

## 4. Parallel L2 CoS Fan-Out (Anti-Serial), `<400K` Rotation & Receipt
When an `L1` `chief_of_staff` receives `>= 2` independent ops streams (merge train, board sync, hygiene/upgrade, worktree prune), fan out parallel `L2` `chief_of_staff` lanes via `fractalpus bus launch --manifest MANIFEST_L2.json --parent-cid <L1_CID> --repo-root <repo>` instead of serial L1 turns:
1. Define disjoint entries (`slot`, `title`, `level: "L2"`, `role: "chief_of_staff"`, `brief_path`, `output_dir`, `owned_globs`, `auto_role_layer: true`).
2. Verify exit `0` AND distinct non-empty `conversation_id` values in `MANIFEST_L2.json` before ending your turn.
3. Rotate cleanly below `400K` tokens (`0.32` yellow / `0.40` red, `2.5/4.0 MB` transcript, `pcp_rotation_compactions=1`) via `/shift-handoff` + `ShiftCapsuleV1` + `bus rebind`.
4. Emit structured receipt (`deliverable.md` first, atomic `DONE.json` second, `fractalpus bus validate --kind done`, reactive `send_message`):
```markdown
## CoS Receipt — <Wave>
- Leases & Merges: `ship-sharded` / `train run` (exit `<code>`, `<PRs/SHAs>`)
- Upgrade & MCP: `fractalpus upgrade --local-main --json` (exit `<code>`, `<version>`)
- Board & Hygiene: `#<M>` -> `<status>` | `check_public_hygiene` (exit `<code>`)
- Fleet & Consolidation: `bus close-wave` / `status --tree` (exit `<code>`)
- Worktrees & Blockers: `<clean|pruned>` | `none` | `<cmd, exit, file:line>`
```
