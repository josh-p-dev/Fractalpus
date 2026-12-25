# UIA Live Dogfood Receipt (`fractalpus-cul`)

- **Issue:** #1146 (Part of #1093)
- **Worktree / Branch:** `D:\Fractalpus-wt-p9a-uia-live` / `feat/cul-p9a-uia-live`
- **Test Target:** `crates/fractalpus-cul/tests/uia_live_dogfood.rs` (`#[cfg(all(windows, feature = "windows_live"))]`)
- **Verification Status:** `live_verified_with_blocker` (real Win32 UIA COM calls succeeded for all 20 `InvokePattern::Invoke` and 20 `ValuePattern::SetValue` ops with zero cursor theft, but Win32 `BUTTON` `InvokePattern::Invoke` **stole foreground focus** to the owned test window `parent_hwnd`).

## Commands & Exit Codes

| Command | Exit Code | Result |
| --- | --- | --- |
| `cargo test --manifest-path D:\Fractalpus-wt-p9a-uia-live\crates\fractalpus-cul\Cargo.toml --test uia_channel` | `0` | 4 passed, 0 failed |
| `cargo test --manifest-path D:\Fractalpus-wt-p9a-uia-live\crates\fractalpus-cul\Cargo.toml --features windows_live --test uia_live_dogfood -- --nocapture` | `1` | 1 passed (`uia_live_dogfood_compiles_offline`), 1 failed (`live_uia_invoke_and_value_pattern_dogfood` — assertion `UIA Invoke/SetValue must not steal foreground window`) |

## Exact Measured Telemetry (Run 2 — split Invoke vs SetValue)

```text
parent_hwnd=0xabb0f9c
iterations=20
total_ops=40
elapsed_ms=469.883
measured_hz=85.13
cursor_before=Point { x: 890, y: 389 }
cursor_after=Point { x: 890, y: 389 }
cursor_stolen=false
fg_before=0xa5099c
fg_after_invoke=0xabb0f9c
fg_after=0xabb0f9c
fg_changed=true
foreground_stolen=true
button_clicks=20
edit_value=uia_val_19
```

## Key Findings

1. **Zero Cursor Theft:** `cursor_stolen=false` (`Point { x: 890, y: 389 }` before and after all 40 UIA ops).
2. **Real Foreground Theft by Win32 `BUTTON` `InvokePattern::Invoke`:** `fg_before` (`0xa5099c`) changed to `parent_hwnd` (`0xabb0f9c`) immediately after the `InvokePattern::Invoke` burst (`fg_after_invoke=0xabb0f9c`). Because the test intentionally does **not** activate the window (`SW_SHOWNOACTIVATE`), this is a genuine Windows UIA behavior for classic Win32 `BUTTON` controls.
3. **Throughput:** `40` ops (`20` `Invoke` + `20` `SetValue`) completed in `469.883 ms` (`measured_hz=85.13` ops/sec).
4. **Functional Proof:** `button_clicks=20` (`BN_CLICKED` received on the UI thread) and `edit_value=uia_val_19` (read back via `IUIAutomationValuePattern::CurrentValue`).
5. **Honesty Note:** The `assert!(!foreground_stolen, ...)` assertion was intentionally **not** weakened. Follow-up work is needed if zero-foreground-steal UIA button invocation is required on classic Win32 `BUTTON` controls (e.g., `BM_CLICK` message path or `WS_EX_NOACTIVATE` top-level window evaluation).
