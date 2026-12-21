# Wave 104a — R-Lab Live CLI Verification Receipt (Epic #1227)

- **Date:** 2026-12-21
- **Worktree:** `D:\Fractalpus-ops\worktrees\w104a_r_lab_verify`
- **Branch:** `feat/w104a-r-lab-verify`
- **Base Commit (`origin/main`):** `969d788` (`feat(r-lab): add R1..R10 graduation tracker (#1271) (#1274)`)
- **Status:** `live_verified` (21/21 CLI entrypoints exited `0` with zero import/runtime errors)

## 1. `scripts/r_lab_status.py` Output

Command:
```powershell
python scripts/r_lab_status.py
```
Exit code: `0`

```markdown
# Mega-Epic #1227 — R-Lab Graduation Status (Issue #1271)

Total: **10** | Graduated: **10** | Partial: **0** | Pending: **0**

| ID | Title | Status | Scripts Present | Scripts Missing | Tests Present |
| --- | --- | --- | --- | --- | --- |
| R1 | Jev-Routed Live Web RAG for /research-plan | `graduated` | `scripts/cul_web_rag.py`, `scripts/cul_research_scout.py`, `scripts/cul_scout_cache.py`, `scripts/evidence_capsule.py` | - | `tests/test_cul_web_rag.py`, `tests/test_cul_research_scout.py`, `tests/test_evidence_capsule.py` |
| R2 | Cross-Shift Semantic Memory / Zero-Re-Read Cache | `graduated` | `scripts/shift_brief_cache.py`, `scripts/memory_rollup.py` | - | `tests/test_shift_brief_cache.py` |
| R3 | Speculative Parallel Branch Races | `graduated` | `scripts/speculative_race.py` | - | `tests/test_speculative_race.py` |
| R4 | Autonomous Failure-to-Regression-Test Synthesizer | `graduated` | `scripts/ci_failure_repro_draft.py` | - | `tests/test_ci_failure_repro_draft.py` |
| R5 | Self-Healing CI / Fast Gate Runtime Optimizer | `graduated` | `scripts/run_fast_gate_local.py`, `scripts/ci_router.py` | - | `tests/test_ci_router.py` |
| R6 | Multi-Desktop Parallel Browser Farms | `graduated` | `scripts/cul_cdp_multitab_bench.py`, `scripts/cul_hwnd_scaling_bench.py` | - | `tests/test_cul_cdp_multitab_bench.py` |
| R7 | Swarm Cockpit Visual Diff & Latency Oracle | `graduated` | `scripts/north_star_cul_demo.py`, `scripts/live_activation_verify.py` | - | `tests/test_live_activation_verify.py` |
| R8 | Adaptive Gear-Shifting from Real Velocity Telemetry | `graduated` | `scripts/gear_shifting.py`, `scripts/velocity_telemetry.py` | - | `tests/test_gear_shifting.py`, `tests/test_velocity_telemetry.py` |
| R9 | Prior-Art Pyramid + Graveyard Auto-Consult | `graduated` | `scripts/prior_art_consult.py`, `scripts/graveyard_graph.py` | - | `tests/test_prior_art_consult.py` |
| R10 | Superhuman Foom Lab Graduation Tracker | `graduated` | `scripts/r_lab_status.py` | - | `tests/test_r_lab_status.py` |
```

## 2. R1..R10 & Named Graduated CLI Entrypoints (`--help`)

| Script | Exit Code | First Line of Output |
| --- | --- | --- |
| `scripts/r_lab_status.py` | `0` | `usage: r_lab_status.py [-h] [--repo-root REPO_ROOT] [--format {json,markdown}]` |
| `scripts/cul_web_rag.py` | `0` | `usage: cul_web_rag.py [-h] --query QUERY [--urls [URLS ...]]` |
| `scripts/cul_research_scout.py` | `0` | `usage: cul_research_scout.py [-h] [--urls [URLS ...]] [--urls-file URLS_FILE]` |
| `scripts/cul_scout_cache.py` | `0` | *(no stdout; library/cache helper exited 0)* |
| `scripts/evidence_capsule.py` | `0` | `usage: evidence_capsule.py [-h] [--input INPUT_PATH] --source SOURCE` |
| `scripts/shift_brief_cache.py` | `0` | `usage: shift_brief_cache.py [-h] {compute,check} ...` |
| `scripts/memory_rollup.py` | `0` | `usage: memory_rollup [-h] {compact,recall,status} ...` |
| `scripts/speculative_race.py` | `0` | `usage: speculative_race.py [-h] --candidate CANDIDATES [--oracle ORACLE]` |
| `scripts/ci_failure_repro_draft.py` | `0` | `usage: ci_failure_repro_draft.py [-h] [--input INPUT_PATH]` |
| `scripts/run_fast_gate_local.py` | `0` | `usage: run_fast_gate_local.py [-h] [--self-test] [--base BASE] [--repo REPO]` |
| `scripts/ci_router.py` | `0` | `usage: ci_router.py [-h] [--manifest MANIFEST] [--wave WAVE] [--pr PR]` |
| `scripts/cul_cdp_multitab_bench.py` | `0` | `usage: cul_cdp_multitab_bench.py [-h] [--tabs TABS]` |
| `scripts/cul_hwnd_scaling_bench.py` | `0` | `usage: cul_hwnd_scaling_bench.py [-h] [--windows WINDOWS]` |
| `scripts/north_star_cul_demo.py` | `0` | `usage: north_star_cul_demo.py [-h] [--json] [--summary]` |
| `scripts/live_activation_verify.py` | `0` | `usage: live_activation_verify.py [-h] [--ref REF] [--base-ref BASE_REF]` |
| `scripts/gear_shifting.py` | `0` | `usage: gear_shifting [-h] [--explain] [--config CONFIG] [--slot SLOT]` |
| `scripts/velocity_telemetry.py` | `0` | `usage: velocity_telemetry.py [-h] [--input EXTRA_INPUTS]` |
| `scripts/prior_art_consult.py` | `0` | `usage: prior_art_consult.py [-h] [--keywords KEYWORDS] [--repo-root REPO_ROOT]` |
| `scripts/graveyard_graph.py` | `0` | `usage: graveyard_graph.py [-h] {read} ...` |
| `scripts/browser_farm_plan.py` | `0` | `usage: browser_farm_plan [-h] {plan,cleanup} ...` |
| `scripts/cockpit_latency_diff.py` | `0` | `usage: cockpit_latency_diff.py [-h] --before BEFORE --after AFTER` |

## 3. Conclusion

- Zero missing scripts.
- Zero import/runtime errors across all 21 checked entrypoints on `origin/main` (`969d788`).
- No code fixes were required.
- Note: Epic `#1227` remains open (persistent mega-epic).
