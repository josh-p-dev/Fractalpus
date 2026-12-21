# Wave 19a (`w19a_vqa_jev_verify_l3`) — Live CUL Visual QA `jev_tile_search` Verification Receipt

- **Epic:** `#1226`
- **Verified PR / Commit:** `#1273` (`cde0a39242d49e40471d3d3a15e489e17ad70852` on `origin/main`)
- **Branch:** `cul/w19a-vqa-jev-live-verify`
- **Timestamp (UTC):** `2026-12-21T22:36:00Z`
- **Target:** [`docs/cul/Fractalpus-CUL-Lab.html`](../Fractalpus-CUL-Lab.html)
- **Prior Baseline Receipt:** [`docs/cul/receipts/w17a_cul_vqa_receipt.md`](w17a_cul_vqa_receipt.md)
- **Honesty Label:** `live_verified_dom_and_jev_tile_qa` (live `fractalpus cul visual-qa --vision-mode dom-only --json` run against `cde0a39242d49e40471d3d3a15e489e17ad70852`; Rust DXGI `cul_cli` binary was not built in this environment so `rust_cul_status.available = false`)

## Required Live Verification Metrics

| Check | Result |
| --- | --- |
| `ImportError` for `jev_tile_search` | `0` (`jev_tile_search_used=true` via `scripts/_sibling_loader.py`) |
| `foreground_stolen` | `false` (`--vision-mode dom-only`, headless/no GUI focus steal) |
| `console_errors` | `0` (`anomalies=[]`, `abstained_count=0`) |
| `assertions` | `8/8` (`tier1=3`, `tier2=5`) |

## Summary Telemetry

| Metric | Value |
| --- | --- |
| `ok` | `true` |
| `exit_code` | `0` |
| `elements_indexed` | `69` |
| `element_store_p99_ms` | `0.6385 ms` |
| `zero_dollar_local_resolution_rate` | `1.0` |
| `estimated_vision_tokens_saved` | `12000` |
| `kill_switch_fail_closed_verified` | `true` |
| `pool_scheduler_sqlite_busy_count` | `0` |
| `tile_count` / `dirty_tiles` / `unchanged_tiles` | `30` / `30` / `0` (`jev_tile_search_used=true`) |
| `trace_records_written` | `8` |
| `budget_exhausted` | `false` (`budget_exhausted_count=0`) |

## Assertions (`8/8` Passed)

| ID | Kind | Tier | Passed | Detail | Latency (ms) |
| --- | --- | ---: | --- | --- | ---: |
| `parse_well_formed` | `dom_parse` | 2 | `true` | Document parsed cleanly | 0.0018 |
| `a11y_title_present` | `accessibility` | 1 | `true` | Title present: `Fractalpus • Trace Replay & Offline CUL Lab` | 0.0027 |
| `html_img_alt` | `accessibility` | 1 | `true` | Checked 0 `<img>` tags; missing alt=0 | 0.0025 |
| `html_interactive_controls` | `dom_structure` | 2 | `true` | `buttons=14 links=0 inputs=4 elements=69` | 0.0025 |
| `html_inline_svg_present` | `layout` | 2 | `true` | Inline `<svg>` count=2 | 0.0009 |
| `contrast_fg_bg` | `contrast` | 2 | `true` | CSS var contrast `#f4f7ef` on `#101617` = `16.88:1` | 0.0191 |
| `clipping_overflow_audit` | `layout` | 2 | `true` | Detected 0 overflow hidden/clip declarations | 0.0009 |
| `tile_hash_verified` | `tile_diff` | 1 | `true` | `tiles=30 hashes=30 dirty=30 unchanged=0` | 0.0016 |

## Commands Executed & Exit Codes

### 1. Live `visual-qa` run (exit `0`)

```powershell
$env:PYTHONPATH = "D:\Fractalpus-wt-w19a-vqa-jev"
python scripts\fractalpus_cli.py cul visual-qa `
  --target docs\cul\Fractalpus-CUL-Lab.html `
  --out docs\cul\receipts\w19a_cul_vqa_jev_receipt.json `
  --vision-mode dom-only --json
# EXIT_CODE=0
```

> **Note:** Setting `PYTHONPATH` to the worktree root ensures Python imports `fractalpus` from commit `cde0a39242d49e40471d3d3a15e489e17ad70852` instead of an older editable install. When tested directly via `python -c "import fractalpus.cul.visual_qa_engine as m; print(m.jev_tile_search)"` with `PYTHONPATH=""`, `m.jev_tile_search` resolved cleanly to `<module 'jev_tile_search' from '.../scripts/jev_tile_search.py'>` with zero `ImportError`.

### 2. Independent Read-Only Verifier (`l3-verifier`) — `PASS`

- Verified [`fractalpus/cul/visual_qa_engine.py`](../../../fractalpus/cul/visual_qa_engine.py) lines `45–59` (`_load_jev_tile_search()`), line `62` (`jev_tile_search = _load_jev_tile_search()`), lines `713–723` (graceful fallback when `None`), line `724` (`jev_tile_search.tile_text`), and line `1062` (`tile_ok`).
- Confirmed zero remaining direct `from scripts import jev_tile_search` statements in the file.
