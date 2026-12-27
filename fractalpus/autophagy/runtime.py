"""Active autophagy runtime for read-only organ ROI scoring from the capability ledger."""

from __future__ import annotations

from collections.abc import Mapping
import json
import math
from pathlib import Path
from typing import Any
import uuid

from fractalpus.consolidation.autophagy import (
    extract_wave_id,
    has_canary_verification,
    has_observed_benefit,
    is_live_autophagy_event,
    is_prevention_guard,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    STATUS_ACTIVE_EFFECTIVE,
    STATUS_ACTIVE_LOW_EFFECT,
    STATUS_INTEGRATION_GAP,
    STATUS_UNREALIZED_POTENTIAL,
    classify_organ_utilization,
    evaluate_decision_effect_gates,
    extract_comparative_evaluation_evidence,
    is_eligible_for_comparative_retirement,
    merge_comparative_evaluation_evidence,
    observed_savings,
)
from fractalpus.octopus_brain.ledger import reported_organ_savings

__all__ = ["record_consumer_decision", "score_organ_roi_from_ledger"]

_ORGAN_ID = "autophagy"
_LEDGER_REL_PATH = Path(".ops") / "capability_ledger.jsonl"
_LIVE_PROVENANCE_SOURCES = frozenset({"live", "live_execution"})
_NON_ORGAN_CAPABILITY_KINDS = frozenset({"smartscript", "skill", "mcp_tool", "command"})


_NUMERIC_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "ms_saved": ("ms_saved", "saved_ms"),
    "saved_ms": ("saved_ms", "ms_saved"),
    "tokens_saved_est": ("tokens_saved_est", "tokens_saved", "saved_tokens"),
    "tokens_saved": ("tokens_saved", "saved_tokens", "tokens_saved_est"),
}


def record_consumer_decision(
    ops_dir: Path,
    *,
    producer: str,
    consumer: str,
    phase: str,
    event: str,
    before: Any,
    after: Any,
    execution_id: str = "",
    provenance: str = "live_execution",
) -> None:
    """Record the consumed change, letting the ledger gate and atomically pair receipts."""
    from fractalpus.octopus_ledger import emitter
    from fractalpus.octopus_reflexes.fast_reflex import _resolve_wave_id

    try:
        ops_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return  # Telemetry must not break read-only consumers.

    contract = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": producer,
        "identified_consumer": consumer,
        "consumer_id": consumer,
        "activation_mechanism": event,
        "default_on": True,
        "provenance": provenance,
    }
    changed = before != after and provenance == "live_execution"
    effect = None
    if changed:
        effect = {
            **contract,
            "schema_version": DECISION_EFFECT_SCHEMA,
            "behavioral_delta": {"before": before, "after": after},
            "crashed": False,
        }
    wave = extract_wave_id({"execution_id": execution_id})
    # The activation helper appends state-only rows. Adapt the gated record
    # before the atomic write so mesh readers always see a complete stage.
    record = emitter._build_record(
        organ_id=producer,
        phase=phase,
        event_type="effective" if changed else "invoked",
        execution_id=execution_id.strip() or uuid.uuid4().hex,
        kind="organ",
        ts_utc=emitter._utc_now_iso(),
        latency_ms=0.0,
        tokens_saved_est=0,
        cost_usd_saved=0.0,
        provenance=provenance,
        detail={"surface": phase, "event": event, "wave_id": _resolve_wave_id(ops_dir.parent, wave)},
        decision_contract=contract,
        decision_effect=effect,
    )
    record["stage"] = record["state"]
    records = [record]
    if record["stage"] == "effective":
        detail = record["detail"]
        invoked = dict(
            record,
            event_id=uuid.uuid4().hex,
            event_type="invoked",
            state="invoked",
            stage="invoked",
            detail=dict(detail, decision_effect_state="INVOKED", operational_credit=0.0),
        )
        records.insert(0, invoked)
        detail["outcome_label"] = "SOUND"
        detail["evidence"] = detail["decision_effect"]["behavioral_delta"]
    emitter._atomic_append_records(emitter.resolve_ledger_path(ops_dir=ops_dir), records)


def _extract_numeric(record: dict[str, Any], key: str) -> float | None:
    """Extract a finite non-boolean numeric value from measured_benefit, detail, provenance, or top-level record."""
    detail = record.get("detail")
    prov = record.get("provenance")
    containers: list[Mapping[str, Any]] = []
    for base in (detail, prov, record):
        if isinstance(base, Mapping):
            mb = base.get("measured_benefit")
            if isinstance(mb, Mapping):
                containers.append(mb)
    for base in (detail, prov, record):
        if isinstance(base, Mapping):
            containers.append(base)
    candidate_keys = _NUMERIC_KEY_ALIASES.get(key, (key,))
    for container in containers:
        for cand in candidate_keys:
            if cand not in container:
                continue
            raw = container[cand]
            if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
                continue
            val = float(raw)
            if math.isfinite(val):
                return val
    return None


def _is_non_live_or_synthetic(record: Mapping[str, Any]) -> bool:
    """Return True when a ledger record is explicitly marked synthetic/non-live."""
    prov = record.get("provenance")
    prov_dict = prov if isinstance(prov, Mapping) else None
    detail = record.get("detail")
    detail_dict = detail if isinstance(detail, Mapping) else None
    for container in (record, prov_dict, detail_dict):
        if isinstance(container, Mapping):
            if any(container.get(flag) for flag in ("dry_run", "fixture", "synthetic_test")):
                return True
    source = prov_dict.get("source") if isinstance(prov_dict, Mapping) else prov
    if isinstance(source, str):
        norm = source.strip().lower()
        if norm and norm not in _LIVE_PROVENANCE_SOURCES:
            return True
    return False


def score_organ_roi_from_ledger(
    repo_root: Path | str,
    *,
    min_observation_waves: int = 1,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    execution_id: str = "",
    emit_ledger: bool = True,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Compute read-only per-organ ROI scores from ``.ops/capability_ledger.jsonl``.

    Reads the ledger *before* emitting autophagy's own event(s) so self-emissions
    never inflate the observed metrics for this invocation. Never deletes or
    modifies any source files.

    Rev 62 Pillar 4 Hard Law:
    - Zero invocation (``invoked == 0``) provides ZERO evidence of negative utility
      and is classified as ``integration_gap`` / ``UNREALIZED_POTENTIAL`` with
      diagnostic remediation (``check_trigger``, ``check_discovery``, ``check_consumer``)
      — NEVER recommended for compost/retirement.
    - Retirement recommendations require BOTH fair-integration invocation evidence
      (``invoked >= min_fair_eval_invocations`` across ``>= min_observation_waves``)
      AND comparative evaluation demonstrating redundancy, harm, or negative/insufficient
      marginal utility.
    - Bucket-A prevention guards are strictly exempt from compost recommendations.
    """
    root = Path(repo_root)
    ledger_path = Path(ops_dir) / _LEDGER_REL_PATH.name if ops_dir is not None else root / _LEDGER_REL_PATH
    min_waves = max(1, int(min_observation_waves))
    inv_floor = max(1, int(min_fair_eval_invocations))

    raw_stats: dict[str, dict[str, Any]] = {}
    all_waves: set[str] = set()
    untagged_records_skipped = 0
    legacy_tokens = 0
    legacy_ms = 0.0

    if ledger_path.is_file():
        try:
            content = ledger_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""

        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue

            live = is_live_autophagy_event(record)
            prov = record.get("provenance")
            prov_source = prov.get("source") if isinstance(prov, Mapping) else prov
            if (prov_source and not live) or _is_non_live_or_synthetic(record):
                continue

            kind_norm = str(record.get("kind") or "").strip().lower()
            if kind_norm in _NON_ORGAN_CAPABILITY_KINDS:
                continue

            cap_raw = record.get("capability_id") or record.get("organ_id")
            if not isinstance(cap_raw, str):
                continue
            cap_id = cap_raw.strip().removeprefix("organ:").strip()
            if not cap_id:
                continue

            wave_id = extract_wave_id(record)
            if not wave_id:
                untagged_records_skipped += 1
                # Pre-schema ledgers duplicated estimates on both lifecycle
                # rows. Retain their report totals without creating a wave,
                # scoring an organ, or treating estimates as measurements.
                if "schema_version" not in record and "provenance" not in record:
                    tokens, ms = reported_organ_savings(record)
                    legacy_tokens += tokens
                    legacy_ms += ms
                continue

            entry = raw_stats.setdefault(
                cap_id,
                {
                    "invoked": 0,
                    "effective": 0,
                    "tokens_saved_est": 0,
                    "ms_saved": 0.0,
                    "waves": set(),
                    "is_prevention_guard": False,
                    "canary_verified": False,
                    "comparative_evidence": extract_comparative_evaluation_evidence(None),
                },
            )
            if is_prevention_guard(cap_id, record):
                entry["is_prevention_guard"] = True
            if live and has_canary_verification(record):
                entry["canary_verified"] = True

            rec_comp = extract_comparative_evaluation_evidence(record)
            if rec_comp["evaluated"]:
                entry["comparative_evidence"] = merge_comparative_evaluation_evidence(
                    entry["comparative_evidence"], rec_comp
                )

            entry["waves"].add(wave_id)
            all_waves.add(wave_id)

            state = str(record.get("state") or record.get("stage") or "").strip().lower()
            if state == "invoked":
                entry["invoked"] += 1
            elif state == "effective" and live:
                detail = record.get("detail")
                measured = has_observed_benefit(record)
                if isinstance(detail, Mapping) and "decision_effect" in detail:
                    if evaluate_decision_effect_gates(record)["effective_state"] != "EFFECTIVE":
                        continue
                elif not measured:
                    continue
                entry["effective"] += 1
                if not measured:
                    continue  # A verified decision is not a savings measurement.
                savings = observed_savings(record)
                has_mb = any(
                    isinstance(c, Mapping) and "measured_benefit" in c
                    for c in (record, record.get("detail"), record.get("provenance"))
                )
                if "tokens_saved" in savings:
                    entry["tokens_saved_est"] += max(0, int(savings["tokens_saved"]))
                elif not has_mb:
                    tok_est = _extract_numeric(record, "tokens_saved_est")
                    if tok_est is not None and tok_est > 0:
                        entry["tokens_saved_est"] += max(0, int(tok_est))
                if "saved_ms" in savings:
                    entry["ms_saved"] += max(0.0, float(savings["saved_ms"]))

    observation_waves_seen = len(all_waves)
    eligible_for_pruning = observation_waves_seen >= min_waves

    organ_scores: dict[str, dict[str, Any]] = {}
    compost_recommendations: list[dict[str, Any]] = []
    integration_gaps: list[dict[str, Any]] = []
    active_low_effect_organs: list[str] = []
    keep_organs: list[str] = []
    protected_prevention_guards: list[str] = []

    for cap_id in sorted(raw_stats):
        stats = raw_stats[cap_id]
        invoked = int(stats["invoked"])
        effective_count = int(stats["effective"]) if invoked else 0
        effective_rate = round(effective_count / invoked, 4) if invoked > 0 else 0.0
        wave_ids = sorted(stats["waves"])
        obs_waves = len(wave_ids)
        tokens_val = int(stats["tokens_saved_est"]) if invoked else 0
        ms_val = float(stats["ms_saved"]) if invoked else 0.0
        is_guard = bool(stats["is_prevention_guard"]) or is_prevention_guard(cap_id)
        util = classify_organ_utilization(invoked=invoked, effective=effective_count)
        comp_ev = stats["comparative_evidence"]

        if is_guard:
            protected_prevention_guards.append(cap_id)
            organ_class = "prevention_guard"
            status = "protected_prevention_guard"
            canary_ok = bool(stats["canary_verified"])
            note = (
                f"Prevention guard {cap_id!r} is exempt from 0-effective Borax compost; "
                f"evaluated on eligible_exposure_count={invoked} and synthetic canary catch "
                f"(canary_verified={canary_ok})."
            )
            organ_scores[cap_id] = {
                "organ_class": organ_class,
                "utilization_state": util["status"],
                "invoked": invoked,
                "eligible_exposure_count": invoked,
                "effective": effective_count,
                "effective_rate": effective_rate,
                "canary_verified": canary_ok,
                "compost_candidate": False,
                "recommended_action": "keep_protected_guard",
                "tokens_saved_est": tokens_val,
                "ms_saved": ms_val,
                "observation_waves": obs_waves,
                "wave_ids": wave_ids,
                "status": status,
                "note": note,
            }
            continue

        organ_class = "productivity_organ"
        recommended_action = util["recommended_action"]
        diagnostic_checks = list(util["diagnostic_checks"])

        if invoked == 0:
            status = "integration_gap"
            recommended_action = "diagnose_and_integrate"
            diagnostic_checks = ["check_trigger", "check_discovery", "check_consumer"]
            note = (
                f"Organ {cap_id!r} has 0 invocations across {obs_waves} wave(s); "
                "zero invocation provides zero evidence of negative utility — "
                "diagnose trigger, discovery, and consumer integration."
            )
            integration_gaps.append(
                {
                    "capability_id": cap_id,
                    "organ_class": organ_class,
                    "classification": STATUS_UNREALIZED_POTENTIAL,
                    "gap_type": STATUS_INTEGRATION_GAP,
                    "status": status,
                    "action": "diagnose_and_integrate",
                    "recommended_action": "diagnose_and_integrate",
                    "diagnostic_checks": diagnostic_checks,
                    "compost_candidate": False,
                    "invoked": invoked,
                    "effective": effective_count,
                    "observation_waves": obs_waves,
                    "wave_ids": wave_ids,
                    "reason": note,
                }
            )
        else:
            eligible_retire, retire_reason = is_eligible_for_comparative_retirement(
                invoked=invoked,
                effective=effective_count,
                observation_waves=obs_waves,
                min_fair_eval_invocations=inv_floor,
                min_waves=min_waves,
                comparative_evidence=comp_ev,
            )
            if (
                eligible_for_pruning
                and eligible_retire
                and (effective_count == 0 or comp_ev.get("harmful") or comp_ev.get("redundant"))
            ):
                status = "review_for_compost"
                recommended_action = "comparative_retirement_review"
                diagnostic_checks = []
                note = (
                    f"Organ {cap_id!r} met fair-integration floor (invoked={invoked}>={inv_floor} "
                    f"across {obs_waves} wave(s)) with comparative retirement evidence ({retire_reason})."
                )
                compost_recommendations.append(
                    {
                        "capability_id": cap_id,
                        "organ_class": organ_class,
                        "action": "review_for_compost",
                        "recommended_action": recommended_action,
                        "read_only": True,
                        "fair_eval_invocations_met": True,
                        "comparative_evidence": comp_ev,
                        "invoked": invoked,
                        "effective": effective_count,
                        "observation_waves": obs_waves,
                        "wave_ids": wave_ids,
                        "reason": note,
                    }
                )
            elif effective_count > 0:
                keep_organs.append(cap_id)
                status = "keep"
                recommended_action = "keep_compounding"
                diagnostic_checks = []
                note = f"Organ {cap_id!r} recorded {effective_count} effective receipt(s)."
            elif not eligible_for_pruning or obs_waves < min_waves:
                status = "insufficient_observation_waves"
                recommended_action = "observe_and_evaluate"
                note = (
                    f"Only {obs_waves}/{min_waves} observation wave(s) seen "
                    f"(global={observation_waves_seen}/{min_waves}); comparative evaluation deferred."
                )
            else:
                status = "active_low_effect"
                recommended_action = "investigate_and_comparatively_evaluate"
                diagnostic_checks = [
                    "check_applicability",
                    "check_measurement",
                    "run_comparative_eval",
                ]
                active_low_effect_organs.append(cap_id)
                note = (
                    f"Organ {cap_id!r} was invoked {invoked} time(s) across {obs_waves} wave(s) "
                    f"with 0 effective receipts ({retire_reason}); investigate and run comparative "
                    "evaluation before considering retirement."
                )

        organ_scores[cap_id] = {
            "organ_class": organ_class,
            "classification": (
                STATUS_UNREALIZED_POTENTIAL
                if status == "integration_gap"
                else (
                    STATUS_ACTIVE_EFFECTIVE
                    if effective_count > 0
                    else STATUS_ACTIVE_LOW_EFFECT
                )
            ),
            "utilization_state": util["status"],
            "invoked": invoked,
            "effective": effective_count,
            "effective_rate": effective_rate,
            "compost_candidate": status == "review_for_compost",
            "recommended_action": recommended_action,
            "diagnostic_checks": diagnostic_checks,
            "comparative_evidence": comp_ev,
            "tokens_saved_est": tokens_val,
            "ms_saved": ms_val,
            "observation_waves": obs_waves,
            "wave_ids": wave_ids,
            "status": status,
            "note": note,
        }

    tokens_saved_est = legacy_tokens + sum(s["tokens_saved_est"] for s in organ_scores.values())
    ms_saved = legacy_ms + sum(s["ms_saved"] for s in organ_scores.values())
    decisions = {
        cap_id: score["recommended_action"]
        for cap_id, score in organ_scores.items()
        if cap_id != _ORGAN_ID
    }
    effective = bool(decisions)

    if emit_ledger:
        record_consumer_decision(
            ledger_path.parent,
            producer=_ORGAN_ID,
            consumer="fractalpus.autophagy.runtime.score_organ_roi_from_ledger",
            phase="runtime",
            event="organ_roi_actions_selected",
            before={},
            after=decisions,
            execution_id=execution_id,
        )

    return {
        "organ": _ORGAN_ID,
        "observation_waves_seen": observation_waves_seen,
        "min_fair_eval_invocations": inv_floor,
        "eligible_for_pruning": eligible_for_pruning,
        "untagged_records_skipped": untagged_records_skipped,
        "organ_scores": organ_scores,
        "compost_recommendations": compost_recommendations,
        "integration_gaps": integration_gaps,
        "unrealized_potential_organs": [g["capability_id"] for g in integration_gaps],
        "active_low_effect_organs": active_low_effect_organs,
        "keep_organs": keep_organs,
        "protected_prevention_guards": protected_prevention_guards,
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
        "effective": effective,
    }
