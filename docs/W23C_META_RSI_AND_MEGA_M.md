# W23C: Meta-RSI Loop & Mega-M Benchmark Integration

## Overview

Wave 23C (`feat/w23c-meta-rsi-loop`) closes the recursive self-improvement (RSI) loop by wiring telemetry mining, policy mutation, anytime-valid sequential statistical gating, dual-lane verification (Lane A coevolution + Lane B calibrated Mega-M benchmark), and shadow PR proposal emission into a single deterministic orchestrator: `fractalpus.meta_rsi_loop.MetaRSILoop`.

Core safety invariants enforced in code:
- **Frozen Baseline SHA-256**: `baseline_sha256` is deterministically computed from the canonical JSON serialization of the baseline policy at loop construction.
- **No Auto-Merge**: `auto_merge: bool = False` is strictly enforced in `__post_init__` of `MetaRSIConfig`, `ShadowPRProposalPacket`, and `MetaRSICycleReport`.
- **Automatic Rollback Trigger**: `rollback_trigger = True` (with `rollback_reason`) fires automatically when `AnytimeScientist` verdicts `GRAVEYARDED`, when Lane B score regresses below `baseline_score - regression_tolerance`, or when `expected_delta` is negative beyond tolerance.

---

## Prior-Art Pyramid

| Layer | Primitive | Role in W23C | Module |
| :--- | :--- | :--- | :--- |
| **Anytime-Valid Statistics** | `BettingEProcess`, `SymmetricEProcess`, `StoppedEBHController` | Ville's inequality martingale testing ($P_{H_0}(\exists t: W_t \ge 1/\alpha) \le \alpha$) and FDR control across mutated candidates | `fractalpus.anytime_scientist`, `fractalpus.eval_firewall` |
| **Causal Off-Policy Evaluation** | `DoublyRobustOPE`, `LoggedTrace` | DR-OPE pre-screening of candidate mutations against logged traces before running expensive rollouts | `fractalpus.causal_replay`, `fractalpus.anytime_scientist` |
| **Coevolutionary Forge (Lane A)** | `AnchoredCoevolutionForge` (with fallback to `CoevolutionForge`) | Adversarial / anchored holdout pass-rate verification across generations | `fractalpus.coevolution_forge` / optional Lane A module |
| **Stigmergic Mega-M (Lane B)** | `run_calibrated_mega_m_benchmark` (with fallback to `StigmergicBusBridge`) | Calibrated multi-agent benchmark evaluation with stigmergic bus routing | `fractalpus.stigmergic_bus_bridge` / optional Lane B module |
| **Orchestration & Wiring** | `MetaRSILoop`, `ShadowRSIDaemon --meta-rsi`, `evolve_engine.run_meta_rsi_loop` | End-to-end closed loop emitting `ShadowPRProposalPacket` with `provenance_sha256` | `fractalpus.meta_rsi_loop`, `fractalpus.shadow_rsi_daemon`, `fractalpus.evolve_engine` |

---

## Pre-Registered Statistics & Acceptance Criteria

- **Significance level ($\alpha$)**: `0.05` (threshold $1/\alpha = 20.0$ for `BettingEProcess`).
- **FDR control ($q$)**: `0.05` via `StoppedEBHController`.
- **Minimum ESS**: `>= 10.0` (configurable via `MetaRSIConfig.min_ess`; `30.0` default in `AnytimeConfig`).
- **Maximum clipping rate**: `<= 0.25`.
- **Regression tolerance**: `0.0` default (`lane_b_score + regression_tolerance < baseline_score` triggers rollback).
- **Backward compatibility**: All existing tests in `tests/test_w22b_anytime_scientist.py` must continue to pass.

---

## Honesty Ladder Receipts

| Claim | Status | Verification Command / Evidence |
| :--- | :--- | :--- |
| `fractalpus/meta_rsi_loop.py` implemented with `MetaRSIConfig`, `ShadowPRProposalPacket`, `MetaRSICycleReport`, `MetaRSILoop` | `unit_verified` | Covered by `tests/test_w23c_meta_rsi_loop.py` on `feat/w23c-meta-rsi-loop` |
| `ShadowRSIDaemon --meta-rsi` CLI flag and `run_meta_rsi_cycle` hook mounted | `unit_verified` | Covered by `tests/test_w23c_meta_rsi_loop.py` (`TestWiringHooks`) |
| `evolve_engine.py` exports `run_meta_rsi_loop` and optional `AnchoredCoevolutionForge` | `unit_verified` | Covered by `tests/test_w23c_meta_rsi_loop.py` (`TestWiringHooks`) |
| Unit & integration test suite (`tests/test_w22b_anytime_scientist.py`, `tests/test_w23c_meta_rsi_loop.py`) | `unit_verified` | `python -m pytest tests/test_w22b_anytime_scientist.py tests/test_w23c_meta_rsi_loop.py -q` |
| Live production deployment / `live_verified` end-to-end run | Not Performed (`live_verified` not claimed) | Only `unit_verified` receipts exist on this branch |
| Live production merge / auto-merge | Not Performed (Intentional) | `auto_merge=False` enforced by dataclass invariant |
