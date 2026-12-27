"""Belief extinction and assumption-expiry tracker for policy tournaments.

Evaluates active and extinct beliefs imported from graveyard scar records,
enforcing a strict safety invariant: a belief is never marked ``compost_now``
solely because it has been idle (``firing_count == 0``). Composting requires
either verified causal assumption expiry or completed safe randomized exposure
trials showing zero hits. Active protections veto both paths.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import random
from typing import Any

_SECONDS_PER_DAY = 86400.0
_EXPIRED_ANTIBODY_STATES = frozenset({"expired", "superseded"})
_VALID_ACTIONS = frozenset(
    {"keep", "schedule_randomized_exposure", "compost_now", "already_extinct"}
)


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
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
        "provenance": provenance,
        "crash_count": int(crash_count),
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
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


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


def _require_nonnegative(name: str, value: float) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be finite and nonnegative")


def _first_parsed_utc(scar: Mapping[str, Any], keys: Sequence[str]) -> float | None:
    for key in keys:
        if scar.get(key) is None:
            continue
        parsed = _parse_iso_utc_s(scar[key])
        if parsed is None:
            raise ValueError(f"Malformed {key} timestamp")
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

    def __post_init__(self) -> None:
        _require_nonnegative("created_at_s", self.created_at_s)
        _require_nonnegative("maintenance_cost_s", self.maintenance_cost_s)
        for name in (
            "firing_count", "prevented_incidents", "false_positive_blocks",
            "override_count", "exposure_trials", "exposure_hits",
        ):
            count = getattr(self, name)
            if type(count) is not int or count < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        previous = self.created_at_s
        for name in ("assumption_expired_at_s", "extinct_at_s"):
            timestamp = getattr(self, name)
            if timestamp is not None:
                _require_nonnegative(name, timestamp)
                if timestamp < previous:
                    raise ValueError(f"{name} violates creation, expiry, extinction order")
                previous = timestamp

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

        invalid_at = _first_parsed_utc(scar, ("invalid_at",))
        resolved_expired_at_s = assumption_expired_at_s
        if resolved_expired_at_s is None:
            resolved_expired_at_s = invalid_at
        if resolved_expired_at_s is None and (
            antibody_state in _EXPIRED_ANTIBODY_STATES or scar.get("quarantined") is True
        ):
            resolved_expired_at_s = _first_parsed_utc(scar, ("valid_to", "expires_utc"))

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
    right_censored_age_s: float | None = None
    verified_exposure_trials: int = 0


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
    """Track exposure evidence within one tracker lifetime.

    A selection authorizes one trial per selected snapshot until the next draw.
    Imported counters and ad hoc observations still carry protective evidence,
    but cannot establish randomized zero-hit evidence.
    """

    def __init__(
        self,
        *,
        min_exposure_trials: int = 5,
        incident_value_weight: float = 10.0,
        false_positive_cost_weight: float = 3.0,
        maintenance_cost_per_s: float = 0.01,
        idle_suspect_after_s: float = _SECONDS_PER_DAY,
    ) -> None:
        if type(min_exposure_trials) is not int or min_exposure_trials < 1:
            raise ValueError("min_exposure_trials must be a positive integer")
        _require_nonnegative("incident_value_weight", incident_value_weight)
        _require_nonnegative("false_positive_cost_weight", false_positive_cost_weight)
        _require_nonnegative("maintenance_cost_per_s", maintenance_cost_per_s)
        _require_nonnegative("idle_suspect_after_s", idle_suspect_after_s)
        self.min_exposure_trials = min_exposure_trials
        self.incident_value_weight = incident_value_weight
        self.false_positive_cost_weight = false_positive_cost_weight
        self.maintenance_cost_per_s = maintenance_cost_per_s
        self.idle_suspect_after_s = idle_suspect_after_s
        self._pending: dict[str, BeliefRecord] = {}
        self._verified: dict[str, tuple[BeliefRecord, int]] = {}

    def _verified_count(self, belief: BeliefRecord) -> int:
        entry = self._verified.get(belief.belief_id)
        return entry[1] if entry and entry[0] is belief else 0

    def _stale_trial_history(self, belief: BeliefRecord) -> bool:
        entry = self._verified.get(belief.belief_id)
        if entry is None:
            return False
        latest, _ = entry
        return (
            belief.exposure_trials < latest.exposure_trials
            or belief.exposure_hits < latest.exposure_hits
            or belief.prevented_incidents < latest.prevented_incidents
        )

    def net_epistemic_value(self, belief: BeliefRecord) -> float:
        """Compute net epistemic value combining prevented incidents and costs."""
        benefit = belief.prevented_incidents * self.incident_value_weight
        friction = (
            belief.false_positive_blocks + belief.override_count
        ) * self.false_positive_cost_weight
        maintenance = belief.maintenance_cost_s * self.maintenance_cost_per_s
        return benefit - friction - maintenance

    @staticmethod
    def _check_snapshot(beliefs: Sequence[BeliefRecord], now_s: float | None) -> None:
        seen = set()
        for belief in beliefs:
            if belief.belief_id in seen:
                raise ValueError(f"Duplicate belief_id: {belief.belief_id}")
            seen.add(belief.belief_id)
            if now_s is not None:
                if belief.created_at_s > now_s:
                    raise ValueError("created_at_s cannot be in the future")
                if belief.extinct_at_s is not None and belief.extinct_at_s > now_s:
                    raise ValueError("extinct_at_s cannot be in the future")

    def _decide(self, belief: BeliefRecord, *, now_s: float) -> CompostDecision:
        value = self.net_epistemic_value(belief)
        expired = belief.assumption_expired_at_s
        causal_assumption_expired = expired is not None and expired <= now_s
        latency_s = censored_age_s = None
        if causal_assumption_expired:
            if belief.extinct_at_s is None:
                censored_age_s = now_s - expired
            else:
                latency_s = belief.extinct_at_s - expired
        verified_trials = self._verified_count(belief)
        age_s = now_s - belief.created_at_s
        maintenance_drag = belief.maintenance_cost_s * self.maintenance_cost_per_s

        if belief.extinct_at_s is not None:
            action = "already_extinct"
            rationale = "belief already marked extinct"
            priority_score = 0.0
        elif self._stale_trial_history(belief):
            action = "keep"
            rationale = "outdated exposure history cannot establish safe composting"
            priority_score = 0.0
        elif belief.exposure_hits or belief.prevented_incidents or value > 0:
            action = "keep"
            rationale = "active protective evidence vetoes composting"
            priority_score = max(1.0, 100.0 - max(0.0, value))
        elif causal_assumption_expired:
            action = "compost_now"
            reason = belief.assumption_expiry_reason or "assumption expired"
            rationale = f"verified causal assumption expiry: {reason}"
            latency_days = (censored_age_s or 0.0) / _SECONDS_PER_DAY
            priority_score = (
                1100.0 + max(0.0, -value) + maintenance_drag + latency_days
            )
        elif verified_trials >= self.min_exposure_trials:
            action = "compost_now"
            rationale = (
                f"randomized exposure confirmed zero hits across "
                f"{verified_trials} trials"
            )
            priority_score = 1000.0 + max(0.0, -value) + maintenance_drag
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
            right_censored_age_s=censored_age_s,
            verified_exposure_trials=verified_trials,
        )

    def evaluate(
        self,
        beliefs: Sequence[BeliefRecord],
        *,
        now_s: float,
        window_s: float = _SECONDS_PER_DAY * 7.0,
    ) -> ExtinctionReport:
        """Evaluate all beliefs at ``now_s`` and summarize extinction metrics."""
        _require_nonnegative("now_s", now_s)
        self._check_snapshot(beliefs, now_s)
        _require_nonnegative("window_s", window_s)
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

        report = ExtinctionReport(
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
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.extinction_tracker",
            action="evaluate",
            consumer_id="belief_extinction_compost_policy",
            activation_mechanism="direct_call",
            before=f"beliefs:{len(beliefs)}:window_s:{window_s}",
            after=(
                f"compost:{len(compost_now_ids)},"
                f"exposure:{len(exposure_queue_ids)},"
                f"keep:{len(keep_ids)},"
                f"extinct:{extinct_beliefs}"
            ),
            receipt_id=f"extinction:{int(now_s)}:{len(beliefs)}b:{len(compost_now_ids)}c",
            effective=bool(len(beliefs) > 0),
            detail={
                "total_beliefs": len(beliefs),
                "active_beliefs": active_beliefs,
                "extinct_beliefs": extinct_beliefs,
                "compost_now_count": len(compost_now_ids),
                "exposure_queue_count": len(exposure_queue_ids),
                "keep_count": len(keep_ids),
            },
        )
        return report

    def select_randomized_exposure_batch(
        self,
        beliefs: Sequence[BeliefRecord],
        *,
        batch_size: int,
        seed: int = 0,
        now_s: float | None = None,
    ) -> tuple[BeliefRecord, ...]:
        """Deterministically sample eligible beliefs for safe randomized exposure."""
        if now_s is not None:
            _require_nonnegative("now_s", now_s)
        self._check_snapshot(beliefs, now_s)

        eligible = [
            b
            for b in beliefs
            if b.extinct_at_s is None
            and not (
                b.assumption_expired_at_s is not None
                and now_s is not None
                and b.assumption_expired_at_s <= now_s
            )
            and not self._stale_trial_history(b)
            and self._verified_count(b) < self.min_exposure_trials
            and b.exposure_hits == 0
            and b.prevented_incidents == 0
            and (b.firing_count == 0 or self.net_epistemic_value(b) < 0)
        ]
        eligible.sort(key=lambda b: b.belief_id)
        random.Random(seed).shuffle(eligible)
        batch = tuple(eligible[:max(0, batch_size)])
        self._pending = {b.belief_id: b for b in batch}
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.extinction_tracker",
            action="select_randomized_exposure_batch",
            consumer_id="randomized_exposure_scheduler",
            activation_mechanism="direct_call",
            before=f"beliefs:{len(beliefs)}:batch_size:{batch_size}:seed:{seed}",
            after=f"selected:{len(batch)}:eligible:{len(eligible)}",
            receipt_id=f"exposure_batch:{seed}:{len(batch)}",
            effective=bool(len(batch) > 0),
            detail={
                "eligible_count": len(eligible),
                "selected_count": len(batch),
                "batch_size": batch_size,
                "seed": seed,
            },
        )
        return batch

    def record_exposure_trial(
        self,
        belief: BeliefRecord,
        *,
        hit_observed: bool,
        prevented_incident: bool = False,
        false_positive_block: bool = False,
    ) -> BeliefRecord:
        """Record an observation, consuming a matching randomized draw once."""
        for name, outcome in (
            ("hit_observed", hit_observed),
            ("prevented_incident", prevented_incident),
            ("false_positive_block", false_positive_block),
        ):
            if type(outcome) is not bool:
                raise ValueError(f"{name} must be a boolean")
        stale = self._stale_trial_history(belief)
        protective = hit_observed or prevented_incident
        if stale and protective:
            # Apply late protective evidence to the latest history without
            # claiming a randomized draw from a different snapshot.
            belief = self._verified[belief.belief_id][0]
        fired = protective or false_positive_block
        updated = replace(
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
        if not stale or protective:
            pending = self._pending.pop(belief.belief_id, None)
            count = self._verified_count(belief) + int(not stale and pending is belief)
            self._verified[belief.belief_id] = (updated, count)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.extinction_tracker",
            action="record_exposure_trial",
            consumer_id="BeliefExtinctionTracker.evaluate",
            activation_mechanism="direct_call",
            before=f"belief:{belief.belief_id}:trials:{belief.exposure_trials},hits:{belief.exposure_hits}",
            after=f"trials:{updated.exposure_trials},hits:{updated.exposure_hits}",
            receipt_id=f"trial:{updated.belief_id}:{updated.exposure_trials}",
            effective=bool(not stale or protective),
            detail={
                "belief_id": updated.belief_id,
                "stale": stale,
                "hit_observed": hit_observed,
                "prevented_incident": prevented_incident,
                "false_positive_block": false_positive_block,
            },
        )
        return updated


__all__ = [
    "BeliefExtinctionTracker",
    "BeliefRecord",
    "CompostDecision",
    "ExtinctionReport",
]
