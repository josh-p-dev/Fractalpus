# E2E Combined Live Benchmark: Python `CuldClient` -> `culd.exe` -> Win32 Multi-HWND `PostMessageW` (`[P-10b]`, Issue #1159)

- **Epic:** `[MEGA-EPIC P]` (#1093)
- **Issue:** #1159 (`Fixes #1159`, `Part of #1093`)
- **Branch:** `feat/cul-p10b-e2e-stack`
- **Python E2E Harness:** [`tests/test_e2e_culd_multi_hwnd.py`](../../tests/test_e2e_culd_multi_hwnd.py)
- **Rust Integration Harness:** [`crates/fractalpus-cul/tests/e2e_multi_hwnd.rs`](../../crates/fractalpus-cul/tests/e2e_multi_hwnd.rs)
- **Platform:** `win32` (`Python 3.13.2`, `pytest-9.0.2`)
- **Client / Daemon:** `fractalpus.cul.culd_client.CuldClient` -> `crates/fractalpus-cul/target/release/culd.exe` (`--bind 127.0.0.1:<port>`, `TCP_NODELAY`)
- **Win32 Surface Path:** `HWND_MESSAGE` message-only windows, one message-pump thread per window, concurrent `PostMessageW(hwnd, WM_APP + 0x100, ...)`

## Summary Measurements

### Python `CuldClient` -> Live `culd.exe` -> Real Win32 Multi-HWND `PostMessageW` (`200 ops/window`)

| Windows | Iters | Posted | Received | Total (ms) | Throughput (Hz) | p50 (us) | p95 (us) | p99 (us) | Drops | `cursor_stolen` | `foreground_stolen` |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |
| `1` | `200` | `200` | `200` | `36.17` | `5,529` | `47.90` | `113.20` | `165.60` | `0` | `False` | `False` |
| `2` | `400` | `400` | `400` | `16.62` | `24,075` | `56.90` | `136.20` | `193.40` | `0` | `False` | `False` |
| `4` | `800` | `800` | `800` | `49.09` | `16,297` | `216.50` | `397.50` | `521.60` | `0` | `False` | `False` |
| `8` | `1600` | `1600` | `1600` | `171.61` | `9,324` | `662.60` | `1,320.20` | `1,752.20` | `0` | `False` | `False` |

### Rust `WorldState` + `MultiSurfaceArbiter` Integration Scaling (`250 ops/surface`)

| Surfaces | Ops | Elapsed (ms) | Throughput (Hz) | Drops |
| ---: | ---: | ---: | ---: | ---: |
| `1` | `250` | `0.78` | `319,000` | `0` |
| `2` | `500` | `0.62` | `800,641` | `0` |
| `4` | `1,000` | `0.66` | `1,507,613` | `0` |
| `8` | `2,000` | `1.37` | `1,456,028` | `0` |

## Verbatim Command Receipt

Command:
```powershell
Set-Location D:\Fractalpus-ops\worktrees\cul_p10b_e2e_stack
$env:PYTHONPATH = "D:\Fractalpus-ops\worktrees\cul_p10b_e2e_stack"
cargo build --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd
cargo test --manifest-path crates/fractalpus-cul/Cargo.toml --test e2e_multi_hwnd -- --nocapture
pytest tests/test_e2e_culd_multi_hwnd.py -v -s
```

Exit code: `0`

Verbatim output:
```text
   Compiling fractalpus-cul v0.1.0 (D:\Fractalpus-ops\worktrees\cul_p10b_e2e_stack\crates\fractalpus-cul)
    Finished `release` profile [optimized] target(s) in 5.40s
   Compiling fractalpus-cul v0.1.0 (D:\Fractalpus-ops\worktrees\cul_p10b_e2e_stack\crates\fractalpus-cul)
    Finished `test` profile [unoptimized + debuginfo] target(s) in 5.34s
     Running tests\e2e_multi_hwnd.rs (crates\fractalpus-cul\target\debug\deps\e2e_multi_hwnd-bdcc3955952bf44b.exe)

running 1 test
rust_e2e_multi_hwnd surfaces=1 ops=250 elapsed_ms=0.78 hz=319000 drops=0
rust_e2e_multi_hwnd surfaces=2 ops=500 elapsed_ms=0.62 hz=800641 drops=0
rust_e2e_multi_hwnd surfaces=4 ops=1000 elapsed_ms=0.66 hz=1507613 drops=0
rust_e2e_multi_hwnd surfaces=8 ops=2000 elapsed_ms=1.37 hz=1456028 drops=0
test e2e_multi_hwnd_surface_scaling ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

============================= test session starts =============================
platform win32 -- Python 3.13.2, pytest-9.0.2, pluggy-1.5.0
rootdir: D:\Fractalpus-ops\worktrees\cul_p10b_e2e_stack
configfile: pyproject.toml
plugins: anyio-4.12.1, Faker-40.11.0, hydra-core-1.3.2, asyncio-1.3.0, cov-7.0.0, mock-3.15.1, timeout-2.4.0, respx-0.22.0, typeguard-4.5.1
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collected 2 items

tests\test_e2e_culd_multi_hwnd.py .e2e_multi_hwnd windows=1 iters=200 posted=200 received=200 total_ms=36.17 hz=5529 p50_us=47.90 p95_us=113.20 p99_us=165.60 drops=0 cursor_stolen=False foreground_stolen=False
e2e_multi_hwnd windows=2 iters=400 posted=400 received=400 total_ms=16.62 hz=24075 p50_us=56.90 p95_us=136.20 p99_us=193.40 drops=0 cursor_stolen=False foreground_stolen=False
e2e_multi_hwnd windows=4 iters=800 posted=800 received=800 total_ms=49.09 hz=16297 p50_us=216.50 p95_us=397.50 p99_us=521.60 drops=0 cursor_stolen=False foreground_stolen=False
e2e_multi_hwnd windows=8 iters=1600 posted=1600 received=1600 total_ms=171.61 hz=9324 p50_us=662.60 p95_us=1320.20 p99_us=1752.20 drops=0 cursor_stolen=False foreground_stolen=False
.

============================= 2 passed in 31.33s ==============================
```

## Honesty Ladder

- **`unit_verified`:** `test_e2e_culd_multi_hwnd_mock_harness` (in-process TCP loopback) and `e2e_multi_hwnd_surface_scaling` (`WorldState` + `MultiSurfaceArbiter` with `WindowMessageStubChannel`) both passed.
- **`live_verified`:** `test_e2e_culd_multi_hwnd_live` exercised the real release `culd.exe` binary over OS TCP loopback (`127.0.0.1:<ephemeral_port>`) together with real Win32 `HWND_MESSAGE` windows and `PostMessageW` across `1 -> 2 -> 4 -> 8` windows, observing `0` drops, `cursor_stolen=False`, and `foreground_stolen=False`.
- **Scope note:** Measurements are single-host Windows loopback with message-only (`HWND_MESSAGE`) windows; no cross-machine networking or visible desktop GUI rendering was tested.
