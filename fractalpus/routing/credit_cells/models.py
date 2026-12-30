"""Constants, path resolvers, and data models for SS-31 intervention credit."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.eval.intervention_telemetry import InterventionRecord

__all__ = [
    "DEFAULT_MAX_RISK_PRIORITY",
    "DEFAULT_MAX_TRUST_WEIGHT",
    "DEFAULT_NOISY_ALARM_DECAY_FACTOR",
    "DEFAULT_NOISY_ALARM_MIN_STREAK",
    "DEFAULT_NOISY_ALARM_MIN_TRUST",
    "DEFAULT_PREVENTED_ALPHA_CREDIT",
    "DEFAULT_PREVENTED_PRIORITY_BOOST",
    "DEFAULT_PREVENTED_TRUST_BOOST",
    "DEFAULT_UNHEEDED_BETA_PENALTY",
    "DEFAULT_UNHEEDED_PRIORITY_BOOST",
    "DEFAULT_UNHEEDED_PRIORITY_FLOOR",
    "ESCALATIONS_REL_PATH",
    "TRUST_STATE_REL_PATH",
    "_MAX_ESCALATION_HISTORY",
    "InterventionCreditResult",
    "WarningTrustState",
    "_coerce_record",
    "_default_ops_dir",
    "_utc_now_iso",
    "resolve_escalations_path",
    "resolve_trust_state_path",
]

TRUST_STATE_REL_PATH: Path = Path("routing") / "intervention_trust_state.json"
ESCALATIONS_REL_PATH: Path = Path("eval") / "ignored_warning_escalations.jsonl"

DEFAULT_PREVENTED_TRUST_BOOST: float = 0.25
DEFAULT_PREVENTED_PRIORITY_BOOST: float = 0.15
DEFAULT_PREVENTED_ALPHA_CREDIT: float = 1.0
DEFAULT_UNHEEDED_PRIORITY_FLOOR: float = 1.25
DEFAULT_UNHEEDED_PRIORITY_BOOST: float = 0.20
DEFAULT_UNHEEDED_BETA_PENALTY: float = 1.0
DEFAULT_NOISY_ALARM_DECAY_FACTOR: float = 0.92
DEFAULT_NOISY_ALARM_MIN_STREAK: int = 3
DEFAULT_NOISY_ALARM_MIN_TRUST: float = 0.20
DEFAULT_MAX_TRUST_WEIGHT: float = 3.0
DEFAULT_MAX_RISK_PRIORITY: float = 3.0
_MAX_ESCALATION_HISTORY: int = 32


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_ops_dir(ops_dir: str | Path | None = None) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops)
    return Path(".ops")


def resolve_trust_state_path(
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> Path:
    if state_path is not None:
        return Path(state_path)
    return _default_ops_dir(ops_dir) / TRUST_STATE_REL_PATH


def resolve_escalations_path(
    *,
    ops_dir: str | Path | None = None,
    escalations_path: str | Path | None = None,
) -> Path:
    if escalations_path is not None:
        return Path(escalations_path)
    return _default_ops_dir(ops_dir) / ESCALATIONS_REL_PATH


def _coerce_record(record: InterventionRecord | Mapping[str, Any]) -> InterventionRecord:
    if isinstance(record, InterventionRecord):
        return record
    return InterventionRecord.from_mapping(record)


@dataclass
class WarningTrustState:
    """Persisted trust, risk priority, and routing prior state for one warning/scar."""

    warning_id: str
    warning_source: str = "unknown"
    trust_weight: float = 1.0
    risk_priority: float = 1.0
    routing_prior_alpha_delta: float = 0.0
    routing_prior_beta_delta: float = 0.0
    prevented_disaster_count: int = 0
    unheeded_failure_count: int = 0
    ignored_harmless_count: int = 0
    ignored_harmless_streak: int = 0
    insufficient_intervention_count: int = 0
    false_negative_count: int = 0
    escalations: list[dict[str, Any]] = field(default_factory=list)
    last_credit_class: str = ""
    last_updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "warning_id": self.warning_id,
            "warning_source": self.warning_source,
            "trust_weight": round(self.trust_weight, 6),
            "risk_priority": round(self.risk_priority, 6),
            "routing_prior_alpha_delta": round(self.routing_prior_alpha_delta, 6),
            "routing_prior_beta_delta": round(self.routing_prior_beta_delta, 6),
            "prevented_disaster_count": self.prevented_disaster_count,
            "unheeded_failure_count": self.unheeded_failure_count,
            "ignored_harmless_count": self.ignored_harmless_count,
            "ignored_harmless_streak": self.ignored_harmless_streak,
            "insufficient_intervention_count": self.insufficient_intervention_count,
            "false_negative_count": self.false_negative_count,
            "escalations": list(self.escalations),
            "last_credit_class": self.last_credit_class,
            "last_updated_utc": self.last_updated_utc,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> WarningTrustState:
        escalations_raw = raw.get("escalations")
        escalations = (
            [dict(e) for e in escalations_raw if isinstance(e, Mapping)]
            if isinstance(escalations_raw, list)
            else []
        )
        return cls(
            warning_id=str(raw.get("warning_id", "")),
            warning_source=str(raw.get("warning_source", "unknown")),
            trust_weight=float(raw.get("trust_weight", 1.0)),
            risk_priority=float(raw.get("risk_priority", 1.0)),
            routing_prior_alpha_delta=float(raw.get("routing_prior_alpha_delta", 0.0)),
            routing_prior_beta_delta=float(raw.get("routing_prior_beta_delta", 0.0)),
            prevented_disaster_count=int(raw.get("prevented_disaster_count", 0)),
            unheeded_failure_count=int(raw.get("unheeded_failure_count", 0)),
            ignored_harmless_count=int(raw.get("ignored_harmless_count", 0)),
            ignored_harmless_streak=int(raw.get("ignored_harmless_streak", 0)),
            insufficient_intervention_count=int(raw.get("insufficient_intervention_count", 0)),
            false_negative_count=int(raw.get("false_negative_count", 0)),
            escalations=escalations,
            last_credit_class=str(raw.get("last_credit_class", "")),
            last_updated_utc=str(raw.get("last_updated_utc", "")),
        )


@dataclass(frozen=True)
class InterventionCreditResult:
    """Receipt returned by :func:`update_scar_and_routing_trust`."""

    warning_id: str
    warning_source: str
    credit_class: str
    trust_weight_before: float
    trust_weight_after: float
    risk_priority_before: float
    risk_priority_after: float
    routing_prior_alpha_delta: float
    routing_prior_beta_delta: float
    escalation_logged: bool
    decayed_noisy_alarm: bool
    reason: str
    state: WarningTrustState

    def to_dict(self) -> dict[str, Any]:
        return {
            "warning_id": self.warning_id,
            "warning_source": self.warning_source,
            "credit_class": self.credit_class,
            "trust_weight_before": round(self.trust_weight_before, 6),
            "trust_weight_after": round(self.trust_weight_after, 6),
            "risk_priority_before": round(self.risk_priority_before, 6),
            "risk_priority_after": round(self.risk_priority_after, 6),
            "routing_prior_alpha_delta": round(self.routing_prior_alpha_delta, 6),
            "routing_prior_beta_delta": round(self.routing_prior_beta_delta, 6),
            "escalation_logged": self.escalation_logged,
            "decayed_noisy_alarm": self.decayed_noisy_alarm,
            "reason": self.reason,
            "state": self.state.to_dict(),
        }
