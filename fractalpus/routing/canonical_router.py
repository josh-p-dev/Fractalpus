"""Unified canonical S0 / S1 / S2 router composing arbitrage, bandit, and credit.

Layered architecture:
- **S0 (`S0SubstrateLayer`)**: Deterministic substrate/capacity discovery
  (headroom, circuit state, marginal pricing, 429/Retry-After signals).
- **S1 (`S1SemanticAdvisorLayer`)**: Semantic task-to-substrate scoring
  (hosted ``jev-1.16.0`` S1 or OpenRouter ``:floor`` S2 advisor protocol).
- **S2 (`S2BanditCreditLayer`)**: Contextual Thompson Sampling gear selection
  and SS-31 intervention-aware credit updates.

All existing imports from ``fractalpus.routing.*`` remain 100% compatible.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from fractalpus.routing.intervention_credit import (
    WarningTrustState,
    apply_intervention_credit_to_bandit,
)
from fractalpus.routing.subscription_arbitrage import (
    ArbitrageDecision,
    ArbitrageOutcome,
    ArbitrageTaskSignal,
    SemanticRouteAdvisor,
    SubscriptionArbitrageRouter,
    SubstrateCapacitySignal,
)
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    BanditSelection,
    ContextualThompsonBandit,
    normalize_complexity_bucket,
)


@runtime_checkable
class S0SubstrateLayer(Protocol):
    """S0 deterministic substrate capacity assessment protocol."""

    def assess_capacities(
        self,
        env: Mapping[str, str] | None = None,
    ) -> list[SubstrateCapacitySignal]:
        """Return observed substrate capacity signals."""
        ...


@runtime_checkable
class S1SemanticAdvisorLayer(Protocol):
    """S1 semantic advisor protocol scoring substrates for a task."""

    def score_substrates(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal],
    ) -> Mapping[str, float] | None:
        """Return optional per-substrate semantic utility scores."""
        ...


@runtime_checkable
class S2BanditCreditLayer(Protocol):
    """S2 bandit gear selection and intervention credit protocol."""

    def select_gear(
        self,
        *,
        level: str,
        role: str,
        complexity_bucket: str,
        repo_stack: str = "unknown",
        **kwargs: Any,
    ) -> BanditSelection:
        """Select a calibrated gear via contextual Thompson sampling."""
        ...

    def observe(self, obs: BanditObservation) -> None:
        """Record an empirical outcome observation."""
        ...

    def apply_intervention_credit(
        self,
        records: Iterable[Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Apply SS-31 intervention-aware credit adjustments."""
        ...


class DefaultS0SubstrateLayer:
    """Default S0 layer delegating to ``SubscriptionArbitrageRouter.build_default_capacities``."""

    def assess_capacities(
        self,
        env: Mapping[str, str] | None = None,
    ) -> list[SubstrateCapacitySignal]:
        return SubscriptionArbitrageRouter.build_default_capacities(env=env)


@dataclass(frozen=True)
class CanonicalRouteRequest:
    """Structured routing request flowing through S0 -> S1 -> S2."""

    task: ArbitrageTaskSignal
    capacities: Sequence[SubstrateCapacitySignal] | None = None
    level: str = "L2"
    role: str | None = None
    advisor: SemanticRouteAdvisor | None = None


@dataclass(frozen=True)
class CanonicalRouteResult:
    """Unified routing decision with per-layer engagement receipts."""

    decision: ArbitrageDecision
    bandit_selection: BanditSelection | None
    s0_capacity_count: int
    s1_advisor_used: bool
    s2_gear: str | None
    layers_engaged: tuple[str, ...]


class CanonicalRouter:
    """Canonical router composing S0 capacity, S1 semantic advisor, and S2 bandit/credit."""

    def __init__(
        self,
        *,
        arbitrage_router: SubscriptionArbitrageRouter | None = None,
        bandit: ContextualThompsonBandit | None = None,
        s0_layer: S0SubstrateLayer | None = None,
        s1_advisor: SemanticRouteAdvisor | None = None,
        trust_store: dict[str, WarningTrustState] | None = None,
    ) -> None:
        self.bandit: ContextualThompsonBandit = bandit or ContextualThompsonBandit()
        self.arbitrage_router: SubscriptionArbitrageRouter = (
            arbitrage_router
            if arbitrage_router is not None
            else SubscriptionArbitrageRouter(bandit=self.bandit)
        )
        self.s0_layer: S0SubstrateLayer = s0_layer or DefaultS0SubstrateLayer()
        self.s1_advisor: SemanticRouteAdvisor | None = s1_advisor
        self._trust_store: dict[str, WarningTrustState] | None = trust_store

    def route(self, request: CanonicalRouteRequest) -> CanonicalRouteResult:
        """Route *request* sequentially through S0 -> S1 -> S2."""
        layers: list[str] = ["S0"]

        if request.capacities is not None:
            capacities = list(request.capacities)
        else:
            capacities = list(self.s0_layer.assess_capacities())

        active_advisor = request.advisor if request.advisor is not None else self.s1_advisor
        decision = self.arbitrage_router.route(
            request.task,
            capacities,
            advisor=active_advisor,
        )
        s1_advisor_used = decision.intelligence_source == "semantic_advisor"
        if s1_advisor_used:
            layers.append("S1")

        role = (
            str(request.role).strip()
            if request.role is not None and str(request.role).strip()
            else str(request.task.semantic_class or "general_engineering")
        )
        bandit_selection = self.bandit.select(
            level=str(request.level or "L2"),
            role=role,
            complexity_bucket=normalize_complexity_bucket(request.task.complexity_bucket),
            repo_stack=str(request.task.repo_stack or "unknown"),
        )
        layers.append("S2")

        return CanonicalRouteResult(
            decision=decision,
            bandit_selection=bandit_selection,
            s0_capacity_count=len(capacities),
            s1_advisor_used=s1_advisor_used,
            s2_gear=bandit_selection.selected_gear if bandit_selection is not None else None,
            layers_engaged=tuple(layers),
        )

    def record_outcome(
        self,
        result: CanonicalRouteResult,
        outcome: ArbitrageOutcome,
    ) -> None:
        """Record execution outcome through the composed arbitrage router."""
        self.arbitrage_router.record_outcome(result.decision, outcome)

    def apply_intervention_credit(
        self,
        records: Iterable[Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Apply SS-31 intervention-aware credit directly to ``self.bandit``."""
        if "trust_store" not in kwargs and self._trust_store is not None:
            kwargs["trust_store"] = self._trust_store
        return apply_intervention_credit_to_bandit(self.bandit, records, **kwargs)


def build_default_router(
    *,
    bandit: ContextualThompsonBandit | None = None,
    s0_layer: S0SubstrateLayer | None = None,
    s1_advisor: SemanticRouteAdvisor | None = None,
    trust_store: dict[str, WarningTrustState] | None = None,
) -> CanonicalRouter:
    """Construct a default ``CanonicalRouter`` with unified S0/S1/S2 wiring."""
    resolved_bandit = bandit or ContextualThompsonBandit()
    arbitrage_router = SubscriptionArbitrageRouter(bandit=resolved_bandit)
    return CanonicalRouter(
        arbitrage_router=arbitrage_router,
        bandit=resolved_bandit,
        s0_layer=s0_layer or DefaultS0SubstrateLayer(),
        s1_advisor=s1_advisor,
        trust_store=trust_store,
    )


__all__ = [
    "CanonicalRouteRequest",
    "CanonicalRouteResult",
    "CanonicalRouter",
    "DefaultS0SubstrateLayer",
    "S0SubstrateLayer",
    "S1SemanticAdvisorLayer",
    "S2BanditCreditLayer",
    "build_default_router",
]
