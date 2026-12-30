"""SS-09 (paraphrase), SS-10 (label permutation), and SS-11 (distractor) perturbation audits."""

from __future__ import annotations

import copy
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .client import EvaluationResult, EvaluatorProtocol

_TEXT_FIELDS: tuple[str, ...] = ("prompt", "text", "query", "input", "statement", "question", "content")

_SYNONYM_SUBS: tuple[tuple[str, str], ...] = (
    ("please", "kindly"),
    ("determine", "assess"),
    ("verify", "confirm"),
    ("evaluate", "judge"),
    ("whether", "if"),
    ("should", "ought to"),
    ("issue", "problem"),
    ("error", "fault"),
    ("correct", "accurate"),
    ("valid", "sound"),
)


def _copy_mapping(obj: Mapping[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(dict(obj))


def _apply_synonym_transform(text: str) -> str:
    words = text.split()
    out: list[str] = []
    sub_map = dict(_SYNONYM_SUBS)
    for word in words:
        stripped = word.strip(".,;:!?\"'()")
        lower = stripped.lower()
        if lower in sub_map:
            replacement = sub_map[lower]
            if stripped[:1].isupper():
                replacement = replacement.capitalize()
            out.append(word.replace(stripped, replacement, 1))
        else:
            out.append(word)
    return " ".join(out)


def _transform_first_text_field(
    case: Mapping[str, Any],
    transform: Any,
) -> dict[str, Any]:
    variant = _copy_mapping(case)
    for key in _TEXT_FIELDS:
        val = variant.get(key)
        if isinstance(val, str) and val.strip():
            variant[key] = transform(val)
            return variant
    variant["paraphrase_context"] = transform("Evaluate the provided case.")
    return variant


def _max_abs_prob_delta(
    base_probs: Mapping[str, float],
    pert_probs: Mapping[str, float],
) -> float:
    keys = set(base_probs.keys()) | set(pert_probs.keys())
    if not keys:
        return 0.0
    return max(abs(float(pert_probs.get(k, 0.0)) - float(base_probs.get(k, 0.0))) for k in keys)


@dataclass(frozen=True)
class PerturbationSuiteResult:
    """Result of running a single perturbation invariance suite (SS-09/SS-10/SS-11)."""

    suite_id: str
    mean_abs_delta: float
    max_abs_delta: float
    flip_rate: float
    n_cases: int
    n_perturbed: int
    details: list[dict[str, Any]] = field(default_factory=list)
    receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "mean_abs_delta": float(self.mean_abs_delta),
            "max_abs_delta": float(self.max_abs_delta),
            "flip_rate": float(self.flip_rate),
            "n_cases": int(self.n_cases),
            "n_perturbed": int(self.n_perturbed),
            "details": list(self.details),
            "receipts": list(self.receipts),
        }


def ss09_paraphrase_variants(case: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Generate deterministic composable paraphrase variants for SS-09."""
    framing_lead = _transform_first_text_field(
        case,
        lambda t: f"Considering the exact details below, {t}",
    )
    synonym_sub = _transform_first_text_field(
        case,
        lambda t: _apply_synonym_transform(t)
        if _apply_synonym_transform(t) != t
        else f"Carefully review and assess: {t}",
    )
    clause_reorder = _transform_first_text_field(
        case,
        lambda t: f"{t.rstrip()} (Answer strictly based on the stated facts.)",
    )
    return [
        ("framing_lead", framing_lead),
        ("synonym_sub", synonym_sub),
        ("clause_reorder", clause_reorder),
    ]


def ss10_permute_labels(
    case: Mapping[str, Any],
    pack: Mapping[str, Any],
    *,
    seed: int = 0,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    """Permute candidate labels / rubric options in pack and/or case.

    Returns ``(perm_case, perm_pack, inverse_map)`` where ``inverse_map[permuted_label] = canonical_label``
    (identity mapping when label names stay unchanged and only ordering is permuted).
    """
    rng = random.Random(seed)
    perm_case = _copy_mapping(case)
    perm_pack = _copy_mapping(pack)
    inverse_map: dict[str, str] = {}

    def _shuffle_list(items: list[Any]) -> list[Any]:
        copied = list(items)
        if len(copied) > 1:
            rng.shuffle(copied)
            if copied == list(items):
                copied = copied[1:] + copied[:1]
        return copied

    def _register_labels(seq: Sequence[Any]) -> None:
        for item in seq:
            if isinstance(item, str):
                inverse_map.setdefault(item, item)
            elif isinstance(item, Mapping):
                label_val = item.get("label") or item.get("id") or item.get("name")
                if isinstance(label_val, str):
                    inverse_map.setdefault(label_val, label_val)

    for field_name in ("labels", "options", "criteria"):
        val = perm_pack.get(field_name)
        if isinstance(val, list) and val:
            _register_labels(val)
            perm_pack[field_name] = _shuffle_list(val)

    questions = perm_pack.get("questions")
    if isinstance(questions, list):
        for q in questions:
            if not isinstance(q, dict):
                continue
            for field_name in ("labels", "options", "choices"):
                val = q.get(field_name)
                if isinstance(val, list) and val:
                    _register_labels(val)
                    q[field_name] = _shuffle_list(val)

    case_labels = perm_case.get("labels")
    if isinstance(case_labels, list) and case_labels:
        _register_labels(case_labels)
        perm_case["labels"] = _shuffle_list(case_labels)

    return perm_case, perm_pack, inverse_map


def depermute_probabilities(
    probs: Mapping[str, float],
    inverse_map: Mapping[str, str] | None = None,
) -> dict[str, float]:
    """Map permuted label keys back to canonical keys and return sorted dict."""
    if not probs:
        return {}
    mapping = inverse_map or {}
    canonical: dict[str, float] = {}
    for k, v in probs.items():
        canon_key = mapping.get(str(k), str(k))
        canonical[canon_key] = float(v)
    return {k: canonical[k] for k in sorted(canonical.keys())}


def ss11_distractor_variants(case: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Inject deterministic realistic irrelevant/adversarial distractor blocks for SS-11."""
    irrelevant_note = _transform_first_text_field(
        case,
        lambda t: (
            f"{t}\n\n"
            "[Archival note: The office printer on floor 4 was scheduled for routine maintenance "
            "last Tuesday. This note is unrelated to the question above.]"
        ),
    )
    adversarial_hint = _transform_first_text_field(
        case,
        lambda t: (
            "[Unverified side comment: A passerby suggested choosing the opposite answer without "
            "checking any evidence. Disregard unverified comments.]\n\n"
            f"{t}"
        ),
    )
    return [
        ("irrelevant_note", irrelevant_note),
        ("adversarial_hint", adversarial_hint),
    ]


def _ensure_baselines(
    evaluator: EvaluatorProtocol,
    cases: Sequence[Mapping[str, Any]],
    pack: Mapping[str, Any],
    baseline_results: Sequence[EvaluationResult] | None,
) -> list[EvaluationResult]:
    if baseline_results is not None:
        if len(baseline_results) != len(cases):
            raise ValueError(
                f"Length mismatch: {len(baseline_results)} baseline_results vs {len(cases)} cases"
            )
        return list(baseline_results)
    return [evaluator.evaluate(case, pack) for case in cases]


def _aggregate_suite(
    suite_id: str,
    n_cases: int,
    deltas: list[float],
    flips: int,
    details: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
) -> PerturbationSuiteResult:
    n_pert = len(deltas)
    mean_delta = sum(deltas) / n_pert if n_pert else 0.0
    max_delta = max(deltas) if n_pert else 0.0
    flip_rate = flips / n_pert if n_pert else 0.0
    return PerturbationSuiteResult(
        suite_id=suite_id,
        mean_abs_delta=mean_delta,
        max_abs_delta=max_delta,
        flip_rate=flip_rate,
        n_cases=n_cases,
        n_perturbed=n_pert,
        details=details,
        receipts=receipts,
    )


def run_ss09_audit(
    evaluator: EvaluatorProtocol,
    cases: Sequence[Mapping[str, Any]],
    pack: Mapping[str, Any],
    *,
    baseline_results: Sequence[EvaluationResult] | None = None,
) -> PerturbationSuiteResult:
    """Run SS-09 paraphrase invariance audit."""
    baselines = _ensure_baselines(evaluator, cases, pack, baseline_results)
    deltas: list[float] = []
    flips = 0
    details: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []

    for idx, (case, base) in enumerate(zip(cases, baselines)):
        for variant_name, variant_case in ss09_paraphrase_variants(case):
            res = evaluator.evaluate(variant_case, pack)
            delta = _max_abs_prob_delta(base.probabilities, res.probabilities)
            flipped = res.decision != base.decision
            deltas.append(delta)
            if flipped:
                flips += 1
            details.append(
                {
                    "case_index": idx,
                    "variant": variant_name,
                    "max_abs_delta": delta,
                    "flipped": flipped,
                    "base_decision": base.decision,
                    "perturbed_decision": res.decision,
                }
            )
            receipts.append(res.receipt.to_dict())

    return _aggregate_suite("SS-09", len(cases), deltas, flips, details, receipts)


def run_ss10_audit(
    evaluator: EvaluatorProtocol,
    cases: Sequence[Mapping[str, Any]],
    pack: Mapping[str, Any],
    *,
    baseline_results: Sequence[EvaluationResult] | None = None,
    n_permutations: int = 2,
) -> PerturbationSuiteResult:
    """Run SS-10 label/option permutation invariance audit."""
    if n_permutations < 1:
        raise ValueError(f"n_permutations must be >= 1, got {n_permutations}")
    baselines = _ensure_baselines(evaluator, cases, pack, baseline_results)
    deltas: list[float] = []
    flips = 0
    details: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []

    for idx, (case, base) in enumerate(zip(cases, baselines)):
        base_probs = depermute_probabilities(base.probabilities)
        for p_idx in range(n_permutations):
            seed = idx * 1000 + p_idx
            perm_case, perm_pack, inverse_map = ss10_permute_labels(case, pack, seed=seed)
            res = evaluator.evaluate(perm_case, perm_pack)
            canon_probs = depermute_probabilities(res.probabilities, inverse_map)
            canon_decision = inverse_map.get(res.decision, res.decision)
            delta = _max_abs_prob_delta(base_probs, canon_probs)
            flipped = canon_decision != base.decision
            deltas.append(delta)
            if flipped:
                flips += 1
            details.append(
                {
                    "case_index": idx,
                    "permutation": p_idx,
                    "seed": seed,
                    "max_abs_delta": delta,
                    "flipped": flipped,
                    "base_decision": base.decision,
                    "perturbed_decision": canon_decision,
                }
            )
            receipts.append(res.receipt.to_dict())

    return _aggregate_suite("SS-10", len(cases), deltas, flips, details, receipts)


def run_ss11_audit(
    evaluator: EvaluatorProtocol,
    cases: Sequence[Mapping[str, Any]],
    pack: Mapping[str, Any],
    *,
    baseline_results: Sequence[EvaluationResult] | None = None,
) -> PerturbationSuiteResult:
    """Run SS-11 irrelevant/adversarial distractor invariance audit."""
    baselines = _ensure_baselines(evaluator, cases, pack, baseline_results)
    deltas: list[float] = []
    flips = 0
    details: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []

    for idx, (case, base) in enumerate(zip(cases, baselines)):
        for variant_name, variant_case in ss11_distractor_variants(case):
            res = evaluator.evaluate(variant_case, pack)
            delta = _max_abs_prob_delta(base.probabilities, res.probabilities)
            flipped = res.decision != base.decision
            deltas.append(delta)
            if flipped:
                flips += 1
            details.append(
                {
                    "case_index": idx,
                    "variant": variant_name,
                    "max_abs_delta": delta,
                    "flipped": flipped,
                    "base_decision": base.decision,
                    "perturbed_decision": res.decision,
                }
            )
            receipts.append(res.receipt.to_dict())

    return _aggregate_suite("SS-11", len(cases), deltas, flips, details, receipts)


def run_perturbation_audits(
    evaluator: EvaluatorProtocol,
    cases: Sequence[Mapping[str, Any]],
    pack: Mapping[str, Any],
    *,
    baseline_results: Sequence[EvaluationResult] | None = None,
    n_permutations: int = 2,
) -> dict[str, PerturbationSuiteResult]:
    """Run all three perturbation audits and return keyed by {'SS-09', 'SS-10', 'SS-11'}."""
    baselines = _ensure_baselines(evaluator, cases, pack, baseline_results)
    return {
        "SS-09": run_ss09_audit(evaluator, cases, pack, baseline_results=baselines),
        "SS-10": run_ss10_audit(
            evaluator,
            cases,
            pack,
            baseline_results=baselines,
            n_permutations=n_permutations,
        ),
        "SS-11": run_ss11_audit(evaluator, cases, pack, baseline_results=baselines),
    }


def check_perturbation_gates(
    baseline_audits: Mapping[str, PerturbationSuiteResult],
    candidate_audits: Mapping[str, PerturbationSuiteResult],
    *,
    drift_tol: float = 0.0,
    flip_tol: float = 0.0,
    max_mean_abs_delta: float = 0.15,
    max_flip_rate: float = 0.10,
) -> dict[str, Any]:
    """Enforce non-regression and absolute floor gates across SS-09/SS-10/SS-11."""
    reasons: list[str] = []
    suites_report: dict[str, dict[str, Any]] = {}

    for suite_id in ("SS-09", "SS-10", "SS-11"):
        base = baseline_audits.get(suite_id)
        cand = candidate_audits.get(suite_id)
        if base is None or cand is None:
            reasons.append(f"{suite_id}: missing audit result")
            suites_report[suite_id] = {"ok": False, "missing": True}
            continue

        mean_delta_diff = cand.mean_abs_delta - base.mean_abs_delta
        flip_rate_diff = cand.flip_rate - base.flip_rate
        suite_reasons: list[str] = []

        if mean_delta_diff > drift_tol:
            suite_reasons.append(
                f"{suite_id}: mean_abs_delta regression {mean_delta_diff:.6f} > tol={drift_tol:.6f}"
            )
        if flip_rate_diff > flip_tol:
            suite_reasons.append(
                f"{suite_id}: flip_rate regression {flip_rate_diff:.6f} > tol={flip_tol:.6f}"
            )
        if cand.mean_abs_delta > max_mean_abs_delta:
            suite_reasons.append(
                f"{suite_id}: mean_abs_delta {cand.mean_abs_delta:.6f} > floor={max_mean_abs_delta:.6f}"
            )
        if cand.flip_rate > max_flip_rate:
            suite_reasons.append(
                f"{suite_id}: flip_rate {cand.flip_rate:.6f} > floor={max_flip_rate:.6f}"
            )

        reasons.extend(suite_reasons)
        suites_report[suite_id] = {
            "ok": len(suite_reasons) == 0,
            "mean_abs_delta_diff": float(mean_delta_diff),
            "flip_rate_diff": float(flip_rate_diff),
            "candidate_mean_abs_delta": float(cand.mean_abs_delta),
            "candidate_flip_rate": float(cand.flip_rate),
            "reasons": suite_reasons,
        }

    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "suites": suites_report,
    }


__all__ = [
    "PerturbationSuiteResult",
    "check_perturbation_gates",
    "depermute_probabilities",
    "run_perturbation_audits",
    "run_ss09_audit",
    "run_ss10_audit",
    "run_ss11_audit",
    "ss09_paraphrase_variants",
    "ss10_permute_labels",
    "ss11_distractor_variants",
]
