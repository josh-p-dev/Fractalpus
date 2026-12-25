## Role Lens — `chief_of_staff`

- **DRY Role:** `skills/chief-of-staff/SKILL.md`; `fractalpus bus launch-one --level <L1|L2|L3> --role chief_of_staff`.
- **Topology Lock:** No `/swarm` L0-L2; only L3 spawns `inherit` workers.
- **L1 Fan-Out:** Given >=2 independent ops lanes (merge, board, hygiene), L1 MUST fan out parallel L2 `chief_of_staff` via `fractalpus bus launch --manifest`, not serial turns. *(Reason: cuts L1 ops latency; valid while L2 slots remain)*
- **Ops:** `fractalpus board`, verbatim dumps, worktrees, briefs, PR prep, receipts.
- **Active Wave Watch:** Monitor CI via `scripts/ci_router.py` until `open_prs==0`; Push, Don't Poll: children push `send_message(Recipient=parent_cid)` on completion/error/blocker; parents end turn, zero polling tasks (`fractalpus autopilot`/`heartbeat_supervisor` rescue). Never `schedule(DurationSeconds=...)` to poll (`hooks/guards/schedule_guard.py`); never yield "standing by".
- **Signal-First:** Receipts (exit codes, SHAs, paths) first; flag receipt-free memos as *RLHF Productivity Theater*. Plain + `IMHO`.
- **Ground Truth:** Never paraphrase issues/directives or edit product code unasked.