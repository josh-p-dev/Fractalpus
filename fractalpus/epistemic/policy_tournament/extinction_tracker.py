"""Belief extinction and assumption-expiry tracker for policy tournaments.

Evaluates active and extinct beliefs imported from graveyard scar records,
enforcing a strict safety invariant: a belief is never marked ``compost_now``
solely because it has been idle (``firing_count == 0``). Composting requires
either verified causal assumption expiry or completed safe randomized exposure
trials showing zero hits.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
import random
from typing import Any

_SECONDS_PER_DAY = 86400.0
_EXPIRED_ANTIBODY_STATES = frozenset({"expired", "superseded"})
_VALID_ACTIONS = frozenset(
    {"keep", "schedule_randomized_exposure", "compost_now", "already_extinct"}
)


def _parse_iso_utc_s(value: Any) -> float | None:
    """Parse an ISO-8601 UTC string (``Z`` or ``+00:00``) to epoch seconds."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def _nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _first_parsed_utc(scar: Mapping[str, Any], keys: Sequence[str]) -> float | None:
    for key in keys:
        parsed = _parse_iso_utc_s(scar.get(key))
        if parsed is not None:
            return parsed
    return None


@dataclass(frozen=True)
class BeliefRecord:
    """Immutable snapshot of a policy or graveyard belief under tracking."""

    belief_id: str
    summary: str
    created_at_s: float
    source: str = "manual"
    severity: str = "P1"
    antibody_state: str = "active"
    firing_count: int = 0
    prevented_incidents: int = 0
    false_positive_blocks: int = 0
    override_count: int = 0
    maintenance_cost_s: float = 0.0
    assumption_expired_at_s: float | None = None
    assumption_expiry_reason: str = ""
    extinct_at_s: float | None = None
    exposure_trials: int = 0
    exposure_hits: int = 0
    tags: tuple[str, ...] = ()
    owned_globs: tuple[str, ...] = ()
    e_value: float = 1.0

    @classmethod
    def from_scar_dict(
        cls,
        scar: Mapping[str, Any],
        *,
        default_created_at_s: float = 0.0,
        maintenance_cost_s: float = 0.0,
        assumption_expired_at_s: float | None = None,
    ) -> BeliefRecord:
        """Build a ``BeliefRecord`` from a graveyard scar dictionary."""
        belief_id = str(scar.get("scar_id") or scar.get("id") or "").strip()
        summary = str(scar.get("summary") or scar.get("symptom_pattern") or "").strip()
        created_at = _first_parsed_utc(scar, ("created_utc", "valid_from"))
        created_at_s = default_created_at_s if created_at is None else created_at

        source = str(scar.get("source") or "manual").strip() or "manual"
        severity = str(scar.get("severity") or "P1").strip() or "P1"
        antibody_state = (
            str(scar.get("antibody_state") or scar.get("status") or "active")
            .strip()
            .lower()
            or "active"
        )

        firing_count = _nonneg_int(scar.get("firing_count"))
        prevented_incidents = _nonneg_int(scar.get("prevented_count"))
        false_positive_blocks = _nonneg_int(scar.get("false_positive_blocks"))
        override_count = _nonneg_int(scar.get("override_count"))

        resolved_expired_at_s = assumption_expired_at_s
        if resolved_expired_at_s is None:
            has_invalid_at = bool(str(scar.get("invalid_at") or "").strip())
            is_expired_state = (
                antibody_state in _EXPIRED_ANTIBODY_STATES
                or scar.get("quarantined") is True
                or has_invalid_at
            )
            if is_expired_state:
                resolved_expired_at_s = _first_parsed_utc(
                    scar, ("invalid_at", "valid_to", "expires_utc")
                )

        assumption_expiry_reason = (
            str(scar.get("expiry_condition") or scar.get("reason") or "").strip()
            if resolved_expired_at_s is not None
            else ""
        )

        tags = tuple(str(t) for t in (scar.get("tags") or ()) if str(t).strip())
        owned_globs = tuple(
            str(g) for g in (scar.get("owned_globs") or ()) if str(g).strip()
        )
        raw_e_value = scar.get("e_value", 1.0)
        e_value = 1.0 if raw_e_value is None else float(raw_e_value)

        return cls(
            belief_id=belief_id,
            summary=summary,
            created_at_s=created_at_s,
            source=source,
            severity=severity,
            antibody_state=antibody_state,
            firing_count=firing_count,
            prevented_incidents=prevented_incidents,
            false_positive_blocks=false_positive_blocks,
            override_count=override_count,
            maintenance_cost_s=maintenance_cost_s,
            assumption_expired_at_s=resolved_expired_at_s,
            assumption_expiry_reason=assumption_expiry_reason,
            tags=tags,
            owned_globs=owned_globs,
            e_value=e_value,
        )


@dataclass(frozen=True)
class CompostDecision:
    """Decision record emitted for a single belief at evaluation time."""

    belief_id: str
    action: str
    rationale: str
    net_epistemic_value: float
    extinction_latency_s: float | None
    causal_assumption_expired: bool
    exposure_trials: int
    exposure_hits: int
    priority_score: float


@dataclass(frozen=True)
class ExtinctionReport:
    """Aggregate extinction and memory-growth report over a sliding window."""

    evaluated_at_s: float
    window_s: float
    total_beliefs: int
    active_beliefs: int
    extinct_beliefs: int
    decisions: tuple[CompostDecision, ...]
    compost_now_ids: tuple[str, ...]
    exposure_queue_ids: tuple[str, ...]
    keep_ids: tuple[str, ...]
    mean_extinction_latency_s: float | None
    max_extinction_latency_s: float | None
    memory_acquisition_rate_per_day: float
    extinction_rate_per_day: float
    obesity_ratio: float


class BeliefExtinctionTracker:
    """Tracks assumption expiry, exposure evidence, and belief composting decisions."""

    def __init__(
        self,
        *,
        min_exposure_trials: int = 5,
        incident_value_weight: float = 10.0,
        false_positive_cost_weight: float = 3.0,
        maintenance_cost_per_s: float = 0.01,
        idle_suspect_after_s: float = _SECONDS_PER_DAY,
    ) -> None:
        self.min_exposure_trials = min_exposure_trials
        self.incident_value_weight = incident_value_weight
        self.false_positive_cost_weight = false_positive_cost_weight
        self.maintenance_cost_per_s = maintenance_cost_per_s
        self.idle_suspect_after_s = idle_suspect_after_s

    def net_epistemic_value(self, belief: BeliefRecord) -> float:
        """Compute net epistemic value combining prevented incidents and costs."""
        benefit = belief.prevented_incidents * self.incident_value_weight
        friction = (
            belief.false_positive_blocks + belief.override_count
        ) * self.false_positive_cost_weight
        maintenance = belief.maintenance_cost_s * self.maintenance_cost_per_s
        return benefit - friction - maintenance

    def _compute_extinction_latency_s(
        self, belief: BeliefRecord, *, now_s: float
    ) -> float | None:
        if belief.assumption_expired_at_s is None:
            return None
        end_s = belief.extinct_at_s if belief.extinct_at_s is not None else now_s
        if end_s >= belief.assumption_expired_at_s:
            return end_s - belief.assumption_expired_at_s
        return None

    def _decide(self, belief: BeliefRecord, *, now_s: float) -> CompostDecision:
        value = self.net_epistemic_value(belief)
        latency_s = self._compute_extinction_latency_s(belief, now_s=now_s)
        causal_assumption_expired = (
            belief.assumption_expired_at_s is not None
            and belief.assumption_expired_at_s <= now_s
        )
        exposure_confirmed_dead = (
            belief.exposure_trials >= self.min_exposure_trials
            and belief.exposure_hits == 0
        )
        age_s = max(0.0, now_s - belief.created_at_s)
        maintenance_drag = belief.maintenance_cost_s * self.maintenance_cost_per_s

        if belief.extinct_at_s is not None:
            action = "already_extinct"
            rationale = "belief already marked extinct"
            priority_score = 0.0
        elif causal_assumption_expired:
            action = "compost_now"
            reason = belief.assumption_expiry_reason or "assumption expired"
            rationale = f"verified causal assumption expiry: {reason}"
            latency_days = (latency_s or 0.0) / _SECONDS_PER_DAY
            priority_score = (
                1100.0 + max(0.0, -value) + maintenance_drag + latency_days
            )
        elif exposure_confirmed_dead:
            action = "compost_now"
            rationale = (
                f"randomized exposure confirmed zero hits across "
                f"{belief.exposure_trials} trials"
            )
            priority_score = 1000.0 + max(0.0, -value) + maintenance_drag
        elif belief.exposure_hits > 0 or belief.prevented_incidents > 0:
            if value < 0:
                action = "schedule_randomized_exposure"
                rationale = (
                    "net-negative epistemic value with prior hits; "
                    "requires exposure or expiry gate before composting"
                )
                priority_score = (
                    500.0 + max(0.0, -value) + maintenance_drag + (age_s / _SECONDS_PER_DAY)
                )
            else:
                action = "keep"
                rationale = "active protective evidence with non-negative epistemic value"
                priority_score = max(1.0, 100.0 - max(0.0, value))
        elif belief.firing_count == 0 or value < 0:
            action = "schedule_randomized_exposure"
            if belief.firing_count == 0:
                rationale = (
                    "zero firing count without causal expiry or sufficient exposure trials; "
                    "never compost solely on idle time"
                )
            else:
                rationale = (
                    "net-negative epistemic value without causal expiry or sufficient "
                    "exposure trials"
                )
            priority_score = (
                500.0 + max(0.0, -value) + maintenance_drag + (age_s / _SECONDS_PER_DAY)
            )
        else:
            action = "keep"
            rationale = "active belief with non-negative epistemic value"
            priority_score = max(1.0, 100.0 - max(0.0, value))

        return CompostDecision(
            belief_id=belief.belief_id,
            action=action,
            rationale=rationale,
            net_epistemic_value=value,
            extinction_latency_s=latency_s,
            causal_assumption_expired=causal_assumption_expired,
            exposure_trials=belief.exposure_trials,
            exposure_hits=belief.exposure_hits,
            priority_score=priority_score,
        )

    def evaluate(
        self,
        beliefs: Sequence[BeliefRecord],
        *,
        now_s: float,
        window_s: float = _SECONDS_PER_DAY * 7.0,
    ) -> ExtinctionReport:
        """Evaluate all beliefs at ``now_s`` and summarize extinction metrics."""
        if window_s <= 0:
            raise ValueError(f"window_s must be positive (got {window_s!r}).")

        decisions = tuple(self._decide(b, now_s=now_s) for b in beliefs)
        compost_now_ids = tuple(
            d.belief_id for d in decisions if d.action == "compost_now"
        )
        exposure_queue_ids = tuple(
            d.belief_id
            for d in decisions
            if d.action == "schedule_randomized_exposure"
        )
        keep_ids = tuple(d.belief_id for d in decisions if d.action == "keep")

        active_beliefs = sum(1 for b in beliefs if b.extinct_at_s is None)
        extinct_beliefs = sum(1 for b in beliefs if b.extinct_at_s is not None)

        latencies = [
            d.extinction_latency_s
            for d in decisions
            if d.extinction_latency_s is not None
        ]
        mean_latency = (sum(latencies) / len(latencies)) if latencies else None
        max_latency = max(latencies) if latencies else None

        window_days = window_s / _SECONDS_PER_DAY
        window_start = now_s - window_s
        created_in_window = sum(
            1 for b in beliefs if window_start <= b.created_at_s <= now_s
        )
        extinct_in_window = sum(
            1
            for b in beliefs
            if b.extinct_at_s is not None
            and window_start <= b.extinct_at_s <= now_s
        )
        acquisition_rate = created_in_window / window_days
        extinction_rate = extinct_in_window / window_days
        if extinction_rate > 0.0:
            obesity_ratio = acquisition_rate / extinction_rate
        elif acquisition_rate > 0.0:
            obesity_ratio = math.inf
        else:
            obesity_ratio = 0.0

        return ExtinctionReport(
            evaluated_at_s=now_s,
            window_s=window_s,
            total_beliefs=len(beliefs),
            active_beliefs=active_beliefs,
            extinct_beliefs=extinct_beliefs,
            decisions=decisions,
            compost_now_ids=compost_now_ids,
            exposure_queue_ids=exposure_queue_ids,
            keep_ids=keep_ids,
            mean_extinction_latency_s=mean_latency,
            max_extinction_latency_s=max_latency,
            memory_acquisition_rate_per_day=acquisition_rate,
            extinction_rate_per_day=extinction_rate,
            obesity_ratio=obesity_ratio,
        )

    def select_randomized_exposure_batch(
        self,
        beliefs: Sequence[BeliefRecord],
        *,
        batch_size: int,
        seed: int = 0,
        now_s: float | None = None,
    ) -> tuple[BeliefRecord, ...]:
        """Deterministically sample eligible beliefs for safe randomized exposure."""
        if batch_size <= 0:
            return ()

        eligible = [
            b
            for b in beliefs
            if b.extinct_at_s is None
            and not (
                b.assumption_expired_at_s is not None
                and now_s is not None
                and b.assumption_expired_at_s <= now_s
            )
            and b.exposure_trials < self.min_exposure_trials
            and b.exposure_hits == 0
            and (b.firing_count == 0 or self.net_epistemic_value(b) < 0)
        ]
        eligible.sort(key=lambda b: b.belief_id)
        random.Random(seed).shuffle(eligible)
        return tuple(eligible[:batch_size])

    def record_exposure_trial(
        self,
        belief: BeliefRecord,
        *,
        hit_observed: bool,
        prevented_incident: bool = False,
        false_positive_block: bool = False,
    ) -> BeliefRecord:
        """Return a new ``BeliefRecord`` with one exposure trial recorded."""
        fired = hit_observed or prevented_incident or false_positive_block
        return replace(
            belief,
            exposure_trials=belief.exposure_trials + 1,
            exposure_hits=belief.exposure_hits + (1 if hit_observed else 0),
            firing_count=belief.firing_count + (1 if fired else 0),
            prevented_incidents=(
                belief.prevented_incidents + (1 if prevented_incident else 0)
            ),
            false_positive_blocks=(
                belief.false_positive_blocks + (1 if false_positive_block else 0)
            ),
        )


__all__ = [
    "BeliefExtinctionTracker",
    "BeliefRecord",
    "CompostDecision",
    "ExtinctionReport",
]
