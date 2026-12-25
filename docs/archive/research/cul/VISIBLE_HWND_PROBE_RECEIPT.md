# Visible Win32 `SW_SHOWNOACTIVATE` Probe Receipt (`#1170` / Epic `#1093`)

## Summary

Live comparison probe on Windows testing a visible `SW_SHOWNOACTIVATE` Win32 parent window hosting child `BUTTON` (`id=1001`) and `EDIT` (`id=1002`) controls:

- **Test file:** `crates/fractalpus-cul/tests/visible_hwnd_probe.rs`
- **Channels measured:**
  - `PostMessageW(button, BM_CLICK, 0, 0)` (50 iterations)
  - `PostMessageW(edit, WM_CHAR, ch, 0)` (50 iterations)
  - `IUIAutomationInvokePattern::Invoke()` on `BUTTON` (50 iterations, under `--features windows_live`)
- **Steal detection:** Per-operation `GetCursorPos` and `GetForegroundWindow` snapshots before and after each call.
- **Honesty Ladder classification:** `live_verified` (against an owned visible Win32 `SW_SHOWNOACTIVATE` test window on Windows; not yet tested against third-party apps).

## Environment

- **OS:** Windows (x86_64-pc-windows-msvc)
- **Branch:** `feat/cul-p11b-visible-hwnd-probe` (base `origin/main` @ `59aad89`)
- **Show mode:** `SW_SHOWNOACTIVATE` (4)
- **Iterations per channel:** 50

## Measured Results

### Run 1 — Default features (`PostMessageW` only, UIA skipped)

Command:
```sh
cargo test --manifest-path D:\Fractalpus-wt\cul-p11b-visible-hwnd-probe\crates\fractalpus-cul\Cargo.toml --test visible_hwnd_probe -- --nocapture
```
Exit code: `0` (2 passed; 0 failed)

| Channel | Iterations | Elapsed (ms) | Throughput (Hz) | p50 (µs) | p95 (µs) | p99 (µs) | `cursor_stolen` | `foreground_stolen` | Control Effect |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| `PostMessageW(BM_CLICK)` | 50 | 1.143 | 43,725.40 | 2 | 26 | 51 | `false` (0/50) | `false` (0/50) | `button_clicks=50` |
| `PostMessageW(WM_CHAR)` | 50 | 6.529 | 7,658.38 | 39 | 173 | 269 | `false` (0/50) | `false` (0/50) | `edit_len=50` |
| `UIA InvokePattern` | — | — | — | — | — | — | — | — | skipped (`enable --features windows_live`) |

### Run 2 — `--features windows_live` (`PostMessageW` + live UIA `InvokePattern`)

Command:
```sh
cargo test --manifest-path D:\Fractalpus-wt\cul-p11b-visible-hwnd-probe\crates\fractalpus-cul\Cargo.toml --features windows_live --test visible_hwnd_probe -- --nocapture
```
Exit code: `0` (2 passed; 0 failed)

| Channel | Iterations | Elapsed (ms) | Throughput (Hz) | p50 (µs) | p95 (µs) | p99 (µs) | `cursor_stolen` | `foreground_stolen` | Control Effect |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| `PostMessageW(BM_CLICK)` | 50 | 0.530 | 94,268.48 | 2 | 7 | 8 | `false` (0/50) | `false` (0/50) | `button_clicks=50` |
| `PostMessageW(WM_CHAR)` | 50 | 0.346 | 144,508.67 | 3 | 4 | 7 | `false` (0/50) | `false` (0/50) | `edit_len=50` |
| `UIA InvokePattern` | 50 | 220.554 | 226.70 | 3,863 | 7,605 | 10,707 | `false` (0/50) | `false` (0/50) | `button_clicks_delta=50` |

## Caveats & Interpretation

- Neither `PostMessageW` nor UIA `InvokePattern` stole cursor position (`0/50`) or foreground focus (`0/50`) on the owned `SW_SHOWNOACTIVATE` Win32 `BUTTON`/`EDIT` window.
- `PostMessageW` latency measures asynchronous queue enqueueing (microseconds), while `IUIAutomationInvokePattern::Invoke()` is a synchronous cross-thread COM/UIA call (~3.86 ms p50, ~226.7 Hz).
- Both channels delivered 50/50 expected control events (`button_clicks=50`, `edit_len=50`, `button_clicks_delta=50`).
