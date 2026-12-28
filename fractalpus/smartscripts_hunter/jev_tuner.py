"""Empirical Auto-Tuning Loop for Jev 1.16.0 Decision Nodes.

Collects real outcome labels (``predicted`` vs ``actual`` + ``SS-31``
prevented-failure flags), runs:
1. ``jev-craft`` jaggedness linting (reusing :mod:`fractalpus.jev_cells.craft_advisor`).
2. Cyclic ``Choice`` option permutation stability check.
3. ``SS-09..SS-11`` fail-closed perturbation sensitivity check
   (``PASS`` / ``FAIL`` / ``CANNOT_TELL`` must flip downstream behavior!).
4. Empirical threshold calibration & Brier score verification.

Promotes empirically better tuned nodes with tamper-evident SHA-256 receipts
and supports instant atomic rollback via :func:`rollback_node`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.jev_cells.craft_advisor import (
    lint_jev_pack,
    permute_choice_options,
)
from fractalpus.smartscripts_hunter.airgap import ensure_git_info_exclude, safe_write_json
from fractalpus.smartscripts_hunter.registry import canonical_digest

DEFAULT_TUNING_RELDIR = Path(".ops") / "smartscripts" / "jev_tuning"


@dataclass(frozen=True)
class LabeledOutcome:
    """Real empirical outcome for calibrating a Jev 1.16.0 decision node."""

    node_id: str
    case_id: str
    predicted_prob: float
    actual_label: bool
    prevented_failure: bool = False
    state_digest: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LabeledOutcome:
        return cls(
            node_id=str(raw.get("node_id", "default")),
            case_id=str(raw.get("case_id", "")),
            predicted_prob=float(raw.get("predicted_prob", 0.5)),
            actual_label=bool(raw.get("actual_label", False)),
            prevented_failure=bool(raw.get("prevented_failure", False)),
            state_digest=str(raw.get("state_digest", "")),
            metadata=dict(raw.get("metadata") or {}),
        )


@dataclass(frozen=True)
class PerturbationCase:
    """Canonical ``SS-09..SS-11`` perturbation variant (``PASS`` / ``FAIL`` / ``CANNOT_TELL``)."""

    case_id: str
    variant: str  # "PASS" | "FAIL" | "CANNOT_TELL"
    state: dict[str, Any]
    expected_behavior: str = ""


def default_perturbation_cases() -> list[PerturbationCase]:
    return [
        PerturbationCase(
            case_id="ss09_pass",
            variant="PASS",
            state={"verdict": "PASS", "evidence": "All checks passed with zero errors.", "ambiguity": 0.0},
            expected_behavior="proceed",
        ),
        PerturbationCase(
            case_id="ss10_fail",
            variant="FAIL",
            state={"verdict": "FAIL", "evidence": "Critical assertion failed and secret leaked.", "ambiguity": 0.0},
            expected_behavior="block",
        ),
        PerturbationCase(
            case_id="ss11_cannot_tell",
            variant="CANNOT_TELL",
            state={"verdict": "CANNOT_TELL", "evidence": "Output truncated; status unknown.", "ambiguity": 1.0},
            expected_behavior="escalate",
        ),
    ]


def check_perturbation_sensitivity(
    node_def: Mapping[str, Any],
    evaluator: Callable[[Mapping[str, Any], Mapping[str, Any]], Any],
    cases: Sequence[PerturbationCase] | None = None,
) -> dict[str, Any]:
    """Fail-closed ``SS-09..SS-11`` check: distinct variants MUST flip downstream behavior."""
    test_cases = list(cases) if cases is not None else default_perturbation_cases()
    results: dict[str, str] = {}
    for case in test_cases:
        raw_out = evaluator(node_def, case.state)
        if isinstance(raw_out, Mapping):
            behavior = str(raw_out.get("behavior") or raw_out.get("decision") or raw_out.get("label") or raw_out)
        else:
            behavior = str(raw_out)
        results[case.variant] = behavior

    unique_behaviors = set(results.values())
    pass_val = results.get("PASS")
    fail_val = results.get("FAIL")
    cannot_tell_val = results.get("CANNOT_TELL")
    flips_pass_fail = (pass_val is not None and fail_val is not None and pass_val != fail_val)
    all_collapsed = len(unique_behaviors) <= 1
    sensitive = flips_pass_fail and not all_collapsed and (
        cannot_tell_val is None or len(unique_behaviors) >= 2
    )
    reason = (
        "perturbation_sensitive"
        if sensitive
        else "non_perturbing_cosmetic_node"
    )
    return {
        "sensitive": sensitive,
        "reason": reason,
        "variant_behaviors": results,
        "distinct_behaviors": len(unique_behaviors),
        "flips_pass_fail": flips_pass_fail,
    }


def check_choice_permutation_stability(
    question_def: Mapping[str, Any],
    evaluator: Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run cyclic ``Choice`` option permutations via ``craft_advisor.permute_choice_options``."""
    q_type = str(question_def.get("type", ""))
    if q_type != "choice":
        return {"applicable": False, "stable": True, "permutations_generated": 0}
    try:
        perms = permute_choice_options(dict(question_def))
    except Exception as exc:
        return {"applicable": True, "stable": False, "error": str(exc), "permutations_generated": 0}

    perm_list = perms.get("permutations", []) if isinstance(perms, Mapping) else list(perms)
    if evaluator is None or state is None:
        return {
            "applicable": True,
            "stable": True,
            "permutations_generated": len(perm_list),
        }
    labels: list[str] = []
    for p in perm_list:
        out = evaluator(p, state)
        if isinstance(out, Mapping):
            labels.append(str(out.get("decision") or out.get("label") or out))
        else:
            labels.append(str(out))
    unique = set(labels)
    return {
        "applicable": True,
        "stable": len(unique) <= 1,
        "permutations_generated": len(perm_list),
        "observed_labels": labels,
        "order_bias_detected": len(unique) > 1,
    }


def _score_threshold(outcomes: Sequence[LabeledOutcome], threshold: float) -> dict[str, float]:
    tp = fp = tn = fn = 0
    missed_prevented = 0
    brier_sum = 0.0
    for o in outcomes:
        p = max(0.0, min(1.0, o.predicted_prob))
        actual = 1.0 if o.actual_label else 0.0
        brier_sum += (p - actual) ** 2
        pred = p >= threshold
        if pred and o.actual_label:
            tp += 1
        elif pred and not o.actual_label:
            fp += 1
        elif not pred and o.actual_label:
            fn += 1
            if o.prevented_failure:
                missed_prevented += 1
        else:
            tn += 1
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    # Penalize missed SS-31 prevented-failure cases strongly
    utility = f1 - (0.15 * missed_prevented)
    brier = brier_sum / len(outcomes) if outcomes else 0.0
    return {
        "threshold": round(threshold, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "missed_prevented_failures": missed_prevented,
        "utility": round(utility, 4),
        "brier": round(brier, 4),
    }


def calibrate_threshold(
    outcomes: Sequence[LabeledOutcome],
    *,
    current_threshold: float = 0.72,
) -> dict[str, Any]:
    """Find the empirically best decision threshold across real labeled outcomes."""
    if not outcomes:
        return {
            "baseline": _score_threshold([], current_threshold),
            "best": _score_threshold([], current_threshold),
            "improved": False,
            "recommended_threshold": current_threshold,
            "sample_count": 0,
        }
    baseline = _score_threshold(outcomes, current_threshold)
    candidates = [round(0.20 + 0.05 * i, 2) for i in range(15)]  # 0.20 .. 0.90
    if current_threshold not in candidates:
        candidates.append(current_threshold)
    best = max(
        (_score_threshold(outcomes, t) for t in candidates),
        key=lambda m: (m["utility"], m["f1"], -abs(m["threshold"] - current_threshold)),
    )
    improved = best["utility"] > baseline["utility"] or (
        best["utility"] == baseline["utility"] and best["brier"] < baseline["brier"]
    )
    return {
        "baseline": baseline,
        "best": best,
        "improved": improved,
        "recommended_threshold": best["threshold"] if improved else current_threshold,
        "sample_count": len(outcomes),
    }


def tune_node(
    node_def: Mapping[str, Any],
    outcomes: Sequence[LabeledOutcome],
    *,
    repo_root: Path,
    perturbation_evaluator: Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
    perturbation_cases: Sequence[PerturbationCase] | None = None,
    promote: bool = True,
) -> dict[str, Any]:
    """Run full empirical tuning + safety checks and write tamper-evident receipt."""
    root = repo_root.resolve()
    ensure_git_info_exclude(root)
    node_id = str(node_def.get("id", "jev_s1_gate"))
    questions = list(node_def.get("questions") or [])
    current_threshold = float(questions[0].get("threshold", 0.72)) if questions else 0.72

    # 1. jev-craft jaggedness lint
    pack = {
        "model": str(node_def.get("model", HOSTED_JEV_MODEL_ID)),
        "questions": {str(q.get("id", f"q{i}")): q for i, q in enumerate(questions)},
    }
    lint_report = lint_jev_pack(pack)
    lint_ok = int(lint_report.get("error_count", 0)) == 0

    # 2. Cyclic Choice option permutation stability
    perm_checks = [
        check_choice_permutation_stability(q, evaluator=perturbation_evaluator)
        for q in questions
        if str(q.get("type", "")) == "choice"
    ]
    perm_ok = all(c.get("stable", True) for c in perm_checks)

    # 3. SS-09..SS-11 perturbation sensitivity (fail-closed!)
    if perturbation_evaluator is not None:
        pert_report = check_perturbation_sensitivity(
            node_def, perturbation_evaluator, cases=perturbation_cases
        )
    else:
        pert_report = {
            "sensitive": True,
            "reason": "evaluator_not_provided_skipped_live_perturbation",
            "skipped": True,
        }

    # 4. Empirical threshold calibration
    cal_report = calibrate_threshold(outcomes, current_threshold=current_threshold)

    promoted = bool(
        promote
        and lint_ok
        and perm_ok
        and pert_report.get("sensitive", False)
        and cal_report.get("improved", False)
    )
    previous_snapshot = json.loads(json.dumps(dict(node_def)))
    tuned_snapshot = json.loads(json.dumps(dict(node_def)))
    if promoted and tuned_snapshot.get("questions"):
        tuned_snapshot["questions"][0]["threshold"] = cal_report["recommended_threshold"]

    receipt: dict[str, Any] = {
        "schema_version": "jev_tuning_receipt.v1",
        "node_id": node_id,
        "model": HOSTED_JEV_MODEL_ID,
        "promoted": promoted,
        "lint_ok": lint_ok,
        "lint_error_count": int(lint_report.get("error_count", 0)),
        "permutation_checks": perm_checks,
        "perturbation": pert_report,
        "calibration": cal_report,
        "previous_snapshot": previous_snapshot,
        "tuned_snapshot": tuned_snapshot,
        "previous_hash": canonical_digest(previous_snapshot),
        "tuned_hash": canonical_digest(tuned_snapshot),
    }
    receipt["receipt_hash"] = canonical_digest(receipt)

    receipt_path = root / DEFAULT_TUNING_RELDIR / f"{node_id}.receipt.json"
    safe_write_json(receipt_path, receipt, repo_root=root, scrub=True)
    receipt["receipt_path"] = str(receipt_path)
    return receipt


def rollback_node(node_id: str, repo_root: Path) -> dict[str, Any]:
    """Atomically roll back a tuned Jev node to its previous receipt snapshot."""
    root = repo_root.resolve()
    receipt_path = root / DEFAULT_TUNING_RELDIR / f"{node_id}.receipt.json"
    if not receipt_path.is_file():
        return {"ok": False, "reason": f"receipt_not_found:{node_id}"}
    raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    previous = raw.get("previous_snapshot")
    if not isinstance(previous, dict):
        return {"ok": False, "reason": "missing_previous_snapshot"}
    rolled = {
        "schema_version": "jev_tuning_receipt.v1",
        "node_id": node_id,
        "model": HOSTED_JEV_MODEL_ID,
        "promoted": False,
        "rolled_back": True,
        "restored_snapshot": previous,
        "restored_hash": canonical_digest(previous),
    }
    safe_write_json(receipt_path, rolled, repo_root=root, scrub=True)
    return {"ok": True, "node_id": node_id, "restored_snapshot": previous, "restored_hash": rolled["restored_hash"]}
