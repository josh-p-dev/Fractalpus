# Wave 17a (`W17a-L3`) — Live CUL Visual QA Dogfood Receipt

- **Epic:** `#1226`
- **Branch:** `docs/w17a-cul-vqa-receipt` (base `d891d0f` on `origin/main`)
- **Timestamp (UTC):** `2026-12-21T22:13:00Z`
- **Target:** `docs/cul/Fractalpus-CUL-Lab.html`
- **Honesty Label:** `live_verified_headless_screenshot_and_dom_qa` (real headless Microsoft Edge screenshot capture + real `fractalpus cul visual-qa --vision-mode dom-only` assertions; Rust DXGI `cul_cli` binary was not built in this environment so `rust_cul_status.available = false`)

## Summary Metrics

| Metric | Value |
| --- | --- |
| `ok` | `true` |
| `foreground_stolen` | `false` (`--headless=new`) |
| `console_errors` | `0` |
| `screenshot_dimensions` | `1280x720` (`76,489` bytes PNG, not committed) |
| `capture_elapsed_ms` | `987.65 ms` (`msedge.exe`) |
| `dom_bytes` | `529,395` |
| `assertions_passed` | `8 / 8` (`tier1=3`, `tier2=5`) |
| `elements_indexed` | `69` |
| `element_store_p99_ms` | `0.6532 ms` |
| `zero_dollar_local_resolution_rate` | `1.0` |
| `estimated_vision_tokens_saved` | `12000` |
| `kill_switch_fail_closed_verified` | `true` |
| `tile_count` / `dirty_tiles` | `30` / `30` (`jev_tile_search_used=true`) |
| `trace_records_written` | `8` |

## DOM / Layout Integrity Assertions

| ID | Kind | Tier | Passed | Detail | Latency (ms) |
| --- | --- | ---: | --- | --- | ---: |
| `parse_well_formed` | `dom_parse` | 2 | `true` | Document parsed cleanly | 0.0031 |
| `a11y_title_present` | `accessibility` | 1 | `true` | Title present: `Fractalpus • Trace Replay & Offline CUL Lab` | 0.0052 |
| `html_img_alt` | `accessibility` | 1 | `true` | Checked 0 `<img>` tags; missing alt=0 | 0.0052 |
| `html_interactive_controls` | `dom_structure` | 2 | `true` | `buttons=14 links=0 inputs=4 elements=69` | 0.0044 |
| `html_inline_svg_present` | `layout` | 2 | `true` | Inline `<svg>` count=2 | 0.0010 |
| `contrast_fg_bg` | `contrast` | 2 | `true` | CSS var contrast `#f4f7ef` on `#101617` = `16.88:1` | 0.0291 |
| `clipping_overflow_audit` | `layout` | 2 | `true` | Detected 0 overflow hidden/clip declarations | 0.0014 |
| `tile_hash_verified` | `tile_diff` | 1 | `true` | `tiles=30 hashes=30 dirty=30 unchanged=0` | 0.0028 |

## Commands Executed

```powershell
# 1. Worktree visual-qa (with PYTHONPATH set to worktree root)
$env:PYTHONPATH = "D:\Fractalpus-ops\worktrees\w17a-cul-vqa-receipt"
python scripts\fractalpus_cli.py cul visual-qa `
  --target docs\cul\Fractalpus-CUL-Lab.html `
  --out docs\cul\receipts\w17a_cul_vqa_receipt.json `
  --vision-mode dom-only --json

# 2. Headless Edge screenshot + DOM capture (PNG saved to conversation scratch dir, not repo)
msedge.exe --headless=new --disable-gpu --window-size=1280,720 `
  --screenshot=<scratch>\w17a_vqa_capture.png --dump-dom `
  file:///D:/Fractalpus-ops/worktrees/w17a-cul-vqa-receipt/docs/cul/Fractalpus-CUL-Lab.html
```

## Real Dogfood Findings

1. **`ImportError` in installed `fractalpus cul visual-qa` CLI entry point:** Running `fractalpus cul visual-qa` without `PYTHONPATH=<repo_root>` fails with `ImportError: cannot import name 'jev_tile_search' from 'scripts' (unknown location)`.
   - Root cause: `fractalpus/cul/visual_qa_engine.py:42` uses `from scripts import jev_tile_search` (sole use at line 693). Under the installed console entry point, `scripts/` is not a packaged top-level package on `sys.path`, so Python resolves `scripts` as a PEP 420 namespace package from `pywin32`.
   - Fix recommendation: load `jev_tile_search` via `fractalpus._paths.load_plugin_script("jev_tile_search")` (matching `fractalpus/cli.py:20`) in a follow-up code PR.
2. **Rust DXGI `cul_cli` binary unavailable:** `fractalpus cul status --json` failed closed with `abstained: true, reason: "cul_cli_not_found"`, and `visual-qa` reported `rust_cul_status.available: false`. Screenshot capture therefore ran via headless Microsoft Edge (`--headless=new`).
3. **Structured receipt:** Paired JSON summary saved at [`docs/cul/receipts/w17a_cul_vqa_receipt.json`](w17a_cul_vqa_receipt.json) (no image blobs committed).
