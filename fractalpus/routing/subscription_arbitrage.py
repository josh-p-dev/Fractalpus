"""Intelligence-driven subscription arbitrage and quota-aware router.

Pure Python 3.10+ stdlib implementation composing ``ContextualThompsonBandit``
with real-time provider capacity/backpressure signals and optional semantic
intelligence advisors (hosted ``jev-1.16.0`` S1 or OpenRouter S2 ``:floor``).

Architectural invariants:
- Zero invented caps: no artificial worker, tab, token, or daily USD ceilings.
  OpenRouter ``:floor`` always routes with ``provider_sort="price"`` and
  ``daily_budget_usd=None``.
- Zero file-count / line-count org-decision rot: programs own facts/state
  (headroom, 429/Retry-After cooldowns, circuit state, latency, pricing,
  empirical posteriors) while intelligence owns task semantics.
- Hosted-Jev honesty: ``hosted_jev_s1`` is priced via
  ``estimate_hosted_jev_cost_usd`` (never zero-cost or local-only).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Protocol, runtime_checkable
import uuid

from fractalpus.routing.thompson_bandit import (
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    BanditObservation,
    ContextualThompsonBandit,
    estimate_hosted_jev_cost_usd,
    normalize_complexity_bucket,
)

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


class SubscriptionArbitrageRouter:
    """Quota-aware, intelligence-driven subscription arbitrage router."""

    def __init__(
        self,
        *,
        bandit: ContextualThompsonBandit | None = None,
        clock: Callable[[], float] | None = None,
        default_rate_limit_cooldown_s: float = 60.0,
    ) -> None:
        self.bandit: ContextualThompsonBandit = bandit or ContextualThompsonBandit()
        self._clock: Callable[[], float] = clock or time.monotonic
        self._default_rate_limit_cooldown_s: float = max(
            1.0, float(default_rate_limit_cooldown_s)
        )
        self._posteriors: dict[str, _SubstratePosterior] = {}
        self._cooldown_until: dict[str, float] = {}
        self._decision_tasks: dict[str, ArbitrageTaskSignal] = {}

    @staticmethod
    def build_default_capacities(
        env: Mapping[str, str] | None = None,
    ) -> list[SubstrateCapacitySignal]:
        """Build default capacity signals using real marginal pricing constants."""
        env_map = os.environ if env is None else env
        has_openrouter = bool(
            str(env_map.get("OPENROUTER_API_KEY", "")).strip()
            or str(env_map.get("FRACTALPUS_OPENROUTER_API_KEY", "")).strip()
        )
        has_jev = bool(
            str(env_map.get("JEV_API_KEY", "")).strip()
            or str(env_map.get("TYPESAFE_API_KEY", "")).strip()
        )
        return [
            SubstrateCapacitySignal(
                substrate_id="antigravity_bus",
                pricing_tier="subscription_zero_marginal",
                healthy=True,
                circuit_state="closed",
                quota_headroom_ratio=1.0,
                marginal_cost_per_1m_in_usd=0.0,
                marginal_cost_per_1m_out_usd=0.0,
                metadata={"seat_type": "frontier_subscription"},
            ),
            SubstrateCapacitySignal(
                substrate_id="codex_cli",
                pricing_tier="subscription_zero_marginal",
                healthy=True,
                circuit_state="closed",
                quota_headroom_ratio=1.0,
                marginal_cost_per_1m_in_usd=0.0,
                marginal_cost_per_1m_out_usd=0.0,
                metadata={"seat_type": "frontier_subscription", "cross_family_peer": True},
            ),
            SubstrateCapacitySignal(
                substrate_id="claude_code",
                pricing_tier="subscription_zero_marginal",
                healthy=True,
                circuit_state="closed",
                quota_headroom_ratio=1.0,
                marginal_cost_per_1m_in_usd=0.0,
                marginal_cost_per_1m_out_usd=0.0,
                metadata={"seat_type": "frontier_subscription"},
            ),
            SubstrateCapacitySignal(
                substrate_id="openrouter_floor",
                pricing_tier="openrouter_floor_s2",
                healthy=True,
                circuit_state="closed",
                quota_headroom_ratio=1.0,
                marginal_cost_per_1m_in_usd=OPENROUTER_FLOOR_INPUT_USD_PER_1M,
                marginal_cost_per_1m_out_usd=OPENROUTER_FLOOR_OUTPUT_USD_PER_1M,
                provider_sort=OPENROUTER_PROVIDER_SORT,
                metadata={
                    "model_id": OPENROUTER_FLOOR_MODEL_ID,
                    "api_key_detected": has_openrouter,
                    "daily_budget_usd": None,
                },
            ),
            SubstrateCapacitySignal(
                substrate_id="hosted_jev_s1",
                pricing_tier="hosted_jev_s1",
                healthy=True,
                circuit_state="closed",
                quota_headroom_ratio=1.0,
                marginal_cost_per_1m_in_usd=TYPESAFE_STD_2027_INPUT_USD_PER_1M,
                marginal_cost_per_1m_out_usd=TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
                metadata={
                    "model_id": HOSTED_JEV_MODEL_ID,
                    "hosted_execution": True,
                    "api_key_detected": has_jev,
                },
            ),
            SubstrateCapacitySignal(
                substrate_id="sovereign_standalone",
                pricing_tier="local_standalone",
                healthy=True,
                circuit_state="closed",
                quota_headroom_ratio=1.0,
                marginal_cost_per_1m_in_usd=0.0,
                marginal_cost_per_1m_out_usd=0.0,
                metadata={"fallback_only": True},
            ),
        ]

    @staticmethod
    def estimate_task_marginal_usd(
        task: ArbitrageTaskSignal,
        capacity: SubstrateCapacitySignal,
    ) -> float:
        """Estimate marginal USD cost for *task* on *capacity* with hosted-Jev honesty."""
        in_tokens = max(0, int(task.estimated_input_tokens))
        out_tokens = max(0, int(task.estimated_output_tokens))
        if capacity.substrate_id == "hosted_jev_s1" or capacity.pricing_tier == "hosted_jev_s1":
            return float(
                estimate_hosted_jev_cost_usd(
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                )
            )
        in_cost = (in_tokens / 1_000_000.0) * capacity.marginal_cost_per_1m_in_usd
        out_cost = (out_tokens / 1_000_000.0) * capacity.marginal_cost_per_1m_out_usd
        return round(max(0.0, in_cost + out_cost), 8)

    def _remaining_cooldown_s(self, substrate_id: str) -> float:
        until = self._cooldown_until.get(substrate_id)
        if until is None:
            return 0.0
        remaining = until - self._clock()
        if remaining <= 0.0:
            self._cooldown_until.pop(substrate_id, None)
            return 0.0
        return remaining

    def _is_degraded(self, cap: SubstrateCapacitySignal) -> bool:
        if not cap.healthy:
            return True
        if str(cap.circuit_state).strip().lower() == "open":
            return True
        if cap.retry_after_seconds is not None and cap.retry_after_seconds > 0.0:
            return True
        if self._remaining_cooldown_s(cap.substrate_id) > 0.0:
            return True
        return False

    def _posterior_for(self, substrate_id: str) -> _SubstratePosterior:
        post = self._posteriors.get(substrate_id)
        if post is None:
            post = _SubstratePosterior()
            self._posteriors[substrate_id] = post
        return post

    def _base_score(
        self,
        task: ArbitrageTaskSignal,
        cap: SubstrateCapacitySignal,
    ) -> float:
        sid = cap.substrate_id
        sem = str(task.semantic_class or "general_engineering").strip().lower()
        degraded = self._is_degraded(cap)
        headroom = cap.quota_headroom_ratio
        posterior = self._posterior_for(sid)

        # Base semantic fit (intelligence-driven task semantics, zero file-count heuristics).
        score = 0.40

        if task.requires_calibrated_s1_gate or sem == "calibrated_s1_gate":
            if sid == "hosted_jev_s1":
                score = 1.25
            elif sid == "openrouter_floor":
                score = 0.65
            elif sid in SUBSCRIPTION_SUBSTRATES:
                score = 0.55
            elif sid == "sovereign_standalone":
                score = 0.15
        elif task.high_fanout_micro_minds or sem == "micro_mind_fanout":
            if sid == "openrouter_floor":
                score = 1.20
            elif sid == "hosted_jev_s1":
                score = 0.60
            elif sid in SUBSCRIPTION_SUBSTRATES:
                score = 0.50
            elif sid == "sovereign_standalone":
                score = 0.15
        elif task.requires_cross_family_peer or sem == "peer_redteam_audit":
            if sid == "codex_cli":
                score = 1.25
            elif sid == "claude_code":
                score = 0.95
            elif sid == "antigravity_bus":
                score = 0.85
            elif sid == "openrouter_floor":
                score = 0.78
            elif sid == "hosted_jev_s1":
                score = 0.45
            elif sid == "sovereign_standalone":
                score = 0.15
        elif sem == "local_deterministic":
            if sid == "sovereign_standalone":
                score = 1.15
            elif sid == "openrouter_floor":
                score = 0.60
            else:
                score = 0.45
        else:
            # Default: exploit zero-marginal-cost frontier subscriptions when healthy.
            if sid == "antigravity_bus":
                score = 1.10 if task.requires_deep_agentic_session else 1.05
            elif sid == "codex_cli":
                score = 1.00
            elif sid == "claude_code":
                score = 0.96
            elif sid == "openrouter_floor":
                score = 0.84
            elif sid == "hosted_jev_s1":
                score = 0.48
            elif sid == "sovereign_standalone":
                score = 0.15

        # Empirical reliability adjustment from Beta posterior.
        score += 0.35 * (posterior.mean_success - 0.75)

        # Dynamic quota headroom shaping for subscription seats.
        if sid in SUBSCRIPTION_SUBSTRATES:
            if headroom < 0.20:
                score -= 0.70 * (1.0 - headroom / 0.20) + 0.30
            elif headroom < 0.50:
                score -= 0.25 * (1.0 - headroom)
            else:
                score += 0.05 * headroom

        # Half-open circuit gets mild caution penalty; degraded gets strong demotion.
        if str(cap.circuit_state).strip().lower() == "half_open":
            score -= 0.25
        if degraded:
            score -= 2.50

        # Mild latency tie-breaker when observed.
        if cap.observed_latency_ms is not None and cap.observed_latency_ms > 0.0:
            score -= min(0.15, cap.observed_latency_ms / 60_000.0)

        return score

    def route(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal] | None = None,
        *,
        advisor: SemanticRouteAdvisor | None = None,
    ) -> ArbitrageDecision:
        """Select optimal substrate and failover chain for *task*."""
        caps = list(capacities) if capacities is not None else self.build_default_capacities()
        if not caps:
            caps = [
                SubstrateCapacitySignal(
                    substrate_id="sovereign_standalone",
                    pricing_tier="local_standalone",
                    healthy=True,
                )
            ]

        advisor_scores: Mapping[str, float] | None = None
        if advisor is not None:
            raw_scores = advisor.score_substrates(task, caps)
            if raw_scores:
                advisor_scores = raw_scores

        intelligence_source = (
            "semantic_advisor" if advisor_scores is not None else "thompson_bandit_arbitrage"
        )

        scored: dict[str, float] = {}
        cap_by_id: dict[str, SubstrateCapacitySignal] = {}
        for cap in caps:
            cap_by_id[cap.substrate_id] = cap
            base = self._base_score(task, cap)
            if advisor_scores is not None and cap.substrate_id in advisor_scores:
                adv = float(advisor_scores[cap.substrate_id])
                if math.isfinite(adv):
                    # Preserve hard degradation demotion even when advisor scores high.
                    base = adv - (2.50 if self._is_degraded(cap) else 0.0)
            scored[cap.substrate_id] = round(base, 6)

        ordered = sorted(
            caps,
            key=lambda c: (
                not self._is_degraded(c),
                scored[c.substrate_id],
                c.quota_headroom_ratio,
            ),
            reverse=True,
        )

        # If every remote substrate is degraded, ensure sovereign_standalone is first.
        if all(self._is_degraded(c) for c in ordered if c.substrate_id != "sovereign_standalone"):
            standalone = [c for c in ordered if c.substrate_id == "sovereign_standalone"]
            others = [c for c in ordered if c.substrate_id != "sovereign_standalone"]
            if standalone:
                ordered = standalone + others

        selected = ordered[0]
        fallback_chain = tuple(c.substrate_id for c in ordered)
        est_usd = self.estimate_task_marginal_usd(task, selected)

        openrouter_in_chain = "openrouter_floor" in fallback_chain
        openrouter_sort = (
            OPENROUTER_PROVIDER_SORT
            if (selected.substrate_id == "openrouter_floor" or openrouter_in_chain)
            else None
        )

        rationale = self._build_rationale(
            task=task,
            selected=selected,
            intelligence_source=intelligence_source,
            est_usd=est_usd,
        )
        decision_id = f"arb-{uuid.uuid4().hex[:12]}"
        self._decision_tasks[decision_id] = task

        return ArbitrageDecision(
            decision_id=decision_id,
            selected_substrate=selected.substrate_id,
            fallback_chain=fallback_chain,
            pricing_tier=selected.pricing_tier,
            rationale=rationale,
            intelligence_source=intelligence_source,
            scores=scored,
            estimated_marginal_usd=est_usd,
            openrouter_provider_sort=openrouter_sort,
            daily_budget_usd=None,
        )

    @staticmethod
    def _build_rationale(
        *,
        task: ArbitrageTaskSignal,
        selected: SubstrateCapacitySignal,
        intelligence_source: str,
        est_usd: float,
    ) -> str:
        if intelligence_source == "semantic_advisor":
            return (
                f"SemanticRouteAdvisor selected {selected.substrate_id} "
                f"({selected.pricing_tier}, est_marginal_usd={est_usd:.6f})."
            )
        if selected.substrate_id == "hosted_jev_s1":
            return (
                f"Routed calibrated S1 gate to {HOSTED_JEV_MODEL_ID} "
                f"(hosted pricing est_marginal_usd={est_usd:.6f})."
            )
        if selected.substrate_id == "openrouter_floor":
            return (
                f"Arbitraged to {OPENROUTER_FLOOR_MODEL_ID} with "
                f"provider_sort={OPENROUTER_PROVIDER_SORT!r} (uncapped, "
                f"est_marginal_usd={est_usd:.6f})."
            )
        if selected.substrate_id == "sovereign_standalone":
            return (
                "All remote substrates degraded or local deterministic task; "
                "degraded safely to sovereign_standalone."
            )
        return (
            f"Selected zero-marginal subscription seat {selected.substrate_id} "
            f"(headroom={selected.quota_headroom_ratio:.2f}, semantic_class={task.semantic_class})."
        )

    def record_outcome(
        self,
        decision: ArbitrageDecision,
        outcome: ArbitrageOutcome,
    ) -> None:
        """Update empirical substrate posteriors, bandit, and 429/Retry-After cooldowns."""
        sid = outcome.substrate_id
        post = self._posterior_for(sid)
        post.update(
            success=outcome.success,
            quality_score=outcome.quality_score,
            latency_ms=outcome.latency_ms,
        )

        if outcome.rate_limited:
            cooldown = (
                _non_negative_float(outcome.retry_after_seconds)
                if outcome.retry_after_seconds is not None and outcome.retry_after_seconds > 0.0
                else self._default_rate_limit_cooldown_s
            )
            self._cooldown_until[sid] = self._clock() + cooldown

        task = self._decision_tasks.get(decision.decision_id)
        gear = _SUBSTRATE_TO_BANDIT_GEAR.get(sid, "cruise")
        obs = BanditObservation(
            gear=gear,
            level="L2",
            role=task.semantic_class if task is not None else "arbitrage",
            complexity_bucket=(
                normalize_complexity_bucket(task.complexity_bucket)
                if task is not None
                else "medium"
            ),
            repo_stack=task.repo_stack if task is not None else "unknown",
            pass_at_1=bool(outcome.success),
            cost_usd=_non_negative_float(outcome.actual_marginal_usd),
            latency_s=_non_negative_float(outcome.latency_ms) / 1000.0,
            source="subscription_arbitrage",
        )
        self.bandit.observe(obs)

    def snapshot_state(self) -> dict[str, Any]:
        """Return JSON-serializable router state snapshot."""
        now = self._clock()
        active_cooldowns: dict[str, float] = {}
        for sid, until in list(self._cooldown_until.items()):
            rem = until - now
            if rem > 0.0:
                active_cooldowns[sid] = round(rem, 6)
            else:
                self._cooldown_until.pop(sid, None)
        return {
            "version": 1,
            "daily_budget_usd": None,
            "openrouter_provider_sort": OPENROUTER_PROVIDER_SORT,
            "posteriors": {sid: p.to_dict() for sid, p in self._posteriors.items()},
            "active_cooldowns_s": active_cooldowns,
        }

    def save_state(self, path: Path) -> None:
        """Persist router state atomically to *path*."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.snapshot_state(), indent=2, sort_keys=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(target)

    def load_state(self, path: Path) -> None:
        """Restore router posteriors and active cooldowns from *path*."""
        target = Path(path)
        if not target.is_file():
            return
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return
        posteriors_raw = raw.get("posteriors", {})
        if isinstance(posteriors_raw, Mapping):
            self._posteriors = {
                str(sid): _SubstratePosterior.from_dict(pdata)
                for sid, pdata in posteriors_raw.items()
                if isinstance(pdata, Mapping)
            }
        cooldowns_raw = raw.get("active_cooldowns_s", {})
        if isinstance(cooldowns_raw, Mapping):
            now = self._clock()
            self._cooldown_until = {}
            for sid, rem in cooldowns_raw.items():
                rem_f = _non_negative_float(float(rem))
                if rem_f > 0.0:
                    self._cooldown_until[str(sid)] = now + rem_f


__all__ = [
    "DEFAULT_STATE_RELATIVE_PATH",
    "OPENROUTER_FLOOR_INPUT_USD_PER_1M",
    "OPENROUTER_FLOOR_MODEL_ID",
    "OPENROUTER_FLOOR_OUTPUT_USD_PER_1M",
    "OPENROUTER_PROVIDER_SORT",
    "PRICING_TIERS",
    "SUBSCRIPTION_SUBSTRATES",
    "ArbitrageDecision",
    "ArbitrageOutcome",
    "ArbitrageTaskSignal",
    "SemanticRouteAdvisor",
    "SubscriptionArbitrageRouter",
    "SubstrateCapacitySignal",
]
