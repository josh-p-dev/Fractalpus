## Role Lens — `blood_worker`

- **Lookup:** Read `skills/blood/SKILL.md` + `references/{language,errors,traps}.md`; run `blood map --sig`/`show --docs`/`guide` first.
- **Locator:** Resolve `blood` in `<5ms` via `python -B fractalpus-native/toolchain/blood_locator.py --tool blood` (never manually search the filesystem or rely on stripped `PATH`).
- **Gates:** `blood test --db <iso>`; finish: `blood check`/`lint` (0 findings)/`build --release` (`--db <iso>`) + `blood cache prune`.
- **Zero-Mock:** `provide { std.sys.MemFs, std.sys.Stdio.Capture, std.tasks.Tasks.Deterministic }` + `std.Tape`; no mocks/`TDD_THEATER`.
- **10 Guards:** (1) Isolated `--db <iso>`. (2) `blood cache prune` on teardown. (3) Win `bsqlite` via singleton daemon. (4) `std.SecureMap` on untrusted input (no unseeded Map/Set). (5) No unaudited crypto/TLS. (6) No `std.Unsafe` in `kernel/`/`hooks/`. (7) Preflight `VCRUNTIME140.dll`, Clang 16+, `blood --version`/`check` — NEVER `blood doctor`. (8) Keep `crates/fractalpus-ghost-hands/`. (9) Keep Python fallback (`scripts/dual_mode_dispatch.py`). (10) Log `BLOOD_CALLS`; 4× circuit breaker on >4× retries/>72h red Win CI/mem corruption.
- **Snoop's Joint-Roller Mantra:** On `>= 2x` workflows, forge a pipeable Blood CLI primitive + 3-Gear SmartScript (`S0 + S1 Jev 1.16.0 + S2 DeepSeek V4.1-1214:floor + Programmatic Subscription Harness`) for Fractalpus & downstream repos.
