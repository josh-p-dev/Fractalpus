# CUL Multi-App UIA & CDP Dogfood Receipt (`#1141`)

- **Epic:** `[MEGA-EPIC P]` (`#1093`)
- **Issue:** `#1141` (`Part of #1093`)
- **Branch:** `docs/cul-p8c-dogfood-receipts`
- **Base SHA:** `0f668cc86b5bde542a48ba268867c2a177bc281e` (`origin/main`)
- **Platform:** Windows (`win32`, Python `3.13.2`, `pytest-9.0.2`)

## Honesty Summary

Neither a live OS UI Automation target window nor a live Chrome DevTools Protocol (CDP) browser endpoint (`http://127.0.0.1:9222/json/version`) was running during this verification pass. Per the **Honesty Ladder**, no live latency, throughput, or cursor/foreground preservation measurements are fabricated for `uia_channel.rs` or `cdp_channel.py`.

| Component | Source / PR | `verification_status` | `evidence_level` | `cursor_stolen` | `foreground_stolen` | Notes / Blockers |
|---|---|---|---|---|---|---|
| `UiaChannelAdapter` | `crates/fractalpus-cul/src/platform/uia_channel.rs` (`#1133` / Issue `#1126`) | `unit_verified` | `unit_verified` | `null` (`"not_measured"`) | `null` (`"not_measured"`) | `uia_channel` tests run against `UiaChannelAdapter::new_dry_run`; no live OS UI Automation target window probed via Win32 `GetCursorPos`/`GetForegroundWindow`. |
| `CDPChannelManager` | `fractalpus/cul/cdp_channel.py` (`#1130` / Issue `#1127`) | `unit_verified` (`live_probe: blocked`) | `unit_verified` | `null` (`"not_measured"`) | `null` (`"not_measured"`) | `test_cul_cdp_channel.py` runs against in-memory `MockCDPTransport`; live probe to `http://127.0.0.1:9222/json/version` (2s timeout) failed with `The operation has timed out.` |
| `MultiSurfaceRegistry` | `crates/fractalpus-cul/src/platform/virtual_desktop.rs` (`#1132` / Issue `#1128`) | `unit_verified` | `unit_verified` | `null` (`"not_measured"`) | `null` (`"not_measured"`) | All 4 unit/concurrency tests passed (`descriptor_validation_bounds_and_isolation`, `release_and_reregister_flow`, `register_lookup_conflict_and_cross_desktop_isolation`, `concurrent_registration_allows_exactly_one_owner`). |
| `cul_live_win32_proof` (reference) | `crates/fractalpus-cul/src/bin/cul_live_win32_proof.rs` (`#1125` / Issue `#1114`) | `live_verified` | `live_verified` | `false` | `false` | Existing live OS-window receipt ([`LIVE_WIN32_RECEIPT.md`](./LIVE_WIN32_RECEIPT.md)): `PostMessageW`, `6000/6000` sent/received, `222.737 ms`, **`26937.6 Hz`**, cursor `[890,389]->[890,389]`, foreground `0xe5b0e9e->0xe5b0e9e`. |

### Structured Summary JSON

```json
{
  "issue": 1141,
  "epic": 1093,
  "base_sha": "0f668cc86b5bde542a48ba268867c2a177bc281e",
  "branch": "docs/cul-p8c-dogfood-receipts",
  "components": [
    {
      "name": "uia_channel",
      "file": "crates/fractalpus-cul/src/platform/uia_channel.rs",
      "pr": 1133,
      "issue": 1126,
      "verification_status": "unit_verified",
      "evidence_level": "unit_verified",
      "cursor_stolen": null,
      "foreground_stolen": null,
      "blocker": "dry-run adapter only; no live OS UI Automation target window measured"
    },
    {
      "name": "cdp_channel",
      "file": "fractalpus/cul/cdp_channel.py",
      "pr": 1130,
      "issue": 1127,
      "verification_status": "unit_verified",
      "live_probe_status": "blocked",
      "evidence_level": "unit_verified",
      "cursor_stolen": null,
      "foreground_stolen": null,
      "blocker": "http://127.0.0.1:9222/json/version timed out after 2s (no live browser/CDP endpoint)"
    },
    {
      "name": "virtual_desktop",
      "file": "crates/fractalpus-cul/src/platform/virtual_desktop.rs",
      "pr": 1132,
      "issue": 1128,
      "verification_status": "unit_verified",
      "evidence_level": "unit_verified",
      "cursor_stolen": null,
      "foreground_stolen": null,
      "blocker": "in-memory registry/descriptor validation tests only"
    }
  ],
  "existing_live_reference": {
    "receipt": "docs/cul/LIVE_WIN32_RECEIPT.md",
    "pr": 1125,
    "issue": 1114,
    "verification_status": "live_verified",
    "measured_hz": 26937.6,
    "cursor_stolen": false,
    "foreground_stolen": false
  }
}
```

## Verification Command Receipts

### 1. `uia_channel` Integration Tests (`unit_verified`)

Command:
```powershell
cargo test --manifest-path crates/fractalpus-cul/Cargo.toml --test uia_channel -- --nocapture
```
Exit code: `0`

```text
   Compiling fractalpus-cul v0.1.0 (D:\Fractalpus-wt-p8c-dogfood-docs\crates\fractalpus-cul)
    Finished `test` profile [unoptimized + debuginfo] target(s) in 7.00s
     Running tests\uia_channel.rs (crates\fractalpus-cul\target\debug\deps\uia_channel-08c72b399f4adda5.exe)

running 4 tests
test uia_invoke_and_value_command_encoding ... ok
test uia_dry_run_dispatch_via_router ... ok
test uia_kill_switch_fails_closed ... ok
test uia_surface_and_element_allowlists_enforced ... ok

test result: ok. 4 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
```

### 2. `virtual_desktop` Integration Tests (`unit_verified`)

Command:
```powershell
cargo test --manifest-path crates/fractalpus-cul/Cargo.toml --test virtual_desktop -- --nocapture
```
Exit code: `0`

```text
   Compiling fractalpus-cul v0.1.0 (D:\Fractalpus-wt-p8c-dogfood-docs\crates\fractalpus-cul)
    Finished `test` profile [unoptimized + debuginfo] target(s) in 0.73s
     Running tests\virtual_desktop.rs (crates\fractalpus-cul\target\debug\deps\virtual_desktop-193450b68e47d357.exe)

running 4 tests
test descriptor_validation_bounds_and_isolation ... ok
test release_and_reregister_flow ... ok
test register_lookup_conflict_and_cross_desktop_isolation ... ok
test concurrent_registration_allows_exactly_one_owner ... ok

test result: ok. 4 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
```

### 3. `cdp_channel` Pytest Suite (`unit_verified`)

Command:
```powershell
$env:PYTHONPATH = "D:\Fractalpus-wt-p8c-dogfood-docs"
pytest tests/test_cul_cdp_channel.py -v -s
```
Exit code: `0`

```text
platform win32 -- Python 3.13.2, pytest-9.0.2, pluggy-1.5.0
rootdir: D:\Fractalpus-wt-p8c-dogfood-docs
configfile: pyproject.toml
collected 5 items

tests\test_cul_cdp_channel.py .....

============================== 5 passed in 0.46s ==============================
```

### 4. Local CDP Live Endpoint Probe (`blocked`)

Command:
```powershell
try { $r = Invoke-WebRequest -Uri "http://127.0.0.1:9222/json/version" -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop; Write-Host "CDP_PROBE_STATUS=$($r.StatusCode)"; Write-Host $r.Content } catch { Write-Host "CDP_PROBE_ERROR=$($_.Exception.Message)" }
```
Exit code: `0` (exception caught and printed)

```text
CDP_PROBE_ERROR=The operation has timed out.
```

### 5. Offline CUL Lab Self-Test & Replay Checks

Command:
```powershell
node docs/cul/check.mjs --self-test
node docs/cul/replay-tests/run_replay_tests.mjs
```
Exit codes: `0`, `0`

```text
self-test: 67 passed, 0 failed
Summary: 49 passed, 0 failed
```

## Reference: Existing Live Win32 Receipt

The only `live_verified` OS-window receipt currently on `main` is [`LIVE_WIN32_RECEIPT.md`](./LIVE_WIN32_RECEIPT.md) (PR `#1125` / Issue `#1114`), which measured real Win32 `PostMessageW` delivery across 2 owned windows (`6000/6000` sent/received, `222.737 ms`, `26937.6 Hz`, `cursor_stolen: false`, `foreground_stolen: false`).
