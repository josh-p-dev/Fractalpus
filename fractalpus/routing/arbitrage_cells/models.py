"""Data models, constants, and protocols for subscription arbitrage routing.

Pure Python 3.10+ stdlib types preserving zero invented caps
(``daily_budget_usd=None``, ``OPENROUTER_PROVIDER_SORT="price"``) and hosted-Jev
pricing honesty.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.routing.thompson_bandit import normalize_complexity_bucket

OPENROUTER_FLOOR_MODEL_ID: str = "deepseek/deepseek-v4.1-flash-1214:floor"
OPENROUTER_FLOOR_INPUT_USD_PER_1M: float = 0.02
OPENROUTER_FLOOR_OUTPUT_USD_PER_1M: float = 0.10
OPENROUTER_PROVIDER_SORT: str = "price"

PRICING_TIERS: tuple[str, ...] = (
    "subscription_zero_marginal",
    "openrouter_floor_s2",
    "hosted_jev_s1",
    "local_standalone",
)

SUBSCRIPTION_SUBSTRATES: frozenset[str] = frozenset(
    {"antigravity_bus", "codex_cli", "claude_code"}
)
DEFAULT_STATE_RELATIVE_PATH: Path = Path(".ops/runtime/arbitrage_router_state.json")

_SUBSTRATE_TO_BANDIT_GEAR: dict[str, str] = {
    "antigravity_bus": "high",
    "codex_cli": "overdrive",
    "claude_code": "high",
    "openrouter_floor": "cruise",
    "hosted_jev_s1": "eco",
    "sovereign_standalone": "eco",
}


def _clamp_ratio(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


def _non_negative_float(value: float | None, default: float = 0.0) -> float:
    if value is None or not math.isfinite(value):
        return default
    return max(0.0, float(value))


@dataclass(frozen=True)
class SubstrateCapacitySignal:
    """Observed health, quota headroom, circuit state, and marginal pricing."""

    substrate_id: str
    pricing_tier: str
    healthy: bool = True
    circuit_state: str = "closed"
    quota_headroom_ratio: float = 1.0
    retry_after_seconds: float | None = None
    observed_latency_ms: float | None = None
    marginal_cost_per_1m_in_usd: float = 0.0
    marginal_cost_per_1m_out_usd: float = 0.0
    provider_sort: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "quota_headroom_ratio", _clamp_ratio(self.quota_headroom_ratio))
        if self.retry_after_seconds is not None:
            object.__setattr__(
                self,
                "retry_after_seconds",
                _non_negative_float(self.retry_after_seconds),
            )
        if self.observed_latency_ms is not None:
            object.__setattr__(
                self,
                "observed_latency_ms",
                _non_negative_float(self.observed_latency_ms),
            )
        object.__setattr__(
            self,
            "marginal_cost_per_1m_in_usd",
            _non_negative_float(self.marginal_cost_per_1m_in_usd),
        )
        object.__setattr__(
            self,
            "marginal_cost_per_1m_out_usd",
            _non_negative_float(self.marginal_cost_per_1m_out_usd),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "substrate_id": self.substrate_id,
            "pricing_tier": self.pricing_tier,
            "healthy": bool(self.healthy),
            "circuit_state": self.circuit_state,
            "quota_headroom_ratio": round(self.quota_headroom_ratio, 6),
            "retry_after_seconds": (
                round(self.retry_after_seconds, 6)
                if self.retry_after_seconds is not None
                else None
            ),
            "observed_latency_ms": (
                round(self.observed_latency_ms, 6)
                if self.observed_latency_ms is not None
                else None
            ),
            "marginal_cost_per_1m_in_usd": round(self.marginal_cost_per_1m_in_usd, 6),
            "marginal_cost_per_1m_out_usd": round(self.marginal_cost_per_1m_out_usd, 6),
            "provider_sort": self.provider_sort,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ArbitrageTaskSignal:
    """Semantic intent and token-volume characteristics of a routable task."""

    task_id: str
    semantic_class: str = "general_engineering"
    requires_calibrated_s1_gate: bool = False
    requires_cross_family_peer: bool = False
    requires_deep_agentic_session: bool = False
    high_fanout_micro_minds: bool = False
    estimated_input_tokens: int = 4000
    estimated_output_tokens: int = 1500
    repo_stack: str = "python"
    complexity_bucket: str = "medium"
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "semantic_class": self.semantic_class,
            "requires_calibrated_s1_gate": bool(self.requires_calibrated_s1_gate),
            "requires_cross_family_peer": bool(self.requires_cross_family_peer),
            "requires_deep_agentic_session": bool(self.requires_deep_agentic_session),
            "high_fanout_micro_minds": bool(self.high_fanout_micro_minds),
            "estimated_input_tokens": max(0, int(self.estimated_input_tokens)),
            "estimated_output_tokens": max(0, int(self.estimated_output_tokens)),
            "repo_stack": self.repo_stack,
            "complexity_bucket": normalize_complexity_bucket(self.complexity_bucket),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ArbitrageDecision:
    """Selected substrate, failover chain, and honest cost/routing receipts."""

    decision_id: str
    selected_substrate: str
    fallback_chain: tuple[str, ...]
    pricing_tier: str
    rationale: str
    intelligence_source: str
    scores: Mapping[str, float]
    estimated_marginal_usd: float
    openrouter_provider_sort: str | None
    daily_budget_usd: None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "selected_substrate": self.selected_substrate,
            "fallback_chain": list(self.fallback_chain),
            "pricing_tier": self.pricing_tier,
            "rationale": self.rationale,
            "intelligence_source": self.intelligence_source,
            "scores": {k: round(float(v), 6) for k, v in self.scores.items()},
            "estimated_marginal_usd": round(float(self.estimated_marginal_usd), 8),
            "openrouter_provider_sort": self.openrouter_provider_sort,
            "daily_budget_usd": None,
        }


@dataclass(frozen=True)
class ArbitrageOutcome:
    """Observed execution outcome used to update posteriors and backpressure."""

    decision_id: str
    substrate_id: str
    success: bool
    latency_ms: float
    quality_score: float = 1.0
    rate_limited: bool = False
    retry_after_seconds: float | None = None
    actual_marginal_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "substrate_id": self.substrate_id,
            "success": bool(self.success),
            "latency_ms": round(_non_negative_float(self.latency_ms), 6),
            "quality_score": round(_clamp_ratio(self.quality_score), 6),
            "rate_limited": bool(self.rate_limited),
            "retry_after_seconds": (
                round(_non_negative_float(self.retry_after_seconds), 6)
                if self.retry_after_seconds is not None
                else None
            ),
            "actual_marginal_usd": round(_non_negative_float(self.actual_marginal_usd), 8),
        }


@runtime_checkable
class SemanticRouteAdvisor(Protocol):
    """Protocol for intelligence-layer semantic substrate scoring (Jev S1 / S2)."""

    def score_substrates(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal],
    ) -> Mapping[str, float] | None:
        """Return optional per-substrate semantic utility scores."""
        ...


@dataclass
class _SubstratePosterior:
    alpha: float = 3.0
    beta: float = 1.0
    observations: int = 0
    mean_latency_ms: float = 0.0

    @property
    def mean_success(self) -> float:
        denom = self.alpha + self.beta
        return self.alpha / denom if denom > 0.0 else 0.5

    def update(self, *, success: bool, quality_score: float, latency_ms: float) -> None:
        self.observations += 1
        q = _clamp_ratio(quality_score)
        if success:
            self.alpha += 0.5 + 0.5 * q
            self.beta += 0.5 * (1.0 - q)
        else:
            self.beta += 1.5
        lat = _non_negative_float(latency_ms)
        self.mean_latency_ms += (lat - self.mean_latency_ms) / self.observations

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": round(self.alpha, 6),
            "beta": round(self.beta, 6),
            "observations": self.observations,
            "mean_latency_ms": round(self.mean_latency_ms, 6),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> _SubstratePosterior:
        return cls(
            alpha=max(1e-3, float(data.get("alpha", 3.0))),
            beta=max(1e-3, float(data.get("beta", 1.0))),
            observations=max(0, int(data.get("observations", 0))),
            mean_latency_ms=_non_negative_float(float(data.get("mean_latency_ms", 0.0))),
        )


__all__ = [
    "DEFAULT_STATE_RELATIVE_PATH",
    "OPENROUTER_FLOOR_INPUT_USD_PER_1M",
    "OPENROUTER_FLOOR_MODEL_ID",
    "OPENROUTER_FLOOR_OUTPUT_USD_PER_1M",
    "OPENROUTER_PROVIDER_SORT",
    "PRICING_TIERS",
    "SUBSCRIPTION_SUBSTRATES",
    "_SUBSTRATE_TO_BANDIT_GEAR",
    "ArbitrageDecision",
    "ArbitrageOutcome",
    "ArbitrageTaskSignal",
    "SemanticRouteAdvisor",
    "SubstrateCapacitySignal",
    "_SubstratePosterior",
    "_clamp_ratio",
    "_non_negative_float",
]
