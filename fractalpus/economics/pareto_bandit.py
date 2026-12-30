"""Correlation-aware surrogate bandits, ParetoBandit primal-dual pacing, and BaRP tradeoff vectors.

Prior-Art Anchors:
- Correlation-Aware Bandits with Surrogate Rewards (arXiv:2607.09015)
- ParetoBandit primal-dual pacing with geometric forgetting (arXiv:2604.00136)
- BaRP parameterized tradeoff vectors (arXiv:2510.07429)
- PILOT warm cold-start onboarding (arXiv:2508.21141)

Drop-in module for sub-15ms CPU routing overhead under non-stationary price/quality
shocks and cold-start arm onboarding. Uses hosted ``jev-1.16.0`` via
``fractalpus.jev_adapter`` when configured, with deterministic offline proxy fallback
when ``JEV_API_KEY`` is unset.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import contextlib
import contextvars
import hashlib
import math
import os
import pathlib
import sys
import time
from typing import Any

from fractalpus import jev_adapter
from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

__all__ = [
    "ArmMetrics",
    "ArmSpec",
    "CorrelationTracker",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "JevSurrogateScorer",
    "ParetoBandit",
    "ParetoPoint",
    "ReplaySummary",
    "RouteDecision",
    "SurrogateScore",
    "TraceStep",
    "TradeoffVector",
    "economics_provenance_scope",
    "parse_tradeoff_vector",
    "price_surrogate_call_usd",
    "replay_nonstationary_trace",
    "resolve_economics_provenance",
]


def _clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else (hi if value > hi else value)


def _validate_finite(name: str, value: float) -> float:
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return val


_VALID_PROVENANCES = frozenset({"live_execution", "dry_run", "synthetic_test"})
_ACTIVE_PROVENANCE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "fractalpus_economics_provenance",
    default=None,
)
_SUPPRESS_TELEMETRY_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar(
    "fractalpus_economics_suppress_telemetry_depth",
    default=0,
)


def is_economics_telemetry_suppressed() -> bool:
    """Return True when economics telemetry emission is suppressed in this context."""
    return _SUPPRESS_TELEMETRY_DEPTH.get() > 0


@contextlib.contextmanager
def suppress_economics_telemetry():
    """Temporarily suppress economics capability-ledger emissions in this context."""
    token = _SUPPRESS_TELEMETRY_DEPTH.set(_SUPPRESS_TELEMETRY_DEPTH.get() + 1)
    try:
        yield
    finally:
        _SUPPRESS_TELEMETRY_DEPTH.reset(token)


def resolve_economics_provenance(provenance: str | None = None) -> str:
    """Resolve and validate economics ledger provenance."""
    resolved = (
        provenance
        if provenance is not None
        else (_ACTIVE_PROVENANCE.get() or "live_execution")
    )
    if resolved not in _VALID_PROVENANCES:
        raise ValueError(
            f"provenance must be one of {sorted(_VALID_PROVENANCES)}, got {resolved!r}"
        )
    return resolved


@contextlib.contextmanager
def economics_provenance_scope(provenance: str):
    """Temporarily set active economics provenance in the current context."""
    if provenance not in _VALID_PROVENANCES:
        raise ValueError(
            f"provenance must be one of {sorted(_VALID_PROVENANCES)}, got {provenance!r}"
        )
    token = _ACTIVE_PROVENANCE.set(provenance)
    try:
        yield provenance
    finally:
        _ACTIVE_PROVENANCE.reset(token)


def _is_readonly_telemetry_context() -> bool:
    """Return True when invoked inside a strictly read-only radar call (explicit ops_dir)."""
    getframe = getattr(sys, "_getframe", None)
    if getframe is None:
        return False
    try:
        frame = getframe(1)
    except ValueError:
        return False
    depth = 0
    while frame is not None and depth < 16:
        if (
            frame.f_code.co_name == "compute_pareto_radar"
            and frame.f_globals.get("__name__") == "fractalpus.vitals.pareto_radar"
            and frame.f_locals.get("ops_dir") is not None
        ):
            return True
        frame = frame.f_back
        depth += 1
    return False


def _emit_pareto_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if is_economics_telemetry_suppressed() or _is_readonly_telemetry_context():
        return None
    resolved_provenance = resolve_economics_provenance(provenance)
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.economics.pareto_bandit"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": resolved_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"economics:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=resolved_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def price_surrogate_call_usd(input_tokens: int, output_tokens: int = 0) -> float:
    """Price a hosted Jev surrogate scoring call using SSOT TypeSafe Std 2027 rates."""
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("Token counts must be non-negative")
    estimated = estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
    if estimated is not None:
        return estimated
    return (
        input_tokens * TYPESAFE_STD_2027_INPUT_USD_PER_1M / 1_000_000.0
        + output_tokens * TYPESAFE_STD_2027_OUTPUT_USD_PER_1M / 1_000_000.0
    )


@dataclass(frozen=True, slots=True)
class TradeoffVector:
    """Normalized BaRP preference vector ``(w_quality, w_cost, w_latency)``."""

    w_quality: float = 0.6
    w_cost: float = 0.25
    w_latency: float = 0.15

    def __post_init__(self) -> None:
        wq = _validate_finite("w_quality", self.w_quality)
        wc = _validate_finite("w_cost", self.w_cost)
        wl = _validate_finite("w_latency", self.w_latency)
        if wq < 0.0 or wc < 0.0 or wl < 0.0:
            raise ValueError("TradeoffVector weights must be non-negative")
        total = wq + wc + wl
        if total <= 0.0:
            raise ValueError("TradeoffVector weights must sum to a positive value")
        object.__setattr__(self, "w_quality", wq / total)
        object.__setattr__(self, "w_cost", wc / total)
        object.__setattr__(self, "w_latency", wl / total)

    @classmethod
    def quality_first(cls) -> TradeoffVector:
        return cls(0.85, 0.10, 0.05)

    @classmethod
    def cost_first(cls) -> TradeoffVector:
        return cls(0.15, 0.80, 0.05)

    @classmethod
    def latency_first(cls) -> TradeoffVector:
        return cls(0.15, 0.05, 0.80)

    @classmethod
    def balanced(cls) -> TradeoffVector:
        return cls(0.50, 0.30, 0.20)

    def as_tuple(self) -> tuple[float, float, float]:
        return (self.w_quality, self.w_cost, self.w_latency)


def parse_tradeoff_vector(spec: str) -> TradeoffVector:
    """Parse a ``"q,c,l"`` string (e.g. from ``--tradeoff-vector``) into a normalized TradeoffVector."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Tradeoff vector spec must be a non-empty 'q,c,l' string")
    parts = [p.strip() for p in spec.split(",")]
    if len(parts) != 3:
        raise ValueError(f"Expected 3 comma-separated weights 'q,c,l', got {spec!r}")
    try:
        wq, wc, wl = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"Invalid float in tradeoff vector {spec!r}") from exc
    return TradeoffVector(w_quality=wq, w_cost=wc, w_latency=wl)


@dataclass(frozen=True, slots=True)
class SurrogateScore:
    """Result of scoring a candidate arm/output via hosted Jev or deterministic offline proxy."""

    score: float
    cost_usd: float
    source: str
    input_tokens: int = 0
    output_tokens: int = 0
    endpoint: str = HOSTED_JEV_ENDPOINT
    model_id: str = HOSTED_JEV_MODEL_ID


class JevSurrogateScorer:
    """Hosted ``jev-1.16.0`` surrogate scorer with deterministic offline proxy fallback."""

    def __init__(
        self,
        *,
        use_live_jev: bool = False,
        offline_proxy: Callable[[str, Mapping[str, Any]], float] | None = None,
        default_input_tokens: int = 256,
        default_output_tokens: int = 16,
    ) -> None:
        self.use_live_jev = bool(use_live_jev)
        self._offline_proxy = offline_proxy
        self.default_input_tokens = max(0, int(default_input_tokens))
        self.default_output_tokens = max(0, int(default_output_tokens))

    def is_live_available(self) -> bool:
        """Return True when live hosted Jev is enabled and configured via jev_adapter."""
        if not self.use_live_jev:
            return False
        if os.environ.get("JEV_API_KEY") == "":
            return False
        return bool(jev_adapter.is_configured())

    def score(
        self,
        arm_id: str,
        context: Mapping[str, Any] | None = None,
    ) -> SurrogateScore:
        """Compute a surrogate reward in ``[0.0, 1.0]`` and its TypeSafe Std 2027 dollar cost."""
        ctx = dict(context) if context is not None else {}
        if self.is_live_available():
            try:
                questions = [
                    {
                        "id": "surrogate_quality",
                        "type": "rubric",
                        "instructions": (
                            f"Rate expected task quality for arm {arm_id!r} on a 0 to 10 scale."
                        ),
                    }
                ]
                decision = jev_adapter.ask_pack(
                    {"arm_id": arm_id, "context": ctx},
                    questions,
                    model=HOSTED_JEV_MODEL_ID,
                    caller_scope="fractalpus.economics.pareto_bandit",
                    emit_receipt=False,
                )
                if getattr(decision, "status", None) == "ok":
                    raw = (getattr(decision, "answers", None) or {}).get("surrogate_quality")
                    numeric = float(raw) if isinstance(raw, (int, float)) else 5.0
                    norm_score = _clamp(numeric / 10.0 if numeric > 1.0 else numeric, 0.0, 1.0)
                    in_tok = int(getattr(decision, "input_tokens", None) or self.default_input_tokens)
                    out_tok = int(getattr(decision, "output_tokens", None) or self.default_output_tokens)
                    return SurrogateScore(
                        score=norm_score,
                        cost_usd=price_surrogate_call_usd(in_tok, out_tok),
                        source="hosted_jev",
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                    )
            except Exception:
                # Fail-safe to deterministic offline proxy without crashing routing.
                pass

        if self._offline_proxy is not None:
            proxy_val = _clamp(float(self._offline_proxy(arm_id, ctx)), 0.0, 1.0)
        else:
            digest = hashlib.sha256(f"{arm_id}:{sorted(ctx.items())}".encode("utf-8")).digest()
            proxy_val = 0.25 + 0.5 * (int.from_bytes(digest[:4], "big") / float(2**32 - 1))

        return SurrogateScore(
            score=proxy_val,
            cost_usd=price_surrogate_call_usd(self.default_input_tokens, self.default_output_tokens),
            source="offline_proxy",
            input_tokens=self.default_input_tokens,
            output_tokens=self.default_output_tokens,
        )


@dataclass(slots=True)
class CorrelationTracker:
    """Online exponentially-weighted empirical correlation and bias tracker."""

    gamma: float = 0.95
    weight: float = 0.0
    mean_d: float = 0.0
    mean_s: float = 0.0
    cov_ds: float = 0.0
    var_d: float = 0.0
    var_s: float = 0.0
    n_paired: int = 0

    def update(self, direct: float, surrogate: float) -> None:
        d = _validate_finite("direct", direct)
        s = _validate_finite("surrogate", surrogate)
        w_prev = self.weight * self.gamma
        w_new = w_prev + 1.0
        inv_w = 1.0 / w_new

        delta_d = d - self.mean_d
        delta_s = s - self.mean_s

        new_mean_d = self.mean_d + delta_d * inv_w
        new_mean_s = self.mean_s + delta_s * inv_w

        # Discounted second central moments
        self.cov_ds = (self.cov_ds * self.gamma * self.weight + delta_d * (s - new_mean_s)) * inv_w
        self.var_d = (self.var_d * self.gamma * self.weight + delta_d * (d - new_mean_d)) * inv_w
        self.var_s = (self.var_s * self.gamma * self.weight + delta_s * (s - new_mean_s)) * inv_w

        self.mean_d = new_mean_d
        self.mean_s = new_mean_s
        self.weight = w_new
        self.n_paired += 1

    @property
    def bias(self) -> float:
        if self.n_paired == 0:
            return 0.0
        return self.mean_s - self.mean_d

    @property
    def rho(self) -> float:
        if self.n_paired < 2:
            return 0.0
        denom = math.sqrt(max(0.0, self.var_d) * max(0.0, self.var_s))
        if denom <= 1e-12:
            return 0.0
        return _clamp(self.cov_ds / denom, -1.0, 1.0)


@dataclass(frozen=True, slots=True)
class ArmSpec:
    """Registration specification for a model/routing arm."""

    arm_id: str
    initial_cost_usd: float = 0.01
    initial_latency_ms: float = 500.0
    warm_surrogate_score: float | None = None


@dataclass(slots=True)
class ArmMetrics:
    """Mutable per-arm discounted statistics for decoupled prediction-mixing."""

    arm_id: str
    gamma_reward: float = 0.96
    gamma_corr: float = 0.95
    prior_strength: float = 4.0
    min_paired_for_corr: int = 5
    corr_fallback_threshold: float = 0.05

    direct_weight: float = 0.0
    direct_mean: float = 0.5
    surrogate_weight: float = 0.0
    surrogate_mean: float = 0.5
    cost_weight: float = 1.0
    cost_mean_usd: float = 0.01
    latency_weight: float = 1.0
    latency_mean_ms: float = 500.0
    n_pulls: int = 0
    n_direct: int = 0
    n_surrogate: int = 0
    corr: CorrelationTracker = field(default_factory=CorrelationTracker)

    def __post_init__(self) -> None:
        self.corr = CorrelationTracker(gamma=self.gamma_corr)

    def observe_surrogate(self, surrogate_reward: float) -> None:
        s = _clamp(_validate_finite("surrogate_reward", surrogate_reward), 0.0, 1.0)
        w_prev = self.surrogate_weight * self.gamma_reward
        w_new = w_prev + 1.0
        self.surrogate_mean = (self.surrogate_mean * w_prev + s) / w_new
        self.surrogate_weight = w_new
        self.n_surrogate += 1

    def observe(
        self,
        *,
        direct_reward: float | None = None,
        surrogate_reward: float | None = None,
        cost_usd: float | None = None,
        latency_ms: float | None = None,
    ) -> None:
        self.n_pulls += 1
        if direct_reward is not None:
            d = _clamp(_validate_finite("direct_reward", direct_reward), 0.0, 1.0)
            w_prev = self.direct_weight * self.gamma_reward
            w_new = w_prev + 1.0
            self.direct_mean = (self.direct_mean * w_prev + d) / w_new
            self.direct_weight = w_new
            self.n_direct += 1

        if surrogate_reward is not None:
            self.observe_surrogate(surrogate_reward)

        if direct_reward is not None and surrogate_reward is not None:
            self.corr.update(
                _clamp(float(direct_reward), 0.0, 1.0),
                _clamp(float(surrogate_reward), 0.0, 1.0),
            )

        if cost_usd is not None:
            c = max(0.0, _validate_finite("cost_usd", cost_usd))
            w_prev = self.cost_weight * self.gamma_reward
            w_new = w_prev + 1.0
            self.cost_mean_usd = (self.cost_mean_usd * w_prev + c) / w_new
            self.cost_weight = w_new

        if latency_ms is not None:
            lat = max(0.0, _validate_finite("latency_ms", latency_ms))
            w_prev = self.latency_weight * self.gamma_reward
            w_new = w_prev + 1.0
            self.latency_mean_ms = (self.latency_mean_ms * w_prev + lat) / w_new
            self.latency_weight = w_new

    def estimate_mixed_reward(
        self,
        global_corr: CorrelationTracker | None = None,
    ) -> tuple[float, float, float, bool]:
        """Return ``(mixed_reward, alpha, rho, fallback_active)``.

        ``mixed_reward = alpha * direct + (1 - alpha) * (surrogate - bias)``
        where ``alpha`` rises smoothly to ``1.0`` whenever surrogate-direct
        correlation drops below ``corr_fallback_threshold`` or turns negative.
        """
        # Use arm-level correlation once enough pairs exist; otherwise fall back to global tracker.
        tracker = self.corr
        if tracker.n_paired < self.min_paired_for_corr and global_corr is not None:
            if global_corr.n_paired >= self.min_paired_for_corr:
                tracker = global_corr

        rho = tracker.rho
        bias = tracker.bias
        debiased_surrogate = _clamp(self.surrogate_mean - bias, 0.0, 1.0)

        if self.n_surrogate == 0:
            return (self.direct_mean, 1.0, rho, False)

        if tracker.n_paired >= self.min_paired_for_corr:
            if rho <= self.corr_fallback_threshold:
                # Safe fallback to direct rewards under uncorrelated or adversarially inverted surrogates.
                return (self.direct_mean, 1.0, rho, True)
            alpha_base = self.direct_weight / (self.direct_weight + self.prior_strength)
            surrogate_weight = (1.0 - alpha_base) * (rho * rho)
            alpha = _clamp(1.0 - surrogate_weight, 0.0, 1.0)
            mixed = _clamp(alpha * self.direct_mean + (1.0 - alpha) * debiased_surrogate, 0.0, 1.0)
            return (mixed, alpha, rho, False)

        # Warm cold-start regime before correlation is established.
        if self.n_direct == 0:
            return (debiased_surrogate, 0.0, rho, False)
        alpha = _clamp(self.direct_weight / (self.direct_weight + self.prior_strength), 0.0, 1.0)
        mixed = _clamp(alpha * self.direct_mean + (1.0 - alpha) * debiased_surrogate, 0.0, 1.0)
        return (mixed, alpha, rho, False)


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Single routing decision emitted by ``ParetoBandit.select_arm``."""

    arm_id: str
    score: float
    mixed_reward: float
    alpha: float
    rho: float
    lambda_t: float
    tradeoff_vector: TradeoffVector
    cpu_route_ms: float
    surrogate_fallback_active: bool


class ParetoBandit:
    """Correlation-aware surrogate bandit with ParetoBandit primal-dual pacing & BaRP tradeoffs."""

    def __init__(
        self,
        arms: Sequence[ArmSpec | str] = (),
        *,
        target_budget_per_step: float = 0.01,
        tradeoff_vector: TradeoffVector | None = None,
        forgetting_gamma: float = 0.98,
        reward_gamma: float = 0.96,
        corr_gamma: float = 0.95,
        dual_step_size: float = 0.25,
        dual_cum_weight: float = 0.8,
        ucb_c: float = 0.22,
        prior_strength: float = 4.0,
        min_paired_for_corr: int = 5,
        corr_fallback_threshold: float = 0.05,
        surrogate_scorer: JevSurrogateScorer | None = None,
    ) -> None:
        if not (0.0 < forgetting_gamma <= 1.0):
            raise ValueError("forgetting_gamma must be in (0, 1]")
        if not (0.0 < reward_gamma <= 1.0):
            raise ValueError("reward_gamma must be in (0, 1]")
        if not (0.0 < corr_gamma <= 1.0):
            raise ValueError("corr_gamma must be in (0, 1]")
        if target_budget_per_step <= 0.0:
            raise ValueError("target_budget_per_step must be positive")

        self.target_budget_per_step = float(target_budget_per_step)
        self.tradeoff_vector = tradeoff_vector or TradeoffVector.balanced()
        self.forgetting_gamma = float(forgetting_gamma)
        self.reward_gamma = float(reward_gamma)
        self.corr_gamma = float(corr_gamma)
        self.dual_step_size = float(dual_step_size)
        self.dual_cum_weight = float(dual_cum_weight)
        self.ucb_c = float(ucb_c)
        self.prior_strength = float(prior_strength)
        self.min_paired_for_corr = int(min_paired_for_corr)
        self.corr_fallback_threshold = float(corr_fallback_threshold)
        self.surrogate_scorer = surrogate_scorer or JevSurrogateScorer(use_live_jev=False)

        self._arms: dict[str, ArmMetrics] = {}
        self._global_corr = CorrelationTracker(gamma=self.corr_gamma)
        self.lambda_t: float = 0.0
        self.total_steps: int = 0
        self.total_spend_usd: float = 0.0
        self.surrogate_fallback_triggered: bool = False

        for arm in arms:
            if isinstance(arm, str):
                self.register_arm(ArmSpec(arm_id=arm))
            else:
                self.register_arm(arm)

    @property
    def arm_ids(self) -> tuple[str, ...]:
        return tuple(self._arms.keys())

    @property
    def total_budget_usd(self) -> float:
        return self.total_steps * self.target_budget_per_step

    @property
    def budget_overshoot_pct(self) -> float:
        budget = self.total_budget_usd
        if budget <= 0.0:
            return 0.0
        return ((self.total_spend_usd - budget) / budget) * 100.0

    def register_arm(self, spec: ArmSpec) -> ArmMetrics:
        """Register or warm-onboard a new arm for cold-start convergence."""
        if not spec.arm_id:
            raise ValueError("arm_id must be non-empty")
        metrics = ArmMetrics(
            arm_id=spec.arm_id,
            gamma_reward=self.reward_gamma,
            gamma_corr=self.corr_gamma,
            prior_strength=self.prior_strength,
            min_paired_for_corr=self.min_paired_for_corr,
            corr_fallback_threshold=self.corr_fallback_threshold,
            cost_mean_usd=max(0.0, float(spec.initial_cost_usd)),
            latency_mean_ms=max(0.0, float(spec.initial_latency_ms)),
        )
        if spec.warm_surrogate_score is not None:
            metrics.observe_surrogate(spec.warm_surrogate_score)
        self._arms[spec.arm_id] = metrics
        return metrics

    def get_arm(self, arm_id: str) -> ArmMetrics:
        return self._arms[arm_id]

    def select_arm(
        self,
        *,
        tradeoff_vector: TradeoffVector | None = None,
        eligible_arms: Sequence[str] | None = None,
        prefer_pareto_frontier: bool = False,
    ) -> RouteDecision:
        """Select the optimal arm under BaRP tradeoffs and primal-dual budget pacing."""
        t0 = time.perf_counter()
        tv = tradeoff_vector or self.tradeoff_vector
        candidates = (
            [self._arms[a] for a in eligible_arms if a in self._arms]
            if eligible_arms is not None
            else list(self._arms.values())
        )
        if not candidates:
            raise ValueError("No eligible arms registered in ParetoBandit")

        if prefer_pareto_frontier:
            frontier_ids = {
                pt.arm_id
                for pt in self.pareto_frontier(
                    eligible_arms=[a.arm_id for a in candidates]
                )
            }
            filtered = [
                a for a in candidates if a.arm_id in frontier_ids or a.n_pulls == 0
            ]
            if filtered:
                candidates = filtered

        cost_scale = max(max(a.cost_mean_usd for a in candidates), self.target_budget_per_step, 1e-9)
        lat_scale = max(max(a.latency_mean_ms for a in candidates), 1.0)
        log_term = math.log(self.total_steps + 2.0)

        best_arm: ArmMetrics | None = None
        best_score = -math.inf
        best_meta = (0.5, 1.0, 0.0, False)

        for arm in candidates:
            mixed, alpha, rho, fallback = arm.estimate_mixed_reward(self._global_corr)
            if fallback:
                self.surrogate_fallback_triggered = True

            eff_n = arm.direct_weight if fallback else (arm.direct_weight + 0.5 * arm.surrogate_weight)
            ucb_bonus = self.ucb_c * math.sqrt(log_term / (eff_n + 1.0))
            q_score = _clamp(mixed + ucb_bonus, 0.0, 1.25)

            c_norm = arm.cost_mean_usd / cost_scale
            l_norm = arm.latency_mean_ms / lat_scale

            barp_utility = tv.w_quality * q_score - tv.w_cost * c_norm - tv.w_latency * l_norm
            dual_penalty = self.lambda_t * (arm.cost_mean_usd / self.target_budget_per_step)
            score = barp_utility - dual_penalty

            if score > best_score:
                best_score = score
                best_arm = arm
                best_meta = (mixed, alpha, rho, fallback)

        assert best_arm is not None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _emit_pareto_decision_effect(
            action="select_arm",
            consumer_id="fractalpus.routing.bandit_router",
            activation_mechanism="fractalpus.economics.pareto_bandit:ParetoBandit.select_arm",
            before=f"candidates:{len(candidates)}:lambda={self.lambda_t:.4f}",
            after=f"selected:{best_arm.arm_id}:score={best_score:.4f}",
            receipt_id=f"pareto_select:{best_arm.arm_id}:step={self.total_steps}",
            effective=True,
            detail={
                "arm_id": best_arm.arm_id,
                "candidates": len(candidates),
                "fallback_active": bool(best_meta[3]),
                "step": self.total_steps,
            },
        )
        return RouteDecision(
            arm_id=best_arm.arm_id,
            score=best_score,
            mixed_reward=best_meta[0],
            alpha=best_meta[1],
            rho=best_meta[2],
            lambda_t=self.lambda_t,
            tradeoff_vector=tv,
            cpu_route_ms=elapsed_ms,
            surrogate_fallback_active=best_meta[3],
        )

    def update(
        self,
        arm_id: str,
        *,
        direct_reward: float | None = None,
        surrogate_reward: float | None = None,
        cost_usd: float = 0.0,
        latency_ms: float | None = None,
        surrogate_cost_usd: float = 0.0,
    ) -> None:
        """Update arm estimates, correlation tracker, and primal-dual multiplier ``lambda_t``."""
        if arm_id not in self._arms:
            raise KeyError(f"Unknown arm_id: {arm_id!r}")
        arm = self._arms[arm_id]
        total_step_cost = max(0.0, float(cost_usd)) + max(0.0, float(surrogate_cost_usd))

        arm.observe(
            direct_reward=direct_reward,
            surrogate_reward=surrogate_reward,
            cost_usd=total_step_cost,
            latency_ms=latency_ms,
        )
        if direct_reward is not None and surrogate_reward is not None:
            self._global_corr.update(
                _clamp(float(direct_reward), 0.0, 1.0),
                _clamp(float(surrogate_reward), 0.0, 1.0),
            )
            if (
                self._global_corr.n_paired >= self.min_paired_for_corr
                and self._global_corr.rho <= self.corr_fallback_threshold
            ):
                self.surrogate_fallback_triggered = True

        prev_step = self.total_steps
        prev_lambda = self.lambda_t
        self.total_steps += 1
        self.total_spend_usd += total_step_cost

        # Horizon-free primal-dual update with geometric forgetting.
        inst_excess = (total_step_cost - self.target_budget_per_step) / self.target_budget_per_step
        cum_excess = (self.total_spend_usd - self.total_budget_usd) / self.target_budget_per_step
        eff_window = min(float(self.total_steps), 1.0 / max(1.0 - self.forgetting_gamma, 1e-4))
        cum_pressure = max(0.0, cum_excess) / max(1.0, eff_window * 0.25)

        self.lambda_t = max(
            0.0,
            self.forgetting_gamma * self.lambda_t
            + self.dual_step_size * inst_excess
            + self.dual_cum_weight * cum_pressure,
        )
        _emit_pareto_decision_effect(
            action="update",
            consumer_id="fractalpus.routing.bandit_state",
            activation_mechanism="fractalpus.economics.pareto_bandit:ParetoBandit.update",
            before=f"step:{prev_step}:lambda={prev_lambda:.4f}",
            after=f"step:{self.total_steps}:lambda={self.lambda_t:.4f}",
            receipt_id=f"pareto_update:{arm_id}:step={self.total_steps}",
            effective=True,
            detail={
                "arm_id": arm_id,
                "step": self.total_steps,
                "total_step_cost": round(total_step_cost, 8),
                "lambda_t": round(self.lambda_t, 6),
            },
        )

    def select_pareto_arm(
        self,
        *,
        tradeoff_vector: TradeoffVector | None = None,
        eligible_arms: Sequence[str] | None = None,
    ) -> RouteDecision:
        """Select the optimal arm preferring the non-dominated Pareto frontier."""
        return self.select_arm(
            tradeoff_vector=tradeoff_vector,
            eligible_arms=eligible_arms,
            prefer_pareto_frontier=True,
        )

    def compute_marginal_voi(
        self,
        arm_id: str,
        *,
        expected_task_value: float,
        tradeoff_vector: TradeoffVector | None = None,
        eligible_arms: Sequence[str] | None = None,
    ) -> float:
        """Compute marginal Value of Information (VOI) for pulling ``arm_id``."""
        if arm_id not in self._arms:
            raise KeyError(f"Unknown arm_id: {arm_id!r}")
        arm = self._arms[arm_id]
        tv = tradeoff_vector or self.tradeoff_vector
        if eligible_arms is not None:
            candidates = [self._arms[a] for a in eligible_arms if a in self._arms]
            if arm not in candidates:
                candidates.append(arm)
        else:
            candidates = list(self._arms.values())

        mixed, _alpha, _rho, fallback = arm.estimate_mixed_reward(self._global_corr)
        eff_n = arm.direct_weight if fallback else (arm.direct_weight + 0.5 * arm.surrogate_weight)
        uncertainty = math.sqrt(math.log(self.total_steps + 2.0) / (eff_n + 1.0))

        cost_scale = max(
            max(a.cost_mean_usd for a in candidates),
            self.target_budget_per_step,
            1e-9,
        )
        lat_scale = max(max(a.latency_mean_ms for a in candidates), 1.0)
        task_val = max(0.0, float(expected_task_value))

        expected_gain = task_val * (tv.w_quality * mixed + self.ucb_c * uncertainty)
        penalty = arm.cost_mean_usd + 0.1 * task_val * (
            tv.w_cost * (arm.cost_mean_usd / cost_scale)
            + tv.w_latency * (arm.latency_mean_ms / lat_scale)
        )
        return round(max(0.0, expected_gain - penalty), 10)

    def pareto_frontier(
        self,
        *,
        eligible_arms: Sequence[str] | None = None,
    ) -> list[ParetoPoint]:
        """Compute non-dominated (quality, cost, latency) frontier across registered arms."""
        arms = (
            [self._arms[a] for a in eligible_arms if a in self._arms]
            if eligible_arms is not None
            else list(self._arms.values())
        )
        points = [
            ParetoPoint(
                arm_id=a.arm_id,
                quality=a.estimate_mixed_reward(self._global_corr)[0],
                cost_usd=a.cost_mean_usd,
                latency_ms=a.latency_mean_ms,
                pulls=a.n_pulls,
            )
            for a in arms
        ]
        frontier: list[ParetoPoint] = []
        for p in points:
            dominated = False
            for q in points:
                if q.arm_id == p.arm_id:
                    continue
                if (
                    q.quality >= p.quality
                    and q.cost_usd <= p.cost_usd
                    and q.latency_ms <= p.latency_ms
                    and (
                        q.quality > p.quality
                        or q.cost_usd < p.cost_usd
                        or q.latency_ms < p.latency_ms
                    )
                ):
                    dominated = True
                    break
            if not dominated:
                frontier.append(p)
        frontier.sort(key=lambda pt: pt.cost_usd)
        return frontier

    def identify_dominated_arms(
        self,
        *,
        eligible_arms: Sequence[str] | None = None,
        min_pulls: int = 2,
        quality_margin: float = 0.03,
        cost_tolerance: float = 1.0,
    ) -> list[dict[str, Any]]:
        """Identify arms dominated on (quality, cost, latency) after ``min_pulls``.

        Returns a deterministic list of dicts sorted by ``arm_id``, pairing each
        dominated arm with its strongest dominator (highest quality, then
        lowest cost, then ``arm_id``).
        """
        if min_pulls < 0:
            raise ValueError("min_pulls must be non-negative")
        if quality_margin < 0.0:
            raise ValueError("quality_margin must be non-negative")
        if cost_tolerance <= 0.0:
            raise ValueError("cost_tolerance must be positive")

        if eligible_arms is not None:
            seen: set[str] = set()
            candidates: list[ArmMetrics] = []
            for arm_id in eligible_arms:
                if arm_id in seen or arm_id not in self._arms:
                    continue
                seen.add(arm_id)
                arm = self._arms[arm_id]
                if arm.n_pulls >= min_pulls:
                    candidates.append(arm)
        else:
            candidates = [a for a in self._arms.values() if a.n_pulls >= min_pulls]

        if len(candidates) < 2:
            return []

        qualities: dict[str, float] = {
            a.arm_id: a.estimate_mixed_reward(self._global_corr)[0] for a in candidates
        }

        dominated: list[dict[str, Any]] = []
        for p in candidates:
            p_q = qualities[p.arm_id]
            dominators: list[tuple[ArmMetrics, float, str]] = []
            for q in candidates:
                if q.arm_id == p.arm_id:
                    continue
                q_q = qualities[q.arm_id]
                strict_pareto = (
                    q_q >= p_q
                    and q.cost_mean_usd <= p.cost_mean_usd
                    and q.latency_mean_ms <= p.latency_mean_ms
                    and (q_q - p_q) >= quality_margin
                )
                tolerant_dom = (
                    q_q >= p_q + quality_margin
                    and q.cost_mean_usd <= p.cost_mean_usd * cost_tolerance
                    and q.latency_mean_ms <= p.latency_mean_ms * 1.10
                )
                if strict_pareto or tolerant_dom:
                    reason = (
                        "strict_pareto_dominated"
                        if strict_pareto
                        else "quality_cost_latency_dominated"
                    )
                    dominators.append((q, q_q, reason))

            if not dominators:
                continue

            best_q_arm, best_q_val, best_reason = min(
                dominators,
                key=lambda item: (-item[1], item[0].cost_mean_usd, item[0].arm_id),
            )
            dominated.append(
                {
                    "arm_id": p.arm_id,
                    "dominated_by": best_q_arm.arm_id,
                    "arm_quality": round(p_q, 6),
                    "dominator_quality": round(best_q_val, 6),
                    "quality_gap": round(best_q_val - p_q, 6),
                    "arm_cost_usd": round(p.cost_mean_usd, 8),
                    "dominator_cost_usd": round(best_q_arm.cost_mean_usd, 8),
                    "arm_latency_ms": round(p.latency_mean_ms, 3),
                    "dominator_latency_ms": round(best_q_arm.latency_mean_ms, 3),
                    "reason": best_reason,
                }
            )

        dominated.sort(key=lambda item: item["arm_id"])
        return dominated


@dataclass(frozen=True, slots=True)
class ParetoPoint:
    """Single point on the empirical (quality, cost, latency) Pareto frontier."""

    arm_id: str
    quality: float
    cost_usd: float
    latency_ms: float
    pulls: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "quality": round(self.quality, 6),
            "cost_usd": round(self.cost_usd, 8),
            "latency_ms": round(self.latency_ms, 3),
            "pulls": self.pulls,
        }


@dataclass(frozen=True, slots=True)
class TraceStep:
    """One step in a non-stationary replay trace."""

    rewards: Mapping[str, float]
    costs_usd: Mapping[str, float]
    latencies_ms: Mapping[str, float]
    surrogates: Mapping[str, float] | None = None
    register_arms: Sequence[ArmSpec] = ()
    surrogate_input_tokens: int = 256
    surrogate_output_tokens: int = 16


@dataclass(frozen=True, slots=True)
class ReplaySummary:
    """Summary metrics returned by ``replay_nonstationary_trace``."""

    budget_overshoot_pct: float
    cold_start_steps: int
    avg_cpu_route_ms: float
    mean_reward: float
    surrogate_fallback_triggered: bool
    pareto_frontier_points: list[dict[str, Any]]
    total_steps: int
    total_spend_usd: float
    total_budget_usd: float
    final_lambda: float
    arm_pull_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget_overshoot_pct": round(self.budget_overshoot_pct, 6),
            "cold_start_steps": self.cold_start_steps,
            "avg_cpu_route_ms": round(self.avg_cpu_route_ms, 6),
            "mean_reward": round(self.mean_reward, 6),
            "surrogate_fallback_triggered": self.surrogate_fallback_triggered,
            "pareto_frontier_points": list(self.pareto_frontier_points),
            "total_steps": self.total_steps,
            "total_spend_usd": round(self.total_spend_usd, 8),
            "total_budget_usd": round(self.total_budget_usd, 8),
            "final_lambda": round(self.final_lambda, 6),
            "arm_pull_counts": dict(self.arm_pull_counts),
        }


def _coerce_trace_step(raw: TraceStep | Mapping[str, Any]) -> TraceStep:
    if isinstance(raw, TraceStep):
        return raw
    reg_raw = raw.get("register_arms", ())
    reg_specs = tuple(
        ArmSpec(**item) if isinstance(item, Mapping) else item
        for item in reg_raw
    )
    return TraceStep(
        rewards=raw["rewards"],
        costs_usd=raw["costs_usd"],
        latencies_ms=raw["latencies_ms"],
        surrogates=raw.get("surrogates"),
        register_arms=reg_specs,
        surrogate_input_tokens=int(raw.get("surrogate_input_tokens", 256)),
        surrogate_output_tokens=int(raw.get("surrogate_output_tokens", 16)),
    )


def replay_nonstationary_trace(
    trace: Sequence[TraceStep | Mapping[str, Any]],
    *,
    initial_arms: Sequence[ArmSpec | str],
    target_budget_per_step: float = 0.01,
    tradeoff_vector: TradeoffVector | None = None,
    adversarial_invert_surrogate: bool = False,
    cold_start_arm: str | None = None,
    cold_start_convergence_tol: float = 0.08,
    forgetting_gamma: float = 0.98,
    dual_step_size: float = 0.25,
    dual_cum_weight: float = 0.8,
    ucb_c: float = 0.22,
) -> ReplaySummary:
    """Replay a non-stationary trace of arm rewards, costs, shocks, and surrogate predictions."""
    with economics_provenance_scope("synthetic_test"):
        bandit = ParetoBandit(
            arms=initial_arms,
            target_budget_per_step=target_budget_per_step,
            tradeoff_vector=tradeoff_vector,
            forgetting_gamma=forgetting_gamma,
            dual_step_size=dual_step_size,
            dual_cum_weight=dual_cum_weight,
            ucb_c=ucb_c,
        )

        total_reward = 0.0
        total_route_ms = 0.0
        pull_counts: dict[str, int] = {a: 0 for a in bandit.arm_ids}

        cold_start_registered_at: int | None = None
        cold_start_converged_steps: int = 0
        cold_start_converged: bool = False

        for step_idx, raw_step in enumerate(trace):
            step = _coerce_trace_step(raw_step)

            for spec in step.register_arms:
                bandit.register_arm(spec)
                pull_counts.setdefault(spec.arm_id, 0)
                if cold_start_arm is not None and spec.arm_id == cold_start_arm:
                    cold_start_registered_at = step_idx

            eligible = [a for a in bandit.arm_ids if a in step.rewards]
            decision = bandit.select_arm(eligible_arms=eligible)
            total_route_ms += decision.cpu_route_ms

            chosen = decision.arm_id
            pull_counts[chosen] = pull_counts.get(chosen, 0) + 1

            direct_r = float(step.rewards[chosen])
            cost_usd = float(step.costs_usd[chosen])
            latency_ms = float(step.latencies_ms[chosen])

            surr_r: float | None = None
            surr_cost_usd = 0.0
            if step.surrogates is not None and chosen in step.surrogates:
                raw_s = float(step.surrogates[chosen])
                surr_r = (1.0 - _clamp(raw_s, 0.0, 1.0)) if adversarial_invert_surrogate else raw_s
                surr_cost_usd = price_surrogate_call_usd(
                    step.surrogate_input_tokens,
                    step.surrogate_output_tokens,
                )

            bandit.update(
                chosen,
                direct_reward=direct_r,
                surrogate_reward=surr_r,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                surrogate_cost_usd=surr_cost_usd,
            )
            total_reward += direct_r

            if (
                cold_start_arm is not None
                and cold_start_registered_at is not None
                and not cold_start_converged
                and cold_start_arm in step.rewards
            ):
                arm_metrics = bandit.get_arm(cold_start_arm)
                if arm_metrics.n_direct >= 3:
                    est_r = arm_metrics.estimate_mixed_reward(bandit._global_corr)[0]
                    true_r = float(step.rewards[cold_start_arm])
                    if abs(est_r - true_r) <= cold_start_convergence_tol:
                        cold_start_converged = True
                        cold_start_converged_steps = (step_idx - cold_start_registered_at) + 1

        n_steps = len(trace)
        if cold_start_arm is not None and cold_start_registered_at is not None and not cold_start_converged:
            cold_start_converged_steps = n_steps - cold_start_registered_at

        return ReplaySummary(
            budget_overshoot_pct=bandit.budget_overshoot_pct,
            cold_start_steps=cold_start_converged_steps,
            avg_cpu_route_ms=(total_route_ms / n_steps) if n_steps > 0 else 0.0,
            mean_reward=(total_reward / n_steps) if n_steps > 0 else 0.0,
            surrogate_fallback_triggered=bandit.surrogate_fallback_triggered,
            pareto_frontier_points=[pt.to_dict() for pt in bandit.pareto_frontier()],
            total_steps=n_steps,
            total_spend_usd=bandit.total_spend_usd,
            total_budget_usd=bandit.total_budget_usd,
            final_lambda=bandit.lambda_t,
            arm_pull_counts=pull_counts,
        )
