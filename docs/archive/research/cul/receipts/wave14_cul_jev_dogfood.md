# Wave 14 `P-17a` (`#1236`) — First Live CUL + Jev Dogfood Receipt

- **Epics:** `#1226` (Q4), `#1093` (both kept open)
- **Issue:** `#1236`
- **Branch:** `feat/cul-p17a-live-dogfood` (base `aba84cb`)
- **Timestamp (UTC):** `2026-12-21T21:48:00Z`
- **Honesty Label:** `live_verified_scout_fallback_jev` (headless Chromium/Edge CDP scout ran **live**; `cul_jev_parser.py --live` fell back cleanly to `_offline_classify` because `jev_adapter` / live Jev API was unavailable)

## Summary Metrics

| Metric | Value |
| --- | --- |
| `urls_fetched` | `6` (6 succeeded, 0 failed) |
| `elapsed_ms` (wall / max tab) | `1261.41 ms` (`2918.62 ms` sum across tabs) |
| `raw_chars` | `75558` |
| `capsule_chars` | `243` |
| `reduction_pct` | `99.68%` |
| `jev_mode` | `fallback` |
| `foreground_stolen` | `false` (`--headless=new`) |
| `console_errors` | `0` |
| `kept_count` / `filtered_count` | `4` kept / `2` filtered |

## Per-URL Breakdown

| URL | Title | Tab ms | Headings / Text / Code / Links | Console Err | Jev Category | Score | Raw -> Capsule |
| --- | --- | ---: | --- | ---: | --- | ---: | --- |
| `https://docs.python.org/3/library/asyncio.html` | `asyncio — Asynchronous I/O — Python 3.15.3 documentation` | 282.45 | 0 / 0 / 0 / 0 | 0 | `prior_art` | 0.5071 | 0 -> 0 |
| `https://docs.python.org/3/library/json.html` | `json — JSON encoder and decoder — Python 3.15.3 documentation` | 249.36 | 0 / 0 / 0 / 0 | 0 | `prior_art` | 0.5071 | 0 -> 0 |
| `https://doc.rust-lang.org/std/index.html` | `std - Rust` | 414.16 | 0 / 0 / 0 / 0 | 0 | *(filtered)* | — | 0 -> 0 |
| `https://chromedevtools.github.io/devtools-protocol/` | `DevTools Protocol Viewer` | 1261.41 | 0 / 0 / 0 / 2 | 0 | `prior_art` | 0.5071 | 0 -> 0 |
| `https://developer.mozilla.org/en-US/docs/Web/API/WebSocket` | `WebSocket - Web APIs \| MDN` | 330.70 | 1 / 60 / 0 / 50 | 0 | `relevant` | 0.3071 | 909 -> 243 |
| `https://www.rfc-editor.org/rfc/rfc6455.html` | *(empty)* | 380.54 | 0 / 0 / 30 / 50 | 0 | *(filtered)* | — | 74649 -> 0 |

## Commands Executed

```powershell
python D:\Fractalpus-ops\worktrees\cul-p17a-dogfood\scripts\cul_research_scout.py `
  --mode live --timeout 20 --max-concurrency 6 `
  --out <scratch>\scout_raw.json `
  --urls https://docs.python.org/3/library/asyncio.html `
         https://docs.python.org/3/library/json.html `
         https://doc.rust-lang.org/std/index.html `
         https://chromedevtools.github.io/devtools-protocol/ `
         https://developer.mozilla.org/en-US/docs/Web/API/WebSocket `
         https://www.rfc-editor.org/rfc/rfc6455.html

python D:\Fractalpus-ops\worktrees\cul-p17a-dogfood\scripts\cul_jev_parser.py `
  --query "WebSocket protocol asyncio JSON CDP browser automation" `
  --input <scratch>\scout_adapted.json --live
```

## Real Dogfood Findings

1. **Schema mismatch (`cul_research_scout.py` -> `cul_jev_parser.py`):** `cul_research_scout.py` emits `{"tool": ..., "capsules": [...]}` where each capsule contains `headings`, `text_blocks`, `code_blocks`, and `links` arrays. `cul_jev_parser.py` expects a top-level JSON **list** where each entry has `html`, `text`, or `content` string fields. A small inline adapter was required to pipe scout output into the parser.
2. **Premature `Runtime.evaluate` after `Page.navigate`:** `_scout_single_tab` in `scripts/cul_research_scout.py` does not wait for `Page.loadEventFired` / `DOMContentLoaded` before executing `_CAPSULE_JS`. Three pages (`docs.python.org/3/library/asyncio.html`, `docs.python.org/3/library/json.html`, `doc.rust-lang.org/std/index.html`) returned titles with empty body arrays.
3. **Graceful Jev fallback:** With `--live` enabled and no live `jev_adapter` available in this environment, `cul_jev_parser.py` returned exit code `0` with `jev_mode: "fallback"` and compressed `75558` chars down to `243` chars (`99.68%` reduction).
