# Cognitive Profiler, Salsa Early-Cutoff & Trace-JIT (`IRT_GUARD`/`SNAP`)

Epic M-1 (`#363`) introduces a pure-stdlib observability, incremental memoization, and guarded execution layer for compiling recurring LLM traces into deterministic fast paths without sacrificing out-of-distribution (OOD) safety.

- **Module:** `fractalpus.cognitive_profiler` — canonical trace schema, append-only JSONL ledger with isolated observer boundaries, exact-integer spend gating, and promotion/demotion summarization.
- **Module:** `fractalpus.trace_jit` — Tier 1 `ReadSetMemoGraph` (Salsa early-cutoff & backdating), Tier 2 `GuardedTrace` (LuaJIT-style `IRT_GUARD` + `SNAP` side-exit bailout), and the deterministic `run_stack_descent_ablation()` falsification benchmark.

---

## 1. `.ops/cognitive_traces.jsonl` Schema Reference

`CognitiveTraceLedger` defaults to `DEFAULT_LEDGER_RELPATH = Path(".ops") / "cognitive_traces.jsonl"` (resolved relative to `root` when provided, or an explicit `path`). Each line is canonical JSON (`sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=True`) flushed with `os.fsync`.

### `BindingClassification` (dataclass)

| Field | Type | Description |
| :--- | :--- | :--- |
| `constants` | `list[str]` | Parameters invariant across observed executions. |
| `inputs` | `list[str]` | Runtime input keys read by the trace. |
| `transforms` | `list[str]` | Deterministic transformation steps executed. |
| `residual_llm_slots` | `int` | Non-negative, non-bool count of remaining LLM decision slots. |

### `CognitiveTraceRecord` (frozen dataclass — 14 fields)

| Field | Type | Notes |
| :--- | :--- | :--- |
| `trace_signature_hash` | `str` | Canonical SHA-256 hex digest identifying the trace shape. |
| `tier` | `str` | One of `"T1"`, `"T2"`, `"T3"`, `"T4"`. |
| `perception_input_hash` | `str` | Canonical digest of the perception input payload. |
| `perception_diff_bytes` | `int` | Non-negative byte size of the perception diff. |
| `read_set_keys` | `tuple[str, ...]` | Input keys read (accepts `list[str]` or `tuple[str, ...]` on init; serialized as `list[str]`). |
| `binding_classification` | `BindingClassification` | Static/input/transform/residual-slot breakdown. |
| `guard_result` | `str` | One of `"pass"`, `"bailout"`, `"not_applicable"`. |
| `bailout_reason` | `str \| None` | Optional reason/guard name on bailout (default `None`). |
| `tokens_in` | `int` | Non-negative prompt/input tokens consumed (default `0`). |
| `tokens_out` | `int` | Non-negative completion/output tokens consumed (default `0`). |
| `wall_clock_ms` | `float` | Finite, non-negative execution time in milliseconds (default `0.0`). |
| `outcome_verified` | `bool` | Whether the execution outcome was verified (default `False`). |
| `timestamp_utc` | `str` | ISO-8601 UTC timestamp ending with `"Z"`. |
| `schema_version` | `str` | Schema version (default `"1.0"`). |

### Observer Failure Isolation & Resilient Reads

- `append(record)` creates parent directories, writes one canonical JSONL line, flushes, and calls `os.fsync`.
- `record_safely(record) -> ObserverOutcome(recorded: bool, error: str | None)` catches all `Exception`s so telemetry failures never crash or discard an already-paid judgment.
- `CognitiveTraceLedger.observe_safely(callback, record) -> ObserverOutcome` provides the same isolated boundary for arbitrary callbacks.
- `read_records_with_diagnostics() -> ReadResult(records, skipped_lines, errors)` skips blank lines, malformed/truncated/non-object JSON lines, and schema validation errors while counting `skipped_lines` and recording concise diagnostics.

---

## 2. `SpendBudgetGate` Exact-Integer Accounting

`SpendBudgetGate` tracks spend in exact integer microdollars (`1 USD = 1_000_000 microdollars`) and integer tokens:

- **No floats or booleans:** `bool` and `float` inputs raise `TypeError` to eliminate floating-point rounding drift.
- **No negative or non-finite values:** Negative values and non-finite `Decimal` values raise `ValueError`.
- **Ceiling rounding for `Decimal`:** `Decimal` inputs are converted via `ROUND_CEILING` (e.g., `Decimal("100.0001")` -> `101`, `Decimal("100.0")` -> `100`).
- `check_preflight(estimated_microdollars, estimated_tokens) -> SpendDecision` checks both per-call caps and remaining budget before execution.
- `commit_spend(actual_microdollars, actual_tokens)` records actual consumed spend.

---

## 3. Promotion & Demotion Math

`summarize_traces(records)` and `CognitiveProfiler` aggregate records per `trace_signature_hash` using these constants:

| Constant | Value | Role |
| :--- | :--- | :--- |
| `PROMOTION_MIN_COUNT` | `5` | Minimum total observations for T2 promotion. |
| `PROMOTION_MIN_PASS_RATE` | `0.95` | Minimum `verified_count / total_count`. |
| `PROMOTION_MAX_RESIDUAL_SLOTS` | `1` | Maximum `max_residual_llm_slots` allowed for T2. |
| `PROMOTION_MAX_BRANCH_VARIANTS` | `4` | Maximum distinct branch variants allowed for T2. |
| `DEMOTION_WINDOW_SIZE` | `20` | Trailing window of `tier == "T2"` calls for bailout rate. |
| `DEMOTION_MAX_BAILOUT_RATE` | `0.15` | Bailout rate strictly above `0.15` triggers demotion to `"T3"`. |

Exact implemented rules:
- `verified_count = sum(1 for r in recs if r.outcome_verified and r.guard_result != "bailout")`
- `unique_branch_variants` counts distinct `read_set_keys` tuples across records for the signature (per `summarize_traces`).
- `rolling_20_bailout_rate` is computed over the last up to `20` `tier == "T2"` records for the signature.
- `recommended_tier`: `"T3"` if `tier2_demotion_triggered` (`tier2_call_count > 0 and rolling_20_bailout_rate > 0.15`), else `"T2"` if `tier2_promotion_eligible`, else `latest_tier`.

---

## 4. `ReadSetMemoGraph` — Salsa Early-Cutoff & Backdating

`ReadSetMemoGraph` implements canonical SHA-256 `read_digest` and `output_digest` tracking with transitive `dirty` propagation, cycle detection, `early_cutoffs`, and `backdated_count`.

```mermaid
flowchart TD
    A["set_input(key, value)"] --> B{"Canonical SHA-256 digest changed?"}
    B -->|No| C["Return False (0 invalidations)"]
    B -->|Yes| D["Mark only transitive dependents dirty = True"]
    D --> E["get(node_id)"]
    E --> F{"dirty == False?"}
    F -->|Yes| G["Return cached deep copy (cache_hits += 1)"]
    F -->|No| H["Evaluate dirty upstream nodes"]
    H --> I["Compute read_digest from upstream digests"]
    I --> J{"has_value and last_read_digest == read_digest?"}
    J -->|Yes| K["Skip compute_fn (early_cutoffs += 1)"]
    J -->|No| L["Run compute_fn(read_snapshot) (recompute_count += 1)"]
    L --> M{"has_value and output_digest == new_output_digest?"}
    M -->|Yes| N["Increment backdated_count; preserve output_digest"]
    M -->|No| O["Store new value and new_output_digest"]
```

---

## 5. `GuardedTrace` — `IRT_GUARD` & `SNAP` Side-Exit Bailout

Every `TraceStep` evaluates all `step.guards` (`IRTGuard` factories: `non_null_guard`, `schema_guard`, `range_guard`, `digest_guard`) **before** `step.action` runs. `schema_guard` explicitly rejects `bool` when `int` is expected.

```mermaid
flowchart TD
    A["GuardedTrace.execute(initial_state, fallback_t4)"] --> B["For each TraceStep in steps"]
    B --> C["Evaluate all step.guards"]
    C --> D{"All guards pass without exception?"}
    D -->|Yes| E["Execute step.action(state)"]
    E --> B
    D -->|No| F["Abort pre-side-effect (do NOT run step.action or downstream)"]
    F --> G["Capture SnapBailout(step_index, guard_name, expected, observed, snapshot_state)"]
    G --> H{"fallback_t4 provided?"}
    H -->|Yes| I["Call fallback_t4(copy.deepcopy(bailout))"]
    H -->|No| J["Return TraceExecutionResult(guard_result='bailout', bailout=...)"]
    I --> J
```

---

## 6. Running Tests & Ablation Benchmark

Use `python -m pytest` (plain `pytest` may resolve an editable install pointing at another worktree):

```bash
python -m pytest -q tests/test_cognitive_profiler_m1.py
```

Run the deterministic, zero-network falsification benchmark:

```bash
python -B -c "from fractalpus.trace_jit import run_stack_descent_ablation; import json; print(json.dumps(run_stack_descent_ablation().to_dict(), indent=2))"
```

`run_stack_descent_ablation()` compares Baseline A (all T4), C2 (guarded T2 + T1 Salsa with `IRT_GUARD`/`SNAP` bailout to T4 on OOD), and C3 (unguarded T2), asserting `c2_id_token_reduction_pct >= 50.0`, `c2_vs_c3_ood_accuracy_delta >= 0.15`, `c2_ood_bailout_rate > 0.0`, and `c2_id_bailout_rate < 0.10`.
