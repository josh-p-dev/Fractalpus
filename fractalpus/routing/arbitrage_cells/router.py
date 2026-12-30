"""Quota-aware, intelligence-driven subscription arbitrage router."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.routing.arbitrage_cells.capacities import (
    build_default_capacities,
    estimate_task_marginal_usd,
)
from fractalpus.routing.arbitrage_cells.models import (
    _SUBSTRATE_TO_BANDIT_GEAR,
    OPENROUTER_PROVIDER_SORT,
    ArbitrageDecision,
    ArbitrageOutcome,
    ArbitrageTaskSignal,
    SemanticRouteAdvisor,
    SubstrateCapacitySignal,
    _non_negative_float,
    _SubstratePosterior,
)
from fractalpus.routing.arbitrage_cells.scoring import (
    build_rationale,
    compute_base_score,
    order_capacities,
)
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    ContextualThompsonBandit,
    normalize_complexity_bucket,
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
        return build_default_capacities(env=env)

    @staticmethod
    def estimate_task_marginal_usd(
        task: ArbitrageTaskSignal,
        capacity: SubstrateCapacitySignal,
    ) -> float:
        """Estimate marginal USD cost for *task* on *capacity* with hosted-Jev honesty."""
        return estimate_task_marginal_usd(task, capacity)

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
        return self._remaining_cooldown_s(cap.substrate_id) > 0.0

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
        return compute_base_score(
            task,
            cap,
            degraded=self._is_degraded(cap),
            posterior=self._posterior_for(cap.substrate_id),
        )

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
        for cap in caps:
            base = self._base_score(task, cap)
            if advisor_scores is not None and cap.substrate_id in advisor_scores:
                adv = float(advisor_scores[cap.substrate_id])
                if math.isfinite(adv):
                    # Preserve hard degradation demotion even when advisor scores high.
                    base = adv - (2.50 if self._is_degraded(cap) else 0.0)
            scored[cap.substrate_id] = round(base, 6)

        ordered = order_capacities(caps, scored, is_degraded_fn=self._is_degraded)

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
        return build_rationale(
            task=task,
            selected=selected,
            intelligence_source=intelligence_source,
            est_usd=est_usd,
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


__all__ = ["SubscriptionArbitrageRouter"]
