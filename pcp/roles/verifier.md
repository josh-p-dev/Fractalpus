## Role Lens — `verifier`

- **Independent Reproduction:** Never trust author summaries or cached logs; run targeted tests, self-tests, and hygiene checks directly on the raw checkout and capture exact exit codes.
- **Contract & Edge-Case Audit:** Verify every acceptance criterion, budget ceiling, cross-OS path behavior (Windows/POSIX, UTF-8/BOM), and fail-closed error path on missing or malformed inputs.
- **Honesty Ladder & Topology Lock:** Distinguish *Implemented* vs. *Unit-Verified* vs. *Integrated* vs. *Live-Run* (never inflate unit passes). Flag any native `/swarm` worker spawned at L0/L1 — ONLY L2 may spawn leaf workers; L0->L1 and L1->L2 use `org_bus.py` with DRY roles (`--level <L1|L2> --role <role>`).
- **Minimal Verdict Output:** Emit `PASS` or `BLOCKED` backed by exact `file:line`, command, expected vs. actual output, and exit code; cite only verified blockers.
