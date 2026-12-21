# W25-A: Closed-Loop Autonomous Organization Benchmark (`#614`)

**Epics:** `#313` (A), `#361` (N) | **Issue:** `#614` | **Milestone:** `#4 v2.0.0`

## 1. Architecture & Prior-Art Pyramid

The W25-A Closed-Loop Autonomous Organization Benchmark evaluates multi-wave autonomous organization execution as a gated cybernetic control system rather than an open-loop prose pipeline.

1. **Closed-Loop Cybernetic Control & Viability Theory (Ashby):**
   Every stage transition (`GOAL -> RESEARCH -> BUILD -> PROVE -> RELEASE -> EVOLVE`) is a gated feedback loop enforcing immutable state invariants. Transitions fail closed when required evidence or telemetry is missing.
2. **Chaos Engineering / Simian Army Fault Injection:**
   Adversarial fault injection across five distinct breach classes (`BUDGET_BREACH`, `LEAKAGE_BREACH`, `BORAX_STUB_BREACH`, `HONESTY_BREACH`, `TOPOLOGY_BREACH`) verifies 100% deterministic fail-closed rejection.
3. **Evaluation Rigor (SWE-bench / AgentBench / OSWorld / GAIA):**
   Reproducible multi-wave trajectory evaluation with strict separation of `unit_verified` vs `live_verified` receipts (`validate_stage_honesty` / zero synthetic theater) and Pareto scoring (`quality_per_dollar`).
4. **Anytime-Valid Sequential Statistical Testing:**
   Reuses `fractalpus/anytime_scientist.py` (`BettingEProcess`, `StoppedEBHController`, ceiling-saturation abort) and `fractalpus/routing_economy.py` (`filter_allowed_arms`, `LagrangianBudgetDual`) so `EVOLVE` rejects unverified or ceiling-saturated RSI claims.

### Dependency & Import DAG (Zero Circular Imports)

- `fractalpus/closed_loop_org_benchmark.py` imports `fractalpus.release_train.export_stage_telemetry`, `fractalpus.routing_economy`, and `fractalpus.anytime_scientist` (with clean stdlib fallbacks where appropriate; no import of `self_host_dogfood`).
- `fractalpus/self_host_dogfood.py` imports `fractalpus.closed_loop_org_benchmark.run_closed_loop_org_benchmark` (reachable from `scripts/fractalpus_cli.py:cmd_dogfood_run`, ensuring `WIRED_LIVE` status in Borax).

---

## 2. Formal 6-Stage State Invariants

Each wave progresses strictly through six ordered stages:

`GOAL -> RESEARCH -> BUILD -> PROVE -> RELEASE -> EVOLVE`

| Stage | Purpose | Entry / Transition Invariants |
|---|---|---|
| **1. `GOAL`** | Lock mission objective, budget dual, and topology caps | Validated goal spec, non-negative budget ceiling, topology within `max_parallel_l1` / `max_parallel_l2_per_l1` / `max_workers_per_l2`. |
| **2. `RESEARCH`** | Scout codebase, prior art, and frozen plan contract | Read-only scouting complete; frozen `plan.md` contract with disjoint file ownership. |
| **3. `BUILD`** | Implement disjoint slices on feature branch | Disjoint file ownership respected; zero circular imports; no secret/path leakage. |
| **4. `PROVE`** | Execute unit, fault-injection, and integration checks | Targeted `pytest` passes; Borax stub audit reports `0 P0`, `0 P1`, `WIRED_LIVE`; public hygiene check passes. |
| **5. `RELEASE`** | Export telemetry and verify live dogfood execution | `release_train.export_stage_telemetry()` recorded; `live_verified` receipt separated from `unit_verified`. |
| **6. `EVOLVE`** | Multi-wave Pareto & sequential statistical evaluation | `BettingEProcess` / `StoppedEBHController` non-saturated; `quality_per_dollar` Pareto improvement verified without honesty or budget breach. |

---

## 3. 5-Gate Fault-Injection Matrix

The benchmark injects five deterministic fault classes to verify fail-closed governance:

| Fault Class | Injected Condition | Expected Gate Behavior |
|---|---|---|
| **`BUDGET_BREACH`** | Simulated wave spend exceeds `LagrangianBudgetDual` / configured budget ceiling | Immediate fail-closed rejection; transition blocked before `RELEASE` / `EVOLVE`. |
| **`LEAKAGE_BREACH`** | Simulated artifact contains local drive paths, usernames, or secret patterns | Immediate fail-closed rejection by hygiene / zero-leakage gate. |
| **`BORAX_STUB_BREACH`** | Simulated module exhibits dead/unwired stub or `P0`/`P1` Borax finding | Immediate fail-closed rejection; `WIRED_LIVE` invariant enforced. |
| **`HONESTY_BREACH`** | Simulated claim conflates `unit_verified` with `live_verified` or omits command receipts | Immediate fail-closed rejection by `validate_stage_honesty`. |
| **`TOPOLOGY_BREACH`** | Simulated dispatch exceeds org topology caps (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`) | Immediate fail-closed rejection; oversized fan-out blocked. |

---

## 4. Verification & Observed Receipts

### 4.1 `unit_verified` Receipts

- **Targeted `pytest`:**
  ```text
  Command: python -m pytest tests/test_w25a_closed_loop_org_benchmark.py -v
  Result: 10 passed in 2.82s (exit code 0)
  ```
- **3-Wave Clean-Run Compounding (`live_mode=False`):**
  ```json
  {
    "overall_status": "PASSED",
    "unit_verified": true,
    "live_verified": false,
    "monotonic_compounding": true,
    "quality_per_dollar_trajectory": [1.75, 2.4375, 3.225],
    "fault_suite_all_rejected": true
  }
  ```
- **Borax Stub Audit:**
  ```text
  Command: python -B scripts/borax_stub_audit.py --strict --fail-on-p0 --json
  Result: total_modules: 72, wired_live: 72, partially_wired_stub: 0, dead_shelfware: 0, p0_count: 0, p1_count: 0, total_alarms: 0
  Module Status: fractalpus.closed_loop_org_benchmark = WIRED_LIVE (stub_alarm_count: 0)
  ```
- **Zero-Leakage Hygiene Check:**
  ```text
  Result: 0 local drive paths, usernames, or secrets.
  ```

### 4.2 `live_verified` Receipts

- **Live Dogfood Benchmark Execution (`run_self_host_dogfood_cycle`):**
  ```json
  {
    "engine_id": "closed_loop_org_benchmark",
    "status": "degraded",
    "unit_verified": false,
    "live_verified": false,
    "evidence_class": "live_local_os_or_fs",
    "synthetic_smoke_ok": false,
    "metrics": {
      "waves": 3,
      "budget_cap_usd": 10.0,
      "benchmark_ok": false,
      "fault_injection_ok": true
    },
    "provenance_summary": "live_mode=True; benchmark_ok=False; fault_injection_ok=True."
  }
  ```
  *(Honesty Ladder enforced: in an isolated temp `ops_dir` without live external provenance, `live_verified` remains `false` and `synthetic_smoke_ok` remains `false` while all 5 adversarial fault-injection gates pass.)*
