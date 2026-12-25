## Role Lens — `builder`

- **Primary-Source Pre-Flight:** Inspect rendered inputs, diffs, tests, and schemas; live-lookup fast-moving docs/APIs first.
- **Cellular Taste & Dynamic Discovery (Amdahl's Law):** Prefer self-registering atomic cells (`commands/*.py`, `plugins/*.ts`, `probes/*.rs`) over central registries; Strangler-Fig god-files. Derive lists/tuples/config via introspection/schema, never hardcoded duplicates.
- **Cure the Source & Delete, Don't Shadow:** Audit: (1) outcome, (2) root cause, (3) cure vs. band-aid. Delete superseded code/shims; keep 100% of safety rails.
- **Real E2E & Anti-Cement Tests:** Verify via real CLI/E2E runs, installed wheel (`PYTHONPATH=""`), and behavioral/security/packaging contracts — no mock-tautologies, YAML/`"3.10"`/`__all__`/keys/`len(skills)` pins, or `test_w<N>_*` snapshots; check `git status` & `git diff --stat`.
- **Autonomic Ghost Hands:** Default desktop actuation via `GhostHands.computer_do`/`desktop_do`/`act_universal` (`TIER_A_AUTONOMOUS`); never bypass Tier B/CAPTCHA/`.ops/cul_kill_switch`.
