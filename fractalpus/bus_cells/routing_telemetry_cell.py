"""RSI enrichment, routing telemetry, and specialization recording cell."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import pathlib
from typing import Any
import uuid

from ._shared import (
    RoleOutcomeEventV1 as _FALLBACK_ROLE_OUTCOME_EVENT_V1,
    RoutingDecisionReceiptV1 as _FALLBACK_ROUTING_DECISION_RECEIPT_V1,
    SelectionReceiptV1 as _FALLBACK_SELECTION_RECEIPT_V1,
    SpecializationStore as _FALLBACK_SPECIALIZATION_STORE,
    TierOutcomeLedgerEntryV1 as _FALLBACK_TIER_OUTCOME_LEDGER_ENTRY_V1,
    _ob_attr,
    _rsi_enrich_launch_brief as _FALLBACK_RSI_ENRICH_LAUNCH_BRIEF,
    emit_routing_decision_receipt as _FALLBACK_EMIT_ROUTING_DECISION_RECEIPT,
    emit_tier_outcome_entry as _FALLBACK_EMIT_TIER_OUTCOME_ENTRY,
    record_degraded_organ,
    select_specialist as _FALLBACK_SELECT_SPECIALIST,
)

try:
    from fractalpus.economics.cage_cal import (
        CommunicationEdge as _CageCommunicationEdge,
        VoterRecord as _CageVoterRecord,
        debias_communication_graph as _debias_communication_graph,
        evaluate_apsm_round as _evaluate_apsm_round,
    )
except Exception as _exc:
    record_degraded_organ("cage_cal", _exc, context="routing_telemetry_cell.import", emit_stderr=False)
    _CageCommunicationEdge = None  # type: ignore[assignment]
    _CageVoterRecord = None  # type: ignore[assignment]
    _debias_communication_graph = None  # type: ignore[assignment]
    _evaluate_apsm_round = None  # type: ignore[assignment]


def _norm_role(role: str) -> str:
    fn = _ob_attr("normalize_composable_role")
    if callable(fn):
        return fn(role)
    return str(role or "").strip().lower()


def _enrich_brief_with_rsi(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None,
    slot: str,
    level: str,
    role: str,
    owned_globs: list[str] | tuple[str, ...],
    tags: list[str] | tuple[str, ...],
    brief_text: str,
    wave_id: str | None = None,
) -> str:
    """Fail-open Trigger A enrichment via fractalpus.rsi.consult.enrich_launch_brief (<= 900c)."""
    enrich_fn = _ob_attr("_rsi_enrich_launch_brief", _FALLBACK_RSI_ENRICH_LAUNCH_BRIEF)
    if enrich_fn is None:
        return brief_text
    target_ops = ops_dir if ops_dir is not None else (repo_root / ".ops")
    if not target_ops.exists():
        return brief_text
    try:
        return enrich_fn(
            repo_root=repo_root,
            ops_dir=target_ops,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )
    except Exception as exc:
        record_degraded_organ("rsi_consult", exc, context=f"_enrich_brief_with_rsi:{slot}", ops_dir=target_ops)
        return brief_text


def _emit_launch_routing_receipt(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    budget_reservation_id: str = "",
    slot: str = "",
    level: str = "",
    role: str = "",
    model: str = "",
    active_gear: str = "cruise",
    tags: list[str] | tuple[str, ...] = (),
    policy_mode: str = "shadow",
    policy_version: str = "v3.0.0",
    reason_codes: list[str] | None = None,
    jev_signals: dict[str, Any] | None = None,
    candidates: list[dict[str, Any]] | None = None,
    dispatch_policy: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open emit RoutingDecisionReceiptV1 to <ops_dir>/routing_ledger.jsonl."""
    receipt_cls = _ob_attr("RoutingDecisionReceiptV1", _FALLBACK_ROUTING_DECISION_RECEIPT_V1)
    emit_fn = _ob_attr("emit_routing_decision_receipt", _FALLBACK_EMIT_ROUTING_DECISION_RECEIPT)
    if receipt_cls is None or emit_fn is None:
        return None
    if ops_dir is None or not ops_dir.exists():
        return None
    try:
        eff_jev_signals = dict(jev_signals or {})
        eff_gear = str(active_gear or "cruise")
        if isinstance(dispatch_policy, Mapping):
            tb = dispatch_policy.get("thompson_bandit")
            if isinstance(tb, Mapping):
                eff_jev_signals["thompson_bandit"] = dict(tb)
                if tb.get("selected_gear"):
                    eff_gear = str(tb["selected_gear"])
            pb = dispatch_policy.get("pareto_bandit")
            if isinstance(pb, Mapping):
                eff_jev_signals["pareto_bandit"] = dict(pb)
        receipt = receipt_cls(
            schema_version="1.0",
            receipt_id=f"rdr-{uuid.uuid4().hex[:16]}",
            policy_version=policy_version,
            policy_mode=policy_mode,
            conversation_id=str(conversation_id or ""),
            budget_reservation_id=str(budget_reservation_id or ""),
            input_features={
                "slot": str(slot or ""),
                "level": str(level or ""),
                "role": str(role or ""),
                "tags": [str(t) for t in tags if str(t).strip()],
            },
            active_gear=eff_gear,
            jev_signals=eff_jev_signals,
            candidates=list(candidates or []),
            selected={
                "model": str(model or ""),
                "level": str(level or ""),
                "role": str(role or ""),
                "external_peer_sniper": False,
            },
            reason_codes=list(reason_codes or ["route_model_for_role"]),
            peer_sniper_enabled=False,
        )
        ledger_path = ops_dir / "routing_ledger.jsonl"
        return emit_fn(ledger_path, receipt)
    except Exception as exc:
        record_degraded_organ("routing_ledger", exc, context=f"_emit_launch_routing_receipt:{slot}", ops_dir=ops_dir)
        return None


def record_cage_cal_quorum_telemetry(
    *,
    ops_dir: pathlib.Path | None,
    voters: Sequence[Any],
    edges: Sequence[Any] = (),
    outcome_choice: str | None = None,
    audit_propensity: float = 1.0,
    conversation_id: str = "",
    slot: str = "",
    use_jev: bool = False,
) -> dict[str, Any] | None:
    """Fail-open CAGE-Cal quorum debiasing + APSM audit telemetry persisted to .ops/routing/cage_cal_ledger.jsonl."""
    if _debias_communication_graph is None or _CageVoterRecord is None:
        return None
    if not voters:
        return None
    try:
        voter_records: list[Any] = []
        for raw_v in voters:
            if isinstance(raw_v, _CageVoterRecord):
                voter_records.append(raw_v)
            elif isinstance(raw_v, Mapping):
                voter_records.append(
                    _CageVoterRecord(
                        voter_id=str(raw_v["voter_id"]),
                        pre_vote=str(raw_v["pre_vote"]),
                        pre_confidence=float(raw_v.get("pre_confidence", 0.5)),
                        post_vote=str(raw_v.get("post_vote", raw_v["pre_vote"])),
                        post_confidence=float(raw_v.get("post_confidence", raw_v.get("pre_confidence", 0.5))),
                        model_family=str(raw_v.get("model_family", "default")),
                        rationale=str(raw_v.get("rationale", "")),
                        evidence_refs=tuple(str(r) for r in (raw_v.get("evidence_refs") or ())),
                    )
                )
        if not voter_records:
            return None

        edge_records: list[Any] = []
        if _CageCommunicationEdge is not None:
            for raw_e in edges or ():
                if isinstance(raw_e, _CageCommunicationEdge):
                    edge_records.append(raw_e)
                elif isinstance(raw_e, Mapping):
                    edge_records.append(
                        _CageCommunicationEdge(
                            speaker=str(raw_e["speaker"]),
                            listener=str(raw_e["listener"]),
                            influence_weight=float(raw_e.get("influence_weight", 1.0)),
                            evidence_refs=tuple(str(r) for r in (raw_e.get("evidence_refs") or ())),
                            message=str(raw_e.get("message", "")),
                        )
                    )

        debiased = _debias_communication_graph(voter_records, edge_records, use_jev=use_jev)
        receipt: dict[str, Any] = {
            "schema_version": "1.0",
            "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "conversation_id": str(conversation_id or ""),
            "slot": str(slot or ""),
            "voter_count": len(voter_records),
            "edge_count": len(edge_records),
            "raw_post_winner": debiased.raw_post_winner,
            "debiased_winner": debiased.debiased_winner,
            "sycophancy_alert": bool(debiased.sycophancy_alert),
            "flip_cascade_ratio": round(float(debiased.flip_cascade_ratio), 6),
            "effective_independent_voters": round(float(debiased.effective_independent_voters), 6),
            "sycophantic_voters": list(debiased.sycophantic_voters),
            "evidence_backed_flips": list(debiased.evidence_backed_flips),
            "calibrated_probabilities": {
                str(k): round(float(v), 6) for k, v in debiased.calibrated_probabilities.items()
            },
            "jev_rationale_used": bool(debiased.jev_rationale_used),
            "jev_cost_usd": float(debiased.jev_cost_usd),
        }

        if outcome_choice and _evaluate_apsm_round is not None:
            apsm = _evaluate_apsm_round(
                voter_records,
                str(outcome_choice),
                audit_propensity=float(audit_propensity),
                weights=debiased.voter_weights,
            )
            receipt["apsm"] = {
                "audited_outcome": apsm.audited_outcome,
                "collective_utility": float(apsm.collective_utility),
                "ipw_brier": round(float(apsm.ipw_brier.ipw_brier), 6),
                "hajek_ipw_brier": round(float(apsm.ipw_brier.hajek_ipw_brier), 6),
                "audited_count": int(apsm.ipw_brier.audited_count),
                "pivot_scores": {
                    vid: {
                        "marginal_utility": float(ps.marginal_utility),
                        "clarke_payment": float(ps.clarke_payment),
                        "brier_loss": float(ps.brier_loss),
                        "was_pivotal": bool(ps.was_pivotal),
                    }
                    for vid, ps in apsm.pivot_scores.items()
                },
            }

        if ops_dir is not None and pathlib.Path(ops_dir).is_dir():
            routing_dir = pathlib.Path(ops_dir) / "routing"
            routing_dir.mkdir(parents=True, exist_ok=True)
            ledger_path = routing_dir / "cage_cal_ledger.jsonl"
            line = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n"
            with ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return receipt
    except Exception as exc:
        record_degraded_organ(
            "cage_cal",
            exc,
            context=f"record_cage_cal_quorum_telemetry:{slot or conversation_id}",
            ops_dir=ops_dir,
        )
        return None


def _emit_retire_tier_outcome(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    budget_reservation_id: str = "",
    receipt_id: str = "",
    model: str = "",
    level: str = "",
    role: str = "",
    active_gear: str = "cruise",
    passed: bool = True,
    actual_usd: float = 0.0,
    wall_seconds: float = 0.0,
    context_vector: tuple[float, ...] = (),
) -> dict[str, Any] | None:
    """Fail-open emit TierOutcomeLedgerEntryV1 to <ops_dir>/tier_outcomes.jsonl."""
    entry_cls = _ob_attr("TierOutcomeLedgerEntryV1", _FALLBACK_TIER_OUTCOME_LEDGER_ENTRY_V1)
    emit_fn = _ob_attr("emit_tier_outcome_entry", _FALLBACK_EMIT_TIER_OUTCOME_ENTRY)
    if entry_cls is None or emit_fn is None:
        return None
    if ops_dir is None or not ops_dir.exists():
        return None
    try:
        usd_val = float(actual_usd) if actual_usd is not None else 0.0
        entry = entry_cls(
            schema_version="1.0",
            entry_id=f"toe-{uuid.uuid4().hex[:16]}",
            receipt_id=str(receipt_id or ""),
            conversation_id=str(conversation_id or ""),
            budget_reservation_id=str(budget_reservation_id or ""),
            active_gear=str(active_gear or "cruise"),
            model=str(model or ""),
            level=str(level or ""),
            role=str(role or ""),
            first_pass_ci=bool(passed),
            merged=bool(passed),
            rolled_back=not bool(passed),
            wall_seconds=float(wall_seconds or 0.0),
            actual_usd=usd_val,
            cost_per_merged_pr_usd=usd_val if passed else 0.0,
            context_vector=tuple(float(v) for v in context_vector),
            reward_scalar=1.0 if passed else 0.0,
        )
        outcomes_path = ops_dir / "tier_outcomes.jsonl"
        return emit_fn(outcomes_path, entry)
    except Exception as exc:
        record_degraded_organ("tier_outcomes", exc, context=f"_emit_retire_tier_outcome:{conversation_id}", ops_dir=ops_dir)
        return None


def _record_launch_specialization(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    task_text: str,
    task_family: str,
    level: str,
    role: str,
    tags: list[str] | tuple[str, ...] = (),
    delivered_prompt_sha256: str = "",
    use_jev: bool = True,
) -> dict[str, str]:
    """Fail-open specialization selection + receipt recording on launch."""
    select_fn = _ob_attr("select_specialist", _FALLBACK_SELECT_SPECIALIST)
    store_cls = _ob_attr("SpecializationStore", _FALLBACK_SPECIALIZATION_STORE)
    receipt_cls = _ob_attr("SelectionReceiptV1", _FALLBACK_SELECTION_RECEIPT_V1)
    if select_fn is None or store_cls is None:
        return {}
    if ops_dir is None or not ops_dir.exists():
        return {}
    try:
        store = store_cls(ops_dir / "specialization")
        try:
            scorecards = store.load_scorecards()
        except Exception as exc:
            record_degraded_organ("specialization_store", exc, context="load_scorecards", ops_dir=ops_dir, emit_stderr=False)
            scorecards = None
        norm_role = _norm_role(role)
        candidates = [
            {
                "role": norm_role,
                "task_families": [task_family] if task_family else [],
                "tags": [str(t) for t in tags if str(t).strip()],
                "prompt_sha256": delivered_prompt_sha256,
            }
        ]
        if norm_role != "coordinator":
            candidates.append(
                {
                    "role": "coordinator",
                    "task_families": [],
                    "tags": ["generalist", "coordinator"],
                    "prompt_sha256": "",
                }
            )
        receipt = select_fn(
            task_text=str(task_text or "")[:1200],
            task_family=str(task_family or "general"),
            candidates=candidates,
            scorecards=scorecards,
            task_tags=tuple(str(t) for t in tags if str(t).strip()),
            conversation_id=str(conversation_id or ""),
            level=str(level or "L3"),
            generalist_role=norm_role or "coordinator",
            use_jev=bool(use_jev),
            delivered_prompt_sha256=delivered_prompt_sha256,
        )
        if receipt_cls is not None and not isinstance(receipt, receipt_cls):
            return {}
        store.record_selection_receipt(receipt)
        return {
            "selection_receipt_id": str(receipt.receipt_id),
            "outcome_link_id": str(receipt.outcome_link_id),
            "selection_chosen_role": str(receipt.chosen_role),
        }
    except Exception as exc:
        record_degraded_organ("specialization_selector", exc, context=f"_record_launch_specialization:{conversation_id}", ops_dir=ops_dir)
        return {}


def _record_role_outcome_event(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    role_id: str,
    task_family: str = "general",
    outcome_link_id: str = "",
    receipt_id: str = "",
    prompt_sha256: str = "",
    verified_pass: bool = False,
    first_pass_merge: bool = False,
    ci_passed: bool = False,
    independent_verifier_passed: bool = False,
    token_cost_usd: float = 0.0,
    latency_sec: float = 0.0,
) -> bool:
    """Fail-open RoleOutcomeEventV1 ingestion into SpecializationStore."""
    event_cls = _ob_attr("RoleOutcomeEventV1", _FALLBACK_ROLE_OUTCOME_EVENT_V1)
    store_cls = _ob_attr("SpecializationStore", _FALLBACK_SPECIALIZATION_STORE)
    if event_cls is None or store_cls is None:
        return False
    if ops_dir is None or not ops_dir.exists():
        return False
    try:
        store = store_cls(ops_dir / "specialization")
        event = event_cls(
            schema_version="1.0",
            event_id=f"roe-{uuid.uuid4().hex[:16]}",
            outcome_link_id=str(outcome_link_id or ""),
            receipt_id=str(receipt_id or ""),
            conversation_id=str(conversation_id or ""),
            role_id=_norm_role(role_id or "coordinator"),
            prompt_sha256=str(prompt_sha256 or ""),
            task_family=str(task_family or "general"),
            verified_pass=bool(verified_pass),
            first_pass_merge=bool(first_pass_merge),
            ci_passed=bool(ci_passed),
            independent_verifier_passed=bool(independent_verifier_passed),
            token_cost_usd=float(token_cost_usd or 0.0),
            latency_sec=float(latency_sec or 0.0),
            recorded_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        store.ingest_outcome_event(event)
        return True
    except Exception as exc:
        record_degraded_organ("specialization_store", exc, context=f"_record_role_outcome_event:{conversation_id}", ops_dir=ops_dir)
        return False
