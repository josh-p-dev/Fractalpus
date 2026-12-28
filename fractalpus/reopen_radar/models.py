"""Data models for the Fractalpus Reopen Radar (Graveyard of Impractical Ideas)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from typing import Any

DEFAULT_STORE_REL = ".ops/reopen_radar.jsonl"

VALID_STATUSES: frozenset[str] = frozenset(
    {"dormant", "reopened_for_trial", "retired", "dismissed"}
)
VALID_OPERATORS: frozenset[str] = frozenset(
    {"<", "<=", ">", ">=", "==", "!=", "contains"}
)
VALID_MATCH_MODES: frozenset[str] = frozenset({"all", "any"})


def utc_now_iso() -> str:
    """Return current UTC time as an ISO-8601 string with ``Z`` suffix."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _compare(actual: Any, operator: str, threshold: Any) -> bool:
    """Compare ``actual`` against ``threshold`` strictly (booleans != ints)."""
    if operator in {"<", "<=", ">", ">="}:
        if not (_is_number(actual) and _is_number(threshold)):
            return False
        a = float(actual)
        t = float(threshold)
        if operator == "<":
            return a < t
        if operator == "<=":
            return a <= t
        if operator == ">":
            return a > t
        return a >= t

    if operator == "==":
        if isinstance(actual, bool) or isinstance(threshold, bool):
            return isinstance(actual, bool) and isinstance(threshold, bool) and actual == threshold
        if _is_number(actual) and _is_number(threshold):
            return float(actual) == float(threshold)
        return actual == threshold

    if operator == "!=":
        if isinstance(actual, bool) or isinstance(threshold, bool):
            return not (
                isinstance(actual, bool) and isinstance(threshold, bool) and actual == threshold
            )
        if _is_number(actual) and _is_number(threshold):
            return float(actual) != float(threshold)
        return actual != threshold

    if operator == "contains":
        if isinstance(actual, str):
            return str(threshold) in actual
        if isinstance(actual, (list, tuple, set, frozenset)):
            return threshold in actual
        return False

    return False


def make_receipt_id(hypothesis_id: str, evaluated_at_utc: str, salt: str = "") -> str:
    """Deterministic short receipt identifier."""
    raw = f"{hypothesis_id}|{evaluated_at_utc}|{salt}".encode("utf-8")
    return f"rr-{hashlib.sha256(raw).hexdigest()[:12]}"


@dataclass(frozen=True)
class TriggerCondition:
    """Quantitative or capability threshold that reopens a dormant hypothesis."""

    metric_key: str
    operator: str
    threshold: Any
    unit: str = ""
    description: str = ""

    def __post_init__(self) -> None:
        key = str(self.metric_key).strip()
        if not key:
            raise ValueError("TriggerCondition.metric_key must be non-empty.")
        op = str(self.operator).strip()
        if op not in VALID_OPERATORS:
            raise ValueError(
                f"Invalid operator {op!r}; expected one of {sorted(VALID_OPERATORS)}."
            )
        object.__setattr__(self, "metric_key", key)
        object.__setattr__(self, "operator", op)

    def evaluate(self, metrics: dict[str, Any]) -> tuple[bool, Any]:
        """Evaluate this condition against a telemetry snapshot.

        Returns ``(matched, actual_value)``. Missing metrics fail closed as
        ``(False, None)``.
        """
        if self.metric_key not in metrics:
            return False, None
        actual = metrics[self.metric_key]
        if actual is None:
            return False, None
        return _compare(actual, self.operator, self.threshold), actual

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_key": self.metric_key,
            "operator": self.operator,
            "threshold": self.threshold,
            "unit": self.unit,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TriggerCondition:
        return cls(
            metric_key=str(data["metric_key"]),
            operator=str(data["operator"]),
            threshold=data["threshold"],
            unit=str(data.get("unit", "")),
            description=str(data.get("description", "")),
        )


@dataclass(frozen=True)
class TriggerReceipt:
    """Verifiable audit receipt created when a hypothesis transitions state."""

    receipt_id: str
    hypothesis_id: str
    evaluated_at_utc: str
    matched_conditions: tuple[dict[str, Any], ...]
    telemetry_snapshot: dict[str, Any]
    source_paths: tuple[str, ...]
    previous_status: str
    new_status: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "hypothesis_id": self.hypothesis_id,
            "evaluated_at_utc": self.evaluated_at_utc,
            "matched_conditions": list(self.matched_conditions),
            "telemetry_snapshot": dict(self.telemetry_snapshot),
            "source_paths": list(self.source_paths),
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TriggerReceipt:
        return cls(
            receipt_id=str(data["receipt_id"]),
            hypothesis_id=str(data["hypothesis_id"]),
            evaluated_at_utc=str(data["evaluated_at_utc"]),
            matched_conditions=tuple(data.get("matched_conditions") or ()),
            telemetry_snapshot=dict(data.get("telemetry_snapshot") or {}),
            source_paths=tuple(str(p) for p in (data.get("source_paths") or ())),
            previous_status=str(data.get("previous_status", "dormant")),
            new_status=str(data.get("new_status", "reopened_for_trial")),
            summary=str(data.get("summary", "")),
        )


@dataclass(frozen=True)
class WavePlanningAlert:
    """Structured alert surfaced to wave planners when a trigger fires."""

    alert_id: str
    hypothesis_id: str
    title: str
    severity: str
    recommended_action: str
    matched_conditions: tuple[dict[str, Any], ...]
    receipt_id: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "hypothesis_id": self.hypothesis_id,
            "title": self.title,
            "severity": self.severity,
            "recommended_action": self.recommended_action,
            "matched_conditions": list(self.matched_conditions),
            "receipt_id": self.receipt_id,
            "created_at_utc": self.created_at_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WavePlanningAlert:
        return cls(
            alert_id=str(data["alert_id"]),
            hypothesis_id=str(data["hypothesis_id"]),
            title=str(data.get("title", "")),
            severity=str(data.get("severity", "opportunity")),
            recommended_action=str(data.get("recommended_action", "")),
            matched_conditions=tuple(data.get("matched_conditions") or ()),
            receipt_id=str(data.get("receipt_id", "")),
            created_at_utc=str(data.get("created_at_utc", "")),
        )


@dataclass
class RadarHypothesis:
    """A deferred/previously-impractical hypothesis with quantitative reopen triggers."""

    hypothesis_id: str
    title: str
    description: str = ""
    status: str = "dormant"
    conditions: tuple[TriggerCondition, ...] = ()
    match_mode: str = "all"
    tags: tuple[str, ...] = ()
    affected_globs: tuple[str, ...] = ()
    reason_deferred: str = ""
    proposed_wave_action: str = ""
    created_at_utc: str = ""
    updated_at_utc: str = ""
    reopened_at_utc: str | None = None
    expiry_utc: str | None = None
    last_receipt_id: str | None = None
    last_evaluation: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        hid = str(self.hypothesis_id).strip()
        if not hid:
            raise ValueError("RadarHypothesis.hypothesis_id must be non-empty.")
        self.hypothesis_id = hid
        if self.status not in VALID_STATUSES:
            raise ValueError(
                f"Invalid status {self.status!r}; expected one of {sorted(VALID_STATUSES)}."
            )
        if self.match_mode not in VALID_MATCH_MODES:
            raise ValueError(
                f"Invalid match_mode {self.match_mode!r}; expected one of {sorted(VALID_MATCH_MODES)}."
            )
        now = utc_now_iso()
        if not self.created_at_utc:
            self.created_at_utc = now
        if not self.updated_at_utc:
            self.updated_at_utc = self.created_at_utc

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "decision_id": self.hypothesis_id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "conditions": [c.to_dict() for c in self.conditions],
            "match_mode": self.match_mode,
            "tags": list(self.tags),
            "affected_globs": list(self.affected_globs),
            "reason_deferred": self.reason_deferred,
            "proposed_wave_action": self.proposed_wave_action,
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "reopened_at_utc": self.reopened_at_utc,
            "expiry_utc": self.expiry_utc,
            "last_receipt_id": self.last_receipt_id,
            "last_evaluation": dict(self.last_evaluation) if self.last_evaluation else None,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RadarHypothesis:
        raw_conditions = data.get("conditions") or ()
        conditions = tuple(
            c if isinstance(c, TriggerCondition) else TriggerCondition.from_dict(c)
            for c in raw_conditions
        )
        hid = data.get("hypothesis_id") or data.get("decision_id")
        if not hid:
            raise ValueError("Missing hypothesis_id/decision_id.")
        return cls(
            hypothesis_id=str(hid),
            title=str(data.get("title") or hid),
            description=str(data.get("description", "")),
            status=str(data.get("status", "dormant")),
            conditions=conditions,
            match_mode=str(data.get("match_mode", "all")),
            tags=tuple(str(t) for t in (data.get("tags") or ())),
            affected_globs=tuple(str(g) for g in (data.get("affected_globs") or ())),
            reason_deferred=str(data.get("reason_deferred", "")),
            proposed_wave_action=str(data.get("proposed_wave_action", "")),
            created_at_utc=str(data.get("created_at_utc", "")),
            updated_at_utc=str(data.get("updated_at_utc", "")),
            reopened_at_utc=data.get("reopened_at_utc"),
            expiry_utc=data.get("expiry_utc"),
            last_receipt_id=data.get("last_receipt_id"),
            last_evaluation=dict(data["last_evaluation"])
            if isinstance(data.get("last_evaluation"), dict)
            else None,
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class EvaluationReport:
    """Result of an autonomic trigger evaluation pass."""

    evaluated_at_utc: str
    store_path: str
    total_hypotheses: int
    dormant_checked: int
    reopened_count: int
    reopened_ids: tuple[str, ...]
    receipts: tuple[TriggerReceipt, ...]
    alerts: tuple[WavePlanningAlert, ...]
    telemetry_keys: tuple[str, ...]
    telemetry_sources: tuple[str, ...]
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at_utc": self.evaluated_at_utc,
            "store_path": self.store_path,
            "total_hypotheses": self.total_hypotheses,
            "dormant_checked": self.dormant_checked,
            "reopened_count": self.reopened_count,
            "reopened_ids": list(self.reopened_ids),
            "receipts": [r.to_dict() for r in self.receipts],
            "alerts": [a.to_dict() for a in self.alerts],
            "telemetry_keys": list(self.telemetry_keys),
            "telemetry_sources": list(self.telemetry_sources),
            "dry_run": self.dry_run,
        }


__all__ = [
    "DEFAULT_STORE_REL",
    "VALID_MATCH_MODES",
    "VALID_OPERATORS",
    "VALID_STATUSES",
    "EvaluationReport",
    "RadarHypothesis",
    "TriggerCondition",
    "TriggerReceipt",
    "WavePlanningAlert",
    "make_receipt_id",
    "utc_now_iso",
]
