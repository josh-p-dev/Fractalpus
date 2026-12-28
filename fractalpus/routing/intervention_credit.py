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
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from fractalpus.eval.intervention_telemetry import (
    InterventionRecord,
    query_interventions,
    record_intervention,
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

TRUST_STATE_REL_PATH: Path = Path("routing") / "intervention_trust_state.json"
ESCALATIONS_REL_PATH: Path = Path("eval") / "ignored_warning_escalations.jsonl"

DEFAULT_PREVENTED_TRUST_BOOST: float = 0.25
DEFAULT_PREVENTED_PRIORITY_BOOST: float = 0.15
DEFAULT_PREVENTED_ALPHA_CREDIT: float = 1.0
DEFAULT_UNHEEDED_PRIORITY_FLOOR: float = 1.25
DEFAULT_UNHEEDED_PRIORITY_BOOST: float = 0.20
DEFAULT_UNHEEDED_BETA_PENALTY: float = 1.0
DEFAULT_NOISY_ALARM_DECAY_FACTOR: float = 0.92
DEFAULT_NOISY_ALARM_MIN_STREAK: int = 3
DEFAULT_NOISY_ALARM_MIN_TRUST: float = 0.20
DEFAULT_MAX_TRUST_WEIGHT: float = 3.0
DEFAULT_MAX_RISK_PRIORITY: float = 3.0
_MAX_ESCALATION_HISTORY: int = 32

_IO_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_ops_dir(ops_dir: str | Path | None = None) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops)
    return Path(".ops")


def resolve_trust_state_path(
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> Path:
    if state_path is not None:
        return Path(state_path)
    return _default_ops_dir(ops_dir) / TRUST_STATE_REL_PATH


def resolve_escalations_path(
    *,
    ops_dir: str | Path | None = None,
    escalations_path: str | Path | None = None,
) -> Path:
    if escalations_path is not None:
        return Path(escalations_path)
    return _default_ops_dir(ops_dir) / ESCALATIONS_REL_PATH


@dataclass
class WarningTrustState:
    """Persisted trust, risk priority, and routing prior state for one warning/scar."""

    warning_id: str
    warning_source: str = "unknown"
    trust_weight: float = 1.0
    risk_priority: float = 1.0
    routing_prior_alpha_delta: float = 0.0
    routing_prior_beta_delta: float = 0.0
    prevented_disaster_count: int = 0
    unheeded_failure_count: int = 0
    ignored_harmless_count: int = 0
    ignored_harmless_streak: int = 0
    insufficient_intervention_count: int = 0
    false_negative_count: int = 0
    escalations: list[dict[str, Any]] = field(default_factory=list)
    last_credit_class: str = ""
    last_updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "warning_id": self.warning_id,
            "warning_source": self.warning_source,
            "trust_weight": round(self.trust_weight, 6),
            "risk_priority": round(self.risk_priority, 6),
            "routing_prior_alpha_delta": round(self.routing_prior_alpha_delta, 6),
            "routing_prior_beta_delta": round(self.routing_prior_beta_delta, 6),
            "prevented_disaster_count": self.prevented_disaster_count,
            "unheeded_failure_count": self.unheeded_failure_count,
            "ignored_harmless_count": self.ignored_harmless_count,
            "ignored_harmless_streak": self.ignored_harmless_streak,
            "insufficient_intervention_count": self.insufficient_intervention_count,
            "false_negative_count": self.false_negative_count,
            "escalations": list(self.escalations),
            "last_credit_class": self.last_credit_class,
            "last_updated_utc": self.last_updated_utc,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> WarningTrustState:
        escalations_raw = raw.get("escalations")
        escalations = (
            [dict(e) for e in escalations_raw if isinstance(e, Mapping)]
            if isinstance(escalations_raw, list)
            else []
        )
        return cls(
            warning_id=str(raw.get("warning_id", "")),
            warning_source=str(raw.get("warning_source", "unknown")),
            trust_weight=float(raw.get("trust_weight", 1.0)),
            risk_priority=float(raw.get("risk_priority", 1.0)),
            routing_prior_alpha_delta=float(raw.get("routing_prior_alpha_delta", 0.0)),
            routing_prior_beta_delta=float(raw.get("routing_prior_beta_delta", 0.0)),
            prevented_disaster_count=int(raw.get("prevented_disaster_count", 0)),
            unheeded_failure_count=int(raw.get("unheeded_failure_count", 0)),
            ignored_harmless_count=int(raw.get("ignored_harmless_count", 0)),
            ignored_harmless_streak=int(raw.get("ignored_harmless_streak", 0)),
            insufficient_intervention_count=int(raw.get("insufficient_intervention_count", 0)),
            false_negative_count=int(raw.get("false_negative_count", 0)),
            escalations=escalations,
            last_credit_class=str(raw.get("last_credit_class", "")),
            last_updated_utc=str(raw.get("last_updated_utc", "")),
        )


@dataclass(frozen=True)
class InterventionCreditResult:
    """Receipt returned by :func:`update_scar_and_routing_trust`."""

    warning_id: str
    warning_source: str
    credit_class: str
    trust_weight_before: float
    trust_weight_after: float
    risk_priority_before: float
    risk_priority_after: float
    routing_prior_alpha_delta: float
    routing_prior_beta_delta: float
    escalation_logged: bool
    decayed_noisy_alarm: bool
    reason: str
    state: WarningTrustState

    def to_dict(self) -> dict[str, Any]:
        return {
            "warning_id": self.warning_id,
            "warning_source": self.warning_source,
            "credit_class": self.credit_class,
            "trust_weight_before": round(self.trust_weight_before, 6),
            "trust_weight_after": round(self.trust_weight_after, 6),
            "risk_priority_before": round(self.risk_priority_before, 6),
            "risk_priority_after": round(self.risk_priority_after, 6),
            "routing_prior_alpha_delta": round(self.routing_prior_alpha_delta, 6),
            "routing_prior_beta_delta": round(self.routing_prior_beta_delta, 6),
            "escalation_logged": self.escalation_logged,
            "decayed_noisy_alarm": self.decayed_noisy_alarm,
            "reason": self.reason,
            "state": self.state.to_dict(),
        }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    with _IO_LOCK:
        fd = os.open(str(path), flags, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)


def load_trust_store(
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> dict[str, WarningTrustState]:
    """Load persisted warning/scar trust state from disk."""
    path = resolve_trust_state_path(ops_dir=ops_dir, state_path=state_path)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    warnings_raw = raw.get("warnings") if isinstance(raw, Mapping) else None
    if not isinstance(warnings_raw, Mapping):
        return {}
    store: dict[str, WarningTrustState] = {}
    for wid, entry in warnings_raw.items():
        if isinstance(entry, Mapping):
            item = dict(entry)
            item.setdefault("warning_id", str(wid))
            store[str(wid)] = WarningTrustState.from_mapping(item)
    return store


def save_trust_store(
    store: Mapping[str, WarningTrustState],
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> Path:
    """Atomically persist warning/scar trust state to disk."""
    path = resolve_trust_state_path(ops_dir=ops_dir, state_path=state_path)
    payload = {
        "schema_version": "InterventionTrustStateV1",
        "updated_utc": _utc_now_iso(),
        "warnings": {wid: st.to_dict() for wid, st in sorted(store.items())},
    }
    with _IO_LOCK:
        _atomic_write_json(path, payload)
    return path


def _coerce_record(record: InterventionRecord | Mapping[str, Any]) -> InterventionRecord:
    if isinstance(record, InterventionRecord):
        return record
    return InterventionRecord.from_mapping(record)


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


def apply_intervention_credit_to_bandit(
    bandit: Any,
    records: Iterable[InterventionRecord | Mapping[str, Any]] | None = None,
    *,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    trust_store: dict[str, WarningTrustState] | None = None,
    context_defaults: Mapping[str, Any] | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Autonomic bridge plugging SS-31 intervention credit into ``ContextualThompsonBandit``."""
    from fractalpus.routing.thompson_bandit import (
        BanditContextKey,
        normalize_complexity_bucket,
    )

    if records is None:
        loaded_records: list[InterventionRecord] = query_interventions(
            ops_dir=ops_dir,
            ledger_path=ledger_path,
        )
    else:
        loaded_records = [_coerce_record(r) for r in records]

    defaults = dict(context_defaults) if context_defaults is not None else {}
    store = (
        trust_store
        if trust_store is not None
        else load_trust_store(ops_dir=ops_dir)
    )
    applied_alpha = 0.0
    applied_beta = 0.0
    adjustments = 0
    results: list[InterventionCreditResult] = []

    for rec in loaded_records:
        res = update_scar_and_routing_trust(
            rec,
            trust_store=store,
            ops_dir=ops_dir,
            persist=False,
        )
        results.append(res)
        if res.routing_prior_alpha_delta == 0.0 and res.routing_prior_beta_delta == 0.0:
            continue
        ctx_map = dict(defaults)
        ctx_map.update(rec.context)
        gear = str(ctx_map.get("gear") or "").strip().lower()
        if not gear:
            continue
        ctx_key = BanditContextKey(
            level=str(ctx_map.get("level") or "*").strip().lower() or "*",
            role=str(ctx_map.get("role") or "*").strip().lower() or "*",
            complexity_bucket=normalize_complexity_bucket(ctx_map.get("complexity_bucket")),
            repo_stack=str(ctx_map.get("repo_stack") or "unknown").strip().lower() or "unknown",
        )
        for backoff_key in ctx_key.backoff_chain():
            posterior = bandit._get_or_create_posterior(backoff_key, gear)
            posterior.alpha = max(1e-6, posterior.alpha + res.routing_prior_alpha_delta)
            posterior.beta = max(1e-6, posterior.beta + res.routing_prior_beta_delta)
        applied_alpha += res.routing_prior_alpha_delta
        applied_beta += res.routing_prior_beta_delta
        adjustments += 1

    if persist:
        save_trust_store(store, ops_dir=ops_dir)

    return {
        "records_processed": len(loaded_records),
        "bandit_adjustments": adjustments,
        "total_alpha_delta": round(applied_alpha, 6),
        "total_beta_delta": round(applied_beta, 6),
        "results": [r.to_dict() for r in results],
    }


def rerank_cone_scars_with_intervention_trust(
    scar_hits: Sequence[Mapping[str, Any]],
    *,
    ops_dir: str | Path | None = None,
    trust_store: Mapping[str, WarningTrustState] | None = None,
) -> list[dict[str, Any]]:
    """Autonomic bridge reranking ``memory_cone_injector`` scar hits by SS-31 trust."""
    store = (
        trust_store
        if trust_store is not None
        else load_trust_store(ops_dir=ops_dir)
    )
    reranked: list[dict[str, Any]] = []
    for raw_hit in scar_hits:
        hit = dict(raw_hit)
        wid = str(hit.get("id") or hit.get("warning_id") or hit.get("scar_id") or "")
        st = store.get(wid)
        base_score = float(hit.get("score", 1.0))
        trust = st.trust_weight if st is not None else 1.0
        priority = st.risk_priority if st is not None else 1.0
        effective_score = base_score * trust * priority
        hit["intervention_trust_weight"] = round(trust, 6)
        hit["intervention_risk_priority"] = round(priority, 6)
        hit["prevented_disaster_count"] = st.prevented_disaster_count if st is not None else 0
        hit["ignored_harmless_streak"] = st.ignored_harmless_streak if st is not None else 0
        hit["effective_score"] = round(effective_score, 6)
        reranked.append(hit)
    reranked.sort(key=lambda item: float(item["effective_score"]), reverse=True)
    return reranked


def on_lane_retire_record_intervention_credit(
    *,
    lane_cid: str,
    outcome: str,
    warnings: Sequence[Mapping[str, Any]] | None = None,
    default_plan_delta_detected: bool = False,
    default_warning_source: str = "hook",
    context: Mapping[str, Any] | None = None,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    state_path: str | Path | None = None,
    escalations_path: str | Path | None = None,
    bandit: Any = None,
) -> dict[str, Any]:
    """Autonomic closeout bridge for ``bus/retire.py``.

    Records telemetry for every warning issued during the lane's lifecycle,
    updates persisted SS-31 scar/routing trust state, logs ignored-warning
    escalations, and optionally applies prior adjustments directly to ``bandit``.
    """
    if not warnings:
        return {
            "lane_cid": str(lane_cid),
            "recorded_count": 0,
            "escalations_logged": 0,
            "bandit_adjustments": 0,
            "results": [],
        }

    store = load_trust_store(ops_dir=ops_dir, state_path=state_path)
    recorded: list[InterventionRecord] = []
    results: list[InterventionCreditResult] = []
    escalations_logged = 0

    for item in warnings:
        wid = str(item.get("warning_id") or item.get("id") or item.get("scar_id") or "")
        if not wid:
            continue
        wsrc = str(item.get("warning_source") or default_warning_source)
        issued = bool(item.get("warning_issued", True))
        delta = bool(item.get("plan_delta_detected", default_plan_delta_detected))
        risk = item.get("predicted_risk")
        merged_ctx = dict(context) if context is not None else {}
        if isinstance(item.get("context"), Mapping):
            merged_ctx.update(item["context"])
        rec = record_intervention(
            warning_id=wid,
            warning_source=wsrc,
            warning_issued=issued,
            plan_delta_detected=delta,
            outcome=outcome,
            lane_cid=lane_cid,
            predicted_risk=float(risk) if risk is not None else None,
            context=merged_ctx,
            ops_dir=ops_dir,
            ledger_path=ledger_path,
        )
        recorded.append(rec)
        res = update_scar_and_routing_trust(
            rec,
            trust_store=store,
            ops_dir=ops_dir,
            state_path=state_path,
            escalations_path=escalations_path,
            persist=False,
        )
        results.append(res)
        if res.escalation_logged:
            escalations_logged += 1

    save_trust_store(store, ops_dir=ops_dir, state_path=state_path)

    bandit_adjustments = 0
    if bandit is not None and recorded:
        bridge_res = apply_intervention_credit_to_bandit(
            bandit,
            recorded,
            ops_dir=ops_dir,
            trust_store=load_trust_store(ops_dir=ops_dir, state_path=state_path),
            context_defaults=context,
            persist=False,
        )
        bandit_adjustments = int(bridge_res["bandit_adjustments"])

    return {
        "lane_cid": str(lane_cid),
        "recorded_count": len(recorded),
        "escalations_logged": escalations_logged,
        "bandit_adjustments": bandit_adjustments,
        "results": [r.to_dict() for r in results],
    }
