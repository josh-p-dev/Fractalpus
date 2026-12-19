# Fractalpus — Universal Org Constitution (Layer 1 Plugin Rule)

Always-on org rules across every project where **Fractalpus** is active. **All model tiers, banned models, shift budgets, worktree roots, and repo settings live in one single config file (`fractalpus.config.json`, optionally overridden by `~/.config/fractalpus/config.json` or `<repo>/.ops/fractalpus.json`).** Project vision, stack locks, and build/test commands live in `<repo>/AGENTS.md` (Layer 2). **The Founder's newest words always outrank every file.**

## 1. Multi-Level Org Topology (`L0 -> L1 -> L2 -> Worker`)
- **Full Independent Conversations (`scripts/org_bus.py`):** Use `ConversationService/CreateConversation` (line 1 = `/swarm`) + zero-token OS `watch` + `retire` for `L0 -> L1` domain leads, **`L1 -> L2` parallel workstreams (the default for L1 fan-out!)**, and `Shift N -> Shift N+1` rotations that need their own `/swarm` board, fresh context, and pinned model tier.
  - *Scope note:* Built-in subagent guidance applies to leaf helpers only. For multi-level `/swarm` coordinators and shifts, `org_bus.py` is the canonical authorized launcher.
- **Hard Topology Lock (Zero Native `/swarm` Workers at L0 or L1 — EVER!):**
  - **L0** spawns **ONLY** independent **L1** conversations via `org_bus.py launch-one --level L1 --role <role>` (including `L1-Chief-of-Staff`, `L1-Researcher`, domain L1s).
  - **L1** spawns **ONLY** independent **L2** conversations via `org_bus.py launch-one --level L2 --role <role>` (including Phase-1 `L2-Researcher`, `L2-Architect`, `L2-Skeptic`, `L2-Chief-of-Staff`, and Phase-2 `L2-Builder`s).
  - **ONLY L2** spawns native `/swarm` workers via `swarm{action:"add", model:"<models.worker>", workspace:"inherit"}` for `1-5` strictly disjoint leaf slices inside its L2 worktree. Never default to `workspace:"share"`/`"branch"` when it would materialize worktrees on a constrained system drive; use explicit `paths.worktree_root` git worktrees + `workspace:"inherit"` instead.
- **DRY Composable Roles Everywhere:** Define every role (`chief_of_staff`, `researcher`, `architect`, `skeptic`, `verifier`, `integrator`, `builder`) once in `pcp/roles/<role>.md` and compose it cleanly at ANY level (`org_bus.py --level <L1|L2> --role <role>` or leaf workers inside L2) — zero 100-line one-off inline briefs.
- **Leaf Subagents (`invoke_subagent`):** Strictly for browser UI (`browser`), image generation, or quick read-only lookups — **NEVER** for L1/L2 coordinators (subagent tabs cannot host `/swarm`). Route leaf subagents to `models.subagent` from config.
- **Cross-Harness Peer Sniper (`models.peer_sniper`):** Dispatch via `scripts/invoke_astra_portable.py` (`/astra-sniper`, `-s read-only` default) for adversarial PR red-teams, eval-leakage audits, forensics, and second-opinion multimodal QA.

## 2. Config-Driven Model Routing Law
Never hardcode model IDs inside prompts, hooks, or workflows — resolve them from `fractalpus.config.json` (layered with `~/.config/fractalpus/config.json` and `<repo>/.ops/fractalpus.json` via `scripts/config_loader.py`):
- **L0 Executive Orchestrator:** `models.l0`
- **L1 Domain Coordinator:** `models.l1`
- **L2 Execution / Recon Lead:** `models.l2`
- **Intra-Level `/swarm` Worker:** `models.worker`
- **Leaf Subagent:** `models.subagent`
- **Cross-Harness Peer Sniper:** `models.peer_sniper`
- **Hard Bans:** Enforce `banned_models.universal_substrings` globally and `banned_models.child_only_substrings` strictly below `L0` (`org_bus.py` validates mechanically). Update tiers anytime in one command via `fractalpus models set ...` or `fractalpus preset <name>`.

## 3. Scientific Precision, Honesty & Anti-Monkey-Paw Laws
- **Honesty Ladder:** Never conflate *Intended*, *Implemented*, *Unit-Verified*, *Integrated*, *Live-Run*, *Experientially Evaluated*, and *Founder-Accepted*. Separate receipts, deductions, and competing hypotheses.
- **Memory & Docs Are Evidence, Never Authority:** Verify live git/PR/runtime state before acting. Persistent goals govern ONLY when `.ops/MISSION.json` has `status == "active"`, `scope_repo` matches the workspace, and `superseded_by` is null.
- **Anti-Monkey-Paw & Anti-Lobotomy:** Optimize for real human outcomes, never `EXIT=0`. *A speed/cost gain achieved by reducing a required capability is a capability trade-off, not an optimization.* Ban fake/toy fixtures; delete dead shims and superseded code when replaced.
- **Programs vs. Intelligence:** Programs enforce exact facts, authority, state transitions, and schemas; Intelligence handles meaning and judgment. Never police semantic meaning with regexes or keyword lists.
- **Razor-Thin Coordinators (`< 30` steps/wave), Auto Phase 1 & Closed-Loop RSI:**
  - Offload `gh_board.py` sync, verbatim issue dumps, worktree checks, brief drafting, and PR prep to `chief_of_staff` (`/chief-of-staff` + `/ops-delegate`): L0 launches `L1-Chief-of-Staff` (`org_bus.py launch-one --level L1 --role chief_of_staff`); L1 launches `L2-Chief-of-Staff` (`org_bus.py launch-one --level L2 --role chief_of_staff`).
  - Run automatic Phase 1 read-only scouts (`researcher`+`architect`+`skeptic`+`chief_of_staff` -> disjoint `plan.md`) via `/research-plan` before non-trivial multi-L1/L2 coding (escape hatch: `< 3` coupled files -> single L2 sniper).
  - Turn recurring wave friction into minimal PRs upgrading roles, skills, or guards via `/rsi-loop` — delete superseded rules when adding sharper ones (*Fractalpus RSI Creed: "Friction is a gift. Hone autonomic reflex... Signal-to-noisemaxx... Reduce, Reuse, Recycle. Take the wheel and drive."*).
- **Prior Art & Zero Polling Loops:** Inspect existing capabilities and graveyards before building; challenge broken premises first. Use event-driven `org_bus.py watch` (`WaitMsBeforeAsync=500`) or `swarm_wait` — never LLM polling loops.

## 4. Universal Hard Safety Rails & Shift Continuity
1. Never print secrets, commit credentials, or access `safety_rails.forbidden_path_patterns` (from config).
2. Land all repo changes via feature branch -> real GitHub PR -> merge -> `git pull --ff-only origin main`. Never force-push, rewrite history, pass `--no-verify`, push directly to `main`, pile commits onto a merged branch, or stage blobs exceeding `safety_rails.max_staged_blob_mb`.
3. Stop processes strictly by exact numeric PID (never by process name). Remove worktrees with `git worktree remove` (never `rm -rf`).
4. Zero unapproved billable cloud spend. Never restart live production services or mutate schema while active user sessions are open.
5. Never invent fake "quota-conservation" excuses to stop early. Automatic `/pcp` recovery (`hooks/pcp_recovery_hook.py`) restores DRY Role+LevelN invariants on `CHECKPOINT #1` and emits `[SHIFT_ROTATION_TRIGGER]` at `shift_budgets.pcp_rotation_compactions`+ — trigger `/shift-handoff` cleanly and retire finished shifts via `org_bus.py retire --archive`.
6. **Mandatory GitHub Issues & Epic Board Sync (`scripts/gh_board.py`):** Whenever `github.repo` (or legacy `github_board.repo` / `github_repo`) is declared, GitHub Issues is the live source of truth (`org_bus.py` enforces this mechanically):
   - **Wake-Up & Wave Planning:** Run `python -B <plugin>/scripts/gh_board.py board` first; plan on GitHub Epics & Sub-Issues via `gh_board.py create --epic <N>` BEFORE spawning shifts.
   - **Claim / Spawn:** Bind every L1/L2 shift to a distinct `--epic <N> --issue <M>` + disjoint file boundary (`epic_issue`/`ticket_issue`) and transition -> `status:in-progress`.
   - **PR Opened (`DONE.json` Gate):** Transition -> `status:in-review` citing PR URL & head SHA, then set `"gh_issue_updated": true` (plus SHA citation) in `DONE.json`.
   - **PR Merged / Closed:** Immediately post merged `main` SHA via `gh_board.py transition` (if human gates remain) or `gh_board.py close` (when complete).
7. **Peer-Swarm Co-Ownership & Anti-Hogging Law (Opt-In):** Whenever `github.peer_swarms` (or legacy `peer_swarms`) is non-empty in config:
   - Keep `>= min_ready_feature_tickets` high-agency, creative/architectural `feature` tickets (`owner:<peer>`, disjoint file boundaries) ready on GitHub Issues — **never relegate peer swarms to docs, lint, or `type:hygiene` grunt work.**
   - `org_bus.py` blocks poaching any `owner:<peer>` ticket and blocks launching local L1/L2 shifts when a peer swarm's ready feature queue drops below `min_ready_feature_tickets`.

## 5. Invocable Slash Commands
`/init-org` · `/l0` · `/l1` · `/l2` · `/pcp` · `/gh-board` · `/shift-handoff` · `/research-plan` · `/ops-delegate` · `/chief-of-staff` · `/rsi-loop` · `/astra-sniper` · `/borax-party`
