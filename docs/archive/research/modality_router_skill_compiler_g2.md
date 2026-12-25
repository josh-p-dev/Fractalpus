# Modality Router & System-2 → System-1 Skill Compiler (Epic G-2)

Technical reference for the two pure Python 3.10+ stdlib modules implementing Epic G-2 (`#351`, parent `#346`):

- [`fractalpus/modality_router.py`](../../../fractalpus/modality_router.py) — deterministic-first, cost- and latency-aware modality router with structured escalation receipts.
- `fractalpus/skill_compiler.py` (historical/removed module reference) — System-2 → System-1 WAL/workflow skill compiler and guarded executor with automatic System-2 fallback.

Both modules have **zero third-party runtime dependencies** (Python 3.10+ standard library only).

---

## 1. Overview & Architecture

Fractalpus routes actions through the cheapest, fastest deterministic tier first, escalating only when a tier declines, errors, is disabled/unregistered, or violates a latency/cost budget. Verified System-2 trajectories written to WAL JSONL can be compiled into deterministic, SHA-256-sealed System-1 skill manifests and replayed through a guarded executor that falls back to System-2 on any violation.

```mermaid
flowchart LR
    Req["ModalityRouteRequest"] --> T1["cli_api (~1ms)"]
    T1 -->|"decline / error / budget"| T2["browser_dom_uia (~20ms)"]
    T2 -->|"decline / error / budget"| T3["cul_dirty_tile_vision (~100ms)"]
    T3 -->|"decline / error / budget"| T4["system2_llm (fallback)"]
    T1 -->|"success (hit)"| Rcpt["ModalityRouteReceipt JSONL"]
    T2 -->|"success (hit)"| Rcpt
    T3 -->|"success (hit)"| Rcpt
    T4 -->|"success (fallback_hit) / miss"| Rcpt

    subgraph Compiler ["System-2 to System-1 Skill Compiler"]
        WAL["WAL JSONL Trajectories"] --> SC["SkillCompiler (min_verified_runs >= 2)"]
        SC --> Man["CompiledSkillManifest (SHA-256 sealed)"]
        Man --> Ex["SkillExecutor (6-step guard pipeline)"]
        Ex -->|"pass"| S1Out["SkillExecutionReceipt (hit)"]
        Ex -->|"any failure / rollback"| FB["system2_fallback"]
        FB --> FBRcpt["SkillExecutionReceipt (fallback_hit / miss)"]
    end
```

---

## 2. Modality Router Contract (`fractalpus/modality_router.py`)

### 2.1 Enums & Execution Order

- **`ModalityTier(str, Enum)`**:
  - `CLI_API = "cli_api"`
  - `BROWSER_DOM_UIA = "browser_dom_uia"`
  - `CUL_DIRTY_TILE_VISION = "cul_dirty_tile_vision"`
  - `SYSTEM2_LLM = "system2_llm"`
- **`DEFAULT_MODALITY_ORDER`**:
  ```python
  (
      ModalityTier.CLI_API,
      ModalityTier.BROWSER_DOM_UIA,
      ModalityTier.CUL_DIRTY_TILE_VISION,
      ModalityTier.SYSTEM2_LLM,
  )
  ```
- **`ModalityOutcome(str, Enum)`**:
  - `SUCCESS = "success"`
  - `DECLINED = "declined"`
  - `ERROR = "error"`
  - `BUDGET_EXCEEDED = "budget_exceeded"`
  - `DISABLED = "disabled"`
  - `UNREGISTERED = "unregistered"`

### 2.2 `DEFAULT_MODALITY_BUDGETS`

Each `ModalityBudget(max_latency_ms, max_cost_units, enabled=True)` validates that `max_latency_ms` and `max_cost_units` are finite, non-negative, non-`bool` numbers and `enabled` is a `bool`.

| Tier | `max_latency_ms` | `max_cost_units` | `enabled` | Target Latency Note |
| :--- | ---: | ---: | :---: | :--- |
| `cli_api` | `5.0` | `1.0` | `True` | Deterministic CLI/API fast path (~1 ms) |
| `browser_dom_uia` | `50.0` | `10.0` | `True` | Structured DOM / UI Automation (~20 ms) |
| `cul_dirty_tile_vision` | `250.0` | `50.0` | `True` | Dirty-tile vision grounding (~100 ms) |
| `system2_llm` | `15000.0` | `500.0` | `True` | System-2 LLM reasoning fallback |

### 2.3 Budget Enforcement Rules

- **Effective latency**: `effective_latency_ms = max(measured_ms, reported_latency_ms)`, where `measured_ms` comes from the router's injected `clock` (default `time.perf_counter`). Receipt `latency_ms` is `max(measured_total_ms, sum(step["latency_ms"]))`.
- **Per-tier latency**: if `effective_latency_ms > budget.max_latency_ms`, records `BUDGET_EXCEEDED` and escalates.
- **Per-tier cost**: if `tier_cost > budget.max_cost_units`, records `BUDGET_EXCEEDED` and escalates.
- **Request-level `max_total_cost_units`**:
  - **Pre-invocation check**: if `max_total_cost is not None and cumulative_cost >= max_total_cost`, skips invoking the adapter, records `BUDGET_EXCEEDED`, and continues.
  - **Post-invocation check**: valid non-negative finite `cost_units` (and `latency_ms`) are validated and accumulated (`cumulative_cost += tier_cost`) *before* `tier`, `outcome`, and `payload` checks, so malformed paid results count toward `max_total_cost_units`. If `max_total_cost is not None and cumulative_cost > max_total_cost`, records `BUDGET_EXCEEDED` and escalates.
- **`allow_system2_fallback`**: strictly validated as `bool` (non-`bool` raises `ValueError`) and snapshotted before the tier loop so earlier adapters cannot mutate authorization mid-route. When `False`, `ModalityTier.SYSTEM2_LLM` is not invoked and is recorded as `DISABLED` (`reason="system2_fallback_disallowed_by_request"`).

### 2.4 No-Silent-Failure Invariants

`ModalityRouter.route()` never drops an error or silently skips a tier:

- **Disabled / unregistered tiers**: recorded with `ModalityOutcome.DISABLED` or `ModalityOutcome.UNREGISTERED` and a non-empty `reason`.
- **Adapter exceptions**: caught and recorded as `ModalityOutcome.ERROR` with `error_type=type(exc).__name__`, `error_message=str(exc)`, and measured latency.
- **Malformed returns**: `None` or non-`ModalityAttemptResult` → `ERROR` (`error_type="MalformedAdapterResult"`).
- **Tier mismatch**: requires `isinstance(result.tier, ModalityTier) and result.tier is tier` (raw strings rejected) → `ERROR` (`error_type="TierMismatchError"`).
- **Invalid outcome**: non-`ModalityOutcome` → `ERROR` (`error_type="MalformedAdapterResult"`).
- **Invalid metrics**: non-finite, negative, `bool`, or overflowing (e.g., `10**400` catching `OverflowError` → `ValueError`) `latency_ms` / `cost_units` → `ERROR` (`error_type="MalformedAdapterResult"`).
- **Invalid payload**: `result.payload` not `None` and not `dict` → `ERROR` (`error_type="MalformedAdapterResult"`).
- **JSONL receipt persistence**: when `receipt_log_path` is provided, parent directories are created automatically (`mkdir(parents=True, exist_ok=True)`) and one JSONL line (`sort_keys=True`) is appended per `route()` call.

### 2.5 `route_or_raise` & `ModalityRoutingError`

`route_or_raise(request)` calls `route(request)` and returns the `ModalityRouteReceipt` if `receipt.success` is `True`. Otherwise it raises `ModalityRoutingError(RuntimeError)` with a summary formatted as `"{tier}:{outcome}:{reason}"` joined by `"; "` (or `"no tier succeeded"` if `errors` is empty).

### 2.6 Receipt & Escalation Step JSONL Schemas

#### `ModalityRouteReceipt`

| Field | Type | Description |
| :--- | :--- | :--- |
| `receipt_id` | `str` | Random `uuid4().hex` identifier |
| `timestamp_utc` | `str` | ISO-8601 UTC timestamp |
| `task_id` | `str` | From `ModalityRouteRequest.task_id` |
| `action` | `str` | From `ModalityRouteRequest.action` |
| `modality_selected` | `str \| None` | Winning tier value, or `None` if all failed |
| `escalation_chain` | `list[dict]` | Ordered `ModalityEscalationStep` dicts for every tier visited |
| `escalation_reason` | `str` | `"; "`-joined `tier:outcome:reason` from `errors`, or `""` |
| `latency_ms` | `float` | `max(measured_total_ms, sum(step["latency_ms"]))` |
| `cost_units` | `float` | Cumulative cost across attempted tiers |
| `hit_or_miss` | `str` | `"hit"` (deterministic tier), `"fallback_hit"` (`system2_llm`), or `"miss"` |
| `fallback_to_system2` | `bool` | `True` if `system2_llm` won or was attempted during a failed route |
| `success` | `bool` | Whether a tier returned `SUCCESS` within budgets |
| `payload` | `dict \| None` | Winning adapter payload, or `None` |
| `errors` | `list[dict]` | Subset of `ModalityEscalationStep` dicts for non-success decisions |

#### `ModalityEscalationStep`

| Field | Type | Description |
| :--- | :--- | :--- |
| `tier` | `str` | `ModalityTier.value` |
| `outcome` | `str` | `ModalityOutcome.value` |
| `reason` | `str` | Non-empty human-readable reason |
| `latency_ms` | `float` | Effective or measured latency for this step |
| `cost_units` | `float` | Cost units reported by this step |
| `error_type` | `str \| None` | Exception/error class name, if any |
| `error_message` | `str \| None` | Error detail string, if any |

### 2.7 Minimal Usage Example

```python
from pathlib import Path
from fractalpus.modality_router import (
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouteRequest,
    ModalityRouter,
    ModalityTier,
)

router = ModalityRouter(
    adapters={
        ModalityTier.CLI_API: lambda req: ModalityAttemptResult(
            tier=ModalityTier.CLI_API,
            outcome=ModalityOutcome.SUCCESS,
            payload={"ok": True, "action": req.action},
            cost_units=0.5,
        ),
    },
    receipt_log_path=Path("receipts/modality_routes.jsonl"),
)
receipt = router.route_or_raise(
    ModalityRouteRequest(task_id="t1", action="status", allow_system2_fallback=False)
)
assert receipt.modality_selected == "cli_api"
assert receipt.hit_or_miss == "hit"
```

---

## 3. Skill Compiler & Executor Contract (`fractalpus/skill_compiler.py`)

### 3.1 WAL Ingestion & Compiler Entry Points

- `SkillCompiler(min_verified_runs: int = 2)`: requires non-`bool` `int >= 2` (otherwise raises `ValueError`).
- `ingest_wal_jsonl(wal_path)`: reads non-empty lines as JSON objects and parses `WorkflowTrajectory.from_dict(...)`. Raises `ValueError` on malformed JSON or non-dict lines.
- `compile_workflow(workflow_name, trajectories, preconditions=None, postconditions=None, version="1.0.0")`: filters matching trajectories, applies verification/signature gates, infers input schema, parameterizes steps, and returns a SHA-256-sealed `CompiledSkillManifest`.
- `compile_from_wal(wal_path, version="1.0.0")`: ingests WAL JSONL, groups by `workflow_name` in sorted order, and compiles each group.

### 3.2 Deterministic Verification Gate & Step Signature Consistency

`VerificationReceipt.is_deterministically_verified()` uses strict `type(...)` checks (so `bool` is never confused with `int`):

```python
type(self.verified) is bool and self.verified is True
and type(self.abstained) is bool and self.abstained is False
and type(self.exit_code) is int and self.exit_code == 0
and type(self.assertions_total) is int and self.assertions_total > 0
and type(self.assertions_passed) is int and self.assertions_passed == self.assertions_total
```

If fewer than `min_verified_runs` trajectories pass, `compile_workflow()` raises `CompilationGateError`. Duplicate `trajectory_id`s across verified runs and empty 0-step workflows are also rejected with `CompilationGateError`. Across all verified trajectories, step counts, `(modality, action, expected_exit_code)` tuples (with `expected_exit_code` required to be a strict non-`bool` `int`), and each step's `params` key set must match exactly, or `CompilationGateError` is raised. `TrajectoryStep.from_dict` also enforces strict non-`bool` `int` for `expected_exit_code`.

### 3.3 Parameterization & Strict Type Inference

- **Full-value `{{key}}` parameterization**: when aligned step param values equal a common input key across all verified runs under `_strict_equal` (never equating `bool` and `int`/`float`), the value is replaced with `"{{key}}"`. At render time (`_render_value`), a full-placeholder string returns `copy.deepcopy(inputs[key])`, preserving the native type (`int`, `bool`, `list`, `dict`, etc.).
- **String interpolation**: when varying string values do not equal a full input key, `_parameterize_string` tries single-key consistent substitution first, then multi-key substitution (longest needle in run 0 first). Non-string, `bool`, `dict`, `list`, `None`, and empty string inputs are excluded from interpolation candidates.
- **Recursion**: full-value exact match against `common_keys` is checked **before** recursive `dict`/`list` descent, so verbatim `dict` and equal-length `list` matches emit `"{{key}}"`. Otherwise, nested `dict` (matching keys) and `list` (matching lengths) values are parameterized recursively; `_render_value()` renders nested structures recursively.
- **Strict render-back equivalence**: after parameterizing, `_parameterize_steps` verifies that every verified trajectory round-trips through `_render_value` with `_strict_equal` (no silent fallback to run zero, no silent numeric-string-to-`int` coercion, and invalid placeholders are rejected with `CompilationGateError`).
- **Schema inference (`_infer_input_schema`)**:
  - Checks `bool` before `int`.
  - Valid param types: `"str"`, `"int"`, `"float"`, `"bool"`, `"list"`, `"dict"`.
  - `{"int", "float"}` widens to `"float"`.
  - Any other mixed types or unsupported types (including `None`) raise `CompilationGateError`.
  - `required=True` iff the key appears in every verified trajectory's `inputs`.

### 3.4 `CompiledSkillManifest` Schema & Hashing

Fields: `skill_id`, `workflow_name`, `version`, `schema_version` (`"1.0"`), `input_schema`, `preconditions`, `steps`, `postconditions`, `source_trajectory_ids`, `verified_run_count`, `enabled` (`True`), `rollback_disabled` (`False`), `rollback_reason` (`""`), `compiled_at_utc`, `manifest_sha256`.

- `compute_sha256()` hashes canonical JSON (`sort_keys=True, separators=(",", ":")`) over **exactly** these fields:
  - `skill_id`, `workflow_name`, `version`, `schema_version`, `input_schema`, `preconditions`, `steps`, `postconditions`, `source_trajectory_ids`, `verified_run_count`.
  - Mutable lifecycle/metadata fields (`enabled`, `rollback_disabled`, `rollback_reason`, `compiled_at_utc`, `manifest_sha256`) are excluded so operator disable/enable does not invalidate the content hash.
- `save(path)` / `load(path)`: persists/loads pretty-printed sorted-key JSON (auto-creating parent dirs).
- `disable(reason="operator_rollback")` / `enable()` / `is_active()` (`bool(self.enabled and not self.rollback_disabled)`).

### 3.5 `SkillCondition` Operators & Dot-Path Roots

Dot-paths must be rooted at `inputs.<key>` or `outputs.<key>` (nested dicts and numeric non-negative `list` indices are supported). All 9 operators:

| Operator | Semantics |
| :--- | :--- |
| `exists` | Field path resolves to an existing entry (even if value is `None` or empty) |
| `non_empty` | Exists, not `None`, and non-zero length for `(str, bytes, list, dict, tuple, set)` |
| `equals` | Strict equality (`_strict_equal`; `bool` never equals `int`/`float`) |
| `in` | Membership in `list`/`tuple`/`set` (strict equality), substring in `str`, or key in `dict` using `_strict_equal` (rejects `True` matching `1` and avoids `TypeError` on unhashable `list`/`dict`) |
| `gt` / `gte` / `lt` / `lte` | Numeric comparison; rejects `bool` operands |
| `type_is` | Type check via `_matches_param_type` (or `"none"` for `value is None`) |

### 3.6 `SkillExecutor` 6-Step Pipeline & Fallback Reasons

`SkillExecutor.execute(manifest, inputs)` runs strictly in order:

1. **`rollback_disabled`** → if `manifest.rollback_disabled` is `True`, fallback with `fallback_reason="rollback_disabled"`.
2. **`skill_disabled`** → if `not manifest.enabled`, fallback with `fallback_reason="skill_disabled"`.
3. **Input schema validation** → checks dict type, required fields, optional defaults (non-`None` defaults fall through to type and `allowed_values` validation), strict `bool` vs `int` types, and `allowed_values` → fallback with `fallback_reason="schema_mismatch"`.
4. **Preconditions** → evaluates `manifest.preconditions` against `{"inputs": effective_inputs, "outputs": {}}` → fallback with `fallback_reason="precondition_failed"`.
5. **Manifest integrity, template render & `step_runner`** → verifies `manifest.manifest_sha256` against `manifest.compute_sha256()` before invoking `step_runner` (missing/mismatched hash fails closed via `runtime_error` with `stage: "manifest_integrity"`; `disable()`/`enable()` still work because `compute_sha256()` excludes enable/rollback fields). Renders `step.params`, calls `step_runner(step, resolved_params)`, requires `dict` return, requires strict non-`bool` `int` `expected_exit_code`, accumulates non-`bool` `int` `tokens_used` *before* the `exit_code` check (so failed steps preserve reported token counts), checks strict `int` `exit_code == step.expected_exit_code` when `"exit_code"` is present, and merges outputs → any error triggers fallback with `fallback_reason="runtime_error"` (`stage` in `{"manifest_integrity", "template_render", "step_runner", "step_result", "exit_code"}`).
6. **Postconditions** → evaluates `manifest.postconditions` against `{"inputs": effective_inputs, "outputs": outputs}` → fallback with `fallback_reason="postcondition_failed"`.

Fallback handling (`_fallback`):
- Always emits `execution_mode="system2_fallback"`, `fallback_to_system2=True`, structured `fallback_reason`, and `error_details`.
- If `system2_fallback` is `None`: `success=False`, `hit_or_miss="miss"`, `outputs=None`.
- If `system2_fallback` raises an exception or returns a non-`dict`: `success=False`, `hit_or_miss="miss"`, `outputs=None`, and `error_details["fallback_error"]` records `{"error_type", "error_message"}`.
- If `system2_fallback` returns a `dict`: non-`bool` `int` `tokens_used` (if present) is always added. If `"exit_code"` is present and is either non-`int` (including `bool`) or non-zero, marks `success=False`, `hit_or_miss="miss"`, and records `error_details["fallback_error"]`. Otherwise sets `success=True`, `hit_or_miss="fallback_hit"`, and `outputs=copy.deepcopy(fb_result)`.

### 3.7 `SkillExecutionReceipt` JSONL Schema

| Field | Type | Description |
| :--- | :--- | :--- |
| `receipt_id` | `str` | Random `uuid4().hex` identifier |
| `timestamp_utc` | `str` | ISO-8601 UTC timestamp (`%Y-%m-%dT%H:%M:%SZ`) |
| `skill_id` | `str` | Compiled skill identifier |
| `skill_version` | `str` | Manifest version |
| `workflow_name` | `str` | Workflow name |
| `execution_mode` | `str` | `"system1_compiled"` or `"system2_fallback"` |
| `hit_or_miss` | `str` | `"hit"`, `"fallback_hit"`, or `"miss"` |
| `fallback_to_system2` | `bool` | `False` on System-1 hit, `True` on fallback |
| `fallback_reason` | `str \| None` | One of the 6 reasons above, or `None` on hit |
| `error_details` | `dict \| None` | Structured failure payload (plus optional `fallback_error`) |
| `success` | `bool` | Overall outcome |
| `outputs` | `dict \| None` | Merged step outputs or fallback dict, or `None` on miss |
| `latency_ms` | `float` | Elapsed milliseconds from `clock` |
| `tokens_used` | `int` | Accumulated non-`bool` `int` tokens across executed steps/fallback |

### 3.8 Source-Level Caveats

- **Flat output merge overwrites matching keys** (`fractalpus/skill_compiler.py:1094`): `outputs.update(copy.deepcopy(result))` lets later steps overwrite matching keys (including `exit_code` or `tokens_used`) from earlier steps.
- **`"float"` schema accepts `int` values** (`fractalpus/skill_compiler.py:120-121, 826-827`): matching `int` + `float` widening during inference, non-`bool` `int` values satisfy a `"float"` parameter at runtime.
- **Malformed paid tier cost counts toward `max_total_cost_units`** (`fractalpus/modality_router.py`): valid non-negative finite `cost_units` (and `latency_ms`) are validated and accumulated before `tier`, `outcome`, `payload`, budget, and outcome checks, so paid failed/malformed/over-budget attempts reduce remaining request budget for subsequent tiers.

---

## 4. Paired Replay Benchmark

Run the deterministic unit paired replay benchmark with:

```bash
python -B -m pytest tests/test_modality_router_g2.py -q -s
```

> **Note:** This is a **deterministic unit paired replay benchmark** using stubbed adapters and injected clocks/cost accounting. It is **not** a live LLM benchmark or a production wall-clock SLA.

```json
{"baseline_s2_total_latency_ms": 28000.0, "baseline_s2_total_tokens": 20000, "benchmark_type": "deterministic_unit_paired_replay", "compiled_s1_total_latency_ms": 30.0, "compiled_s1_total_tokens": 0, "latency_speedup_x": 933.33, "live_llm_calls": false, "n_tasks": 20, "s1_hit_rate": 1.0}
```

| Metric | Value |
| :--- | :--- |
| `benchmark_type` | `deterministic_unit_paired_replay` |
| `live_llm_calls` | `false` |
| `n_tasks` | `20` |
| `baseline_s2_total_latency_ms` | `28000.0` |
| `compiled_s1_total_latency_ms` | `30.0` |
| `latency_speedup_x` | `933.33` |
| `baseline_s2_total_tokens` | `20000` |
| `compiled_s1_total_tokens` | `0` |
| `s1_hit_rate` | `1.0` |
