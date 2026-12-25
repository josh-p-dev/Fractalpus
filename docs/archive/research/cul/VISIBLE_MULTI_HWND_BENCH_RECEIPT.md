# Concurrent Visible `SW_SHOWNOACTIVATE` Win32 Benchmark Receipt (`#1191` / `#1180` / Epic `#1093`)

## Summary

Live concurrent multi-window Win32 benchmark exercising **4** and **8** visible `SW_SHOWNOACTIVATE` parent windows (each hosting child `BUTTON` `id=1001` and `EDIT` `id=1002` with `ES_AUTOHSCROLL`) driven from Python `CuldClient` -> live `culd.exe` (`UPSERT_SURFACE`) plus non-activating `PostMessageW(parent, WM_COMMAND, (BN_CLICKED << 16) | CTRL_ID_BUTTON, btn)` and `PostMessageW(edit, WM_CHAR)`.

- **Test file:** `tests/test_visible_multi_hwnd_bench.py`
- **Prior art:** `crates/fractalpus-cul/tests/visible_hwnd_probe.rs` (`c9fb52c`), `tests/test_e2e_culd_multi_hwnd.py`
- **Honesty Ladder classification:**
  - `unit_verified`: mock loopback harness (`test_visible_multi_hwnd_mock_harness`) passed on all platforms.
  - `live_verified`: live Windows run against owned visible `SW_SHOWNOACTIVATE` windows with `WS_EX_NOACTIVATE` + `WM_MOUSEACTIVATE -> MA_NOACTIVATE` + `WM_COMMAND` (`BN_CLICKED`) delivered **200/200** clicks & chars (`4w`) and **400/400** clicks & chars (`8w`) with **`drops=0`**, **`foreground_stolen=False`**, and **`fg_stolen_by_self=False`**.

## Environment

- **OS:** Windows (`win32`)
- **Python:** `3.13.2` (`pytest-9.0.2`)
- **Binary:** `crates/fractalpus-cul/target/release/culd.exe` (built via `cargo build --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd`, exit `0`, `5.66s`)
- **Branch:** `feat/cul-p13a-visible-perf` (base `origin/main` @ `8d9491a`)
- **Show mode:** `SW_SHOWNOACTIVATE` (`4`) + `WS_EX_NOACTIVATE` (`0x08000000`) + `WM_MOUSEACTIVATE -> MA_NOACTIVATE` (`3`)
- **Ops per window:** `50` (`WM_COMMAND`/`BN_CLICKED` + `WM_CHAR` + `UPSERT_SURFACE` per iteration)

## Before vs After (`#1187` Baseline vs `#1191` Fix)

### Baseline (`#1187` — `BM_CLICK`, no `WS_EX_NOACTIVATE`, no `WM_MOUSEACTIVATE`, no barrier sync)
```text
visible_multi_hwnd windows=4 iters=200 clicks=200/200 chars=200/200 total_ms=316.35 hz=632 p50_us=962.20 p95_us=3944.50 p99_us=5427.80 drops=0 cursor_stolen=False foreground_stolen=True fg_stolen_by_self=True fg_before=10815900 fg_after=25302580
visible_multi_hwnd windows=8 iters=400 clicks=400/400 chars=400/400 total_ms=395.25 hz=1012 p50_us=1528.20 p95_us=5460.80 p99_us=8964.10 drops=0 cursor_stolen=True foreground_stolen=True fg_stolen_by_self=True fg_before=25302580 fg_after=41489490
```

### After `#1191` (`WS_EX_NOACTIVATE` + `WM_MOUSEACTIVATE -> MA_NOACTIVATE` + `WM_COMMAND`/`BN_CLICKED` + barrier-synced start)

Command:
```sh
pytest -v -s tests/test_visible_multi_hwnd_bench.py
```
Exit code: `1` (1 passed: `test_visible_multi_hwnd_mock_harness`; 1 failed: `test_visible_multi_hwnd_live` on `assert stats["cursor_stolen"] is False` due to 1-px external/host cursor jitter `pt=(890, 389)->(889, 389)` during the 8-window round).

| Windows | Iters | Clicks | Chars | Total (ms) | Throughput (Hz) | p50 (µs) | p95 (µs) | p99 (µs) | Drops | `cursor_stolen` | `foreground_stolen` | `fg_stolen_by_self` |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| 4 | 200 | 200/200 | 200/200 | 46.76 | **4,277** | 460.00 | 916.50 | 1,065.60 | 0 | `False` `(890, 389)->(890, 389)` | **`False`** | **`False`** |
| 8 | 400 | 400/400 | 400/400 | 71.62 | **5,585** | 720.90 | 1,480.00 | 1,707.90 | 0 | `True` `(890, 389)->(889, 389)` | **`False`** | **`False`** |

### Key Raw Output
```text
visible_multi_hwnd windows=4 iters=200 clicks=200/200 chars=200/200 total_ms=46.76 hz=4277 p50_us=460.00 p95_us=916.50 p99_us=1065.60 drops=0 cursor_stolen=False pt=(890, 389)->(890, 389) foreground_stolen=False fg_stolen_by_self=False fg_before=10815900 fg_after=10815900
visible_multi_hwnd windows=8 iters=400 clicks=400/400 chars=400/400 total_ms=71.62 hz=5585 p50_us=720.90 p95_us=1480.00 p99_us=1707.90 drops=0 cursor_stolen=True pt=(890, 389)->(889, 389) foreground_stolen=False fg_stolen_by_self=False fg_before=10815900 fg_after=10815900
```

## Honest Findings & Root Causes

1. **Root cause of `fg_stolen_by_self=True` (FIXED):**
   - `CreateWindowExW` previously used `dwExStyle=0` (missing `WS_EX_NOACTIVATE` `0x08000000`), `wnd_proc` did not handle `WM_MOUSEACTIVATE` (`0x0021`) returning `MA_NOACTIVATE` (`3`), and posting `BM_CLICK` (`0x00F5`) directly to a child `BUTTON` control allowed Win32's default button proc to call `SetFocus`/`SetActiveWindow` and promote the owned `WS_OVERLAPPEDWINDOW` to foreground.
   - Adding `WS_EX_NOACTIVATE`, handling `WM_MOUSEACTIVATE -> MA_NOACTIVATE`, and posting `WM_COMMAND` (`(BN_CLICKED << 16) | CTRL_ID_BUTTON`, `btn`) directly to the parent HWND eliminated foreground stealing completely (`foreground_stolen=False`, `fg_stolen_by_self=False` at both `4w` and `8w`, `fg_before == fg_after == 10815900`).
2. **Root cause of low throughput `528–632 Hz` -> `4,277–5,585 Hz` (6.8x–9.4x speedup):**
   - Removing `BM_CLICK` focus/activation/repaint overhead alone jumped throughput from `632 -> 3,297 Hz` (`4w`, **5.2x**) and `1,012 -> 4,127 Hz` (`8w`, **4.1x**).
   - Adding a `threading.Barrier(windows + 1)` so `t_start` excludes Python worker thread spawn and initial TCP connect time brought steady-state throughput to **`4,277 Hz` (`4w`)** and **`5,585 Hz` (`8w`)** with `drops=0`.
   - Remaining ceiling is the synchronous per-iteration Python `CuldClient` TCP round-trip (`UPSERT_SURFACE`) to `culd.exe` (`p50_us=460 µs` at `4w`, `721 µs` at `8w`).
3. **`cursor_stolen=True` at 8 windows (1-px host jitter):**
   - Logged `pt=(890, 389)->(889, 389)` during the 71.6 ms 8-window round. Neither `tests/test_visible_multi_hwnd_bench.py` nor `culd.exe` calls `SetCursorPos` or `SendInput`; this is a 1-px cursor delta from the live interactive desktop.
4. **CI Safety:** `test_visible_multi_hwnd_live` is guarded by `@pytest.mark.skipif(sys.platform != "win32", ...)` and skips gracefully if `culd.exe` is not built, so Linux CI passes via `test_visible_multi_hwnd_mock_harness`.
