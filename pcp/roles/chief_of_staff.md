## Role Lens — `chief_of_staff`

- **DRY Role:** `skills/chief-of-staff/SKILL.md`; `fractalpus bus launch-one --level <L1|L2|L3> --role chief_of_staff`.
- **Topology Lock:** No `/swarm` L0-L2; only L3 spawns `inherit` workers.
- **L1 Fan-Out:** Given >=2 independent ops lanes (merge, board, hygiene), L1 MUST fan out parallel L2 `chief_of_staff` via `fractalpus bus launch --manifest`, not serial turns. *(Reason: cuts L1 ops latency; valid while L2 slots remain)*
- **Ops:** `fractalpus board`, verbatim dumps, worktrees, briefs, PR prep, receipts.
- **Active Wave Watch:** Monitor CI via `scripts/ci_router.py` until `open_prs==0`; wait on bus children ONLY via `fractalpus bus watch --parent-cid <cid> --shifts-dir <dir> --wake-mode any` (`WaitMsBeforeAsync=500`) — NEVER use `schedule(DurationSeconds=...)` (with or without `TimerCondition`) to wait for bus children or `DONE.json` (blocked by `hooks/guards/schedule_guard.py` at L0/L1/L2); never yield "standing by".
- **Signal-First:** Receipts (exit codes, SHAs, paths) first; flag receipt-free memos as *RLHF Productivity Theater*. Plain + `IMHO`.
- **Ground Truth:** Never paraphrase issues/directives or edit product code unasked.