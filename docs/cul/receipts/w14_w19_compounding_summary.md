# `[MEGA-EPIC Q]` (`#1226`) Waves 14–19 Compounding Summary

Roll-up of verified engineering receipts, PR SHAs, and compounding performance/compression metrics across Waves 14–19 for the Fractalpus CUL Dogfooding campaign (`#1226`). Per the **Honesty Ladder**, each entry preserves its exact evidence tier (`unit_verified`, `live_verified`, `docs_verified`).

## Wave-by-Wave Verified Roll-Up

| Wave | PR / Lane | Commit SHA | Evidence Tier | Scope & Verified Metrics |
|---|---|---|---|---|
| **Wave 14** | [`wave14_cul_jev_dogfood.md`](./wave14_cul_jev_dogfood.md) | — | `live_verified` / baseline | Baseline CUL + Jev multi-tab web research dogfood receipt. |
| **Wave 15** | PR `#1255` | `400023f8` | `unit_verified` | DOM-ready wait fix (`#1247`); `7 passed`. |
| **Wave 15** | PR `#1256` | `d330a722` | `unit_verified` | Two-level schema compatibility (`#1248`); `12 passed`. |
| **Wave 16** | PR `#1259` ([`WAVE_14_15_HONESTY_LADDER_RECEIPT.md`](../WAVE_14_15_HONESTY_LADDER_RECEIPT.md)) | `293f501b` | `docs_verified` | W14–W15 Honesty Ladder rollup. |
| **Wave 16** | PR `#1260` (`tests/test_cul_e2e_pipeline.py`) | `d891d0f6` | `unit_verified` | E2E pipeline tests (`scout -> jev_parser -> web_rag`); `30 passed`. |
| **Wave 16** | `W16a` live research scout + Jev fallback | — | `live_verified` | 3/3 real public URLs; `7475 -> 489` chars (**`93.46%` reduction**), `kept=2, filtered=1`, `jev_mode=fallback`. |
| **Wave 17** | PR `#1265` ([`WAVE_16_HONESTY_LADDER_RECEIPT.md`](../WAVE_16_HONESTY_LADDER_RECEIPT.md)) | `5c750933` | `docs_verified` | W16 Honesty Ladder rollup. |
| **Wave 17** | PR `#1267` | `677f0c40` | `unit_verified` | Content-hashed scout cache with TTL. |
| **Wave 17** | PR `#1268` ([`w17a_cul_vqa_receipt.md`](./w17a_cul_vqa_receipt.md)) | `14b3f64f` | `live_verified` | Live headless VQA receipt; `8/8`. |
| **Wave 18** | PR `#1272` ([`WAVE_17_HONESTY_LADDER_RECEIPT.md`](../WAVE_17_HONESTY_LADDER_RECEIPT.md)) | `592aaba1` | `docs_verified` | W17 Honesty Ladder rollup. |
| **Wave 18** | PR `#1277` | `c2838143` | `docs_verified` | Portable relative-link fix unblocking `main` CI. |
| **Wave 18** | PR `#1273` | `cde0a392` | `unit_verified` | `jev_tile_search` wired via `_sibling_loader`. |
| **Wave 18** | `w18b` live cache dogfood ([`WAVE_18_HONESTY_LADDER_RECEIPT.md`](../WAVE_18_HONESTY_LADDER_RECEIPT.md)) | — | `live_verified` | Live TTL cache speedup: `4425.92ms -> 1514.14ms` (**`2.92x` speedup**). |
| **Wave 19** | PR `#1280` ([`WAVE_18_HONESTY_LADDER_RECEIPT.md`](../WAVE_18_HONESTY_LADDER_RECEIPT.md)) | `91557bcc` | `docs_verified` | W18 Honesty Ladder rollup. |
| **Wave 19** | PR `#1279` ([`w19a_cul_vqa_jev_live_verified.md`](./w19a_cul_vqa_jev_live_verified.md)) | `46dea096` | `live_verified` | Live-verified `#1273`: `jev_tile_search_used=true`, `8/8`, `foreground_stolen=false`, `console_errors=0`. |
| **Wave 19** | PR `#1281` ([`w19b_web_rag_e2e_live_verified.md`](./w19b_web_rag_e2e_live_verified.md)) | `74cde431` | `live_verified` | Live E2E `web_rag`: cold `3747.27ms -> warm 212.86ms` (**`17.6x` speedup**), `9063 -> 489` chars (**`94.6%` reduction**). |

## Compounding Metrics Trend

| Metric | Early Baseline | Latest Verified (`W19`) | Compounding Gain |
|---|---|---|---|
| **Payload Compression** | `7475 -> 489` chars (`93.46%`, `W16a`) | `9063 -> 489` chars (**`94.6%`**, `W19b` `#1281`) | **+1.14 pp** compression on larger input |
| **Cache / Warm Latency** | `4425.92ms -> 1514.14ms` (**`2.92x`**, `W18b`) | `3747.27ms -> 212.86ms` (**`17.6x`**, `W19b` `#1281`) | **6.0x** higher speedup factor |
| **Live VQA & Tile Search** | `8/8` headless VQA (`W17a` `#1268`) | `8/8`, `jev_tile_search_used=true`, `foreground_stolen=false`, `console_errors=0` (`W19a` `#1279`) | Live `jev_tile_search` verified non-intrusively |
| **E2E Pipeline Coverage** | Unit & schema fixes (`#1255`, `#1256`) | `30 passed` E2E pipeline suite (`W16b` `#1260`) + live E2E `web_rag` (`W19b` `#1281`) | End-to-end verified from CLI to live run |

## Scope & Open Mega-Epics

- Part of **`[MEGA-EPIC Q]` (`#1226`)** — CUL Dogfooding.
- Related persistent epics kept **OPEN**: `[MEGA-EPIC P]` (`#1093`), `[MEGA-EPIC Q]` (`#1226`), `[MEGA-EPIC R]` (`#1227`).
- All links in this document use relative markdown paths only for CI portability.
