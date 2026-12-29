"""SS-09 / SS-10 / SS-11 Perturbation Gate & 1-Page Legible Net Scoreboard v2.

Pure Python 3.10+ stdlib module composing:
- ``fractalpus.eval.consequential_perturbation`` (counterfactual suite,
  7-Noul Flattening Realm, canonical semantic digest, SS-31 credit).
- ``fractalpus.eval.perturbation_sweep`` (AST intelligent-gate discovery,
  pack perturbation contract, repo-wide sweep).
- ``fractalpus.jev_cells.craft_advisor`` (cyclic Choice permutation/reduction,
  honest Jev 1.16.0 cost estimation, 9-mode jaggedness lint, Law 4
  three-outcome band reduction).
- ``fractalpus.jev_cells.perturbation_scoreboard_render`` (report assembly,
  telemetry contracts, and 1-page markdown/text/json rendering).
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
import copy
import math
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.eval.consequential_perturbation import (
    canonical_semantic_state_digest,
    evaluate_flattening_realm,
    run_perturbation_suite,
)
from fractalpus.eval.perturbation_sweep import (
    DiscoveredIntelligentGate,
    _analyze_scope,
    _file_has_jev_context,
    _file_has_openrouter_context,
    _iter_direct_scope_nodes,
    evaluate_pack_perturbation_contract,
)
from fractalpus.jev_cells import perturbation_scoreboard_render as _sb_render
from fractalpus.jev_cells.craft_advisor import (
    DEFAULT_ACT_THRESHOLD,
    DEFAULT_HOLD_THRESHOLD,
    DEFAULT_MIN_CHOICE_MARGIN,
    classify_jev_answers_three_outcome,
    permute_choice_options,
    reduce_permuted_choice,
    reduce_three_outcome_band,
)

ORGAN_ID = _sb_render.ORGAN_ID
SCHEMA_VERSION = _sb_render.SCHEMA_VERSION
THREE_OUTCOMES = _sb_render.THREE_OUTCOMES
DEFAULT_PROB_DRIFT_TOLERANCE = 0.08
DEFAULT_CONSUMER_ID = _sb_render.DEFAULT_CONSUMER_ID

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
            scrub_sensitive_text(
                str(k), extra_secrets=extra_secrets
            ): scrub_sensitive_obj(v, extra_secrets=extra_secrets)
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
        return {
            "outcome": "escalate",
            "reason": f"judge_unavailable:{type(exc).__name__}",
        }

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
    if raw_verdict in {
        "hold",
        "reject",
        "fail",
        "block",
        "violation",
        "contradictory",
        "conflict",
    }:
        return {"outcome": "hold", "reason": f"judge_rejected:{raw_verdict}"}
    return {
        "outcome": "escalate",
        "reason": f"judge_uncertain:{raw_verdict or 'empty'}",
    }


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
        if (
            not _extract_questions(pack)
            and "missing_or_empty_questions" not in violations
        ):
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


def _ss10_entry(
    mode: str,
    option_count: int,
    distinct_orders: int,
    violations: list[str],
    *,
    passed: bool = False,
    order_biased: bool = False,
    winner_changed: bool = False,
    max_prob_drift: float = 0.0,
    drift_exceeded: bool = False,
    reduced: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    mean_probs = reduced.get("mean_probabilities") if reduced else None
    return {
        "passed": passed,
        "order_biased": order_biased,
        "mode": mode,
        "option_count": option_count,
        "distinct_orders": distinct_orders,
        "winner_changed": winner_changed,
        "max_prob_drift": max_prob_drift,
        "drift_exceeded": drift_exceeded,
        "debiased_choice": reduced.get("choice") if reduced else None,
        "mean_probabilities": dict(mean_probs) if mean_probs else {},
        "reduced": reduced,
        "violations": violations,
    }


def audit_ss10_choice_permutation(
    pack: Mapping[str, Any],
    *,
    choice_responses_by_qid: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    choice_eval_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    prob_drift_tolerance: float = DEFAULT_PROB_DRIFT_TOLERANCE,
) -> dict[str, Any]:
    """Audit SS-10 cyclic Choice option permutation and probability-drift invariance."""
    _require_mapping(pack)
    if isinstance(prob_drift_tolerance, bool) or not isinstance(
        prob_drift_tolerance, (int, float)
    ):
        raise ValueError("prob_drift_tolerance must be a non-negative finite number")
    tol = float(prob_drift_tolerance)
    if not math.isfinite(tol) or tol < 0.0:
        raise ValueError("prob_drift_tolerance must be a non-negative finite number")

    choice_questions = [
        (qid, qspec)
        for qid, qspec in _extract_questions(pack)
        if str(qspec.get("wire_type") or qspec.get("type") or "").strip().lower()
        == "choice"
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
            per_q[qid] = _ss10_entry("invalid_spec", 0, 0, q_violations)
            all_violations.extend(f"{qid}:{v}" for v in q_violations)
            continue

        orders = [
            tuple(
                str(o) for o in v.get("_permutation_meta", {}).get("option_order", ())
            )
            for v in variants
        ]
        n_opts = len(orders[0]) if orders else 0
        n_distinct = len(set(orders))

        try:
            responses = _sb_render.resolve_choice_responses(
                qid,
                qspec,
                pack,
                variants,
                choice_responses_by_qid=choice_responses_by_qid,
                choice_eval_fn=choice_eval_fn,
            )
        except Exception as exc:  # noqa: BLE001
            q_violations.append(f"choice_eval_error:{type(exc).__name__}")
            per_q[qid] = _ss10_entry("eval_error", n_opts, n_distinct, q_violations)
            all_violations.extend(f"{qid}:{v}" for v in q_violations)
            continue

        if responses is not None:
            try:
                reduced = reduce_permuted_choice(responses)
            except Exception as exc:  # noqa: BLE001
                q_violations.append(
                    f"invalid_permutation_responses:{type(exc).__name__}"
                )
                per_q[qid] = _ss10_entry("responses", n_opts, n_distinct, q_violations)
                all_violations.extend(f"{qid}:{v}" for v in q_violations)
                continue

            winner_changed = bool(reduced.get("order_sensitive"))
            max_drift = _compute_max_prob_drift(responses)
            drift_exceeded = max_drift > tol

            if n_opts < 1 or n_distinct < n_opts or len(responses) < n_opts:
                q_violations.append("incomplete_cyclic_rotation")
            if winner_changed:
                q_violations.append("choice_winner_changed_under_permutation")
            if drift_exceeded:
                q_violations.append("choice_prob_drift_exceeded")

            per_q[qid] = _ss10_entry(
                "responses",
                n_opts,
                n_distinct,
                q_violations,
                passed=not q_violations,
                order_biased=bool(winner_changed or drift_exceeded),
                winner_changed=winner_changed,
                max_prob_drift=max_drift,
                drift_exceeded=drift_exceeded,
                reduced=reduced,
            )
        elif qspec.get("order_biased"):
            q_violations.append("declared_order_biased")
            per_q[qid] = _ss10_entry(
                "declared_order_biased",
                n_opts,
                n_distinct,
                q_violations,
                order_biased=True,
            )
        else:
            synthetic = _sb_render.build_invariant_synthetic_responses(orders)
            reduced = reduce_permuted_choice(synthetic)
            max_drift = _compute_max_prob_drift(synthetic)
            winner_changed = bool(reduced.get("order_sensitive"))
            drift_exceeded = max_drift > tol

            if (
                n_opts < 1
                or n_distinct != n_opts
                or reduced.get("view_count") != n_opts
            ):
                q_violations.append("incomplete_cyclic_rotation")
            if n_opts >= 3 and not (
                qspec.get("permuted") or qspec.get("order_invariant")
            ):
                q_violations.append("unpermuted_multi_option_choice")

            order_biased = bool(
                winner_changed
                or drift_exceeded
                or "unpermuted_multi_option_choice" in q_violations
            )
            per_q[qid] = _ss10_entry(
                "structural_probe",
                n_opts,
                n_distinct,
                q_violations,
                passed=not q_violations,
                order_biased=order_biased,
                winner_changed=winner_changed,
                max_prob_drift=max_drift,
                drift_exceeded=drift_exceeded,
                reduced=reduced,
            )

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


def _parse_threshold(
    value: Any, default: float, label: str, violations: list[str]
) -> float:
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
    act_threshold = _parse_threshold(
        raw_act, DEFAULT_ACT_THRESHOLD, "act_threshold", violations
    )
    hold_threshold = _parse_threshold(
        raw_hold, DEFAULT_HOLD_THRESHOLD, "hold_threshold", violations
    )
    min_margin_raw = pack.get("min_margin")
    min_margin = (
        DEFAULT_MIN_CHOICE_MARGIN
        if min_margin_raw is None
        else _parse_threshold(
            min_margin_raw, DEFAULT_MIN_CHOICE_MARGIN, "min_margin", violations
        )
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

    if (
        uncertainty_band_width <= 0.0
        and "non_positive_uncertainty_band" not in violations
    ):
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
        flattening_realm = evaluate_flattening_realm(
            pack["flattening_verdicts"]
        ).to_dict()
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
                decision_distribution[outcome] = (
                    decision_distribution.get(outcome, 0) + 1
                )
        except ValueError as exc:
            violations.append(f"three_outcome_classification_error:{exc}")

    # SS-31 intervention-aware credit
    effective_interventions = (
        interventions if interventions is not None else pack.get("interventions")
    )
    ss31_credit = _sb_render.score_ss31_interventions(
        effective_interventions, violations
    )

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
    return _sb_render.build_decision_events(
        producer_id=producer_id,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        crashed=crashed,
        provenance=provenance,
        scrub_text_fn=scrub_sensitive_text,
    )


def format_one_line_summary(report: Mapping[str, Any]) -> str:
    """Format a concise scrubbed 1-line summary of a LegibleNetScoreboardV2 report."""
    return _sb_render.format_one_line_summary(
        report, scrub_text_fn=scrub_sensitive_text
    )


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
    return _sb_render.assemble_pack_scoreboard_report(
        pack,
        questions=_extract_questions(pack),
        ss09=ss09,
        ss10=ss10,
        ss11=ss11,
        effective_answers=effective_answers,
        input_tokens=input_tokens,
        cost_by_purpose=cost_by_purpose,
        now_utc=now_utc,
        scrub_text_fn=scrub_sensitive_text,
        scrub_obj_fn=scrub_sensitive_obj,
    )


_EXCLUDED_PACKAGE_DIRS: frozenset[str] = frozenset({
    "__pycache__", ".git", ".ops", ".venv", "venv", ".pytest_cache", ".ruff_cache",
    ".mypy_cache", "node_modules", "build", "dist", "target", "tests", "test", "docs",
    "benchmarks", "examples",
})


def _load_pyproject_data(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        import tomllib
        raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except ImportError:
        pass
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return {}
    data: dict[str, Any] = {}
    if nm := re.search(r'(?ms)^\[project\].*?^\s*name\s*=\s*"([^"]+)"', text):
        data["project"] = {"name": nm.group(1).strip()}
    if wm := re.search(r'(?ms)^\[tool\.setuptools\.packages\.find\].*?^\s*where\s*=\s*\[([^\]]*)\]', text):
        data["tool"] = {"setuptools": {"packages": {"find": {"where": [a or b for a, b in re.findall(r'"([^"]+)"|\'([^\']+)\'', wm.group(1)) if (a or b)]}}}}
    return data


def _resolve_package_roots(root: Path, pkg_dir: Path | str | None = None) -> list[Path]:
    """Auto-discover Python package roots from pkg_dir, pyproject.toml, src/, or top-level dirs."""
    if pkg_dir is not None:
        r = (Path(pkg_dir) if Path(pkg_dir).is_absolute() else root / pkg_dir).resolve()
        return [r] if r.is_dir() else []
    cands, seen = [], set()
    _add = lambda p: (r := p.resolve()) if p.exists() and (p.resolve() not in seen) and p.resolve().is_dir() and (p.resolve() == root or root in p.resolve().parents) and (seen.add(p.resolve()) or cands.append(p.resolve()) or True) else None  # noqa: E731
    def _pkgs(base: Path) -> bool:
        hits = [c for c in sorted(base.iterdir()) if c.is_dir() and not c.name.startswith(".") and c.name not in _EXCLUDED_PACKAGE_DIRS and (c / "__init__.py").is_file()] if base.is_dir() else []
        [_add(c) for c in hits]
        return bool(hits)
    pyproj = _load_pyproject_data(root / "pyproject.toml")
    tool = pyproj.get("tool") if isinstance(pyproj.get("tool"), dict) else {}
    st_pkgs = (tool.get("setuptools") or {}).get("packages") if isinstance(tool.get("setuptools"), dict) else None
    if isinstance(st_pkgs, list):
        [(_add(root / t), _add(root / "src" / t)) for pkg in st_pkgs if isinstance(pkg, str) and (t := pkg.strip().split(".")[0])]
    elif isinstance(st_pkgs, dict) and isinstance(st_pkgs.get("find"), dict):
        fcfg = st_pkgs["find"]
        incs = [i.strip().rstrip("*").rstrip(".") for i in (fcfg.get("include") or []) if isinstance(i, str) and i.strip()]
        [[_add(root / w / pref) for pref in incs if pref] if incs else _pkgs(root / w) for w in (fcfg.get("where") or ["."]) if isinstance(w, str) and w.strip()]
    [_add(root / e.strip()) for e in (tool.get("hatch", {}).get("build", {}).get("targets", {}).get("wheel", {}).get("packages") or []) if isinstance(e, str) and e.strip()]
    [_add((root / str(e.get("from") or "").strip()) / e["include"].strip()) for e in (tool.get("poetry", {}).get("packages") or []) if isinstance(e, dict) and isinstance(e.get("include"), str)]
    pname = re.sub(r"[-.\s]+", "_", str((pyproj.get("project") or {}).get("name") or "").strip()).lower() if isinstance(pyproj.get("project"), dict) else ""
    [_add(c) for c in (root / pname, root / "src" / pname) if pname and (c / "__init__.py").is_file()]
    if (root / "src").is_dir() and not _pkgs(root / "src") and any((root / "src").glob("*.py")):
        _add(root / "src")
    _pkgs(root)
    cands.sort(key=lambda p: (len(p.parts), p.as_posix()))
    return [c for i, c in enumerate(cands) if not any(prev in c.parents for prev in cands[:i])]


def _scan_py_file_gates(root: Path, py_path: Path) -> list[DiscoveredIntelligentGate]:
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return []
    rel, jctx, octx = py_path.relative_to(root).as_posix(), _file_has_jev_context(tree), _file_has_openrouter_context(tree)
    tflag, found = "triad" in rel.lower(), []
    top = [s for s in tree.body if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    if top and (g := _analyze_scope(rel_path=rel, symbol="<module>", lineno=1, direct_nodes=_iter_direct_scope_nodes(top), file_jev_ctx=jctx, file_or_ctx=octx, file_is_triad=tflag, scope_name="<module>")):
        found.append(g)
    def _visit(stmts: Sequence[ast.stmt], prefix: str = "") -> None:
        for s in stmts:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                sym = f"{prefix}.{s.name}" if prefix else s.name
                if g := _analyze_scope(rel_path=rel, symbol=sym, lineno=int(s.lineno), direct_nodes=_iter_direct_scope_nodes(s.body), file_jev_ctx=jctx, file_or_ctx=octx, file_is_triad=tflag, scope_name=s.name):
                    found.append(g)
                _visit(s.body, sym)
    _visit(tree.body)
    return found


def discover_intelligent_gates(repo_root: Path | str, *, pkg_dir: Path | str | None = None) -> list[DiscoveredIntelligentGate]:
    """AST-scan discovered Python package roots for Jev 1.16.0 and embedded S2 decision gates."""
    root = Path(repo_root).resolve()
    gates, seen = [], set()
    for pkg_root in (_resolve_package_roots(root, pkg_dir=pkg_dir) if root.is_dir() else ()):
        for py_path in sorted(pkg_root.rglob("*.py")):
            if py_path not in seen and not any(part in _EXCLUDED_PACKAGE_DIRS for part in py_path.relative_to(root).parts[:-1]):
                seen.add(py_path)
                gates.extend(_scan_py_file_gates(root, py_path))
    return sorted(gates, key=lambda g: (g.rel_path, g.lineno, g.symbol, g.gate_kind))


def audit_repo_ss09_11(repo_root: str | Path, *, pkg_dir: Path | str | None = None, now_utc: str | None = None) -> dict[str, Any]:
    """Run AST gate discovery sweep plus canonical SS-09/10/11 probe audit."""
    report = _sb_render.run_repo_scoreboard_audit(repo_root, audit_pack_fn=audit_pack_ss09_11, now_utc=now_utc, scrub_text_fn=scrub_sensitive_text, scrub_obj_fn=scrub_sensitive_obj)
    sweep = report.get("repo_sweep")
    if isinstance(sweep, dict) and (pkg_dir is not None or sweep.get("total_gates", 0) == 0) and (gates := discover_intelligent_gates(repo_root, pkg_dir=pkg_dir)):
        from collections import Counter
        sweep.update(passed=True, total_gates=len(gates), by_kind=dict(sorted(Counter(g.gate_kind for g in gates).items())), with_three_outcome_band=sum(g.has_three_outcome_band for g in gates), with_choice_permutation=sum(g.uses_choice_permutation for g in gates), with_volatile_stripping=sum(g.strips_volatile_fields for g in gates), violations=[v for v in (sweep.get("violations") or []) if v != "no_gates_discovered"])
        report["violations"] = [v for v in (report.get("violations") or []) if v != "REPO:no_gates_discovered"]
        report["passed"] = not report["violations"]
        report["summary_line"] = format_one_line_summary(report)
    return report


def render_scoreboard(report: Mapping[str, Any], *, fmt: str = "markdown") -> str:
    """Render a crisp 1-page LegibleNetScoreboardV2 in markdown, text, or json."""
    return _sb_render.render_scoreboard(
        report,
        fmt=fmt,
        scrub_text_fn=scrub_sensitive_text,
        scrub_obj_fn=scrub_sensitive_obj,
    )
