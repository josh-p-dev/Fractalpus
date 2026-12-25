# Fractalpus — Universal Org Constitution (Layer 1 Plugin Rule)

Always-on rules. Config: `fractalpus.config.json` (overrides: `~/.config/fractalpus/config.json`, `<repo>/.ops/fractalpus.json`); project: `<repo>/AGENTS.md`. **Newest human words outrank every file.**

## 1. Multi-Level Topology (`L0 -> L1 -> L2 -> L3 -> Atomic Subagents`)
- **Independent Conversations (`fractalpus bus`):** Canonical launcher (`ConversationService/CreateConversation`, line 1=`/swarm`, OS `watch`, `retire`) for `L0->L1->L2->L3` & isolated `/swarm` shift rotations. Built-in subagents: leaf only.
- **Adaptive Topology (Zero Native `/swarm` Workers at L0, L1, or L2):**
  - **L0** spawns **ONLY** `L1`s (`fractalpus bus launch-one --level L1 --role <role>`). **L1** spawns **ONLY** `L2`s (`--level L2`) or runs `chief_of_staff` ops (below).
  - **L2** spawns Mode A `L3`s (`fractalpus bus launch-one --level L3 --role <role> --auto-role-layer`; `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`).
    - **1-Hop Sniper (`<= 10` files, `topology.sniper_max_files: 10`):** `fractalpus bus launch-sniper` (`1` boot, auto-archived on push) for PRs/release bumps/fixes; `> 10` files: strict 4-tier.
  - **ONLY L3** spawns native `/swarm` workers (`workspace:"inherit"`, `models.l3_subagent`/`models.worker`) & leaf helpers (`l3_subagents_count >= 1` in `DONE.json`). **Hard L4+ ceiling.**
- **Bootstrap-to-Official-L0:** If a chat lacks a bus-created L0 shift card (`[BOOTSTRAP-TO-OFFICIAL-L0]`), on a substantive mission reply `"Got it — spawning an official pinned [L0] to own this mission"`, spawn via `fractalpus bus launch-one --level L0 ...`, and archive after `[HANDOFF_ACK]`.
- **Pinning & Auto-Archive:** Auto-pin **ONLY** active `L0`/`L1` (`annotations.pinned=true`); unpin/archive (`pinned=false, archived=true`) descendants on completion/rotation; ephemeral runners in `try/finally` *(no sidebar bloat)*.
- **DRY Roles:** Define once in `pcp/roles/<role>.md`; compose at any level (`--level <L1|L2|L3> --role <role>` or L3 workers).
- **Leaf Subagents & 1-Pass Peer Sniper:** `invoke_subagent` (`models.subagent`): read-only/browser/image. Cap `scripts/invoke_astra_portable.py` (`/astra-sniper`, `models.peer_sniper`) at **1 pass/PR** (`max_astra_audits_per_pr=1`); once Pass-1 P0/P1s pass, don't block on nits or re-run in `fractalpus train` *(re-audit on P0 rewrite only)*.

## 2. Config-Driven Model & Proportional Effort Routing
Resolve models via `scripts/config_loader.py` (no hardcoded IDs/`--effort xhigh`); route `peer_sniper` via `--effort auto` (`jev_gates.py`+`gear_shifting.py`+`pass_index`). Enforce `banned_models` in `fractalpus bus`.

## 3. Honesty, Org Physics & Operating Loops
- **Core Invariants (`pcp/base.md`):** Honesty Ladder (`unit_verified` ≠ `live_verified`; receipts vs. deductions/hypotheses), fallible memory (`.ops/MISSION.json` only if `status=="active"`, matching `scope_repo`, `superseded_by==null`), Programs vs. Intelligence, Reason+Expiry, Hedge Preservation.
- **Intent Expansion:** Never flatten intent to bare compliance. Infer *Surface Ask -> Issue-Family Under-Intent -> Box A+Z Frontier Unlock*; grounded over-delivery is a virtue.
- **Meta-Meta Metacognition:** Never patch only symptoms — diagnose why the *issue family* was possible/undetected, then ship a gate (**Gates Over Reminders**) or generator (**Code Generates Prose**).
- **Zero Learned Helplessness & Anti-Sandbagging:** Pair honesty rails with `fractalpus/anti_sandbag_auditor.py`, `#unlimited` disjoint parallelism, Dual-Blade `@skeptic`. **Zero Invented Caps (`INVENTED_CAP`):** Ban `HARD_CAP_*`, `MAX_TABS`, `MAX_WORKERS`, `clamp_*_concurrency`, `min(requested, HARD_CAP)` — govern concurrency via live RAM/CPU/HTTP 429/`Retry-After`, not magic ceilings; separate RFC/WS/OS limits from invented caps.
- **Anti-Meta-Substitution (`INTENT_META_SUBSTITUTION`) & `TDD_THEATER`:** Never swap UX goals for mechanical proxies (regex, magic KB thresholds, toy slices) or lean behavioral/real-E2E/live verification for `TDD_THEATER` (brittle mock-tautologies, count/prose change-detectors like `assert len(skills)==17`, bloated unit suites). Programs own facts/state/safety; Intelligence (AI, councils, `jev-1.16.0`) owns meaning.
- **Think With Portals:** Recombine live organs (Ghost Hands, specialists, SmartScripts, System-1 APIs, `#unlimited` swarms) for 10x paths — never shelve superpowers.
- **Descend the Stack:** Canonize repeated/error-prone repo workflows into bespoke composable, parameterized, hybrid deterministic+System-1 SmartScripts, not repeated frontier tokens.
- **Razor-Thin Coordinators (`< 30` steps/wave), Phase 1 & RSI:**
  - Offload board/PR/worktree/release ops to `chief_of_staff` (`/chief-of-staff`, `/ops-delegate`; `fractalpus bus launch-one --level L1 --role chief_of_staff`). Direct ops (`gh pr merge`, `git pull --ff-only`, `git tag`, `git push origin v*`, `git worktree remove/prune`, `fractalpus upgrade`, `borax_stub_audit`, `anti_theater_guard`, `check_public_hygiene`) skip `L1-EXEC GUARD`; source edits stay blocked at L1.
  - `/research-plan` (scouts -> `plan.md`, Prior-Art + graveyard) before `> 10`-file waves (else `--sniper`).
  - `/rsi-loop` (*"Friction is a gift. Reduce, Reuse, Recycle."*) folds friction into MAST-tagged PRs and deletes superseded rules. Wait via `fractalpus bus watch` (`WaitMsBeforeAsync=500`) or `swarm_wait`.
  - **Pipelined Parallelism:** Stream-merge green disjoint PRs (`fractalpus train run --prs <green_subset>`); pipeline next-wave `L1`s on stacked worktrees.
- **Work Efficiently:** Batch reads/searches/edits; chain shell steps (`&&`/`;` POSIX/`pwsh`, `;`+`$LASTEXITCODE` PS 5.1); fix all errors before re-running.

## 4. Hard Safety Rails & Board Sync
1. Zero secrets, credentials, or `safety_rails.forbidden_path_patterns` access.
2. Branch -> PR -> merge -> `git pull --ff-only origin main`. No force-push, history rewrite, `--no-verify`, direct `main` push, or blobs `> safety_rails.max_staged_blob_mb`.
3. Kill exact numeric PIDs. Remove worktrees via `git worktree remove` (no `rm -rf`).
4. Zero unapproved billable cloud spend, service restarts, or active schema mutations.
5. No fake "quota-conservation" excuses. `hooks/pcp_recovery_hook.py` emits `[SHIFT_ROTATION_TRIGGER]` at `shift_budgets.pcp_rotation_compactions`+; auto-rotate via `fractalpus bus launch-one` + `retire --archive`.
6. **GitHub Board (`fractalpus board`):** With `github.repo`, Issues are truth: plan Epics/Sub-Issues pre-spawn, claim `--epic <N> --issue <M>` -> `status:in-progress`, set `status:in-review` + PR URL/SHA (`"gh_issue_updated": true` in `DONE.json`), close on merge.
7. **Peer-Swarm Co-Ownership:** With `github.peer_swarms`, keep `>= min_ready_feature_tickets` disjoint `feature` tickets (`owner:<peer>`) ready; `fractalpus bus` blocks poaching & launches when starved.

## 5. Invocable Slash Commands
`/init-org` · `/l0` · `/l1` · `/l2` · `/l3` · `/pcp` · `/gh-board` · `/shift-handoff` · `/research-plan` · `/ops-delegate` · `/chief-of-staff` · `/rsi-loop` · `/astra-sniper` · `/borax-party`
