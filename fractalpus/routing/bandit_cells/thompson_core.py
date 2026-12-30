"""Core ContextualThompsonBandit class composed from bandit_cells mixins."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.routing.bandit_cells.ledger import _safe_float
from fractalpus.routing.bandit_cells.models import (
    _DEFAULT_GEAR_PRIORS,
    BANDIT_GEARS,
    BanditContextKey,
    BanditObservation,
    GearPosterior,
    _norm_token,
    normalize_complexity_bucket,
)
from fractalpus.routing.bandit_cells.thompson_bai import ThompsonBAIMixin
from fractalpus.routing.bandit_cells.thompson_io import ThompsonIOMixin
from fractalpus.routing.bandit_cells.thompson_select import ThompsonSelectMixin
from fractalpus.specialization.bai_racing import (
    DEFAULT_BAI_ALPHA,
    DEFAULT_BAI_RHO,
    NormalMixtureBAIRacer,
)

__all__ = [
    "DEFAULT_BAI_ALPHA",
    "DEFAULT_BAI_RHO",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_PRICING_BASIS",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "ContextualThompsonBandit",
    "estimate_hosted_jev_cost_usd",
]


class ContextualThompsonBandit(ThompsonBAIMixin, ThompsonIOMixin, ThompsonSelectMixin):
    """Contextual Thompson Sampling bandit with hierarchical backoff and Pareto pruning."""

    def __init__(
        self,
        *,
        prior_alpha: float = 2.0,
        prior_beta: float = 1.0,
        min_obs_for_dominance: int = 3,
        min_obs_for_context: int = 1,
        cost_floor: float = 0.001,
        latency_floor: float = 1.0,
        utility_floor: float = 1e-6,
        cost_weight: float = 1.0,
        latency_weight: float = 0.01,
        default_gears: Sequence[str] = BANDIT_GEARS,
        ops_dir: str | Path | None = None,
    ) -> None:
        self._ops_dir = Path(ops_dir) if ops_dir is not None else None
        self.prior_alpha = float(prior_alpha)
        self.prior_beta = float(prior_beta)
        self.min_obs_for_dominance = int(min_obs_for_dominance)
        self.min_obs_for_context = int(min_obs_for_context)
        self.cost_floor = float(cost_floor)
        self.latency_floor = float(latency_floor)
        self.utility_floor = float(utility_floor)
        self.cost_weight = float(cost_weight)
        self.latency_weight = float(latency_weight)
        self.default_gears: tuple[str, ...] = tuple(str(g).strip().lower() for g in default_gears)
        self._posteriors: dict[BanditContextKey, dict[str, GearPosterior]] = {}
        self._total_observations: int = 0
        self.routing_ledger_samples: int = 0
        self.quarantined_unverified_rows: int = 0
        self.ingested_conversation_ids: set[str] = set()
        self._ingested_conv_obs: dict[str, BanditObservation] = {}
        self._ingested_conv_source: dict[str, str] = {}
        self._unkeyed_obs: list[BanditObservation] = []
        self._seen_events: set[tuple[str, str]] = set()
        self.read_errors: list[OSError | UnicodeError] = []
        self.pending_tier_outcomes: dict[str, dict[str, Any]] = {}
        self.policy_mode: str = "active"
        self._bai_racers: dict[str, NormalMixtureBAIRacer] = {}

    def _gear_prior(self, gear: str) -> tuple[float, float]:
        if gear in _DEFAULT_GEAR_PRIORS:
            return _DEFAULT_GEAR_PRIORS[gear]
        return (0.05, 35.0)

    def _get_or_create_posterior(self, key: BanditContextKey, gear: str) -> GearPosterior:
        bucket = self._posteriors.setdefault(key, {})
        post = bucket.get(gear)
        if post is None:
            post = GearPosterior(gear=gear, alpha=self.prior_alpha, beta=self.prior_beta)
            bucket[gear] = post
        return post

    def _apply_observation_to_posteriors(self, obs: BanditObservation) -> None:
        gear = str(obs.gear or "").strip().lower()
        ctx = BanditContextKey(
            level=_norm_token(obs.level, "*"),
            role=_norm_token(obs.role, "*"),
            complexity_bucket=normalize_complexity_bucket(obs.complexity_bucket),
            repo_stack=_norm_token(obs.repo_stack, "unknown"),
        )
        cost_usd = _safe_float(obs.cost_usd)
        latency_s = _safe_float(obs.latency_s)
        for key in ctx.backoff_chain():
            post = self._get_or_create_posterior(key, gear)
            post.update(pass_at_1=bool(obs.pass_at_1), cost_usd=cost_usd, latency_s=latency_s)
        self._total_observations += 1

    def _rebuild_posteriors(self) -> None:
        """Rebuild all posteriors from retained observations so retractions/corrections match fresh replay bit-for-bit."""
        self._posteriors.clear()
        self._total_observations = 0
        for obs in self._ingested_conv_obs.values():
            self._apply_observation_to_posteriors(obs)
        for obs in self._unkeyed_obs:
            self._apply_observation_to_posteriors(obs)

    @staticmethod
    def _obs_equal(a: BanditObservation, b: BanditObservation) -> bool:
        return (
            a.gear == b.gear
            and a.level == b.level
            and a.role == b.role
            and a.complexity_bucket == b.complexity_bucket
            and a.repo_stack == b.repo_stack
            and bool(a.pass_at_1) == bool(b.pass_at_1)
            and _safe_float(a.cost_usd) == _safe_float(b.cost_usd)
            and _safe_float(a.latency_s) == _safe_float(b.latency_s)
        )

    def _set_conversation_outcome(
        self, conv_id: str, source: str, obs: BanditObservation | None
    ) -> None:
        if self._ingested_conv_source.get(conv_id) == "routing_ledger" and conv_id in self._ingested_conv_obs:
            self.routing_ledger_samples -= 1
        # Authority survives both retractions and promotions of identical
        # observations. Lower-priority ledgers must respect it on replay.
        self._ingested_conv_source[conv_id] = source
        if obs is None:
            self._ingested_conv_obs.pop(conv_id, None)
            self.ingested_conversation_ids.discard(conv_id)
            return
        self._ingested_conv_obs[conv_id] = obs
        self.ingested_conversation_ids.add(conv_id)
        if source == "routing_ledger":
            self.routing_ledger_samples += 1

    def observe(self, obs: BanditObservation) -> None:
        gear = str(obs.gear or "").strip().lower()
        if gear not in self.default_gears:
            raise ValueError(
                f"invalid gear {obs.gear!r}; expected one of: {', '.join(self.default_gears)}"
            )
        cid_norm = str(obs.conversation_id).strip() if obs.conversation_id else ""
        if cid_norm:
            prev = self._ingested_conv_obs.get(cid_norm)
            self._set_conversation_outcome(cid_norm, str(obs.source or "manual"), obs)
            if prev is not None:
                self._rebuild_posteriors()
            else:
                self._apply_observation_to_posteriors(obs)
        else:
            self._unkeyed_obs.append(obs)
            self._apply_observation_to_posteriors(obs)
