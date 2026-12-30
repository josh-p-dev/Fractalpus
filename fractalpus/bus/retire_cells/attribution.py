"""Causal blame attribution, 5-state outcome classification, and role attribution."""
from __future__ import annotations

import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.bus.retire_cells.common import _log_degraded_hook

def _attribute_and_record_causal_blame_on_retire(
    *,
    target_ops: pathlib.Path,
    shift_records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run CausalSCM blame attribution on retired outcomes and feed Brier calibration."""
    if not target_ops.exists() or not shift_records:
        return {"blame_records_emitted": 0, "brier_outcomes_emitted": 0, "blame_ids": []}

    from fractalpus.calibration.brier_tracker import record_causal_blame_outcome
    from fractalpus.causal_replay import (
        append_causal_blame_record,
        build_retire_causal_blame_record,
    )

    blame_emitted = 0
    brier_emitted = 0
    blame_ids: list[str] = []
    outcomes_path = target_ops / "calibration_outcomes.jsonl"

    for rec in shift_records:
        is_verified = rec.get("outcome_verified") is True
        is_rolled_back = rec.get("rolled_back") is True
        if not is_verified and not is_rolled_back:
            continue
        blame_rec = build_retire_causal_blame_record(
            conversation_id=str(rec.get("conversation_id") or ""),
            wave_id=str(rec.get("wave_id") or ""),
            role=str(rec.get("role") or "coordinator"),
            level=str(rec.get("level") or "L2"),
            model=str(rec.get("model") or ""),
            active_gear=str(rec.get("active_gear") or "unknown"),
            pr_number=rec.get("pr_number"),
            candidate_sha=str(rec.get("candidate_sha") or ""),
            outcome_verified=is_verified,
            retirement_only=not is_verified,
            verified_pass=bool(rec.get("passed", False)),
            rolled_back=is_rolled_back,
            merged=bool(rec.get("merged", False)),
            ci_passed=rec.get("ci_passed") if rec.get("ci_evaluated") else None,
            first_pass_ci=rec.get("first_pass_ci") if rec.get("ci_evaluated") else None,
            independent_verifier_passed=(
                rec.get("independent_verifier_passed") if rec.get("verifier_evaluated") else None
            ),
            verifier_verdict=str(rec.get("verifier_verdict") or ""),
            operational_credit=float(rec.get("operational_credit") or 0.0),
            decision_effect_state=str(rec.get("decision_effect_state") or ""),
            decision_effect_enforced=bool(rec.get("decision_effect_enforced", False)),
            predicted_prob=rec.get("predicted_prob"),
            failure_source="retire",
        )
        append_causal_blame_record(target_ops, blame_rec)
        blame_emitted += 1
        blame_ids.append(blame_rec["blame_id"])
        rec["blame_id"] = blame_rec["blame_id"]
        rec["primary_blame_node"] = blame_rec["primary_blame_node"]
        rec["primary_blame_responsibility"] = blame_rec["primary_blame_responsibility"]
        rec["failure_signature"] = blame_rec["failure_signature"]
        try:
            if record_causal_blame_outcome(blame_rec, outcomes_path=outcomes_path) is not None:
                brier_emitted += 1
        except Exception as exc:
            _log_degraded_hook("brier_tracker", exc, ops_dir=target_ops)

    return {
        "blame_records_emitted": blame_emitted,
        "brier_outcomes_emitted": brier_emitted,
        "blame_ids": blame_ids,
    }


def _classify_five_state_outcome(
    evidence: Mapping[str, Any],
    *,
    rolled_back: bool,
) -> str:
    """Emit canonical 5-state verified outcome classification (#3396)."""
    if rolled_back or evidence.get("rolled_back") is True:
        return "ROLLED_BACK"
    if evidence.get("outcome_verified") is not True:
        return "UNVERIFIED_RETIREMENT_ONLY"
    verdict = str(evidence.get("verifier_verdict") or "").strip().upper()
    if verdict in {"CONTESTED", "INCONCLUSIVE", "NEEDS_WITNESS"}:
        return "CONTESTED_OR_INCONCLUSIVE"
    if evidence.get("verified_pass") is True:
        return "VERIFIED_PASS"
    return "VERIFIED_FAIL"


def _resolve_semantic_task_family(
    *,
    card: Mapping[str, Any],
    pre_dispatch_binding: Mapping[str, Any] | None = None,
    squad_overlay: Mapping[str, Any] | None = None,
    ctx: Mapping[str, Any],
    done_data: Mapping[str, Any] | None,
    owned_globs: Any,
    role_val: str,
    resolved_wave_id: str,
) -> str:
    """Resolve a concrete non-'general', non-'*' semantic_task_family.

    Prefers trusted card/binding/overlay sources ahead of validated done_data.
    """
    for src in (card, pre_dispatch_binding or {}, squad_overlay or {}, ctx, done_data or {}):
        for key in ("semantic_task_family", "task_family"):
            raw = str(src.get(key) or "").strip()
            if raw and raw.lower() not in {"general", "*"}:
                return raw

    if isinstance(owned_globs, str):
        globs_list = [owned_globs]
    elif isinstance(owned_globs, Sequence):
        globs_list = [str(g or "").strip() for g in owned_globs]
    else:
        globs_list = []

    skip_segments = {"", ".", "..", "*", "**", "fractalpus", "src", "lib", "tests", "test"}
    for raw_glob in globs_list:
        norm = raw_glob.replace("\\", "/").strip("/")
        for seg in norm.split("/"):
            clean = seg.strip().lower()
            if clean and clean not in skip_segments and "*" not in clean and "?" not in clean:
                return clean.split(".")[0] or clean

    wave_clean = str(resolved_wave_id or "").strip()
    if wave_clean and wave_clean.lower() not in {"general", "*"}:
        return wave_clean

    role_clean = str(role_val or "builder").strip().lower() or "builder"
    return f"{role_clean}_task"


def _resolve_role_outcome_attribution(
    *,
    card: Mapping[str, Any],
    pre_dispatch_binding: Mapping[str, Any],
    squad_overlay: Mapping[str, Any],
    ctx: Mapping[str, Any],
    done_data: Mapping[str, Any] | None,
    owned_globs: Any,
    role_val: str,
    level_val: str,
    slot: str,
    resolved_wave_id: str,
) -> dict[str, Any]:
    """Resolve concrete attribution fields for RoleOutcomeEventV1 before emission.

    - Preserves explicit persona ``position_slot`` (e.g. ``a_1``, ``a_2``) independently
      of the operational shift ``slot`` (e.g. ``l3_test``).
    - Does NOT fabricate ``builder:builder-base`` / ``builder-squad`` for an unattributed
      ``(builder, general)`` or ``(worker, general)`` lane with no real assignment/card.
    """
    semantic_task_family = _resolve_semantic_task_family(
        card=card,
        pre_dispatch_binding=pre_dispatch_binding,
        squad_overlay=squad_overlay,
        ctx=ctx,
        done_data=done_data,
        owned_globs=owned_globs,
        role_val=role_val,
        resolved_wave_id=resolved_wave_id,
    )

    explicit_overlay_ids = [
        str(x).strip()
        for x in (
            card.get("overlay_ids")
            or pre_dispatch_binding.get("overlay_ids")
            or squad_overlay.get("overlay_ids")
            or ctx.get("overlay_ids")
            or ()
        )
        if str(x).strip() and str(x).strip() != "*"
    ]
    explicit_overlay_id = str(
        card.get("overlay_id")
        or pre_dispatch_binding.get("overlay_id")
        or squad_overlay.get("overlay_id")
        or ctx.get("overlay_id")
        or ""
    ).strip()
    if explicit_overlay_id == "*":
        explicit_overlay_id = ""
    if not explicit_overlay_id and explicit_overlay_ids:
        explicit_overlay_id = explicit_overlay_ids[0]

    explicit_squad_id = (
        str(card.get("squad_id") or "").strip()
        or str(pre_dispatch_binding.get("squad_chemistry_id") or pre_dispatch_binding.get("squad_id") or "").strip()
        or str(squad_overlay.get("squad_id") or "").strip()
        or str(ctx.get("squad_id") or "").strip()
    )
    if explicit_squad_id == "*":
        explicit_squad_id = ""

    explicit_persona_pair_id = (
        str(card.get("persona_pair_id") or "").strip()
        or str(pre_dispatch_binding.get("persona_pair_id") or "").strip()
        or str(squad_overlay.get("persona_pair_id") or "").strip()
        or str(ctx.get("persona_pair_id") or "").strip()
    )
    if explicit_persona_pair_id == "*":
        explicit_persona_pair_id = ""

    # Preserve explicit persona seat (a_1 / a_2) independently of operational shift slot.
    explicit_position_slot = (
        str(card.get("position_slot") or "").strip()
        or str(pre_dispatch_binding.get("position_slot") or "").strip()
        or str(squad_overlay.get("position_slot") or "").strip()
        or str(ctx.get("position_slot") or "").strip()
        or str((done_data or {}).get("position_slot") or "").strip()
    )
    if explicit_position_slot == "*":
        explicit_position_slot = ""

    raw_task_family = ""
    for src in (card, pre_dispatch_binding, squad_overlay, ctx, done_data or {}):
        cand = str(src.get("semantic_task_family") or src.get("task_family") or "").strip().lower()
        if cand:
            raw_task_family = cand
            break

    role_norm = str(role_val or "").strip().lower()
    is_placebo = bool(
        card.get("is_placebo") is True
        or ctx.get("is_placebo") is True
        or pre_dispatch_binding.get("is_placebo") is True
        or squad_overlay.get("is_placebo") is True
        or (done_data or {}).get("is_placebo") is True
        or str(
            card.get("selection_arm")
            or ctx.get("selection_arm")
            or pre_dispatch_binding.get("selection_arm")
            or ""
        ).strip().lower()
        == "placebo"
        or explicit_persona_pair_id.strip().lower() == "placebo"
    )
    has_real_assignment = bool(
        explicit_overlay_id
        or explicit_squad_id
        or explicit_persona_pair_id
        or explicit_position_slot
    )
    is_unattributed_laundered = (
        not is_placebo
        and not has_real_assignment
        and (role_norm, raw_task_family) in {("builder", "general"), ("worker", "general")}
    )

    if is_unattributed_laundered:
        return {
            "persona_pair_id": "",
            "position_slot": "",
            "overlay_id": "",
            "overlay_ids": (),
            "squad_id": "",
            "semantic_task_family": raw_task_family or semantic_task_family,
            "is_placebo": False,
        }

    overlay_id = explicit_overlay_id or f"{role_val}-base"
    overlay_ids = explicit_overlay_ids or [overlay_id]
    squad_id = explicit_squad_id or f"{role_val}-squad"
    position_slot = (
        explicit_position_slot
        or str(slot or "").strip()
        or str(card.get("slot") or "").strip()
        or str(ctx.get("slot") or "").strip()
        or str(level_val or "").strip().lower()
        or "a_1"
    )
    if position_slot == "*":
        position_slot = "a_1"
    persona_pair_id = (
        "placebo"
        if is_placebo and not explicit_persona_pair_id
        else (explicit_persona_pair_id or f"{role_val}:{overlay_id}")
    )

    return {
        "persona_pair_id": persona_pair_id,
        "position_slot": position_slot,
        "overlay_id": overlay_id,
        "overlay_ids": tuple(overlay_ids),
        "squad_id": squad_id,
        "semantic_task_family": semantic_task_family,
        "is_placebo": is_placebo,
    }


def _has_utilization_veto(*sources: Any) -> bool:
    """Return True if any top-level or nested source records utilized_behavior_verified=False."""
    nested_keys = (
        "done_sentinel_data",
        "outcome_evidence",
        "attribution",
        "utilization",
        "verification",
        "metadata",
        "pre_dispatch_binding",
        "squad_overlay",
    )
    queue: list[Mapping[str, Any]] = [s for s in sources if isinstance(s, Mapping)]
    seen: set[int] = set()
    while queue:
        cur = queue.pop()
        obj_id = id(cur)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if cur.get("utilized_behavior_verified") is False:
            return True
        for k in nested_keys:
            sub = cur.get(k)
            if isinstance(sub, Mapping):
                queue.append(sub)
    return False
