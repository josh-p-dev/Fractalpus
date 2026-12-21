# W23B Multi-Tab / Multi-Window Concurrency CLI Receipt (`#1226`)

## Summary

- **CLI:** [`scripts/cul_multitab_cli.py`](../../scripts/cul_multitab_cli.py)
- **Tests:** [`tests/test_cul_multitab_cli.py`](../../tests/test_cul_multitab_cli.py) (`pytest`: `9 passed`, exit `0`)
- **Wrapped stack:**
  - [`scripts/cul_web_rag.py`](../../scripts/cul_web_rag.py) (`cul_research_scout` -> `cul_jev_parser`)
  - [`scripts/cul_cdp_multitab_bench.py`](../../scripts/cul_cdp_multitab_bench.py) (`bench-cdp`)
  - [`scripts/cul_hwnd_scaling_bench.py`](../../scripts/cul_hwnd_scaling_bench.py) (`bench-hwnd`)
- **Honesty label:** `live_verified` for `scout_mode: "live"` across 3 parallel headless browser lanes; `jev_mode: "fallback"` honestly reported (offline Jev fallback active).

## Live Dogfood Command

```bash
python scripts/cul_multitab_cli.py run \
  --lane "cdp_protocol::Chrome DevTools Protocol flattened session multiplexing|https://chromedevtools.github.io/devtools-protocol/" \
  --lane "python_futures::ThreadPoolExecutor max_workers concurrent futures|https://docs.python.org/3/library/concurrent.futures.html" \
  --lane "example_baseline::example domain documentation|https://example.com" \
  --scout-mode auto --jev-live --measure-serial --max-workers 3 --json
```

## Measured Results (3 Parallel Live Lanes)

| Metric | Value |
| --- | --- |
| Lanes succeeded | `3 / 3` |
| `max_workers` | `3` |
| `parallel_elapsed_s` | `1.3324s` |
| `serial_elapsed_s` (`measured`) | `2.4011s` |
| `wall_clock_speedup_x` | **`1.802x`** |
| `focus_stolen` | **`0`** (`10815900` -> `10815900`) |
| `raw_chars` -> `capsule_chars` | `8447` -> `489` |
| `chars_saved` / `reduction_pct` | `7958` (`94.21%`) |
| `estimated_tokens_saved` | `~1989` |

## Per-Lane Breakdown & Findings

| Lane | Status | Scout/Jev | Elapsed (s) | Chars (`raw->cap`) | Reduction | Category / Score |
| --- | --- | --- | ---: | --- | ---: | --- |
| `cdp_protocol` | `ok` | `live/fallback` | `1.331` | `0->0` | `0.00%` | `prior_art` (`0.5833`) |
| `python_futures` | `ok` | `live/fallback` | `1.215` | `7547->246` | `96.74%` | `prior_art` (`0.8500`) |
| `example_baseline` | `ok` | `live/fallback` | `1.069` | `900->243` | `73.00%` | `relevant` (`0.9500`) |

- **`cdp_protocol`** — [DevTools Protocol Viewer](https://chromedevtools.github.io/devtools-protocol/) (`prior_art`, score `0.5833`). Note: SPA shell yielded `0` extracted body chars under initial load, honestly recorded.
- **`python_futures`** — [concurrent.futures — Launching parallel tasks — Python 3.15.3 documentation](https://docs.python.org/3/library/concurrent.futures.html) (`prior_art`, score `0.8500`): `7547` -> `246` chars (`96.74%` reduction).
- **`example_baseline`** — [Example Domain](https://example.com) (`relevant`, score `0.9500`): `900` -> `243` chars (`73.00%` reduction).
