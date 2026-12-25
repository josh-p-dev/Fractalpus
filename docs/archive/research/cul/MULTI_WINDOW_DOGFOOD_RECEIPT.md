# Multi-Window Dogfood Receipt (`[P-5a]` / Issue #1109)

- **Branch:** `feat/cul-p5a-multi-window-dogfood`
- **Base:** `origin/main` (`63d0ce9`)
- **Epic / Issue:** Part of `#1093`, Fixes `#1109`
- **Test file:** [`crates/fractalpus-cul/tests/multi_window_dogfood.rs`](../../../../crates/fractalpus-cul/tests/multi_window_dogfood.rs)

## Verification Commands & Receipts

```powershell
cargo test --manifest-path crates/fractalpus-cul/Cargo.toml
cargo test --manifest-path crates/fractalpus-cul/Cargo.toml --test multi_window_dogfood -- --nocapture
```

- **Exit code:** `0`
- **Full crate test suite:** passed (`0` failed; `0` ignored).
- **`multi_window_dogfood` integration suite:** `3 passed; 0 failed; 0 ignored; finished in 0.04s`
  1. `disjoint_surfaces_advance_in_parallel_without_cursor_fighting` — `ok`
     - 4 independent surface workers synchronized via `Barrier` inside `MultiSurfaceArbiter::with_surface` (`max_in_flight >= 2`).
     - Each worker dispatched 50 cursor-free actions (`WindowMessage` / `SemanticUia`) through `ChannelRouter` against its own `WorldState` surface with zero cross-surface blocking or errors.
  2. `same_surface_conflicting_writes_serialize_with_monotonic_generation` — `ok`
     - 6 workers x 100 iterations = 600 contending writes on the same `(SeatSurfaceId, ObjectKey)` via `MultiSurfaceArbiter::execute_on_object`.
     - Verified `max_in_critical == 1`, strict monotonic `WorldState` generation stamps (`2..=601`), deterministic `DispatchError::StaleRevision` rejection on stale revisions, and zero lost/corrupted transitions.
  3. `multi_surface_cursor_free_throughput_measurement` — `ok`
     - Verbatim stdout receipt:
       ```text
       multi_window_dogfood_throughput: surfaces=4 workers=4 total_actions=2000 elapsed=1.2542ms throughput=1594642.00 Hz
       ```

## Measured Multi-Surface Throughput

| Metric | Value |
| --- | --- |
| Surfaces | `4` |
| Worker threads | `4` |
| Total cursor-free actions | `2000` |
| Elapsed wall time | `1.2542ms` |
| Achieved multi-surface Hz | `1594642.00 Hz` |

## Verification Scope (`unit_verified` vs `live_verified`)

- **`unit_verified` (this receipt):**
  - Concurrent disjoint-surface execution without cursor fighting via `MultiSurfaceArbiter` + `WorldState` + `ChannelRouter` using an in-memory `CursorFreeStubChannel`.
  - Serialized same-surface write safety with strict monotonic generation stamps and stale-revision rejection.
  - Unoptimized debug-profile multi-surface dispatch throughput (`1,594,642.00 Hz` over 2,000 actions across 4 surfaces).
- **NOT yet `live_verified`:**
  - Live OS HWND multi-window dispatch through real Win32 `PostMessageW` / `SendMessageTimeoutW` / UIA providers (`culd` / real desktop windows).
