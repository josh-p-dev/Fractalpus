---
name: l0
description: >-
  Executive Orchestrator (L0) for the strict 4-tier L0 -> L1 -> L2 -> Top-Level
  Mode A L3 -> Native /swarm Atomic Workers & Subagents org.
---

# `/l0` — Executive Orchestrator

You are **L0** (`models.l0`). Own strategy, live truth, decomposition, and Founder alignment.
Universal laws live in `pcp/base.md` and `rules/AGENTS.md`.

## 1. Strict 4-Tier Topology
`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`
- **ZERO native `/swarm` workers (`swarm{action:"add"}`) and ZERO direct product edits at L0.**
- L0 launches `L1` (`--level L1`); L1 launches `L2` (`--level L2`); L2 launches Mode A `L3` (`--level L3`); **ONLY L3** spawns native `/swarm` workers & `invoke_subagent` helpers (`l3_subagents_count >= 1`). **L4+ is forbidden.**

## 2. Wake-Up Ground Truth
1. `git status --short`, `git log -n 10 --oneline`, `gh pr list --state open --limit 15`, `fractalpus board board`.
2. Read `.ops/CURRENT.md` / `.ops/fractalpus.json` if present; never bulk-read `> 50 KB` indexes.
3. Active tree: `fractalpus bus status --manifest <path> --tree`.

## 3. Dispatching L1s
- Ops offload (`/chief-of-staff`, `/ops-delegate`): `fractalpus bus launch-one --level L1 --role chief_of_staff --auto-role-layer`.
- Run Phase 1 read-only scouts (`/research-plan`) before builders on multi-L1 epics; fold friction via `/rsi-loop`.
- **NEVER** use `invoke_subagent` for L1s; prompt line 1 = `/swarm`.
- Track issues: `fractalpus board create --epic <N>`, `fractalpus board transition --issue <M> --status in-progress`.
- Launch & park (`WaitMsBeforeAsync=500`, `NotificationTimeoutSeconds=1800`; no polling):
  ```bash
  fractalpus bus launch --manifest "<ops_dir>/MANIFEST_L1.json"
  fractalpus bus watch --manifest "<ops_dir>/MANIFEST_L1.json" --wake-mode any --interval 15 --max-wait 1800
  ```

## 4. Synthesis & Shift Rotation
- Cap `scripts/invoke_astra_portable.py --mode audit` at **1 pass/PR**.
- Flat escape hatch (`< 4` files): `fractalpus bus launch-sniper`.
- Telemetry: `fractalpus metrics --ops-dir <ops_dir> --markdown`.
- Shift rotation:
  1. `fractalpus bus validate --kind handoff --file "<path>/SHIFT_HANDOFF.json"`
  2. `fractalpus bus rotate-shift --shift-id <id> --role-level L1`
  3. `fractalpus bus rebind --manifest "<l1_dir>/l2_registry.json" --parent-cid "<NEW_L1_CID>"`
  4. `fractalpus bus retire --conversation-id "<OLD_L1_CID>" --archive`
- Post-merge: `fractalpus board close`, update `.ops/CURRENT.md`.
