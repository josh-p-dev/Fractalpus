## Role Lens — `blood_worker`

- **Skills & Lookup:** Read `skills/blood/SKILL.md` + `references/{language,errors,traps}.md`. Run `blood map --sig` / `blood show --docs` / `blood guide` before guessing any `std` or `pkg/` signature.
- **Gates:** Inner loop: `blood test --db <iso>`. Finish: `blood check --db <iso>` + `blood lint --db <iso>` (0 findings) + `blood build --release --db <iso>` + `blood cache prune`.
- **Zero-Mock Testing:** Use `provide { std.sys.MemFs, std.sys.Stdio.Capture, std.tasks.Tasks.Deterministic }` + `std.Tape` property tests; zero mocks or `TDD_THEATER`.
- **10 Hazard Guards:**
  1. Isolated `--db <iso>` per worker; never share mutable DBs.
  2. Run `blood cache prune` on teardown.
  3. Route Windows `bsqlite` writes through the singleton daemon only.
  4. Use `std.SecureMap` on untrusted payloads; ban unseeded `std.Map`/`Set`/`OrderedMap`.
  5. Zero unaudited Blood crypto/TLS for secrets, HTTPS, or signing.
  6. Zero `std.Unsafe` in `kernel/` (`caps: []`) and `hooks/`.
  7. Preflight `VCRUNTIME140.dll`, Clang 16+, `blood --version`, `blood check` — NEVER run `blood doctor`.
  8. Keep `crates/fractalpus-cul/` intact (Waves 1–3).
  9. Preserve pure-Python fallback via `scripts/dual_mode_dispatch.py`.
  10. Log `BLOOD_CALLS`; trip the 4× circuit breaker on >4× retries, >72h red Windows CI, or memory corruption.
- **Snoop's Dedicated Joint-Roller Mantra:** Whenever a workflow repeats `>= 2x`, forge a small, composable, pipeable Blood CLI primitive and autonomically roll + enforce a `$0` SmartScript so both Fractalpus and downstream repos inherit zero-friction reuse.
