# CUL `[P-5b]` Live Win32 Receipt (`#1114`)

- **Issue:** `#1114` (`Part of #1093`)
- **Branch:** `feat/cul-p5b-live-win32-1114`
- **Base SHA:** `05bd0c1`
- **Binary:** `crates/fractalpus-cul/src/bin/cul_live_win32_proof.rs`
- **Platform:** Windows (real Win32 `CreateWindowExW`, `PostMessageW`, `GetCursorPos`, `GetForegroundWindow`)
- **Verification Status:** `live_verified`

## Summary

`cul_live_win32_proof` spawns 2 owned Win32 windows on dedicated threads (each with its own `GetMessageW`/`TranslateMessage`/`DispatchMessageW` loop and `WndProc`), records the initial cursor position and foreground window, dispatches concurrent cursor-free `PostMessageW` sequences (`WM_LBUTTONDOWN`, `WM_LBUTTONUP`, `WM_CHAR`) from worker threads to both windows, counts actual received messages inside each `WndProc` using atomics, and asserts that neither the cursor nor the foreground window was stolen.

A non-Windows / default-feature stub compiles cleanly and exits `0` with `{"verification_status":"skipped",...}`.

## Exact Commands

```powershell
cargo test --manifest-path crates/fractalpus-cul/Cargo.toml
cargo run --release --manifest-path crates/fractalpus-cul/Cargo.toml --features windows_live --bin cul_live_win32_proof
```

## Measured Live Win32 Output

```json
{"verification_status":"live_verified","cursor_stolen":false,"foreground_stolen":false,"initial_cursor":[890,389],"final_cursor":[890,389],"initial_foreground_hwnd":"0xe5b0e9e","final_foreground_hwnd":"0xe5b0e9e","total_sent":6000,"total_received":6000,"elapsed_ms":222.737,"measured_hz":26937.6,"windows":[{"index":0,"hwnd":"0xb8b0ccc","sent_lbuttondown":1000,"received_lbuttondown":1000,"sent_lbuttonup":1000,"received_lbuttonup":1000,"sent_char":1000,"received_char":1000},{"index":1,"hwnd":"0x8231072","sent_lbuttondown":1000,"received_lbuttondown":1000,"sent_lbuttonup":1000,"received_lbuttonup":1000,"sent_char":1000,"received_char":1000}]}
```

- **Total sent / received:** `6000 / 6000` (1000 `WM_LBUTTONDOWN` + 1000 `WM_LBUTTONUP` + 1000 `WM_CHAR` per window)
- **Elapsed:** `222.737 ms`
- **Measured throughput:** **`26937.6 Hz`**
- **Cursor stolen:** `false` (`[890,389]` -> `[890,389]`)
- **Foreground stolen:** `false` (`0xe5b0e9e` -> `0xe5b0e9e`)
