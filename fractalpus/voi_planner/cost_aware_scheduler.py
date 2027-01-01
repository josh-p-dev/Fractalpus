"""Cost-aware Value-of-Information (VOI) 4-tier SmartScript dispatch scheduler.

Pure-Python 3.10+ stdlib implementation supporting:
- Generic 4-tier execution stack (S0, S1, S2, S2.5) with config injection
- Expected VOI scoring net of token, latency, and USD cost
- Budget envelope tracking (USD, tokens, latency) with downgrade/deferral
- Real backpressure signals (RAM usage, latency spikes, HTTP 429, Retry-After)
- Historical tier effectiveness (rolling success rate & calibration)
- Honest provenance receipts (live_execution | dry_run | synthetic_test)
- JSON CLI entrypoint for dry-run dispatch planning
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


class DispatchTier(str, Enum):
    """Generic 4-tier SmartScript execution stack."""

    S0 = "S0"
    S1 = "S1"
    S2 = "S2"
    S2_5 = "S2.5"

    @property
    def is_remote(self) -> bool:
        """Whether this tier invokes a remote/hosted execution backend."""
        return self is not DispatchTier.S0


class ProvenanceMode(str, Enum):
    """Explicit provenance mode for dispatch receipts."""

    LIVE_EXECUTION = "live_execution"
    DRY_RUN = "dry_run"
    SYNTHETIC_TEST = "synthetic_test"


@dataclass(frozen=True)
class CostEstimate:
    """Estimated resource consumption for executing a task on a tier."""

    tokens: int
    latency_ms: float
    usd: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens": self.tokens,
            "latency_ms": round(self.latency_ms, 3),
            "usd": round(self.usd, 8),
        }


@dataclass(frozen=True)
class TierProfile:
    """Configurable profile describing a single execution tier."""

    tier: DispatchTier
    description: str
    base_tokens: int
    base_latency_ms: float
    base_usd: float
    capability_score: float
    risk_handling_score: float
    default_success_rate: float = 0.85
    default_calibration: float = 0.85


@dataclass(frozen=True)
class TierStats:
    """Historical effectiveness metrics for a tier."""

    success_rate: float
    calibration_score: float = 1.0
    sample_count: int = 0

    def effectiveness_multiplier(self, default_rate: float) -> float:
        """Blend observed effectiveness with the tier prior based on sample count."""
        weight = min(1.0, self.sample_count / 10.0) if self.sample_count > 0 else 0.0
        blended_rate = (1.0 - weight) * default_rate + weight * _clamp(
            self.success_rate, 0.0, 1.0
        )
        blended_cal = (1.0 - weight) * 0.9 + weight * _clamp(
            self.calibration_score, 0.0, 1.0
        )
        return _clamp(0.65 * blended_rate + 0.35 * blended_cal, 0.05, 1.2)


@dataclass(frozen=True)
class CostWeights:
    """Normalization weights converting raw cost into VOI cost units."""

    usd_weight: float = 10.0
    token_weight: float = 0.00002
    latency_weight: float = 0.00005

    def normalize(self, cost: CostEstimate) -> float:
        return (
            self.usd_weight * cost.usd
            + self.token_weight * cost.tokens
            + self.latency_weight * cost.latency_ms
        )


@dataclass
class BudgetEnvelope:
    """Configurable budget envelope across USD, tokens, and latency."""

    max_usd: float | None = None
    max_tokens: int | None = None
    max_latency_ms: float | None = None
    spent_usd: float = 0.0
    spent_tokens: int = 0
    spent_latency_ms: float = 0.0

    def remaining_usd(self) -> float | None:
        if self.max_usd is None:
            return None
        return max(0.0, self.max_usd - self.spent_usd)

    def remaining_tokens(self) -> int | None:
        if self.max_tokens is None:
            return None
        return max(0, self.max_tokens - self.spent_tokens)

    def remaining_latency_ms(self) -> float | None:
        if self.max_latency_ms is None:
            return None
        return max(0.0, self.max_latency_ms - self.spent_latency_ms)

    def check_affordability(self, cost: CostEstimate) -> tuple[bool, str | None]:
        """Return (affordable, reason_if_not)."""
        rem_usd = self.remaining_usd()
        if rem_usd is not None and cost.usd > rem_usd:
            return False, "usd_budget_exceeded"
        rem_tokens = self.remaining_tokens()
        if rem_tokens is not None and cost.tokens > rem_tokens:
            return False, "token_budget_exceeded"
        rem_lat = self.remaining_latency_ms()
        if rem_lat is not None and cost.latency_ms > rem_lat:
            return False, "latency_budget_exceeded"
        return True, None

    def record_spend(self, cost: CostEstimate) -> None:
        self.spent_usd += cost.usd
        self.spent_tokens += cost.tokens
        self.spent_latency_ms += cost.latency_ms

    def status_dict(self) -> dict[str, Any]:
        return {
            "max_usd": self.max_usd,
            "spent_usd": round(self.spent_usd, 8),
            "remaining_usd": (
                round(self.remaining_usd(), 8) if self.max_usd is not None else None
            ),
            "max_tokens": self.max_tokens,
            "spent_tokens": self.spent_tokens,
            "remaining_tokens": self.remaining_tokens(),
            "max_latency_ms": self.max_latency_ms,
            "spent_latency_ms": round(self.spent_latency_ms, 3),
            "remaining_latency_ms": (
                round(self.remaining_latency_ms(), 3)
                if self.max_latency_ms is not None
                else None
            ),
        }


@dataclass(frozen=True)
class BackpressureSignal:
    """Real runtime backpressure signals governing tier eligibility and deferral."""

    ram_usage_ratio: float = 0.0
    ram_pressure_threshold: float = 0.85
    latency_spike_ratio: float = 1.0
    latency_spike_threshold: float = 2.0
    http_429: bool = False
    retry_after_seconds: float | None = None

    @property
    def rate_limited(self) -> bool:
        return self.http_429 or (
            self.retry_after_seconds is not None and self.retry_after_seconds > 0
        )

    @property
    def high_ram_pressure(self) -> bool:
        return self.ram_usage_ratio >= self.ram_pressure_threshold

    @property
    def latency_spike(self) -> bool:
        return self.latency_spike_ratio >= self.latency_spike_threshold

    def status_dict(self) -> dict[str, Any]:
        return {
            "ram_usage_ratio": round(self.ram_usage_ratio, 4),
            "ram_pressure_threshold": round(self.ram_pressure_threshold, 4),
            "high_ram_pressure": self.high_ram_pressure,
            "latency_spike_ratio": round(self.latency_spike_ratio, 4),
            "latency_spike_threshold": round(self.latency_spike_threshold, 4),
            "latency_spike": self.latency_spike,
            "http_429": self.http_429,
            "retry_after_seconds": self.retry_after_seconds,
            "rate_limited": self.rate_limited,
        }


@dataclass(frozen=True)
class DispatchTask:
    """Task characteristics used to score VOI across tiers."""

    task_id: str
    uncertainty: float
    risk: float = 0.0
    irreversible: bool = False
    value_weight: float = 1.0
    estimated_complexity: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RejectedAlternative:
    """Non-chosen tier candidate with its VOI score and delta relative to chosen."""

    tier: str
    voi_score: float
    voi_delta: float | None
    reason: str
    cost_estimate: CostEstimate

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "voi_score": round(self.voi_score, 6),
            "voi_delta": round(self.voi_delta, 6) if self.voi_delta is not None else None,
            "reason": self.reason,
            "cost_estimate": self.cost_estimate.to_dict(),
        }


@dataclass(frozen=True)
class DispatchReceipt:
    """Structured honest provenance receipt for a dispatch decision."""

    provenance_mode: ProvenanceMode
    task_id: str
    timestamp_utc: str
    chosen_tier: str | None
    fallback_chain: list[str]
    chosen_voi_score: float | None
    deferred: bool
    defer_reason: str | None
    retry_after_seconds: float | None
    cost_estimate: CostEstimate | None
    budget_status: dict[str, Any]
    backpressure_status: dict[str, Any]
    rejected_alternatives: list[RejectedAlternative]
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "provenance_mode": self.provenance_mode.value,
            "task_id": self.task_id,
            "timestamp_utc": self.timestamp_utc,
            "chosen_tier": self.chosen_tier,
            "fallback_chain": list(self.fallback_chain),
            "chosen_voi_score": (
                round(self.chosen_voi_score, 6)
                if self.chosen_voi_score is not None
                else None
            ),
            "deferred": self.deferred,
            "defer_reason": self.defer_reason,
            "retry_after_seconds": self.retry_after_seconds,
            "cost_estimate": (
                self.cost_estimate.to_dict() if self.cost_estimate is not None else None
            ),
            "budget_status": self.budget_status,
            "backpressure_status": self.backpressure_status,
            "rejected_alternatives": [
                alt.to_dict() for alt in self.rejected_alternatives
            ],
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class _TierEvaluation:
    profile: TierProfile
    cost: CostEstimate
    expected_info_gain: float
    normalized_cost: float
    voi_score: float
    eligible: bool
    reject_reason: str | None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def default_tier_profiles() -> dict[DispatchTier, TierProfile]:
    """Return generic default profiles for the 4-tier SmartScript stack."""
    return {
        DispatchTier.S0: TierProfile(
            tier=DispatchTier.S0,
            description="Deterministic local zero-cost execution",
            base_tokens=0,
            base_latency_ms=10.0,
            base_usd=0.0,
            capability_score=0.35,
            risk_handling_score=0.25,
            default_success_rate=0.95,
            default_calibration=0.95,
        ),
        DispatchTier.S1: TierProfile(
            tier=DispatchTier.S1,
            description="Hosted System-1 fast calibrated judgment",
            base_tokens=500,
            base_latency_ms=250.0,
            base_usd=0.002,
            capability_score=0.65,
            risk_handling_score=0.55,
            default_success_rate=0.88,
            default_calibration=0.90,
        ),
        DispatchTier.S2: TierProfile(
            tier=DispatchTier.S2,
            description="System-2 deep analytical reasoning",
            base_tokens=2500,
            base_latency_ms=1800.0,
            base_usd=0.015,
            capability_score=0.88,
            risk_handling_score=0.82,
            default_success_rate=0.85,
            default_calibration=0.86,
        ),
        DispatchTier.S2_5: TierProfile(
            tier=DispatchTier.S2_5,
            description="Full Harness agent execution",
            base_tokens=8000,
            base_latency_ms=6000.0,
            base_usd=0.060,
            capability_score=1.00,
            risk_handling_score=0.98,
            default_success_rate=0.82,
            default_calibration=0.84,
        ),
    }


class CostAwareVOIScheduler:
    """Cost-aware VOI dispatch scheduler across S0, S1, S2, and S2.5."""

    def __init__(
        self,
        profiles: Mapping[DispatchTier, TierProfile] | None = None,
        cost_weights: CostWeights | None = None,
        tier_history: Mapping[DispatchTier, TierStats] | None = None,
        provenance_mode: ProvenanceMode = ProvenanceMode.DRY_RUN,
    ) -> None:
        self.profiles: dict[DispatchTier, TierProfile] = dict(
            profiles if profiles is not None else default_tier_profiles()
        )
        self.cost_weights: CostWeights = (
            cost_weights if cost_weights is not None else CostWeights()
        )
        self.tier_history: dict[DispatchTier, TierStats] = dict(tier_history or {})
        self.provenance_mode: ProvenanceMode = provenance_mode

    def estimate_cost(self, profile: TierProfile, task: DispatchTask) -> CostEstimate:
        """Estimate token, latency, and USD cost scaled by task complexity."""
        scale = max(0.25, task.estimated_complexity)
        return CostEstimate(
            tokens=round(profile.base_tokens * scale),
            latency_ms=profile.base_latency_ms * scale,
            usd=profile.base_usd * scale,
        )

    def _compute_info_gain(self, profile: TierProfile, task: DispatchTask) -> float:
        uncertainty = _clamp(task.uncertainty, 0.0, 1.0)
        risk = _clamp(task.risk, 0.0, 1.0)
        effective_risk = min(1.0, risk + (0.25 if task.irreversible else 0.0))

        stats = self.tier_history.get(profile.tier)
        effectiveness = (
            stats.effectiveness_multiplier(profile.default_success_rate)
            if stats is not None
            else (
                0.65 * profile.default_success_rate
                + 0.35 * profile.default_calibration
            )
        )

        # Combine uncertainty resolution and risk mitigation contributions.
        uncertainty_gain = uncertainty * profile.capability_score
        risk_gain = effective_risk * profile.risk_handling_score
        baseline_gain = 0.25 * profile.capability_score
        raw_gain = (0.55 * uncertainty_gain + 0.45 * risk_gain + baseline_gain)
        return raw_gain * effectiveness

    def _evaluate_tier(
        self,
        profile: TierProfile,
        task: DispatchTask,
        budget: BudgetEnvelope,
        backpressure: BackpressureSignal,
    ) -> _TierEvaluation:
        cost = self.estimate_cost(profile, task)
        info_gain = self._compute_info_gain(profile, task)
        norm_cost = self.cost_weights.normalize(cost)
        voi_score = info_gain * task.value_weight - norm_cost

        eligible = True
        reject_reason: str | None = None

        # Backpressure: HTTP 429 / Retry-After blocks remote tiers.
        if backpressure.rate_limited and profile.tier.is_remote:
            eligible = False
            reject_reason = "rate_limited_429"
        # Backpressure: high RAM pressure defers the heaviest full-harness tier.
        elif backpressure.high_ram_pressure and profile.tier is DispatchTier.S2_5:
            eligible = False
            reject_reason = "high_ram_pressure"
        # Backpressure: latency spikes penalize/block high-latency remote tiers.
        elif backpressure.latency_spike and profile.tier in (
            DispatchTier.S2,
            DispatchTier.S2_5,
        ):
            eligible = False
            reject_reason = "latency_spike_backpressure"
        else:
            affordable, budget_reason = budget.check_affordability(cost)
            if not affordable:
                eligible = False
                reject_reason = budget_reason

        return _TierEvaluation(
            profile=profile,
            cost=cost,
            expected_info_gain=info_gain,
            normalized_cost=norm_cost,
            voi_score=voi_score,
            eligible=eligible,
            reject_reason=reject_reason,
        )

    def schedule(
        self,
        task: DispatchTask,
        budget: BudgetEnvelope | None = None,
        backpressure: BackpressureSignal | None = None,
        provenance_mode: ProvenanceMode | None = None,
    ) -> DispatchReceipt:
        """Select optimal tier, fallback chain, and emit an honest provenance receipt."""
        active_budget = budget if budget is not None else BudgetEnvelope()
        active_bp = backpressure if backpressure is not None else BackpressureSignal()
        mode = provenance_mode if provenance_mode is not None else self.provenance_mode
        now_utc = datetime.now(timezone.utc).isoformat()

        evaluations = [
            self._evaluate_tier(profile, task, active_budget, active_bp)
            for profile in self.profiles.values()
        ]
        evaluations.sort(key=lambda item: item.voi_score, reverse=True)

        eligible = [ev for ev in evaluations if ev.eligible]

        # If rate-limited and task is high risk/irreversible, defer rather than
        # silently downgrading to S0 when S0 cannot safely handle the risk.
        if (
            active_bp.rate_limited
            and (task.irreversible or task.risk >= 0.6 or task.uncertainty >= 0.7)
            and eligible
            and all(ev.profile.tier is DispatchTier.S0 for ev in eligible)
        ):
            rejected = [
                RejectedAlternative(
                    tier=ev.profile.tier.value,
                    voi_score=ev.voi_score,
                    voi_delta=None,
                    reason=ev.reject_reason or "insufficient_safety_under_backpressure",
                    cost_estimate=ev.cost,
                )
                for ev in evaluations
            ]
            retry_after = (
                active_bp.retry_after_seconds
                if active_bp.retry_after_seconds is not None
                else 30.0
            )
            return DispatchReceipt(
                provenance_mode=mode,
                task_id=task.task_id,
                timestamp_utc=now_utc,
                chosen_tier=None,
                fallback_chain=[],
                chosen_voi_score=None,
                deferred=True,
                defer_reason="rate_limited_429_defer",
                retry_after_seconds=retry_after,
                cost_estimate=None,
                budget_status=active_budget.status_dict(),
                backpressure_status=active_bp.status_dict(),
                rejected_alternatives=rejected,
                rationale=(
                    f"Deferred task {task.task_id} due to HTTP 429/Retry-After "
                    f"({retry_after}s); risk/uncertainty too high for S0 downgrade."
                ),
            )

        if not eligible:
            if active_bp.rate_limited:
                defer_reason = "rate_limited_429_defer"
                retry_after = (
                    active_bp.retry_after_seconds
                    if active_bp.retry_after_seconds is not None
                    else 30.0
                )
            elif active_bp.high_ram_pressure:
                defer_reason = "high_ram_pressure_defer"
                retry_after = None
            elif active_bp.latency_spike:
                defer_reason = "latency_spike_defer"
                retry_after = None
            else:
                defer_reason = "budget_exhausted"
                retry_after = None

            rejected = [
                RejectedAlternative(
                    tier=ev.profile.tier.value,
                    voi_score=ev.voi_score,
                    voi_delta=None,
                    reason=ev.reject_reason or "ineligible",
                    cost_estimate=ev.cost,
                )
                for ev in evaluations
            ]
            return DispatchReceipt(
                provenance_mode=mode,
                task_id=task.task_id,
                timestamp_utc=now_utc,
                chosen_tier=None,
                fallback_chain=[],
                chosen_voi_score=None,
                deferred=True,
                defer_reason=defer_reason,
                retry_after_seconds=retry_after,
                cost_estimate=None,
                budget_status=active_budget.status_dict(),
                backpressure_status=active_bp.status_dict(),
                rejected_alternatives=rejected,
                rationale=(
                    f"Deferred task {task.task_id}: no eligible tiers "
                    f"({defer_reason})."
                ),
            )

        chosen = eligible[0]
        fallback_chain = [ev.profile.tier.value for ev in eligible[1:]]
        rejected = [
            RejectedAlternative(
                tier=ev.profile.tier.value,
                voi_score=ev.voi_score,
                voi_delta=ev.voi_score - chosen.voi_score,
                reason=ev.reject_reason or "lower_voi",
                cost_estimate=ev.cost,
            )
            for ev in evaluations
            if ev.profile.tier is not chosen.profile.tier
        ]

        rationale = (
            f"Selected {chosen.profile.tier.value} for task {task.task_id} "
            f"(voi={chosen.voi_score:.4f}, info_gain={chosen.expected_info_gain:.4f}, "
            f"cost={chosen.normalized_cost:.4f}, uncertainty={task.uncertainty:.2f}, "
            f"risk={task.risk:.2f}, irreversible={task.irreversible})."
        )
        return DispatchReceipt(
            provenance_mode=mode,
            task_id=task.task_id,
            timestamp_utc=now_utc,
            chosen_tier=chosen.profile.tier.value,
            fallback_chain=fallback_chain,
            chosen_voi_score=chosen.voi_score,
            deferred=False,
            defer_reason=None,
            retry_after_seconds=None,
            cost_estimate=chosen.cost,
            budget_status=active_budget.status_dict(),
            backpressure_status=active_bp.status_dict(),
            rejected_alternatives=rejected,
            rationale=rationale,
        )


def _parse_tier(raw: str) -> DispatchTier:
    for tier in DispatchTier:
        if tier.value == raw or tier.name == raw:
            return tier
    raise ValueError(f"Unknown dispatch tier: {raw!r}")


def _parse_provenance(raw: str) -> ProvenanceMode:
    for mode in ProvenanceMode:
        if mode.value == raw or mode.name == raw:
            return mode
    raise ValueError(f"Unknown provenance mode: {raw!r}")


def _load_payload(source: str) -> dict[str, Any]:
    if source == "-":
        return json.loads(sys.stdin.read())
    return json.loads(Path(source).read_text(encoding="utf-8"))


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for dry-run JSON VOI dispatch planning."""
    parser = argparse.ArgumentParser(
        description="Cost-aware VOI 4-tier SmartScript dispatch scheduler"
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to JSON input file, or '-' to read from stdin.",
    )
    parser.add_argument(
        "--provenance-mode",
        default=ProvenanceMode.DRY_RUN.value,
        choices=[m.value for m in ProvenanceMode],
        help="Explicit provenance mode recorded in emitted receipt(s).",
    )
    args = parser.parse_args(argv)

    try:
        payload = _load_payload(args.input)
        mode = _parse_provenance(args.provenance_mode)

        budget_raw = payload.get("budget") or {}
        budget = BudgetEnvelope(
            max_usd=budget_raw.get("max_usd"),
            max_tokens=budget_raw.get("max_tokens"),
            max_latency_ms=budget_raw.get("max_latency_ms"),
            spent_usd=float(budget_raw.get("spent_usd", 0.0)),
            spent_tokens=int(budget_raw.get("spent_tokens", 0)),
            spent_latency_ms=float(budget_raw.get("spent_latency_ms", 0.0)),
        )

        bp_raw = payload.get("backpressure") or {}
        backpressure = BackpressureSignal(
            ram_usage_ratio=float(bp_raw.get("ram_usage_ratio", 0.0)),
            ram_pressure_threshold=float(bp_raw.get("ram_pressure_threshold", 0.85)),
            latency_spike_ratio=float(bp_raw.get("latency_spike_ratio", 1.0)),
            latency_spike_threshold=float(bp_raw.get("latency_spike_threshold", 2.0)),
            http_429=bool(bp_raw.get("http_429", False)),
            retry_after_seconds=bp_raw.get("retry_after_seconds"),
        )

        history: dict[DispatchTier, TierStats] = {}
        for tier_key, stats_raw in (payload.get("tier_history") or {}).items():
            history[_parse_tier(tier_key)] = TierStats(
                success_rate=float(stats_raw["success_rate"]),
                calibration_score=float(stats_raw.get("calibration_score", 1.0)),
                sample_count=int(stats_raw.get("sample_count", 0)),
            )

        scheduler = CostAwareVOIScheduler(
            tier_history=history,
            provenance_mode=mode,
        )

        raw_tasks = payload.get("tasks")
        if raw_tasks is None:
            raw_tasks = [payload["task"]]

        receipts: list[dict[str, Any]] = []
        for item in raw_tasks:
            task = DispatchTask(
                task_id=str(item["task_id"]),
                uncertainty=float(item["uncertainty"]),
                risk=float(item.get("risk", 0.0)),
                irreversible=bool(item.get("irreversible", False)),
                value_weight=float(item.get("value_weight", 1.0)),
                estimated_complexity=float(item.get("estimated_complexity", 1.0)),
                metadata=dict(item.get("metadata") or {}),
            )
            receipt = scheduler.schedule(
                task,
                budget=budget,
                backpressure=backpressure,
                provenance_mode=mode,
            )
            receipts.append(receipt.to_dict())

        output: dict[str, Any] = (
            receipts[0] if "task" in payload and "tasks" not in payload else {"receipts": receipts}
        )
        print(json.dumps(output, indent=2))
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
