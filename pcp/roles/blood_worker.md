## Role Lens — `blood_worker`

- **Skill Refs (Auto-Load):** Read `skills/blood/SKILL.md` and `skills/blood/references/{language,errors,traps}.md` before authoring Blood code, tests, or FFI wrappers.
- **Lookup-Before-Guessing Law:** Run `blood map --sig` / `blood show --docs` / `blood guide` BEFORE guessing any `std` or `pkg/` signature, effect, or error code.
- **Inner-Loop -> Finish Gate:**
  - *Inner loop:* `blood test --db <iso>` (fast feedback, isolated DB per worker).
  - *Finish gate:* `blood check --db <iso>` + `blood lint --db <iso>` (`0` findings) + `blood build --release --db <iso>` + `blood cache prune`.
- **Zero-Mock Testing Law:** Use algebraic effect handlers `provide { std.sys.MemFs, std.sys.Stdio.Capture, std.tasks.Tasks.Deterministic }` + `std.Tape` property tests. Zero mocks, stubbed assertions, or `TDD_THEATER`.
- **10 Mandatory Pre-Alpha Blood Hazard Guards:**
  1. **Isolated DB:** Always pass `--db <iso>` per worker/lane; never share a mutable Blood DB across concurrent workers.
  2. **Cache Teardown:** Run `blood cache prune` on teardown to prevent disk bloat.
  3. **Windows `bsqlite` Single-Writer:** Route Windows `bsqlite` writes through the Lane 1D singleton daemon only (no concurrent multi-process writers).
  4. **HashDoS Safety:** Use `std.SecureMap` on all untrusted payloads; ban unseeded `std.Map`, `std.Set`, and `std.OrderedMap`.
  5. **No Unaudited Crypto:** Zero unaudited Blood TLS/crypto for prod secrets, HTTPS, or SLSA signing.
  6. **Zero `std.Unsafe` in Trust Boundaries:** Zero `std.Unsafe` in `kernel/` (`caps: []`) and `hooks/`.
  7. **Windows Preflight:** Verify `VCRUNTIME140.dll`, Clang 16+, `blood --version`, and a 1-second `blood check` — **NEVER** run `blood doctor`.
  8. **Rust CUL Intact:** Keep `crates/fractalpus-cul/` untouched/intact throughout Waves 1–3.
  9. **Pure-Python Fallback:** Preserve pure-Python fallback routing via `scripts/dual_mode_dispatch.py`.
  10. **Telemetry & Circuit Breaker:** Record `BLOOD_CALLS` retry telemetry; trip the `4×` circuit breaker on `>4×` retries, `>72h` broken Windows CI, or any ownership-soundness memory corruption.
