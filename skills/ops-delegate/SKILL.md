---
name: ops-delegate
description: >-
  Razor-thin coordinator delegation pattern (<30 steps/wave target). Use at L0
  and L1 to offload gh_board.py bookkeeping, verbatim issue dumps, worktree
  setup/cleanup, brief drafting, PR prep, and closeout receipts to the DRY
  chief_of_staff role using level-matched org_bus.py launches.
---

# `/ops-delegate` — Razor-Thin Coordinator Delegation

Keep L0 and L1 coordinators razor-thin (**`< 30` steps/wave target**). Reserve coordinator context strictly for strategic decomposition, cross-lane conflict checks, decision synthesis, and Founder SNR.

---

## 1. What to Delegate vs. What Coordinators Keep
| Delegate to `chief_of_staff` (`/chief-of-staff`) | Keep at Coordinator (`L0` / `L1`) |
| :--- | :--- |
| `gh_board.py` board snapshots, ticket creation, `in-progress`/`in-review`/`close` transitions | Wave architecture, priority trade-offs, and Epic decomposition |
| Verbatim `gh issue view` dumps into `issues_spec.md` | Approving/rejecting disjoint `plan.md` ownership boundaries |
| Ops directory creation, `git status` and worktree setup/cleanup checks | Cross-lane conflict arbitration and P0/P1 ship/no-ship calls |
| Phase 2 L2 brief drafting from frozen `plan.md` + `issues_spec.md` | Synthesizing verified evidence upward & protecting Founder SNR |
| PR description assembly, exact SHA/receipt rollups, closeout hygiene | Direct Founder alignment and shift-rotation triggers |

---

## 2. Level-Matched Launch Rule (Founder Hard Topology Lock!)
**ZERO native `/swarm` workers (`swarm{action:"add"}`) at L0 OR L1 — EVER!** Every role (`chief_of_staff`, `researcher`, `architect`, `skeptic`, `verifier`, `integrator`, `builder`) is **DRY and defined once** in `pcp/roles/<role>.md` — never paste 100-line one-off inline briefs:

- **At `L0` (spawns ONLY independent `L1` conversations):**
  Launch `L1-Chief-of-Staff` via `org_bus.py` (full L1 isolation, shift rotation, role-aware cheap routing — NEVER native `/swarm` workers):
  ```powershell
  python -B "<PLUGIN_ROOT>/scripts/org_bus.py" launch-one `
    --level L1 --role chief_of_staff `
    --slot "l1_chief_of_staff" `
    --title "[L1-CoS] <Wave/Epic Ops>" `
    --epic <N> --issue <M> `
    --brief-file "<ops_dir>/briefs/cos.md" `
    --output-dir "<ops_dir>/l1_chief_of_staff"
  ```
- **At `L1` (spawns ONLY independent `L2` conversations):**
  Launch `L2-Chief-of-Staff` via `org_bus.py` (NEVER native `/swarm` workers at L1):
  ```powershell
  python -B "<PLUGIN_ROOT>/scripts/org_bus.py" launch-one `
    --level L2 --role chief_of_staff `
    --slot "l2_chief_of_staff" `
    --title "[L2-CoS] <Epic Ops>" `
    --epic <N> --issue <M> `
    --brief-file "<ops_dir>/briefs/cos.md" `
    --output-dir "<ops_dir>/l2_chief_of_staff"
  ```
- **At `L2` (ONLY level allowed native `/swarm` workers):**
  Compose the exact same `chief_of_staff` role identically (`pcp/roles/chief_of_staff.md` + `/chief-of-staff`) as a leaf worker (`workspace:"inherit"`) whenever ops bookkeeping warrants offload.

---

## 3. Minimal Pointer Brief (`<= 20` lines)
Because `/chief-of-staff` carries the standing charter, your launch brief only supplies live coordinates:
```markdown
/swarm
Follow `/chief-of-staff`. Parent CID: `<PARENT_CID>`.
- Repo: `<owner/repo>` | Epic: `#<N>` | Issues: `#<A>, #<B>, #<C>`
- Worktree root: `<worktree_root>` | Output dir: `<ops_dir>/cos`
- Requested tasks: <verbatim dump | board transitions | brief drafting | PR prep>
- Write boundary: Read-only on tracked repo files (ops dir only).
```

---

## 4. Zero-Token Waiting & Receipt Check
- Park on `org_bus.py watch` (`WaitMsBeforeAsync=500`) or incoming `send_message` — zero polling loops.
- Accept `chief_of_staff` output only as terse bullet receipts with exact exit codes, SHAs, and paths; spot-check before acting on irreversible transitions (merges, closes, rotations).
