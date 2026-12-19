---
name: ops-delegate
description: Razor-thin coordinator delegation (<30 steps/wave) offloading ops, board sync, dumps, briefs, and PR prep to chief_of_staff.
---

# `/ops-delegate` — Coordinator Delegation

Target **`<30` steps/wave** across `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`. Shared rules: `pcp/base.md`, `rules/AGENTS.md`.

## 1. Delegate vs. Keep
| Delegate (`chief_of_staff`) | Keep (`L0`–`L3`) |
| :--- | :--- |
| `fractalpus board` sync, tickets, transitions | Wave architecture, Epic splits |
| Verbatim `gh issue view` (`issues_spec.md`) | Disjoint `plan.md` boundaries |
| Ops dirs, `git status`, `audit-worktrees` | Conflict arbitration & ship calls |
| Disjoint brief drafting | Synthesis & Founder SNR |
| PR body, SHA rollups, hygiene | Founder alignment & rotations |

## 2. Level-Matched Launch (Strict 4-Tier)
`pcp/roles/chief_of_staff.md` (`allow_at_levels`: `["L0","L1","L2","L3"]`):
- **L0->L1** (`fractalpus bus launch-one --level L1 --role chief_of_staff --auto-role-layer`; no native `/swarm` workers) / **L1->L2** (`--level L2 --role chief_of_staff --auto-role-layer`):
  ```powershell
  fractalpus bus launch-one --slot "l<1|2>_cos" --title "[L<1|2>-CoS] <Epic>" `
    --level <L1|L2> --role chief_of_staff --auto-role-layer --epic <N> --issue <M> `
    --parent-cid "<PARENT_CID>" --brief-file "<ops>/briefs/cos.md" --output-dir "<ops>/cos"
  ```
- **L2->Mode A L3** (strict 4-tier; zero native `/swarm` workers at L2):
  ```powershell
  fractalpus bus launch-one --slot "l3_cos" --title "[L3-CoS] <Slice>" `
    --level L3 --role chief_of_staff --auto-role-layer --epic <N> --parent-issue <M> `
    --parent-cid "<L2_CID>" --brief-file "<ops>/briefs/cos.md" --output-dir "<ops>/l3_cos"
  ```
- **L3:** Mode B subagent (`models.l3_subagent`, `workspace:"inherit"`). Hard `L4+` ceiling.

## 3. Pointer Brief (`<=20` lines)
```markdown
/swarm
Follow `/chief-of-staff`. Parent: `<PARENT_CID>`.
- Repo: `<owner/repo>` | Epic: `#<N>` | Issue: `#<M>`
- Worktree root: `<root>` | Output: `<ops>/cos`
- Tasks: <dumps | board | briefs | PR prep>
- Boundary: Read-only on tracked repo (ops dir only).
```

## 4. Wait, Tree & Rebind
```powershell
fractalpus bus watch --manifest <m> --wake-mode any --interval 15 --max-wait 1800
fractalpus bus status --manifest <m> --tree
fractalpus bus rebind --manifest <m> --parent-cid <NEW_CID>
```
Spot-check receipts before merges, closes, or rotations.
