# Cognitive Profiler, Salsa Early-Cutoff & Trace-JIT Guarded Traces (Epic M-1 `#363`)

## 1. Overview

Epic M-1 (`#363`) introduces three coordinated primitives for eliminating redundant reasoning and safely accelerating repeated agent workflows:

1. **Cognitive Profiler (`CognitiveTraceLedger`)** — Records execution traces to `.ops/cognitive_traces.jsonl`, classifies bindings (`BindingClassification`), and isolates observer failures so profiling never breaks production execution.
2. **Salsa Early-Cutoff Memoization (`ReadSetMemoGraph`)** — Tracks fine-grained read sets and revision numbers per query node. When an upstream input changes but a node's recomputed output is equal to its previous value, the node *backdates* its output revision so downstream dependents skip recomputation.
3. **Trace-JIT Guarded Traces (`GuardedTrace`)** — Compiles hot, stable execution paths behind `IRT_GUARD` assertions and `SNAP` side-exit snapshots. If any guard fails at runtime, execution safely bails out to the fallback interpreter/path using the captured snapshot state.

All monetary accounting for promoted traces and budgets is enforced by `SpendBudgetGate` using exact-integer microdollar arithmetic.

---

## 2. `.ops/cognitive_traces.jsonl` Schema Reference

Each line in `.ops/cognitive_traces.jsonl` is a standalone JSON object representing one `CognitiveTraceRecord`.

### `BindingClassification`

Classifies how a parameter or context binding behaves across repeated invocations of a trace:

| Value | Meaning |
| --- | --- |
| `STATIC` | Constant across all observed runs; eligible for specialization. |
| `RESIDUAL` | Varies across runs within the residual slot budget; passed as a runtime parameter. |
| `DYNAMIC` | High-variance or non-specializable input; guarded or excluded from trace promotion. |

### `CognitiveTraceRecord`

| Field | Type | Description |
| --- | --- | --- |
| `trace_id` | `str` | Stable identifier for the traced workflow or call site. |
| `bindings` | `dict[str, BindingClassification]` | Classification of each observed binding. |
| `passed` | `bool` | Whether the invocation succeeded without error or guard bailout. |
| `branch_variant` | `str` | Canonical key identifying the control-flow branch taken. |
| `cost_microdollars` | `int` | Exact integer cost in microdollars (`1 USD = 1_000_000` microdollars). |
| `timestamp` | `str` | ISO-8601 UTC timestamp of the observation. |

### `CognitiveTraceLedger` & Observer-Failure Isolation

`CognitiveTraceLedger` appends `CognitiveTraceRecord` entries to `.ops/cognitive_traces.jsonl` in append-only JSONL format.

- **Observer-failure isolation:** Write errors, serialization issues, or I/O failures inside the ledger are caught and isolated so that observability never raises into or alters the behavior of the host execution path.
- Records are appended one line at a time so partial or interrupted sessions remain parseable line-by-line.

---

## 3. `SpendBudgetGate` (Exact-Integer Microdollar Accounting)

`SpendBudgetGate` tracks and enforces spend limits exclusively in exact-integer microdollars (`int`), avoiding binary floating-point rounding drift.

- **Accepted inputs:**
  - `int` (exact microdollars; `bool` is explicitly **rejected** even though it is a Python `int` subclass).
  - `Decimal` (converted to integer microdollars using `ROUND_CEILING` so fractional microdollars are always rounded **up**, conservatively charging against the budget).
- **Rejected inputs:**
  - `float` — rejected (`TypeError` / `ValueError`) to prevent IEEE-754 representation drift.
  - `bool` — rejected (`TypeError` / `ValueError`).
- Every budget check compares cumulative exact microdollars against the configured integer ceiling before admitting work.

---

## 4. Promotion and Demotion Math

Traces are promoted from interpreted/profiled execution to compiled `GuardedTrace` execution only when they meet stability and complexity thresholds, and demoted if side-exit bailouts exceed the rolling error budget.

### Promotion Thresholds

| Constant | Value | Rule |
| --- | --- | --- |
| `PROMOTION_MIN_COUNT` | `5` | Minimum number of observed executions before promotion is considered. |
| `PROMOTION_MIN_PASS_RATE` | `0.95` | Minimum fraction of passing executions (`passed / total >= 0.95`). |
| `PROMOTION_MAX_RESIDUAL_SLOTS` | `1` | Maximum allowed `RESIDUAL` binding slots in the specialized trace. |
| `PROMOTION_MAX_BRANCH_VARIANTS` | `4` | Maximum distinct branch variants permitted for a promotable trace. |

A candidate trace is eligible for promotion only when **all four** conditions hold simultaneously.

### Demotion Thresholds

| Constant | Value | Rule |
| --- | --- | --- |
| `DEMOTION_WINDOW_SIZE` | `20` | Rolling window of the most recent guarded executions. |
| `DEMOTION_MAX_BAILOUT_RATE` | `0.15` | Maximum tolerated side-exit bailout rate (`bailouts / window > 0.15` triggers demotion). |

When demoted, the trace falls back to unspecialized execution and must re-satisfy the promotion criteria to be re-promoted.

---

## 5. Salsa Early-Cutoff / Backdating (`ReadSetMemoGraph`)

```mermaid
flowchart TD
    A["Request query(node, current_rev)"] --> B{"Memo entry exists?"}
    B -- No --> F["Recompute node & record read set"]
    B -- Yes --> C{"Any dependency changed_at > last_verified_rev?"}
    C -- No --> D["Verify hit: return cached value"]
    C -- Yes --> E["Recompute node"]
    E --> G{"new_value == cached_value?"}
    G -- Yes --> H["Backdate: keep output changed_at, bump last_verified_rev"]
    H --> I["Early cutoff: downstream dependents skip recomputation"]
    G -- No --> J["Update cached_value & set changed_at = current_rev"]
    J --> K["Invalidate downstream dependents"]
    F --> J
```

---

## 6. `IRT_GUARD` + `SNAP` Side-Exit Bailout (`GuardedTrace`)

```mermaid
flowchart TD
    A["Enter GuardedTrace"] --> B["Execute next IR step"]
    B --> C{"Is step IRT_GUARD?"}
    C -- No --> D["Update trace state"]
    D --> E{"More steps?"}
    E -- Yes --> B
    E -- No --> F["Commit trace output & record pass"]
    C -- Yes --> G{"Guard predicate holds?"}
    G -- Yes --> E
    G -- No --> H["Load latest SNAP snapshot"]
    H --> I["Side-exit bailout to fallback path"]
    I --> J["Record bailout in rolling window (size 20)"]
    J --> K{"bailout_rate > 0.15?"}
    K -- Yes --> L["Demote GuardedTrace"]
    K -- No --> M["Keep trace active"]
```

---

## 7. Running the Ablation Benchmark & Tests

### Pytest Suite

```bash
pytest -q tests/test_cognitive_profiler_m1.py
```

### Stack-Descent Ablation Benchmark

Run `run_stack_descent_ablation()` via Python to compare baseline execution against Salsa early-cutoff and guarded-trace execution:

```bash
python -c "from fractalpus.trace_jit import run_stack_descent_ablation; print(run_stack_descent_ablation())"
```
