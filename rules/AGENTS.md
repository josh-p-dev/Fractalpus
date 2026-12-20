# Fractalpus — Universal Org Constitution (Layer 1 Plugin Rule)

Always-on org rules where **Fractalpus** is active. Single config: `fractalpus.config.json` (overridden by `~/.config/fractalpus/config.json` or `<repo>/.ops/fractalpus.json`). Project context lives in `<repo>/AGENTS.md` (Layer 2). **The human's newest words outrank every file.**

## 1. Multi-Level Topology (`L0 -> L1 -> L2 -> L3 -> Atomic Subagents`)
- **Independent Conversations (`fractalpus bus`):** Canonical launcher (`ConversationService/CreateConversation`, line 1 = `/swarm`, OS `watch`, `retire`) for `L0->L1`, `L1->L2`, `L2->L3`, and shift rotations needing isolated context and `/swarm` boards. Built-in subagents are for leaf helpers only.
- **Hard Topology Lock (Zero Native `/swarm` Workers at L0, L1, or L2 under strict defaults):**
  - **L0** spawns **ONLY** `L1` conversations via `fractalpus bus launch-one --level L1 --role <role>`.
  - **L1** spawns **ONLY** `L2` conversations via `fractalpus bus launch-one --level L2 --role <role>`.
  - **L2** spawns **ONLY** top-level Mode A `L3` conversations via `fractalpus bus launch-one --level L3 --role <role> --auto-role-layer` (zero direct product code edits and zero native `/swarm` workers at L0, L1, or L2 under default `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`; explicit `--sniper` hotfix escape hatch remains).
    - **1-Hop CI/Hotfix Fast Path (`< 4` files):** Use `fractalpus bus launch-sniper` (`1` boot, auto-archived immediately on push) for `< 4`-file deterministic CI/test fixups instead of spawning multi-tier `L2 -> Mode A L3 -> worker` chains.
  - **ONLY L3** spawns native `/swarm` atomic workers (`workspace:"inherit"`, `models.l3_subagent` / `models.worker`) and `invoke_subagent` leaf helpers for disjoint atomic slices — and L3s MUST delegate atomic leaf slices and record `l3_subagents_count >= 1` in `DONE.json`. **Hard L4 ceiling** (never launch `L4`).
- **Sidebar Pinning & Recursive Auto-Archive Hygiene:** Auto-pin **ONLY** active `L0` and active `L1` conversations (`annotations.pinned = true`); keep `L2`/`L3`/sniper/trial chats unpinned. Every completion, retirement, or shift rotation MUST recursively unpin and archive (`pinned = false, archived = true`) the conversation and all descendant `L2`/`L3` chats, and ephemeral benchmark/trial runners MUST archive trial chats in `try/finally` *(Reason: prevents operator sidebar & `ListConversations` bloat; valid while `ConversationService` annotations govern UI visibility)*.
- **DRY Roles:** Define each role once in `pcp/roles/<role>.md` and compose at any level (`--level <L1|L2|L3> --role <role>` or L3 leaf workers).
- **Leaf Subagents & 1-Pass Peer Sniper Cap:** `invoke_subagent` (`models.subagent`) strictly for browser UI, image gen, or quick read-only lookups — never coordinators. Cap `scripts/invoke_astra_portable.py` (`/astra-sniper`, `models.peer_sniper`) at **1 audit pass per PR** (`max_astra_audits_per_pr = 1`): once Pass-1 P0/P1s are fixed with passing deterministic tests/probes, NEVER block PR open/merge on Round-2+ Astra nitpick loops or re-run `--astra-audit` in `fractalpus train` *(Reason: adversarial re-audits exhibit rapid diminishing returns and stall velocity; re-audit only on P0 architectural rewrite)*.

## 2. Config-Driven Model & Proportional Effort Routing
Never hardcode model IDs or `--effort xhigh` — resolve models via `scripts/config_loader.py` (`fractalpus.config.json`) and route `peer_sniper` reasoning effort via `--effort auto` (Jev System-1 `jev_gates.py` + active `gear_shifting.py` envelope + `pass_index` decay: `skip | low | medium | high | xhigh`, reserving `xhigh` strictly for Pass-1 P0 security/concurrency forensics or explicit human `--force-effort`). Enforce `banned_models` via `fractalpus bus`.

## 3. Honesty, Org Physics & Operating Loops
- **Core Invariants (`pcp/base.md`):** Honesty Ladder (separate receipts, deductions, hypotheses; `unit_verified` ≠ `live_verified`), memory/docs as fallible evidence (`.ops/MISSION.json` governs only when `status == "active"`, matching `scope_repo`, `superseded_by == null`), Anti-Monkey-Paw / Box A+Z ambition, Programs vs. Intelligence, and Reason+Expiry + Hedge Preservation.
- **Razor-Thin Coordinators (`< 30` steps/wave), Phase 1 & RSI:**
  - Offload board sync, verbatim issues, briefs, worktrees, and PR prep to `chief_of_staff` (`/chief-of-staff`, `/ops-delegate`): L0 launches `fractalpus bus launch-one --level L1 --role chief_of_staff`; L1 launches `--level L2 --role chief_of_staff`; L2 launches `--level L3 --role chief_of_staff --auto-role-layer`.
  - Run `/research-plan` (Phase 1 read-only scouts -> disjoint `plan.md`, contract-first, Prior-Art Pyramid + graveyard scan) before non-trivial multi-L1/L2/L3 coding (escape hatch: 1-file `--sniper` hotfix).
  - Run `/rsi-loop` (*"Friction is a gift. Signal-to-noisemaxx... Reduce, Reuse, Recycle."*) to fold wave friction into minimal, MAST-tagged PRs and delete superseded rules. Wait reactively via `fractalpus bus watch` (`WaitMsBeforeAsync=500`) or `swarm_wait` — never LLM polling loops.
  - **Pipelined Parallelism (Zero Waterfall / Zero Head-of-Line Blocking):** Stream-merge CI-green disjoint PRs immediately (`fractalpus train run --prs <green_subset>`) rather than holding green lanes behind slower benchmarks/fixes; batch-gate ONLY coupled branches sharing an integration probe. Pipeline next-wave disjoint `L1`s on stacked worktrees while tail CI finishes so builder capacity never idles.
- **Work Efficiently (Batch Every Turn):**
  - Batch independent reads, searches, and edits in parallel; read whole files or large ranges in one call.
  - Chain shell steps in one call (`&&`/`;` on POSIX/`pwsh`; `;` + `$LASTEXITCODE` on PS 5.1).
  - Fix all errors before re-running; never re-read unchanged files or skip checks.

## 4. Hard Safety Rails & Board Sync
1. Zero secrets, credentials, or `safety_rails.forbidden_path_patterns` access.
2. Feature branch -> real PR -> merge -> `git pull --ff-only origin main`. No force-push, history rewrite, `--no-verify`, direct `main` push, commits on merged branches, or blobs `> safety_rails.max_staged_blob_mb`.
3. Kill processes by exact numeric PID only. Remove worktrees via `git worktree remove` (never `rm -rf`).
4. Zero unapproved billable cloud spend; never restart live services or mutate active schemas.
5. No fake "quota-conservation" excuses. `hooks/pcp_recovery_hook.py` restores PCP (`CHECKPOINT #1`) and emits `[SHIFT_ROTATION_TRIGGER]` at `shift_budgets.pcp_rotation_compactions`+. Rotate **automatically** on yellow (`shift_budgets`) via `fractalpus bus launch-one` (auto-pinning new `L0`/`L1`) + recursive `fractalpus bus retire --archive` (auto-unpinning & archiving old shift + descendants) — never ask the human to copy-paste a boot prompt.
6. **GitHub Issues Board (`fractalpus board`):** When `github.repo` is set, Issues are live truth: plan Epics/Sub-Issues before spawning, claim distinct `--epic <N> --issue <M>` -> `status:in-progress`, transition -> `status:in-review` with PR URL+SHA (set `"gh_issue_updated": true` in `DONE.json`), and post merged `main` SHA / close on merge.
7. **Peer-Swarm Co-Ownership (Opt-In):** When `github.peer_swarms` is non-empty, keep `>= min_ready_feature_tickets` creative `feature` tickets (`owner:<peer>`, disjoint files) ready — never relegate peers to grunt work. `fractalpus bus` blocks poaching and local launches when the peer queue is starved.

## 5. Invocable Slash Commands
`/init-org` · `/l0` · `/l1` · `/l2` · `/l3` · `/pcp` · `/gh-board` · `/shift-handoff` · `/research-plan` · `/ops-delegate` · `/chief-of-staff` · `/rsi-loop` · `/astra-sniper` · `/borax-party`
