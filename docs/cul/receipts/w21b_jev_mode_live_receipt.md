# `w21b_jev_mode_dogfood` — Receipt for PR `#1284` (`jev_mode` surface, `#1226`)

- **Target Commit:** `7eb2c802229b0f7bba22e428ca39392653d1c972` (`feat(cul): surface additive jev_mode and cache_hit telemetry fields (#1226) (#1284)`)
- **Worktree / Branch:** `.worktrees/w21b_jev_mode_dogfood` (`docs/w21b-jev-mode-live-receipt`, branched from `origin/main`)
- **Honesty Ladder Classification:** `unit_verified` (NOT `live_verified` for live Jev API calls — `scout_mode="mock"` and `jev_live=False` were exercised deterministically offline against the merged `origin/main` code; no live external network or paid Jev endpoint was called).

## Files Changed in PR `#1284`

Command: `git show --stat 7eb2c802229b0f7bba22e428ca39392653d1c972`

- `scripts/cul_jev_parser.py` (`+8`)
- `scripts/cul_web_rag.py` (`+4 / -1`)
- `tests/test_w20b_jev_mode_surface.py` (`+103`)

## 1. Unit Test Receipt (`pytest`)

Command:
python -m pytest tests/test_w20b_jev_mode_surface.py -v
Exit code: 0
Output: 5 passed in 0.67s (PYTEST_EXIT=0)

## 2. Non-Destructive Dogfood Verification Receipt

Exit code: 0 (DOGFOOD_EXIT=0)

classify_capsule: jev_mode="fallback", cache_hit=false
parse_capsules: jev_mode="fallback", cache_hit=false, evidence_count=1, evidence[0].jev_mode="fallback", evidence[0].cache_hit=false
run_web_rag: honesty_label="unit_verified", scout_mode="mock", jev_mode="fallback", cache_hit=false, md_has_jev_mode=true, md_has_cache_hit=true

## Findings

- `scripts/cul_jev_parser.py`: `classify_capsule` and `parse_capsules` surface both `jev_mode` and `cache_hit` at top level and per evidence item.
- `scripts/cul_web_rag.py`: `run_web_rag` propagates `jev_mode` and `cache_hit` into the result dict and renders `**jev_mode:** fallback` and `**cache_hit:** false` in markdown output.
- No regressions observed; all 5 tests in `tests/test_w20b_jev_mode_surface.py` passed.
