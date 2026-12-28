"""Typed dataclass models for Fractalpus autopilot proprioception."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

SeverityHint = Literal["info", "warn", "critical"]


@dataclass
class ProbeSignal:
    """Single factual signal emitted by a System-0 proprioception probe."""

    probe: str
    severity_hint: str
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    affected_cids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe dictionary representation."""
        return {
            "probe": self.probe,
            "severity_hint": self.severity_hint,
            "summary": self.summary,
            "metrics": dict(self.metrics),
            "evidence": list(self.evidence),
            "affected_cids": list(self.affected_cids),
        }


@dataclass
class LatencyStats:
    """Percentile latency summary for a tracked Fractalpus operation."""

    operation: str
    count: int
    p50_ms: float
    p95_ms: float
    max_ms: float
    sample_window_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe dictionary representation."""
        return {
            "operation": self.operation,
            "count": self.count,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "max_ms": self.max_ms,
            "sample_window_sec": self.sample_window_sec,
        }


@dataclass
class HumanCorrectionCandidate:
    """Sanitized human/Founder message candidate for Layer-2 critic triage."""

    conversation_id: str
    role: str
    timestamp_utc: str
    excerpt_sanitized: str
    turn_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe dictionary representation."""
        return {
            "conversation_id": self.conversation_id,
            "role": self.role,
            "timestamp_utc": self.timestamp_utc,
            "excerpt_sanitized": self.excerpt_sanitized,
            "turn_index": self.turn_index,
        }


@dataclass
class ProprioceptionSnapshot:
    """Aggregate read-only snapshot produced by all System-0 probes."""

    timestamp_utc: str
    repo_root: str
    elapsed_ms: float
    signals: list[ProbeSignal] = field(default_factory=list)
    latencies: list[LatencyStats] = field(default_factory=list)
    human_correction_candidates: list[HumanCorrectionCandidate] = field(default_factory=list)
    founder_interventions_per_shift: int = 0
    raw_counts: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe dictionary representation."""
        return {
            "timestamp_utc": self.timestamp_utc,
            "repo_root": self.repo_root,
            "elapsed_ms": self.elapsed_ms,
            "signals": [s.to_dict() for s in self.signals],
            "latencies": [lat.to_dict() for lat in self.latencies],
            "human_correction_candidates": [
                c.to_dict() for c in self.human_correction_candidates
            ],
            "founder_interventions_per_shift": self.founder_interventions_per_shift,
            "raw_counts": dict(self.raw_counts),
        }


@dataclass
class CriticVerdict:
    """Structured verdict returned by the Layer-2 proprioception critic."""

    classification: str
    confidence: float
    root_cause: str
    corrective_action: str
    escaped_detections: list[str] = field(default_factory=list)
    model_receipts: list[dict[str, Any]] = field(default_factory=list)
    degraded_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe dictionary representation."""
        return {
            "classification": self.classification,
            "confidence": self.confidence,
            "root_cause": self.root_cause,
            "corrective_action": self.corrective_action,
            "escaped_detections": list(self.escaped_detections),
            "model_receipts": [dict(r) for r in self.model_receipts],
            "degraded_reason": self.degraded_reason,
        }


@dataclass
class ReflexActionReceipt:
    """Audit receipt emitted when a proprioception reflex executes."""

    action: str
    target: str
    status: str
    detail: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe dictionary representation."""
        return {
            "action": self.action,
            "target": self.target,
            "status": self.status,
            "detail": self.detail,
            "timestamp_utc": self.timestamp_utc,
        }
