---
name: research-plan
description: >-
  2-Phase Cheap-Scout to Falsifiable-Plan protocol: parallel read-only scouts,
  Prior-Art + graveyard recall, frozen plan.md contracts, ColMAD dual-checks.
---

# `/research-plan` — 2-Phase Scout to Plan (v3.0.0)

Freeze a disjoint, falsifiable contract on `plan.md` before repo edits, backed by **Living RSI** (Immutable Rails, Graveyard v2, SmartScripts JIT v3.0, Empirical GEPA/AutoPR) and full **Jeverage hash-chained receipts** (`peer_sniper_enabled: false` default — zero silent external Claude/Codex API calls; `/astra-sniper` strictly opt-in). Canonical rules: `pcp/base.md`, `rules/AGENTS.md`.
Preflight via dad-mode CLI: `fractalpus status`, `fractalpus doctor --fix`, and the capabilities command with --verify-live.

## 1. When to Run
- **Full 2-Phase:** Multi-file epics or `>= 2` parallel builders on disjoint files.
- **Escape hatch (`< 3` coupled files / 1 loop):** One sniper (`fractalpus bus launch-sniper`).

## 2. Phase 1 — Read-Only Scouts (`<ops_dir>`, zero repo edits)
| Role | Artifact | Output |
| :--- | :--- | :--- |
| `@researcher` | `research.md` | Prior-Art Pyramid, `file:line`, bi-temporal graveyard (`valid_from`, `invalid_at`, `superseded_by`, receipt-verified), tests. |
| `@architect` | `plan.md` | Contract-first disjoint ownership matrix, frozen schemas/CLI/hooks, stigmergic speculation (`k <= 3`), executable oracle cmds, rollback. |
| `@skeptic` | `skeptic.md` | ColMAD Round-1 dual-check red-team (anti-sycophancy): broken premises, proxies, P0/P1 vs P2/P3. |
| `@chief-of-staff` | `issues_spec.md` | `gh issue view`, `fractalpus board board`, worktree/ops-dir layout. |

**Strict 4-tier:** `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents` (`L4+` forbidden).
- **L0:** `fractalpus bus launch-one --level L1 --role <role>`
- **L1:** `fractalpus bus launch-one --level L2 --role <role>`
- **L2:** `fractalpus bus launch-one --level L3 --role <role> --auto-role-layer` (Mode A; zero edits or `/swarm` at L2)
- **L3:** ONLY L3 spawns native `/swarm` workers (`models.l3_subagent`) & `invoke_subagent` helpers.
- Audit: `fractalpus bus status --manifest <manifest> --tree`.

## 3. Pre-Phase-2 Gate
1. **Disjointness:** Each path appears once in `plan.md`.
2. **Graveyard:** Active entries (`invalid_at`/`superseded_by` null) cleared.
3. **Tests:** Flagged assertions locked in briefs.
4. **Hygiene/budgets:** Clean per `pcp/base.md`.
5. **Board:** Every L2/L3 maps to `--epic <N> --issue <M>` (or parent + `level:L3`) via `fractalpus board`.

## 4. Phase 2 — Build & ColMAD Verify
1. Launch L2 -> Mode A L3 against frozen `plan.md`; rotate via `fractalpus bus rebind --manifest <m> --parent-cid <cid>`.
2. Speculate `k <= 3` only with executable oracle tests; prune all losing forks, run `fractalpus bus retire --conversation-id <cid> --archive`.
3. `@integrator` merges disjoint branches once (`git diff --name-only`).
4. `@verifier` + `@skeptic` flip verdicts only on exit codes, repros, or `file:line`; tag `MAST-SPEC`/`MAST-ALIGN`/`MAST-VERIFY`.
