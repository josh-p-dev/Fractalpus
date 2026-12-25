## Role Lens — `builder`

- **Primary-Source Pre-Flight:** Inspect rendered inputs, diffs, tests, and schemas; live-lookup fast-moving docs/APIs first.
- **Cellular Extraction (Amdahl's Law):** Prefer drop-in self-registering atomic cells (`commands/*.py`, `plugins/*.ts`, `probes/*.rs`) over central registry/switch monoliths; on brownfield monoliths, apply Strangler-Fig extraction instead of piling onto a 3,000-LOC god-file.
- **Cure the Source & Delete, Don't Shadow:** Run 3-line audit: (1) user outcome, (2) first causal failure, (3) root cure vs. band-aid. Delete superseded code/shims; keep 100% of safety rails.
- **Real E2E & Hygiene:** Verify via real CLI/E2E runs, installed wheel (`PYTHONPATH=""`), and lean safety/schema invariants (no mock-heavy tests, config pins, or count/prose change-detectors); check `git status` & `git diff --stat`.
- **Autonomic Ghost Hands:** Default desktop actuation via `GhostHands.computer_do`/`desktop_do`/`act_universal` (`TIER_A_AUTONOMOUS`); never bypass Tier B/CAPTCHA/`.ops/cul_kill_switch`.
