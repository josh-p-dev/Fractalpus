# W23A Live Interactive UI Bug Hunter Receipt (#1226)

- **Branch:** `feat/w23a-live-ui-bug-hunter`
- **Issue:** `#1226` ("Closed-Loop Live Interactive UI Bug Hunter")
- **Honesty Label:** `live_verified` (self-hosted local HTTP fixture) + `unit_verified` (pytest regression suite)

## Summary of Changes

1. **Bug Fix (`cache_hit` propagation):**
   - [scripts/cul_jev_parser.py](../../../scripts/cul_jev_parser.py): Updated `_call_jev_live()` and `classify_capsule()` to propagate `cache_hit` from Jev response envelopes (`raw_response["cache_hit"]` or `raw_response["meta"]["cache_hit"]`) instead of hardcoding `"cache_hit": False`. Fallback paths continue reporting `cache_hit: False`.
   - [tests/test_cul_jev_parser.py](../../../tests/test_cul_jev_parser.py): Added `test_live_cache_hit_propagation`.

2. **Interactive Live UI Bug Hunter:**
   - [scripts/cul_live_ui_bug_hunter.py](../../../scripts/cul_live_ui_bug_hunter.py): Reusable stdlib-only probe serving a local interactive fixture app (or targeting `--url`), exercising 6 interaction kinds (`click_tab`, `filter_search`, `submit_form`, `switch_viewport`, `empty_state`, `error_state`) across `1280x720` and `390x844`, and asserting `foreground_stolen == 0` and `console_errors == 0`.
   - [tests/test_w23a_live_ui_bug_hunter.py](../../../tests/test_w23a_live_ui_bug_hunter.py): Added focused unit tests covering self-hosted pass, CLI `--json` smoke, and unreachable URL failure.

## Live Verification Receipt

Command:
```bash
python scripts/cul_live_ui_bug_hunter.py --json
```

Observed results:
- `passed`: `true`
- `honesty_label`: `"live_verified"`
- `foreground_stolen`: `0`
- `console_errors`: `0`
- `viewports_checked`: `["1280x720", "390x844"]`
- `interactions`: all 6/6 (`click_tab`, `filter_search`, `submit_form`, `switch_viewport`, `empty_state`, `error_state`) passed with `ok: true`
- `elapsed_ms`: `540.14`

Regression tests:
```bash
pytest tests/test_cul_jev_parser.py tests/test_w20b_jev_mode_surface.py tests/test_w23a_live_ui_bug_hunter.py -q
```
All tests passed (exit code `0`).
