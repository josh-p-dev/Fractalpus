"""Unified Wave 6 sleep consolidation orchestrator."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
import os
import tempfile
import time

from fractalpus.autophagy.entropy_reaper_bot import run_entropy_reaper_bot
from fractalpus.benchmarks.blood_control_crates_parity import (
    CRATE_TARGETS as BLOOD_CRATE_TARGETS,
    audit_crate_hazards,
)
from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.consolidation.cross_project_transfer import (
    AirlockPrivacyError,
    PrivacyBudgetLedger,
    export_knowledge_capsule,
)
from fractalpus.consolidation.expensive_success import scan_expensive_successes
from fractalpus.consolidation.overlay_evolver import OverlayEvolutionReport
from fractalpus.consolidation.overlay_evolver import OverlayProposal
from fractalpus.consolidation.overlay_evolver import evolve_specialization_overlays
from fractalpus.consolidation.reflex_harvester import GraveyardHarvestReport
from fractalpus.consolidation.reflex_harvester import TraceCompilerReport
from fractalpus.consolidation.reflex_harvester import compile_traces_to_smartscripts
from fractalpus.consolidation.reflex_harvester import harvest_graveyard_antibodies
from fractalpus.consolidation.semantic_correction import run_semantic_correction_pass
from fractalpus.consolidation.shift_compactor import run_shift_compaction
from fractalpus.eval.consequential_perturbation import FLATTENING_REALM_NOULS
from fractalpus.eval.consequential_perturbation import build_flattening_realm_pack
from fractalpus.eval.consequential_perturbation import evaluate_flattening_realm
from fractalpus.eval.consequential_perturbation import score_intervention_outcome
from fractalpus.eval.consequential_perturbation import should_trigger_intelligence
from fractalpus.immune.immune_loop import run_immune_cycle
from fractalpus.oracle_cells.counterfactual_integrity_cell import (
    emit_counterfactual_integrity_effect,
    evaluate_blind_specimen_reference,
    gate_operational_credit_and_promotion,
    run_zero_inference_mutant_tournament,
)
from fractalpus.smartscripts.taste_sauce_compiler import _normalize_noul_entry
from fractalpus.smartscripts.taste_sauce_compiler import scan_and_compile_taste_sauce
from fractalpus.vitals.pareto_radar import compute_pareto_radar

from ._common import (
    _facade,
    SCHEMA_VERSION,
    VALID_ARENA_MODES,
    _resolve_default_shifts_dir,
    _sha256_canonical,
    _utc_now_iso,
)
from .evolution_steps import (
    _build_arena_evaluator,
    _compute_pareto_bandit_fallback,
    _has_nonempty_file,
    _resolve_friction_candidates_path,
    _run_autophagy_stagnation_step,
    _run_evolution_step,
    _run_invention_synthesizer_step,
)
from .wave_planner import generate_next_wave_plan

def _evaluate_sleep_flattening_realm(
    flattening_pack: Mapping[str, Any],
    *,
    ops_path: Path,
    all_gates_ok: bool,
    dry_run: bool,
    flattening_judge: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    effective_live_jev: bool = False,
    no_jev: bool = False,
    has_jev_key: bool = False,
) -> tuple[dict[str, Any], str, str | None, str | None]:
    """Evaluate the 7-Noul Flattening Realm without fabricating clear verdicts.

    Returns ``(evaluation_dict, evidence_class, fallback_reason, model)``.
    """
    noul_ids = tuple(nid for nid, _q in FLATTENING_REALM_NOULS)
    noul_id_set = frozenset(noul_ids)
    eval_fn = _facade("evaluate_flattening_realm", evaluate_flattening_realm)

    def _uncertain_verdicts() -> dict[str, str]:
        verdicts = {nid: "cannot-tell" for nid in noul_ids}
        verdicts["drops_working_property"] = "cannot-tell" if all_gates_ok else "yes"
        return verdicts

    if flattening_judge is not None:
        try:
            raw_verdict = flattening_judge(flattening_pack)
        except Exception as exc:  # noqa: BLE001
            return (
                eval_fn(_uncertain_verdicts()).to_dict(),
                "jev_unavailable",
                f"judge_error:{type(exc).__name__}",
                None,
            )
        if not isinstance(raw_verdict, Mapping):
            return (
                eval_fn(_uncertain_verdicts()).to_dict(),
                "jev_unavailable",
                "judge_invalid_response",
                None,
            )
        if isinstance(raw_verdict.get("noul_verdicts"), Mapping):
            verdicts: dict[str, Any] = {
                k: _normalize_noul_entry(v)
                for k, v in raw_verdict["noul_verdicts"].items()
                if k in noul_id_set
            }
            if not all_gates_ok:
                verdicts["drops_working_property"] = "yes"
        elif any(nid in raw_verdict for nid in noul_ids):
            verdicts = {
                k: _normalize_noul_entry(v)
                for k, v in raw_verdict.items()
                if k in noul_id_set
            }
            if not all_gates_ok:
                verdicts["drops_working_property"] = "yes"
        else:
            coarse = str(raw_verdict.get("verdict") or "").strip().lower()
            covers_goal = raw_verdict.get("covers_goal")
            missing_safety_gate = raw_verdict.get("missing_safety_gate")
            if (
                coarse in {"hold", "fail", "reject"}
                or covers_goal is False
                or missing_safety_gate is True
            ):
                verdicts = _uncertain_verdicts()
                verdicts["drops_working_property"] = "yes"
            elif coarse in {"proceed", "act", "pass", "affirm"} and covers_goal is not False:
                verdicts = {nid: "no" for nid in noul_ids}
                verdicts["drops_working_property"] = "no" if all_gates_ok else "yes"
            else:
                verdicts = _uncertain_verdicts()
        return eval_fn(verdicts).to_dict(), "injected_judge", None, None

    if no_jev or not effective_live_jev or not has_jev_key:
        if no_jev:
            evidence_class = "jev_disabled"
            fallback_reason = "no_jev_flag"
        elif not effective_live_jev:
            evidence_class = "jev_disabled"
            fallback_reason = "live_jev_disabled"
        else:
            evidence_class = "jev_unavailable"
            fallback_reason = "missing_jev_api_key"
        return (
            eval_fn(_uncertain_verdicts()).to_dict(),
            evidence_class,
            fallback_reason,
            None,
        )

    questions = [
        {"id": nid, "type": "noul", "instructions": q}
        for nid, q in FLATTENING_REALM_NOULS
    ]
    try:
        from fractalpus.jev_adapter import ask_pack

        decision = ask_pack(
            flattening_pack["shared_state"],
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.consolidation.sleep_orchestrator.flattening_realm",
            receipt_ledger_path=ops_path / "jev_receipts.jsonl",
            emit_receipt=not dry_run,
        )
    except Exception as exc:  # noqa: BLE001
        return (
            eval_fn(_uncertain_verdicts()).to_dict(),
            "jev_unavailable",
            f"jev_error:{type(exc).__name__}",
            HOSTED_JEV_MODEL_ID,
        )

    answer = getattr(decision, "answer", None)
    status = getattr(decision, "status", None)
    if status == "ok" and isinstance(answer, Mapping):
        verdicts = {}
        raw_answers = answer.get("answers")
        if isinstance(raw_answers, Mapping):
            for k, v in raw_answers.items():
                if k in noul_id_set:
                    verdicts[k] = _normalize_noul_entry(v)
        elif isinstance(raw_answers, Sequence) and not isinstance(raw_answers, (str, bytes)):
            for item in raw_answers:
                if isinstance(item, Mapping):
                    nid = item.get("id")
                    if nid in noul_id_set:
                        verdicts[nid] = _normalize_noul_entry(item)
        for nid in noul_ids:
            if nid not in verdicts and nid in answer:
                verdicts[nid] = _normalize_noul_entry(answer[nid])
        if not all_gates_ok:
            verdicts["drops_working_property"] = "yes"
        return eval_fn(verdicts).to_dict(), "hosted_jev_live", None, HOSTED_JEV_MODEL_ID

    fallback_reason = str(
        getattr(decision, "fallback_reason", None)
        or getattr(decision, "error_code", None)
        or f"jev_status_{status}"
    )
    return (
        eval_fn(_uncertain_verdicts()).to_dict(),
        "jev_unavailable",
        fallback_reason,
        HOSTED_JEV_MODEL_ID,
    )


def run_sleep_consolidation(
    ops_dir: Path | str,
    shifts_dir: Path | str | None = None,
    *,
    archive_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    arena_mode: str = "fast",
    fetch_gh_bugs: bool = False,
    watch_ttl_hours: float = 12.0,
    friction_sources: Sequence[Path | str] | None = None,
    bug_issues: Sequence[Mapping[str, Any]] | None = None,
    traces_path: Path | str | None = None,
    smartscripts_dir: Path | str | None = None,
    extra_proposals: Sequence[OverlayProposal] = (),
    pid_alive_fn: Callable[[int], bool] | None = None,
    min_trace_occurrences: int = 3,
    max_smartscript_candidates: int = 8,
    max_next_wave_lanes: int | None = None,
    enable_entropy_reaper: bool = True,
    enable_immune_loop: bool = True,
    enable_evolution: bool = True,
    enable_pareto_radar: bool = True,
    evolution_generations: int = 1,
    shadow_mode: bool = False,
    live_evolution: bool = False,
    enable_autophagy_stagnation: bool = True,
    max_non_dominating_releases: int = 2,
    enable_invention_synthesizer: bool = True,
    evolution_config_overrides: Mapping[str, Any] | None = None,
    flattening_judge: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    candidate_audit_receipt: str | bytes | Mapping[str, Any] | None = None,
    live_jev: bool | None = None,
    no_jev: bool = False,
) -> dict[str, Any]:
    """Run all consolidation loops and emit a SHA-256-sealed unified receipt."""
    if arena_mode not in _facade("VALID_ARENA_MODES", VALID_ARENA_MODES):
        raise ValueError(
            f"Unsupported arena_mode {arena_mode!r}; expected one of {_facade('VALID_ARENA_MODES', VALID_ARENA_MODES)}"
        )

    t0 = _facade("time", time).perf_counter()
    ops_path = Path(ops_dir)
    has_jev_key = bool(os.environ.get("JEV_API_KEY", "").strip())
    effective_live_jev = (
        (not no_jev) if live_jev is None else (bool(live_jev) and not no_jev)
    )
    use_live_jev = bool(effective_live_jev and has_jev_key)
    resolved_shifts = (
        Path(shifts_dir) if shifts_dir is not None else _facade("_resolve_default_shifts_dir", _resolve_default_shifts_dir)(ops_path)
    )
    resolved_repo = Path(repo_root) if repo_root is not None else None
    effective_repo = resolved_repo if resolved_repo is not None else ops_path.parent

    # 1. Graveyard antibody harvesting (NC-RSI-1 fail-closed)
    graveyard_report: GraveyardHarvestReport = _facade("harvest_graveyard_antibodies", harvest_graveyard_antibodies)(
        ops_path,
        repo_root=resolved_repo,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        dry_run=dry_run,
        fetch_gh_bugs=fetch_gh_bugs,
    )
    graveyard_dict = graveyard_report.to_dict()

    # 2. Cognitive-trace to SmartScripts compilation (2x shadow parity)
    smartscripts_report: TraceCompilerReport = _facade("compile_traces_to_smartscripts", compile_traces_to_smartscripts)(
        ops_path,
        repo_root=resolved_repo,
        traces_path=traces_path,
        smartscripts_dir=smartscripts_dir,
        dry_run=dry_run,
        min_occurrences=min_trace_occurrences,
        max_candidates=max_smartscript_candidates,
    )
    smartscripts_dict = smartscripts_report.to_dict()

    # 3. Bounded GEPA specialization overlays (3-gate promotion)
    arena_evaluator = _facade("_build_arena_evaluator", _build_arena_evaluator)(arena_mode, ops_path=ops_path)
    overlay_report: OverlayEvolutionReport = _facade("evolve_specialization_overlays", evolve_specialization_overlays)(
        ops_path,
        repo_root=resolved_repo,
        dry_run=dry_run,
        arena_evaluator=arena_evaluator,
        extra_proposals=extra_proposals,
    )
    overlays_dict = overlay_report.to_dict()

    # 4. Shift/watch compaction & read-only cost telemetry
    compaction_dict = _facade("run_shift_compaction", run_shift_compaction)(
        ops_path,
        resolved_shifts,
        archive_dir=archive_dir,
        dry_run=dry_run,
        ttl_hours=watch_ttl_hours,
        pid_alive_fn=pid_alive_fn,
    )

    # 5. Next-wave seeder (strictly disjoint plan)
    next_wave_plan = _facade("generate_next_wave_plan", generate_next_wave_plan)(
        ops_path,
        graveyard_report=graveyard_dict,
        overlay_report=overlays_dict,
        shift_report=compaction_dict,
        repo_root=resolved_repo,
        dry_run=dry_run,
        max_lanes=max_next_wave_lanes,
    )

    # 6. Sleep Autophagy Entropy-Reaper PR Bot
    entropy_reaper_dict: dict[str, Any]
    if enable_entropy_reaper:
        try:
            reaper_plan = _facade("run_entropy_reaper_bot", run_entropy_reaper_bot)(
                effective_repo,
                dry_run=dry_run,
                open_pr=False,
                ops_dir=ops_path,
                enable_jev=use_live_jev,
            )
            entropy_reaper_dict = reaper_plan.to_dict()
        except Exception as exc:  # noqa: BLE001
            entropy_reaper_dict = {
                "enabled": True,
                "status": "warning",
                "warning": f"entropy_reaper_failed:{type(exc).__name__}:{exc}",
                "findings": [],
                "safe_auto_pr_count": 0,
                "total_estimated_lines_removed": 0,
            }
    else:
        entropy_reaper_dict = {
            "enabled": False,
            "status": "disabled",
            "findings": [],
            "safe_auto_pr_count": 0,
            "total_estimated_lines_removed": 0,
        }

    # 7. Friction-to-PR Immune Engine
    immune_loop_dict: dict[str, Any]
    if enable_immune_loop:
        friction_candidates_path = _facade("_resolve_friction_candidates_path", _resolve_friction_candidates_path)(ops_path)
        if not _facade("_has_nonempty_file", _has_nonempty_file)(friction_candidates_path):
            immune_loop_dict = {
                "enabled": True,
                "status": "skipped_no_friction_candidates",
                "friction_candidates_path": str(friction_candidates_path),
                "packet_count": 0,
                "packets": [],
            }
        else:
            try:
                if dry_run:
                    with tempfile.TemporaryDirectory(prefix="fp_immune_") as tmp_dir:
                        immune_loop_dict = _facade("run_immune_cycle", run_immune_cycle)(
                            effective_repo,
                            ops_dir=ops_path,
                            live_jev=use_live_jev,
                            output_path=Path(tmp_dir) / "immune_report.json",
                        )
                else:
                    immune_loop_dict = _facade("run_immune_cycle", run_immune_cycle)(
                        effective_repo,
                        ops_dir=ops_path,
                        live_jev=use_live_jev,
                    )
            except Exception as exc:  # noqa: BLE001
                immune_loop_dict = {
                    "enabled": True,
                    "status": "warning",
                    "warning": f"immune_loop_failed:{type(exc).__name__}:{exc}",
                    "packet_count": 0,
                    "packets": [],
                }
    else:
        immune_loop_dict = {
            "enabled": False,
            "status": "disabled",
            "packet_count": 0,
            "packets": [],
        }

    # 7b. Autophagy Stagnation Composting & Invention Synthesizer Candidate Mining
    autophagy_stagnation_dict = _facade("_run_autophagy_stagnation_step", _run_autophagy_stagnation_step)(
        ops_path,
        enabled=enable_autophagy_stagnation,
        max_non_dominating_releases=max_non_dominating_releases,
    )
    invention_synthesizer_dict = _facade("_run_invention_synthesizer_step", _run_invention_synthesizer_step)(
        ops_path,
        traces_path=traces_path,
        enabled=enable_invention_synthesizer,
        dry_run=dry_run,
        repo_id=effective_repo.name or "fractalpus",
    )

    # 8. Bounded GEPA+DGM Evolution Cycle
    evolution_dict: dict[str, Any]
    if enable_evolution:
        effective_overrides = dict(evolution_config_overrides or {})
        synth_cand = invention_synthesizer_dict.get("candidate")
        if (
            live_evolution
            and invention_synthesizer_dict.get("verified")
            and isinstance(synth_cand, Mapping)
            and "candidate_after_texts" not in effective_overrides
        ):
            cand_text = synth_cand.get("candidate_text")
            cand_target = synth_cand.get("target_path")
            if isinstance(cand_text, str) and cand_text:
                effective_overrides["candidate_after_texts"] = (cand_text,)
            if isinstance(cand_target, str) and cand_target:
                effective_overrides.setdefault("candidate_target_paths", (cand_target,))
                effective_overrides.setdefault("target_path", cand_target)
            effective_overrides.setdefault(
                "artifact_kind", str(synth_cand.get("artifact_kind") or "smartscript_param")
            )
        evolution_dict = _facade("_run_evolution_step", _run_evolution_step)(
            effective_repo,
            ops_path,
            dry_run=dry_run,
            shadow_active=bool(shadow_mode or live_evolution),
            generations=evolution_generations,
            overrides=effective_overrides,
            live_jev=use_live_jev,
            no_jev=bool(no_jev or not effective_live_jev),
        )
    else:
        evolution_dict = {
            "enabled": False,
            "status": "disabled",
            "generations_completed": 0,
            "promoted_count": 0,
        }

    # 9. Pareto Vitals Radar + ParetoBandit
    pareto_radar_dict: dict[str, Any]
    pareto_bandit_dict: dict[str, Any]
    if enable_pareto_radar:
        try:
            radar_result = _facade("compute_pareto_radar", compute_pareto_radar)(
                repo_root=effective_repo,
                ops_dir=ops_path,
                shifts_dir=resolved_shifts,
            )
            pareto_radar_dict = dict(radar_result)
            raw_bandit = radar_result.get("pareto_bandit")
            if isinstance(raw_bandit, Mapping):
                pareto_bandit_dict = dict(raw_bandit)
            else:
                pareto_bandit_dict = _facade("_compute_pareto_bandit_fallback", _compute_pareto_bandit_fallback)(radar_result)
        except Exception as exc:  # noqa: BLE001
            pareto_radar_dict = {
                "enabled": True,
                "status": "warning",
                "warning": f"pareto_radar_failed:{type(exc).__name__}:{exc}",
            }
            pareto_bandit_dict = {
                "recommended_gear": None,
                "score": 0.0,
                "mixed_reward": 0.0,
                "lambda_t": 0.0,
                "frontier": [],
                "active_arms": [],
                "status": "warning",
                "warning": f"pareto_bandit_failed:{type(exc).__name__}:{exc}",
            }
    else:
        pareto_radar_dict = {"enabled": False, "status": "disabled"}
        pareto_bandit_dict = {
            "enabled": False,
            "status": "disabled",
            "recommended_gear": None,
            "frontier": [],
            "active_arms": [],
        }

    rails_sc = overlays_dict.get("immutable_rails_self_check") or {}
    rails_ok = bool(rails_sc.get("ok", False))
    approved_rails_ok = all(
        bool(ev.get("rails_ok", False))
        for ev in (overlays_dict.get("evaluations") or [])
        if isinstance(ev, Mapping) and ev.get("approved") is True
    )
    shift_comp = compaction_dict.get("shift_compaction") or {}
    compaction_integrity_ok = (
        True
        if dry_run or not shift_comp.get("archives_written")
        else bool(shift_comp.get("verified_integrity", False))
    )
    disjoint_ok = bool(next_wave_plan.get("disjoint_verified", False))
    all_gates_ok = bool(
        rails_ok and approved_rails_ok and compaction_integrity_ok and disjoint_ok
    )

    # 10. Unified Sleep Brain & THE_LEGIBLE_NET Learning Loop (#2684, #2685, #2701, #2704)
    expensive_success_dict = _facade("scan_expensive_successes", scan_expensive_successes)(
        ops_path,
        traces_path=traces_path,
    )
    taste_sauce_dict = _facade("scan_and_compile_taste_sauce", scan_and_compile_taste_sauce)(
        ops_path,
        traces_path=traces_path,
    )
    semantic_correction_dict = _facade("run_semantic_correction_pass", run_semantic_correction_pass)(
        ops_path,
        graveyard_report=graveyard_dict,
        dry_run=dry_run,
    )

    # Clock-Entropy Firewall: strip volatile wall-clock timestamps before hashing semantic state
    semantic_state_snapshot = {
        "graveyard_active": graveyard_dict.get("active_scars_count", 0),
        "smartscripts_written": sorted(smartscripts_dict.get("skills_written") or []),
        "overlays_promoted": overlays_dict.get("promoted_count", 0),
        "expensive_success_ids": sorted(
            str(f.get("task_id") or "") for f in (expensive_success_dict.get("findings") or [])
        ),
        "taste_dag_hashes": sorted(
            str(c.get("dag_sha256") or "") for c in (taste_sauce_dict.get("compiled") or [])
        ),
        "semantic_families": sorted(semantic_correction_dict.get("affected_families") or []),
        "semantic_superseded": semantic_correction_dict.get("superseded_count", 0),
    }
    prev_digest_path = ops_path / "consolidation" / "semantic_state_digest.txt"
    prev_digest: str | None = None
    if prev_digest_path.is_file():
        try:
            prev_digest = prev_digest_path.read_text(encoding="utf-8").strip() or None
        except OSError:
            prev_digest = None
    trigger_intel, semantic_state_digest, clock_firewall_reason = _facade("should_trigger_intelligence", should_trigger_intelligence)(
        prev_digest, semantic_state_snapshot
    )
    if not dry_run:
        try:
            prev_digest_path.parent.mkdir(parents=True, exist_ok=True)
            prev_digest_path.write_text(semantic_state_digest + "\n", encoding="utf-8")
        except OSError:
            pass

    # SS-31 Intervention-Aware Credit: credit prevented failures from guard/scar saves
    guard_saves = int(graveyard_dict.get("scars_promoted", 0)) + int(
        immune_loop_dict.get("packet_count", 0)
    )
    intervention_credit_dict = _facade("score_intervention_outcome", score_intervention_outcome)(
        predicted_risk=0.85 if guard_saves > 0 else 0.15,
        intervention_taken=guard_saves > 0,
        final_outcome="ok" if all_gates_ok else "failed",
    )

    # 7-Noul Flattening Realm pre-flight on candidate promotions
    flattening_pack = _facade("build_flattening_realm_pack", build_flattening_realm_pack)(
        asked="Consolidate sleep brain learning without calcifying judgment or inventing caps",
        plan=(
            f"mode={'dry_run' if dry_run else 'apply'}; "
            f"entropy_reaper={entropy_reaper_dict.get('status', 'unknown')}, "
            f"immune_loop={immune_loop_dict.get('status', 'unknown')}, "
            f"evolution={evolution_dict.get('status', 'unknown')}, "
            f"pareto_radar={pareto_radar_dict.get('status', 'unknown')}, "
            f"rails_ok={rails_ok}, disjoint_verified={disjoint_ok}, "
            f"graveyard_active={graveyard_dict.get('active_scars_count', 0)}, "
            f"smartscripts_written={len(smartscripts_dict.get('skills_written') or [])}, "
            f"smartscripts_candidate_cap={max_smartscript_candidates}, "
            f"overlays_promoted={overlays_dict.get('promoted_count', 0)}, "
            f"expensive_success={expensive_success_dict['expensive_success_count']}, "
            f"taste_checkpoints={taste_sauce_dict['total_taste_checkpoints']}, "
            f"semantic_updates={semantic_correction_dict['propagated_count']}"
        ),
    )
    (
        flattening_eval,
        flattening_evidence_class,
        flattening_fallback_reason,
        flattening_model,
    ) = _evaluate_sleep_flattening_realm(
        flattening_pack,
        ops_path=ops_path,
        all_gates_ok=all_gates_ok,
        dry_run=dry_run,
        flattening_judge=flattening_judge,
        effective_live_jev=effective_live_jev,
        no_jev=no_jev,
        has_jev_key=has_jev_key,
    )
    all_gates_ok = bool(all_gates_ok and flattening_eval["decision"] != "hold")

    # Counterfactual constitution & timed-out audit fail-closed integrity gate (scar-1b7282b02121)
    cf_scorecard = run_zero_inference_mutant_tournament(
        "sleep_consolidation_reference_evaluator",
        evaluate_blind_specimen_reference,
    )
    effective_audit_receipt: str | bytes | Mapping[str, Any] = (
        candidate_audit_receipt
        if candidate_audit_receipt is not None
        else {
            "verdict": "PASS" if all_gates_ok else "FAIL",
            "p0_count": 0 if all_gates_ok else 1,
            "p1_count": 0,
            "review_disposition": {"exit_code": 0 if all_gates_ok else 1, "timed_out": False},
        }
    )
    cf_gate = gate_operational_credit_and_promotion(cf_scorecard, effective_audit_receipt)
    prev_gates_ok = all_gates_ok
    all_gates_ok = bool(all_gates_ok and cf_gate.allowed)
    counterfactual_integrity_dict: dict[str, Any] = {
        "verdict": cf_gate.verdict,
        "allowed": cf_gate.allowed,
        "operational_credit_allowed": cf_gate.operational_credit_allowed,
        "promotion_allowed": cf_gate.promotion_allowed,
        "integrity_score": cf_gate.integrity_score,
        "mutants_total": cf_scorecard.mutants_total,
        "mutants_caught": cf_scorecard.mutants_caught,
        "reasons": list(cf_gate.reasons),
    }
    if not dry_run and ops_path.is_dir():
        emit_counterfactual_integrity_effect(
            action="sleep_consolidation_gate",
            before=prev_gates_ok,
            after=all_gates_ok,
            receipt_id=semantic_state_digest[:12],
            effective=True,
            ops_dir=ops_path,
            detail={"verdict": cf_gate.verdict, "integrity_score": cf_gate.integrity_score},
        )

    # Blood control-plane crate static hazard & parity readiness gate (SW06)
    native_root = effective_repo / "fractalpus-native"
    crate_hazard_violations: dict[str, list[str]] = {}
    crates_checked = 0
    if native_root.is_dir():
        for crate_id, (rel_dir, _exe_stem) in BLOOD_CRATE_TARGETS.items():
            crate_dir = native_root / rel_dir
            if crate_dir.is_dir():
                crates_checked += 1
                violations = audit_crate_hazards(crate_dir)
                if violations:
                    crate_hazard_violations[crate_id] = violations
    blood_hazards_clean = not crate_hazard_violations
    all_gates_ok = bool(all_gates_ok and blood_hazards_clean)
    blood_crate_parity_hazards_dict: dict[str, Any] = {
        "crates_checked": crates_checked,
        "crates_clean": crates_checked - len(crate_hazard_violations),
        "all_clean": blood_hazards_clean,
        "hazard_violations": crate_hazard_violations,
    }

    # Cross-project airlocked transferability preview (strictly in-memory, zero disk writes)
    transfer_records: list[dict[str, Any]] = [
        {"pattern_key": "sleep_gate_health", "kind": "gate", "score": 1.0 if all_gates_ok else 0.0}
    ]
    for ev in (overlays_dict.get("evaluations") or []):
        if isinstance(ev, Mapping):
            transfer_records.append(
                {
                    "pattern_key": "overlay_eval",
                    "kind": "overlay",
                    "score": 1.0 if ev.get("approved") else 0.0,
                }
            )
    for finding in (expensive_success_dict.get("findings") or []):
        if isinstance(finding, Mapping):
            transfer_records.append(
                {"pattern_key": "expensive_success", "kind": "cost", "score": 0.5}
            )
    for _ in range(min(int(graveyard_dict.get("scars_promoted", 0) or 0), 10)):
        transfer_records.append(
            {"pattern_key": "scar_promoted", "kind": "antibody", "score": 1.0}
        )
    cross_project_transfer_dict: dict[str, Any]
    try:
        transfer_ledger = PrivacyBudgetLedger(max_epsilon=5.0)
        transfer_capsule = export_knowledge_capsule(
            transfer_records,
            airlock_open=False,
            k_anonymity=1,
            budget_ledger=transfer_ledger,
            source_project_id=effective_repo.name or "fractalpus",
            created_at_utc=_facade("_utc_now_iso", _utc_now_iso)(),
        )
        cross_project_transfer_dict = {
            "status": "ready",
            "airlock_mode": transfer_capsule.airlock_mode,
            "capsule_sha256": transfer_capsule.capsule_sha256,
            "digest_valid": transfer_capsule.verify_digest(),
            "pattern_count": len(transfer_capsule.patterns),
            "suppressed_count": transfer_capsule.suppressed_count,
            "privacy_budget": transfer_ledger.to_dict(),
            "dry_run": bool(dry_run),
        }
    except AirlockPrivacyError as exc:
        cross_project_transfer_dict = {
            "status": "airlock_blocked",
            "error": str(exc),
            "dry_run": bool(dry_run),
        }

    # Unified octopus_brain profile/cycle signal (safe import/fallback)
    octopus_brain_signal: dict[str, Any]
    try:
        from fractalpus.octopus_brain import engine as _octo_engine  # type: ignore[import-not-found]

        octopus_brain_signal = {
            "available": True,
            "module": getattr(_octo_engine, "__name__", "fractalpus.octopus_brain.engine"),
            "status": "linked",
        }
    except Exception as exc:  # noqa: BLE001
        octopus_brain_signal = {
            "available": False,
            "status": f"fallback:{type(exc).__name__}",
        }

    legible_scoreboard_line = (
        f"LEGIBLE_NET | digest={semantic_state_digest[:12]} | "
        f"trigger={trigger_intel} ({clock_firewall_reason}) | "
        f"exp_success={expensive_success_dict['expensive_success_count']} | "
        f"taste_ckpts={taste_sauce_dict['total_taste_checkpoints']} | "
        f"sem_corr={semantic_correction_dict['propagated_count']}+{semantic_correction_dict['superseded_count']}sup | "
        f"ss31={intervention_credit_dict['credit_class']} | "
        f"flattening={flattening_eval['decision']} | gates_ok={all_gates_ok}"
    )

    wall_clock_ms = round((_facade("time", time).perf_counter() - t0) * 1000.0, 3)
    mode = "dry_run" if dry_run else "apply"
    evidence_class = "dry_run_read_only" if dry_run else "live_local_os_or_fs"

    receipt: dict[str, Any] = {
        "schema_version": _facade("SCHEMA_VERSION", SCHEMA_VERSION),
        "mode": mode,
        "evidence_class": evidence_class,
        "arena_mode": arena_mode,
        "evaluated_utc": _facade("_utc_now_iso", _utc_now_iso)(),
        "wall_clock_ms": wall_clock_ms,
        "graveyard": graveyard_dict,
        "smartscripts": smartscripts_dict,
        "overlays": overlays_dict,
        "compaction": compaction_dict,
        "next_wave_plan": next_wave_plan,
        "entropy_reaper": entropy_reaper_dict,
        "immune_loop": immune_loop_dict,
        "autophagy_stagnation": autophagy_stagnation_dict,
        "invention_synthesizer": invention_synthesizer_dict,
        "evolution": evolution_dict,
        "pareto_radar": pareto_radar_dict,
        "pareto_bandit": pareto_bandit_dict,
        "expensive_success": expensive_success_dict,
        "taste_sauce_compiler": taste_sauce_dict,
        "semantic_correction": semantic_correction_dict,
        "clock_entropy_firewall": {
            "should_trigger_intelligence": trigger_intel,
            "semantic_state_digest": semantic_state_digest,
            "reason": clock_firewall_reason,
        },
        "intervention_credit": intervention_credit_dict,
        "flattening_realm": {
            "pack": flattening_pack,
            "evaluation": flattening_eval,
            "evidence_class": flattening_evidence_class,
            "fallback_reason": flattening_fallback_reason,
            "model": flattening_model,
        },
        "counterfactual_integrity": counterfactual_integrity_dict,
        "blood_crate_parity_hazards": blood_crate_parity_hazards_dict,
        "cross_project_transfer": cross_project_transfer_dict,
        "octopus_brain_signal": octopus_brain_signal,
        "semantic_state_digest": semantic_state_digest,
        "legible_scoreboard_line": legible_scoreboard_line,
        "all_gates_ok": all_gates_ok,
    }
    receipt["receipt_sha256"] = _facade("_sha256_canonical", _sha256_canonical)(receipt)
    return receipt
