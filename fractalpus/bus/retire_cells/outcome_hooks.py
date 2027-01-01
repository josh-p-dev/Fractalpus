"""BAI racer, specialist memory, critical resynthesis, and SS31 reopen hooks."""
from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.bus.retire_cells.attribution import _has_utilization_veto
from fractalpus.bus.retire_cells.common import _log_degraded_hook, _utc_now_iso

def _record_active_bai_and_specialist_memory_on_retire(
    *,
    target_ops: pathlib.Path,
    cid: str,
    role_val: str,
    gear_val: str,
    task_family: str,
    overlay_ids: list[str],
    squad_id: str,
    hat_ids: list[str],
    specialist_id: str,
    evidence: Mapping[str, Any],
    five_state: str,
    persona_pair_id: str = "",
    position_slot: str = "",
    is_placebo: bool = False,
    utilized_behavior_verified: bool = True,
    attribution_rejected: bool = False,
    observation_id: str = "",
) -> dict[str, Any]:
    """Forward specialist/persona/placebo identity to ONE live ACTIVE NormalMixtureBAIRacer + specialist_memory.

    Strictly zero SHADOW_EVAL mode: updates the single persisted ACTIVE racer directly
    under a cross-process file lock so concurrent retirements cannot lose observations.
    """
    out: dict[str, Any] = {
        "bai_racer_mode": "ACTIVE",
        "bai_racer_updated": False,
        "specialist_memory_recorded": False,
        "overlay_ids": list(overlay_ids),
        "squad_id": squad_id,
        "hat_ids": list(hat_ids),
        "specialist_id": specialist_id,
        "task_family": task_family,
    }
    if not target_ops.exists():
        return out
    if not utilized_behavior_verified or _has_utilization_veto(evidence):
        out["bai_racer_skipped_reason"] = "utilized_behavior_vetoed"
        return out
    if attribution_rejected and not is_placebo:
        out["bai_racer_skipped_reason"] = "attribution_rejected"
        return out

    eff_reward = float(evidence.get("reward_scalar") or (1.0 if five_state == "VERIFIED_PASS" else 0.0))
    fallback_arm = f"{specialist_id}|{','.join(overlay_ids) or 'base'}|{gear_val or 'active'}"

    # 1. Closed-loop RoleOutcomeV1 + bandit posterior + capability ledger attribution
    out["role_outcome_recorded"] = False
    out["role_outcome_effective"] = False
    _decisive_verified = five_state in {"VERIFIED_PASS", "VERIFIED_FAIL", "ROLLED_BACK"} and (
        evidence.get("outcome_verified") is True or five_state == "ROLLED_BACK"
    )
    if _decisive_verified:
        try:
            from fractalpus.roles.outcomes import RoleOutcomeV1, record_role_outcome

            _role_id = str(role_val or specialist_id or "builder").strip()
            _overlay_id = ",".join(overlay_ids) if overlay_ids else ""
            _scar_count = int(evidence.get("scar_count") or 0)
            _tokens_used = int(evidence.get("tokens_used") or 0)
            _tokens_saved = int(evidence.get("tokens_saved") or 0)
            _first_pass_ci = bool(evidence.get("first_pass_ci", five_state == "VERIFIED_PASS"))
            _verified_pass = five_state == "VERIFIED_PASS"
            _effective = bool(evidence.get("effective", _verified_pass and _scar_count == 0))
            _rec = RoleOutcomeV1(
                role_id=_role_id,
                version=str(evidence.get("role_version") or "1"),
                overlay_id=_overlay_id,
                shift_id=str(evidence.get("shift_id") or observation_id or ""),
                cid=str(cid or ""),
                verified_pass=_verified_pass,
                first_pass_ci=_first_pass_ci,
                scar_count=_scar_count,
                tokens_used=_tokens_used,
                tokens_saved=_tokens_saved,
                effective=_effective,
                metadata={
                    "five_state": five_state,
                    "task_family": task_family,
                    "gear": gear_val,
                    "squad_id": squad_id,
                    "specialist_id": specialist_id,
                    "reward_scalar": eff_reward,
                    "fallback_arm": fallback_arm,
                    "position_slot": position_slot,
                    "is_placebo": bool(is_placebo),
                    "persona_pair_id": persona_pair_id,
                },
            )
            _ro_res = record_role_outcome(target_ops.parent, _rec)
            out["role_outcome_recorded"] = bool(_ro_res.get("recorded"))
            out["role_outcome_effective"] = bool(_ro_res.get("effective"))
            out["role_outcome_bandit_entry"] = _ro_res.get("bandit_entry")
            out["bai_racer_updated"] = bool(_ro_res.get("recorded"))
            out["specialist_memory_recorded"] = bool(_ro_res.get("recorded"))
        except (OSError, ValueError, TypeError, ImportError) as exc:
            _log_degraded_hook("roles.outcomes.record_role_outcome", exc, ops_dir=target_ops)

    # 2. Live personality_chemistry trait evolution -> <ops_dir>/specialization/personas.jsonl (state='ACTIVE')
    # Gate strictly on decisive verified outcomes (VERIFIED_PASS / VERIFIED_FAIL / ROLLED_BACK);
    # defer UNVERIFIED_RETIREMENT_ONLY and CONTESTED_OR_INCONCLUSIVE without mutating persona history.
    out["persona_evolved"] = False
    if not _decisive_verified:
        out["persona_evolution_deferred_reason"] = f"non_decisive_outcome:{five_state}"
        return out
    try:
        from fractalpus.squads.personality_chemistry import (
            evolve_persona_from_signal,
            get_squad_chemistry,
            load_personas_from_jsonl,
        )
        from fractalpus.storage_io import file_lock

        personas_path = target_ops / "specialization" / "personas.jsonl"
        eff_squad = str(squad_id or "").strip() or (
            f"{role_val}-squad" if role_val else "polyglot-swe-squad"
        )
        chem = get_squad_chemistry(eff_squad)
        base_persona = next(
            (m for m in chem.members if m.callsign == chem.synthesizer_callsign),
            chem.members[0],
        )
        personas_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(personas_path):
            if personas_path.is_file():
                try:
                    existing = load_personas_from_jsonl(store_path=personas_path)
                except Exception as load_exc:
                    _log_degraded_hook(
                        "personality_chemistry.retire_evolve",
                        load_exc,
                        ops_dir=target_ops,
                    )
                    out["persona_evolution_aborted_reason"] = (
                        f"malformed_history:{type(load_exc).__name__}"
                    )
                    return out
                for prev in reversed(existing):
                    if prev.persona_id == base_persona.persona_id:
                        base_persona = prev
                        break
            outcome_passed = five_state == "VERIFIED_PASS"
            feedback_summary = (
                f"retire {five_state} for {task_family or 'general'} "
                f"(role={role_val or 'builder'}, gear={gear_val or 'active'})"
            )
            evolved = evolve_persona_from_signal(
                base_persona,
                signal_kind=f"retire_{five_state.lower()}",
                feedback_summary=feedback_summary,
                outcome_passed=outcome_passed,
                store_path=personas_path,
            )
        out["persona_evolved"] = True
        out["persona_id"] = evolved.persona_id
        out["persona_generation"] = evolved.generation
        out["persona_state"] = evolved.state
        out["personas_path"] = str(personas_path)
    except Exception as exc:
        _log_degraded_hook("personality_chemistry.retire_evolve", exc, ops_dir=target_ops)
    return out


def _emit_critical_resynthesis_envelope_if_needed(
    *,
    target_ops: pathlib.Path,
    cid: str,
    level_val: str,
    card: Mapping[str, Any],
    ctx: Mapping[str, Any],
    done_data: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit parent-owned CRITICAL_RESYNTHESIS_REQUIRED envelope at L2/L3 without spawning L4+."""
    norm_level = str(level_val or "").strip().upper()
    if norm_level not in {"L2", "L3"}:
        return None
    sources: list[Mapping[str, Any]] = []
    if isinstance(done_data, Mapping):
        sources.append(done_data)
    sources.append(card)
    sources.append(ctx)

    finding: dict[str, Any] | None = None
    for src in sources:
        for key in ("critical_discovery", "p0_security_discovery", "impossibility_discovery"):
            raw = src.get(key)
            if isinstance(raw, Mapping) and raw.get("resolved") is not True:
                sev = str(raw.get("severity") or "P0").strip().upper()
                if sev in {"P0", "P1"}:
                    finding = {
                        "severity": sev,
                        "discovery_kind": str(raw.get("kind") or key),
                        "summary": str(raw.get("summary") or raw.get("detail") or key),
                        "evidence_ref": str(raw.get("evidence_ref") or ""),
                    }
                    break
        if finding is not None:
            break
        if str(src.get("severity") or "").strip().upper() in {"P0", "P1"} and src.get("unresolved") is True:
            finding = {
                "severity": str(src.get("severity")).strip().upper(),
                "discovery_kind": str(src.get("discovery_kind") or "security_or_impossibility"),
                "summary": str(src.get("summary") or src.get("blocker") or "unresolved critical finding"),
                "evidence_ref": str(src.get("evidence_ref") or ""),
            }
            break

    if finding is None:
        return None

    parent_cid = str(
        card.get("parent_conversation_id")
        or ctx.get("parent_conversation_id")
        or ""
    ).strip()
    envelope: dict[str, Any] = {
        "schema_version": "CriticalResynthesisEnvelopeV1",
        "envelope_type": "CRITICAL_RESYNTHESIS_REQUIRED",
        "timestamp_utc": _utc_now_iso(),
        "conversation_id": cid,
        "parent_conversation_id": parent_cid,
        "level": norm_level,
        "spawn_l4_forbidden": True,
        "action_required": "parent_sibling_resynthesis",
        **finding,
    }
    if target_ops.exists():
        env_path = target_ops / "critical_resynthesis_envelopes.jsonl"
        try:
            env_path.parent.mkdir(parents=True, exist_ok=True)
            with env_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(envelope, sort_keys=True, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return envelope


def _emit_retire_ss31_reopen_witness_hooks(
    *,
    target_ops: pathlib.Path,
    repo_root: pathlib.Path,
    cid: str,
    five_state: str,
    task_family: str,
    card: Mapping[str, Any],
    ctx: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Emit SS-31 intervention credit (#3309), reopen_radar (#3249), and blind_witness (#3254)."""
    summary: dict[str, Any] = {
        "ss31_recorded_count": 0,
        "reopen_radar_registered": 0,
        "blind_witness_requested": False,
    }
    if not target_ops.exists():
        return summary

    # 1. SS-31 intervention credit (#3309)
    warnings = card.get("warnings") or ctx.get("warnings") or ()
    if isinstance(warnings, Sequence) and not isinstance(warnings, (str, bytes)) and warnings:
        try:
            from fractalpus.routing.intervention_credit import (
                on_lane_retire_record_intervention_credit,
            )

            outcome_label = "pass" if five_state == "VERIFIED_PASS" else (
                "rollback" if five_state == "ROLLED_BACK" else "fail"
            )
            ic_res = on_lane_retire_record_intervention_credit(
                lane_cid=cid,
                outcome=outcome_label,
                warnings=[w for w in warnings if isinstance(w, Mapping)],
                context={"task_family": task_family, "outcome_state": five_state},
                ops_dir=target_ops,
            )
            summary["ss31_recorded_count"] = int(ic_res.get("recorded_count") or 0)
        except Exception as exc:
            _log_degraded_hook("ss31_intervention_credit", exc, ops_dir=target_ops)

    # 2. reopen_radar candidates (#3249)
    reopen_cands = card.get("reopen_candidates") or ctx.get("reopen_candidates") or ()
    if isinstance(reopen_cands, Sequence) and not isinstance(reopen_cands, (str, bytes)) and reopen_cands:
        try:
            from fractalpus.reopen_radar.registry import ReopenRadarRegistry

            reg = ReopenRadarRegistry(repo_root=repo_root)
            for idx, raw_c in enumerate(reopen_cands):
                if not isinstance(raw_c, Mapping):
                    continue
                claim = str(raw_c.get("claim") or raw_c.get("title") or raw_c.get("summary") or "").strip()
                if not claim:
                    continue
                hyp_id = str(raw_c.get("hypothesis_id") or f"retire-{cid[:8]}-{idx}").strip()
                reg.register(
                    hypothesis_id=hyp_id,
                    title=claim[:120],
                    description=str(raw_c.get("description") or claim),
                    tags=tuple(str(t) for t in (raw_c.get("domain_tags") or raw_c.get("tags") or (task_family,)) if str(t).strip()),
                    affected_globs=tuple(str(g) for g in (raw_c.get("affected_globs") or ()) if str(g).strip()),
                    reason_deferred=str(raw_c.get("reason_deferred") or f"retire:{five_state}"),
                    proposed_wave_action=str(raw_c.get("proposed_wave_action") or "re-evaluate"),
                    metadata={"source_ref": f"retire:{cid}", "task_family": task_family},
                )
                summary["reopen_radar_registered"] += 1
        except Exception as exc:
            _log_degraded_hook("reopen_radar", exc, ops_dir=target_ops)

    # 3. blind_witness eval requests (#3254)
    want_witness = bool(
        card.get("blind_witness_requested")
        or ctx.get("blind_witness_requested")
        or five_state == "CONTESTED_OR_INCONCLUSIVE"
    )
    if want_witness:
        req_payload = {
            "schema_version": "BlindWitnessRequestV1",
            "timestamp_utc": _utc_now_iso(),
            "conversation_id": cid,
            "task_family": task_family,
            "outcome_state": five_state,
            "pr_number": evidence.get("pr_number"),
            "candidate_sha": str(evidence.get("candidate_sha") or ""),
            "verifier_verdict": str(evidence.get("verifier_verdict") or ""),
        }
        try:
            bw_path = target_ops / "blind_witness_requests.jsonl"
            bw_path.parent.mkdir(parents=True, exist_ok=True)
            with bw_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(req_payload, sort_keys=True, ensure_ascii=False) + "\n")
            summary["blind_witness_requested"] = True
        except OSError as exc:
            _log_degraded_hook("blind_witness", exc, ops_dir=target_ops)

    # 4. Auto-populate reopen-radar, .ops/graveyard.jsonl & .ops/epistemic_memory (#4546)
    try:
        from fractalpus.reopen_radar.auto_ingest import auto_ingest_closeout_memory

        done_data = evidence.get("done_sentinel_data") if isinstance(evidence.get("done_sentinel_data"), Mapping) else None
        ingest_res = auto_ingest_closeout_memory(
            repo_root=repo_root,
            ops_dir=target_ops,
            cid=cid,
            card=card,
            ctx=ctx,
            evidence=evidence,
            done_data=done_data,
            five_state=five_state,
            task_family=task_family,
        )
        summary["auto_memory_ingest"] = ingest_res
        summary["reopen_radar_registered"] += int(ingest_res.get("reopen_radar_registered") or 0)
    except Exception as exc:
        _log_degraded_hook("auto_memory_ingest", exc, ops_dir=target_ops)

    return summary
