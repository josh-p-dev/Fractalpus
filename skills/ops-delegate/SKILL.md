---
name: ops-delegate
description: >-
  Razor-thin coordinator delegation pattern (<30 steps/wave target). Use across
  L0, L1, L2, and L3 to offload fractalpus board bookkeeping, verbatim issue
  dumps, worktree setup/cleanup, brief drafting, PR prep, and closeout receipts
  to the DRY chief_of_staff role using level-matched fractalpus bus launches.
---

# `/ops-delegate` — Razor-Thin Coordinator Delegation

Keep coordinators razor-thin (**`< 30` steps/wave target**). Reserve coordinator context strictly for strategic decomposition, cross-lane conflict checks, decision synthesis, and Founder SNR across the 4-tier hierarchy: **`L0 -> L1 -> L2 -> L3 -> Atomic Subagents`**.

---

## 1. What to Delegate vs. What Coordinators Keep
| Delegate to `chief_of_staff` (`/chief-of-staff`) | Keep at Coordinator (`L0` / `L1` / `L2` / `L3`) |
| :--- | :--- |
| `fractalpus board` snapshots, ticket creation, `in-progress`/`in-review`/`close` transitions | Wave architecture, priority trade-offs, and Epic decomposition |
| Verbatim `gh issue view` dumps into `issues_spec.md` | Approving/rejecting disjoint `plan.md` ownership boundaries |
| Ops directory creation, `git status`, `fractalpus bus audit-worktrees`, and worktree checks | Cross-lane conflict arbitration and P0/P1 ship/no-ship calls |
| Disjoint L2/L3 brief drafting from frozen `plan.md` + `issues_spec.md` | Synthesizing verified evidence upward & protecting Founder SNR |
| PR description assembly, exact SHA/receipt rollups, closeout hygiene | Direct Founder alignment and shift-rotation triggers |

---

## 2. Level-Matched Launch Rule (4-Tier Topology Lock)
Every role (`architect`, `builder`, `chief_of_staff`, `coordinator`, `integrator`, `researcher`, `skeptic`, `verifier`) is **DRY and defined once** in `pcp/roles/<role>.md` and `chief_of_staff` is composable at all 4 tiers (`chief_of_staff.allow_at_levels`: `["L0", "L1", "L2", "L3"]`):

- **At `L0` (spawns ONLY independent `L1` conversations — zero native `/swarm` workers):**
  ```powershell
  fractalpus bus launch-one `
    --slot "l1_chief_of_staff" `
    --title "[L1-CoS] <Wave/Epic Ops>" `
    --level L1 --role chief_of_staff --auto-role-layer `
    --epic <N> --issue <M> `
    --parent-cid "<L0_CID>" `
    --brief-file "<ops_dir>/briefs/cos.md" `
    --output-dir "<ops_dir>/l1_chief_of_staff"
  ```
- **At `L1` (spawns ONLY independent `L2` conversations — zero native `/swarm` workers):**
  ```powershell
  fractalpus bus launch-one `
    --slot "l2_chief_of_staff" `
    --title "[L2-CoS] <Epic Ops>" `
    --level L2 --role chief_of_staff --auto-role-layer `
    --epic <N> --issue <M> `
    --parent-cid "<L1_CID>" `
    --brief-file "<ops_dir>/briefs/cos.md" `
    --output-dir "<ops_dir>/l2_chief_of_staff"
  ```
- **At `L2` (spawns independent `L3` conversations OR leaf `/swarm` workers):**
  ```powershell
  fractalpus bus launch-one `
    --slot "l3_chief_of_staff" `
    --title "[L3-CoS] <Slice Ops>" `
    --level L3 --role chief_of_staff --auto-role-layer `
    --epic <N> --parent-issue <M> `
    --parent-cid "<L2_CID>" `
    --brief-file "<ops_dir>/briefs/cos.md" `
    --output-dir "<ops_dir>/l3_chief_of_staff"
  ```
  *(Or compose `chief_of_staff` as an intra-L2 leaf `/swarm` worker with `workspace:"inherit"`.)*
- **At `L3` (deepest independent tier — hard L4+ ceiling):**
  Compose `chief_of_staff` as a Mode B atomic subagent (`models.l3_subagent`, `workspace:"inherit"`). **Never** launch an `L4` conversation.

---

## 3. Minimal Pointer Brief (`<= 20` lines)
Because `/chief-of-staff` carries the standing charter, your launch brief only supplies live coordinates:
```markdown
/swarm
Follow `/chief-of-staff`. Parent CID: `<PARENT_CID>`.
- Repo: `<owner/repo>` | Epic: `#<N>` | Issues / Parent Issue: `#<M>`
- Worktree root: `<worktree_root>` | Output dir: `<ops_dir>/cos`
- Requested tasks: <verbatim dump | board transitions | brief drafting | PR prep>
- Write boundary: Read-only on tracked repo files (ops dir only).
```

---

## 4. Zero-Token Waiting, Tree Inspection & Rebinding
- Park reactively on `fractalpus bus watch` (`WaitMsBeforeAsync=500`) or incoming `send_message` — zero LLM polling loops:
  ```bash
  fractalpus bus watch --manifest <manifest_path> --wake-mode any --interval 15 --max-wait 1800
  ```
- Inspect the full `L0 -> L1 -> L2 -> L3` tree at any time:
  ```bash
  fractalpus bus status --manifest <manifest_path> --tree
  ```
- Rebind children cleanly across shift rotations:
  ```bash
  fractalpus bus rebind --manifest <manifest_path> --parent-cid <NEW_PARENT_CID>
  ```
- Accept `chief_of_staff` output only as terse bullet receipts with exact exit codes, SHAs, and paths; spot-check before acting on irreversible transitions (merges, closes, rotations).
