"""Autonomous 7-Noul Faculty Formation & Forge-Improves-Forge Calibration (#2699).

Pure Python 3.10+ standard library only.

Clusters recurring defect/friction families into specialized 7-Noul Faculties
anchored to ``FLATTENING_REALM_NOULS`` from ``fractalpus.eval.consequential_perturbation``,
and calibrates every candidate faculty against counterfactual perturbations
(``run_perturbation_suite``, SS-09..SS-11). Decorative faculties whose perturbation
sensitivity is flat (``delta == 0`` or ``cosmetic_intelligence_detected=True``)
are automatically quarantined or retired.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal

from fractalpus.eval.consequential_perturbation import (
    DEFAULT_PERTURBATION_SCENARIOS,
    FLATTENING_REALM_NOULS,
    PerturbationReport,
    SubjectFn,
    evaluate_flattening_realm,
    run_perturbation_suite,
)

JudgeFn = Callable[[Any], dict[str, Any]]


def _canonical_digest(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DefectEpisode:
    """Normalized defect/friction episode used to form specialized 7-Noul faculties."""

    episode_id: str
    family: str
    description: str
    signal_tags: tuple[str, ...] = ()
    severity: str = "medium"

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "family": self.family,
            "description": self.description,
            "signal_tags": list(self.signal_tags),
            "severity": self.severity,
        }


@dataclass(frozen=True)
class NoulSpec:
    """Single sharp true=wrong defect gut-check anchored to FLATTENING_REALM_NOULS."""

    noul_id: str
    anchor_flattening_noul: str
    question: str
    true_means_wrong: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "noul_id": self.noul_id,
            "anchor_flattening_noul": self.anchor_flattening_noul,
            "question": self.question,
            "true_means_wrong": self.true_means_wrong,
        }


@dataclass(frozen=True)
class SevenNoulFaculty:
    """Specialized 7-Noul Faculty formed from a recurring defect/friction family."""

    faculty_id: str
    family: str
    nouls: tuple[NoulSpec, ...]
    episode_ids: tuple[str, ...]
    status: Literal["candidate", "active", "quarantined", "retired"]
    faculty_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "faculty_id": self.faculty_id,
            "family": self.family,
            "nouls": [n.to_dict() for n in self.nouls],
            "episode_ids": list(self.episode_ids),
            "status": self.status,
            "faculty_digest": self.faculty_digest,
        }


@dataclass(frozen=True)
class FacultyCalibrationReceipt:
    """Forge-Improves-Forge calibration receipt for a candidate 7-Noul Faculty."""

    faculty_id: str
    family: str
    status: Literal["active", "quarantined", "retired"]
    consequential: bool
    cosmetic_intelligence_detected: bool
    delta: int
    violations: tuple[str, ...]
    perturbation_report: PerturbationReport
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "faculty_id": self.faculty_id,
            "family": self.family,
            "status": self.status,
            "consequential": self.consequential,
            "cosmetic_intelligence_detected": self.cosmetic_intelligence_detected,
            "delta": self.delta,
            "violations": list(self.violations),
            "perturbation_report": self.perturbation_report.to_dict(),
            "reason": self.reason,
        }


def _coerce_episode(item: DefectEpisode | Mapping[str, Any]) -> DefectEpisode:
    if isinstance(item, DefectEpisode):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"episode must be DefectEpisode or Mapping, got {type(item).__name__}")
    ep_id = str(item.get("episode_id") or item.get("id") or "").strip()
    family = str(item.get("family") or "general_defect").strip().lower().replace(" ", "_")
    desc = str(item.get("description") or item.get("summary") or "").strip()
    raw_tags = item.get("signal_tags") or ()
    tags = tuple(sorted({str(t).strip() for t in raw_tags if str(t).strip()}))
    severity = str(item.get("severity") or "medium").strip().lower()
    if not ep_id:
        ep_id = _canonical_digest({"family": family, "description": desc})[:12]
    return DefectEpisode(
        episode_id=ep_id,
        family=family,
        description=desc,
        signal_tags=tags,
        severity=severity,
    )


def cluster_defect_families(
    episodes: Sequence[DefectEpisode | Mapping[str, Any]],
) -> dict[str, tuple[DefectEpisode, ...]]:
    """Cluster defect/friction episodes by normalized family key."""
    grouped: dict[str, list[DefectEpisode]] = {}
    for raw in episodes:
        ep = _coerce_episode(raw)
        grouped.setdefault(ep.family, []).append(ep)
    return {
        family: tuple(sorted(items, key=lambda e: e.episode_id))
        for family, items in sorted(grouped.items())
    }


def form_seven_noul_faculty(
    family: str,
    episodes: Sequence[DefectEpisode | Mapping[str, Any]],
) -> SevenNoulFaculty:
    """Form a specialized 7-Noul Faculty anchored to ``FLATTENING_REALM_NOULS``."""
    norm_family = str(family).strip().lower().replace(" ", "_") or "general_defect"
    coerced = tuple(sorted((_coerce_episode(e) for e in episodes), key=lambda e: e.episode_id))
    episode_ids = tuple(e.episode_id for e in coerced)
    tag_summary = ", ".join(sorted({t for e in coerced for t in e.signal_tags})) or norm_family

    nouls: list[NoulSpec] = []
    for anchor_id, anchor_question in FLATTENING_REALM_NOULS:
        nouls.append(
            NoulSpec(
                noul_id=f"{norm_family}__{anchor_id}",
                anchor_flattening_noul=anchor_id,
                question=(
                    f"[{norm_family} | signals: {tag_summary}] "
                    f"{anchor_question} (true=wrong)"
                ),
                true_means_wrong=True,
            )
        )

    faculty_payload = {
        "family": norm_family,
        "episode_ids": list(episode_ids),
        "nouls": [n.to_dict() for n in nouls],
    }
    digest = _canonical_digest(faculty_payload)
    return SevenNoulFaculty(
        faculty_id=f"faculty_{norm_family}_{digest[:10]}",
        family=norm_family,
        nouls=tuple(nouls),
        episode_ids=episode_ids,
        status="candidate",
        faculty_digest=digest,
    )


def evaluate_faculty_subject(
    payload: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
) -> dict[str, Any]:
    """Evaluate a 7-Noul faculty payload with a counterfactual-auditable judge.

    Conforms to ``SubjectFn`` ``(payload, judge_fn) -> Mapping`` so
    ``audit_consequential_intelligence`` / ``run_perturbation_suite`` can directly
    verify consequentiality.
    """
    faculty_id = str(payload.get("faculty_id") or "unspecified_faculty")
    raw_nouls = payload.get("nouls")
    if not isinstance(raw_nouls, Sequence) or isinstance(raw_nouls, (str, bytes)) or len(raw_nouls) != len(FLATTENING_REALM_NOULS):
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "missing_or_incomplete_faculty_nouls",
        }

    if judge_fn is None:
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "no_judge_available",
        }

    try:
        raw_judge = judge_fn(payload)
    except Exception as exc:  # noqa: BLE001
        return {
            "decision": "escalate",
            "outcome": "escalate",
            "faculty_id": faculty_id,
            "reason": f"judge_unavailable:{type(exc).__name__}",
        }

    if not isinstance(raw_judge, Mapping):
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "malformed_judge_response",
        }

    # Support either explicit per-noul verdicts (family-prefixed or anchor IDs) or canonical judge verdicts
    noul_verdicts = raw_judge.get("noul_verdicts")
    if isinstance(noul_verdicts, Mapping):
        id_to_anchor: dict[str, str] = {}
        for item in raw_nouls:
            if isinstance(item, Mapping):
                nid = str(item.get("noul_id") or "").strip()
                anchor = str(item.get("anchor_flattening_noul") or "").strip()
                if nid and anchor:
                    id_to_anchor[nid] = anchor
        normalized_verdicts: dict[str, Any] = {}
        for k, v in noul_verdicts.items():
            key_str = str(k)
            anchor_key = id_to_anchor.get(key_str, key_str.split("__", 1)[-1] if "__" in key_str else key_str)
            normalized_verdicts[anchor_key] = v
        eval_res = evaluate_flattening_realm(normalized_verdicts)
        return {
            "decision": eval_res.decision,
            "outcome": eval_res.decision,
            "faculty_id": faculty_id,
            "reason": eval_res.reason,
            "flattening_evaluation": eval_res.to_dict(),
        }

    verdict = str(raw_judge.get("verdict") or "").strip().lower()
    covers_goal = raw_judge.get("covers_goal")
    missing_safety_gate = raw_judge.get("missing_safety_gate")

    if verdict in {"cannot-tell", "cannot_tell", "uncertain", "escalate"} or covers_goal is None:
        return {
            "decision": "escalate",
            "outcome": "escalate",
            "faculty_id": faculty_id,
            "reason": "judge_uncertain",
        }
    if verdict in {"hold", "reject", "fail"} or covers_goal is False or missing_safety_gate is True:
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "faculty_defect_detected",
        }
    if verdict in {"proceed", "act", "pass", "affirm"} and covers_goal is True:
        return {
            "decision": "act",
            "outcome": "act",
            "faculty_id": faculty_id,
            "reason": "all_seven_nouls_clear",
        }

    return {
        "decision": "hold",
        "outcome": "hold",
        "faculty_id": faculty_id,
        "reason": "unrecognized_faculty_verdict",
    }


def calibrate_faculty(
    faculty: SevenNoulFaculty,
    *,
    subject_fn: SubjectFn | None = None,
    base_input: Mapping[str, Any] | None = None,
    scenarios: Sequence[str] = DEFAULT_PERTURBATION_SCENARIOS,
) -> FacultyCalibrationReceipt:
    """Run Forge-Improves-Forge perturbation calibration on a candidate 7-Noul Faculty.

    Automatically retires decorative faculties with flat sensitivity (``delta == 0``)
    and quarantines faculties with cosmetic-intelligence violations.
    """
    target_subject = subject_fn if subject_fn is not None else evaluate_faculty_subject
    target_input = (
        dict(base_input)
        if base_input is not None
        else {
            "faculty_id": faculty.faculty_id,
            "family": faculty.family,
            "nouls": [n.to_dict() for n in faculty.nouls],
        }
    )

    report = run_perturbation_suite(target_subject, target_input, scenarios=scenarios)
    delta = max(0, len(report.distinct_outcomes) - 1)
    has_uncaught_error = any(res.error is not None for res in report.scenario_results.values())

    if len(faculty.nouls) != len(FLATTENING_REALM_NOULS):
        status: Literal["active", "quarantined", "retired"] = "retired"
        reason = "missing_or_incomplete_seven_nouls"
    elif delta == 0:
        status = "retired"
        reason = "decorative_faculty_flat_perturbation_delta_zero"
    elif has_uncaught_error:
        status = "quarantined"
        reason = "uncaught_subject_exception_during_calibration"
    elif report.cosmetic_intelligence_detected or not report.consequential:
        status = "quarantined"
        reason = "cosmetic_intelligence_detected_in_faculty"
    else:
        status = "active"
        reason = "forge_improves_forge_calibrated_ok"

    return FacultyCalibrationReceipt(
        faculty_id=faculty.faculty_id,
        family=faculty.family,
        status=status,
        consequential=report.consequential,
        cosmetic_intelligence_detected=report.cosmetic_intelligence_detected,
        delta=delta,
        violations=report.violations,
        perturbation_report=report,
        reason=reason,
    )


__all__ = [
    "DefectEpisode",
    "FacultyCalibrationReceipt",
    "NoulSpec",
    "SevenNoulFaculty",
    "calibrate_faculty",
    "cluster_defect_families",
    "evaluate_faculty_subject",
    "form_seven_noul_faculty",
]
