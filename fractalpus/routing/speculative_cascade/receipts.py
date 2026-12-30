"""Typed, frozen, JSON-serializable receipts for the speculative execution cascade."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

SUBSTRATE_BLOOD_S0 = "blood_s0"
SUBSTRATE_JEV_S1 = "jev_s1"
SUBSTRATE_DEEPSEEK_S2A = "deepseek_s2a"
SUBSTRATE_GEMINI_S2B = "gemini_s2b"

ALL_SUBSTRATES: tuple[str, ...] = (
    SUBSTRATE_BLOOD_S0,
    SUBSTRATE_JEV_S1,
    SUBSTRATE_DEEPSEEK_S2A,
    SUBSTRATE_GEMINI_S2B,
)

SUBSTRATE_RANK: dict[str, int] = {
    SUBSTRATE_BLOOD_S0: 0,
    SUBSTRATE_JEV_S1: 1,
    SUBSTRATE_DEEPSEEK_S2A: 2,
    SUBSTRATE_GEMINI_S2B: 3,
}

RISK_TIERS: tuple[str, ...] = ("low", "medium", "high", "critical")

HOP_OUTCOMES: tuple[str, ...] = (
    "act",
    "escalate",
    "hold",
    "refused_downgrade",
    "unavailable",
)

DEFAULT_REQUIRED_CONFIDENCE: float = 0.8

__all__ = [
    "ALL_SUBSTRATES",
    "DEFAULT_REQUIRED_CONFIDENCE",
    "HOP_OUTCOMES",
    "RISK_TIERS",
    "SUBSTRATE_BLOOD_S0",
    "SUBSTRATE_DEEPSEEK_S2A",
    "SUBSTRATE_GEMINI_S2B",
    "SUBSTRATE_JEV_S1",
    "SUBSTRATE_RANK",
    "CascadeRequest",
    "CascadeResult",
    "DowngradeRefusalRecord",
    "ParetoMeterEntry",
    "SubstrateHopReceipt",
    "new_entry_id",
    "utc_now_iso",
]


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string ending in ``Z``."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def new_entry_id() -> str:
    """Generate a unique identifier for a Pareto meter entry."""
    return f"pm-{uuid.uuid4().hex[:16]}"


def _validate_unit_interval(name: str, value: float) -> None:
    if not (0.0 <= float(value) <= 1.0):
        raise ValueError(f"{name} must be between 0.0 and 1.0 inclusive, got {value!r}")


@dataclass(frozen=True)
class CascadeRequest:
    """Input description for a single speculative execution cascade decision."""

    task_id: str
    prompt: str
    risk_tier: str = "low"
    deterministic_rule_match: bool = False
    safety_check: bool = True
    semantic_ambiguity: float = 0.0
    cross_subsystem_coupling: float = 0.0
    touches_architecture: bool = False
    requires_novel_design: bool = False
    shared_contracts: bool = False
    estimated_input_tokens: int = 256
    estimated_output_tokens: int = 128
    required_confidence: float = DEFAULT_REQUIRED_CONFIDENCE
    available_substrates: tuple[str, ...] = ALL_SUBSTRATES
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.risk_tier not in RISK_TIERS:
            raise ValueError(
                f"risk_tier must be one of {RISK_TIERS}, got {self.risk_tier!r}"
            )
        _validate_unit_interval("semantic_ambiguity", self.semantic_ambiguity)
        _validate_unit_interval(
            "cross_subsystem_coupling", self.cross_subsystem_coupling
        )
        _validate_unit_interval("required_confidence", self.required_confidence)
        if self.estimated_input_tokens < 0:
            raise ValueError(
                f"estimated_input_tokens must be >= 0, got {self.estimated_input_tokens!r}"
            )
        if self.estimated_output_tokens < 0:
            raise ValueError(
                f"estimated_output_tokens must be >= 0, got {self.estimated_output_tokens!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "prompt": self.prompt,
            "risk_tier": self.risk_tier,
            "deterministic_rule_match": self.deterministic_rule_match,
            "safety_check": self.safety_check,
            "semantic_ambiguity": self.semantic_ambiguity,
            "cross_subsystem_coupling": self.cross_subsystem_coupling,
            "touches_architecture": self.touches_architecture,
            "requires_novel_design": self.requires_novel_design,
            "shared_contracts": self.shared_contracts,
            "estimated_input_tokens": self.estimated_input_tokens,
            "estimated_output_tokens": self.estimated_output_tokens,
            "required_confidence": self.required_confidence,
            "available_substrates": list(self.available_substrates),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CascadeRequest:
        raw_substrates = data.get("available_substrates", ALL_SUBSTRATES)
        return cls(
            task_id=str(data["task_id"]),
            prompt=str(data["prompt"]),
            risk_tier=str(data.get("risk_tier", "low")),
            deterministic_rule_match=bool(data.get("deterministic_rule_match", False)),
            safety_check=bool(data.get("safety_check", True)),
            semantic_ambiguity=float(data.get("semantic_ambiguity", 0.0)),
            cross_subsystem_coupling=float(data.get("cross_subsystem_coupling", 0.0)),
            touches_architecture=bool(data.get("touches_architecture", False)),
            requires_novel_design=bool(data.get("requires_novel_design", False)),
            shared_contracts=bool(data.get("shared_contracts", False)),
            estimated_input_tokens=int(data.get("estimated_input_tokens", 256)),
            estimated_output_tokens=int(data.get("estimated_output_tokens", 128)),
            required_confidence=float(
                data.get("required_confidence", DEFAULT_REQUIRED_CONFIDENCE)
            ),
            available_substrates=tuple(str(s) for s in raw_substrates),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(frozen=True)
class SubstrateHopReceipt:
    """Receipt emitted for a single substrate evaluation hop."""

    substrate_id: str
    outcome: str
    hosted_api: bool
    endpoint: str | None = None
    model_id: str | None = None
    provider_sort: str | None = None
    cache_hit: bool = False
    cache_key_sha256: str | None = None
    confidence: float | None = None
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    escalation_reason: str | None = None
    refused_downgrade: bool = False
    daily_budget_usd: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.outcome not in HOP_OUTCOMES:
            raise ValueError(
                f"outcome must be one of {HOP_OUTCOMES}, got {self.outcome!r}"
            )
        if self.confidence is not None:
            _validate_unit_interval("confidence", self.confidence)

    def to_dict(self) -> dict[str, Any]:
        return {
            "substrate_id": self.substrate_id,
            "outcome": self.outcome,
            "hosted_api": self.hosted_api,
            "endpoint": self.endpoint,
            "model_id": self.model_id,
            "provider_sort": self.provider_sort,
            "cache_hit": self.cache_hit,
            "cache_key_sha256": self.cache_key_sha256,
            "confidence": self.confidence,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "escalation_reason": self.escalation_reason,
            "refused_downgrade": self.refused_downgrade,
            "daily_budget_usd": self.daily_budget_usd,
            "detail": dict(self.detail),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SubstrateHopReceipt:
        raw_confidence = data.get("confidence")
        raw_budget = data.get("daily_budget_usd")
        return cls(
            substrate_id=str(data["substrate_id"]),
            outcome=str(data["outcome"]),
            hosted_api=bool(data["hosted_api"]),
            endpoint=None if data.get("endpoint") is None else str(data["endpoint"]),
            model_id=None if data.get("model_id") is None else str(data["model_id"]),
            provider_sort=(
                None
                if data.get("provider_sort") is None
                else str(data["provider_sort"])
            ),
            cache_hit=bool(data.get("cache_hit", False)),
            cache_key_sha256=(
                None
                if data.get("cache_key_sha256") is None
                else str(data["cache_key_sha256"])
            ),
            confidence=None if raw_confidence is None else float(raw_confidence),
            latency_ms=float(data.get("latency_ms", 0.0)),
            cost_usd=float(data.get("cost_usd", 0.0)),
            escalation_reason=(
                None
                if data.get("escalation_reason") is None
                else str(data["escalation_reason"])
            ),
            refused_downgrade=bool(data.get("refused_downgrade", False)),
            daily_budget_usd=None if raw_budget is None else float(raw_budget),
            detail=dict(data.get("detail", {})),
        )


@dataclass(frozen=True)
class DowngradeRefusalRecord:
    """Audit record emitted when a risk-tier floor blocks downgrading a task."""

    task_id: str
    risk_tier: str
    required_substrate: str
    blocked_candidate: str
    reason: str
    timestamp_utc: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        if self.risk_tier not in RISK_TIERS:
            raise ValueError(
                f"risk_tier must be one of {RISK_TIERS}, got {self.risk_tier!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "risk_tier": self.risk_tier,
            "required_substrate": self.required_substrate,
            "blocked_candidate": self.blocked_candidate,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DowngradeRefusalRecord:
        return cls(
            task_id=str(data["task_id"]),
            risk_tier=str(data["risk_tier"]),
            required_substrate=str(data["required_substrate"]),
            blocked_candidate=str(data["blocked_candidate"]),
            reason=str(data["reason"]),
            timestamp_utc=str(data.get("timestamp_utc") or utc_now_iso()),
        )


@dataclass(frozen=True)
class ParetoMeterEntry:
    """Append-only telemetry entry capturing cost, latency, quality, and chain."""

    entry_id: str
    timestamp_utc: str
    task_id: str
    risk_tier: str
    selected_substrate: str
    resolved: bool
    final_outcome: str
    escalation_chain: tuple[str, ...]
    escalation_reasons: tuple[str, ...]
    latency_ms: float
    cost_usd: float
    quality_score: float
    hosted_api: bool
    cache_hit: bool
    cache_key_sha256: str | None = None
    provider_sort: str | None = None
    daily_budget_usd: float | None = None
    refused_downgrade: bool = False
    downgrade_refusals: tuple[DowngradeRefusalRecord, ...] = ()
    hops: tuple[SubstrateHopReceipt, ...] = ()

    def __post_init__(self) -> None:
        if self.risk_tier not in RISK_TIERS:
            raise ValueError(
                f"risk_tier must be one of {RISK_TIERS}, got {self.risk_tier!r}"
            )
        if self.final_outcome not in HOP_OUTCOMES:
            raise ValueError(
                f"final_outcome must be one of {HOP_OUTCOMES}, got {self.final_outcome!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "timestamp_utc": self.timestamp_utc,
            "task_id": self.task_id,
            "risk_tier": self.risk_tier,
            "selected_substrate": self.selected_substrate,
            "resolved": self.resolved,
            "final_outcome": self.final_outcome,
            "escalation_chain": list(self.escalation_chain),
            "escalation_reasons": list(self.escalation_reasons),
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "quality_score": self.quality_score,
            "hosted_api": self.hosted_api,
            "cache_hit": self.cache_hit,
            "cache_key_sha256": self.cache_key_sha256,
            "provider_sort": self.provider_sort,
            "daily_budget_usd": self.daily_budget_usd,
            "refused_downgrade": self.refused_downgrade,
            "downgrade_refusals": [r.to_dict() for r in self.downgrade_refusals],
            "hops": [h.to_dict() for h in self.hops],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParetoMeterEntry:
        raw_budget = data.get("daily_budget_usd")
        raw_refusals = data.get("downgrade_refusals", ())
        raw_hops = data.get("hops", ())
        return cls(
            entry_id=str(data["entry_id"]),
            timestamp_utc=str(data["timestamp_utc"]),
            task_id=str(data["task_id"]),
            risk_tier=str(data["risk_tier"]),
            selected_substrate=str(data["selected_substrate"]),
            resolved=bool(data["resolved"]),
            final_outcome=str(data["final_outcome"]),
            escalation_chain=tuple(str(s) for s in data.get("escalation_chain", ())),
            escalation_reasons=tuple(
                str(r) for r in data.get("escalation_reasons", ())
            ),
            latency_ms=float(data["latency_ms"]),
            cost_usd=float(data["cost_usd"]),
            quality_score=float(data["quality_score"]),
            hosted_api=bool(data["hosted_api"]),
            cache_hit=bool(data["cache_hit"]),
            cache_key_sha256=(
                None
                if data.get("cache_key_sha256") is None
                else str(data["cache_key_sha256"])
            ),
            provider_sort=(
                None
                if data.get("provider_sort") is None
                else str(data["provider_sort"])
            ),
            daily_budget_usd=None if raw_budget is None else float(raw_budget),
            refused_downgrade=bool(data.get("refused_downgrade", False)),
            downgrade_refusals=tuple(
                r
                if isinstance(r, DowngradeRefusalRecord)
                else DowngradeRefusalRecord.from_dict(r)
                for r in raw_refusals
            ),
            hops=tuple(
                h
                if isinstance(h, SubstrateHopReceipt)
                else SubstrateHopReceipt.from_dict(h)
                for h in raw_hops
            ),
        )


@dataclass(frozen=True)
class CascadeResult:
    """Complete outcome of executing a request through the speculative cascade."""

    request: CascadeRequest
    entry: ParetoMeterEntry
    hops: tuple[SubstrateHopReceipt, ...]
    downgrade_refusals: tuple[DowngradeRefusalRecord, ...]
    output: dict[str, Any] = field(default_factory=dict)
    ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": self.request.to_dict(),
            "entry": self.entry.to_dict(),
            "hops": [h.to_dict() for h in self.hops],
            "downgrade_refusals": [r.to_dict() for r in self.downgrade_refusals],
            "output": dict(self.output),
            "ok": self.ok,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CascadeResult:
        raw_request = data["request"]
        raw_entry = data["entry"]
        return cls(
            request=(
                raw_request
                if isinstance(raw_request, CascadeRequest)
                else CascadeRequest.from_dict(raw_request)
            ),
            entry=(
                raw_entry
                if isinstance(raw_entry, ParetoMeterEntry)
                else ParetoMeterEntry.from_dict(raw_entry)
            ),
            hops=tuple(
                h
                if isinstance(h, SubstrateHopReceipt)
                else SubstrateHopReceipt.from_dict(h)
                for h in data.get("hops", ())
            ),
            downgrade_refusals=tuple(
                r
                if isinstance(r, DowngradeRefusalRecord)
                else DowngradeRefusalRecord.from_dict(r)
                for r in data.get("downgrade_refusals", ())
            ),
            output=dict(data.get("output", {})),
            ok=bool(data.get("ok", True)),
        )
