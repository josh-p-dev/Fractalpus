# Stigmergic Bus Economics

> **Status:** Architecture & Integration Specification (`StigmergicBusBridge` implementation pending in `fractalpus/stigmergic_bus_bridge.py`).

## 1. Overview & Architecture

Stigmergic Bus Economics unifies four Fractalpus subsystems to minimize LLM token burn, enforce hard USD budget caps, and adaptively route multi-agent topologies on `scripts/org_bus.py`:

1. **Adaptive Topology Router (`fractalpus/topology_router.py`):** Uses `LinUCBBandit` (contextual bandit over `ARMS = ("single_agent", "flat_peer_guild", "2tier_lean", "heterogeneous_4tier")` with `FEATURE_DIM = 5`) and `DAG_SHAPES = ("parallel", "sequential", "hierarchical", "hybrid")` to select the leanest topology that satisfies task complexity.
2. **Hardened Budget Ledger (`fractalpus/budget/ledger.py`):** Uses `BudgetLedger` backed by SQLite (`scope_caps`, `reservations`, `window_spend` tables) with atomic `RESERVED -> COMMITTED | ROLLED_BACK | EXPIRED` state transitions to prevent runaway spend.
3. **Zero-Token $F$-Gate FSM & Stigmergy (`fractalpus/stigmergy_compiler.py`, `benchmarks/stigmergy_compiler_w21d.py`):** Evaluates workflow behavior freedom ($F$) via `compute_behavior_freedom`; low-freedom deterministic workflows compile to zero-token finite-state machines (`compile_fsm_smartscript`, `execute_fsm`) coordinated through `PheromoneBlackboard`.
4. **Org Bus Bridge (`fractalpus/stigmergic_bus_bridge.py` -> `scripts/org_bus.py`):** Connects `org_bus.py` launch/watch lifecycles to `StigmergicBusBridge` and `BridgeLaunchResult`.

```text
  Task / Shift Spec
         │
         ▼
  ┌─────────────────────────────────────────────────────────┐
  │  StigmergicBusBridge (fractalpus/stigmergic_bus_bridge) │
  ├─────────────────────────────────────────────────────────┤
  │  1. F-Gate Check (compute_behavior_freedom)             │
  │     ├─ Low-F  ──► compile_fsm_smartscript / execute_fsm │ (0 LLM tokens)
  │     └─ High-F ──► LinUCBBandit.score(x) -> Topology     │
  │  2. BudgetLedger.reserve(...) -> ReservationHandle      │
  │  3. org_bus.py launch / watch                           │
  │  4. BudgetLedger.commit(...) + LinUCBBandit.update(...) │
  └─────────────────────────────────────────────────────────┘
```

---

## 2. Bridge API (`StigmergicBusBridge` & `BridgeLaunchResult`)

`scripts/org_bus.py` imports the bridge contract from `fractalpus.stigmergic_bus_bridge`:

```python
from fractalpus.stigmergic_bus_bridge import (
    BridgeLaunchResult,
    StigmergicBusBridge,
)
from fractalpus.stigmergic_bus_bridge import LeakageError as _BridgeLeakageError
```

### `StigmergicBusBridge`
Instantiated via `_make_stigmergic_bridge(ops_dir, *, repo_id="fractalpus")` in `scripts/org_bus.py`:
- `ops_dir`: Path to `.ops` runtime directory.
- `repo_id`: Repository identifier (default `"fractalpus"`).
- `enabled`: Boolean toggle (`True` when bridge is active).
- `use_jev`: Whether Jev System-1 fast-path is enabled (`False` by default in `org_bus.py`).
- `telemetry_path`: Optional path for JSONL telemetry output.

### `BridgeLaunchResult`
Structured result returned by `StigmergicBusBridge` launch-gating calls, capturing:
- Selected topology arm (`single_agent`, `flat_peer_guild`, `2tier_lean`, `heterogeneous_4tier`)
- Budget reservation handle (`ReservationHandle`)
- Whether zero-token FSM replay was triggered
- Leakage / budget gate status

---

## 3. Four-Site `scripts/org_bus.py` Integration

`scripts/org_bus.py` integrates `StigmergicBusBridge` across four lifecycle sites:

1. **Module-Level Import & Guarded Factory (`_make_stigmergic_bridge`):**
   - Imports `StigmergicBusBridge`, `BridgeLaunchResult`, and `LeakageError` inside `try/except Exception` blocks, falling back to `None` if `fractalpus.stigmergic_bus_bridge` is not yet installed.
   - `_is_budget_or_leakage_error(exc)` classifies `InsufficientBudgetError` and `LeakageError` for fail-closed handling.
2. **Pre-Launch Topology & Budget Gate:**
   - Resolves `BudgetLedger` via `get_budget_ledger` / `budget_reserve_launch` and consults `StigmergicBusBridge` before spawning an Antigravity conversation.
3. **Zero-Token $F$-Gate / Blackboard Dispatch:**
   - Routes deterministic low-freedom workflows to `execute_fsm` and `PheromoneBlackboard` (`blackboard_post`) without consuming LLM tokens.
4. **Post-Completion Settlement & Bandit Update:**
   - Commits actual USD spend (`CommitReceipt`) or rolls back on failure, and feeds observed reward back into `LinUCBBandit.update(arm_id, x, reward)`.

---

## 4. $F$-Gate Zero-Token FSM

From `fractalpus/stigmergy_compiler.py` and `benchmarks/stigmergy_compiler_w21d.py`:
- **`compute_behavior_freedom(...)`:** Measures branching/entropy of a workflow trace.
- **`compile_fsm_smartscript(...)`:** Compiles low-freedom workflows into deterministic FSMs; raises `CompilationGateError` if freedom exceeds the $F$-gate threshold.
- **`execute_fsm(...)`:** Replays compiled FSMs at **zero LLM token cost**.
- **`PheromoneBlackboard`:** Coordinates stigmergic deposits and claims across workers without conversational overhead.

---

## 5. `LinUCBBandit` & `BudgetLedger` Hardening

### `LinUCBBandit` (`fractalpus/topology_router.py`)
- Pure Python stdlib implementation (`python -I` compatible), using Gauss-Jordan elimination (`_solve_linear_system`, `_invert_matrix`).
- Persists state to `.ops/topology_bandit_state.json` (`DEFAULT_STATE_REL_PATH`) via `save()` and `load()`.
- Produces `TopologyDecision` with `topology`, `arm_id`, `confidence`, `ucb_scores`, `dag_shape`, `density_penalty`, `jev_used`, `fallback_reason`, and `features`.

### `BudgetLedger` (`fractalpus/budget/ledger.py`)
- SQLite-backed transactional ledger with busy-retry backoff (`_BUSY_ERROR_CODES`).
- Enforces per-scope caps (`scope_caps`) and rolling time windows (`window_spend`).
- Raises `InsufficientBudgetError`, `ReservationNotFoundError`, or `ReservationStateError` on invariant violations.

---

## 6. Usage & CLI Guide

When `fractalpus/stigmergic_bus_bridge.py` is present, `scripts/org_bus.py` automatically enables the bridge during `launch` and `watch` commands:

```bash
# Check topology router state
python -m fractalpus.topology_router --help

# Launch via org_bus.py (bridge activates automatically if available)
python scripts/org_bus.py launch --project-id <PROJECT_ID> ...
```

If `fractalpus.stigmergic_bus_bridge` is absent, `org_bus.py` degrades gracefully (`StigmergicBusBridge = None`) and logs no bridge telemetry.
