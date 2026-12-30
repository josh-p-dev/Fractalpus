"""Borax shelfware organ detector and stagnant overlay/organ composting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from fractalpus.effective_work import (
    DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    STATUS_ACTIVE_EFFECTIVE,
    STATUS_ACTIVE_LOW_EFFECT,
    STATUS_UNREALIZED_POTENTIAL,
    extract_comparative_evaluation_evidence,
    is_eligible_for_comparative_retirement,
    merge_comparative_evaluation_evidence,
)

from ._common import (
    _EFFECTIVENESS_ROW_KEYS,
    ACTIVE_LOW_EFFECT_TAG,
    BORAX_SHELFWARE_TAG,
    INTEGRATION_GAP_TAG,
    UNREALIZED_POTENTIAL_TAG,
    _f,
)
from .eligibility import (
    _NON_ORGAN_CAPABILITY_KINDS,
    _add_organ_wave_counts,
    _build_overlay_release_histories,
    _chronological_waves,
    _coerce_nonneg_int,
    _collect_organ_entries,
    _count_trailing_non_dominating,
    _discover_core_organ_probes,
    _extract_explicit_non_dominating,
    _has_observed_benefit,
    _is_active_or_qualified,
    _is_non_live_or_synthetic_record,
    _make_stagnant_candidate,
    _read_jsonl_records,
    _record_wave,
    extract_wave_id,
    has_canary_verification,
    is_live_autophagy_event,
    is_prevention_guard,
)


def _scan_effectiveness_rows(
    path: Path,
    *,
    require_effectiveness_fields: bool,
    wave_times: dict[str, datetime | None],
    per_organ_waves: dict[str, dict[str, list[int]]],
    prevention_guards: set[str] | None = None,
    canary_verified_organs: set[str] | None = None,
    comparative_by_organ: dict[str, dict[str, Any]] | None = None,
) -> bool:
    if not path.is_file():
        return False
    for rec in _f("_read_jsonl_records", _read_jsonl_records)(path):
        if require_effectiveness_fields and not any(
            k in rec for k in _f("_EFFECTIVENESS_ROW_KEYS", _EFFECTIVENESS_ROW_KEYS)
        ):
            continue
        wave_id = _f("extract_wave_id", extract_wave_id)(rec)
        organ_id = str(
            rec.get("organ_id")
            or rec.get("id")
            or rec.get("capability_id")
            or rec.get("name")
            or ""
        ).strip()
        if not wave_id or not organ_id:
            continue
        if prevention_guards is not None and _f("is_prevention_guard", is_prevention_guard)(organ_id, rec):
            prevention_guards.add(organ_id)
        if canary_verified_organs is not None and _f("has_canary_verification", has_canary_verification)(rec):
            canary_verified_organs.add(organ_id)
        if comparative_by_organ is not None:
            comp = _f(
                "extract_comparative_evaluation_evidence", extract_comparative_evaluation_evidence
            )(rec)
            if comp["evaluated"]:
                comparative_by_organ[organ_id] = _f(
                    "merge_comparative_evaluation_evidence", merge_comparative_evaluation_evidence
                )(comparative_by_organ.get(organ_id), comp)
        invoked_val = _f("_coerce_nonneg_int", _coerce_nonneg_int)(
            rec.get("invoked") if "invoked" in rec else rec.get("invoked_count")
        )
        effective_val = _f("_coerce_nonneg_int", _coerce_nonneg_int)(
            rec.get("effective") if "effective" in rec else rec.get("effective_count")
        )
        invoked = invoked_val if invoked_val is not None else 0
        effective = effective_val if effective_val is not None else 0
        # Older wave summaries have counts alone. If a measurement was
        # supplied, it must show a real outcome, not execution time.
        if "measured_benefit" in rec and not _f("_has_observed_benefit", _has_observed_benefit)(rec):
            effective = 0
        _f("_record_wave", _record_wave)(wave_times, wave_id, rec)
        _f("_add_organ_wave_counts", _add_organ_wave_counts)(per_organ_waves, organ_id, wave_id, invoked, effective)
    return True


def _scan_capability_ledger_rows(
    path: Path,
    *,
    wave_times: dict[str, datetime | None],
    per_organ_waves: dict[str, dict[str, list[int]]],
    prevention_guards: set[str] | None = None,
    canary_verified_organs: set[str] | None = None,
    comparative_by_organ: dict[str, dict[str, Any]] | None = None,
) -> bool:
    if not path.is_file():
        return False
    for rec in _f("_read_jsonl_records", _read_jsonl_records)(path):
        live = _f("is_live_autophagy_event", is_live_autophagy_event)(rec)
        provenance = rec.get("provenance")
        if isinstance(provenance, Mapping):
            provenance = provenance.get("source")
        if (provenance and not live) or _f("_is_non_live_or_synthetic_record", _is_non_live_or_synthetic_record)(rec):
            continue
        kind_norm = str(rec.get("kind") or "").strip().lower()
        if kind_norm in _f("_NON_ORGAN_CAPABILITY_KINDS", _NON_ORGAN_CAPABILITY_KINDS):
            continue
        wave_id = _f("extract_wave_id", extract_wave_id)(rec)
        organ_id = str(
            rec.get("organ_id") or rec.get("capability_id") or rec.get("id") or ""
        ).strip().removeprefix("organ:").strip()
        if not wave_id or not organ_id:
            continue
        if prevention_guards is not None and _f("is_prevention_guard", is_prevention_guard)(organ_id, rec):
            prevention_guards.add(organ_id)
        if canary_verified_organs is not None and live and _f("has_canary_verification", has_canary_verification)(rec):
            canary_verified_organs.add(organ_id)
        if comparative_by_organ is not None:
            comp = _f(
                "extract_comparative_evaluation_evidence", extract_comparative_evaluation_evidence
            )(rec)
            if comp["evaluated"]:
                comparative_by_organ[organ_id] = _f(
                    "merge_comparative_evaluation_evidence", merge_comparative_evaluation_evidence
                )(comparative_by_organ.get(organ_id), comp)

        state = str(rec.get("state") or rec.get("stage") or "").strip().lower()
        explicit_invoked = _f("_coerce_nonneg_int", _coerce_nonneg_int)(
            rec.get("invoked") if "invoked" in rec else rec.get("invoked_count")
        )
        detail = rec.get("detail")
        counts = [
            count
            for source in (rec, detail)
            if isinstance(source, Mapping)
            for key in ("effective", "effective_count")
            if (count := _f("_coerce_nonneg_int", _coerce_nonneg_int)(source.get(key))) is not None
        ]

        invoked_delta = 0
        if explicit_invoked is not None:
            invoked_delta = explicit_invoked
        elif state == "invoked":
            invoked_delta = 1

        effective_delta = 0
        if live and state == "effective" and _f("_has_observed_benefit", _has_observed_benefit)(rec):
            effective_delta = min(counts, default=1)

        _f("_record_wave", _record_wave)(wave_times, wave_id, rec)
        _f("_add_organ_wave_counts", _add_organ_wave_counts)(per_organ_waves, organ_id, wave_id, invoked_delta, effective_delta)
    return True


def detect_borax_shelfware_organs(
    ops_dir: Path | str,
    *,
    min_zero_effective_waves: int = 2,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    organ_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Evaluate organ utilization and comparative retirement eligibility (Rev 62 Pillar 4).

    Hard laws:
    - ``invoked == 0`` (never invoked) is ALWAYS classified as ``UNREALIZED_POTENTIAL`` /
      ``INTEGRATION_GAP`` with ``recommended_action="diagnose_and_integrate"`` — NEVER
      ``borax_compost`` and NEVER placed in ``compost_ids``.
    - Retirement / ``BORAX_SHELFWARE_CANDIDATE`` requires BOTH fair-integration invocation
      evidence (``total_invoked >= min_fair_eval_invocations`` across
      ``>= min_zero_effective_waves`` waves) AND comparative evaluation demonstrating
      redundancy, harmful performance, or empirically measured negative/zero marginal utility.
    - Invoked organs with ``effective == 0`` that lack fair invocations or comparative
      evaluation evidence are classified as ``ACTIVE_LOW_EFFECT``
      (``investigate_and_comparatively_evaluate``), never composted.
    """
    ops_path = Path(ops_dir)
    threshold = max(1, int(min_zero_effective_waves))
    inv_floor = max(1, int(min_fair_eval_invocations))
    wave_times: dict[str, datetime | None] = {}
    per_organ_waves: dict[str, dict[str, list[int]]] = {}
    prevention_guards_seen: set[str] = set()
    canary_verified_organs: set[str] = set()
    comparative_by_organ: dict[str, dict[str, Any]] = {}
    sources_scanned: list[str] = []
    warnings: list[str] = []

    eff_history = ops_path / "consolidation" / "organ_effectiveness_history.jsonl"
    if _f("_scan_effectiveness_rows", _scan_effectiveness_rows)(
        eff_history,
        require_effectiveness_fields=False,
        wave_times=wave_times,
        per_organ_waves=per_organ_waves,
        prevention_guards=prevention_guards_seen,
        canary_verified_organs=canary_verified_organs,
        comparative_by_organ=comparative_by_organ,
    ):
        sources_scanned.append(str(eff_history))

    rel_history = ops_path / "consolidation" / "organ_release_history.jsonl"
    if _f("_scan_effectiveness_rows", _scan_effectiveness_rows)(
        rel_history,
        require_effectiveness_fields=True,
        wave_times=wave_times,
        per_organ_waves=per_organ_waves,
        prevention_guards=prevention_guards_seen,
        canary_verified_organs=canary_verified_organs,
        comparative_by_organ=comparative_by_organ,
    ):
        sources_scanned.append(str(rel_history))

    cap_ledger = ops_path / "capability_ledger.jsonl"
    if _f("_scan_capability_ledger_rows", _scan_capability_ledger_rows)(
        cap_ledger,
        wave_times=wave_times,
        per_organ_waves=per_organ_waves,
        prevention_guards=prevention_guards_seen,
        canary_verified_organs=canary_verified_organs,
        comparative_by_organ=comparative_by_organ,
    ):
        sources_scanned.append(str(cap_ledger))

    global_waves = _f("_chronological_waves", _chronological_waves)(wave_times)
    discovered_core: dict[str, dict[str, Any]] = {}
    evaluated_organs: list[str] = []
    if organ_ids is not None:
        seen_ids: set[str] = set()
        for raw_oid in organ_ids:
            oid = str(raw_oid).strip()
            if oid and oid not in seen_ids:
                seen_ids.add(oid)
                evaluated_organs.append(oid)
    else:
        discovered_core = _f("_discover_core_organ_probes", _discover_core_organ_probes)()
        eval_set: set[str] = set(per_organ_waves.keys())
        if len(global_waves) >= threshold:
            eval_set.update(discovered_core.keys())
        evaluated_organs = sorted(eval_set)

    flagged: list[dict[str, Any]] = []
    unrealized_potential_organs: list[dict[str, Any]] = []
    active_low_effect_organs: list[dict[str, Any]] = []
    protected_prevention_guards: list[dict[str, Any]] = []
    for organ_id in evaluated_organs:
        organ_bucket = per_organ_waves.get(organ_id, {})
        if organ_ids is not None or organ_id in discovered_core:
            organ_waves = list(global_waves)
        else:
            organ_waves = [w for w in global_waves if w in organ_bucket]

        timeline = [
            (w, organ_bucket.get(w, [0, 0])[0], organ_bucket.get(w, [0, 0])[1])
            for w in organ_waves
        ]
        total_invoked = sum(inv for _w, inv, _eff in timeline)
        total_effective = sum(eff for _w, _inv, eff in timeline)

        if organ_id in prevention_guards_seen or _f("is_prevention_guard", is_prevention_guard)(organ_id):
            protected_prevention_guards.append(
                {
                    "organ_id": organ_id,
                    "id": organ_id,
                    "organ_class": "prevention_guard",
                    "status": "protected_prevention_guard",
                    "compost_candidate": False,
                    "eligible_exposure_count": total_invoked,
                    "total_effective": total_effective,
                    "canary_verified": organ_id in canary_verified_organs,
                    "waves_observed": organ_waves,
                    "note": (
                        "Prevention guard is exempt from 0-effective Borax compost; "
                        "evaluate via eligible exposure and synthetic canary catch."
                    ),
                }
            )
            continue

        count = 0
        for _w, _inv, eff in reversed(timeline):
            if eff > 0:
                break
            count += 1

        if total_invoked == 0 and total_effective == 0:
            unrealized_potential_organs.append(
                {
                    "classification": _f("UNREALIZED_POTENTIAL_TAG", UNREALIZED_POTENTIAL_TAG),
                    "gap_type": _f("INTEGRATION_GAP_TAG", INTEGRATION_GAP_TAG),
                    "organ_id": organ_id,
                    "id": organ_id,
                    "kind": "organ",
                    "organ_class": "productivity_organ",
                    "utilization_state": _f("STATUS_UNREALIZED_POTENTIAL", STATUS_UNREALIZED_POTENTIAL),
                    "consecutive_zero_effective_waves": count,
                    "min_zero_effective_waves": threshold,
                    "total_invoked": 0,
                    "total_effective": 0,
                    "waves_observed": organ_waves,
                    "compost_candidate": False,
                    "recommended_state": "DIAGNOSE_AND_INTEGRATE",
                    "recommended_action": "diagnose_and_integrate",
                    "diagnostic_checks": [
                        "check_trigger",
                        "check_discovery",
                        "check_consumer",
                    ],
                    "reason": (
                        "zero_invocations_unresolved_integration_gap: "
                        "invoked==0 provides zero evidence of negative utility"
                    ),
                }
            )
            continue

        if len(global_waves) < threshold:
            continue

        comp_ev = comparative_by_organ.get(
            organ_id,
            _f("extract_comparative_evaluation_evidence", extract_comparative_evaluation_evidence)(None),
        )
        eligible, retire_reason = _f(
            "is_eligible_for_comparative_retirement", is_eligible_for_comparative_retirement
        )(
            invoked=total_invoked,
            effective=total_effective,
            observation_waves=len(organ_waves),
            min_fair_eval_invocations=inv_floor,
            min_waves=threshold,
            comparative_evidence=comp_ev,
        )

        if eligible and (
            count >= threshold or comp_ev.get("harmful") or comp_ev.get("redundant")
        ):
            flagged.append(
                {
                    "classification": _f("BORAX_SHELFWARE_TAG", BORAX_SHELFWARE_TAG),
                    "organ_id": organ_id,
                    "id": organ_id,
                    "kind": "organ",
                    "organ_class": "productivity_organ",
                    "utilization_state": (
                        _f("STATUS_ACTIVE_LOW_EFFECT", STATUS_ACTIVE_LOW_EFFECT)
                        if total_effective == 0
                        else _f("STATUS_ACTIVE_EFFECTIVE", STATUS_ACTIVE_EFFECTIVE)
                    ),
                    "consecutive_zero_effective_waves": count,
                    "min_zero_effective_waves": threshold,
                    "min_fair_eval_invocations": inv_floor,
                    "fair_eval_invocations_met": True,
                    "comparative_evidence": comp_ev,
                    "total_invoked": total_invoked,
                    "total_effective": total_effective,
                    "waves_observed": organ_waves,
                    "compost_candidate": True,
                    "recommended_state": "RETIREMENT_REVIEW",
                    "recommended_action": "borax_compost",
                    "reason": retire_reason,
                }
            )
        elif count >= threshold:
            active_low_effect_organs.append(
                {
                    "classification": _f("ACTIVE_LOW_EFFECT_TAG", ACTIVE_LOW_EFFECT_TAG),
                    "organ_id": organ_id,
                    "id": organ_id,
                    "kind": "organ",
                    "organ_class": "productivity_organ",
                    "utilization_state": _f("STATUS_ACTIVE_LOW_EFFECT", STATUS_ACTIVE_LOW_EFFECT),
                    "consecutive_zero_effective_waves": count,
                    "min_zero_effective_waves": threshold,
                    "min_fair_eval_invocations": inv_floor,
                    "fair_eval_invocations_met": total_invoked >= inv_floor,
                    "comparative_evidence": comp_ev,
                    "total_invoked": total_invoked,
                    "total_effective": total_effective,
                    "waves_observed": organ_waves,
                    "compost_candidate": False,
                    "recommended_state": "INVESTIGATE_AND_EVALUATE",
                    "recommended_action": "investigate_and_comparatively_evaluate",
                    "diagnostic_checks": [
                        "check_applicability",
                        "check_measurement",
                        "run_comparative_eval",
                    ],
                    "reason": retire_reason,
                }
            )

    flagged.sort(key=lambda item: item["organ_id"])
    unrealized_potential_organs.sort(key=lambda item: item["organ_id"])
    active_low_effect_organs.sort(key=lambda item: item["organ_id"])
    protected_prevention_guards.sort(key=lambda item: item["organ_id"])
    return {
        "classification": _f("BORAX_SHELFWARE_TAG", BORAX_SHELFWARE_TAG),
        "min_zero_effective_waves": threshold,
        "min_fair_eval_invocations": inv_floor,
        "waves_observed": global_waves,
        "organs_inspected": len(evaluated_organs),
        "borax_shelfware_count": len(flagged),
        "shelfware_count": len(flagged),
        "borax_shelfware_organs": flagged,
        "shelfware_organs": flagged,
        "unrealized_potential_count": len(unrealized_potential_organs),
        "unrealized_potential_organs": unrealized_potential_organs,
        "integration_gaps": unrealized_potential_organs,
        "integration_gap_ids": [item["organ_id"] for item in unrealized_potential_organs],
        "active_low_effect_count": len(active_low_effect_organs),
        "active_low_effect_organs": active_low_effect_organs,
        "active_low_effect_ids": [item["organ_id"] for item in active_low_effect_organs],
        "protected_prevention_guards": protected_prevention_guards,
        "compost_ids": [item["organ_id"] for item in flagged],
        "sources_scanned": sources_scanned,
        "warnings": warnings,
    }


def detect_stagnant_overlays_and_organs(
    ops_dir: Path | str,
    *,
    max_non_dominating_releases: int = 2,
    min_zero_effective_waves: int = 2,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
) -> dict[str, Any]:
    """Detect active/qualified overlays and organs stagnant across consecutive releases."""
    ops_path = Path(ops_dir)
    threshold = max(1, int(max_non_dominating_releases))
    outcome_histories = _f("_build_overlay_release_histories", _build_overlay_release_histories)(ops_path)

    overlays_by_id: dict[str, dict[str, Any]] = {}
    for rec in _f("_read_jsonl_records", _read_jsonl_records)(ops_path / "specialization" / "overlays.jsonl"):
        oid = str(rec.get("overlay_id") or rec.get("id") or "").strip()
        if oid:
            overlays_by_id[oid] = rec

    candidates: list[dict[str, Any]] = []
    for oid, rec in overlays_by_id.items():
        state = str(rec.get("state") or rec.get("status") or "ACTIVE").strip().upper() or "ACTIVE"
        if not _f("_is_active_or_qualified", _is_active_or_qualified)(state):
            continue
        if "invoked" in rec and _f("_coerce_nonneg_int", _coerce_nonneg_int)(rec.get("invoked")) == 0:
            continue
        count = _f("_extract_explicit_non_dominating", _extract_explicit_non_dominating)(rec)
        if count is None:
            count = _f("_count_trailing_non_dominating", _count_trailing_non_dominating)(outcome_histories.get(oid, []))
        if count >= threshold:
            candidates.append(_f("_make_stagnant_candidate", _make_stagnant_candidate)(oid, "overlay", state, count, threshold))

    shelfware = _f("detect_borax_shelfware_organs", detect_borax_shelfware_organs)(
        ops_path,
        min_zero_effective_waves=min_zero_effective_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
    )
    eligible_organ_ids = {sw["organ_id"] for sw in shelfware["borax_shelfware_organs"]}
    blocked_organ_ids = set(shelfware["integration_gap_ids"]) | set(
        shelfware["active_low_effect_ids"]
    )

    organs = _f("_collect_organ_entries", _collect_organ_entries)(ops_path)
    for item_id, entry in organs.items():
        state = entry["state"]
        if not _f("_is_active_or_qualified", _is_active_or_qualified)(state):
            continue
        # Rev 62 Pillar 4: legacy release-history stagnation CANNOT bypass shelfware
        # eligibility or retire UNREALIZED_POTENTIAL / ACTIVE_LOW_EFFECT organs.
        if item_id in blocked_organ_ids or item_id not in eligible_organ_ids:
            continue
        count = entry["explicit"]
        if count is None:
            count = _f("_count_trailing_non_dominating", _count_trailing_non_dominating)(entry["history"])
        if count >= threshold:
            candidates.append(_f("_make_stagnant_candidate", _make_stagnant_candidate)(item_id, entry["kind"], state, count, threshold))

    by_id: dict[str, dict[str, Any]] = {item["id"]: item for item in candidates}
    for sw in shelfware["borax_shelfware_organs"]:
        oid = sw["organ_id"]
        if oid in by_id:
            by_id[oid]["classification"] = _f("BORAX_SHELFWARE_TAG", BORAX_SHELFWARE_TAG)
            by_id[oid]["recommended_action"] = "borax_compost"
            by_id[oid]["consecutive_zero_effective_waves"] = sw["consecutive_zero_effective_waves"]
        else:
            merged = dict(sw)
            merged["current_state"] = "ACTIVE"
            candidates.append(merged)
            by_id[oid] = merged

    candidates.sort(key=lambda item: (item["kind"], item["id"]))
    return {
        "max_non_dominating_releases": threshold,
        "overlays_inspected": len(overlays_by_id),
        "organs_inspected": len(organs),
        "stagnant_count": len(candidates),
        "stagnant_candidates": candidates,
        "borax_shelfware_count": shelfware["borax_shelfware_count"],
        "borax_shelfware_organs": shelfware["borax_shelfware_organs"],
        "unrealized_potential_count": shelfware["unrealized_potential_count"],
        "unrealized_potential_organs": shelfware["unrealized_potential_organs"],
        "integration_gaps": shelfware["integration_gaps"],
        "integration_gap_ids": shelfware["integration_gap_ids"],
        "active_low_effect_count": shelfware["active_low_effect_count"],
        "active_low_effect_organs": shelfware["active_low_effect_organs"],
        "active_low_effect_ids": shelfware["active_low_effect_ids"],
        "compost_ids": [item["id"] for item in candidates],
    }


def _build_borax_archive_metadata(item: Mapping[str, Any]) -> dict[str, Any]:
    """Construct normalized archive metadata for a Borax shelfware / organ record."""
    comp_ev = item.get("comparative_evidence")
    total_invoked = (
        item.get("total_invoked")
        if "total_invoked" in item
        else item.get("eligible_exposure_count", 0)
    )
    return {
        "organ_id": str(item.get("organ_id") or item.get("id") or ""),
        "classification": str(item.get("classification") or item.get("status") or ""),
        "waves_observed": list(item.get("waves_observed") or []),
        "total_invoked": int(total_invoked or 0),
        "total_effective": int(item.get("total_effective", 0) or 0),
        "comparative_evidence": dict(comp_ev) if isinstance(comp_ev, Mapping) else None,
    }


def detect_borax_cli_shelfware(
    ops_dir: Path | str,
    *,
    min_zero_effective_waves: int = 2,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    organ_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Detect Borax CLI-shelfware candidates enriched with archive metadata.

    Preserves Rev 62 Pillar 4 fail-closed guarantees: organs with ``invoked == 0``
    remain in ``unrealized_potential_organs`` / ``integration_gap_ids`` and are
    never placed in ``cli_shelfware_candidates`` or ``compost_ids``.
    """
    shelfware = _f("detect_borax_shelfware_organs", detect_borax_shelfware_organs)(
        ops_dir,
        min_zero_effective_waves=min_zero_effective_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
        organ_ids=organ_ids,
    )
    cli_shelfware_candidates: list[dict[str, Any]] = []
    for item in shelfware.get("borax_shelfware_organs", []):
        enriched = dict(item)
        enriched["archive_metadata"] = _build_borax_archive_metadata(item)
        cli_shelfware_candidates.append(enriched)

    return {
        "classification": _f("BORAX_SHELFWARE_TAG", BORAX_SHELFWARE_TAG),
        "cli_shelfware_candidates": cli_shelfware_candidates,
        "cli_shelfware_count": len(cli_shelfware_candidates),
        "unrealized_potential_organs": list(shelfware.get("unrealized_potential_organs", [])),
        "integration_gap_ids": list(shelfware.get("integration_gap_ids", [])),
        "active_low_effect_organs": list(shelfware.get("active_low_effect_organs", [])),
        "active_low_effect_ids": list(shelfware.get("active_low_effect_ids", [])),
        "protected_prevention_guards": list(shelfware.get("protected_prevention_guards", [])),
        "compost_ids": list(shelfware.get("compost_ids", [])),
        "sources_scanned": list(shelfware.get("sources_scanned", [])),
    }


def collect_borax_pruning_candidates(
    ops_dir: Path | str,
    *,
    min_zero_effective_waves: int = 2,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    organ_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Emit normalized pruning candidate dicts for the autonomous pruning pipeline.

    Only proven ``BORAX_SHELFWARE_CANDIDATE`` items with ``compost_candidate is True``
    (and ``total_invoked > 0``) receive ``eligible_for_pruning=True``.
    ``UNREALIZED_POTENTIAL`` (``invoked == 0``), ``ACTIVE_LOW_EFFECT``, and
    ``protected_prevention_guards`` are emitted with ``eligible_for_pruning=False``.
    """
    report = _f("detect_borax_cli_shelfware", detect_borax_cli_shelfware)(
        ops_dir,
        min_zero_effective_waves=min_zero_effective_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
        organ_ids=organ_ids,
    )
    borax_tag = _f("BORAX_SHELFWARE_TAG", BORAX_SHELFWARE_TAG)
    candidates: list[dict[str, Any]] = []

    def _append_candidate(
        item: Mapping[str, Any],
        *,
        eligible_for_pruning: bool,
        default_classification: str,
        default_action: str,
        default_reason: str,
    ) -> None:
        organ_id = str(item.get("organ_id") or item.get("id") or "").strip()
        if not organ_id:
            return
        raw_path = item.get("path")
        path_val = str(raw_path) if raw_path is not None else None
        raw_meta = item.get("archive_metadata")
        archive_metadata = (
            dict(raw_meta) if isinstance(raw_meta, Mapping) else _build_borax_archive_metadata(item)
        )
        candidates.append(
            {
                "candidate_id": f"borax-{organ_id}",
                "source": "borax_shelfware",
                "organ_id": organ_id,
                "path": path_val,
                "classification": str(
                    item.get("classification") or item.get("status") or default_classification
                ),
                "eligible_for_pruning": eligible_for_pruning,
                "recommended_action": str(item.get("recommended_action") or default_action),
                "reason": str(item.get("reason") or item.get("note") or default_reason),
                "archive_metadata": archive_metadata,
            }
        )

    for item in report.get("cli_shelfware_candidates", []):
        is_eligible = (
            item.get("compost_candidate") is True
            and str(item.get("classification") or "") == borax_tag
            and int(item.get("total_invoked", 0) or 0) > 0
        )
        _append_candidate(
            item,
            eligible_for_pruning=is_eligible,
            default_classification=borax_tag,
            default_action="borax_compost",
            default_reason="comparative_retirement_eligible",
        )

    for item in report.get("unrealized_potential_organs", []):
        _append_candidate(
            item,
            eligible_for_pruning=False,
            default_classification=_f("UNREALIZED_POTENTIAL_TAG", UNREALIZED_POTENTIAL_TAG),
            default_action="diagnose_and_integrate",
            default_reason="zero_invocations_unresolved_integration_gap",
        )

    for item in report.get("active_low_effect_organs", []):
        _append_candidate(
            item,
            eligible_for_pruning=False,
            default_classification=_f("ACTIVE_LOW_EFFECT_TAG", ACTIVE_LOW_EFFECT_TAG),
            default_action="investigate_and_comparatively_evaluate",
            default_reason="insufficient_comparative_evidence",
        )

    for item in report.get("protected_prevention_guards", []):
        _append_candidate(
            item,
            eligible_for_pruning=False,
            default_classification="protected_prevention_guard",
            default_action="retain_prevention_guard",
            default_reason="protected_prevention_guard",
        )

    return candidates
