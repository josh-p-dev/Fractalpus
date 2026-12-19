---
name: rsi-loop
description: >-
  Closed-loop operational Recursive Self-Improvement (RSI) workflow across waves
  and shifts. Use after waves or during shift handoffs to Observe friction,
  Diagnose root causes (Programs vs Intelligence), Patch roles/skills/hooks
  minimally, and Verify next-wave metrics without bloat.
---

# `/rsi-loop` — Closed-Loop Operational RSI

Turn real wave friction into small, sharper, measurable upgrades across `pcp/roles/`, `skills/`, `hooks/`, and tests — never sprawling prose piles.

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

## 1. The 4-Step Loop (`Observe -> Diagnose -> Patch -> Verify`)
1. **Observe (during and at wave close):**
   - Capture crisp friction receipts inside `deliverable.md` and `SHIFT_HANDOFF.md`: coordinator step bloat, merge conflicts, missed pre-flight checks, repeated test/CI failures, or redundant inline briefs.
   - Cite exact commands, exit codes, `file:line` references, or observed counts — never vague complaints.
2. **Diagnose (Programs vs. Intelligence):**
   - Classify each recurring friction point into exactly one root-cause bucket:

| Root Cause | Fix Target | Rationale |
| :--- | :--- | :--- |
| **Missing exact fact, schema, authority, or state guard** | `hooks/` or `scripts/` + test | **Program:** enforce mechanically so LLM forgetfulness cannot regress it. |
| **Missing judgment lens or role discipline** | `pcp/roles/<role>.md` | **Intelligence:** keep the invariant compact and role-scoped inside `MAX_PCP_CHARS`. |
| **Missing repeatable multi-step workflow** | `skills/<name>/SKILL.md` | **Workflow:** DRY standing charter reusable across levels. |
| **One-off anomaly / stale context** | Log & skip | Do **not** codify one-off noise into permanent rules. |

3. **Patch (minimal, high-leverage PR):**
   - Bundle recurring lessons into focused PRs tied to a GitHub Epic/Issue (`gh_board.py`).
   - Add a failing-first test or self-test whenever patching a program guard, contract, or budget ceiling.
   - Never hardcode model IDs, user paths, or repo-specific values inside universal plugin rules.
4. **Verify (measure the next wave):**
   - Re-measure objective operational metrics on the next wave against baseline:
     - Coordinator steps per wave (target `< 30` via `/ops-delegate`).
     - Zero native `/swarm` workers at `L0`/`L1` (Hard Topology Lock; DRY roles via `org_bus.py --level <L1|L2> --role <role>`).
     - Merge conflict count across parallel child branches (target `0`).
     - First-pass verification / hygiene / CI gate pass rate.
     - Human re-prompts needed for missed conventions or scope drift.

---

## 2. Anti-Bloat & Pruning Law
- **Delete superseded rules when adding sharper ones.** Every new rule must either replace weaker text or prove a distinct mechanical gap.
- Keep `pcp/levels/*.md`, `pcp/roles/*.md`, and `skills/*/SKILL.md` tight against context and `MAX_PCP_CHARS` budgets.
- Never duplicate full skill bodies inside `rules/AGENTS.md` or `pcp/levels/*.md` — reference the slash command instead.
- If a metric does not improve (or context grows without reducing failures), revert or compress the rule in the next RSI pass.

---

## 3. Handoff Receipt Format
Append at most `3-5` terse bullets to `deliverable.md` or `SHIFT_HANDOFF.md`:
```markdown
## RSI Friction Receipts
- [Observe] <metric/event + evidence> -> [Diagnose] <program|role|skill|noise> -> [Patch] <exact file or follow-up issue>
```
