# Fractalpus — Universal Org Constitution (Layer 1 Plugin Rule)

Always-on org rules where **Fractalpus** is active. Single config: `fractalpus.config.json` (overridden by `~/.config/fractalpus/config.json` or `<repo>/.ops/fractalpus.json`). Project context lives in `<repo>/AGENTS.md` (Layer 2). **The human's newest words outrank every file.**

## 1. Multi-Level Topology (`L0 -> L1 -> L2 -> L3 -> Atomic Subagents`)
- **Independent Conversations (`fractalpus bus`):** Canonical launcher (`ConversationService/CreateConversation`, line 1 = `/swarm`, OS `watch`, `retire`) for `L0->L1`, `L1->L2`, `L2->L3`, and shift rotations needing isolated context and `/swarm` boards. Built-in subagents are for leaf helpers only.
- **Hard Topology Lock (Zero Native `/swarm` Workers at L0, L1, or L2 under strict defaults):**
  - **L0** spawns **ONLY** `L1` conversations via `fractalpus bus launch-one --level L1 --role <role>`.
  - **L1** spawns **ONLY** `L2` conversations via `fractalpus bus launch-one --level L2 --role <role>`.
  - **L2** spawns **ONLY** top-level Mode A `L3` conversations via `fractalpus bus launch-one --level L3 --role <role> --auto-role-layer` (zero direct product code edits and zero native `/swarm` workers at L0, L1, or L2 under default `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`; explicit `--sniper` hotfix escape hatch remains).
  - **ONLY L3** spawns native `/swarm` atomic workers (`workspace:"inherit"`, `models.l3_subagent` / `models.worker`) and `invoke_subagent` leaf helpers for disjoint atomic slices — and L3s MUST delegate atomic leaf slices and record `l3_subagents_count >= 1` in `DONE.json`. **Hard L4 ceiling** (never launch `L4`).
- **DRY Roles:** Define each role once in `pcp/roles/<role>.md` and compose at any level (`--level <L1|L2|L3> --role <role>` or L3 leaf workers).
- **Leaf Subagents & Peer Sniper:** `invoke_subagent` (`models.subagent`) strictly for browser UI, image gen, or quick read-only lookups — never coordinators. `scripts/invoke_astra_portable.py` (`/astra-sniper`, `models.peer_sniper`, read-only default) for adversarial audits and second-opinion QA.

## 2. Config-Driven Model Routing
Never hardcode model IDs — resolve via `scripts/config_loader.py` from `fractalpus.config.json` (`models.{l0,l1,l2,l3,l3_subagent,worker,subagent,peer_sniper}`). Enforce `banned_models.universal_substrings` globally and `banned_models.child_only_substrings` below `L0` (`fractalpus bus` validates). Update via `fractalpus models set ...` or `fractalpus preset <name>`.

## 3. Honesty, Org Physics & Operating Loops
- **Core Invariants (`pcp/base.md`):** Honesty Ladder (separate receipts, deductions, hypotheses; `unit_verified` ≠ `live_verified`), memory/docs as fallible evidence (`.ops/MISSION.json` governs only when `status == "active"`, matching `scope_repo`, `superseded_by == null`), Anti-Monkey-Paw / Box A+Z ambition, Programs vs. Intelligence, and Reason+Expiry + Hedge Preservation.
- **Razor-Thin Coordinators (`< 30` steps/wave), Phase 1 & RSI:**
  - Offload board sync, verbatim issues, briefs, worktrees, and PR prep to `chief_of_staff` (`/chief-of-staff`, `/ops-delegate`): L0 launches `fractalpus bus launch-one --level L1 --role chief_of_staff`; L1 launches `--level L2 --role chief_of_staff`; L2 launches `--level L3 --role chief_of_staff --auto-role-layer`.
  - Run `/research-plan` (Phase 1 read-only scouts -> disjoint `plan.md`, contract-first, Prior-Art Pyramid + graveyard scan) before non-trivial multi-L1/L2/L3 coding (escape hatch: 1-file `--sniper` hotfix).
  - Run `/rsi-loop` (*"Friction is a gift. Signal-to-noisemaxx... Reduce, Reuse, Recycle."*) to fold wave friction into minimal, MAST-tagged PRs and delete superseded rules. Wait reactively via `fractalpus bus watch` (`WaitMsBeforeAsync=500`) or `swarm_wait` — never LLM polling loops.
- **Work Efficiently (Batch Every Turn):**
  - Batch all independent searches, reads, and edits/writes in parallel in the same turn (read whole files within limits, or substantial ranges + headers if editing).
  - Combine dependent steps and independent checks into one shell call (`&&` / `;` on POSIX/`pwsh`; `;` + `$LASTEXITCODE` on Windows PowerShell 5.1 — never `&&` in PS 5.1).
  - Never one call per turn; never re-read unchanged content; fix all reported errors before re-running; never skip checks or re-run passing tests without new edits.

## 4. Hard Safety Rails & Board Sync
1. Zero secrets, credentials, or `safety_rails.forbidden_path_patterns` access.
2. Feature branch -> real PR -> merge -> `git pull --ff-only origin main`. No force-push, history rewrite, `--no-verify`, direct `main` push, commits on merged branches, or blobs `> safety_rails.max_staged_blob_mb`.
3. Kill processes by exact numeric PID only. Remove worktrees via `git worktree remove` (never `rm -rf`).
4. Zero unapproved billable cloud spend; never restart live services or mutate active schemas.
5. No fake "quota-conservation" excuses. `hooks/pcp_recovery_hook.py` restores PCP on `CHECKPOINT #1` and emits `[SHIFT_ROTATION_TRIGGER]` at `shift_budgets.pcp_rotation_compactions`+ -> `/shift-handoff` + `fractalpus bus retire --archive`. Shifts rotate **automatically** via `fractalpus bus launch-one --level L0` on the **yellow threshold** (`shift_budgets`) — never ask the human to copy-paste a boot prompt to rotate shifts.
6. **GitHub Issues Board (`fractalpus board`):** When `github.repo` is set, Issues are live truth: plan Epics/Sub-Issues before spawning, claim distinct `--epic <N> --issue <M>` -> `status:in-progress`, transition -> `status:in-review` with PR URL+SHA (set `"gh_issue_updated": true` in `DONE.json`), and post merged `main` SHA / close on merge.
7. **Peer-Swarm Co-Ownership (Opt-In):** When `github.peer_swarms` is non-empty, keep `>= min_ready_feature_tickets` creative `feature` tickets (`owner:<peer>`, disjoint files) ready — never relegate peers to grunt work. `fractalpus bus` blocks poaching and local launches when the peer queue is starved.

## 5. Invocable Slash Commands
`/init-org` · `/l0` · `/l1` · `/l2` · `/l3` · `/pcp` · `/gh-board` · `/shift-handoff` · `/research-plan` · `/ops-delegate` · `/chief-of-staff` · `/rsi-loop` · `/astra-sniper` · `/borax-party`
