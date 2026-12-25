"""RSI enrichment, routing telemetry, and specialization recording cell."""
from __future__ import annotations

from datetime import datetime, timezone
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
    select_specialist as _FALLBACK_SELECT_SPECIALIST,
)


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
    except Exception:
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
) -> dict[str, Any] | None:
    """Fail-open emit RoutingDecisionReceiptV1 to <ops_dir>/routing_ledger.jsonl."""
    receipt_cls = _ob_attr("RoutingDecisionReceiptV1", _FALLBACK_ROUTING_DECISION_RECEIPT_V1)
    emit_fn = _ob_attr("emit_routing_decision_receipt", _FALLBACK_EMIT_ROUTING_DECISION_RECEIPT)
    if receipt_cls is None or emit_fn is None:
        return None
    if ops_dir is None or not ops_dir.exists():
        return None
    try:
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
            active_gear=str(active_gear or "cruise"),
            jev_signals=dict(jev_signals or {}),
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
    except Exception:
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
    except Exception:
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
        except Exception:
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
    except Exception:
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
    except Exception:
        return False
