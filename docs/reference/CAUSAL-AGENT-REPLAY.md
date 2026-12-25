# Causal Agent Replay (`fractalpus.causal_replay`)

## 1. Architecture Overview

`fractalpus.causal_replay` provides a pure-Python (3.10+ stdlib, `python -I` isolated-mode compatible) causal inference, counterfactual replay, off-policy evaluation (OPE), and pre-commitment audit framework for agentic execution traces.

It is organized into four cohesive layers:

1. **Sanitization (`sanitize_text`)**: Strips machine-local Windows/POSIX paths, home directories, API tokens, and private repository names before trace persistence or reporting. Reuses `TelemetryMiner.sanitize_text` from `fractalpus.rsi.telemetry_miner` when available, with a stdlib regex fallback for isolated environments.
2. **Structural Causal Model & Blame (`CausalNode`, `ExecutionDAG`, `CausalSCM`, `BlameScore`)**: Models agent execution as a directed acyclic graph (DAG) of causal mechanisms, supports Pearl-style `do(...)` interventions, counterfactual replay, and Shapley / interventional-responsibility blame attribution.
3. **Doubly Robust Off-Policy Evaluation (`LoggedTrace`, `OPEResult`, `DoublyRobustOPE`)**: Evaluates candidate policies from logged observational traces using Inverse Propensity Scoring (IPS), Self-Normalized IPS (SNIPS), Direct Method (DM), and Doubly Robust (DR) estimators with Kish Effective Sample Size (ESS) and bootstrap/normal confidence intervals.
4. **Pre-Commitment Vouch Contracts (`VouchContract`, `VouchAuditReceipt`)**: Commits falsifiable policy-delta predictions with a deterministic SHA-256 hash over the canonical payload, and audits observed outcomes with fail-closed tamper detection and Brier/calibration scoring.

---

## 2. API Reference

### Sanitization

#### `sanitize_text(text: str) -> str`
Strips local paths, home directories, tokens, and private repository names from `text`. Uses `TelemetryMiner.sanitize_text` when `fractalpus.rsi.telemetry_miner` is importable, falling back to a stdlib regex sanitizer when running in isolated environments.

---

### Structural Causal Model (SCM)

#### `CausalNode`
```python
CausalNode(
    node_id: str,
    parents: tuple[str, ...] = (),
    mechanism: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    value: Any = None,
    metadata: dict[str, Any] | None = None,
)
```
Represents a single variable in an execution DAG. `mechanism(parent_values, noise)` computes the node's value from its parents and optional exogenous noise.

#### `ExecutionDAG`
```python
ExecutionDAG(
    nodes: dict[str, CausalNode],
    trace_id: str = "",
    metadata: dict[str, Any] | None = None,
)
```
- `topological_order() -> list[str]`: Returns nodes in topological order. Rejects cyclic graphs by raising `ValueError`.
- `to_dict() -> dict[str, Any]`: Serializes the DAG structure and values.
- `from_dict(data: dict[str, Any]) -> ExecutionDAG`: Reconstructs an `ExecutionDAG` from a dictionary.

#### `BlameScore`
```python
BlameScore(
    node_id: str,
    responsibility: float,
    shapley_value: float,
    interventional_delta: float,
    is_root_cause: bool,
)
```
Quantifies a node's causal contribution to an observed outcome or failure.

#### `CausalSCM`
- `intervene(dag: ExecutionDAG, do: dict[str, Any], noise: dict[str, Any] | None = None) -> ExecutionDAG`: Applies a `do(...)` intervention by fixing the specified nodes to their intervened values (severing incoming edges) and propagating downstream mechanisms in topological order.
- `counterfactual_replay(dag: ExecutionDAG, do: dict[str, Any], outcome_node: str, baseline_outcome: float | None = None) -> dict[str, Any]`: Replays the DAG under `do(...)` and compares the resulting `outcome_node` value against the factual or `baseline_outcome`.
- `attribute_causal_blame(dag: ExecutionDAG, outcome_node: str, candidate_nodes: Sequence[str] | None = None, baseline_values: dict[str, Any] | None = None, failure_predicate: Callable[[Any], bool] | None = None) -> list[BlameScore]`: Attributes causal blame across candidate nodes using Shapley values and interventional responsibility.

---

### Doubly Robust Off-Policy Evaluation (DR-OPE)

#### `LoggedTrace`
```python
LoggedTrace(
    trace_id: str,
    context: dict[str, Any],
    action: str,
    propensity: float,
    reward: float,
    outcome_pred: float | None = None,
    metadata: dict[str, Any] | None = None,
)
```
Represents a single logged observational interaction.

#### `OPEResult`
```python
OPEResult(
    ips: float,
    snips: float,
    dm: float,
    dr: float,
    ess: float,
    ci_low: float,
    ci_high: float,
    standard_error: float,
    verdict: str,
    n_traces: int,
    clipping_rate: float,
    reason: str,
)
```
Summary of off-policy evaluation, including point estimates (`ips`, `snips`, `dm`, `dr`), Kish `ess`, confidence interval (`ci_low`, `ci_high`), `clipping_rate`, and `verdict` (`"CONFIRMED"`, `"REJECTED"`, or `"INCONCLUSIVE"`).

#### `DoublyRobustOPE`
```python
evaluate_counterfactual_policy(
    logged_traces: Sequence[LoggedTrace | dict[str, Any]],
    target_policy: Callable[[dict[str, Any]], str] | Mapping[str, str],
    propensity_fn: Callable[[dict[str, Any], str], float] | None = None,
    outcome_model: Callable[[dict[str, Any], str], float] | None = None,
    *,
    min_ess: float = 30.0,
    clip_min: float = 0.05,
    clip_max: float = 20.0,
    alpha: float = 0.05,
    baseline_value: float = 0.0,
    n_bootstrap: int = 200,
    seed: int = 42,
) -> OPEResult
```
Computes IPS, SNIPS, DM, and DR estimates, Kish ESS, and confidence intervals for `target_policy` relative to `baseline_value`.

---

### Vouch Contracts & Auditing

#### `VouchAuditReceipt`
Audit output returned by `VouchContract.audit_contract`, recording hash verification status, calibration/Brier score, and observed vs. predicted deltas.

#### `VouchContract`
- `VouchContract.commit_prediction(policy_name: str, intervention: dict[str, Any], predicted_delta_tokens: float, predicted_delta_latency_s: float, predicted_delta_pass_rate: float, *, contract_id: str | None = None) -> VouchContract`: Creates a pre-commitment contract with a deterministic SHA-256 hash over the canonical payload.
- `VouchContract.audit_contract(contract: VouchContract, observed_outcome: Mapping[str, float]) -> VouchAuditReceipt`: Verifies the contract's SHA-256 hash before scoring `observed_outcome` against the committed predictions.

---

## 3. Mathematical & Safety Invariants

1. **Acyclicity Enforcement**: `ExecutionDAG.topological_order()` rejects any graph containing a cycle by raising `ValueError`.
2. **Fail-Closed OPE (`INCONCLUSIVE`)**: `DoublyRobustOPE.evaluate_counterfactual_policy` must return `verdict="INCONCLUSIVE"` whenever:
   - `n_traces == 0`
   - Kish Effective Sample Size `ess < min_ess` (default `30.0`)
   - Extreme propensity clipping occurs (e.g., `clipping_rate > 0.25` or importance weights collapse)
3. **Fail-Closed SHA-256 Tamper Check**: `VouchContract.audit_contract` recomputes the canonical SHA-256 digest of the contract payload and compares it against the stored hash first. Any mismatch fails closed, preventing tampered predictions from being scored or accepted.
4. **Zero-Leakage Sanitization**: All text passed through `sanitize_text` has local filesystem paths, home directories, tokens, and private repository identifiers redacted.

---

## 4. `--self-test` Usage

`fractalpus.causal_replay` includes a built-in self-test entrypoint compatible with Python's isolated mode (`-I`):

```bash
python -I -m fractalpus.causal_replay --self-test
```

Exits with status `0` when all internal invariants (DAG acyclicity, `do`-interventions, DR-OPE fail-closed checks, `VouchContract` SHA-256 verification, and `sanitize_text`) pass.
