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
- **Full Phase 1 -> Phase 2:** Any multi-file epic, cross-module refactor, new subsystem, or wave spawning `>= 2` parallel L1/L2 builders across truly disjoint files & orthogonal root causes.
- **Escape hatch (`< 3` tightly coupled files or single causal loop):** Skip fan-out and dispatch a **single L2 sniper** (Brooks's Law — never parallelize coupled failure loops).
- Never start parallel code edits while file ownership, schema contracts, or budget ceilings are still ambiguous.

---

## 2. Phase 1 — Parallel Read-Only Recon (`models.worker`)
Spawn read-only scouts in parallel (writing strictly to `<ops_dir>`, zero repo edits):

| Scout Role | Artifact | Required Output |
| :--- | :--- | :--- |
| **`@researcher`** | `research.md` | **Prior-Art Pyramid** scan (repo code/tests/graveyards -> `git log`/issues -> live primary docs/papers), exact `file:line` cartography, **Bi-Temporal Episodic Graveyard** recall (`valid_from`/`superseded_by`, receipt-verified failure signature & boundary conditions), impacted tests, and hard constraints. |
| **`@architect`** | `plan.md` | **Contract-First** 100% disjoint file-ownership matrix, frozen schemas/CLI/hook contracts, data/failure boundaries, falsifiable oracle acceptance commands, collision and rollback safety. |
| **`@skeptic`** | `skeptic.md` | **ColMAD Round-1** independent red-team (anti-sycophancy): broken premises, proxy-metric burial audits, toy-MVP flattening checks, hygiene traps, truncation/budget ceilings, fail-closed edges, P0/P1 blockers vs. P2/P3 follow-ups. |
| **`@chief-of-staff`** | `issues_spec.md` | Verbatim `gh issue view` dumps, `gh_board.py` status audit, ready worktree/ops-dir layout (via `/chief-of-staff` and `/ops-delegate`). |

At **L0**, spawn ONLY independent **L1** conversations via `org_bus.py launch-one --level L1 --role <role>`. At **L1**, spawn ONLY independent **L2** conversations via `org_bus.py launch-one --level L2 --role <role>`. **ZERO native `/swarm` workers at L0 OR L1 — EVER!** ONLY L2 spawns native `/swarm` workers (`workspace:"inherit"`).

---

## 3. Mandatory Pre-Phase-2 Gate
Before spawning any builder in Phase 2, verify all five checks pass on disk:
1. **100% file disjointness:** Every modified or created path appears in **exactly one** workstream row of `plan.md` (zero intra-epic or cross-epic overlap).
2. **Prior-Art & Graveyard cleared:** Active bi-temporal graveyard entries (`invalid_at == null`, `superseded_by == null`, receipt-verified) checked so zero dead ends are repeated.
3. **Existing test locks preserved:** All assertions and template placeholders flagged by `@researcher` and `@skeptic` are explicitly protected in each L2 brief.
4. **Hygiene & budget ceilings:** Zero hardcoded model IDs, usernames, secrets, or RFC1918 IPs; rendered PCP/board character budgets fit config limits.
5. **GitHub Board bound:** Every Phase 2 L2 workstream maps to a distinct `--epic <N> --issue <M>` in `status:in-progress`.

If any check fails, amend `plan.md` first — **do not** launch overlapping builders and hope merge resolves it.

---

## 4. Phase 2 — Stigmergic Execution, Speculation & ColMAD Verification
1. Launch parallel L2 builders (`org_bus.py launch-one --level L2`) or intra-L2 workers (`swarm{action:"add", model:"<models.worker>", workspace:"inherit"}`) strictly against frozen `plan.md` contracts.
2. **Bounded Speculative Branching (`k <= 3`):** Only for high-uncertainty hard problems with explicit **executable oracle tests** frozen in `plan.md`. Prune all losing forks immediately on the first clean oracle win (record losing branches in the bi-temporal graveyard).
3. Each builder commits on its own branch inside `<worktree_root>` (no unapproved pushes if L1 consolidates).
4. Integrate winning disjoint branches **once** (`@integrator` checks `git diff --name-only` disjointness and capability accounting).
5. **ColMAD Dual-Check Gate (`@verifier` + `@skeptic`):** Independent Round-1 evaluation (anti-sycophancy; never anchor on author prose). Verdicts flip **only** on reproducible exit codes, repro commands, or raw `file:line` evidence. Tag any failed gate in `deliverable.md` with its **MAST** bucket (`MAST-SPEC`, `MAST-ALIGN`, `MAST-VERIFY`) for `/rsi-loop`.
