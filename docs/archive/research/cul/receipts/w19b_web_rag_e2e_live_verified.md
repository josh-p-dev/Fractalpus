# Wave 19b Live E2E Dogfood Receipt: `cul_research_scout` -> `cul_jev_parser` -> `cul_web_rag`

- **Status / Honesty Label:** `live_verified` (`scout_mode: live`, headless Chromium via CDP)
- **Epic / Wave:** Epic `#1226` / Wave 19 (`w19b_web_rag_dogfood_l3`)
- **Base Commit:** `cde0a39242d49e40471d3d3a15e489e17ad70852`
- **Pipeline Modules:**
  - [cul_research_scout.py](../../../../../scripts/cul_research_scout.py) (`#1267` TTL cache via `cache_dir`, `cache_ttl_s=3600.0`)
  - [cul_scout_cache.py](../../../../../scripts/cul_scout_cache.py)
  - [cul_jev_parser.py](../../../../../scripts/cul_jev_parser.py) (`jev_live=False`)
  - [cul_web_rag.py](../../../../../scripts/cul_web_rag.py)
- **Query:** `async HTTP request testing documentation`
- **Temp Cache Cleanup:** `tmp_cache_cleaned: true` (isolated temp directory removed in `finally`)

## Per-URL Cold vs Warm E2E Latency & Compression

| URL | Title | Cold (ms) | Warm (ms) | Speedup | Raw Chars | Parsed Chars | Reduction % | `jev_mode` |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `https://docs.python.org/3/library/asyncio.html` | `asyncio — Asynchronous I/O — Python 3.15.3 documentation` | 979.51 | 76.16 | 12.86x | 3630 | 0 | 100.0% | `fallback` |
| `https://developer.mozilla.org/en-US/docs/Web/API/Fetch_API` | `Fetch API - Web APIs \| MDN` | 951.62 | 77.13 | 12.34x | 1453 | 243 | 83.28% | `fallback` |
| `https://docs.pytest.org/en/stable/` | `pytest documentation` | 1816.14 | 59.57 | 30.49x | 3980 | 246 | 93.82% | `fallback` |

> Note: All 3 live fetches completed with `error: null`. `docs.python.org/3/library/asyncio.html` was compressed to `0` parsed chars under offline `fallback` scoring.

## Aggregate Metrics

- **Total Cold Latency:** `3747.27 ms`
- **Total Warm Latency:** `212.86 ms`
- **Aggregate Speedup:** `17.6x`
- **Character Reduction:** `9063 -> 489` chars (`94.6%` reduction)
- **`jev_mode` Observed:** `fallback`

## Single-Command `cul_web_rag.run_web_rag` E2E Check

- **Invocation:** `run_web_rag(query, urls=urls, scout_mode="live", jev_live=False, min_score=0.0, timeout_s=20.0, max_concurrency=3)`
- **Elapsed:** `1068.74 ms`
- **Honesty Label:** `live_verified`
- **Modes:** `scout_mode: live`, `jev_mode: fallback`
- **URLs:** `requested: 3`, `succeeded: 3`, `failed: 0`, `kept_count: 2`
- **Compression:** `9063 -> 489` chars (`94.6%` reduction)

## Observations

1. `cul_research_scout.scout_urls` supports `#1267` TTL caching (`cache_dir`, `cache_ttl_s`, `no_cache`), delivering a **17.6x** aggregate cold-to-warm speedup across the 3 public docs URLs.
2. `cul_web_rag.run_web_rag` does not yet expose `cache_dir` / `cache_ttl_s` / `no_cache` pass-through arguments to `cul_research_scout.scout_urls` (noted as a minor follow-up improvement; not modified in this dogfood-only PR).
3. All links in this receipt use portable relative paths only.
