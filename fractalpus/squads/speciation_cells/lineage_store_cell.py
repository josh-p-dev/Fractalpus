"""Atomic lineage persistence, promotion gating, and retirement cell."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.specialization import SpecializationStore, SquadBlueprintV1
from fractalpus.specialization._helpers import normalize_task_family
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.squads.speciation_cells.models_cell import (
    SpeciationAction,
    SquadFitnessMetrics,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    normalize_outcome_row as _normalize_outcome_row_impl,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    utc_now_iso as _utc_now_iso,
)
from fractalpus.topology_ledger import canonical_json_sha256


def read_jsonl_rows_safe(
    path: Path,
    *,
    normalize_row: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Safely read and normalize JSONL outcome rows, skipping malformed lines."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return []
    row_normalizer = normalize_row or (
        lambda r: _normalize_outcome_row_impl(r, normalize_family=normalize_task_family)
    )
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, Mapping):
            continue
        rows.append(row_normalizer(obj))
    return rows


def load_repo_outcomes_impl(
    repo_root: str | Path,
    *,
    outcomes_path: str | Path | None = None,
    normalize_row: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Load and deduplicate outcome events from repo JSONL stores."""
    root = Path(repo_root).resolve()
    if outcomes_path is not None:
        paths = [Path(outcomes_path)]
    else:
        paths = [
            root / ".ops" / "role_outcomes.jsonl",
            root / ".ops" / "specialization" / "role_outcomes.jsonl",
        ]

    merged: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    for p in paths:
        for row in read_jsonl_rows_safe(p, normalize_row=normalize_row):
            eid = str(row.get("event_id") or "").strip()
            if eid:
                if eid in seen_event_ids:
                    continue
                seen_event_ids.add(eid)
            merged.append(row)
    return merged


def verify_receipt_chain_safe(ledger: Path) -> bool:
    """Return True iff the Jev receipt ledger exists and verifies cleanly."""
    if not ledger.is_file():
        return False
    try:
        from fractalpus.jev_receipts import verify_receipt_chain

        result = verify_receipt_chain(ledger)
        return bool(result.get("ok")) if isinstance(result, Mapping) else bool(result)
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        return False


def squad_to_overlay_records(squad: SquadBlueprintV1) -> list[dict[str, Any]]:
    """Flatten a ``SquadBlueprintV1`` into overlay persistence records."""
    records: list[dict[str, Any]] = []
    for member in squad.members:
        records.append(
            {
                "overlay_id": member.overlay_id,
                "squad_id": squad.squad_id,
                "base_role": member.base_role,
                "domain_focus": member.domain_focus,
                "state": squad.state,
                "instructions": member.instructions_delta,
                "instructions_sha256": member.instructions_sha256,
                "firewall_receipt_sha256": squad.firewall_receipt_sha256,
                "updated_utc": squad.updated_utc or squad.created_utc,
            }
        )
    return records


def persist_speciation_state(
    store: SpecializationStore,
    existing_squads: Sequence[SquadBlueprintV1],
    final_squads: Sequence[SquadBlueprintV1],
) -> bool:
    """Persist ``squads.jsonl`` and merged ``overlays.jsonl``; return True if semantically changed."""
    existing_squads_semantic = sorted(
        (
            {
                k: v
                for k, v in s.to_dict().items()
                if k not in ("updated_utc", "blueprint_sha256")
            }
            for s in existing_squads
        ),
        key=lambda d: str(d.get("squad_id", "")),
    )
    final_squads_semantic = sorted(
        (
            {
                k: v
                for k, v in s.to_dict().items()
                if k not in ("updated_utc", "blueprint_sha256")
            }
            for s in final_squads
        ),
        key=lambda d: str(d.get("squad_id", "")),
    )
    store.save_squads_jsonl(list(final_squads))
    existing_overlays = store.load_overlays_jsonl()
    merged_by_overlay_id: dict[str, dict[str, Any]] = {}
    passthrough_overlays: list[dict[str, Any]] = []
    for rec in existing_overlays:
        oid = str(rec.get("overlay_id") or "").strip()
        if oid:
            merged_by_overlay_id[oid] = dict(rec)
        else:
            passthrough_overlays.append(dict(rec))
    for squad in final_squads:
        for rec in squad_to_overlay_records(squad):
            merged_by_overlay_id[rec["overlay_id"]] = rec
    final_overlays = passthrough_overlays + [
        merged_by_overlay_id[k] for k in sorted(merged_by_overlay_id)
    ]
    store.save_overlays_jsonl(final_overlays)
    existing_overlays_semantic = [
        {k: v for k, v in rec.items() if k != "updated_utc"}
        for rec in existing_overlays
    ]
    final_overlays_semantic = [
        {k: v for k, v in rec.items() if k != "updated_utc"}
        for rec in final_overlays
    ]
    return (
        existing_squads_semantic != final_squads_semantic
        or existing_overlays_semantic != final_overlays_semantic
    )


def prune_underperformers_impl(
    squads: Sequence[SquadBlueprintV1],
    fitness_by_id: Mapping[str, SquadFitnessMetrics],
    *,
    store: SpecializationStore | None = None,
    min_evidence: int = 3,
    emit_effect: Callable[..., Any] | None = None,
) -> tuple[list[SquadBlueprintV1], list[str], list[SpeciationAction]]:
    """Retire squads performing below solo baseline with sufficient evidence."""
    if isinstance(min_evidence, bool) or int(min_evidence) < 0:
        raise ValueError(f"min_evidence must be a non-negative int, got {min_evidence!r}")
    updated_squads: list[SquadBlueprintV1] = []
    pruned_ids: list[str] = []
    actions: list[SpeciationAction] = []
    now_iso = _utc_now_iso()

    for squad in squads:
        fit = fitness_by_id.get(squad.squad_id)
        should_prune = (
            squad.state != "RETIRED"
            and fit is not None
            and fit.n_attempts >= min_evidence
            and (
                fit.wilson_ci_high < fit.solo_baseline_pass_rate
                or fit.pass_rate < fit.solo_baseline_pass_rate
            )
        )
        if should_prune and fit is not None:
            reason = (
                f"pruned_below_baseline(pass={fit.pass_rate:.3f},"
                f"ci_high={fit.wilson_ci_high:.3f},"
                f"baseline={fit.solo_baseline_pass_rate:.3f},"
                f"n={fit.n_attempts})"
            )
            retired = SquadBlueprintV1(
                squad_id=squad.squad_id,
                version=squad.version,
                domain_signature=squad.domain_signature,
                task_families=squad.task_families,
                state="RETIRED",
                topology_mode=squad.topology_mode,
                members=squad.members,
                parent_squad_sha256=squad.parent_squad_sha256,
                causal_synergy_score=fit.synergy_lift,
                solo_baseline_pass_rate=fit.solo_baseline_pass_rate,
                squad_pass_rate=fit.pass_rate,
                evidence_count=fit.n_attempts,
                firewall_receipt_sha256=squad.firewall_receipt_sha256,
                reason=reason,
                expiry_utc=squad.expiry_utc,
                created_utc=squad.created_utc,
                updated_utc=now_iso,
            )
            updated_squads.append(retired)
            pruned_ids.append(squad.squad_id)
            actions.append(
                SpeciationAction(
                    action_type="prune",
                    squad_id=squad.squad_id,
                    reason=reason,
                    parent_squad_sha256=squad.blueprint_sha256,
                    details=fit.to_dict(),
                )
            )
            if store is not None:
                store.append_negative_ledger(
                    {
                        "event_type": "squad_pruned",
                        "squad_id": squad.squad_id,
                        "blueprint_sha256": squad.blueprint_sha256,
                        "reason": reason,
                        "fitness": fit.to_dict(),
                        "recorded_utc": now_iso,
                    }
                )
        else:
            updated_squads.append(squad)

    if pruned_ids and emit_effect is not None:
        emit_effect(
            action="prune_underperformers",
            consumer_id="squads.speciation_prune_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.prune_underperformers",
            before=f"pool:{len(squads)}",
            after=f"pruned:{len(pruned_ids)}",
            receipt_id=f"prune:{','.join(pruned_ids)[:48]}",
            effective=True,
            detail={
                "pruned_ids": list(pruned_ids),
                "pruned_count": len(pruned_ids),
            },
        )

    return (updated_squads, pruned_ids, actions)


def evaluate_and_promote_squad_candidate_impl(
    squad_id: str,
    instructions: str,
    replay_tasks: Sequence[Any] = (),
    *,
    evaluator: Any = None,
    baseline_scores: Sequence[float] | None = None,
    min_lift: float = 0.0,
    current_state: str = "DRAFT",
    metadata: Mapping[str, Any] | None = None,
    self_reported_confidence: float | None = None,
    expired: bool = False,
    expiry_reason: str = "",
    firewall_check: Callable[..., tuple[bool, Any, str]] | None = None,
) -> dict[str, Any]:
    """Gate squad promotion through ``DRAFT -> SHADOW -> ACTIVE -> RETIRED``."""
    from fractalpus.evolution.shadow_worktree import (
        LIFECYCLE_ACTIVE,
        LIFECYCLE_DRAFT,
        LIFECYCLE_RETIRED,
        LIFECYCLE_SHADOW,
        evaluate_shadow_candidate,
        run_shadow_lifecycle_transition,
    )

    if expired:
        retire_receipt = run_shadow_lifecycle_transition(
            str(current_state or LIFECYCLE_ACTIVE).upper(),
            LIFECYCLE_RETIRED,
            entity_id=squad_id,
            expiry_reason=expiry_reason or "expired_ttl",
        )
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": False,
            "lifecycle_state": LIFECYCLE_RETIRED,
            "firewall_status": "UNCHECKED",
            "verified_lift": None,
            "reason": retire_receipt.reason,
            "receipt_sha256": retire_receipt.receipt_sha256,
            "transition_receipt": retire_receipt.to_dict(),
        }

    fw_fn = firewall_check or _check_overlay_boundary_firewall
    fw_allowed, fw_violations, fw_sha = fw_fn(
        squad_id,
        instructions,
        metadata=metadata,
    )
    if not fw_allowed:
        receipt_sha = canonical_json_sha256(
            {
                "squad_id": squad_id,
                "lifecycle_state": "BLOCKED",
                "firewall_status": "BLOCK",
                "violations": list(fw_violations),
                "firewall_sha256": fw_sha,
            }
        )
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": True,
            "lifecycle_state": "BLOCKED",
            "firewall_status": "BLOCK",
            "violations": list(fw_violations),
            "verified_lift": 0.0,
            "reason": "blocked_by_overlay_boundary_firewall",
            "receipt_sha256": receipt_sha,
        }

    shadow_res = evaluate_shadow_candidate(
        instructions,
        replay_tasks,
        candidate_id=squad_id,
        baseline_scores=baseline_scores,
        evaluator=evaluator,
        min_lift=min_lift,
        current_state=current_state or LIFECYCLE_DRAFT,
        target_path=f"squads/{squad_id}",
        overlay_metadata=metadata,
        self_reported_confidence=self_reported_confidence,
    )
    if shadow_res.blocked:
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": True,
            "lifecycle_state": "BLOCKED",
            "firewall_status": "BLOCK",
            "violations": list(shadow_res.firewall_decision.violations),
            "verified_lift": 0.0,
            "reason": shadow_res.reason,
            "receipt_sha256": shadow_res.receipt_sha256,
            "shadow_result": shadow_res.to_dict(),
        }

    if not shadow_res.promoted:
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": False,
            "lifecycle_state": LIFECYCLE_SHADOW,
            "firewall_status": shadow_res.firewall_decision.status,
            "verified_lift": shadow_res.verified_lift,
            "reason": shadow_res.reason,
            "receipt_sha256": shadow_res.receipt_sha256,
            "shadow_result": shadow_res.to_dict(),
        }

    norm_cur = str(current_state or LIFECYCLE_DRAFT).strip().upper()
    if norm_cur == LIFECYCLE_DRAFT:
        run_shadow_lifecycle_transition(
            LIFECYCLE_DRAFT,
            LIFECYCLE_SHADOW,
            entity_id=squad_id,
            firewall_decision=shadow_res.firewall_decision,
        )
    active_receipt = run_shadow_lifecycle_transition(
        LIFECYCLE_SHADOW,
        LIFECYCLE_ACTIVE,
        entity_id=squad_id,
        firewall_decision=shadow_res.firewall_decision,
        shadow_result=shadow_res,
    )
    return {
        "squad_id": squad_id,
        "promoted": True,
        "blocked": False,
        "lifecycle_state": LIFECYCLE_ACTIVE,
        "firewall_status": shadow_res.firewall_decision.status,
        "verified_lift": shadow_res.verified_lift,
        "reason": active_receipt.reason,
        "receipt_sha256": active_receipt.receipt_sha256,
        "transition_receipt": active_receipt.to_dict(),
        "shadow_result": shadow_res.to_dict(),
    }
