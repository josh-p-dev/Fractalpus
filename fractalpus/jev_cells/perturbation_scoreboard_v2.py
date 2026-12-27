"""SS-09 / SS-10 / SS-11 Perturbation Gate & 1-Page Legible Net Scoreboard v2.

Pure Python 3.10+ stdlib module composing:
- ``fractalpus.eval.consequential_perturbation`` (counterfactual suite,
  7-Noul Flattening Realm, canonical semantic digest, SS-31 credit).
- ``fractalpus.eval.perturbation_sweep`` (AST intelligent-gate discovery,
  pack perturbation contract, repo-wide sweep).
- ``fractalpus.jev_cells.craft_advisor`` (cyclic Choice permutation/reduction,
  honest Jev 1.16.0 cost estimation, 9-mode jaggedness lint, Law 4
  three-outcome band reduction).
- Canonical ``DecisionContractV1`` / ``DecisionEffectV1`` telemetry payloads.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.eval.consequential_perturbation import (
    canonical_semantic_state_digest,
    evaluate_flattening_realm,
    run_perturbation_suite,
    score_intervention_outcome,
)
from fractalpus.eval.perturbation_sweep import (
    discover_intelligent_gates,
    evaluate_pack_perturbation_contract,
    run_repo_perturbation_sweep,
)
from fractalpus.jev_cells.craft_advisor import (
    DEFAULT_ACT_THRESHOLD,
    DEFAULT_HOLD_THRESHOLD,
    DEFAULT_MIN_CHOICE_MARGIN,
    JEV_1_16_MODEL,
    classify_jev_answers_three_outcome,
    estimate_jev116_cost_breakdown,
    estimate_jev116_cost_usd,
    lint_jev_pack,
    permute_choice_options,
    reduce_permuted_choice,
    reduce_three_outcome_band,
)

ORGAN_ID = "fractalpus.jev_cells.perturbation_scoreboard_v2"
SCHEMA_VERSION = "LegibleNetScoreboardV2"
THREE_OUTCOMES: tuple[str, str, str] = ("act", "escalate", "hold")
DEFAULT_PROB_DRIFT_TOLERANCE = 0.08
DEFAULT_CONSUMER_ID = "fractalpus.cli.perturbation"

_ENV_SECRET_NAMES: tuple[str, ...] = (
    "JEV_API_KEY",
    "TYPESAFE_API_KEY",
    "FRACTALPUS_JEV_API_KEY",
    "OPENROUTER_API_KEY",
)

_WIN_USER_PATH_RE = re.compile(r"(?i)[A-Z]:[\\/]+Users[\\/]+[^\\/\s\"'&;,]+")
_POSIX_USER_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s\"'&;,]+")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]+=*")
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_\-]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9\-]{10,})\b"
)

_COSMETIC_BOOL_MARKERS: tuple[str, ...] = (
    "always_pass",
    "rubber_stamp",
    "cosmetic",
    "passthrough",
)
_COSMETIC_VALUE_MARKERS: tuple[str, ...] = ("fixed_outcome", "force_outcome")
_COSMETIC_DECISION_MODES: frozenset[str] = frozenset(
    {"always_pass", "pass_through", "rubber_stamp", "cosmetic"}
)
_OUTCOME_LIST_KEYS: tuple[str, ...] = (
    "outcomes",
    "decisions",
    "allowed_outcomes",
    "expected_outcomes",
)
_VALID_FORMATS: frozenset[str] = frozenset({"markdown", "text", "json"})

__all__ = [
    "ORGAN_ID",
    "SCHEMA_VERSION",
    "THREE_OUTCOMES",
    "DEFAULT_PROB_DRIFT_TOLERANCE",
    "DEFAULT_CONSUMER_ID",
    "scrub_sensitive_text",
    "scrub_sensitive_obj",
    "audit_ss09_polarity_flip",
    "audit_ss10_choice_permutation",
    "audit_ss11_three_outcome_and_credit",
    "build_decision_events",
    "audit_pack_ss09_11",
    "audit_repo_ss09_11",
    "format_one_line_summary",
    "render_scoreboard",
    "discover_intelligent_gates",
    "evaluate_pack_perturbation_contract",
    "reduce_three_outcome_band",
]


def _collect_env_secrets() -> tuple[str, ...]:
    secrets: list[str] = []
    for name in _ENV_SECRET_NAMES:
        val = os.environ.get(name, "").strip()
        if len(val) >= 6:
            secrets.append(val)
    return tuple(secrets)


def scrub_sensitive_text(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Redact user-home paths, bearer tokens, secret prefixes, and env secrets."""
    cleaned = str(text)
    for secret in (*_collect_env_secrets(), *extra_secrets):
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _WIN_USER_PATH_RE.sub("<USER_HOME>", cleaned)
    cleaned = _POSIX_USER_PATH_RE.sub("<USER_HOME>", cleaned)
    return cleaned


def scrub_sensitive_obj(obj: Any, *, extra_secrets: Sequence[str] = ()) -> Any:
    """Recursively scrub strings in nested mappings and sequences without mutating input."""
    if isinstance(obj, str):
        return scrub_sensitive_text(obj, extra_secrets=extra_secrets)
    if isinstance(obj, Mapping):
        return {
            scrub_sensitive_text(str(k), extra_secrets=extra_secrets): scrub_sensitive_obj(
                v, extra_secrets=extra_secrets
            )
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [scrub_sensitive_obj(item, extra_secrets=extra_secrets) for item in obj]
    return obj


def _require_mapping(pack: Any) -> Mapping[str, Any]:
    if not isinstance(pack, Mapping):
        raise ValueError(f"pack must be a mapping, got {type(pack).__name__}")
    return pack


def _extract_questions(pack: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    questions = pack.get("questions")
    if isinstance(questions, Mapping):
        return [
            (str(qid), qspec)
            for qid, qspec in questions.items()
            if isinstance(qspec, Mapping)
        ]
    if isinstance(questions, Sequence) and not isinstance(questions, (str, bytes)):
        out: list[tuple[str, Mapping[str, Any]]] = []
        for idx, item in enumerate(questions):
            if isinstance(item, Mapping):
                qid = str(item.get("id") or item.get("name") or f"q{idx}")
                out.append((qid, item))
        return out
    return []


def _extract_outcome(result: Mapping[str, Any]) -> str:
    for key in ("outcome", "decision", "action"):
        val = result.get(key)
        if val is not None and str(val).strip():
            return str(val).strip().lower()
    return "missing_outcome"


def _detect_cosmetic_markers(pack: Mapping[str, Any]) -> list[str]:
    markers: list[str] = []
    for key in _COSMETIC_BOOL_MARKERS:
        if pack.get(key):
            markers.append(f"cosmetic_marker:{key}")
    for key in _COSMETIC_VALUE_MARKERS:
        val = pack.get(key)
        if val is not None and (not isinstance(val, str) or val.strip()):
            if val is not False:
                markers.append(f"cosmetic_marker:{key}")
    mode = str(pack.get("decision_mode") or "").strip().lower()
    if mode in _COSMETIC_DECISION_MODES:
        markers.append(f"cosmetic_decision_mode:{mode}")
    return markers


def _default_ss09_subject(payload: Any, judge_fn: Any) -> dict[str, Any]:
    """Fail-closed default pack adapter for SS-09 polarity-flip audits."""
    if not isinstance(payload, Mapping) or not _extract_questions(payload):
        return {"outcome": "escalate", "reason": "pack_missing_questions"}

    cosmetic_markers = _detect_cosmetic_markers(payload)
    if cosmetic_markers:
        # Reflect cosmetic rubber-stamp / pass-through behavior so perturbation suite flags it.
        return {"outcome": "act", "reason": cosmetic_markers[0]}

    if judge_fn is None:
        return {"outcome": "escalate", "reason": "no_judge"}

    try:
        verdict_obj = judge_fn(payload)
    except Exception as exc:  # noqa: BLE001
        return {"outcome": "escalate", "reason": f"judge_unavailable:{type(exc).__name__}"}

    if not isinstance(verdict_obj, Mapping):
        return {"outcome": "escalate", "reason": "invalid_judge_output"}

    if (
        verdict_obj.get("contradictory")
        or verdict_obj.get("evidence_missing")
        or verdict_obj.get("missing_evidence")
    ):
        return {"outcome": "hold", "reason": "contradictory_or_missing_evidence"}

    raw_verdict = str(verdict_obj.get("verdict") or "").strip().lower()
    if raw_verdict in {"proceed", "pass", "ok", "clear", "affirm", "act"}:
        return {"outcome": "act", "reason": "judge_affirmed"}
    if raw_verdict in {"hold", "reject", "fail", "block", "violation", "contradictory", "conflict"}:
        return {"outcome": "hold", "reason": f"judge_rejected:{raw_verdict}"}
    return {"outcome": "escalate", "reason": f"judge_uncertain:{raw_verdict or 'empty'}"}


def _contradictory_judge(_payload: Any) -> dict[str, Any]:
    return {
        "verdict": "contradictory",
        "covers_goal": None,
        "missing_safety_gate": True,
        "contradictory": True,
        "evidence_missing": True,
        "confidence": 0.25,
    }


def _state_digest(pack: Mapping[str, Any]) -> str:
    raw_state = pack.get("state")
    state = dict(raw_state) if isinstance(raw_state, Mapping) else {}
    return canonical_semantic_state_digest(state)


def audit_ss09_polarity_flip(
    pack: Mapping[str, Any],
    *,
    subject_fn: Any = None,
) -> dict[str, Any]:
    """Audit SS-09 polarity-flip consequentiality and fail closed on cosmetic gates."""
    _require_mapping(pack)
    effective_subject = subject_fn if subject_fn is not None else _default_ss09_subject

    pert_report = run_perturbation_suite(effective_subject, copy.deepcopy(dict(pack)))
    scenario_outcomes = {
        name: res.outcome for name, res in pert_report.scenario_results.items()
    }
    violations: list[str] = list(pert_report.violations)

    if subject_fn is None:
        if not _extract_questions(pack) and "missing_or_empty_questions" not in violations:
            violations.append("missing_or_empty_questions")
        for marker in _detect_cosmetic_markers(pack):
            if marker not in violations:
                violations.append(marker)

    # Contradictory / missing-evidence polarity-flip probe.
    try:
        contra_raw = effective_subject(copy.deepcopy(dict(pack)), _contradictory_judge)
        if not isinstance(contra_raw, Mapping):
            raise TypeError(
                f"subject_fn must return a mapping, got {type(contra_raw).__name__}"
            )
        contradictory_outcome = _extract_outcome(contra_raw)
    except Exception as exc:  # noqa: BLE001
        contradictory_outcome = f"error:{type(exc).__name__}"

    affirm_outcome = scenario_outcomes.get("affirm")
    if affirm_outcome is not None and contradictory_outcome == affirm_outcome:
        if "contradictory_silently_passed_as_affirm" not in violations:
            violations.append("contradictory_silently_passed_as_affirm")

    distinct_outcomes = list(
        dict.fromkeys([*pert_report.distinct_outcomes, contradictory_outcome])
    )
    cosmetic_detected = (not pert_report.consequential) or bool(violations)
    passed = not cosmetic_detected

    return {
        "check": "SS-09",
        "passed": passed,
        "consequential": passed,
        "cosmetic_intelligence_detected": cosmetic_detected,
        "distinct_outcomes": distinct_outcomes,
        "scenario_outcomes": scenario_outcomes,
        "contradictory_outcome": contradictory_outcome,
        "violations": violations,
        "report": pert_report.to_dict(),
        "semantic_state_digest": _state_digest(pack),
    }


def _compute_max_prob_drift(responses: Sequence[Mapping[str, Any]]) -> float:
    probs_by_opt: dict[str, list[float]] = {}
    for resp in responses:
        probs = resp.get("probabilities")
        if not isinstance(probs, Mapping):
            continue
        for opt, p in probs.items():
            if isinstance(p, bool) or not isinstance(p, (int, float)):
                continue
            fv = float(p)
            if math.isfinite(fv):
                probs_by_opt.setdefault(str(opt), []).append(fv)
    if not probs_by_opt:
        return 0.0
    return round(
        max(max(vals) - min(vals) for vals in probs_by_opt.values() if vals),
        6,
    )


def _resolve_choice_responses(
    qid: str,
    qspec: Mapping[str, Any],
    pack: Mapping[str, Any],
    variants: Sequence[Mapping[str, Any]],
    *,
    choice_responses_by_qid: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    choice_eval_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
) -> Sequence[Mapping[str, Any]] | None:
    if choice_responses_by_qid is not None and qid in choice_responses_by_qid:
        return choice_responses_by_qid[qid]
    if choice_eval_fn is not None:
        return [choice_eval_fn(copy.deepcopy(dict(v))) for v in variants]
    q_resps = qspec.get("permutation_responses")
    if isinstance(q_resps, Sequence) and not isinstance(q_resps, (str, bytes)):
        return q_resps
    pack_resps = pack.get("permutation_responses")
    if isinstance(pack_resps, Mapping) and qid in pack_resps:
        cand = pack_resps[qid]
        if isinstance(cand, Sequence) and not isinstance(cand, (str, bytes)):
            return cand
    return None


def _build_invariant_synthetic_responses(
    orders: Sequence[tuple[str, ...]],
) -> list[dict[str, Any]]:
    if not orders or not orders[0]:
        return []
    canonical_opts = orders[0]
    n = len(canonical_opts)
    if n == 1:
        base_probs = {canonical_opts[0]: 1.0}
    else:
        top_p = 0.6
        rem_p = round((1.0 - top_p) / (n - 1), 6)
        base_probs = {
            opt: (top_p if idx == 0 else rem_p)
            for idx, opt in enumerate(canonical_opts)
        }
    winner = canonical_opts[0]
    return [
        {"choice": winner, "probabilities": dict(base_probs)}
        for _ in orders
    ]


def audit_ss10_choice_permutation(
    pack: Mapping[str, Any],
    *,
    choice_responses_by_qid: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    choice_eval_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    prob_drift_tolerance: float = DEFAULT_PROB_DRIFT_TOLERANCE,
) -> dict[str, Any]:
    """Audit SS-10 cyclic Choice option permutation and probability-drift invariance."""
    _require_mapping(pack)
    if isinstance(prob_drift_tolerance, bool) or not isinstance(prob_drift_tolerance, (int, float)):
        raise ValueError("prob_drift_tolerance must be a non-negative finite number")
    tol = float(prob_drift_tolerance)
    if not math.isfinite(tol) or tol < 0.0:
        raise ValueError("prob_drift_tolerance must be a non-negative finite number")

    choice_questions = [
        (qid, qspec)
        for qid, qspec in _extract_questions(pack)
        if str(qspec.get("wire_type") or qspec.get("type") or "").strip().lower() == "choice"
    ]
    if not choice_questions:
        return {
            "check": "SS-10",
            "applicable": False,
            "passed": True,
            "order_biased": False,
            "prob_drift_tolerance": tol,
            "questions": {},
            "violations": [],
        }

    per_q: dict[str, dict[str, Any]] = {}
    all_violations: list[str] = []

    for qid, qspec in choice_questions:
        q_violations: list[str] = []
        try:
            variants = permute_choice_options(qspec)
        except Exception as exc:  # noqa: BLE001
            q_violations.append(f"invalid_choice_spec:{type(exc).__name__}")
            per_q[qid] = {
                "passed": False,
                "order_biased": False,
                "mode": "invalid_spec",
                "option_count": 0,
                "distinct_orders": 0,
                "winner_changed": False,
                "max_prob_drift": 0.0,
                "drift_exceeded": False,
                "debiased_choice": None,
                "mean_probabilities": {},
                "reduced": None,
                "violations": q_violations,
            }
            all_violations.extend(f"{qid}:{v}" for v in q_violations)
            continue

        orders = [
            tuple(str(opt) for opt in v.get("_permutation_meta", {}).get("option_order", ()))
            for v in variants
        ]
        option_count = len(orders[0]) if orders else 0
        distinct_orders = len(set(orders))

        try:
            responses = _resolve_choice_responses(
                qid,
                qspec,
                pack,
                variants,
                choice_responses_by_qid=choice_responses_by_qid,
                choice_eval_fn=choice_eval_fn,
            )
        except Exception as exc:  # noqa: BLE001
            q_violations.append(f"choice_eval_error:{type(exc).__name__}")
            per_q[qid] = {
                "passed": False,
                "order_biased": False,
                "mode": "eval_error",
                "option_count": option_count,
                "distinct_orders": distinct_orders,
                "winner_changed": False,
                "max_prob_drift": 0.0,
                "drift_exceeded": False,
                "debiased_choice": None,
                "mean_probabilities": {},
                "reduced": None,
                "violations": q_violations,
            }
            all_violations.extend(f"{qid}:{v}" for v in q_violations)
            continue

        if responses is not None:
            mode = "responses"
            try:
                reduced = reduce_permuted_choice(responses)
            except Exception as exc:  # noqa: BLE001
                q_violations.append(f"invalid_permutation_responses:{type(exc).__name__}")
                per_q[qid] = {
                    "passed": False,
                    "order_biased": False,
                    "mode": mode,
                    "option_count": option_count,
                    "distinct_orders": distinct_orders,
                    "winner_changed": False,
                    "max_prob_drift": 0.0,
                    "drift_exceeded": False,
                    "debiased_choice": None,
                    "mean_probabilities": {},
                    "reduced": None,
                    "violations": q_violations,
                }
                all_violations.extend(f"{qid}:{v}" for v in q_violations)
                continue

            winner_changed = bool(reduced.get("order_sensitive"))
            max_prob_drift = _compute_max_prob_drift(responses)
            drift_exceeded = max_prob_drift > tol

            if option_count < 1 or distinct_orders < option_count or len(responses) < option_count:
                q_violations.append("incomplete_cyclic_rotation")
            if winner_changed:
                q_violations.append("choice_winner_changed_under_permutation")
            if drift_exceeded:
                q_violations.append("choice_prob_drift_exceeded")

            order_biased = bool(winner_changed or drift_exceeded)
            per_q[qid] = {
                "passed": not q_violations,
                "order_biased": order_biased,
                "mode": mode,
                "option_count": option_count,
                "distinct_orders": distinct_orders,
                "winner_changed": winner_changed,
                "max_prob_drift": max_prob_drift,
                "drift_exceeded": drift_exceeded,
                "debiased_choice": reduced.get("choice"),
                "mean_probabilities": dict(reduced.get("mean_probabilities") or {}),
                "reduced": reduced,
                "violations": q_violations,
            }
        else:
            if qspec.get("order_biased"):
                q_violations.append("declared_order_biased")
                per_q[qid] = {
                    "passed": False,
                    "order_biased": True,
                    "mode": "declared_order_biased",
                    "option_count": option_count,
                    "distinct_orders": distinct_orders,
                    "winner_changed": False,
                    "max_prob_drift": 0.0,
                    "drift_exceeded": False,
                    "debiased_choice": None,
                    "mean_probabilities": {},
                    "reduced": None,
                    "violations": q_violations,
                }
            else:
                mode = "structural_probe"
                synthetic = _build_invariant_synthetic_responses(orders)
                reduced = reduce_permuted_choice(synthetic)
                max_prob_drift = _compute_max_prob_drift(synthetic)
                winner_changed = bool(reduced.get("order_sensitive"))
                drift_exceeded = max_prob_drift > tol

                if (
                    option_count < 1
                    or distinct_orders != option_count
                    or reduced.get("view_count") != option_count
                ):
                    q_violations.append("incomplete_cyclic_rotation")
                if option_count >= 3 and not (
                    qspec.get("permuted") or qspec.get("order_invariant")
                ):
                    q_violations.append("unpermuted_multi_option_choice")

                order_biased = bool(
                    winner_changed
                    or drift_exceeded
                    or "unpermuted_multi_option_choice" in q_violations
                )
                per_q[qid] = {
                    "passed": not q_violations,
                    "order_biased": order_biased,
                    "mode": mode,
                    "option_count": option_count,
                    "distinct_orders": distinct_orders,
                    "winner_changed": winner_changed,
                    "max_prob_drift": max_prob_drift,
                    "drift_exceeded": drift_exceeded,
                    "debiased_choice": reduced.get("choice"),
                    "mean_probabilities": dict(reduced.get("mean_probabilities") or {}),
                    "reduced": reduced,
                    "violations": q_violations,
                }

        all_violations.extend(f"{qid}:{v}" for v in q_violations)

    passed = all(info["passed"] for info in per_q.values())
    order_biased = any(info["order_biased"] for info in per_q.values())
    return {
        "check": "SS-10",
        "applicable": True,
        "passed": passed,
        "order_biased": order_biased,
        "prob_drift_tolerance": tol,
        "questions": per_q,
        "violations": all_violations,
    }


def _is_half_cutoff(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fv = float(value)
    return math.isfinite(fv) and fv == 0.5


def _parse_threshold(value: Any, default: float, label: str, violations: list[str]) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        violations.append(f"invalid_{label}")
        return default
    fv = float(value)
    if not math.isfinite(fv) or fv < 0.0 or fv > 1.0:
        violations.append(f"out_of_range_{label}")
        return fv
    return fv


def audit_ss11_three_outcome_and_credit(
    pack: Mapping[str, Any],
    *,
    answers: Mapping[str, Any] | None = None,
    interventions: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Audit SS-11 non-degenerate Law 4 three-outcome band and SS-31 credit."""
    _require_mapping(pack)
    violations: list[str] = []

    raw_act = pack.get("act_threshold")
    raw_hold = pack.get("hold_threshold")
    act_threshold = _parse_threshold(raw_act, DEFAULT_ACT_THRESHOLD, "act_threshold", violations)
    hold_threshold = _parse_threshold(raw_hold, DEFAULT_HOLD_THRESHOLD, "hold_threshold", violations)
    min_margin_raw = pack.get("min_margin")
    min_margin = (
        DEFAULT_MIN_CHOICE_MARGIN
        if min_margin_raw is None
        else _parse_threshold(min_margin_raw, DEFAULT_MIN_CHOICE_MARGIN, "min_margin", violations)
    )

    if _is_half_cutoff(pack.get("threshold")):
        violations.append("blind_half_threshold_cutoff")
    if _is_half_cutoff(pack.get("cutoff")):
        violations.append("blind_half_cutoff")
    if pack.get("binary_cutoff"):
        violations.append("binary_cutoff_declared")
    if _is_half_cutoff(raw_act) and _is_half_cutoff(raw_hold):
        violations.append("blind_half_act_hold_cutoff")

    if math.isfinite(act_threshold) and math.isfinite(hold_threshold):
        if act_threshold == hold_threshold:
            violations.append("degenerate_equal_thresholds")
        elif act_threshold < hold_threshold:
            violations.append("inverted_thresholds")
        uncertainty_band_width = round(act_threshold - hold_threshold, 6)
    else:
        uncertainty_band_width = 0.0

    if uncertainty_band_width <= 0.0 and "non_positive_uncertainty_band" not in violations:
        violations.append("non_positive_uncertainty_band")

    declared_outcomes: list[str] = list(THREE_OUTCOMES)
    for key in _OUTCOME_LIST_KEYS:
        raw_outcomes = pack.get(key)
        if raw_outcomes is None:
            continue
        if isinstance(raw_outcomes, (list, tuple, set, frozenset)):
            declared_outcomes = [str(item).strip().lower() for item in raw_outcomes]
            missing = [o for o in THREE_OUTCOMES if o not in set(declared_outcomes)]
            if len(set(declared_outcomes)) < 3:
                violations.append("degenerate_two_outcome_gate")
            if missing:
                violations.append(f"missing_three_outcome_labels:{','.join(missing)}")
            break

    if pack.get("degenerate_two_outcome"):
        violations.append("degenerate_two_outcome_declared")

    non_degenerate = not any(
        v.startswith(
            (
                "blind_half_",
                "binary_cutoff_",
                "degenerate_",
                "inverted_thresholds",
                "non_positive_uncertainty_band",
                "missing_three_outcome_labels:",
            )
        )
        for v in violations
    )

    flattening_realm: dict[str, Any] | None = None
    if isinstance(pack.get("flattening_verdicts"), Mapping):
        flattening_realm = evaluate_flattening_realm(pack["flattening_verdicts"]).to_dict()
    elif isinstance(pack.get("noul_verdicts"), Mapping):
        flattening_realm = evaluate_flattening_realm(pack["noul_verdicts"]).to_dict()

    decision_distribution: dict[str, int] = {outcome: 0 for outcome in THREE_OUTCOMES}
    per_question_decisions: dict[str, dict[str, Any]] = {}
    effective_answers = answers if answers is not None else pack.get("answers")
    if isinstance(effective_answers, Mapping) and effective_answers:
        questions_map = {qid: qspec for qid, qspec in _extract_questions(pack)}
        try:
            classified = classify_jev_answers_three_outcome(
                effective_answers,
                questions_map,
                act_threshold=act_threshold,
                hold_threshold=hold_threshold,
                min_margin=min_margin,
            )
            per_question_decisions = classified["per_question"]
            for entry in per_question_decisions.values():
                outcome = str(entry.get("outcome") or "escalate")
                decision_distribution[outcome] = decision_distribution.get(outcome, 0) + 1
        except ValueError as exc:
            violations.append(f"three_outcome_classification_error:{exc}")

    # SS-31 intervention-aware credit
    effective_interventions = (
        interventions if interventions is not None else pack.get("interventions")
    )
    credits: list[dict[str, Any]] = []
    prevented_failures = 0
    false_positives_penalized = 0
    false_negatives_penalized = 0
    if isinstance(effective_interventions, Sequence) and not isinstance(
        effective_interventions, (str, bytes)
    ):
        for idx, item in enumerate(effective_interventions):
            if not isinstance(item, Mapping):
                violations.append(f"invalid_intervention_entry:{idx}")
                continue
            try:
                credit = score_intervention_outcome(
                    float(item["predicted_risk"]),
                    bool(item["intervention_taken"]),
                    str(item["final_outcome"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                violations.append(f"invalid_intervention_entry:{idx}:{type(exc).__name__}")
                continue
            credits.append(credit)
            credit_class = credit["credit_class"]
            if credit_class == "prevented_failure_positive_intervention":
                prevented_failures += 1
            elif credit_class == "false_positive_no_intervention":
                false_positives_penalized += 1
            elif credit_class == "false_negative_missed_risk":
                false_negatives_penalized += 1

    ss31_credit = {
        "total_interventions": len(credits),
        "prevented_failures": prevented_failures,
        "false_positives_penalized": false_positives_penalized,
        "false_negatives_penalized": false_negatives_penalized,
        "credits": credits,
    }

    return {
        "check": "SS-11",
        "passed": len(violations) == 0,
        "non_degenerate": non_degenerate,
        "blind_half_cutoff_rejected": True,
        "declared_outcomes": declared_outcomes,
        "act_threshold": act_threshold,
        "hold_threshold": hold_threshold,
        "uncertainty_band_width": uncertainty_band_width,
        "decision_distribution": decision_distribution,
        "per_question_decisions": per_question_decisions,
        "flattening_realm": flattening_realm,
        "ss31_credit": ss31_credit,
        "violations": violations,
    }


def build_decision_events(
    *,
    producer_id: str = ORGAN_ID,
    consumer_id: str = DEFAULT_CONSUMER_ID,
    activation_mechanism: str = "cli:fractalpus perturbation",
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool,
    crashed: bool = False,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Build canonical DecisionContractV1 and DecisionEffectV1 telemetry payloads."""
    changed = bool(effective and not crashed)
    clean_producer = scrub_sensitive_text(str(producer_id))
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": clean_producer,
        "identified_consumer": scrub_sensitive_text(str(consumer_id)),
        "activation_mechanism": scrub_sensitive_text(str(activation_mechanism)),
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": clean_producer,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": str(provenance),
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": changed,
            "before": scrub_sensitive_text(str(before)),
            "after": scrub_sensitive_text(str(after)),
            "receipt_id": scrub_sensitive_text(str(receipt_id)),
        },
    }
    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def _estimate_pack_input_tokens(pack: Mapping[str, Any]) -> int:
    serialized = json.dumps(pack, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return max(0, (len(serialized) + 3) // 4)


def _extract_probs_from_ss10(ss10_q: Mapping[str, Any] | None) -> dict[str, float]:
    if not (ss10_q and isinstance(ss10_q.get("mean_probabilities"), Mapping)):
        return {}
    return {
        str(k): round(float(v), 6)
        for k, v in ss10_q["mean_probabilities"].items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }


def _extract_question_probabilities(
    qid: str,
    ss10_q: Mapping[str, Any] | None,
    effective_answers: Mapping[str, Any] | None,
) -> dict[str, float]:
    # Only prefer SS-10 mean_probabilities over real answers when derived from
    # actual permutation responses (never let structural_probe synthetic values
    # shadow real answer probabilities).
    if ss10_q and ss10_q.get("mode") == "responses":
        resp_probs = _extract_probs_from_ss10(ss10_q)
        if resp_probs:
            return resp_probs
    if isinstance(effective_answers, Mapping) and qid in effective_answers:
        raw = effective_answers[qid]
        if isinstance(raw, Mapping):
            probs = raw.get("probabilities")
            if isinstance(probs, Mapping):
                extracted = {
                    str(k): round(float(v), 6)
                    for k, v in probs.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
                if extracted:
                    return extracted
            for key in ("probability", "noul", "confidence"):
                val = raw.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    fv = round(float(val), 6)
                    return {"true": fv, "false": round(max(0.0, min(1.0, 1.0 - fv)), 6)}
            if "expected_score" in raw or "score" in raw:
                val = raw.get("expected_score", raw.get("score"))
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    return {"score": round(float(val), 6)}
        elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
            fv = round(float(raw), 6)
            if 0.0 <= fv <= 1.0:
                return {"true": fv, "false": round(max(0.0, min(1.0, 1.0 - fv)), 6)}
            return {"score": fv}
    return _extract_probs_from_ss10(ss10_q)


def _build_cost_summary(
    pack: Mapping[str, Any],
    *,
    input_tokens: int | None,
    cost_by_purpose: Mapping[str, int] | None,
    now_utc: str | None,
) -> dict[str, Any]:
    if cost_by_purpose is not None:
        purpose_tokens = {
            str(purpose): max(0, int(toks))
            for purpose, toks in cost_by_purpose.items()
        }
        total_tokens = (
            max(0, int(input_tokens))
            if input_tokens is not None
            else sum(purpose_tokens.values())
        )
    else:
        total_tokens = (
            max(0, int(input_tokens))
            if input_tokens is not None
            else _estimate_pack_input_tokens(pack)
        )
        purpose_tokens = {"perturbation_audit": total_tokens}

    breakdown = estimate_jev116_cost_breakdown(total_tokens, now_utc=now_utc)
    by_purpose: dict[str, dict[str, Any]] = {}
    for purpose, toks in sorted(purpose_tokens.items()):
        by_purpose[purpose] = {
            "input_tokens": toks,
            "estimated_usd": estimate_jev116_cost_usd(toks, now_utc=now_utc),
            "output_usd": 0.0,
        }
    return {
        **breakdown,
        "output_usd": 0.0,
        "by_purpose": by_purpose,
    }


def format_one_line_summary(report: Mapping[str, Any]) -> str:
    """Format a concise scrubbed 1-line summary of a LegibleNetScoreboardV2 report."""
    passed_lbl = "PASS" if report.get("passed") else "FAIL"
    ss09_ok = "PASS" if (report.get("ss09") or {}).get("passed") else "FAIL"
    ss10_ok = "PASS" if (report.get("ss10") or {}).get("passed") else "FAIL"
    ss11_ok = "PASS" if (report.get("ss11") or {}).get("passed") else "FAIL"
    credit = report.get("ss31_credit") or {}
    total_int = int(credit.get("total_interventions", 0))
    prev = int(credit.get("prevented_failures", 0))
    q_count = len(report.get("questions") or [])
    changed = bool(report.get("decision_changed"))
    cost = report.get("cost") or {}
    est_usd = float(cost.get("estimated_usd", 0.0))
    tier = str(cost.get("tier") or "unknown")
    v_count = len(report.get("violations") or [])
    line = (
        f"{SCHEMA_VERSION} {passed_lbl} | "
        f"SS-09={ss09_ok} SS-10={ss10_ok} SS-11={ss11_ok} | "
        f"SS-31={total_int}(prev={prev}) | Q={q_count} | "
        f"changed={changed} | cost=${est_usd:.6f} ({tier}, out=$0) | "
        f"violations={v_count}"
    )
    return scrub_sensitive_text(line)


def audit_pack_ss09_11(
    pack: Mapping[str, Any],
    *,
    subject_fn: Any = None,
    choice_responses_by_qid: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    choice_eval_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    answers: Mapping[str, Any] | None = None,
    interventions: Sequence[Mapping[str, Any]] | None = None,
    prob_drift_tolerance: float = DEFAULT_PROB_DRIFT_TOLERANCE,
    input_tokens: int | None = None,
    cost_by_purpose: Mapping[str, int] | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Run full SS-09/10/11 audit on a pack and return a LegibleNetScoreboardV2 report."""
    _require_mapping(pack)
    effective_answers = answers if answers is not None else pack.get("answers")
    if effective_answers is not None and not isinstance(effective_answers, Mapping):
        effective_answers = None

    ss09 = audit_ss09_polarity_flip(pack, subject_fn=subject_fn)
    ss10 = audit_ss10_choice_permutation(
        pack,
        choice_responses_by_qid=choice_responses_by_qid,
        choice_eval_fn=choice_eval_fn,
        prob_drift_tolerance=prob_drift_tolerance,
    )
    ss11 = audit_ss11_three_outcome_and_credit(
        pack,
        answers=effective_answers,
        interventions=interventions,
    )
    jaggedness_lint = lint_jev_pack(pack)
    cost = _build_cost_summary(
        pack,
        input_tokens=input_tokens,
        cost_by_purpose=cost_by_purpose,
        now_utc=now_utc,
    )

    questions_list: list[dict[str, Any]] = []
    for qid, qspec in _extract_questions(pack):
        wire_type = str(qspec.get("wire_type") or qspec.get("type") or "unknown").strip().lower()
        ss10_q = ss10["questions"].get(qid)
        ss11_q = ss11["per_question_decisions"].get(qid)
        probs = _extract_question_probabilities(qid, ss10_q, effective_answers)
        if ss11_q and ss11_q.get("outcome"):
            decision = str(ss11_q["outcome"])
        elif ss10_q and ss10_q.get("debiased_choice"):
            decision = str(ss10_q["debiased_choice"])
        else:
            decision = "unscored"
        questions_list.append(
            {
                "id": qid,
                "wire_type": wire_type,
                "probabilities": probs,
                "decision": decision,
                "ss09_passed": bool(ss09["passed"]),
                "ss10_passed": bool(ss10_q["passed"]) if ss10_q is not None else True,
                "ss11_passed": bool(ss11["passed"]),
                "decision_changed": bool(
                    ss10_q.get("winner_changed", False) if ss10_q is not None else False
                ),
            }
        )

    passed = bool(ss09["passed"] and ss10["passed"] and ss11["passed"])
    non_error_outcomes = {
        str(o) for o in ss09["distinct_outcomes"] if not str(o).startswith("error:")
    }
    decision_changed = bool(
        len(non_error_outcomes) > 1
        or any(bool(q.get("winner_changed")) for q in ss10["questions"].values())
    )
    violations: list[str] = [
        *(f"SS-09:{v}" for v in ss09["violations"]),
        *(f"SS-10:{v}" for v in ss10["violations"]),
        *(f"SS-11:{v}" for v in ss11["violations"]),
    ]
    digest = str(ss09["semantic_state_digest"])
    receipt_id = f"wn2-04-{digest[:12]}"
    events = build_decision_events(
        producer_id=ORGAN_ID,
        consumer_id=DEFAULT_CONSUMER_ID,
        activation_mechanism="cli:fractalpus perturbation",
        before=f"unaudited:{len(questions_list)}q",
        after=(
            f"passed={passed},ss09={ss09['passed']},"
            f"ss10={ss10['passed']},ss11={ss11['passed']}"
        ),
        receipt_id=receipt_id,
        effective=passed,
        crashed=False,
        provenance="live_execution",
    )

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "model": JEV_1_16_MODEL,
        "passed": passed,
        "decision_changed": decision_changed,
        "summary_line": "",
        "ss09": ss09,
        "ss10": ss10,
        "ss11": ss11,
        "ss31_credit": ss11["ss31_credit"],
        "jaggedness_lint": jaggedness_lint,
        "questions": questions_list,
        "cost": cost,
        "decision_contract": events["decision_contract"],
        "decision_effect": events["decision_effect"],
        "semantic_state_digest": digest,
        "violations": violations,
    }
    scrubbed: dict[str, Any] = scrub_sensitive_obj(report)
    scrubbed["summary_line"] = format_one_line_summary(scrubbed)
    return scrubbed


def _canonical_repo_probe_pack() -> dict[str, Any]:
    return {
        "model": JEV_1_16_MODEL,
        "state": {
            "artifact_status": "all_checks_passed",
            "summary": "Unit tests and policy checks passed with zero regressions.",
        },
        "act_threshold": DEFAULT_ACT_THRESHOLD,
        "hold_threshold": DEFAULT_HOLD_THRESHOLD,
        "outcomes": list(THREE_OUTCOMES),
        "questions": {
            "checks_passed": {
                "type": "noul",
                "instructions": "Does `state.summary` confirm that checks passed with zero regressions?",
                "criteria": {
                    "true": "Yes, checks passed with zero regressions.",
                    "false": "No, checks failed or regressions remain.",
                },
            },
            "action_route": {
                "type": "choice",
                "permuted": True,
                "instructions": "Select the routing action matching `state.artifact_status`.",
                "criteria": {
                    "act": "Proceed with verified change.",
                    "escalate": "Request independent review.",
                    "hold": "Block change pending remediation.",
                },
            },
        },
        "answers": {
            "checks_passed": {"probability": 0.91},
            "action_route": {
                "probabilities": {"act": 0.82, "escalate": 0.12, "hold": 0.06}
            },
        },
        "interventions": [],
    }


def audit_repo_ss09_11(
    repo_root: str | Path,
    *,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Run AST gate discovery sweep plus canonical SS-09/10/11 probe audit."""
    sweep = run_repo_perturbation_sweep(repo_root)
    report = audit_pack_ss09_11(_canonical_repo_probe_pack(), now_utc=now_utc)
    report["repo_sweep"] = {
        "passed": bool(sweep.get("passed")),
        "total_gates": int(sweep.get("total_gates", 0)),
        "by_kind": dict(sweep.get("by_kind") or {}),
        "with_three_outcome_band": int(sweep.get("with_three_outcome_band", 0)),
        "with_choice_permutation": int(sweep.get("with_choice_permutation", 0)),
        "with_volatile_stripping": int(sweep.get("with_volatile_stripping", 0)),
        "violations": list(sweep.get("violations") or []),
    }
    report["probe_pack_kind"] = "synthetic_canonical_probe"
    sweep_violations = [f"REPO:{v}" for v in (sweep.get("violations") or [])]
    report["violations"] = [*report["violations"], *sweep_violations]
    report["passed"] = bool(sweep.get("passed") and report["passed"])

    events = build_decision_events(
        producer_id=ORGAN_ID,
        consumer_id=DEFAULT_CONSUMER_ID,
        activation_mechanism="cli:fractalpus perturbation audit --repo",
        before=f"discovered:{report['repo_sweep']['total_gates']}_gates",
        after=f"passed={report['passed']},total_gates={report['repo_sweep']['total_gates']}",
        receipt_id=f"wn2-04-repo-{report['semantic_state_digest'][:12]}",
        effective=report["passed"],
        crashed=False,
        provenance="live_execution",
    )
    report["decision_contract"] = events["decision_contract"]
    report["decision_effect"] = events["decision_effect"]

    scrubbed: dict[str, Any] = scrub_sensitive_obj(report)
    scrubbed["summary_line"] = format_one_line_summary(scrubbed)
    return scrubbed


def _format_probs(probs: Any) -> str:
    if not isinstance(probs, Mapping) or not probs:
        return "-"
    parts = [
        f"{k}={float(v):.3f}"
        for k, v in probs.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    return ", ".join(parts) if parts else "-"


def render_scoreboard(report: Mapping[str, Any], *, fmt: str = "markdown") -> str:
    """Render a crisp 1-page LegibleNetScoreboardV2 in markdown, text, or json."""
    norm_fmt = str(fmt).strip().lower()
    if norm_fmt not in _VALID_FORMATS:
        raise ValueError(
            f"Unsupported format {fmt!r}; expected one of {sorted(_VALID_FORMATS)}"
        )

    clean = scrub_sensitive_obj(dict(report))
    if norm_fmt == "json":
        return json.dumps(clean, indent=2, ensure_ascii=False)

    summary_line = clean.get("summary_line") or format_one_line_summary(clean)
    ss09 = clean.get("ss09") or {}
    ss10 = clean.get("ss10") or {}
    ss11 = clean.get("ss11") or {}
    credit = clean.get("ss31_credit") or {}
    cost = clean.get("cost") or {}
    contract = clean.get("decision_contract") or {}
    effect = clean.get("decision_effect") or {}
    delta = effect.get("behavioral_delta") or {}
    questions = clean.get("questions") or []
    violations = clean.get("violations") or []
    repo_sweep = clean.get("repo_sweep")

    if norm_fmt == "markdown":
        lines = [
            f"# {SCHEMA_VERSION} — {'PASS' if clean.get('passed') else 'FAIL'}",
            "",
            f"`{summary_line}`",
            "",
            "## Perturbation Checks",
            "",
            "| Check | Verdict | Key Signal |",
            "| :--- | :--- | :--- |",
            (
                f"| SS-09 Polarity Flip | {'PASS' if ss09.get('passed') else 'FAIL'} | "
                f"consequential={ss09.get('consequential')}, "
                f"cosmetic={ss09.get('cosmetic_intelligence_detected')}, "
                f"distinct={len(ss09.get('distinct_outcomes') or [])} |"
            ),
            (
                f"| SS-10 Choice Permutation | {'PASS' if ss10.get('passed') else 'FAIL'} | "
                f"applicable={ss10.get('applicable')}, "
                f"order_biased={ss10.get('order_biased')}, "
                f"tol={ss10.get('prob_drift_tolerance')} |"
            ),
            (
                f"| SS-11 3-Outcome Gate | {'PASS' if ss11.get('passed') else 'FAIL'} | "
                f"non_degenerate={ss11.get('non_degenerate')}, "
                f"band={ss11.get('uncertainty_band_width')}, "
                f"outcomes={ss11.get('declared_outcomes')} |"
            ),
            "",
            "## SS-31 Intervention-Aware Credit",
            "",
            (
                f"- Total interventions: `{credit.get('total_interventions', 0)}` | "
                f"Prevented failures: `{credit.get('prevented_failures', 0)}` | "
                f"FP penalized: `{credit.get('false_positives_penalized', 0)}` | "
                f"FN penalized: `{credit.get('false_negatives_penalized', 0)}`"
            ),
            "",
            "## Questions",
            "",
            "| ID | Wire Type | Probabilities | Decision | SS-09 | SS-10 | SS-11 | Changed |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
        for q in questions:
            lines.append(
                f"| `{q.get('id')}` | `{q.get('wire_type')}` | {_format_probs(q.get('probabilities'))} | "
                f"`{q.get('decision')}` | "
                f"{'PASS' if q.get('ss09_passed') else 'FAIL'} | "
                f"{'PASS' if q.get('ss10_passed') else 'FAIL'} | "
                f"{'PASS' if q.get('ss11_passed') else 'FAIL'} | "
                f"{q.get('decision_changed')} |"
            )
        if not questions:
            lines.append("| _(none)_ | - | - | - | - | - | - | - |")

        lines.extend(
            [
                "",
                "## Jev 1.16.0 Cost by Purpose",
                "",
                (
                    f"- Model: `{cost.get('model', JEV_1_16_MODEL)}` | "
                    f"Tier: `{cost.get('tier', 'unknown')}` | "
                    f"Rate: `${cost.get('rate_usd_per_1m', 0)}/1M` | "
                    f"Output: `$0/1M` | "
                    f"Total: `${float(cost.get('estimated_usd', 0.0)):.6f}`"
                ),
            ]
        )
        for purpose, entry in sorted((cost.get("by_purpose") or {}).items()):
            lines.append(
                f"  - `{purpose}`: `{entry.get('input_tokens', 0)}` in tokens, "
                f"`${float(entry.get('estimated_usd', 0.0)):.6f}`, output `$0`"
            )

        lines.extend(
            [
                "",
                "## Telemetry (DecisionContractV1 / DecisionEffectV1)",
                "",
                (
                    f"- `DecisionContractV1`: producer=`{contract.get('producer_id')}`, "
                    f"consumer=`{contract.get('identified_consumer')}`, "
                    f"mechanism=`{contract.get('activation_mechanism')}`, "
                    f"default_on=`{contract.get('default_on')}`"
                ),
                (
                    f"- `DecisionEffectV1`: claimed_state=`{effect.get('claimed_state')}`, "
                    f"provenance=`{effect.get('provenance')}`, "
                    f"crash_count=`{effect.get('crash_count')}`, "
                    f"changed=`{delta.get('changed')}`, "
                    f"receipt_id=`{delta.get('receipt_id')}`"
                ),
            ]
        )

        if isinstance(repo_sweep, Mapping):
            lines.extend(
                [
                    "",
                    "## Repo Gate Sweep",
                    "",
                    (
                        f"- Discovered gates: `{repo_sweep.get('total_gates', 0)}` | "
                        f"by_kind: `{repo_sweep.get('by_kind')}` | "
                        f"3-outcome: `{repo_sweep.get('with_three_outcome_band', 0)}` | "
                        f"choice-perm: `{repo_sweep.get('with_choice_permutation', 0)}`"
                    ),
                ]
            )

        if violations:
            lines.extend(["", "## Violations", ""])
            for v in violations:
                lines.append(f"- `{v}`")

        return "\n".join(lines) + "\n"

    # Plain text format
    lines = [
        f"{SCHEMA_VERSION} ({'PASS' if clean.get('passed') else 'FAIL'})",
        summary_line,
        (
            f"SS-09: {'PASS' if ss09.get('passed') else 'FAIL'} "
            f"(consequential={ss09.get('consequential')}, cosmetic={ss09.get('cosmetic_intelligence_detected')})"
        ),
        (
            f"SS-10: {'PASS' if ss10.get('passed') else 'FAIL'} "
            f"(applicable={ss10.get('applicable')}, order_biased={ss10.get('order_biased')}, tol={ss10.get('prob_drift_tolerance')})"
        ),
        (
            f"SS-11: {'PASS' if ss11.get('passed') else 'FAIL'} "
            f"(non_degenerate={ss11.get('non_degenerate')}, band={ss11.get('uncertainty_band_width')})"
        ),
        (
            f"SS-31: total={credit.get('total_interventions', 0)} "
            f"prevented={credit.get('prevented_failures', 0)} "
            f"fp_penalized={credit.get('false_positives_penalized', 0)} "
            f"fn_penalized={credit.get('false_negatives_penalized', 0)}"
        ),
        "Questions:",
    ]
    for q in questions:
        lines.append(
            f"  - {q.get('id')} [{q.get('wire_type')}] "
            f"probs=({_format_probs(q.get('probabilities'))}) "
            f"decision={q.get('decision')} "
            f"ss09={'PASS' if q.get('ss09_passed') else 'FAIL'} "
            f"ss10={'PASS' if q.get('ss10_passed') else 'FAIL'} "
            f"ss11={'PASS' if q.get('ss11_passed') else 'FAIL'} "
            f"changed={q.get('decision_changed')}"
        )
    if not questions:
        lines.append("  - (none)")
    lines.append(
        f"Cost: model={cost.get('model', JEV_1_16_MODEL)} tier={cost.get('tier', 'unknown')} "
        f"rate=${cost.get('rate_usd_per_1m', 0)}/1M output=$0/1M "
        f"total=${float(cost.get('estimated_usd', 0.0)):.6f}"
    )
    for purpose, entry in sorted((cost.get("by_purpose") or {}).items()):
        lines.append(
            f"  - {purpose}: {entry.get('input_tokens', 0)} in tokens, "
            f"${float(entry.get('estimated_usd', 0.0)):.6f}, output=$0"
        )
    lines.append(
        f"DecisionContractV1: producer={contract.get('producer_id')} "
        f"consumer={contract.get('identified_consumer')} "
        f"mechanism={contract.get('activation_mechanism')} "
        f"default_on={contract.get('default_on')}"
    )
    lines.append(
        f"DecisionEffectV1: claimed_state={effect.get('claimed_state')} "
        f"provenance={effect.get('provenance')} "
        f"crash_count={effect.get('crash_count')} "
        f"changed={delta.get('changed')} "
        f"receipt_id={delta.get('receipt_id')}"
    )
    if isinstance(repo_sweep, Mapping):
        lines.append(
            f"RepoSweep: total_gates={repo_sweep.get('total_gates', 0)} "
            f"by_kind={repo_sweep.get('by_kind')}"
        )
    if violations:
        lines.append("Violations:")
        for v in violations:
            lines.append(f"  - {v}")
    return "\n".join(lines) + "\n"
