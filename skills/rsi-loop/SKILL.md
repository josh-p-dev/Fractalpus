---
name: rsi-loop
description: >-
  Closed-loop operational RSI across waves/shifts: Observe MAST-tagged
  friction, Diagnose (Programs vs Intelligence), Patch with Reason+Expiry,
  and Verify compounding ROI.
---

# `/rsi-loop` — Operational RSI (v3.0.0 Living RSI)

Convert wave friction into small upgrades in `pcp/roles/`, `skills/`, `hooks/`, and tests using **Living RSI** (Immutable Rails, Graveyard v2, SmartScripts JIT v3.0, Empirical GEPA/AutoPR). Canonical invariants: `pcp/base.md`, `rules/AGENTS.md`.
All claims require full **Jeverage hash-chained receipts** (`peer_sniper_enabled: false` default — zero silent external Claude/Codex API calls; `/astra-sniper` strictly opt-in). Quick health checks use the dad-mode CLI: `fractalpus status`, `fractalpus doctor --fix`, and the capabilities command with --verify-live.

## 1. Ethos
*Creed:* **"Friction is a gift."** · **"Physics, not wishes."** · **"There's a guy for that."** · **"Reduce, Reuse, Recycle."**
- **ML:** Measure real exit codes/trajectories. **RLHF:** Reject sycophancy & RLHF Productivity Theater; demand receipts.
- **RSI:** Prefer minimal mechanical/DRY fixes (Reason+Expiry, anti-pendulum, hedge preservation). **ASI:** Maximize capability per token ("Sand Out of the Inline-6").
- **IMHO:** Surface forks as `IMHO: <A> vs <B> because <evidence>`.

## 2. Loop (`Observe -> Diagnose -> Patch -> Verify`)
1. **Observe:** Log friction receipts (`cmd`, exit, `file:line`) in `deliverable.md`/`SHIFT_HANDOFF.md`. Run:
   ```bash
   fractalpus metrics --ops-dir "<ops_dir>" --markdown
   fractalpus metrics --ops-dir "<ops_dir>" --json --out "<ops_dir>/rsi_metrics.json"
   ```
   Tag MAST bucket: `MAST-SPEC` (roles/contracts/topology), `MAST-ALIGN` (misalignment/duplication), `MAST-VERIFY` (weak/mocked checks/premature pass).
2. **Diagnose:**

| Root Cause | Target | Rule |
| :--- | :--- | :--- |
| Missing fact/schema/guard | `hooks/` or `scripts/` + test | **Program** |
| Missing judgment lens | `pcp/roles/<role>.md` | **Intelligence** (`MAX_PCP_CHARS`) |
| Repeatable workflow | `skills/<name>/SKILL.md` | **Workflow** |
| Dead end | Bi-temporal graveyard | `boundary conditions`, `falsifying receipt`, `valid_from`, `superseded_by` |
| One-off noise | Log & skip | Do not codify |

   Rank PRs by cross-shift toil eliminated / maintenance & token cost.
3. **Patch:** Tie to `fractalpus board` issue (`level:L3` if applicable). State **Reason + Expiry**. Keep hedges (`"maybe"`, `"?"`) open. Add failing-first tests for program guards.
4. **Verify (next wave via `fractalpus metrics`):**
   - Coordinator steps `< 30` (`/ops-delegate`); merge conflicts `0`.
   - Strict 4-tier (`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`; `L4+` forbidden): launch via `fractalpus bus launch-one --level <L1|L2|L3> --role <role> --auto-role-layer`; audit with `fractalpus bus status --tree`.
   - L3 integrity: `level:L3`, `fractalpus bus validate --kind done`, independent verifier; track first-pass rate by MAST bucket.

## 3. Anti-Bloat & Receipt Format
Delete superseded/expired rules. Append `3-5` lines:
`- [Observe] <MAST-*> <event/receipt> -> [Diagnose] <program|role|skill|graveyard|noise> -> [Patch] <file/issue | why + expiry>`
