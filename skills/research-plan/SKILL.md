---
name: research-plan
description: >-
  2-Phase Cheap-Scout to Falsifiable-Plan protocol. Use before launching
  non-trivial multi-L1/L2 build epics to run parallel read-only scouts
  (@researcher, @architect, @skeptic, @chief-of-staff), verify file
  disjointness and budgets, and lock contracts before Phase 2 execution.
---

# `/research-plan` — 2-Phase Cheap-Scout to Falsifiable-Plan Protocol

Run cheap parallel read-only recon and lock a disjoint, falsifiable plan **before** any author edits repository files.

---

## 1. When to Run (and Escape Hatch)
- **Run full Phase 1 -> Phase 2:** Any multi-file epic, cross-module refactor, new subsystem, or wave spawning `>= 2` parallel L1/L2 builders.
- **Escape hatch (`< 3` tightly coupled files):** Skip the full scout fan-out and dispatch a **single L2 sniper** (0 sub-workers, targeted verification) directly.
- Never start parallel code edits while file ownership, schema contracts, or budget ceilings are still ambiguous.

---

## 2. Phase 1 — Parallel Read-Only Recon (`models.worker`)
Spawn read-only scouts in parallel (writing strictly to `<ops_dir>`, zero repo edits):

| Scout Role | Artifact | Required Output |
| :--- | :--- | :--- |
| **`@researcher`** | `research.md` | Prior-Art Pyramid scan (repo code/tests/graveyards -> git log/issues -> config/docs), exact `file:line` cartography, existing test impact list, hard constraint map. |
| **`@architect`** | `plan.md` | 100% disjoint file-ownership matrix, data/failure boundaries, falsifiable acceptance commands, cross-epic collision and rollback safety. |
| **`@skeptic`** | `skeptic.md` | Adversarial red-team checklist: broken premises, hygiene-scanner traps, truncation/budget ceilings, fail-closed edge cases, P0/P1 blockers vs P2/P3 follow-ups. |
| **`@chief-of-staff`** | `issues_spec.md` | Verbatim `gh issue view` dumps, `gh_board.py` status audit, ready worktree/ops-dir layout (via `/chief-of-staff` and `/ops-delegate`). |

At **L0**, spawn ONLY independent **L1** conversations via `org_bus.py launch-one --level L1 --role <role>` (including `L1-Chief-of-Staff`, `L1-Researcher`). At **L1**, spawn ONLY independent **L2** conversations via `org_bus.py launch-one --level L2 --role <role>` (Phase-1 `L2-Researcher`, `L2-Architect`, `L2-Skeptic`, `L2-Chief-of-Staff`). **ZERO native `/swarm` workers at L0 OR L1 — EVER!** ONLY L2 spawns native `/swarm` workers (`workspace:"inherit"`).

---

## 3. Mandatory Pre-Phase-2 Gate
Before spawning any builder in Phase 2, verify all four checks pass on disk:
1. **100% file disjointness:** Every modified or created path appears in **exactly one** workstream row of `plan.md` (zero intra-epic or cross-epic overlap).
2. **Existing test locks preserved:** All assertions and template placeholders flagged by `@researcher` and `@skeptic` are explicitly protected in each L2 brief.
3. **Hygiene & budget ceilings:** Zero hardcoded model IDs, usernames, secrets, or RFC1918 IPs; rendered PCP/board character budgets fit within config limits.
4. **GitHub Board bound:** Every Phase 2 L2 workstream maps to a distinct `--epic <N> --issue <M>` in `status:in-progress`.

If any check fails, amend `plan.md` first — **do not** launch overlapping builders and hope merge resolves it.

---

## 4. Phase 2 — Disjoint Execution, Single Integration & Verification
1. Launch parallel L2 builders (`org_bus.py launch-one --level L2`) or intra-L2 workers (`swarm{action:"add", model:"<models.worker>", workspace:"inherit"}`) strictly against frozen `plan.md` contracts.
2. Each builder commits on its own branch inside `<worktree_root>` (no unapproved pushes if L1 consolidates).
3. Integrate child branches **once** onto the integration branch (`@integrator` checks `git diff --name-only` disjointness first).
4. Run **one** independent verification pass (`@verifier`) covering targeted tests, full suite, and `python -B scripts/check_public_hygiene.py`.
5. Record friction receipts for `/rsi-loop` in `deliverable.md`.
