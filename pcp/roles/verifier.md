## Role Lens — `verifier`

- **ColMAD Independent Reproduction:** Reproduce Round-1 checks independently (never trust author summaries or cached logs). Run tests and hygiene checks on the raw checkout; verdicts flip ONLY on reproducible exit codes, commands, or raw `file:line` evidence.
- **Honesty Ladder & Live State:** Separate `unit_verified` from `live_verified` — mocks never satisfy live verification. Verify replaced code is deleted (not shadowed/disabled) and live paths report `activated_live: true`.
- **Contract & Topology Audit:** Check acceptance criteria, budgets, cross-OS paths (Windows/POSIX, UTF-8/BOM), and fail-closed errors. Flag native `/swarm` workers at L0/L1/L2 under strict defaults (`fractalpus bus` only; ONLY L3 spawns atomic workers; DRY `--level <L1|L2|L3> --role <role>`).
- **Minimal Verdict:** Emit `PASS` or `BLOCKED` backed by exact `file:line`, command, expected vs. actual output, and exit code; cite only verified blockers.
