"""Multi-Seat 4-Gear (S0/S1/S2/S2.5) ROI & Token/Latency Scorer (#7539, Part of #7535).

Pure-stdlib economic and latency scorer modeling concurrent real-computer
execution across four capability gears:
  - S0: Deterministic native/Blood/stdlib zero-token execution
  - S1: System-1 calibrated triage (MODEL_SLUG_JEV_1_16_0)
  - S2: System-2 fast reasoning/planner (MODEL_SLUG_DEEPSEEK_V4_1_FLASH)
  - S2.5: Harness/agentic escalation
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.feature_bench.swe_lancer_economic_scorer import (
    DEFAULT_EPSILON,
    _require_finite_float,
    _safe_finite,
)

SCHEMA_VERSION = "1.0"
MODEL_SLUG_DEEPSEEK_V4_1_FLASH: str = "deepseek-v4.1-flash-1214:floor"

GEAR_S0 = "S0"
GEAR_S1 = "S1"
GEAR_S2 = "S2"
GEAR_S2_5 = "S2.5"
GEAR_ORDER: tuple[str, ...] = (GEAR_S0, GEAR_S1, GEAR_S2, GEAR_S2_5)


@dataclass(frozen=True)
class GearSpec:
    """Metadata descriptor for one execution gear."""

    gear: str
    label: str
    model_slug: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear": self.gear,
            "label": self.label,
            "model_slug": self.model_slug,
            "description": self.description,
        }


FOUR_GEAR_SPECS: dict[str, GearSpec] = {
    GEAR_S0: GearSpec(
        gear=GEAR_S0,
        label="Deterministic S0",
        model_slug="native/stdlib",
        description="Zero-token native, Blood, or stdlib deterministic execution.",
    ),
    GEAR_S1: GearSpec(
        gear=GEAR_S1,
        label="System-1 Triage",
        model_slug=MODEL_SLUG_JEV_1_16_0,
        description="Calibrated System-1 triage and scoring.",
    ),
    GEAR_S2: GearSpec(
        gear=GEAR_S2,
        label="System-2 Fast Planner",
        model_slug=MODEL_SLUG_DEEPSEEK_V4_1_FLASH,
        description="Fast System-2 reasoning and planning.",
    ),
    GEAR_S2_5: GearSpec(
        gear=GEAR_S2_5,
        label="Harness Escalation",
        model_slug="harness/agentic",
        description="Full agentic harness escalation baseline.",
    ),
}


@dataclass(frozen=True)
class GearExecutionEvent:
    """Single gear execution event inside a real-computer seat session."""

    seat_id: str
    session_id: str
    gear: str
    tokens_used: float
    latency_ms: float
    cost_usd: float
    baseline_tokens: float = 0.0
    baseline_latency_ms: float = 0.0
    baseline_cost_usd: float = 0.0
    freshness_score: float = 1.0
    passed: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.gear not in FOUR_GEAR_SPECS:
            raise ValueError(f"Unknown gear {self.gear!r}; expected one of {GEAR_ORDER}")
        if not isinstance(self.seat_id, str) or not self.seat_id.strip():
            raise ValueError("seat_id must be a non-empty string")
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError("session_id must be a non-empty string")

        tokens = _require_finite_float(self.tokens_used, "tokens_used", allow_negative=False)
        latency = _require_finite_float(self.latency_ms, "latency_ms", allow_negative=False)
        cost = _require_finite_float(self.cost_usd, "cost_usd", allow_negative=False)
        b_tokens = _require_finite_float(
            self.baseline_tokens, "baseline_tokens", allow_negative=False
        )
        b_latency = _require_finite_float(
            self.baseline_latency_ms, "baseline_latency_ms", allow_negative=False
        )
        b_cost = _require_finite_float(
            self.baseline_cost_usd, "baseline_cost_usd", allow_negative=False
        )
        freshness = _require_finite_float(
            self.freshness_score, "freshness_score", allow_negative=False
        )
        if freshness > 1.0:
            raise ValueError(f"freshness_score must be in [0.0, 1.0], got {freshness}")

        object.__setattr__(self, "tokens_used", tokens)
        object.__setattr__(self, "latency_ms", latency)
        object.__setattr__(self, "cost_usd", cost)
        object.__setattr__(self, "baseline_tokens", b_tokens)
        object.__setattr__(self, "baseline_latency_ms", b_latency)
        object.__setattr__(self, "baseline_cost_usd", b_cost)
        object.__setattr__(self, "freshness_score", freshness)
        object.__setattr__(self, "passed", bool(self.passed))


@dataclass(frozen=True)
class GearSeatSummary:
    """Aggregated metrics for a single gear across all seats."""

    gear: str
    model_slug: str
    event_count: int
    passed_count: int
    hit_rate: float
    total_tokens: float
    total_latency_ms: float
    total_cost_usd: float
    tokens_saved: float
    latency_saved_ms: float
    cost_saved_usd: float
    mean_freshness: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear": self.gear,
            "model_slug": self.model_slug,
            "event_count": self.event_count,
            "passed_count": self.passed_count,
            "hit_rate": self.hit_rate,
            "total_tokens": self.total_tokens,
            "total_latency_ms": self.total_latency_ms,
            "total_cost_usd": self.total_cost_usd,
            "tokens_saved": self.tokens_saved,
            "latency_saved_ms": self.latency_saved_ms,
            "cost_saved_usd": self.cost_saved_usd,
            "mean_freshness": self.mean_freshness,
        }


@dataclass(frozen=True)
class MultiSeatFourGearReport:
    """Aggregate multi-seat 4-gear ROI, savings, and concurrency report."""

    schema_version: str
    seat_count: int
    session_count: int
    total_events: int
    passed_events: int
    pass_rate: float
    total_tokens: float
    total_latency_ms: float
    total_cost_usd: float
    baseline_total_tokens: float
    baseline_total_latency_ms: float
    baseline_total_cost_usd: float
    tokens_saved: float
    latency_saved_ms: float
    cost_saved_usd: float
    token_savings_ratio: float
    latency_savings_ratio: float
    cost_savings_ratio: float
    concurrent_makespan_ms: float
    concurrency_speedup_factor: float
    mean_freshness: float
    net_roi_ratio: float
    compounding_factor: float
    gear_breakdown: dict[str, GearSeatSummary]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seat_count": self.seat_count,
            "session_count": self.session_count,
            "total_events": self.total_events,
            "passed_events": self.passed_events,
            "pass_rate": self.pass_rate,
            "total_tokens": self.total_tokens,
            "total_latency_ms": self.total_latency_ms,
            "total_cost_usd": self.total_cost_usd,
            "baseline_total_tokens": self.baseline_total_tokens,
            "baseline_total_latency_ms": self.baseline_total_latency_ms,
            "baseline_total_cost_usd": self.baseline_total_cost_usd,
            "tokens_saved": self.tokens_saved,
            "latency_saved_ms": self.latency_saved_ms,
            "cost_saved_usd": self.cost_saved_usd,
            "token_savings_ratio": self.token_savings_ratio,
            "latency_savings_ratio": self.latency_savings_ratio,
            "cost_savings_ratio": self.cost_savings_ratio,
            "concurrent_makespan_ms": self.concurrent_makespan_ms,
            "concurrency_speedup_factor": self.concurrency_speedup_factor,
            "mean_freshness": self.mean_freshness,
            "net_roi_ratio": self.net_roi_ratio,
            "compounding_factor": self.compounding_factor,
            "gear_breakdown": {
                gear: summary.to_dict() for gear, summary in self.gear_breakdown.items()
            },
        }


def score_multi_seat_four_gear(
    events: Sequence[GearExecutionEvent],
    *,
    concurrent_makespan_ms: float | None = None,
) -> MultiSeatFourGearReport:
    """Score concurrent multi-seat 4-gear events against an all-S2.5 baseline."""
    if not events:
        raise ValueError("events must not be empty")

    total_events = len(events)
    seats: set[str] = set()
    sessions: set[tuple[str, str]] = set()
    seat_latencies: dict[str, float] = defaultdict(float)
    by_gear: dict[str, list[GearExecutionEvent]] = {gear: [] for gear in GEAR_ORDER}

    passed_events = 0
    total_tokens = 0.0
    total_latency_ms = 0.0
    total_cost_usd = 0.0
    baseline_total_tokens = 0.0
    baseline_total_latency_ms = 0.0
    baseline_total_cost_usd = 0.0
    freshness_sum = 0.0

    for event in events:
        seats.add(event.seat_id)
        sessions.add((event.seat_id, event.session_id))
        seat_latencies[event.seat_id] += event.latency_ms
        by_gear[event.gear].append(event)

        if event.passed:
            passed_events += 1
        total_tokens += event.tokens_used
        total_latency_ms += event.latency_ms
        total_cost_usd += event.cost_usd
        baseline_total_tokens += event.baseline_tokens
        baseline_total_latency_ms += event.baseline_latency_ms
        baseline_total_cost_usd += event.baseline_cost_usd
        freshness_sum += event.freshness_score

    if concurrent_makespan_ms is None:
        makespan = max(seat_latencies.values(), default=0.0)
    else:
        makespan = _require_finite_float(
            concurrent_makespan_ms,
            "concurrent_makespan_ms",
            allow_negative=False,
        )

    tokens_saved = baseline_total_tokens - total_tokens
    latency_saved_ms = baseline_total_latency_ms - total_latency_ms
    cost_saved_usd = baseline_total_cost_usd - total_cost_usd

    token_savings_ratio = (
        _safe_finite(tokens_saved / baseline_total_tokens, 0.0)
        if baseline_total_tokens > 0.0
        else 0.0
    )
    latency_savings_ratio = (
        _safe_finite(latency_saved_ms / baseline_total_latency_ms, 0.0)
        if baseline_total_latency_ms > 0.0
        else 0.0
    )
    cost_savings_ratio = (
        _safe_finite(cost_saved_usd / baseline_total_cost_usd, 0.0)
        if baseline_total_cost_usd > 0.0
        else 0.0
    )

    concurrency_speedup_factor = (
        _safe_finite(total_latency_ms / makespan, 0.0) if makespan > 0.0 else 0.0
    )
    mean_freshness = _safe_finite(freshness_sum / total_events, 0.0)

    if total_cost_usd > 0.0:
        net_roi_ratio = _safe_finite(cost_saved_usd / total_cost_usd, 0.0)
    elif cost_saved_usd == 0.0:
        net_roi_ratio = 0.0
    else:
        net_roi_ratio = _safe_finite(cost_saved_usd / DEFAULT_EPSILON, 0.0)

    compounding_factor = _safe_finite(
        concurrency_speedup_factor * (1.0 + max(0.0, cost_savings_ratio)) * mean_freshness,
        0.0,
    )

    gear_breakdown: dict[str, GearSeatSummary] = {}
    for gear in GEAR_ORDER:
        gear_events = by_gear[gear]
        count = len(gear_events)
        g_passed = sum(1 for e in gear_events if e.passed)
        g_tokens = sum(e.tokens_used for e in gear_events)
        g_latency = sum(e.latency_ms for e in gear_events)
        g_cost = sum(e.cost_usd for e in gear_events)
        g_b_tokens = sum(e.baseline_tokens for e in gear_events)
        g_b_latency = sum(e.baseline_latency_ms for e in gear_events)
        g_b_cost = sum(e.baseline_cost_usd for e in gear_events)
        g_fresh = (
            _safe_finite(sum(e.freshness_score for e in gear_events) / count, 0.0)
            if count > 0
            else 0.0
        )
        gear_breakdown[gear] = GearSeatSummary(
            gear=gear,
            model_slug=FOUR_GEAR_SPECS[gear].model_slug,
            event_count=count,
            passed_count=g_passed,
            hit_rate=_safe_finite(count / total_events, 0.0),
            total_tokens=g_tokens,
            total_latency_ms=g_latency,
            total_cost_usd=g_cost,
            tokens_saved=g_b_tokens - g_tokens,
            latency_saved_ms=g_b_latency - g_latency,
            cost_saved_usd=g_b_cost - g_cost,
            mean_freshness=g_fresh,
        )

    return MultiSeatFourGearReport(
        schema_version=SCHEMA_VERSION,
        seat_count=len(seats),
        session_count=len(sessions),
        total_events=total_events,
        passed_events=passed_events,
        pass_rate=_safe_finite(passed_events / total_events, 0.0),
        total_tokens=total_tokens,
        total_latency_ms=total_latency_ms,
        total_cost_usd=total_cost_usd,
        baseline_total_tokens=baseline_total_tokens,
        baseline_total_latency_ms=baseline_total_latency_ms,
        baseline_total_cost_usd=baseline_total_cost_usd,
        tokens_saved=tokens_saved,
        latency_saved_ms=latency_saved_ms,
        cost_saved_usd=cost_saved_usd,
        token_savings_ratio=token_savings_ratio,
        latency_savings_ratio=latency_savings_ratio,
        cost_savings_ratio=cost_savings_ratio,
        concurrent_makespan_ms=makespan,
        concurrency_speedup_factor=concurrency_speedup_factor,
        mean_freshness=mean_freshness,
        net_roi_ratio=net_roi_ratio,
        compounding_factor=compounding_factor,
        gear_breakdown=gear_breakdown,
    )
