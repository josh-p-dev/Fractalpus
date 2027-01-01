"""Single-pass causal trace reduction, edge indexing, and deterministic replay diffing.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
Extracted from `fractalpus.causal_replay` with zero circular imports.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

try:
    from fractalpus.rsi.telemetry_miner import TelemetryMiner as _TelemetryMiner
except ImportError:
    _TelemetryMiner = None  # type: ignore[assignment]


_WIN_HOME_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s]+", re.IGNORECASE)
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+")
_WORKSPACE_RE = re.compile(r"[A-Za-z]:[\\/]Fractalpus[^\s\"']*", re.IGNORECASE)
_TOKEN_RE = re.compile(
    r"(?:gh[pous]_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|api_key|apikey|secret|password|passwd)\s*([=:])\s*([^\s,;\"']+)"
)
_PRIVATE_REPO_RE = re.compile(r"josh-p-dev/Fractalpus(?:-[A-Za-z0-9_.-]+)?", re.IGNORECASE)

_DEFAULT_PRIOR_WEIGHTS: dict[str, float] = {
    "specialization_overlay": 0.35,
    "decomposition_topology": 0.25,
    "tool_reflex": 0.20,
    "model_tier": 0.15,
    "guard_policy": 0.05,
}
_DEFAULT_CUSTOM_PRIOR_WEIGHT = 0.15


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_finite_float(value: Any, name: str) -> float:
    """Validate that value is a non-bool finite real number and return float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def sanitize_text(text: str) -> str:
    """Strip local paths, home directories, tokens, and private repo names."""
    if not isinstance(text, str):
        return ""
    cleaned = text
    if _TelemetryMiner is not None and hasattr(_TelemetryMiner, "sanitize_text"):
        try:
            cleaned = str(_TelemetryMiner.sanitize_text(text))
        except (TypeError, ValueError, RuntimeError):
            cleaned = text
    cleaned = _WIN_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _POSIX_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _WORKSPACE_RE.sub("<WORKSPACE>", cleaned)
    cleaned = _TOKEN_RE.sub("<REDACTED_TOKEN>", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2<REDACTED>", cleaned)
    cleaned = _PRIVATE_REPO_RE.sub("<PRIVATE_REPO>", cleaned)
    return cleaned


def _default_baseline(value: Any) -> Any:
    """Return a neutral counterfactual baseline for a given value."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return 0.0 if isinstance(value, float) else 0
    if isinstance(value, str):
        return "default"
    return None


def _is_numeric(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else default
    if isinstance(value, str):
        try:
            fval = float(value.strip())
            return fval if math.isfinite(fval) else default
        except ValueError:
            return default
    return default


def _values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if _is_numeric(a) and _is_numeric(b):
        return abs(float(a) - float(b)) <= 1e-12
    return bool(a == b)


def _normalize_complexity(value: Any) -> float:
    if value is None:
        return 0.5
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if _is_numeric(value):
        return float(value)
    if isinstance(value, str):
        key = value.strip().lower()
        mapping = {"low": 0.2, "medium": 0.5, "high": 0.8}
        if key in mapping:
            return mapping[key]
        return _to_float(key, 0.5)
    return 0.5


def _normalize_overlay_value(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else "none"
    if isinstance(value, (set, frozenset)):
        parts = sorted(str(x).strip() for x in value if str(x).strip())
        return ",".join(parts) if parts else "none"
    if isinstance(value, (list, tuple)):
        parts = [str(x).strip() for x in value if str(x).strip()]
        return ",".join(parts) if parts else "none"
    return str(value)


def _sanitize_value(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, Mapping):
        return {
            (sanitize_text(k) if isinstance(k, str) else k): _sanitize_value(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_sanitize_value(v) for v in obj]
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    return sanitize_text(str(obj))


def _extract_outcome(record: Mapping[str, Any]) -> tuple[str, float]:
    for key in ("outcome", "verified_pass", "pass_rate"):
        if key in record and record[key] is not None:
            return key, _to_float(record[key], 0.0)
    return "outcome", 0.0


def _pick_first(record: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return default


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class CausalNode:
    """A node in an execution causal DAG."""

    node_id: str
    parents: tuple[str, ...] = ()
    mechanism: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None
    value: Any = None
    metadata: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "parents": list(self.parents),
            "value": self.value,
            "metadata": dict(self.metadata) if self.metadata is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CausalNode:
        parents_raw = data.get("parents", ())
        parents = tuple(str(p) for p in parents_raw) if parents_raw else ()
        meta_raw = data.get("metadata")
        metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else None
        return cls(
            node_id=str(data["node_id"]),
            parents=parents,
            mechanism=None,
            value=data.get("value"),
            metadata=metadata,
        )


@dataclass
class ExecutionDAG:
    """Directed acyclic graph representing an execution trace."""

    nodes: dict[str, CausalNode]
    trace_id: str = ""
    metadata: dict[str, Any] | None = None

    def topological_order(self) -> list[str]:
        """Return node IDs in topological order; raise ValueError on cycles or missing parents."""
        in_degree: dict[str, int] = {nid: 0 for nid in self.nodes}
        children: dict[str, list[str]] = {nid: [] for nid in self.nodes}

        for nid, node in self.nodes.items():
            for parent in node.parents:
                if parent not in self.nodes:
                    raise ValueError(f"Missing parent node {parent!r} referenced by {nid!r}")
                in_degree[nid] += 1
                children[parent].append(nid)

        queue: list[str] = sorted(nid for nid, deg in in_degree.items() if deg == 0)
        order: list[str] = []

        while queue:
            current = queue.pop(0)
            order.append(current)
            for child in sorted(children[current]):
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)
            queue.sort()

        if len(order) != len(self.nodes):
            raise ValueError("ExecutionDAG contains a cycle")
        return order

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "metadata": dict(self.metadata) if self.metadata is not None else None,
            "nodes": {nid: node.to_dict() for nid, node in self.nodes.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExecutionDAG:
        if not isinstance(data, Mapping):
            raise TypeError(f"data must be a Mapping, got {type(data).__name__}")
        if "nodes" in data and not isinstance(data["nodes"], Mapping):
            raise TypeError(f"nodes must be a Mapping, got {type(data['nodes']).__name__}")
        nodes_raw = data.get("nodes", {})
        nodes: dict[str, CausalNode] = {}
        for node_data in nodes_raw.values():
            if isinstance(node_data, Mapping):
                node = CausalNode.from_dict(node_data)
                nodes[node.node_id] = node
        meta_raw = data.get("metadata")
        metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else None
        return cls(
            nodes=nodes,
            trace_id=str(data.get("trace_id", "")),
            metadata=metadata,
        )


@dataclass(frozen=True)
class BlameScore:
    """Causal blame attribution score for a single node."""

    node_id: str
    responsibility: float
    shapley_value: float
    interventional_delta: float
    is_root_cause: bool


@dataclass
class LoggedTrace:
    """A single logged bandit/policy trace for off-policy evaluation."""

    trace_id: str
    context: dict[str, Any]
    action: str
    propensity: float
    reward: float
    outcome_pred: float | None = None
    metadata: dict[str, Any] | None = None

    @classmethod
    def from_any(cls, item: LoggedTrace | Mapping[str, Any]) -> LoggedTrace:
        if isinstance(item, LoggedTrace):
            return item
        if not isinstance(item, Mapping):
            raise TypeError(f"item must be LoggedTrace or Mapping, got {type(item).__name__}")
        meta = item.get("metadata")
        ctx = item.get("context", {})
        propensity = _require_finite_float(item.get("propensity", 0.0), "propensity")
        reward = _require_finite_float(item.get("reward", 0.0), "reward")
        outcome_raw = item.get("outcome_pred")
        outcome_pred = (
            _require_finite_float(outcome_raw, "outcome_pred")
            if outcome_raw is not None
            else None
        )
        return cls(
            trace_id=str(item.get("trace_id", "")),
            context=dict(ctx) if isinstance(ctx, Mapping) else {},
            action=str(item.get("action", "")),
            propensity=propensity,
            reward=reward,
            outcome_pred=outcome_pred,
            metadata=dict(meta) if isinstance(meta, Mapping) else None,
        )


@dataclass(frozen=True)
class WaveExecutionFactor:
    """A single causal or spurious factor in a wave execution record."""

    factor_id: str
    factor_kind: str
    name: str
    value: Any
    baseline_value: Any
    parents: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_id": self.factor_id,
            "factor_kind": self.factor_kind,
            "name": self.name,
            "value": self.value,
            "baseline_value": self.baseline_value,
            "parents": list(self.parents),
            "metadata": dict(self.metadata),
        }


def _extract_spurious_factors(
    wave_record: Mapping[str, Any],
    baseline_values: Mapping[str, Any],
    reserved_ids: set[str],
) -> list[WaveExecutionFactor]:
    extracted: list[WaveExecutionFactor] = []
    seen_ids: set[str] = set()

    def _add(
        fid: str,
        name: str,
        val: Any,
        bval: Any = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        fid_clean = str(fid).strip()
        if not fid_clean or fid_clean in reserved_ids or fid_clean in seen_ids:
            return
        seen_ids.add(fid_clean)
        if bval is None:
            if fid_clean in baseline_values:
                bval = baseline_values[fid_clean]
            else:
                bval = _default_baseline(val)
        extracted.append(
            WaveExecutionFactor(
                factor_id=fid_clean,
                factor_kind="spurious_correlate",
                name=str(name),
                value=val,
                baseline_value=bval,
                parents=("task_complexity",),
                metadata=dict(meta) if isinstance(meta, Mapping) else {},
            )
        )

    for key in ("spurious_correlate", "spurious_covariate", "spurious_factors"):
        if key not in wave_record or wave_record[key] is None:
            continue
        raw = wave_record[key]
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                _add(str(k), str(k), v)
        elif isinstance(raw, (list, tuple)):
            for idx, item in enumerate(raw):
                if isinstance(item, WaveExecutionFactor):
                    _add(
                        item.factor_id,
                        item.name,
                        item.value,
                        item.baseline_value,
                        item.metadata,
                    )
                elif isinstance(item, Mapping):
                    fid = str(item.get("factor_id") or item.get("name") or f"{key}_{idx}")
                    name = str(item.get("name") or fid)
                    val = item.get("value", 1.0)
                    bval = item.get("baseline_value")
                    _add(fid, name, val, bval, item.get("metadata"))
                else:
                    fid = str(item)
                    _add(fid, fid, 1.0, 0.0)
        else:
            _add(key, key, raw)

    return extracted


def _coerce_wave_factor(item: WaveExecutionFactor | Mapping[str, Any]) -> WaveExecutionFactor:
    if isinstance(item, WaveExecutionFactor):
        return item
    fid = str(item.get("factor_id") or item.get("name") or "")
    fkind = str(item.get("factor_kind") or "custom")
    name = str(item.get("name") or fid)
    parents_raw = item.get("parents", ())
    parents = tuple(str(p) for p in parents_raw) if isinstance(parents_raw, (list, tuple)) else ()
    meta_raw = item.get("metadata")
    meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
    return WaveExecutionFactor(
        factor_id=fid,
        factor_kind=fkind,
        name=name,
        value=item.get("value"),
        baseline_value=item.get("baseline_value"),
        parents=parents,
        metadata=meta,
    )


def _normalize_historical_traces(
    historical_traces: Iterable[Any],
) -> list[LoggedTrace]:
    raw_items = list(historical_traces)
    if not raw_items:
        return []

    parsed: list[dict[str, Any]] = []
    action_counts: dict[str, int] = {}

    for idx, item in enumerate(raw_items):
        if isinstance(item, LoggedTrace):
            action_counts[item.action] = action_counts.get(item.action, 0) + 1
            parsed.append({"trace": item})
            continue
        if not isinstance(item, Mapping):
            continue

        ctx = item.get("context")
        if not isinstance(ctx, Mapping):
            ctx = item.get("features") if isinstance(item.get("features"), Mapping) else {}

        action_raw = _pick_first(
            item,
            (
                "action",
                "specialization_overlay",
                "overlay",
                "role",
                "model_tier",
                "tier",
                "model",
                "routed_model",
                "selected_model",
            ),
            "",
        )
        if isinstance(action_raw, (list, tuple, set, frozenset)):
            action = _normalize_overlay_value(action_raw)
        else:
            action = str(action_raw)

        reward_raw = _pick_first(
            item,
            ("reward", "utility", "outcome", "verified_pass", "pass_rate"),
            0.0,
        )
        reward = _to_float(reward_raw, 0.0)

        prop_raw = _pick_first(item, ("propensity", "p_log", "prob"), None)
        prop_val: float | None = None
        if prop_raw is not None:
            cand = _to_float(prop_raw, 0.0)
            if cand > 0.0:
                prop_val = cand

        mu_raw = _pick_first(item, ("outcome_pred", "mu_hat", "q_hat"), None)
        mu_val = _to_float(mu_raw, 0.0) if mu_raw is not None else None

        meta = item.get("metadata")
        trace_id = str(item.get("trace_id") or item.get("task_id") or f"hist-{idx}")

        action_counts[action] = action_counts.get(action, 0) + 1
        parsed.append(
            {
                "trace": None,
                "trace_id": trace_id,
                "context": dict(ctx),
                "action": action,
                "propensity": prop_val,
                "reward": reward,
                "outcome_pred": mu_val,
                "metadata": dict(meta) if isinstance(meta, Mapping) else None,
            }
        )

    total = max(1, len(parsed))
    normalized: list[LoggedTrace] = []
    for entry in parsed:
        if entry["trace"] is not None:
            tr: LoggedTrace = entry["trace"]
            if tr.propensity <= 0.0 or not math.isfinite(tr.propensity):
                emp = action_counts.get(tr.action, 1) / total
                prop = min(0.95, max(0.05, emp))
                normalized.append(
                    LoggedTrace(
                        trace_id=tr.trace_id,
                        context=dict(tr.context),
                        action=tr.action,
                        propensity=prop,
                        reward=tr.reward,
                        outcome_pred=tr.outcome_pred,
                        metadata=dict(tr.metadata) if tr.metadata is not None else None,
                    )
                )
            else:
                normalized.append(tr)
            continue

        prop = entry["propensity"]
        if prop is None or prop <= 0.0:
            emp = action_counts.get(entry["action"], 1) / total
            prop = min(0.95, max(0.05, emp))

        normalized.append(
            LoggedTrace(
                trace_id=entry["trace_id"],
                context=entry["context"],
                action=entry["action"],
                propensity=float(prop),
                reward=float(entry["reward"]),
                outcome_pred=entry["outcome_pred"],
                metadata=entry["metadata"],
            )
        )

    return normalized


def build_wave_execution_dag(
    wave_record: Mapping[str, Any],
    *,
    mechanism_weights: Mapping[str, float] | None = None,
) -> ExecutionDAG:
    """Build a structural ExecutionDAG from a wave or PR execution record."""
    wave_id = str(wave_record.get("wave_id", ""))
    trace_id = str(wave_record.get("trace_id") or wave_id or "wave-trace")
    outcome_metric, factual_outcome = _extract_outcome(wave_record)
    baseline_outcome = _to_float(wave_record.get("baseline_outcome"), 0.0)
    cost_usd = _to_float(wave_record.get("cost_usd"), 0.0)
    baseline_cost_usd = _to_float(wave_record.get("baseline_cost_usd"), cost_usd)
    complexity = _normalize_complexity(wave_record.get("task_complexity", 0.5))

    baseline_values_raw = wave_record.get("baseline_values")
    baseline_values: dict[str, Any] = (
        dict(baseline_values_raw) if isinstance(baseline_values_raw, Mapping) else {}
    )

    factor_cost_effects_raw = wave_record.get("factor_cost_effects")
    factor_cost_effects: dict[str, float] = (
        {str(k): _to_float(v, 0.0) for k, v in factor_cost_effects_raw.items()}
        if isinstance(factor_cost_effects_raw, Mapping)
        else {}
    )

    explicit_effects: dict[str, float] = {}
    if isinstance(mechanism_weights, Mapping):
        for k, v in mechanism_weights.items():
            explicit_effects[str(k)] = _to_float(v, 0.0)
    factor_effects_raw = wave_record.get("factor_effects")
    if isinstance(factor_effects_raw, Mapping):
        for k, v in factor_effects_raw.items():
            explicit_effects[str(k)] = _to_float(v, 0.0)

    topo_val = _pick_first(wave_record, ("decomposition_topology", "topology"), "default")
    topo_str = str(topo_val)
    topo_base = str(_pick_first(baseline_values, ("decomposition_topology", "topology"), "default"))

    overlay_raw = _pick_first(
        wave_record, ("specialization_overlay", "overlay", "overlay_ids"), "none"
    )
    overlay_str = _normalize_overlay_value(overlay_raw)
    overlay_base_raw = _pick_first(
        baseline_values, ("specialization_overlay", "overlay", "overlay_ids"), "none"
    )
    overlay_base = _normalize_overlay_value(overlay_base_raw)

    reflex_val = _pick_first(wave_record, ("tool_reflex", "reflex_id"), "none")
    reflex_str = str(reflex_val)
    reflex_base = str(_pick_first(baseline_values, ("tool_reflex", "reflex_id"), "none"))

    tier_val = wave_record.get("model_tier", "default")
    tier_str = str(tier_val) if tier_val is not None else "default"
    tier_base = str(baseline_values.get("model_tier", "default"))

    causal_factors: list[WaveExecutionFactor] = [
        WaveExecutionFactor(
            factor_id="decomposition_topology",
            factor_kind="decomposition_topology",
            name=topo_str,
            value=topo_str,
            baseline_value=topo_base,
            parents=("task_complexity",),
        ),
        WaveExecutionFactor(
            factor_id="specialization_overlay",
            factor_kind="specialization_overlay",
            name=overlay_str,
            value=overlay_str,
            baseline_value=overlay_base,
            parents=("task_complexity", "decomposition_topology"),
        ),
        WaveExecutionFactor(
            factor_id="tool_reflex",
            factor_kind="tool_reflex",
            name=reflex_str,
            value=reflex_str,
            baseline_value=reflex_base,
            parents=("task_complexity",),
        ),
        WaveExecutionFactor(
            factor_id="model_tier",
            factor_kind="model_tier",
            name=tier_str,
            value=tier_str,
            baseline_value=tier_base,
            parents=("task_complexity",),
        ),
    ]

    if "guard_policy" in wave_record and wave_record["guard_policy"] is not None:
        guard_str = str(wave_record["guard_policy"])
        guard_base = str(baseline_values.get("guard_policy", "default"))
        causal_factors.append(
            WaveExecutionFactor(
                factor_id="guard_policy",
                factor_kind="guard_policy",
                name=guard_str,
                value=guard_str,
                baseline_value=guard_base,
                parents=("task_complexity",),
            )
        )

    causal_ids = {f.factor_id for f in causal_factors}
    spurious_factors: list[WaveExecutionFactor] = []

    raw_extra = wave_record.get("factors")
    if isinstance(raw_extra, (list, tuple)):
        for item in raw_extra:
            if not isinstance(item, (WaveExecutionFactor, Mapping)):
                continue
            factor = _coerce_wave_factor(item)
            if not factor.factor_id or factor.factor_id in ("task_complexity", "outcome"):
                continue
            if factor.factor_kind == "spurious_correlate":
                spurious_factors.append(
                    WaveExecutionFactor(
                        factor_id=factor.factor_id,
                        factor_kind="spurious_correlate",
                        name=factor.name,
                        value=factor.value,
                        baseline_value=(
                            factor.baseline_value
                            if factor.baseline_value is not None
                            else baseline_values.get(
                                factor.factor_id, _default_baseline(factor.value)
                            )
                        ),
                        parents=("task_complexity",),
                        metadata=dict(factor.metadata),
                    )
                )
            elif factor.factor_id not in causal_ids:
                parents = factor.parents if factor.parents else ("task_complexity",)
                bval = (
                    factor.baseline_value
                    if factor.baseline_value is not None
                    else baseline_values.get(
                        factor.factor_id, _default_baseline(factor.value)
                    )
                )
                causal_factors.append(
                    WaveExecutionFactor(
                        factor_id=factor.factor_id,
                        factor_kind=factor.factor_kind,
                        name=factor.name,
                        value=factor.value,
                        baseline_value=bval,
                        parents=parents,
                        metadata=dict(factor.metadata),
                    )
                )
                causal_ids.add(factor.factor_id)

    reserved_ids = (
        set(causal_ids)
        | {"task_complexity", "outcome"}
        | {f.factor_id for f in spurious_factors}
    )
    spurious_factors.extend(
        _extract_spurious_factors(wave_record, baseline_values, reserved_ids)
    )

    causal_parent_ids = [f.factor_id for f in causal_factors]
    spurious_ids = [f.factor_id for f in spurious_factors]
    all_node_ids = {"task_complexity", "outcome", *causal_parent_ids, *spurious_ids}

    has_explicit_for_causal = any(pid in explicit_effects for pid in causal_parent_ids)
    effects_map: dict[str, float] = {}
    if has_explicit_for_causal:
        for f in causal_factors:
            effects_map[f.factor_id] = float(explicit_effects.get(f.factor_id, 0.0))
    else:
        net_delta = factual_outcome - baseline_outcome
        active_factors = [f for f in causal_factors if not _values_equal(f.value, f.baseline_value)]
        total_weight = sum(
            _DEFAULT_PRIOR_WEIGHTS.get(f.factor_kind, _DEFAULT_CUSTOM_PRIOR_WEIGHT)
            for f in active_factors
        )
        for f in causal_factors:
            if not _values_equal(f.value, f.baseline_value) and total_weight > 0.0:
                w = _DEFAULT_PRIOR_WEIGHTS.get(f.factor_kind, _DEFAULT_CUSTOM_PRIOR_WEIGHT)
                effects_map[f.factor_id] = net_delta * (w / total_weight)
            else:
                effects_map[f.factor_id] = 0.0

    nodes: dict[str, CausalNode] = {
        "task_complexity": CausalNode(
            node_id="task_complexity",
            parents=(),
            value=complexity,
            metadata={
                "factor_kind": "confounder",
                "name": "task_complexity",
                "baseline_value": 0.5,
                "causal": False,
            },
        )
    }

    for f in causal_factors:
        valid_parents = tuple(p for p in f.parents if p in all_node_ids and p != f.factor_id)
        if not valid_parents:
            valid_parents = ("task_complexity",)
        factual_val = f.value

        def _make_passthrough(
            default_val: Any, nid: str
        ) -> Callable[[dict[str, Any], dict[str, Any]], Any]:
            return lambda _pvals, noise: noise.get(nid, default_val)

        meta = dict(f.metadata)
        meta.update(
            {
                "factor_kind": f.factor_kind,
                "name": f.name,
                "baseline_value": f.baseline_value,
                "effect": effects_map[f.factor_id],
                "cost_effect": factor_cost_effects.get(f.factor_id),
                "causal": True,
            }
        )
        nodes[f.factor_id] = CausalNode(
            node_id=f.factor_id,
            parents=valid_parents,
            mechanism=_make_passthrough(factual_val, f.factor_id),
            value=factual_val,
            metadata=meta,
        )

    for s in spurious_factors:
        meta = dict(s.metadata)
        meta.update(
            {
                "factor_kind": "spurious_correlate",
                "name": s.name,
                "baseline_value": s.baseline_value,
                "effect": 0.0,
                "cost_effect": 0.0,
                "causal": False,
            }
        )
        nodes[s.factor_id] = CausalNode(
            node_id=s.factor_id,
            parents=("task_complexity",),
            mechanism=lambda _pvals, noise, _nid=s.factor_id, _v=s.value: noise.get(_nid, _v),
            value=s.value,
            metadata=meta,
        )

    custom_mechanism = wave_record.get("mechanism")
    if callable(custom_mechanism):
        outcome_mech = custom_mechanism
    else:
        factual_map = {f.factor_id: f.value for f in causal_factors}
        baseline_map = {f.factor_id: f.baseline_value for f in causal_factors}
        eff_snapshot = dict(effects_map)
        pids_snapshot = tuple(causal_parent_ids)

        def outcome_mech(parent_vals: dict[str, Any], noise: dict[str, Any]) -> float:
            val = factual_outcome + float(noise.get("outcome", 0.0))
            for pid in pids_snapshot:
                ep = eff_snapshot[pid]
                if ep == 0.0:
                    continue
                fp = factual_map[pid]
                bp = baseline_map[pid]
                pv = parent_vals.get(pid, fp)
                if _values_equal(pv, fp):
                    continue
                if (
                    _is_numeric(fp)
                    and _is_numeric(pv)
                    and _is_numeric(bp)
                    and abs(float(fp) - float(bp)) > 1e-12
                ):
                    val += ep * ((float(pv) - float(fp)) / (float(fp) - float(bp)))
                else:
                    val -= ep
            return float(val)

    nodes["outcome"] = CausalNode(
        node_id="outcome",
        parents=tuple(causal_parent_ids),
        mechanism=outcome_mech,
        value=factual_outcome,
        metadata={
            "factor_kind": "outcome",
            "name": outcome_metric,
            "baseline_value": baseline_outcome,
            "causal": False,
        },
    )

    dag = ExecutionDAG(
        nodes=nodes,
        trace_id=trace_id,
        metadata={
            "wave_id": wave_id,
            "outcome_metric": outcome_metric,
            "factual_outcome": factual_outcome,
            "baseline_outcome": baseline_outcome,
            "cost_usd": cost_usd,
            "baseline_cost_usd": baseline_cost_usd,
            "rework_cycles": wave_record.get("rework_cycles"),
            "wall_sec": wave_record.get("wall_sec"),
            "causal_factors": list(causal_parent_ids),
            "spurious_factors": list(spurious_ids),
        },
    )
    dag.topological_order()
    return dag


# ---------------------------------------------------------------------------
# Single-Pass Causal Trace Reduction & Deterministic Replay Diffing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CausalEdgeIndex:
    """Bidirectional causal edge index over a DAG or event trace."""

    children: dict[str, tuple[str, ...]]
    parents: dict[str, tuple[str, ...]]
    roots: tuple[str, ...]
    leaves: tuple[str, ...]
    topological_order: tuple[str, ...]
    missing_parents: tuple[tuple[str, str], ...] = ()
    has_cycle: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "children": {k: list(v) for k, v in self.children.items()},
            "parents": {k: list(v) for k, v in self.parents.items()},
            "roots": list(self.roots),
            "leaves": list(self.leaves),
            "topological_order": list(self.topological_order),
            "missing_parents": [list(pair) for pair in self.missing_parents],
            "has_cycle": self.has_cycle,
        }


def build_causal_edge_index(dag: ExecutionDAG) -> CausalEdgeIndex:
    """Build forward/reverse edge indices, roots, leaves, and topological order."""
    children_mut: dict[str, list[str]] = {nid: [] for nid in dag.nodes}
    parents_mut: dict[str, list[str]] = {nid: [] for nid in dag.nodes}
    missing: list[tuple[str, str]] = []
    in_degree: dict[str, int] = {nid: 0 for nid in dag.nodes}

    for nid in sorted(dag.nodes):
        node = dag.nodes[nid]
        for pid in node.parents:
            if pid not in dag.nodes:
                missing.append((nid, pid))
                continue
            parents_mut[nid].append(pid)
            children_mut[pid].append(nid)
            in_degree[nid] += 1

    queue = sorted(nid for nid, deg in in_degree.items() if deg == 0)
    order: list[str] = []
    while queue:
        current = queue.pop(0)
        order.append(current)
        for child in sorted(children_mut[current]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)
        queue.sort()

    has_cycle = len(order) != len(dag.nodes)
    roots = tuple(sorted(nid for nid, p_list in parents_mut.items() if not p_list))
    leaves = tuple(sorted(nid for nid, c_list in children_mut.items() if not c_list))
    return CausalEdgeIndex(
        children={k: tuple(sorted(v)) for k, v in sorted(children_mut.items())},
        parents={k: tuple(sorted(v)) for k, v in sorted(parents_mut.items())},
        roots=roots,
        leaves=leaves,
        topological_order=tuple(order),
        missing_parents=tuple(sorted(missing)),
        has_cycle=has_cycle,
    )


@dataclass(frozen=True)
class ReducedTraceState:
    """Deterministic result of folding a raw event stream in a single pass."""

    nodes: dict[str, CausalNode]
    edge_index: CausalEdgeIndex
    event_count: int
    duplicate_ids: tuple[str, ...]
    digest_sha256: str
    trace_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "event_count": self.event_count,
            "duplicate_ids": list(self.duplicate_ids),
            "digest_sha256": self.digest_sha256,
            "edge_index": self.edge_index.to_dict(),
            "nodes": {nid: self.nodes[nid].to_dict() for nid in sorted(self.nodes)},
        }


def reduce_causal_trace(
    events: Iterable[Mapping[str, Any] | CausalNode],
    *,
    trace_id: str = "",
) -> ReducedTraceState:
    """Fold raw causal events into a deterministic ReducedTraceState in one pass."""
    nodes: dict[str, CausalNode] = {}
    duplicates: list[str] = []
    event_count = 0

    for item in events:
        event_count += 1
        if isinstance(item, CausalNode):
            node = item
        elif isinstance(item, Mapping):
            nid_raw = item.get("node_id") or item.get("event_id") or item.get("id")
            if nid_raw is None or not str(nid_raw).strip():
                raise ValueError(f"Event at index {event_count - 1} missing node_id/event_id")
            parents_raw = item.get("parents", ())
            if isinstance(parents_raw, (str, bytes)):
                parents = (str(parents_raw),)
            elif isinstance(parents_raw, Iterable):
                parents = tuple(str(p) for p in parents_raw)
            else:
                parents = ()
            meta_raw = item.get("metadata")
            metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else None
            node = CausalNode(
                node_id=str(nid_raw),
                parents=parents,
                value=item.get("value"),
                metadata=metadata,
            )
        else:
            raise TypeError(
                f"Expected Mapping or CausalNode at index {event_count - 1}, got {type(item).__name__}"
            )

        if node.node_id in nodes:
            duplicates.append(node.node_id)
        nodes[node.node_id] = node

    dag = ExecutionDAG(nodes=nodes, trace_id=trace_id)
    edge_index = build_causal_edge_index(dag)
    digest_payload = {
        "trace_id": trace_id,
        "event_count": event_count,
        "duplicate_ids": sorted(duplicates),
        "roots": list(edge_index.roots),
        "leaves": list(edge_index.leaves),
        "topological_order": list(edge_index.topological_order),
        "missing_parents": [list(p) for p in edge_index.missing_parents],
        "has_cycle": edge_index.has_cycle,
        "nodes": [nodes[nid].to_dict() for nid in sorted(nodes)],
    }
    return ReducedTraceState(
        nodes=nodes,
        edge_index=edge_index,
        event_count=event_count,
        duplicate_ids=tuple(duplicates),
        digest_sha256=_canonical_sha256(digest_payload),
        trace_id=trace_id,
    )


@dataclass(frozen=True)
class ReplayDivergence:
    """A single divergence detected between expected and actual replay traces."""

    kind: str
    index: int | None
    node_id: str | None
    expected: Any
    actual: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "index": self.index,
            "node_id": self.node_id,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class ReplayDiffReport:
    """Deterministic comparison between an expected trace and an actual replay trace."""

    identical: bool
    expected_count: int
    actual_count: int
    divergences: tuple[ReplayDivergence, ...]
    expected_digest: str
    actual_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "identical": self.identical,
            "expected_count": self.expected_count,
            "actual_count": self.actual_count,
            "divergences": [d.to_dict() for d in self.divergences],
            "expected_digest": self.expected_digest,
            "actual_digest": self.actual_digest,
        }


def _normalize_trace_entry(entry: Mapping[str, Any] | CausalNode, idx: int) -> dict[str, Any]:
    if isinstance(entry, CausalNode):
        return entry.to_dict()
    if isinstance(entry, Mapping):
        return dict(entry)
    raise TypeError(f"Trace entry at index {idx} must be Mapping or CausalNode")


def diff_replay_traces(
    expected: Sequence[Mapping[str, Any] | CausalNode],
    actual: Sequence[Mapping[str, Any] | CausalNode],
) -> ReplayDiffReport:
    """Compare expected vs actual replay traces deterministically."""
    exp_list = [_normalize_trace_entry(e, i) for i, e in enumerate(expected)]
    act_list = [_normalize_trace_entry(a, i) for i, a in enumerate(actual)]
    divergences: list[ReplayDivergence] = []

    if len(exp_list) != len(act_list):
        divergences.append(
            ReplayDivergence(
                kind="length_mismatch",
                index=min(len(exp_list), len(act_list)),
                node_id=None,
                expected=len(exp_list),
                actual=len(act_list),
            )
        )

    for idx in range(min(len(exp_list), len(act_list))):
        exp_item = exp_list[idx]
        act_item = act_list[idx]
        exp_id = exp_item.get("node_id") or exp_item.get("event_id") or exp_item.get("id")
        act_id = act_item.get("node_id") or act_item.get("event_id") or act_item.get("id")

        if exp_id != act_id:
            divergences.append(
                ReplayDivergence(
                    kind="node_id_mismatch",
                    index=idx,
                    node_id=str(exp_id) if exp_id is not None else None,
                    expected=exp_id,
                    actual=act_id,
                )
            )
            continue

        nid_str = str(exp_id) if exp_id is not None else None
        all_keys = sorted(set(exp_item.keys()) | set(act_item.keys()))
        for key in all_keys:
            ev = exp_item.get(key)
            av = act_item.get(key)
            if not _values_equal(ev, av):
                kind = "timestamp_mismatch" if "time" in key.lower() else f"field_mismatch:{key}"
                divergences.append(
                    ReplayDivergence(
                        kind=kind,
                        index=idx,
                        node_id=nid_str,
                        expected=ev,
                        actual=av,
                    )
                )

    exp_digest = _canonical_sha256(exp_list)
    act_digest = _canonical_sha256(act_list)
    return ReplayDiffReport(
        identical=not divergences,
        expected_count=len(exp_list),
        actual_count=len(act_list),
        divergences=tuple(divergences),
        expected_digest=exp_digest,
        actual_digest=act_digest,
    )


__all__ = [
    "BlameScore",
    "CausalEdgeIndex",
    "CausalNode",
    "ExecutionDAG",
    "LoggedTrace",
    "ReducedTraceState",
    "ReplayDiffReport",
    "ReplayDivergence",
    "WaveExecutionFactor",
    "build_causal_edge_index",
    "build_wave_execution_dag",
    "diff_replay_traces",
    "reduce_causal_trace",
    "sanitize_text",
]
