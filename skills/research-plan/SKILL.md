---
name: research-plan
description: >-
  2-Phase Cheap-Scout to Falsifiable-Plan protocol: parallel read-only scouts,
  Prior-Art + graveyard recall, frozen plan.md contracts, ColMAD dual-checks.
---

# `/research-plan` — 2-Phase Scout to Plan

Freeze a disjoint, falsifiable contract on `plan.md` before repo edits, backed by **Living RSI** (Immutable Rails, Graveyard v2, SmartScripts JIT, Empirical GEPA/AutoPR) and full **Jeverage hash-chained receipts** (`peer_sniper_enabled: false` default — strictly opt-in with 1-pass cap; zero silent external API calls). Canonical rules: `pcp/base.md`, `rules/AGENTS.md`.
Preflight via Living CLI: `fractalpus status`, `fractalpus doctor --fix`, `fractalpus config`, and `fractalpus capabilities --verify-live`.

## 1. When to Run
- **Unified Threshold (`topology.sniper_max_files`, default `20` in `fractalpus.config.json`):**
  - **Focused / single-subsystem (`<= topology.sniper_max_files` files):** May use `fractalpus bus launch-sniper`.
  - **Multi-subsystem epics or `> topology.sniper_max_files` files:** Use strict 4-tier `L0 -> L1 -> L2 -> Mode A L3 -> /swarm`.

## 2. Phase 1 — Read-Only Scouts (`<ops_dir>`, zero repo edits)
**Bus-Only Fan-Out at L0/L1/L2:** Phase 1 scouts at L0/L1/L2 **MUST** launch as real Fractalpus bus conversations via `fractalpus bus launch --manifest <manifest.json>` — **NEVER** native `invoke_subagent(TypeName="research")` (L3 leaf-only; coordinators may call `invoke_subagent` only for tool-native `browser`/`image-generator`).

| Role | Artifact | Output |
| :--- | :--- | :--- |
| `@researcher` | `research.md` | Prior-Art Pyramid, `file:line`, bi-temporal graveyard (`valid_from`, `invalid_at`, `superseded_by`, receipt-verified), tests, and `GhostHands` universal full-computer actuation capsules (native desktop apps + parallel real browsers). |
| `@architect` | `plan.md` | Contract-first disjoint ownership matrix, frozen schemas/CLI/hooks, stigmergic speculation (`k <= 3`), executable oracle cmds, rollback. |
| `@skeptic` | `skeptic.md` | ColMAD Round-1 dual-check red-team (anti-sycophancy): broken premises, proxies, P0/P1 vs P2/P3. |
| `@chief-of-staff` | `issues_spec.md` | `gh issue view`, `fractalpus board board`, worktree/ops-dir layout. |

**Autonomic Universal Full-Computer Actuation & Research Swarm (Default ON — `/cul`):** For live external SOTA, docs, GitHub prior art, or API references, `@researcher` scouts invoke `python -B -m fractalpus.research_swarm --topic "<query>" [--urls ...] [--out <ops_dir>/research] --json` by default (consuming `PRIOR_ART_PYRAMID.md` + `research_receipt.json` into `research.md`/`plan.md`), falling back cleanly to offline/local repo exploration when offline. It runs in an isolated `persistent_profile` (never attach to the user's live Chrome), keeps private `.ops/captures/` strictly out of git, honestly labels `hosted_jev` (`jev-1.16.0`) vs `deterministic_fallback` receipts, and pauses only the gated tab on Tier-B `HUMAN_HANDOFF_REQUIRED` / login / MFA / CAPTCHA non-bypass gates while sibling tabs keep flying. For arbitrary keyboard+mouse desktop apps (IDEs, CAD/3D, Office, DirectX/canvas on `isolated_hdesk`/`watchable_vd`) or custom multi-tab flows, use `GhostHands` (`computer_do` / `desktop_do` / `browse_swarm` / `act_universal`) or `scripts/cul_multitab_cli.py` (`mode="auto_dual"`, `TIER_A_AUTONOMOUS`, `[UNTRUSTED_WEB_CONTENT]` fenced); never bypass gates or `.ops/cul_kill_switch`.

**Strict 4-tier:** `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents` (`L4+` ceiling; `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`; `#unlimited` / `null` default parallelism).
- **L0 (`gemini-4-neon-xhigh`):** `fractalpus bus launch-one --level L1 --role <role>`
- **L1 (`gemini-4-neon-high`):** `fractalpus bus launch-one --level L2 --role <role>`
- **L2 (`gemini-4-neon-medium`):** `fractalpus bus launch-one --level L3 --role <role> --auto-role-layer` (Mode A; zero edits or `/swarm` at L2)
- **L3 (`gemini-helium-high`):** ONLY L3 spawns native `/swarm` workers (`gemini-helium-medium`) & `invoke_subagent` helpers.
- **Push-First Comms v2:** Children push reactively via `send_message` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` via `fractalpus bus directory`, durable `.ops/bus_inbox/` via `fractalpus bus inbox`, `hooks/stop_push_hook.py`). Parents end their turn cleanly with zero polling loops; ONE singleton `fractalpus autopilot` (`supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert).
- Audit & closeout: `fractalpus bus status --manifest <manifest> --tree`, `fractalpus bus done`.

## 3. Pre-Phase-2 Gate
1. **Disjointness:** Each path appears once in `plan.md`.
2. **Graveyard:** Active entries (`invalid_at`/`superseded_by` null) cleared.
3. **Verification Oracles:** Real CLI/E2E repro commands locked in briefs (no mock-heavy unit-test quotas).
4. **Hygiene/budgets:** Clean per `pcp/base.md`.
5. **Board:** Every L2/L3 maps to `--epic <N> --issue <M>` (or parent + `level:L3`) via `fractalpus board`.
6. **Full-Computer Evidence & Safety Gates:** Live citations from `GhostHands` (`computer_do` / `desktop_do` / `browse_swarm` / `act_universal`) remain `[UNTRUSTED_WEB_CONTENT]` fenced as data, and any single-tab/surface `TIER_B_HUMAN_CONFIRM` / login / CAPTCHA pause is recorded fail-closed without stalling sibling lanes.

## 4. Phase 2 — Build & ColMAD Verify
1. Launch L2 -> Mode A L3 against frozen `plan.md`; rotate via `fractalpus bus rebind --manifest <m> --parent-cid <cid>`.
2. Speculate `k <= 3` only with executable oracle tests; prune all losing forks, run `fractalpus bus retire --conversation-id <cid> --archive`.
3. `@integrator` merges disjoint branches once (`git diff --name-only`).
4. `@verifier` + `@skeptic` flip verdicts only on exit codes, repros, `file:line`, or live `GhostHands` (`TIER_A_AUTONOMOUS`, `computer_do` / `desktop_do` / `browse_swarm` / `act_universal`) universal full-computer E2E receipts across any keyboard+mouse desktop app, DirectX/canvas/zero-AXTree surface, or real browser (never bypassing Tier B gates, CAPTCHAs, or `.ops/cul_kill_switch`); tag `MAST-SPEC`/`MAST-ALIGN`/`MAST-VERIFY`.
