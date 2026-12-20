# `fractalpus-cul`

Pure-Rust, zero-dependency research crate for Fractalpus Computer-Use Lab (CUL) experiments: deterministic cadence selection, discrete-event scheduling replay, synthetic crop vision matching, offline identity/mutation verification, `O v1` trace interoperability, and optional Qt5 fixture targets.

## Build and Test Commands

### Offline (non-Qt, default)

All default targets build and run offline with standard Rust and no external crates:

```sh
cargo test --release --offline
cargo test --release --offline --features win_fixture
cargo test --release --offline --test acceptance
cargo run --release --offline --bin cadence -- 3 2000 0
cargo run --release --offline --bin schedule -- --self-test
cargo run --release --offline --bin schedule -- --wait-pct 0
cargo run --release --offline --bin schedule -- --ticks 1 8 16 --travel-ms 9 --wait-pct 250 --json
cargo run --release --offline --bin vision
cargo run --release --offline --bin cul_identity
cargo run --release --offline --bin cul_identity -- --mutate-widget-only
cargo run --release --offline --bin cul_identity -- --sweep
```

### Live Windows Owned-Window E2E (`--features windows_live`)

On Windows hosts, the opt-in `windows_live` feature enables real Win32/DXGI platform modules while keeping the default build zero-dependency and offline:

```sh
# Default offline contract & unit tests (zero external crates)
cargo test

# Live Windows owned-window E2E tests (real HWND, pixel capture, scoped SendInput, preemption)
cargo test --features windows_live -- --nocapture
```

| Module | Role | Fail-Closed Invariant |
| --- | --- | --- |
| `src/platform/dxgi_win.rs` | `WinDxgiDuplicationSource` HWND-scoped pixel capture & dirty-rect hashing | `try_grant_display()` always returns `Err(PlatformError::DisplayGrantForbidden)` — window grants never broaden to full-display capture |
| `src/platform/input_win.rs` | `WinSendInputAdapter` scoped Win32 `SendInput` actuation | Rejects disarmed leases, out-of-bounds clicks, recycled/stale incarnations, unfocused/wrong HWNDs, and modifier mismatches with zero OS actuation |
| `src/platform/interrupt_win.rs` | `WinHumanInterruptSource` (`GetLastInputInfo` + kill-switch) | Immediately revokes generation, disarms the adapter, and aborts actuation on human preemption or kill-switch activation |
| `src/platform/topology.rs` | `query_live_topology()` multi-monitor & per-monitor DPI discovery | Validates active monitor bounds and DPI range before exposing geometry to callers |

> **Maturity & Remaining Gaps:**
> - **Implemented & tested offline:** Default zero-dependency contract tests (`tests/windows_live_e2e.rs`), seat/perception/trace unit suites, and `O v1` trace interop.
> - **Targeted by `windows_live` (MEGA-B-1):** Real owned-window topology, pixel capture/dirty-rect detection, scoped input actuation, negative safety gates, and human/kill-switch preemption.
> - **Remaining gaps:** Live perception/seat/trace end-to-end wiring (**MEGA-B-2**), and CLI/bus/telemetry integration (**MEGA-B-3**).

### Qt-Gated Targets (`--features qt`)

> **Status: unverified** on hosts without Qt5 and a C++ toolchain.
> The `qt_wall` and `qt_identity` binaries are feature-gated behind `--features qt` and are excluded from default builds and tests.

On a host with Qt 5.15+ Widgets headers and a C++ compiler:

```sh
cargo run --release --offline --features qt --bin qt_wall
cargo run --release --offline --features qt --bin qt_wall -- --defer-paint
cargo run --release --offline --features qt --bin qt_identity
```

## `O v1` Trace Interop (`W11-O`)

The `src/trace/` module implements the **Contract A** 16-key `trace-v1` NDJSON schema alongside a separate `predict-v1` sidecar and companion provenance JSON metadata (kept strictly separated from trace event rows):

- **16-key `trace-v1` NDJSON row contract:** `v`, `run`, `seq`, `t_us`, `source`, `agent`, `task`, `seat`, `epoch`, `scene`, `target`, `branch`, `approval`, `kind`, `ref`, `reason`.
- **Cross-validation parity (`node docs/cul/check.mjs`):** 4/4 scenarios verified across Rust emission and JS checker:
  - `rust_success` — PASS
  - `rust_stale_block_recover` — PASS
  - `rust_rejection` — PASS
  - `rust_stale_approval_invalid` — correctly rejected at `seq=3`

## Archive SHA-256 Digests

| Archive | SHA-256 |
| --- | --- |
| `Fractalpus-CUL-Rust.zip` | `7318207A8745B53D4F785CA9E0E1A2F718AE26C3C910995A97A21ECE18D15F8A` |
| `Fractalpus-CUL-Mutation.zip` | `966692E58D9963B70C745714627285799E92204349DE06100778BC9904270351` |

## Source-File Mapping & Complete Crate Layout

| Original Zip Path | Imported Repo Path |
| --- | --- |
| `CUL/Cargo.toml` | `crates/fractalpus-cul/Cargo.toml` (adapted for workspace crate name & features) |
| `CUL/Cargo.lock` | `crates/fractalpus-cul/Cargo.lock` |
| `CUL/build.rs` | `crates/fractalpus-cul/build.rs` |
| `CUL/src/lib.rs` | `crates/fractalpus-cul/src/lib.rs` |
| `CUL/src/bin/cadence.rs` | `crates/fractalpus-cul/src/bin/cadence.rs` (import updated to `fractalpus_cul`) |
| `CUL/src/bin/schedule.rs` | `crates/fractalpus-cul/src/bin/schedule.rs` |
| `CUL/src/bin/vision.rs` | `crates/fractalpus-cul/src/bin/vision.rs` |
| `CUL/src/bin/native.rs` | `crates/fractalpus-cul/src/bin/qt_wall.rs` (feature-gated under `qt`) |
| `CUL/native/bridge.cpp` | `crates/fractalpus-cul/native/qt_wall/bridge.cpp` |
| `CUL-Mutation/src/main.rs` | `crates/fractalpus-cul/src/bin/qt_identity.rs` (feature-gated under `qt`) and offline mirror `crates/fractalpus-cul/src/bin/cul_identity.rs` |
| `CUL-Mutation/native/bridge.cpp` | `crates/fractalpus-cul/native/qt_identity/bridge.cpp` |
| `CUL-Mutation/check.sh` | `crates/fractalpus-cul/native/check_mutant.sh` |
| *(new)* | `crates/fractalpus-cul/src/seat/{mod,types,journal,arbiter,memory_fixture}.rs` |
| *(new)* | `crates/fractalpus-cul/src/platform/{mod,dxgi,topology,input_boundary,human_interrupt}.rs` |
| *(new)* | `crates/fractalpus-cul/src/perception/{mod,snapshot,feature_bank,batcher}.rs` |
| *(new)* | `crates/fractalpus-cul/src/trace/{mod,model,verifier,interop}.rs` |
| *(new)* | `crates/fractalpus-cul/tests/{acceptance,seat,perception,trace}.rs` |
| *(new)* | `crates/fractalpus-cul/README.md` |

## New Windows Benchmark & Verification Summary (`rustc 1.94.1`, Offline)

The following measurements and receipts were recorded directly on the Windows host with `rustc 1.94.1` and `--offline`:

| Check / Benchmark | Result |
| --- | --- |
| Default test suite (`cargo test --release --offline`) | PASS (`0 failed`, `0 ignored`) |
| `--features win_fixture` test suite | PASS (`0 failed`, `0 ignored`) |
| `schedule --self-test` | 16/16 PASS (zero-wait one-seat tie `4040`) |
| `cul_identity` (5 interventions + 2 holdouts) | PASS |
| `cul_identity --mutate-widget-only` | EXIT `1` (`case recycled_widgets changed the wrong record (expected 0, got 902)`) |
| `cul_identity --sweep` | 12 rows (`1, 2, 4, 8, 16, 40` requesters x `shared_views` / `unrelated_views`) |
| `node docs/cul/check.mjs` (`O v1` interop) | 4/4 parity (`rust_success`, `rust_stale_block_recover`, `rust_rejection`, `rust_stale_approval_invalid` rejected at `seq=3`) |
| Shared vs private feature bank (40 queries) | `shared_build_ns=119400`, `private_rebuilds_ns=2033100` (`17.03x` reuse speedup) |
| Qt5/C++ targets (`qt_wall`, `qt_identity`, `check_mutant.sh`) | unverified (Qt5/C++ toolchain absent on Windows host) |
| Live desktop input / DXGI capture | unverified (no live user desktop actuation) |

## Historical Seed Measurements (Linux/Qt5 Reference)

The following measurements are **historical seed measurements (Linux/Qt5 reference)** from the original upstream archives (`CUL/results/*` and `CUL-Mutation/results.csv`). They are **not** new Windows measurements and are kept strictly separate from the Windows receipts above.

### `CUL-Mutation/results.csv` (Linux/Qt5 seed snapshot)

| case | changed_patch_bytes | widget_now | record_now | patch_only | patch_plus_widget | patch_plus_record | original_with_binding_and_revision | fresh_y | fresh_effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `unchanged` | 0 | 1 | 901 | 901 | 901 | 901 | 901 | 304 | 901 |
| `moved_rows` | 0 | 2 | 902 | 902 | 0 | 0 | 0 | 489 | 901 |
| `recycled_widgets` | 0 | 1 | 902 | 902 | 902 | 0 | 0 | 489 | 901 |
| `repaint_only` | 11160 | 1 | 901 | 0 | 0 | 0 | 0 | 304 | 901 |

### `CUL/results/*` (Linux/Qt5 seed snapshot)

The original archive includes historical CSV/JSON/log outputs for `cadence`, `schedule`, `vision`, and Debian Linux x86-64 Qt 5.15.15 offscreen runs. Those snapshots are preserved in the source archive for provenance and are not re-claimed as Windows measurements.

## Rollback Condition

`crates/fractalpus-cul/**` is fully isolated with zero root-repo, workspace, or CI modifications. Reverting the Epic `#229` merge commit (`git revert <merge-sha>`) cleanly restores `v1.5.3` with zero residual impact.
