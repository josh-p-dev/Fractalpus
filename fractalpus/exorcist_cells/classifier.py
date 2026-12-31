"""Three-bucket classifier and intelligence evaluation orchestration for exorcist."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .evaluator_jev import JevSemanticEvaluator
from .harvester_docs import _is_compostable_rule_doc
from .models import (
    _DEMON_AXES,
    BUCKET_CHALLENGE_SUSPECT_DEMON,
    BUCKET_DISJOINT_RESCUE_PLAN,
    BUCKET_KEEP_REAL_INVARIANT,
    DEFAULT_JEV_MODEL,
    EVALUATION_MODE_COUNCIL_VERDICTS,
    EVALUATION_MODE_CUSTOM_EVALUATOR,
    EVALUATION_MODE_HARVEST_ONLY,
    EVALUATION_MODE_JEV_LIVE,
    SCHEMA_VERSION,
    EvidencePacket,
    ExorcismAssessment,
    SemanticJudgment,
    _facade_attr,
    emit_exorcist_decision_effect,
    exorcist_ops_dir_context,
)


def _slug_for_path(rel_path: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", rel_path).strip("-").lower()
    return slug[:32] or "repo"


def _is_safe_relative_path(raw_path: Any) -> bool:
    if not isinstance(raw_path, str):
        return False
    stripped = raw_path.strip()
    if not stripped or "\x00" in stripped:
        return False
    if stripped.startswith(("/", "\\")):
        return False
    if len(stripped) >= 2 and stripped[1] == ":" and stripped[0].isalpha():
        return False
    segments = re.split(r"[/\\]", stripped)
    return ".." not in segments


def _is_protected_confidence(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(conf):
        return True
    if conf < 0.0 or conf > 1.0:
        return True
    return conf >= 0.50


def classify_three_buckets(
    judgments: Sequence[SemanticJudgment],
    evidence: EvidencePacket,
    *,
    include_non_rule_docs: bool = False,
) -> dict[str, Any]:
    """Classify semantic judgments into fail-closed Buckets A, B, and C."""
    bucket_a: list[dict[str, Any]] = []
    bucket_b: list[dict[str, Any]] = []
    rescue_groups: dict[str, list[SemanticJudgment]] = {}
    demon_counts: dict[str, int] = {axis: 0 for axis in _DEMON_AXES}
    erosion_summaries: list[dict[str, Any]] = []

    for j in judgments:
        if not isinstance(j, SemanticJudgment):
            if isinstance(j, Mapping):
                try:
                    j = SemanticJudgment.from_mapping(j)
                except (TypeError, ValueError, KeyError):
                    bucket_a.append(
                        {
                            "bucket": BUCKET_KEEP_REAL_INVARIANT,
                            "protected": True,
                            "path": str(j.get("path", "")),
                            "start_line": j.get("start_line", 0),
                            "end_line": j.get("end_line", 0),
                            "excerpt": str(j.get("excerpt", "")),
                            "rationale": "fail-closed: malformed judgment mapping",
                            "judgment_id": str(j.get("judgment_id", "")),
                            "security_invariant_confidence": 1.0,
                        }
                    )
                    continue
            else:
                bucket_a.append(
                    {
                        "bucket": BUCKET_KEEP_REAL_INVARIANT,
                        "protected": True,
                        "path": "",
                        "start_line": 0,
                        "end_line": 0,
                        "excerpt": "",
                        "rationale": "fail-closed: non-mapping judgment item",
                        "judgment_id": "",
                        "security_invariant_confidence": 1.0,
                    }
                )
                continue

        if not _is_safe_relative_path(j.path):
            bucket_a.append(
                {
                    "bucket": BUCKET_KEEP_REAL_INVARIANT,
                    "protected": True,
                    "path": j.path,
                    "start_line": j.start_line,
                    "end_line": j.end_line,
                    "excerpt": j.excerpt,
                    "rationale": "fail-closed: blank or traversal path",
                    "judgment_id": j.judgment_id,
                    "security_invariant_confidence": j.security_invariant_confidence,
                }
            )
            continue

        if j.intent_erosion_summary:
            erosion_summaries.append(
                {
                    "judgment_id": j.judgment_id,
                    "path": j.path,
                    "start_line": j.start_line,
                    "summary": j.intent_erosion_summary,
                }
            )

        # Fail-closed Bucket A protection: security invariants NEVER enter Bucket B.
        if bool(j.is_real_security_invariant) or _is_protected_confidence(
            j.security_invariant_confidence
        ):
            bucket_a.append(
                {
                    "bucket": BUCKET_KEEP_REAL_INVARIANT,
                    "protected": True,
                    "path": j.path,
                    "start_line": j.start_line,
                    "end_line": j.end_line,
                    "excerpt": j.excerpt,
                    "rationale": j.rationale,
                    "judgment_id": j.judgment_id,
                    "security_invariant_confidence": j.security_invariant_confidence,
                }
            )
            continue

        demon_axes = [axis for axis in _DEMON_AXES if bool(getattr(j, axis))]
        if demon_axes:
            # Exclude non-rule project documentation/vision prose (e.g. README.md,
            # docs/VISION.md) from Bucket B rule-slop classification unless explicitly opted in.
            if (
                j.source_kind == "instruction_unit"
                and not include_non_rule_docs
                and not _is_compostable_rule_doc(j.path)
            ):
                continue
            for axis in demon_axes:
                demon_counts[axis] += 1
            default_q = (
                f"Should we archive and remove the {', '.join(demon_axes)} item at "
                f"{j.path}:{j.start_line}?"
            )
            bucket_b.append(
                {
                    "bucket": BUCKET_CHALLENGE_SUSPECT_DEMON,
                    "demon_axes": demon_axes,
                    "path": j.path,
                    "start_line": j.start_line,
                    "end_line": j.end_line,
                    "excerpt": j.excerpt,
                    "question": j.interview_question or default_q,
                    "rationale": j.rationale,
                    "judgment_id": j.judgment_id,
                    "compost_candidate": (
                        j.source_kind == "instruction_unit"
                        and (include_non_rule_docs or _is_compostable_rule_doc(j.path))
                    ),
                }
            )

        if j.rescue_objective or demon_axes or j.intent_erosion_summary:
            rescue_groups.setdefault(j.path, []).append(j)

    bucket_c: list[dict[str, Any]] = []
    for idx, (rel_path, group) in enumerate(sorted(rescue_groups.items()), start=1):
        evidence_refs = [f"{j.path}:{j.start_line}" for j in group]
        objectives = [
            j.rescue_objective.strip() for j in group if j.rescue_objective.strip()
        ]
        if objectives:
            objective_text = "; ".join(dict.fromkeys(objectives))
        else:
            objective_text = (
                f"Address {len(group)} reviewed finding(s) in {rel_path} "
                "without touching protected Bucket A invariants."
            )
        bucket_c.append(
            {
                "bucket": BUCKET_DISJOINT_RESCUE_PLAN,
                "lane_id": f"rescue-{idx:02d}-{_slug_for_path(rel_path)}",
                "title": f"Rescue {rel_path}",
                "owned_globs": [rel_path],
                "objective": objective_text,
                "evidence_refs": evidence_refs,
                "honesty_ladder_proof": (
                    "Run targeted verification tests/commands and attach exit-0 "
                    "receipts before merge."
                ),
                "parallelism": "unlimited",
            }
        )

    origin_signals: list[str] = []
    for c in evidence.git_archaeology.earliest_commits:
        subj = str(c.get("subject", "")).strip()
        if subj:
            origin_signals.append(subj)
    if evidence.git_archaeology.readme_origin_snapshot:
        first_line = next(
            (
                ln.strip()
                for ln in evidence.git_archaeology.readme_origin_snapshot.splitlines()
                if ln.strip()
            ),
            "",
        )
        if first_line:
            origin_signals.append(f"README origin: {first_line[:160]}")

    uncapped_prompts = [
        f"Restore original ambition at {item['path']}:{item['start_line']}: {item['summary']}"
        for item in erosion_summaries
    ]
    if not uncapped_prompts and bucket_c:
        uncapped_prompts = [
            f"Execute lane {lane['lane_id']} ({', '.join(lane['owned_globs'])}): {lane['objective']}"
            for lane in bucket_c
        ]

    result = {
        "bucket_a_protected_invariants": tuple(bucket_a),
        "bucket_b_challenge_questions": tuple(bucket_b),
        "bucket_c_rescue_plan": tuple(bucket_c),
        "demon_counts_by_axis": demon_counts,
        "intent_erosion_report": {
            "original_vision_signals": origin_signals,
            "erosion_summaries": erosion_summaries,
            "uncapped_vision_prompts": uncapped_prompts,
        },
    }
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.classifier",
        action="classify_three_buckets",
        consumer_id="exorcist.bucket_classification_consumer",
        activation_mechanism="fractalpus.exorcist_cells.classifier:classify_three_buckets",
        before=(
            f"judgments={len(judgments)},"
            f"include_non_rule_docs={bool(include_non_rule_docs)}"
        ),
        after=(
            f"bucket_a={len(bucket_a)},bucket_b={len(bucket_b)},"
            f"bucket_c={len(bucket_c)},erosion={len(erosion_summaries)}"
        ),
        receipt_id=(
            f"{evidence.repo_name}:classify:{len(judgments)}:"
            f"{len(bucket_a)}-{len(bucket_b)}-{len(bucket_c)}"
        ),
        effective=bool(judgments),
        ops_dir=Path(evidence.repo_root) / ".ops" if evidence.repo_root else None,
        detail={
            "repo_name": evidence.repo_name,
            "judgments_count": len(judgments),
            "bucket_a_count": len(bucket_a),
            "bucket_b_count": len(bucket_b),
            "bucket_c_lanes": len(bucket_c),
            "erosion_count": len(erosion_summaries),
            "include_non_rule_docs": bool(include_non_rule_docs),
        },
    )
    return result


def _compute_exorcism_score(
    *,
    evaluation_mode: str,
    bucket_b_count: int,
    bucket_c_lanes: int,
    erosion_count: int,
    jev_total_outage: bool,
    jev_partial_failure: bool = False,
) -> int | None:
    if (
        evaluation_mode == EVALUATION_MODE_HARVEST_ONLY
        or jev_total_outage
        or jev_partial_failure
    ):
        return None
    if bucket_b_count == 0 and bucket_c_lanes == 0 and erosion_count == 0:
        return 100
    penalty = bucket_b_count * 12 + bucket_c_lanes * 8 + erosion_count * 5
    return max(0, min(100, 100 - penalty))


def _coerce_judgment(item: SemanticJudgment | Mapping[str, Any]) -> SemanticJudgment:
    if isinstance(item, SemanticJudgment):
        return item
    if not isinstance(item, Mapping):
        raise TypeError("Invalid judgment item: expected SemanticJudgment or Mapping")
    return SemanticJudgment.from_mapping(item)


def evaluate_evidence_with_intelligence(
    evidence: EvidencePacket,
    *,
    evaluator: Any | None = None,
    live_jev: bool = False,
    council_verdicts: Sequence[SemanticJudgment | Mapping[str, Any]] | None = None,
    jev_model: str = DEFAULT_JEV_MODEL,
    receipts_path: str | Path | None = None,
    include_non_rule_docs: bool = False,
) -> ExorcismAssessment:
    """Evaluate harvested evidence using Intelligence or return honest harvest-only mode."""
    judgments_list: list[SemanticJudgment] = []
    receipts_list: list[dict[str, Any]] = []
    jev_total_outage = False
    jev_total_targets = 0
    jev_ok_count = 0
    jev_failed_count = 0
    jev_coverage_ratio: float | None = None
    jev_circuit_breaker_tripped = False
    jev_aborted_reason: str | None = None
    target_ops_dir = Path(evidence.repo_root) / ".ops" if evidence.repo_root else None

    with exorcist_ops_dir_context(target_ops_dir):
        if evaluator is not None:
            mode = EVALUATION_MODE_CUSTOM_EVALUATOR
            raw_out = evaluator(evidence)
            judgments_list = [_coerce_judgment(item) for item in raw_out]
        elif council_verdicts is not None:
            mode = EVALUATION_MODE_COUNCIL_VERDICTS
            judgments_list = [_coerce_judgment(item) for item in council_verdicts]
        elif live_jev:
            mode = EVALUATION_MODE_JEV_LIVE
            jev_cls = _facade_attr("JevSemanticEvaluator", JevSemanticEvaluator)
            jev_eval = jev_cls(model=jev_model, receipts_path=receipts_path)
            judgments_list, receipts_list = jev_eval.evaluate(evidence)
            jev_total_targets = int(jev_eval.last_total_targets)
            jev_ok_count = sum(1 for r in receipts_list if r.get("status") == "ok")
            jev_failed_count = max(0, jev_total_targets - jev_ok_count)
            jev_coverage_ratio = (
                round(jev_ok_count / jev_total_targets, 4)
                if jev_total_targets > 0
                else 1.0
            )
            jev_circuit_breaker_tripped = bool(jev_eval.last_circuit_breaker_tripped)
            jev_aborted_reason = jev_eval.last_aborted_reason
            if (
                not judgments_list
                and receipts_list
                and all(r.get("status") != "ok" for r in receipts_list)
            ):
                jev_total_outage = True
        else:
            mode = EVALUATION_MODE_HARVEST_ONLY

        if mode == EVALUATION_MODE_HARVEST_ONLY:
            empty_demon_counts = {axis: 0 for axis in _DEMON_AXES}
            empty_erosion = {
                "original_vision_signals": [
                    str(c.get("subject", "")).strip()
                    for c in evidence.git_archaeology.earliest_commits
                    if str(c.get("subject", "")).strip()
                ],
                "erosion_summaries": [],
                "uncapped_vision_prompts": [],
            }
            summary = {
                "evaluation_mode": mode,
                "total_judgments": 0,
                "bucket_a_count": 0,
                "bucket_b_count": 0,
                "bucket_c_lanes": 0,
                "demon_counts_by_axis": empty_demon_counts,
                "exorcism_score": None,
                "protected_invariants_intact": True,
                "jev_total_targets": 0,
                "jev_ok_count": 0,
                "jev_failed_count": 0,
                "jev_coverage_ratio": None,
            }
            emit_exorcist_decision_effect(
                organ_id="fractalpus.exorcist_cells.classifier",
                action="evaluate_evidence_with_intelligence",
                consumer_id="exorcist.intelligence_assessment_consumer",
                activation_mechanism=(
                    "fractalpus.exorcist_cells.classifier:evaluate_evidence_with_intelligence"
                ),
                before=(
                    f"mode={mode},repo={evidence.repo_name},"
                    f"docs={len(evidence.instruction_docs)}"
                ),
                after=f"mode={mode},judgments=0,score=None",
                receipt_id=f"{evidence.repo_name}:eval:{mode}:0",
                effective=False,
                ops_dir=target_ops_dir,
                detail={
                    "repo_name": evidence.repo_name,
                    "evaluation_mode": mode,
                    "total_judgments": 0,
                    "bucket_a_count": 0,
                    "bucket_b_count": 0,
                    "bucket_c_lanes": 0,
                    "exorcism_score": None,
                    "jev_total_outage": False,
                    "jev_partial_failure": False,
                },
            )
            return ExorcismAssessment(
                schema_version=SCHEMA_VERSION,
                repo_root=evidence.repo_root,
                repo_name=evidence.repo_name,
                evaluation_mode=mode,
                evidence=evidence,
                judgments=(),
                bucket_a_protected_invariants=(),
                bucket_b_challenge_questions=(),
                bucket_c_rescue_plan=(),
                intent_erosion_report=empty_erosion,
                exorcism_score=None,
                jev_receipts=(),
                summary=summary,
            )

        classify_fn = _facade_attr("classify_three_buckets", classify_three_buckets)
        classified = classify_fn(
            judgments_list, evidence, include_non_rule_docs=include_non_rule_docs
        )
        bucket_a = classified["bucket_a_protected_invariants"]
        bucket_b = classified["bucket_b_challenge_questions"]
        bucket_c = classified["bucket_c_rescue_plan"]
        erosion_report = classified["intent_erosion_report"]
        demon_counts = classified["demon_counts_by_axis"]

        jev_partial_failure = mode == EVALUATION_MODE_JEV_LIVE and jev_failed_count > 0
        score = _compute_exorcism_score(
            evaluation_mode=mode,
            bucket_b_count=len(bucket_b),
            bucket_c_lanes=len(bucket_c),
            erosion_count=len(erosion_report["erosion_summaries"]),
            jev_total_outage=jev_total_outage,
            jev_partial_failure=jev_partial_failure,
        )

        summary = {
            "evaluation_mode": mode,
            "total_judgments": len(judgments_list),
            "bucket_a_count": len(bucket_a),
            "bucket_b_count": len(bucket_b),
            "bucket_c_lanes": len(bucket_c),
            "demon_counts_by_axis": demon_counts,
            "exorcism_score": score,
            "protected_invariants_intact": True,
            "jev_total_targets": jev_total_targets,
            "jev_ok_count": jev_ok_count,
            "jev_failed_count": jev_failed_count,
            "jev_coverage_ratio": jev_coverage_ratio,
            "jev_partial_failure": jev_partial_failure,
            "jev_circuit_breaker_tripped": jev_circuit_breaker_tripped,
            "jev_aborted_reason": jev_aborted_reason,
        }

        emit_exorcist_decision_effect(
            organ_id="fractalpus.exorcist_cells.classifier",
            action="evaluate_evidence_with_intelligence",
            consumer_id="exorcist.intelligence_assessment_consumer",
            activation_mechanism=(
                "fractalpus.exorcist_cells.classifier:evaluate_evidence_with_intelligence"
            ),
            before=(
                f"mode={mode},repo={evidence.repo_name},"
                f"docs={len(evidence.instruction_docs)}"
            ),
            after=(
                f"mode={mode},judgments={len(judgments_list)},"
                f"bucket_a={len(bucket_a)},bucket_b={len(bucket_b)},"
                f"bucket_c={len(bucket_c)},score={score},outage={jev_total_outage}"
            ),
            receipt_id=f"{evidence.repo_name}:eval:{mode}:{len(judgments_list)}",
            effective=not jev_total_outage,
            crash_count=1 if jev_total_outage else 0,
            ops_dir=target_ops_dir,
            detail={
                "repo_name": evidence.repo_name,
                "evaluation_mode": mode,
                "total_judgments": len(judgments_list),
                "bucket_a_count": len(bucket_a),
                "bucket_b_count": len(bucket_b),
                "bucket_c_lanes": len(bucket_c),
                "exorcism_score": score,
                "jev_total_outage": jev_total_outage,
                "jev_partial_failure": jev_partial_failure,
                "jev_total_targets": jev_total_targets,
                "jev_ok_count": jev_ok_count,
                "jev_failed_count": jev_failed_count,
                "jev_circuit_breaker_tripped": jev_circuit_breaker_tripped,
            },
        )

    return ExorcismAssessment(
        schema_version=SCHEMA_VERSION,
        repo_root=evidence.repo_root,
        repo_name=evidence.repo_name,
        evaluation_mode=mode,
        evidence=evidence,
        judgments=tuple(judgments_list),
        bucket_a_protected_invariants=bucket_a,
        bucket_b_challenge_questions=bucket_b,
        bucket_c_rescue_plan=bucket_c,
        intent_erosion_report=erosion_report,
        exorcism_score=score,
        jev_receipts=tuple(receipts_list),
        summary=summary,
    )
