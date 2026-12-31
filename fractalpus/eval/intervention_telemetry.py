"""Structured SS-31 intervention telemetry (atomic JSONL emit, query, metrics).

Separates ``predictive_accuracy`` (computed strictly on unintervened runs) from
``intervention_effectiveness`` (computed on intervened warnings) so a scar or
warning that causes an agent to change course and succeed is NEVER misclassified
as a false positive.

Reuses :func:`fractalpus.eval.consequential_perturbation.score_intervention_outcome`
directly with zero duplicated classification math.
"""

from __future__ import annotations

import json
import math
import os
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.calibration.intervention_metrics import compute_dual_axis_calibration
from fractalpus.eval.consequential_perturbation import score_intervention_outcome
from fractalpus.eval.memory_intervention_credit import MemoryInterventionCreditUpdater
from fractalpus.eval.plan_delta_detector import classify_intervention, detect_plan_delta

__all__ = [
    "DEFAULT_HIGH_RISK_PROB",
    "DEFAULT_LOW_RISK_PROB",
    "INTERVENTIONS_REL_PATH",
    "SCHEMA_VERSION",
    "InterventionMetrics",
    "InterventionRecord",
    "compute_intervention_metrics",
    "evaluate_intervention_record",
    "query_interventions",
    "record_intervention",
    "record_plan_delta_intervention",
    "resolve_interventions_path",
    "update_memory_credit_from_records",
]

SCHEMA_VERSION: str = "InterventionRecordV1"
INTERVENTIONS_REL_PATH: Path = Path("eval") / "interventions.jsonl"
DEFAULT_HIGH_RISK_PROB: float = 0.85
DEFAULT_LOW_RISK_PROB: float = 0.15

_APPEND_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_finite_risk(value: Any, *, name: str = "predicted_risk") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    risk = float(value)
    if not math.isfinite(risk):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return risk


def _clamp_risk(value: Any) -> float:
    risk = _require_finite_risk(value)
    if risk < 0.0:
        return 0.0
    if risk > 1.0:
        return 1.0
    return risk


def _default_ops_dir(ops_dir: str | Path | None = None) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops)
    return Path(".ops")


def resolve_interventions_path(
    *,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
) -> Path:
    """Resolve the JSONL ledger path for SS-31 intervention telemetry."""
    if ledger_path is not None:
        return Path(ledger_path)
    return _default_ops_dir(ops_dir) / INTERVENTIONS_REL_PATH


@dataclass(frozen=True)
class InterventionRecord:
    """Single SS-31 intervention telemetry record."""

    warning_id: str
    warning_source: str
    warning_issued: bool
    plan_delta_detected: bool
    outcome: str
    timestamp_utc: str
    lane_cid: str
    predicted_risk: float
    credit_class: str
    high_risk: bool
    should_penalize_predictor: bool
    intervention_effective: bool | None
    context: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "warning_id": self.warning_id,
            "warning_source": self.warning_source,
            "warning_issued": self.warning_issued,
            "plan_delta_detected": self.plan_delta_detected,
            "outcome": self.outcome,
            "timestamp_utc": self.timestamp_utc,
            "lane_cid": self.lane_cid,
            "predicted_risk": round(self.predicted_risk, 6),
            "credit_class": self.credit_class,
            "high_risk": self.high_risk,
            "should_penalize_predictor": self.should_penalize_predictor,
            "intervention_effective": self.intervention_effective,
            "context": dict(self.context),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> InterventionRecord:
        if not isinstance(raw, Mapping):
            raise TypeError(
                f"InterventionRecord.from_mapping expects a Mapping, got {type(raw).__name__}"
            )
        warning_issued = bool(raw.get("warning_issued", False))
        plan_delta_detected = bool(raw.get("plan_delta_detected", False))
        outcome = str(raw.get("outcome", "")).strip().lower()
        raw_risk = raw.get("predicted_risk")
        predicted_risk = _clamp_risk(
            _require_finite_risk(raw_risk)
            if raw_risk is not None
            else (DEFAULT_HIGH_RISK_PROB if warning_issued else DEFAULT_LOW_RISK_PROB)
        )
        scored = score_intervention_outcome(
            predicted_risk=predicted_risk,
            intervention_taken=bool(warning_issued and plan_delta_detected),
            final_outcome=outcome,
        )
        ctx = raw.get("context")
        if ctx is not None and not isinstance(ctx, Mapping):
            raise TypeError(
                f"context must be a Mapping or None, got {type(ctx).__name__}"
            )
        context = dict(ctx) if ctx is not None else {}
        return cls(
            warning_id=str(raw.get("warning_id", "")),
            warning_source=str(raw.get("warning_source", "unknown")),
            warning_issued=warning_issued,
            plan_delta_detected=plan_delta_detected,
            outcome=str(scored["final_outcome"]),
            timestamp_utc=str(raw.get("timestamp_utc") or _utc_now_iso()),
            lane_cid=str(raw.get("lane_cid", "")),
            predicted_risk=float(scored["predicted_risk"]),
            credit_class=str(scored["credit_class"]),
            high_risk=bool(scored["high_risk"]),
            should_penalize_predictor=bool(scored["should_penalize_predictor"]),
            intervention_effective=scored["intervention_effective"],
            context=context,
            schema_version=str(raw.get("schema_version") or SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class InterventionMetrics:
    """Separated predictive-accuracy and intervention-effectiveness metrics."""

    total_records: int
    warnings_issued: int
    interventions_taken: int
    prevented_disasters: int
    true_positives_unheeded: int
    true_positives_insufficient: int
    false_positives_no_intervention: int
    true_negatives: int
    false_negatives: int
    precautionary_successes: int
    missed_risk_with_failed_intervention: int
    predictive_accuracy: float | None
    predictive_denominator: int
    false_positive_rate_unintervened: float | None
    intervention_effectiveness: float | None
    intervention_denominator: int
    credit_class_counts: dict[str, int]
    by_warning_source: dict[str, dict[str, Any]]
    dual_axis_calibration: dict[str, Any] | None = None
    memory_credit: dict[str, dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "total_records": self.total_records,
            "warnings_issued": self.warnings_issued,
            "interventions_taken": self.interventions_taken,
            "prevented_disasters": self.prevented_disasters,
            "true_positives_unheeded": self.true_positives_unheeded,
            "true_positives_insufficient": self.true_positives_insufficient,
            "false_positives_no_intervention": self.false_positives_no_intervention,
            "true_negatives": self.true_negatives,
            "false_negatives": self.false_negatives,
            "precautionary_successes": self.precautionary_successes,
            "missed_risk_with_failed_intervention": self.missed_risk_with_failed_intervention,
            "predictive_accuracy": (
                round(self.predictive_accuracy, 6)
                if self.predictive_accuracy is not None
                else None
            ),
            "predictive_denominator": self.predictive_denominator,
            "false_positive_rate_unintervened": (
                round(self.false_positive_rate_unintervened, 6)
                if self.false_positive_rate_unintervened is not None
                else None
            ),
            "intervention_effectiveness": (
                round(self.intervention_effectiveness, 6)
                if self.intervention_effectiveness is not None
                else None
            ),
            "intervention_denominator": self.intervention_denominator,
            "credit_class_counts": dict(self.credit_class_counts),
            "by_warning_source": {k: dict(v) for k, v in self.by_warning_source.items()},
        }
        if self.dual_axis_calibration is not None:
            payload["dual_axis_calibration"] = dict(self.dual_axis_calibration)
        if self.memory_credit is not None:
            payload["memory_credit"] = {k: dict(v) for k, v in self.memory_credit.items()}
        return payload


def evaluate_intervention_record(
    *,
    warning_issued: bool,
    plan_delta_detected: bool,
    outcome: str,
    predicted_risk: float | None = None,
) -> dict[str, Any]:
    """Score an intervention outcome by delegating directly to SS-31 math."""
    risk = _clamp_risk(
        _require_finite_risk(predicted_risk)
        if predicted_risk is not None
        else (DEFAULT_HIGH_RISK_PROB if warning_issued else DEFAULT_LOW_RISK_PROB)
    )
    intervention_taken = bool(warning_issued and plan_delta_detected)
    return score_intervention_outcome(
        predicted_risk=risk,
        intervention_taken=intervention_taken,
        final_outcome=outcome,
    )


def _atomic_append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    with _APPEND_LOCK:
        fd = os.open(str(path), flags, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)


def record_intervention(
    *,
    warning_id: str,
    warning_source: str,
    warning_issued: bool,
    plan_delta_detected: bool,
    outcome: str,
    lane_cid: str,
    timestamp_utc: str | None = None,
    predicted_risk: float | None = None,
    context: Mapping[str, Any] | None = None,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
) -> InterventionRecord:
    """Evaluate and atomically append an SS-31 intervention record to JSONL."""
    if predicted_risk is not None:
        _require_finite_risk(predicted_risk)
    if context is not None and not isinstance(context, Mapping):
        raise TypeError(f"context must be a Mapping or None, got {type(context).__name__}")
    scored = evaluate_intervention_record(
        warning_issued=warning_issued,
        plan_delta_detected=plan_delta_detected,
        outcome=outcome,
        predicted_risk=predicted_risk,
    )
    record = InterventionRecord(
        warning_id=str(warning_id),
        warning_source=str(warning_source).strip() or "unknown",
        warning_issued=bool(warning_issued),
        plan_delta_detected=bool(plan_delta_detected),
        outcome=str(scored["final_outcome"]),
        timestamp_utc=str(timestamp_utc or _utc_now_iso()),
        lane_cid=str(lane_cid),
        predicted_risk=float(scored["predicted_risk"]),
        credit_class=str(scored["credit_class"]),
        high_risk=bool(scored["high_risk"]),
        should_penalize_predictor=bool(scored["should_penalize_predictor"]),
        intervention_effective=scored["intervention_effective"],
        context=dict(context) if context is not None else {},
    )
    target = resolve_interventions_path(ops_dir=ops_dir, ledger_path=ledger_path)
    _atomic_append_jsonl(target, record.to_dict())
    return record


def record_plan_delta_intervention(
    *,
    warning_id: str | None,
    warning_source: str,
    pre_plan: Any,
    post_plan: Any,
    outcome: str | bool,
    lane_cid: str,
    predicted_risk: float | None = None,
    delta_threshold: float = 0.0,
    timestamp_utc: str | None = None,
    context: Mapping[str, Any] | None = None,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
) -> InterventionRecord:
    """Detect behavioral plan delta and atomically record the resulting intervention."""
    _require_finite_risk(delta_threshold, name="delta_threshold")
    if context is not None and not isinstance(context, Mapping):
        raise TypeError(f"context must be a Mapping or None, got {type(context).__name__}")
    resolved_risk = (
        _clamp_risk(_require_finite_risk(predicted_risk))
        if predicted_risk is not None
        else (DEFAULT_HIGH_RISK_PROB if warning_id else DEFAULT_LOW_RISK_PROB)
    )
    receipt = detect_plan_delta(
        pre_plan=pre_plan,
        post_plan=post_plan,
        outcome=outcome,
        warning_id=warning_id,
        source=warning_source,
        predicted_risk=resolved_risk,
        delta_threshold=delta_threshold,
        provenance=context,
    )
    merged_context = dict(context) if context is not None else {}
    merged_context.update(
        {
            "plan_delta_classification": receipt.classification,
            "plan_delta_score": receipt.plan_delta_score,
            "changed_fields": list(receipt.changed_fields),
            "pre_fingerprint": receipt.pre_fingerprint,
            "post_fingerprint": receipt.post_fingerprint,
            "detection_latency_ms": round(receipt.latency_ms, 6),
        }
    )
    return record_intervention(
        warning_id=str(receipt.warning_id or ""),
        warning_source=receipt.source,
        warning_issued=receipt.warning_emitted,
        plan_delta_detected=receipt.plan_delta_detected,
        outcome=receipt.outcome,
        lane_cid=lane_cid,
        timestamp_utc=timestamp_utc,
        predicted_risk=receipt.predicted_risk,
        context=merged_context,
        ops_dir=ops_dir,
        ledger_path=ledger_path,
    )


def _load_records_from_path(path: Path) -> list[InterventionRecord]:
    if not path.is_file():
        return []
    records: list[InterventionRecord] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Malformed intervention telemetry line {line_no} in {path}: {exc}"
                ) from exc
            if not isinstance(raw, Mapping):
                raise TypeError(
                    f"Malformed intervention telemetry line {line_no} in {path}: "
                    f"expected JSON object, got {type(raw).__name__}"
                )
            records.append(InterventionRecord.from_mapping(raw))
    return records


def query_interventions(
    *,
    warning_id: str | None = None,
    warning_source: str | None = None,
    lane_cid: str | None = None,
    warning_issued: bool | None = None,
    plan_delta_detected: bool | None = None,
    credit_class: str | None = None,
    since_utc: str | None = None,
    limit: int | None = None,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
) -> list[InterventionRecord]:
    """Query intervention telemetry records from the JSONL ledger."""
    target = resolve_interventions_path(ops_dir=ops_dir, ledger_path=ledger_path)
    rows = _load_records_from_path(target)
    matched: list[InterventionRecord] = []
    for rec in rows:
        if warning_id is not None and rec.warning_id != warning_id:
            continue
        if warning_source is not None and rec.warning_source != warning_source:
            continue
        if lane_cid is not None and rec.lane_cid != lane_cid:
            continue
        if warning_issued is not None and rec.warning_issued is not warning_issued:
            continue
        if plan_delta_detected is not None and rec.plan_delta_detected is not plan_delta_detected:
            continue
        if credit_class is not None and rec.credit_class != credit_class:
            continue
        if since_utc is not None and rec.timestamp_utc < since_utc:
            continue
        matched.append(rec)
    if limit is not None and limit >= 0:
        return matched[-limit:] if limit > 0 else []
    return matched


def _coerce_record(item: InterventionRecord | Mapping[str, Any]) -> InterventionRecord:
    if isinstance(item, InterventionRecord):
        return item
    if isinstance(item, Mapping):
        return InterventionRecord.from_mapping(item)
    raise TypeError(
        f"Expected InterventionRecord or Mapping, got {type(item).__name__}"
    )


def _compute_bucket_metrics(records: Sequence[InterventionRecord]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    warnings_issued = 0
    interventions_taken = 0
    for rec in records:
        counts[rec.credit_class] = counts.get(rec.credit_class, 0) + 1
        if rec.warning_issued:
            warnings_issued += 1
        if rec.warning_issued and rec.plan_delta_detected:
            interventions_taken += 1

    prevented = counts.get("prevented_failure_positive_intervention", 0)
    tp_unheeded = counts.get("true_positive_unheeded_warning", 0)
    tp_insufficient = counts.get("true_positive_insufficient_intervention", 0)
    fp_no_int = counts.get("false_positive_no_intervention", 0)
    tn = counts.get("true_negative_clean_run", 0)
    fn = counts.get("false_negative_missed_risk", 0)
    precautionary = counts.get("precautionary_intervention_success", 0)
    missed_failed_int = counts.get("missed_risk_with_failed_intervention", 0)

    # Predictive accuracy is evaluated ONLY over unintervened trajectories where
    # the predictor's forecast can be observed without plan-change confounding.
    pred_denom = tp_unheeded + tn + fp_no_int + fn
    predictive_accuracy = (tp_unheeded + tn) / pred_denom if pred_denom > 0 else None

    unint_neg_denom = fp_no_int + tn
    fpr_unintervened = fp_no_int / unint_neg_denom if unint_neg_denom > 0 else None

    # Intervention effectiveness measures high-risk warnings where a course change occurred.
    int_denom = prevented + tp_insufficient
    intervention_effectiveness = prevented / int_denom if int_denom > 0 else None

    return {
        "total_records": len(records),
        "warnings_issued": warnings_issued,
        "interventions_taken": interventions_taken,
        "prevented_disasters": prevented,
        "true_positives_unheeded": tp_unheeded,
        "true_positives_insufficient": tp_insufficient,
        "false_positives_no_intervention": fp_no_int,
        "true_negatives": tn,
        "false_negatives": fn,
        "precautionary_successes": precautionary,
        "missed_risk_with_failed_intervention": missed_failed_int,
        "predictive_accuracy": predictive_accuracy,
        "predictive_denominator": pred_denom,
        "false_positive_rate_unintervened": fpr_unintervened,
        "intervention_effectiveness": intervention_effectiveness,
        "intervention_denominator": int_denom,
        "credit_class_counts": counts,
    }


def _record_to_plan_delta_mapping(rec: InterventionRecord) -> dict[str, Any]:
    return {
        "warning_id": rec.warning_id,
        "source": rec.warning_source,
        "classification": classify_intervention(
            warning_emitted=rec.warning_issued,
            plan_delta_detected=rec.plan_delta_detected,
            outcome=rec.outcome,
        ),
        "predicted_risk": rec.predicted_risk,
        "outcome": rec.outcome,
    }


def update_memory_credit_from_records(
    records: Iterable[InterventionRecord | Mapping[str, Any]],
    *,
    credit_updater: MemoryInterventionCreditUpdater | None = None,
    baseline_failure_risk: float = 0.70,
) -> dict[str, dict[str, Any]]:
    """Update per-source memory-cone trust states from intervention records."""
    validated_baseline = _require_finite_risk(
        baseline_failure_risk, name="baseline_failure_risk"
    )
    if not (0.0 <= validated_baseline <= 1.0):
        raise ValueError(
            f"baseline_failure_risk must be in [0.0, 1.0], got {validated_baseline!r}"
        )
    updater = credit_updater if credit_updater is not None else MemoryInterventionCreditUpdater()
    for item in records:
        rec = _coerce_record(item)
        updater.update(
            _record_to_plan_delta_mapping(rec),
            source_id=rec.warning_source,
            baseline_failure_risk=validated_baseline,
        )
    return updater.snapshot()


def compute_intervention_metrics(
    records: Iterable[InterventionRecord | Mapping[str, Any]] | None = None,
    *,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    credit_updater: MemoryInterventionCreditUpdater | None = None,
) -> InterventionMetrics:
    """Compute separated ``predictive_accuracy`` vs. ``intervention_effectiveness`` metrics."""
    if records is None:
        loaded = query_interventions(ops_dir=ops_dir, ledger_path=ledger_path)
    else:
        loaded = [_coerce_record(item) for item in records]

    overall = _compute_bucket_metrics(loaded)
    grouped: dict[str, list[InterventionRecord]] = {}
    for rec in loaded:
        grouped.setdefault(rec.warning_source, []).append(rec)
    by_source = {
        src: _compute_bucket_metrics(bucket)
        for src, bucket in sorted(grouped.items())
    }
    delta_rows = [_record_to_plan_delta_mapping(rec) for rec in loaded]
    dual_axis_calibration = compute_dual_axis_calibration(delta_rows)
    memory_credit = update_memory_credit_from_records(loaded, credit_updater=credit_updater)

    return InterventionMetrics(
        total_records=overall["total_records"],
        warnings_issued=overall["warnings_issued"],
        interventions_taken=overall["interventions_taken"],
        prevented_disasters=overall["prevented_disasters"],
        true_positives_unheeded=overall["true_positives_unheeded"],
        true_positives_insufficient=overall["true_positives_insufficient"],
        false_positives_no_intervention=overall["false_positives_no_intervention"],
        true_negatives=overall["true_negatives"],
        false_negatives=overall["false_negatives"],
        precautionary_successes=overall["precautionary_successes"],
        missed_risk_with_failed_intervention=overall["missed_risk_with_failed_intervention"],
        predictive_accuracy=overall["predictive_accuracy"],
        predictive_denominator=overall["predictive_denominator"],
        false_positive_rate_unintervened=overall["false_positive_rate_unintervened"],
        intervention_effectiveness=overall["intervention_effectiveness"],
        intervention_denominator=overall["intervention_denominator"],
        credit_class_counts=overall["credit_class_counts"],
        by_warning_source=by_source,
        dual_axis_calibration=dual_axis_calibration,
        memory_credit=memory_credit,
    )
