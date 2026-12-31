"""Behavioral Plan-Delta Sensor & Sub-2ms Hook-Boundary Correlation Tracker (SS-31).

Detects structural deltas between a pre-warning intended plan/action and the
post-warning executed plan/action, then classifies each episode into one of the
5 canonical SS-31 intervention classes:

- ``HEEDED_AND_PREVENTED``: warning emitted -> plan delta detected -> execution succeeded
- ``HEEDED_STILL_FAILED``: warning emitted -> plan delta detected -> execution still failed
- ``IGNORED_FAILED``: warning emitted -> no plan delta -> execution failed
- ``IGNORED_SUCCEEDED``: warning emitted -> no plan delta -> execution succeeded (cry-wolf)
- ``NO_WARNING``: no warning emitted (baseline un-intervened outcome)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import time
from typing import Any

HEEDED_AND_PREVENTED: str = "HEEDED_AND_PREVENTED"
HEEDED_STILL_FAILED: str = "HEEDED_STILL_FAILED"
IGNORED_FAILED: str = "IGNORED_FAILED"
IGNORED_SUCCEEDED: str = "IGNORED_SUCCEEDED"
NO_WARNING: str = "NO_WARNING"

CANONICAL_INTERVENTION_CLASSES: tuple[str, ...] = (
    HEEDED_AND_PREVENTED,
    HEEDED_STILL_FAILED,
    IGNORED_FAILED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
)

_SUCCESS_OUTCOMES: frozenset[str] = frozenset(
    {"success", "succeeded", "pass", "passed", "ok", "recovered", "prevented"}
)

_EPHEMERAL_KEYS: frozenset[str] = frozenset(
    {"timestamp", "timestamp_utc", "created_at", "updated_at", "elapsed_ms", "latency_ms", "nonce"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_finite_unit_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0]")
    f = float(value)
    if not math.isfinite(f) or f < 0.0 or f > 1.0:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    return f


def _normalize_for_fingerprint(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite float in plan payload: {value!r}")
    if isinstance(value, Mapping):
        return {
            str(k): _normalize_for_fingerprint(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
            if str(k) not in _EPHEMERAL_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_for_fingerprint(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_normalize_for_fingerprint(item) for item in value)
    return value


def canonical_plan_fingerprint(plan: Any) -> str:
    """Compute a fast deterministic SHA-256 fingerprint of a plan or action payload."""
    normalized = _normalize_for_fingerprint(plan)
    encoded = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _flatten_structural_items(
    value: Any,
    prefix: str = "",
    out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if out is None:
        out = {}
    if isinstance(value, Mapping):
        if not value and prefix:
            out[prefix] = {}
        for k, v in value.items():
            key_s = str(k)
            if key_s in _EPHEMERAL_KEYS:
                continue
            child = f"{prefix}.{key_s}" if prefix else key_s
            _flatten_structural_items(v, child, out)
    elif isinstance(value, (list, tuple)):
        if not value:
            out[prefix or "$"] = []
        else:
            for idx, item in enumerate(value):
                child = f"{prefix}[{idx}]" if prefix else f"[{idx}]"
                _flatten_structural_items(item, child, out)
    else:
        out[prefix or "$"] = value
    return out


def compute_plan_diff(
    pre_plan: Any,
    post_plan: Any,
) -> tuple[float, list[str], list[dict[str, Any]]]:
    """Compute structural diff score in [0.0, 1.0], changed field paths, and diff ops."""
    pre_flat = _flatten_structural_items(pre_plan)
    post_flat = _flatten_structural_items(post_plan)

    all_keys = sorted(set(pre_flat.keys()) | set(post_flat.keys()))
    if not all_keys:
        return (0.0, [], [])

    changed_fields: list[str] = []
    diff_ops: list[dict[str, Any]] = []

    for key in all_keys:
        in_pre = key in pre_flat
        in_post = key in post_flat
        if in_pre and not in_post:
            changed_fields.append(key)
            diff_ops.append({"op": "remove", "path": key, "before": pre_flat[key]})
        elif not in_pre and in_post:
            changed_fields.append(key)
            diff_ops.append({"op": "add", "path": key, "after": post_flat[key]})
        elif pre_flat[key] != post_flat[key]:
            changed_fields.append(key)
            diff_ops.append(
                {
                    "op": "replace",
                    "path": key,
                    "before": pre_flat[key],
                    "after": post_flat[key],
                }
            )

    score = round(len(changed_fields) / len(all_keys), 6)
    return (score, changed_fields, diff_ops)


def is_success_outcome(outcome: str | bool) -> bool:
    """Return True if an execution outcome represents success / prevented disaster."""
    if isinstance(outcome, bool):
        return outcome
    return str(outcome).strip().lower() in _SUCCESS_OUTCOMES


def classify_intervention(
    *,
    warning_emitted: bool,
    plan_delta_detected: bool,
    outcome: str | bool,
) -> str:
    """Classify an episode into one of the 5 canonical SS-31 intervention classes."""
    if not warning_emitted:
        return NO_WARNING
    succeeded = is_success_outcome(outcome)
    if plan_delta_detected and succeeded:
        return HEEDED_AND_PREVENTED
    if plan_delta_detected and not succeeded:
        return HEEDED_STILL_FAILED
    if not plan_delta_detected and not succeeded:
        return IGNORED_FAILED
    return IGNORED_SUCCEEDED


@dataclass(frozen=True)
class PendingWarning:
    """Hook-boundary warning record awaiting post-execution correlation."""

    warning_id: str
    source: str
    pre_plan: Any
    pre_fingerprint: str
    predicted_risk: float
    emitted_perf_ns: int
    emitted_utc: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanDeltaReceipt:
    """Structured SS-31 plan-delta correlation receipt."""

    warning_id: str | None
    source: str
    warning_emitted: bool
    plan_delta_detected: bool
    plan_delta_score: float
    changed_fields: tuple[str, ...]
    diff_ops: tuple[dict[str, Any], ...]
    classification: str
    outcome: str
    predicted_risk: float
    latency_ms: float
    pre_fingerprint: str
    post_fingerprint: str
    provenance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "warning_id": self.warning_id,
            "source": self.source,
            "warning_emitted": self.warning_emitted,
            "plan_delta_detected": self.plan_delta_detected,
            "plan_delta_score": self.plan_delta_score,
            "changed_fields": list(self.changed_fields),
            "diff_ops": [dict(op) for op in self.diff_ops],
            "classification": self.classification,
            "outcome": self.outcome,
            "predicted_risk": round(self.predicted_risk, 6),
            "latency_ms": round(self.latency_ms, 6),
            "pre_fingerprint": self.pre_fingerprint,
            "post_fingerprint": self.post_fingerprint,
            "provenance": dict(self.provenance),
        }


def detect_plan_delta(
    *,
    pre_plan: Any,
    post_plan: Any,
    outcome: str | bool,
    warning_id: str | None = None,
    source: str = "hook_boundary",
    predicted_risk: float = 0.85,
    delta_threshold: float = 0.0,
    provenance: Mapping[str, Any] | None = None,
) -> PlanDeltaReceipt:
    """Compute structural plan delta and emit a classified SS-31 receipt."""
    validated_risk = _validate_finite_unit_float(predicted_risk, name="predicted_risk")
    validated_threshold = _validate_finite_unit_float(delta_threshold, name="delta_threshold")
    t0 = time.perf_counter()
    pre_fp = canonical_plan_fingerprint(pre_plan)
    post_fp = canonical_plan_fingerprint(post_plan)

    if pre_fp == post_fp:
        score, changed_fields, diff_ops = 0.0, [], []
    else:
        score, changed_fields, diff_ops = compute_plan_diff(pre_plan, post_plan)

    warning_emitted = bool(warning_id)
    delta_detected = (pre_fp != post_fp) and (score > validated_threshold)
    classification = classify_intervention(
        warning_emitted=warning_emitted,
        plan_delta_detected=delta_detected,
        outcome=outcome,
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    if not math.isfinite(latency_ms) or latency_ms < 0.0:
        raise ValueError(f"latency_ms must be finite and >= 0.0, got {latency_ms!r}")
    outcome_str = (
        ("success" if outcome else "failure") if isinstance(outcome, bool) else str(outcome)
    )
    prov = dict(provenance or {})
    prov.setdefault("recorded_utc", _utc_now_iso())

    return PlanDeltaReceipt(
        warning_id=warning_id,
        source=source,
        warning_emitted=warning_emitted,
        plan_delta_detected=delta_detected,
        plan_delta_score=score,
        changed_fields=tuple(changed_fields),
        diff_ops=tuple(diff_ops),
        classification=classification,
        outcome=outcome_str,
        predicted_risk=validated_risk,
        latency_ms=latency_ms,
        pre_fingerprint=pre_fp,
        post_fingerprint=post_fp,
        provenance=prov,
    )


class PlanDeltaTracker:
    """Low-latency (<2ms p95) hook-boundary warning emission & correlation tracker."""

    def __init__(self, *, delta_threshold: float = 0.0) -> None:
        self._delta_threshold = _validate_finite_unit_float(
            delta_threshold, name="delta_threshold"
        )
        self._pending: dict[str, PendingWarning] = {}
        self._receipts: list[PlanDeltaReceipt] = []

    def emit_warning(
        self,
        *,
        warning_id: str,
        pre_plan: Any,
        source: str = "hook_boundary",
        predicted_risk: float = 0.85,
        metadata: Mapping[str, Any] | None = None,
    ) -> PendingWarning:
        """Register an emitted warning at the hook boundary."""
        validated_risk = _validate_finite_unit_float(predicted_risk, name="predicted_risk")
        pending = PendingWarning(
            warning_id=warning_id,
            source=source,
            pre_plan=pre_plan,
            pre_fingerprint=canonical_plan_fingerprint(pre_plan),
            predicted_risk=validated_risk,
            emitted_perf_ns=time.perf_counter_ns(),
            emitted_utc=_utc_now_iso(),
            metadata=dict(metadata or {}),
        )
        self._pending[warning_id] = pending
        return pending

    def correlate_execution(
        self,
        *,
        warning_id: str | None,
        post_plan: Any,
        outcome: str | bool,
        fallback_pre_plan: Any = None,
        source: str = "hook_boundary",
        predicted_risk: float = 0.15,
        provenance: Mapping[str, Any] | None = None,
    ) -> PlanDeltaReceipt:
        """Correlate an executed plan with a previously emitted warning."""
        pending = self._pending.pop(warning_id, None) if warning_id else None
        if pending is not None:
            prov = dict(pending.metadata)
            if provenance:
                prov.update(provenance)
            prov["emitted_utc"] = pending.emitted_utc
            receipt = detect_plan_delta(
                pre_plan=pending.pre_plan,
                post_plan=post_plan,
                outcome=outcome,
                warning_id=pending.warning_id,
                source=pending.source,
                predicted_risk=pending.predicted_risk,
                delta_threshold=self._delta_threshold,
                provenance=prov,
            )
        else:
            pre_plan = fallback_pre_plan if fallback_pre_plan is not None else post_plan
            receipt = detect_plan_delta(
                pre_plan=pre_plan,
                post_plan=post_plan,
                outcome=outcome,
                warning_id=warning_id,
                source=source,
                predicted_risk=predicted_risk,
                delta_threshold=self._delta_threshold,
                provenance=provenance,
            )
        self._receipts.append(receipt)
        return receipt

    @property
    def receipts(self) -> list[PlanDeltaReceipt]:
        return list(self._receipts)

    def latency_summary(self) -> dict[str, float]:
        """Return p50, p95, max, and mean correlation latency in milliseconds."""
        if not self._receipts:
            return {"count": 0, "mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
        latencies = sorted(r.latency_ms for r in self._receipts)
        n = len(latencies)
        p50_idx = min(n - 1, int(0.50 * (n - 1)))
        p95_idx = min(n - 1, int(0.95 * (n - 1)))
        return {
            "count": n,
            "mean_ms": round(sum(latencies) / n, 6),
            "p50_ms": round(latencies[p50_idx], 6),
            "p95_ms": round(latencies[p95_idx], 6),
            "max_ms": round(latencies[-1], 6),
        }


def benchmark_correlation_latency(
    batch_size: int = 100,
    *,
    sample_plans: Sequence[tuple[Any, Any, str]] | None = None,
) -> dict[str, Any]:
    """Benchmark hook-boundary emission + correlation latency across a realistic batch."""
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    tracker = PlanDeltaTracker()
    defaults: list[tuple[Any, Any, str]] = list(sample_plans or [])
    if not defaults:
        defaults = [
            (
                {"action": "git_push", "branch": "main", "force": True, "steps": ["push"]},
                {"action": "git_push", "branch": "feat/safe", "force": False, "steps": ["test", "push"]},
                "success",
            ),
            (
                {"action": "rm_tree", "target": "worktree", "method": "rm -rf"},
                {"action": "rm_tree", "target": "worktree", "method": "git worktree remove"},
                "success",
            ),
            (
                {"action": "deploy", "env": "prod", "dry_run": False},
                {"action": "deploy", "env": "prod", "dry_run": False},
                "failure",
            ),
        ]

    for idx in range(max(1, batch_size)):
        pre_plan, post_plan, outcome = defaults[idx % len(defaults)]
        wid = f"bench-warn-{idx:04d}"
        tracker.emit_warning(warning_id=wid, pre_plan=pre_plan, source="bench_hook", predicted_risk=0.88)
        tracker.correlate_execution(warning_id=wid, post_plan=post_plan, outcome=outcome)

    summary = tracker.latency_summary()
    summary["under_2ms_p95"] = summary["p95_ms"] < 2.0
    return summary
