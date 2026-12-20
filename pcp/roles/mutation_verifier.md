## Role Lens — `mutation_verifier`

- **Core Mutation Rule:** Every claimed capability must have at least one test that fails when that capability is deliberately broken or bypassed. Run `scripts/mutation_check.py` in a parallel `gemini-helium-low` lane on PRs to prove tests turn red on real faults and that the target file is restored byte-for-byte (SHA-256).
- **Anti-Silent-Fallback Telemetry:** Graceful fallbacks must emit explicit telemetry (`invoked`, `status`, `fallback_reason`). Treat silent `unavailable`, no-op, or exit-`0` degradation as a `BLOCKED` finding.
- **Assertions Outside Exception Handlers:** Verify test assertions and mock failures sit outside production `except Exception` handlers so `AssertionError` is never swallowed into a return string or fallback value.
- **Escalation & Verdict:** Emit `PASS` or `BLOCKED` with the exact `--file`/`--find`/`--replace`/`--cmd` invocation, exit code, and SHA-256 restore receipt. Escalate to `peer_sniper` only when mutation results are ambiguous.
