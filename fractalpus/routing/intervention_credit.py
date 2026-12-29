"""SS-31 intervention-aware trust & routing prior updater.

Consumes :class:`fractalpus.eval.intervention_telemetry.InterventionRecord`
events classified by :func:`fractalpus.eval.consequential_perturbation.score_intervention_outcome`:

- ``warning_issued=True, plan_delta_detected=True, outcome="pass"``
  (``prevented_failure_positive_intervention``) -> strictly increases scar trust
  weight, risk priority, and positive routing prior credit.
- ``warning_issued=True, plan_delta_detected=False, outcome="fail"``
  (``true_positive_unheeded_warning``) -> preserves high risk priority and logs
  an ignored-warning escalation.
- ``warning_issued=True, plan_delta_detected=False, outcome="pass"``
  (``false_positive_no_intervention``) -> gently decays noisy-alarm weight ONLY
  after repeated harmless ignores and NEVER decays warnings that previously
  prevented a disaster (altered a plan and succeeded).

Also exposes zero-ceremony autonomic bridge functions ready to plug into
``thompson_bandit.py``, ``memory_cone_injector.py``, and ``bus/retire.py``.

Thin re-export facade over :mod:`fractalpus.routing.credit_cells`.
"""

from __future__ import annotations

from fractalpus.routing.credit_cells import (  # noqa: F401
    _IO_LOCK,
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
    ESCALATIONS_REL_PATH,
    TRUST_STATE_REL_PATH,
    InterventionCreditResult,
    WarningTrustState,
    _atomic_append_jsonl,
    _atomic_write_json,
    _coerce_record,
    _default_ops_dir,
    _utc_now_iso,
    apply_intervention_credit_to_bandit,
    load_trust_store,
    on_lane_retire_record_intervention_credit,
    rerank_cone_scars_with_intervention_trust,
    resolve_escalations_path,
    resolve_trust_state_path,
    save_trust_store,
    update_scar_and_routing_trust,
    update_scar_and_routing_trust_batch,
)

__all__ = [
    "ESCALATIONS_REL_PATH",
    "TRUST_STATE_REL_PATH",
    "InterventionCreditResult",
    "WarningTrustState",
    "apply_intervention_credit_to_bandit",
    "load_trust_store",
    "on_lane_retire_record_intervention_credit",
    "rerank_cone_scars_with_intervention_trust",
    "resolve_escalations_path",
    "resolve_trust_state_path",
    "save_trust_store",
    "update_scar_and_routing_trust",
    "update_scar_and_routing_trust_batch",
]
