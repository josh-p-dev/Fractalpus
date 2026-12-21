# Wave 18 Honesty Ladder Receipt (`#1226` / `W18a`–`W18c` + `sniper_w17a_uri`)

- **Epic:** `#1226` (`[MEGA-EPIC Q]` — CUL Dogfooding)
- **Branch:** `docs/w19c-wave18-honesty-ladder`
- **Timestamp (UTC):** `2026-12-21T22:35:00Z`
- **Honesty Scope:** Records the exact Wave 18 receipts across `live_verified`, `unit_verified`, and `docs_verified`. All links are strictly portable relative paths or GitHub URLs.

## 1. Wave 18 Summary (Honesty Ladder)

| Item | Status / PR / Commit | Scope | Honesty Level | Exact Receipt |
| --- | --- | --- | --- | --- |
| **`w18b_cache_dogfood`** — Live TTL scout cache dogfood | PR `#1267` TTL cache | 3/3 HTTP 200 public URLs | `live_verified` | `byte_parity=true`, zero `sys.path` mutations; aggregate `4425.92 ms -> 1514.14 ms` (**`2.92x` speedup**) |
| **`w18a_jev_tile_fix`** — `_sibling_loader` fix for `jev_tile_search` | PR `#1273` (**MERGED** `cde0a39242d49e40471d3d3a15e489e17ad70852`) | `jev_tile_search` loading via `_sibling_loader` | `unit_verified` | Zero `sys.path` mutations; `34 passed in 13s` |
| **`w18c_w17_docs`** — Wave 17 Honesty Ladder receipt doc | PR `#1272` (**MERGED** `592aaba1bc14c515c097d7bd6761f259c6e72892`) | [`WAVE_17_HONESTY_LADDER_RECEIPT.md`](./WAVE_17_HONESTY_LADDER_RECEIPT.md) | `docs_verified` (merged) | Wave 17 receipts indexed (`W17a`–`W17c`) |
| **`sniper_w17a_uri`** — Portable URI CI hotfix | PR `#1277` (**MERGED** `c28381431ee4109668e52653964da72f3b1e10e1`) | [`receipts/w17a_cul_vqa_receipt.md`](./receipts/w17a_cul_vqa_receipt.md) (line 54) | `docs_verified` (merged) | Fixed non-portable local file URI link, unblocking `main` CI |

## 2. `w18b_cache_dogfood` Per-URL Breakdown (`live_verified`)

| Public URL | Cold Latency | Warm Latency | Speedup | Payload Size |
| --- | ---: | ---: | ---: | ---: |
| `https://example.com` | `1347.74 ms` | `560.07 ms` | `2.41x` | `2851 B` |
| `https://docs.python.org/3/library/hashlib.html` | `1455.73 ms` | `513.58 ms` | `2.83x` | `9958 B` |
| `https://www.python.org/psf/about/` | `1622.45 ms` | `440.49 ms` | `3.68x` | `5232 B` |
| **Aggregate** | **`4425.92 ms`** | **`1514.14 ms`** | **`2.92x`** | **`byte_parity=true`** |

## 3. Honesty Ladder Distinction

- **`live_verified` (`w18b_cache_dogfood` on PR `#1267` TTL cache):** 3/3 HTTP 200 public URLs fetched cold vs. warm with `byte_parity=true` and zero `sys.path` mutations (`4425.92 ms -> 1514.14 ms`, **`2.92x` speedup**).
- **`unit_verified` (`w18a_jev_tile_fix` / PR `#1273`, merged `cde0a39242d49e40471d3d3a15e489e17ad70852`):** Loaded `jev_tile_search` via `_sibling_loader` with graceful fallback and zero `sys.path` mutations (`34 passed in 13s`).
- **`docs_verified` (`w18c_w17_docs` / PR `#1272`, merged `592aaba1bc14c515c097d7bd6761f259c6e72892`):** Wave 17 Honesty Ladder receipt doc ([`WAVE_17_HONESTY_LADDER_RECEIPT.md`](./WAVE_17_HONESTY_LADDER_RECEIPT.md)).
- **`docs_verified` (`sniper_w17a_uri` / PR `#1277`, merged `c28381431ee4109668e52653964da72f3b1e10e1`):** Replaced non-portable local file URI link in `docs/cul/receipts/w17a_cul_vqa_receipt.md:54`, unblocking `main` CI.

## 4. Rollback Condition

All changes in this receipt are strictly scoped to `docs/cul/**`. To roll back, revert this commit/PR.
