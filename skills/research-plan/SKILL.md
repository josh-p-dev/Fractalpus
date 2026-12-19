---
name: research-plan
description: >-
  2-Phase Cheap-Scout to Falsifiable-Plan protocol. Use before launching
  non-trivial multi-L1/L2 build epics to run parallel read-only scouts
  (@researcher, @architect, @skeptic, @chief-of-staff), verify Prior-Art
  Pyramid + graveyard recall, freeze disjoint contracts on plan.md, and
  gate Phase 2 execution with ColMAD dual-checks.
---

# `/research-plan` — 2-Phase Cheap-Scout to Falsifiable-Plan Protocol

Run cheap parallel read-only recon and freeze a disjoint, falsifiable contract on the shared blackboard (`plan.md`) **before** any author edits repository files.

---

## 1. When to Run (and Escape Hatch)
- **Full Phase 1 -> Phase 2:** Any multi-file epic, cross-module refactor, new subsystem, or wave spawning `>= 2` parallel L1/L2/L3 builders across truly disjoint files & orthogonal root causes.
- **Escape hatch (`< 3` tightly coupled files or single causal loop):** Skip fan-out and dispatch a **single L2 sniper** (`fractalpus bus launch-sniper`) — Brooks's Law, never parallelize coupled failure loops.
- Never start parallel code edits while file ownership, schema contracts, or budget ceilings are still ambiguous.

---

## 2. Phase 1 — Parallel Read-Only Recon (`models.worker`)
Spawn read-only scouts in parallel (writing strictly to `<ops_dir>`, zero repo edits):

| Scout Role | Artifact | Required Output |
| :--- | :--- | :--- |
| **`@researcher`** | `research.md` | **Prior-Art Pyramid** scan (repo code/tests/graveyards -> `git log`/issues -> live primary docs/papers), exact `file:line` cartography, **Bi-Temporal Episodic Graveyard** recall (`valid_from`/`superseded_by`, receipt-verified failure signature & boundary conditions), impacted tests, and hard constraints. |
| **`@architect`** | `plan.md` | **Contract-First** 100% disjoint file-ownership matrix, frozen schemas/CLI/hook contracts, data/failure boundaries, falsifiable oracle acceptance commands, collision and rollback safety. |
| **`@skeptic`** | `skeptic.md` | **ColMAD Round-1** independent red-team (anti-sycophancy): broken premises, proxy-metric burial audits, toy-MVP flattening checks, hygiene traps, truncation/budget ceilings, fail-closed edges, P0/P1 blockers vs. P2/P3 follow-ups. |
| **`@chief-of-staff`** | `issues_spec.md` | Verbatim `gh issue view` dumps, `fractalpus board board` status audit, ready worktree/ops-dir layout (via `/chief-of-staff` and `/ops-delegate`). |

4-tier topology lock (`L0 -> L1 -> L2 -> L3 -> Atomic Subagents`; `5x8` PCP matrix: `l0,l1,l2,l3,worker` x 8 roles):
- **L0** spawns ONLY independent **L1** conversations via `fractalpus bus launch-one --level L1 --role <role>`.
- **L1** spawns ONLY independent **L2** conversations via `fractalpus bus launch-one --level L2 --role <role>`.
- **L2** chooses **Mode A** independent **L3** conversations via `fractalpus bus launch-one --level L3 --role <role> --auto-role-layer` (for heavy or multi-file disjoint slices) OR **Mode B** atomic scoped subagents (`swarm{action:"add", model:"<models.l3_subagent>", workspace:"inherit"}` / `invoke_subagent`).
- **L3** spawns ONLY leaf atomic subagents (`models.l3_subagent`) — **L4+ is strictly forbidden**.
- **ZERO native `/swarm` workers at L0 OR L1 — EVER!** Inspect live depth anytime with `fractalpus bus status --manifest <manifest> --tree`.

---

## 3. Mandatory Pre-Phase-2 Gate
Before spawning any builder in Phase 2, verify all five checks pass on disk:
1. **100% file disjointness:** Every modified or created path appears in **exactly one** workstream row of `plan.md` (zero intra-epic or cross-epic overlap).
2. **Prior-Art & Graveyard cleared:** Active bi-temporal graveyard entries (`invalid_at == null`, `superseded_by == null`, receipt-verified) checked so zero dead ends are repeated.
3. **Existing test locks preserved:** All assertions and template placeholders flagged by `@researcher` and `@skeptic` are explicitly protected in each L2/L3 brief.
4. **Hygiene & budget ceilings:** Zero hardcoded model IDs, usernames, secrets, or RFC1918 IPs; rendered `5x8` PCP/board character budgets fit config limits.
5. **GitHub Board bound:** Every Phase 2 L2/L3 workstream maps to a distinct `--epic <N> --issue <M>` (or inherited parent issue at L3 with `level:L3`) in `status:in-progress` via `fractalpus board`.

If any check fails, amend `plan.md` first — **do not** launch overlapping builders and hope merge resolves it.

---

## 4. Phase 2 — Stigmergic Execution, Speculation & ColMAD Verification
1. Launch parallel L2 builders (`fractalpus bus launch-one --level L2 --role <role>`) — which fan out via Mode A independent L3 conversations (`fractalpus bus launch-one --level L3 --role <role> --auto-role-layer`) or Mode B atomic scoped subagents (`swarm{action:"add", model:"<models.l3_subagent>", workspace:"inherit"}` / `invoke_subagent`) — strictly against frozen `plan.md` contracts. Use `fractalpus bus status --manifest <manifest> --tree` to audit active hierarchy and `fractalpus bus rebind --manifest <manifest> --parent-cid <new_cid>` if rotating a parent shift.
2. **Bounded Speculative Branching (`k <= 3`):** Only for high-uncertainty hard problems with explicit **executable oracle tests** frozen in `plan.md`. Prune all losing forks immediately on the first clean oracle win (record losing branches in the bi-temporal graveyard and retire finished shifts via `fractalpus bus retire --conversation-id <cid> --archive`).
3. Each builder commits on its own branch inside `<worktree_root>` (no unapproved pushes if L1 consolidates).
4. Integrate winning disjoint branches **once** (`@integrator` checks `git diff --name-only` disjointness and capability accounting).
5. **ColMAD Dual-Check Gate (`@verifier` + `@skeptic`):** Independent Round-1 evaluation (anti-sycophancy; never anchor on author prose). Verdicts flip **only** on reproducible exit codes, repro commands, or raw `file:line` evidence. Tag any failed gate in `deliverable.md` with its **MAST** bucket (`MAST-SPEC`, `MAST-ALIGN`, `MAST-VERIFY`) for `/rsi-loop`.
