# `w22a_jev_mode_live_bench` — Benchmark Receipt for PR `#1284` (`jev_mode` & `cache_hit`, `#1226`)

- **Target PR / Commit:** `#1284` (`7eb2c802229b0f7bba22e428ca39392653d1c972`)
- **Prior Receipt:** [`docs/cul/receipts/w21b_jev_mode_live_receipt.md`](w21b_jev_mode_live_receipt.md) (`#1285`)
- **Inspected Modules:** [`scripts/cul_jev_parser.py`](../../../scripts/cul_jev_parser.py), [`scripts/cul_web_rag.py`](../../../scripts/cul_web_rag.py), [`tests/test_w20b_jev_mode_surface.py`](../../../tests/test_w20b_jev_mode_surface.py)
- **Worktree / Branch:** `docs/w22a-jev-mode-live-bench` (branched from `origin/main` at `48b729b`)
- **Honesty Ladder Classification:** `unit_verified` (NOT `live_verified` and NOT `cache_verified`).
  - Reason 1 (Live Jev): `jev_gates.jev_adapter` is present (`has_jev_adapter=true`), but calling `cul_jev_parser.parse_capsules(..., live=True)` without a custom `jev_fn` took `419.595 ms` and fell back to `jev_mode="fallback"` (no live endpoint/credentials succeeded).
  - Reason 2 (Cache): Independent read-only audit confirmed [`scripts/cul_jev_parser.py`](../../../scripts/cul_jev_parser.py) line 398 hardcodes `"cache_hit": False` with no cache lookup/write path; `parse_capsules()` lines 416, 423–425, 437, and 451 only propagate that flag.

## 1. Benchmark Results (Non-Destructive `python -c` Run)

Exit code: `0`

| Path | Mode | Latency (ms) | Speedup (cold / warm) | `jev_mode` | `cache_hit` | Raw → Capsule (chars) | Reduction | Est. Tokens (~4 ch/tok) | Kept / Filtered |
| :--- | :--- | ---: | ---: | :--- | :--- | :--- | ---: | :--- | :--- |
| `cul_jev_parser.parse_capsules` (cold) | `live=False` | `0.822` | — | `fallback` | `false` | `6091` → `722` | `88.15%` | `1523` → `180` | `3` / `1` |
| `cul_jev_parser.parse_capsules` (warm) | `live=False` | `0.649` | `1.27x` | `fallback` | `false` | `6091` → `722` | `88.15%` | `1523` → `180` | `3` / `1` |
| `cul_jev_parser.parse_capsules` (live attempt) | `live=True` | `419.595` | — | `fallback` | `false` | `6091` → `722` | `88.15%` | `1523` → `180` | `3` / `1` |
| `cul_web_rag.run_web_rag` (cold) | `scout_mode="mock"`, `jev_live=False` | `53.167` | — | `fallback` | `false` | `248` → `0` | `100.0%` | `62` → `0` | `0` / `2` |
| `cul_web_rag.run_web_rag` (warm) | `scout_mode="mock"`, `jev_live=False` | `64.671` | `0.82x` | `fallback` | `false` | `248` → `0` | `100.0%` | `62` → `0` | `0` / `2` |

### Additional Telemetry Checks
- `cul_web_rag` markdown surface: `md_has_jev_mode=true`, `md_has_cache_hit=true`, `honesty_label="unit_verified"`.
- `foreground_stolen`: **N/A** (offline/headless Python path; no desktop window or browser tab opened).
- `console_errors`: **N/A** (no browser/VQA path exercised).

## 2. Unit Test Receipt (`pytest`)

Command:
```text
python -m pytest D:/Fractalpus/.worktrees/w22a_jev_mode_live_bench/tests/test_w20b_jev_mode_surface.py -v
```
Exit code: `0`
Output: `5 passed in 0.38s`

## 3. Raw Benchmark JSON Output

```json
{
  "has_jev_adapter": true,
  "parser_cold": {
    "ms": 0.822,
    "jev_mode": "fallback",
    "cache_hit": false,
    "raw_chars": 6091,
    "capsule_chars": 722,
    "reduction_pct": 88.15,
    "raw_tokens_est": 1523,
    "capsule_tokens_est": 180,
    "kept_count": 3,
    "filtered_count": 1
  },
  "parser_warm": {
    "ms": 0.649,
    "speedup_x": 1.27,
    "jev_mode": "fallback",
    "cache_hit": false
  },
  "parser_live_attempt": {
    "ms": 419.595,
    "jev_mode": "fallback",
    "cache_hit": false,
    "reduction_pct": 88.15
  },
  "web_rag_cold": {
    "ms": 53.167,
    "honesty_label": "unit_verified",
    "scout_mode": "mock",
    "jev_mode": "fallback",
    "cache_hit": false,
    "raw_chars": 248,
    "capsule_chars": 0,
    "reduction_pct": 100.0,
    "md_has_jev_mode": true,
    "md_has_cache_hit": true
  },
  "web_rag_warm": {
    "ms": 64.671,
    "speedup_x": 0.82,
    "jev_mode": "fallback",
    "cache_hit": false
  }
}
```
