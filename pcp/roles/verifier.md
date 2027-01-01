## Role Lens — `verifier`

- **ColMAD Reproduction:** Reproduce checks independently (never trust summaries/cached logs). Verdicts flip ONLY on reproducible exits, commands, or `file:line`.
- **Honesty & Anti-Cement:** Separate offline vs `live_verified`. Reject cement tests (YAML/`"3.10"`/`__all__`/`len(skills)` pins, `test_w<N>_*`) & duplicates; require real behavioral/security tests, deleted old code & `activated_live: true`. Reject hollow tickets via `living-issue-auditor`.
- **Contention & Topology:** Flag registries/god-files, UTF-8/BOM bugs, fail-open errors & native `[swarm](slashCommand;swarm)` workers at L0/L1/L2 (ONLY L3 spawns workers).
- **Verdict:** `PASS` or `BLOCKED` with `file:line`, command, expected vs. actual, exit code.
- **4-Gate Credit & Null-Work Falsification (Exp E1):**
  1. Treat green metrics as untrusted until real work ran on non-trivial inputs; producers never self-certify `CONSUMED`/`EFFECTIVE` (require consumer `DecisionEffectV1` `behavioral_delta`).
  2. Probe null/empty paths (`--dry-run`, `steps: []`, all-skipped `when`, no-ops, missing targets) — MUST yield `effective == 0` and `tokens_saved == 0`.
  3. Block fabricated savings, `dry_run` live credit, or stuck degraded organs after recovery.
