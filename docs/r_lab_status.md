# R-Lab Graduation Tracker (`scripts/r_lab_status.py`)

`scripts/r_lab_status.py` is a deterministic, zero-network graduation tracker for **Mega-Epic `#1227`** (Issue `#1271`, **R10 — Superhuman Foom Lab**). It inspects a target repository root and reports the implementation status of R1 through R10 based on expected script paths and matching unit tests.

## Status Rules

For each R-item evaluated under `--repo-root`:

- **`graduated`**: all expected scripts for the item exist under `--repo-root`.
- **`partial`**: at least 1, but not all, expected scripts exist.
- **`pending`**: 0 expected scripts exist.

The tracker also detects matching unit test files using the convention `tests/test_<stem>.py` for each expected script path.

## Tracked Items (R1–R10)

| ID | Title | Candidate Script Paths |
| --- | --- | --- |
| R1 | Jev-Routed Live Web RAG for /research-plan | `scripts/cul_web_rag.py`, `scripts/cul_research_scout.py`, `scripts/cul_scout_cache.py`, `scripts/evidence_capsule.py` |
| R2 | Cross-Shift Semantic Memory / Zero-Re-Read Cache | `scripts/shift_brief_cache.py`, `scripts/memory_rollup.py` |
| R3 | Speculative Parallel Branch Races | `scripts/speculative_race.py` |
| R4 | Autonomous Failure-to-Regression-Test Synthesizer | `scripts/ci_failure_repro_draft.py` |
| R5 | Self-Healing CI / Fast Gate Runtime Optimizer | `scripts/run_fast_gate_local.py`, `scripts/ci_router.py` |
| R6 | Multi-Desktop Parallel Browser Farms | `scripts/cul_cdp_multitab_bench.py`, `scripts/cul_hwnd_scaling_bench.py` |
| R7 | Swarm Cockpit Visual Diff & Latency Oracle | `scripts/north_star_cul_demo.py`, `scripts/live_activation_verify.py` |
| R8 | Adaptive Gear-Shifting from Real Velocity Telemetry | `scripts/gear_shifting.py`, `scripts/velocity_telemetry.py` |
| R9 | Prior-Art Pyramid + Graveyard Auto-Consult | `scripts/prior_art_consult.py`, `scripts/graveyard_graph.py` |
| R10 | Superhuman Foom Lab Graduation Tracker | `scripts/r_lab_status.py` |

## Example CLI Commands

```bash
# Default markdown report against the current repository root
python scripts/r_lab_status.py

# Machine-readable JSON report
python scripts/r_lab_status.py --format json

# Evaluate an alternate repository root
python scripts/r_lab_status.py --repo-root /path/to/repo --format json
```
