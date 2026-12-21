# Concurrent Visible `SW_SHOWNOACTIVATE` Win32 Benchmark Receipt (`#1180` / Epic `#1093`)

## Summary

Live concurrent multi-window Win32 benchmark exercising **4** and **8** visible `SW_SHOWNOACTIVATE` parent windows (each hosting child `BUTTON` `id=1001` and `EDIT` `id=1002` with `ES_AUTOHSCROLL`) driven from Python `CuldClient` -> live `culd.exe` (`UPSERT_SURFACE`) plus `PostMessageW(BM_CLICK)` and `PostMessageW(WM_CHAR)`.

- **Test file:** `tests/test_visible_multi_hwnd_bench.py`
- **Prior art:** `crates/fractalpus-cul/tests/visible_hwnd_probe.rs` (`c9fb52c`), `tests/test_e2e_culd_multi_hwnd.py`
- **Honesty Ladder classification:**
  - `unit_verified`: mock loopback harness (`test_visible_multi_hwnd_mock_harness`) passed on all platforms.
  - `live_verified` (partial — **zero drops**, **real foreground-steal finding**): live Windows run against owned visible `SW_SHOWNOACTIVATE` windows delivered 200/200 clicks & 200/200 chars at 4 windows and 400/400 clicks & 400/400 chars at 8 windows (`drops=0`), **but** `BM_CLICK` on visible `WS_OVERLAPPEDWINDOW` child buttons promoted owned windows to foreground (`foreground_stolen=True`, `fg_stolen_by_self=True`).

## Environment

- **OS:** Windows (`win32`)
- **Python:** `3.13.2` (`pytest-9.0.2`)
- **Binary:** `crates/fractalpus-cul/target/release/culd.exe` (built via `cargo build --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd`, exit `0`, `5.74s`)
- **Branch:** `feat/cul-p12b-visible-multi-bench` (base `origin/main` @ `c9fb52c`)
- **Show mode:** `SW_SHOWNOACTIVATE` (`4`)
- **Ops per window:** `50` (`BM_CLICK` + `WM_CHAR` + `UPSERT_SURFACE` per iteration)

## Measured Results

Command:
```sh
pytest -v -s tests/test_visible_multi_hwnd_bench.py
```
Exit code: `1` (1 passed: `test_visible_multi_hwnd_mock_harness`; 1 failed: `test_visible_multi_hwnd_live` on `assert stats["cursor_stolen"] is False` during the 8-window round).

| Windows | Iters | Clicks | Chars | Total (ms) | Throughput (Hz) | p50 (µs) | p95 (µs) | p99 (µs) | Drops | `cursor_stolen` | `foreground_stolen` | `fg_stolen_by_self` |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| 4 | 200 | 200/200 | 200/200 | 378.95 | 528 | 1,057.90 | 3,484.80 | 4,643.30 | 0 | `False` | `True` (`10815900` → `68881846`) | `True` |
| 8 | 400 | 400/400 | 400/400 | 676.15 | 592 | 2,369.40 | 5,572.50 | 7,286.20 | 0 | `True` | `True` (`68881846` → `40374686`) | `True` |

### Key Raw Output
```text
visible_multi_hwnd windows=4 iters=200 clicks=200/200 chars=200/200 total_ms=378.95 hz=528 p50_us=1057.90 p95_us=3484.80 p99_us=4643.30 drops=0 cursor_stolen=False foreground_stolen=True fg_stolen_by_self=True fg_before=10815900 fg_after=68881846
visible_multi_hwnd windows=8 iters=400 clicks=400/400 chars=400/400 total_ms=676.15 hz=592 p50_us=2369.40 p95_us=5572.50 p99_us=7286.20 drops=0 cursor_stolen=True foreground_stolen=True fg_stolen_by_self=True fg_before=68881846 fg_after=40374686
```

## Honest Findings & Root Causes

1. **`EDIT` truncation fixed (`ES_AUTOHSCROLL`):** Initial run without `ES_AUTOHSCROLL` dropped `92/200` chars at 4 windows (`chars=108/200`, `drops=92`) because single-line Win32 `EDIT` controls stop accepting characters at the visible control width (~27 chars). Adding `ES_AUTOHSCROLL` (`0x0080`) restored `200/200` (4 windows) and `400/400` (8 windows) with **`drops=0`**.
2. **Real foreground stealing on concurrent `SW_SHOWNOACTIVATE` + `BM_CLICK`:** Even though each parent window was shown with `SW_SHOWNOACTIVATE`, posting `BM_CLICK` to child `BUTTON` controls caused Win32 to promote an owned benchmark window to foreground (`fg_stolen_by_self=True` at both 4 and 8 windows). By contrast, `HWND_MESSAGE` (in `test_e2e_culd_multi_hwnd.py`) never takes foreground focus.
3. **`cursor_stolen=True` at 8 windows:** On a live interactive desktop, `GetCursorPos` changed between the start and end of the 676 ms 8-window round (cannot distinguish external user movement from Win32 side effects without an isolated desktop).
4. **CI Safety:** `test_visible_multi_hwnd_live` is guarded by `@pytest.mark.skipif(sys.platform != "win32", ...)` and skips gracefully if `culd.exe` is not built, so Linux CI passes via `test_visible_multi_hwnd_mock_harness`.
