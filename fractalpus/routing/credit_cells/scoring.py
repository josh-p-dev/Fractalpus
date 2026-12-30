"""SS-31 trust weight, risk priority, and routing prior scoring logic."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.eval.intervention_telemetry import InterventionRecord
from fractalpus.routing.credit_cells.models import (
    _MAX_ESCALATION_HISTORY,
    DEFAULT_MAX_RISK_PRIORITY,
    DEFAULT_MAX_TRUST_WEIGHT,
    DEFAULT_NOISY_ALARM_DECAY_FACTOR,
    DEFAULT_NOISY_ALARM_MIN_STREAK,
    DEFAULT_NOISY_ALARM_MIN_TRUST,
    DEFAULT_PREVENTED_ALPHA_CREDIT,
    DEFAULT_PREVENTED_PRIORITY_BOOST,
    DEFAULT_PREVENTED_TRUST_BOOST,
    DEFAULT_UNHEEDED_BETA_PENALTY,
    DEFAULT_UNHEEDED_PRIORITY_BOOST,
    DEFAULT_UNHEEDED_PRIORITY_FLOOR,
    InterventionCreditResult,
    WarningTrustState,
    _coerce_record,
    resolve_escalations_path,
)
from fractalpus.routing.credit_cells.store import (
    _atomic_append_jsonl,
    load_trust_store,
    save_trust_store,
)

__all__ = [
    "update_scar_and_routing_trust",
    "update_scar_and_routing_trust_batch",
]


def update_scar_and_routing_trust(
    record: InterventionRecord | Mapping[str, Any],
    *,
    trust_store: dict[str, WarningTrustState] | None = None,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
    escalations_path: str | Path | None = None,
    persist: bool = False,
    prevented_trust_boost: float = DEFAULT_PREVENTED_TRUST_BOOST,
    prevented_priority_boost: float = DEFAULT_PREVENTED_PRIORITY_BOOST,
    prevented_alpha_credit: float = DEFAULT_PREVENTED_ALPHA_CREDIT,
    unheeded_priority_floor: float = DEFAULT_UNHEEDED_PRIORITY_FLOOR,
    unheeded_priority_boost: float = DEFAULT_UNHEEDED_PRIORITY_BOOST,
    unheeded_beta_penalty: float = DEFAULT_UNHEEDED_BETA_PENALTY,
    noisy_alarm_decay_factor: float = DEFAULT_NOISY_ALARM_DECAY_FACTOR,
    noisy_alarm_min_streak: int = DEFAULT_NOISY_ALARM_MIN_STREAK,
    noisy_alarm_min_trust: float = DEFAULT_NOISY_ALARM_MIN_TRUST,
    max_trust_weight: float = DEFAULT_MAX_TRUST_WEIGHT,
    max_risk_priority: float = DEFAULT_MAX_RISK_PRIORITY,
) -> InterventionCreditResult:
    """Update scar trust weight, risk priority, and routing prior via SS-31 credit.

    Enforces prevented-disaster credit:
    - ``prevented_failure_positive_intervention`` strictly increases trust weight,
      risk priority, and routing prior alpha credit.
    - ``true_positive_unheeded_warning`` preserves high risk priority and logs an
      ignored-warning escalation.
    - ``false_positive_no_intervention`` gently decays noisy-alarm weight ONLY
      when ignored warnings repeatedly prove harmless (streak >= min_streak) AND
      never decays warnings that have previously prevented a disaster.
    """
    rec = _coerce_record(record)
    store = (
        trust_store
        if trust_store is not None
        else load_trust_store(ops_dir=ops_dir, state_path=state_path)
    )
    state = store.get(rec.warning_id)
    if state is None:
        state = WarningTrustState(
            warning_id=rec.warning_id,
            warning_source=rec.warning_source,
        )
        store[rec.warning_id] = state
    else:
        state.warning_source = rec.warning_source

    trust_before = state.trust_weight
    priority_before = state.risk_priority
    alpha_delta = 0.0
    beta_delta = 0.0
    escalation_logged = False
    decayed_noisy_alarm = False
    reason = rec.credit_class

    credit_class = rec.credit_class
    if credit_class == "prevented_failure_positive_intervention":
        state.trust_weight = min(max_trust_weight, state.trust_weight + float(prevented_trust_boost))
        state.risk_priority = min(max_risk_priority, state.risk_priority + float(prevented_priority_boost))
        alpha_delta = float(prevented_alpha_credit)
        state.routing_prior_alpha_delta += alpha_delta
        state.prevented_disaster_count += 1
        state.ignored_harmless_streak = 0
        reason = "prevented_disaster_credit_boost"
    elif credit_class == "true_positive_unheeded_warning":
        boosted = state.risk_priority + float(unheeded_priority_boost)
        state.risk_priority = min(max_risk_priority, max(boosted, float(unheeded_priority_floor)))
        beta_delta = float(unheeded_beta_penalty)
        state.routing_prior_beta_delta += beta_delta
        state.unheeded_failure_count += 1
        state.ignored_harmless_streak = 0
        escalation = {
            "warning_id": rec.warning_id,
            "warning_source": rec.warning_source,
            "lane_cid": rec.lane_cid,
            "timestamp_utc": rec.timestamp_utc,
            "outcome": rec.outcome,
            "credit_class": credit_class,
            "risk_priority_after": round(state.risk_priority, 6),
        }
        state.escalations.append(escalation)
        if len(state.escalations) > _MAX_ESCALATION_HISTORY:
            state.escalations = state.escalations[-_MAX_ESCALATION_HISTORY:]
        escalation_logged = True
        if persist or escalations_path is not None or ops_dir is not None:
            esc_target = resolve_escalations_path(
                ops_dir=ops_dir,
                escalations_path=escalations_path,
            )
            _atomic_append_jsonl(esc_target, escalation)
        reason = "ignored_warning_failure_escalated"
    elif credit_class == "false_positive_no_intervention":
        state.ignored_harmless_count += 1
        state.ignored_harmless_streak += 1
        if state.prevented_disaster_count > 0:
            reason = "protected_prevented_disaster_warning_no_decay"
        elif state.ignored_harmless_streak >= int(noisy_alarm_min_streak):
            decayed = max(float(noisy_alarm_min_trust), state.trust_weight * float(noisy_alarm_decay_factor))
            decayed_noisy_alarm = decayed < state.trust_weight
            state.trust_weight = decayed
            reason = "repeated_harmless_ignore_decay"
        else:
            reason = "single_harmless_ignore_no_decay"
    elif credit_class == "true_positive_insufficient_intervention":
        state.insufficient_intervention_count += 1
        state.ignored_harmless_streak = 0
        state.risk_priority = min(max_risk_priority, max(state.risk_priority, 1.0))
        reason = "predictor_right_insufficient_intervention"
    elif credit_class == "precautionary_intervention_success":
        state.ignored_harmless_streak = 0
        state.trust_weight = min(max_trust_weight, state.trust_weight + 0.05)
        reason = "precautionary_intervention_credited"
    elif credit_class in {"false_negative_missed_risk", "missed_risk_with_failed_intervention"}:
        state.false_negative_count += 1
        state.risk_priority = min(max_risk_priority, state.risk_priority + 0.10)
        reason = "missed_risk_priority_raised"
    else:
        reason = "clean_run_no_change"

    state.last_credit_class = credit_class
    state.last_updated_utc = rec.timestamp_utc

    if persist:
        save_trust_store(store, ops_dir=ops_dir, state_path=state_path)

    return InterventionCreditResult(
        warning_id=rec.warning_id,
        warning_source=rec.warning_source,
        credit_class=credit_class,
        trust_weight_before=trust_before,
        trust_weight_after=state.trust_weight,
        risk_priority_before=priority_before,
        risk_priority_after=state.risk_priority,
        routing_prior_alpha_delta=alpha_delta,
        routing_prior_beta_delta=beta_delta,
        escalation_logged=escalation_logged,
        decayed_noisy_alarm=decayed_noisy_alarm,
        reason=reason,
        state=state,
    )


def update_scar_and_routing_trust_batch(
    records: Iterable[InterventionRecord | Mapping[str, Any]],
    *,
    trust_store: dict[str, WarningTrustState] | None = None,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
    escalations_path: str | Path | None = None,
    persist: bool = False,
    **kwargs: Any,
) -> tuple[list[InterventionCreditResult], dict[str, WarningTrustState]]:
    """Apply SS-31 credit across a sequence of intervention records."""
    store = (
        trust_store
        if trust_store is not None
        else load_trust_store(ops_dir=ops_dir, state_path=state_path)
    )
    results: list[InterventionCreditResult] = []
    for rec in records:
        results.append(
            update_scar_and_routing_trust(
                rec,
                trust_store=store,
                ops_dir=ops_dir,
                state_path=state_path,
                escalations_path=escalations_path,
                persist=False,
                **kwargs,
            )
        )
    if persist:
        save_trust_store(store, ops_dir=ops_dir, state_path=state_path)
    return results, store
