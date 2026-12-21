# Multi-Window `PostMessageW` Scaling Receipt (`[P-9c]` / Issue #1148)

- **Epic / Issue:** Part of `#1093`, Closes `#1148`
- **Branch:** `feat/cul-p9c-hwnd-scaling`
- **Harness:** [`scripts/cul_hwnd_scaling_bench.py`](../../scripts/cul_hwnd_scaling_bench.py) (pure-Python `ctypes` Win32, zero external dependencies)
- **Timestamp (UTC):** `2026-12-21T20:22:37Z`
- **Host:** `Windows-11-10.0.22631-SP0`, Python `3.13.2`, `32` logical CPUs
- **Kind:** `live_verified` (real Win32 `HWND_MESSAGE` windows + `PostMessageW` + `GetMessageW`/`DispatchMessageW` message pump threads; zero synthetic figures)

## Reproduction Command

```powershell
python scripts/cul_hwnd_scaling_bench.py --windows 1,2,4,8 --messages-per-window 5000
```

## Measured Results (`1 -> 2 -> 4 -> 8` Windows)

| windows | messages_posted | messages_received | elapsed_s | total_hz | total_khz | per_window_khz | cursor_stolen | foreground_stolen |
|---:|---:|---:|---:|---:|---:|---:|---|---|
| 1 | 5000 | 5000 | 0.03746 | 133476.78 | 133.477 | 133.477 | false | false |
| 2 | 10000 | 10000 | 0.175924 | 56842.57 | 56.843 | 28.421 | false | false |
| 4 | 20000 | 20000 | 0.397005 | 50377.15 | 50.377 | 12.594 | false | false |
| 8 | 40000 | 40000 | 0.881224 | 45391.44 | 45.391 | 5.674 | false | false |

All tiers recorded **`post_errors: 0`**, **`dropped: 0`**, and **`drop_rate: 0.0`**. Cursor remained at `[890, 389]` and foreground HWND remained `10815900` before and after every tier.

## Did It Exceed `26.9 kHz`?

**Yes — across all four tiers:**
- `1` window: **`133.477 kHz`** (`4.96x` baseline)
- `2` windows: **`56.843 kHz`** (`2.11x` baseline)
- `4` windows: **`50.377 kHz`** (`1.87x` baseline)
- `8` windows: **`45.391 kHz`** (`1.69x` baseline)

**Why aggregate kHz decreases from 1 -> 8 windows in this harness:**
- Every tier runs in a single CPython 3.13 process where `N` producer threads (`PostMessageW`) and `N` message-pump threads (`WndProc` callbacks) contend on the **GIL** on every Python->Win32 and Win32->Python transition.
- A native Rust/C++ harness (or multi-process workers) would remove GIL contention and likely scale aggregate `PostMessageW` throughput much higher with window count.
- Even with single-process Python GIL contention, real Win32 `HWND_MESSAGE` dispatch clears `26.9 kHz` at `1`, `2`, `4`, and `8` concurrent windows with zero drops and zero cursor/foreground stealing.
