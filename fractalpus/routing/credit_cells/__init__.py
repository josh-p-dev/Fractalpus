"""Decomposed SS-31 intervention-aware trust & routing prior cells."""

from __future__ import annotations

from fractalpus.routing.credit_cells.bridges import (
    apply_intervention_credit_to_bandit,
    on_lane_retire_record_intervention_credit,
    rerank_cone_scars_with_intervention_trust,
)
from fractalpus.routing.credit_cells.models import (  # noqa: F401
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
    _coerce_record,
    _default_ops_dir,
    _utc_now_iso,
    resolve_escalations_path,
    resolve_trust_state_path,
)
from fractalpus.routing.credit_cells.scoring import (
    update_scar_and_routing_trust,
    update_scar_and_routing_trust_batch,
)
from fractalpus.routing.credit_cells.store import (  # noqa: F401
    _IO_LOCK,
    _atomic_append_jsonl,
    _atomic_write_json,
    load_trust_store,
    save_trust_store,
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
