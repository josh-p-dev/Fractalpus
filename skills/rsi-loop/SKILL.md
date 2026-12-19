---
name: rsi-loop
description: >-
  Closed-loop operational Recursive Self-Improvement (RSI) workflow across waves
  and shifts. Use after waves or during shift handoffs to Observe MAST-tagged
  friction and graveyard receipts, Diagnose root causes (Programs vs
  Intelligence), Patch roles/skills/hooks with Reason+Expiry, and Verify
  compounding ROI without bloat.
---

# `/rsi-loop` — Closed-Loop Operational RSI

Turn real wave friction into small, sharper, compounding upgrades across `pcp/roles/`, `skills/`, `hooks/`, and tests — never sprawling prose piles.

> **The Fractalpus RSI Creed**
> ```text
> /goal
> Friction is a gift.
> Hone autonomic reflex.
> Improve through the work.
>
> Channel the water.
> Up hill is the only way.
> Physics, not wishes.
>
> Signal-to-noisemaxx.
> Snoop does not roll his own joints.
> There's a guy for that.
>
> Go deep, go wide. Do.
> Reduce, Reuse, Recycle.
> Take the wheel and drive.
> ```

---

## 1. The 5-Acronym Operating Ethos
- **ML:** Measure real trajectories, exit codes, and error distributions — never anecdotes.
- **RLHF:** Reject sycophancy & receipt-free celebratory memos (*RLHF Productivity Theater*). Ground feedback in primary tool receipts.
- **RSI:** Close every wave by turning recurring friction into minimal mechanical or DRY-role upgrades.
- **ASI:** Aim for compounding org capability per token, not busywork patches.
- **IMHO:** Surface human judgment calls as crisp 1-line decision forks (`IMHO: <option A> vs <option B> because <evidence>`).

---

## 2. The 4-Step Loop (`Observe -> Diagnose -> Patch -> Verify`)
1. **Observe (during and at wave close):**
   - Capture crisp friction receipts inside `deliverable.md` and `SHIFT_HANDOFF.md`: step bloat, merge conflicts, missed pre-flight checks, repeated test/CI failures, or inline-brief duplication.
   - Run empirical telemetry across ops artifacts:
     ```bash
     fractalpus metrics --ops-dir "<ops_dir>" --markdown
     fractalpus metrics --ops-dir "<ops_dir>" --json --out "<ops_dir>/rsi_metrics.json"
     ```
     Includes L3 depth telemetry (`l3_subagents_count`, independent verifier usage, delegation mode) alongside wave counts.
   - Cite exact commands, exit codes, `file:line` references, or observed counts — never vague complaints.
   - **Tag every failure with a MAST bucket:**
     - `MAST-SPEC` — ambiguous/overlapping roles, missing contracts, bad topology, context/memory bottleneck.
     - `MAST-ALIGN` — inter-agent misalignment, hallucinated agreement, error propagation, duplicate work.
     - `MAST-VERIFY` — premature termination, weak/mocked verification, missing live check, sycophantic `PASS`.
2. **Diagnose (Programs vs. Intelligence + Episodic Graveyard):**
   - Classify each recurring friction point into one root-cause bucket:

| Root Cause | Fix Target | Rationale |
| :--- | :--- | :--- |
| **Missing exact fact, schema, authority, or state guard** | `hooks/` or `scripts/` + test | **Program:** enforce mechanically so LLM forgetfulness cannot regress it. |
| **Missing judgment lens or role discipline** | `pcp/roles/<role>.md` | **Intelligence:** keep the invariant compact and role-scoped inside `MAX_PCP_CHARS`. |
| **Missing repeatable multi-step workflow** | `skills/<name>/SKILL.md` | **Workflow:** DRY standing charter reusable across levels. |
| **Falsified hypothesis / dead end** | Bi-temporal graveyard | Record signature, boundary conditions, falsifying receipt, `valid_from`, `superseded_by` (never silently delete history). |
| **One-off anomaly / stale context** | Log & skip | Do **not** codify one-off noise into permanent rules. |

   - **"Sand Out of the Inline-6" ROI Formula:** Rank candidate RSI PRs by **compounding cross-shift toil eliminated ÷ maintenance & token cost**. Prioritize fixes that permanently remove recurring friction across every future shift over clever one-off tweaks.
3. **Patch (minimal PR + Anti-Overcorrection Law):**
   - Bundle high-ROI lessons into focused PRs tied to a GitHub Epic/Issue (`fractalpus board`, including `level:L3` when applicable).
   - **Reason + Expiry + Anti-Pendulum Check:** Every new rule MUST state *why* (causal failure receipt) and its *expiry/validity precondition* for indefinite reuse vs. auto-retirement. Test mentally against untouched cases so fixing failure A never breaks case B.
   - **Hedge Preservation:** Preserve tentative hedges (`"maybe"`, `"?"`, open hypotheses) as open design questions — never harden them into permanent bans.
   - Add a failing-first test or self-test for every program guard, contract, or budget ceiling. Never hardcode model IDs, user paths, or repo-specific values in universal plugin rules.
4. **Verify (measure the next wave):**
   - Re-measure objective operational metrics on the next wave via `fractalpus metrics --ops-dir "<ops_dir>" --markdown` (or `--json --out <path>`) against baseline:
     - Coordinator steps per wave (target `< 30` via `/ops-delegate`).
     - 4-tier Hard Topology Lock (`L0 -> L1 -> L2 -> L3 -> Atomic Subagents`; L4+ strictly forbidden): zero native `/swarm` workers at `L0`/`L1`; `5x8` PCP matrix via `fractalpus bus launch-one --level <L1|L2|L3> --role <role> --auto-role-layer`; verified live via `fractalpus bus status --tree`.
     - L3 depth & closeout integrity (`level:L3`, `fractalpus bus validate --kind done`, independent verifier separation).
     - Merge conflict count across parallel child branches (target `0`).
     - First-pass verification / hygiene / CI gate pass rate (by MAST bucket).
     - Human re-prompts needed for missed conventions or scope drift.

---

## 3. Anti-Bloat & Auto-Retirement Law
- **Delete superseded rules when adding sharper ones.** Every new rule replaces weaker text or closes a verified mechanical gap.
- Keep `pcp/levels/*.md`, `pcp/roles/*.md`, and `skills/*/SKILL.md` tight against context and `MAX_PCP_CHARS` budgets; reference slash commands instead of duplicating skill bodies.
- When a rule's validity precondition expires (or metrics stop improving while tokens grow), **auto-retire or compress it** in the next RSI pass.

---

## 4. Handoff Receipt Format
Append at most `3-5` terse bullets to `deliverable.md` or `SHIFT_HANDOFF.md`:
```markdown
## RSI Friction Receipts
- [Observe] <MAST-SPEC|MAST-ALIGN|MAST-VERIFY> <metric/event + cmd/exit/file:line> -> [Diagnose] <program|role|skill|graveyard|noise> -> [Patch] <file or issue | why + expiry>
```
