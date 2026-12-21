# Wave 14–15 Honesty Ladder Receipt (`#1226` / `P-17a`–`P-18c`)

- **Epic:** `#1226` (`[MEGA-EPIC Q]` — CUL Dogfooding)
- **Branch:** `docs/cul-wave14-15-receipts`
- **Timestamp (UTC):** `2026-12-21T22:05:00Z`
- **Honesty Scope:** Cross-links **unit-verified / merged** fixes from Wave 14–15 (`#1255`, `#1256`) alongside the **open** Wave 15 finding (`#1249`). Does **not** claim `#1249` is closed or live-verified.

## 1. Wave 14 Baseline

- **Receipt:** [`receipts/wave14_cul_jev_dogfood.md`](./receipts/wave14_cul_jev_dogfood.md) (`#1236`, `P-17a`)
- **Honesty Label:** `live_verified_scout_fallback_jev`
- **Key Findings:**
  1. Premature `Runtime.evaluate` after `Page.navigate` returned titles with empty body arrays on 3 of 6 pages -> tracked and fixed in **PR `#1255`** (`#1247`).
  2. Schema mismatch between `cul_research_scout.py` (`{"tool": ..., "capsules": [...]}`) and `cul_jev_parser.py` (expected top-level list) -> tracked and fixed in **PR `#1256`** (`#1248`).
  3. Graceful `jev_mode: "fallback"` when live `jev_adapter` / Jev API is unavailable -> tracked in **Issue `#1249`** (`P-18c`, still **OPEN**).

## 2. Wave 15 Fixes & Open Findings (Honesty Ladder)

| Item | Issue / Status | Merge Commit | Files / Diffstat | Honesty Level | Verification Receipt |
| --- | --- | --- | --- | --- | --- |
| **PR `#1255`** — DOM-ready wait before `Runtime.evaluate` | `#1247` (**CLOSED**) | `400023f8dba9aa375da96378f15a25e8ea0ea87b` (`400023f`) | `scripts/cul_research_scout.py` (`+44/-0`), `tests/test_cul_research_scout.py` (`+57/-0`) | `unit_verified` (merged) | `7 passed` |
| **PR `#1256`** — Two-level schema compat between `cul_research_scout.py` and `cul_jev_parser.py` | `#1248` (**CLOSED**) | `d330a722164014fccdc285963fbe5470fcfe5d52` (`d330a72`) | `scripts/cul_jev_parser.py`, `tests/test_cul_jev_parser.py` (`+72/-5`) | `unit_verified` (merged) | `12 passed in 1.69s` |
| **Issue `#1249`** (`P-18c`) — Honest `jev_mode` fallback / offline deterministic `north_star_cul_demo.py` finding | `#1249` (**OPEN**) | *(none — open)* | — | `open` / **not** `live_verified` | Requires explicit live/offline distinction; do not claim `#1249` is closed or live-verified |

## 3. Honesty Ladder Distinction

- **`unit_verified` (PR `#1255`, PR `#1256`):** Deterministic pytest suites passed on the merged code (`7 passed` for `cul_research_scout`, `12 passed in 1.69s` for `cul_jev_parser`). This does **not** substitute for a live multi-tab CDP + live Jev re-run.
- **`open` / not `live_verified` (Issue `#1249`):** The honest `jev_mode` fallback / offline deterministic `north_star_cul_demo.py` finding remains open (`P-18c`).

## 4. Rollback Condition

All changes in this receipt are strictly scoped to `docs/cul/**`. To roll back, revert this commit/PR.
