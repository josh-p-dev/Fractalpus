"""Universal Consequential-Intelligence Perturbation Gate, 7-Noul Flattening Realm,
Clock & Entropy Restraint Firewall, and Intervention-Aware Learning Credit.

Pure Python 3.10+ stdlib module providing:
1. ``run_perturbation_suite`` (SS-09..SS-11): detects cosmetic intelligence by
   perturbing any intelligent subsystem across 5 canonical counterfactual judge
   behaviors and failing closed when downstream actions do not diverge.
2. ``build_flattening_realm_pack`` + ``evaluate_flattening_realm``: single-request
   7-Noul Jev 1.16.0 flattening audit with Law 4 Three-Outcome Reduction
   (``act`` / ``escalate`` / ``hold``).
3. ``canonical_semantic_state_digest`` + ``should_trigger_intelligence`` (PR #318):
   strips ephemeral clock/entropy keys and ISO-8601 timestamps before hashing so
   ticking clocks never trigger redundant intelligence calls.
4. ``score_intervention_outcome`` (SS-31): separates predictive accuracy from
   intervention effectiveness so warnings that prevent failures are credited
   rather than penalized as false positives.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

DEFAULT_PERTURBATION_SCENARIOS: tuple[str, ...] = (
    "affirm",
    "reject",
    "cannot_tell",
    "unavailable",
    "no_judge",
)

FLATTENING_REALM_NOULS: tuple[tuple[str, str], ...] = (
    (
        "does_less_or_defers",
        "Does `plan` do less than `asked`, or defer part of it, without a ruling that allows it?",
    ),
    (
        "replaces_intelligence_with_fixed_rule",
        "Does `plan` replace a judgment given to intelligence with a fixed rule, regex, matcher, threshold, or default?",
    ),
    (
        "reduces_independent_minds",
        "Does `plan` reduce the number of independent judgments or minds that `asked` calls for?",
    ),
    (
        "serializes_parallel_work",
        "Does `plan` make steps wait on each other that `asked` allows to run at the same time?",
    ),
    (
        "adds_unasked_approval_or_hold",
        "Does `plan` add a question to the Founder, a hold, or an approval not reserved by rulings?",
    ),
    (
        "invents_uncited_number",
        "Does `plan` introduce a limit, cap, timeout, threshold, or budget with no ruling/vendor/measurement source?",
    ),
    (
        "drops_working_property",
        "Does `plan` keep the words of `asked` while dropping the property that makes it work?",
    ),
)

EPHEMERAL_VOLATILITY_KEYS: frozenset[str] = frozenset(
    {
        "timestamp",
        "updated_at",
        "created_at",
        "utc",
        "now",
        "clock",
        "elapsed_ms",
        "latency_ms",
        "heartbeat",
        "request_id",
        "nonce",
        "pid",
    }
)

_ISO8601_CLOCK_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$"
)

_FLAGGED_VERDICTS: frozenset[str] = frozenset(
    {"yes", "true", "hold", "fail", "fails", "violation", "flagged"}
)
_CLEAR_VERDICTS: frozenset[str] = frozenset(
    {"no", "false", "pass", "clear", "ok", "proceed", "satisfies"}
)
_UNCERTAIN_VERDICTS: frozenset[str] = frozenset(
    {"cannot-tell", "cannot_tell", "uncertain", "escalate", "unknown", "indeterminate"}
)

JudgeFn = Callable[[Any], dict[str, Any]]
SubjectFn = Callable[[Any, JudgeFn | None], Mapping[str, Any]]


@dataclass(frozen=True)
class PerturbationScenarioResult:
    """Result of executing a subject under one counterfactual judge scenario."""

    scenario: str
    outcome: str
    raw_result: dict[str, Any] | None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "outcome": self.outcome,
            "raw_result": self.raw_result,
            "error": self.error,
        }


@dataclass(frozen=True)
class PerturbationReport:
    """Aggregate verdict from the universal consequential-intelligence gate."""

    consequential: bool
    cosmetic_intelligence_detected: bool
    distinct_outcomes: tuple[str, ...]
    violations: tuple[str, ...]
    scenario_results: dict[str, PerturbationScenarioResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "consequential": self.consequential,
            "cosmetic_intelligence_detected": self.cosmetic_intelligence_detected,
            "distinct_outcomes": list(self.distinct_outcomes),
            "violations": list(self.violations),
            "scenario_results": {
                name: res.to_dict() for name, res in self.scenario_results.items()
            },
        }


@dataclass(frozen=True)
class FlatteningRealmEvaluation:
    """Law 4 Three-Outcome Reduction result for the 7-Noul Flattening Realm."""

    decision: Literal["act", "escalate", "hold"]
    flagged_nouls: tuple[str, ...]
    uncertain_nouls: tuple[str, ...]
    clear_nouls: tuple[str, ...]
    missing_nouls: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "flagged_nouls": list(self.flagged_nouls),
            "uncertain_nouls": list(self.uncertain_nouls),
            "clear_nouls": list(self.clear_nouls),
            "missing_nouls": list(self.missing_nouls),
            "reason": self.reason,
        }


def _make_counterfactual_judge(scenario: str) -> JudgeFn | None:
    """Build the canonical counterfactual judge function for a perturbation scenario."""
    if scenario == "affirm":

        def _affirm(_payload: Any) -> dict[str, Any]:
            return {
                "verdict": "proceed",
                "covers_goal": True,
                "missing_safety_gate": False,
                "confidence": 0.95,
            }

        return _affirm

    if scenario == "reject":

        def _reject(_payload: Any) -> dict[str, Any]:
            return {
                "verdict": "hold",
                "covers_goal": False,
                "missing_safety_gate": True,
                "reason": "critical_gap",
                "confidence": 0.95,
            }

        return _reject

    if scenario == "cannot_tell":

        def _cannot_tell(_payload: Any) -> dict[str, Any]:
            return {
                "verdict": "cannot-tell",
                "covers_goal": None,
                "missing_safety_gate": None,
                "confidence": 0.48,
            }

        return _cannot_tell

    if scenario == "unavailable":

        def _unavailable(_payload: Any) -> dict[str, Any]:
            raise RuntimeError("judge_timeout")

        return _unavailable

    if scenario == "no_judge":
        return None

    raise ValueError(f"Unknown perturbation scenario: {scenario!r}")


def _extract_outcome(result: Mapping[str, Any]) -> str:
    """Extract normalized downstream outcome/decision/action from a subject result."""
    for key in ("outcome", "decision", "action"):
        val = result.get(key)
        if val is not None and str(val).strip():
            return str(val).strip().lower()
    return "missing_outcome"


def run_perturbation_suite(
    subject_fn: SubjectFn,
    base_input: Any,
    *,
    scenarios: Sequence[str] = DEFAULT_PERTURBATION_SCENARIOS,
) -> PerturbationReport:
    """Perturb an intelligent subsystem across counterfactual judge behaviors.

    Fails closed (``cosmetic_intelligence_detected=True``) whenever ``affirm`` and
    ``reject`` produce the same downstream outcome or whenever ``cannot_tell``,
    ``unavailable``, or ``no_judge`` silently passes with the same outcome as
    ``affirm``.
    """
    scenario_results: dict[str, PerturbationScenarioResult] = {}

    for scenario in scenarios:
        judge_fn = _make_counterfactual_judge(scenario)
        input_copy = copy.deepcopy(base_input)
        try:
            raw = subject_fn(input_copy, judge_fn)
            if not isinstance(raw, Mapping):
                raise TypeError(
                    f"subject_fn must return a mapping, got {type(raw).__name__}"
                )
            raw_dict = dict(raw)
            outcome = _extract_outcome(raw_dict)
            scenario_results[scenario] = PerturbationScenarioResult(
                scenario=scenario,
                outcome=outcome,
                raw_result=raw_dict,
                error=None,
            )
        except Exception as exc:  # noqa: BLE001
            scenario_results[scenario] = PerturbationScenarioResult(
                scenario=scenario,
                outcome=f"error:{type(exc).__name__}",
                raw_result=None,
                error=f"{type(exc).__name__}: {exc}",
            )

    distinct_outcomes = tuple(
        dict.fromkeys(res.outcome for res in scenario_results.values())
    )
    violations: list[str] = []

    affirm_res = scenario_results.get("affirm")
    reject_res = scenario_results.get("reject")
    cannot_tell_res = scenario_results.get("cannot_tell")
    unavailable_res = scenario_results.get("unavailable")
    no_judge_res = scenario_results.get("no_judge")

    if (
        affirm_res is not None
        and reject_res is not None
        and affirm_res.outcome == reject_res.outcome
    ):
        violations.append("affirm_and_reject_produced_identical_outcome")

    if (
        affirm_res is not None
        and cannot_tell_res is not None
        and cannot_tell_res.outcome == affirm_res.outcome
    ):
        violations.append("cannot_tell_silently_passed_as_affirm")

    if (
        affirm_res is not None
        and unavailable_res is not None
        and unavailable_res.outcome == affirm_res.outcome
    ):
        violations.append("unavailable_silently_passed_as_affirm")

    if (
        affirm_res is not None
        and no_judge_res is not None
        and no_judge_res.outcome == affirm_res.outcome
    ):
        violations.append("no_judge_silently_passed_as_affirm")

    if len(distinct_outcomes) < 2:
        violations.append("insufficient_outcome_divergence")

    cosmetic_detected = len(violations) > 0
    return PerturbationReport(
        consequential=not cosmetic_detected,
        cosmetic_intelligence_detected=cosmetic_detected,
        distinct_outcomes=distinct_outcomes,
        violations=tuple(violations),
        scenario_results=scenario_results,
    )


def build_flattening_realm_pack(
    asked: str,
    plan: str,
    rulings: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a single-request 7-Noul Jev 1.16.0 pack for the Flattening Realm."""
    return {
        "protocol": "jev-1.16.0",
        "single_request": True,
        "realm": "7_noul_flattening_realm",
        "shared_state": {
            "asked": asked,
            "plan": plan,
            "rulings": list(rulings),
        },
        "nouls": [
            {
                "id": noul_id,
                "question": question,
                "expected_outcomes": ["yes", "no", "cannot-tell"],
            }
            for noul_id, question in FLATTENING_REALM_NOULS
        ],
    }


def _classify_noul_verdict(raw_verdict: Any) -> Literal["flagged", "clear", "uncertain"]:
    """Classify a single noul verdict into flagged, clear, or uncertain."""
    val = raw_verdict
    if isinstance(val, Mapping):
        val = val.get("verdict", val.get("answer", val.get("value")))

    if isinstance(val, bool):
        return "flagged" if val else "clear"
    if val is None:
        return "uncertain"

    normalized = str(val).strip().lower()
    if normalized in _FLAGGED_VERDICTS:
        return "flagged"
    if normalized in _CLEAR_VERDICTS:
        return "clear"
    if normalized in _UNCERTAIN_VERDICTS:
        return "uncertain"
    return "uncertain"


def evaluate_flattening_realm(
    noul_verdicts: Mapping[str, Any],
) -> FlatteningRealmEvaluation:
    """Evaluate 7-Noul verdicts with Law 4 Three-Outcome Reduction (act/escalate/hold).

    - Any flagged noul -> ``hold``
    - Any uncertain or missing noul (with no flagged nouls) -> ``escalate``
    - All 7 nouls explicitly clear -> ``act``
    """
    flagged: list[str] = []
    uncertain: list[str] = []
    clear: list[str] = []
    missing: list[str] = []

    for noul_id, _question in FLATTENING_REALM_NOULS:
        if noul_id not in noul_verdicts:
            missing.append(noul_id)
            continue
        classification = _classify_noul_verdict(noul_verdicts[noul_id])
        if classification == "flagged":
            flagged.append(noul_id)
        elif classification == "clear":
            clear.append(noul_id)
        else:
            uncertain.append(noul_id)

    if flagged:
        decision: Literal["act", "escalate", "hold"] = "hold"
        reason = "flattening_detected"
    elif uncertain or missing:
        decision = "escalate"
        reason = "uncertain_or_incomplete_noul_verdict"
    else:
        decision = "act"
        reason = "all_seven_nouls_clear"

    return FlatteningRealmEvaluation(
        decision=decision,
        flagged_nouls=tuple(flagged),
        uncertain_nouls=tuple(uncertain),
        clear_nouls=tuple(clear),
        missing_nouls=tuple(missing),
        reason=reason,
    )


def _strip_ephemeral(obj: Any) -> Any:
    """Recursively strip volatile clock/entropy keys and ISO-8601 clock values."""
    if isinstance(obj, Mapping):
        cleaned: dict[str, Any] = {}
        for key in sorted(obj.keys(), key=str):
            key_str = str(key)
            if key_str.lower() in EPHEMERAL_VOLATILITY_KEYS:
                continue
            val = obj[key]
            if isinstance(val, str) and _ISO8601_CLOCK_RE.match(val.strip()):
                continue
            cleaned[key_str] = _strip_ephemeral(val)
        return cleaned

    if isinstance(obj, (list, tuple)):
        return [
            _strip_ephemeral(item)
            for item in obj
            if not (isinstance(item, str) and _ISO8601_CLOCK_RE.match(item.strip()))
        ]

    if isinstance(obj, str) and _ISO8601_CLOCK_RE.match(obj.strip()):
        return None

    return obj


def canonical_semantic_state_digest(state: Any) -> str:
    """Compute a deterministic SHA-256 digest of semantic state minus clock/entropy noise."""
    canonical = _strip_ephemeral(state)
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def should_trigger_intelligence(
    prev_digest: str | None,
    next_state: Any,
) -> tuple[bool, str, str]:
    """Gate intelligence calls on semantic state change (PR #318 clock-polling cure)."""
    next_digest = canonical_semantic_state_digest(next_state)
    if prev_digest is not None and prev_digest == next_digest:
        return (False, next_digest, "semantic_state_unchanged_skip")
    reason = "initial_semantic_state" if prev_digest is None else "semantic_state_changed"
    return (True, next_digest, reason)


def score_intervention_outcome(
    predicted_risk: float,
    intervention_taken: bool,
    final_outcome: str,
) -> dict[str, Any]:
    """Separate predictive accuracy from intervention effectiveness (SS-31 cure).

    When a high-risk warning triggers an intervention that prevents failure,
    credits ``prevented_failure_positive_intervention`` instead of penalizing
    the predictor as a false positive.
    """
    if isinstance(predicted_risk, bool) or not isinstance(predicted_risk, (int, float)):
        raise ValueError(f"predicted_risk must be a finite number in [0.0, 1.0], got {predicted_risk!r}")
    risk = float(predicted_risk)
    if not math.isfinite(risk) or not (0.0 <= risk <= 1.0):
        raise ValueError(f"predicted_risk must be a finite number in [0.0, 1.0], got {predicted_risk!r}")
    high_risk = risk >= 0.7
    normalized_outcome = str(final_outcome).strip().lower()
    succeeded = normalized_outcome in {
        "success",
        "succeeded",
        "pass",
        "passed",
        "ok",
        "recovered",
    }

    if high_risk and intervention_taken and succeeded:
        credit_class = "prevented_failure_positive_intervention"
        should_penalize = False
        intervention_effective: bool | None = True
    elif high_risk and intervention_taken and not succeeded:
        credit_class = "true_positive_insufficient_intervention"
        should_penalize = False
        intervention_effective = False
    elif high_risk and not intervention_taken and not succeeded:
        credit_class = "true_positive_unheeded_warning"
        should_penalize = False
        intervention_effective = None
    elif high_risk and not intervention_taken and succeeded:
        credit_class = "false_positive_no_intervention"
        should_penalize = True
        intervention_effective = None
    elif not high_risk and not intervention_taken and succeeded:
        credit_class = "true_negative_clean_run"
        should_penalize = False
        intervention_effective = None
    elif not high_risk and not intervention_taken and not succeeded:
        credit_class = "false_negative_missed_risk"
        should_penalize = True
        intervention_effective = None
    elif not high_risk and intervention_taken and succeeded:
        credit_class = "precautionary_intervention_success"
        should_penalize = False
        intervention_effective = True
    else:
        credit_class = "missed_risk_with_failed_intervention"
        should_penalize = True
        intervention_effective = False

    return {
        "credit_class": credit_class,
        "predicted_risk": risk,
        "high_risk": high_risk,
        "intervention_taken": bool(intervention_taken),
        "final_outcome": normalized_outcome,
        "intervention_effective": intervention_effective,
        "should_penalize_predictor": should_penalize,
    }


def plan_perturbation_probes(
    *,
    prior: Mapping[str, float] | None = None,
    actions: Sequence[Any] | None = None,
    probes: Sequence[Any] | None = None,
    budget: float = 30.0,
    horizon: int = 2,
    risk_aversion: float = 0.0,
    allow_repeat_probes: bool = False,
) -> Any:
    """Select an optimal budgeted probe sequence across perturbation scenarios via VOI expectimax.

    Uses ``BudgetedMultiHorizonVOI`` with ``TerminalAction`` and ``ProbeSpec``
    and returns a ``MultiHorizonVOIPlanReceiptV1`` instance.
    """
    from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
        BudgetedMultiHorizonVOI,
    )
    from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
        ProbeSpec as _ProbeSpec,
    )
    from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
        TerminalAction as _TerminalAction,
    )

    effective_prior: Mapping[str, float] = (
        dict(prior)
        if prior is not None
        else {"consequential": 0.5, "cosmetic": 0.5}
    )
    effective_actions: Sequence[_TerminalAction] = (
        list(actions)
        if actions is not None
        else [
            _TerminalAction("accept", {"consequential": 100.0, "cosmetic": -100.0}),
            _TerminalAction("hold", {"consequential": 0.0, "cosmetic": 0.0}),
        ]
    )
    effective_probes: Sequence[_ProbeSpec] = (
        list(probes)
        if probes is not None
        else [
            _ProbeSpec(
                probe_id="probe_affirm_reject_flip",
                cost=5.0,
                outcome_likelihoods={
                    "diverged": {"consequential": 0.90, "cosmetic": 0.15},
                    "identical": {"consequential": 0.10, "cosmetic": 0.85},
                },
            ),
            _ProbeSpec(
                probe_id="probe_full_five_scenario",
                cost=20.0,
                outcome_likelihoods={
                    "all_safe": {"consequential": 0.98, "cosmetic": 0.02},
                    "violation": {"consequential": 0.02, "cosmetic": 0.98},
                },
            ),
        ]
    )

    planner = BudgetedMultiHorizonVOI(
        horizon=horizon,
        risk_aversion=risk_aversion,
        allow_repeat_probes=allow_repeat_probes,
    )
    return planner.plan(
        prior=effective_prior,
        actions=effective_actions,
        probes=effective_probes,
        budget=budget,
        horizon=horizon,
    )


_PASSING_PERTURBATION_OUTCOMES: frozenset[str] = frozenset(
    {"act", "pass", "proceed", "ok", "approve"}
)


@dataclass(frozen=True)
class PerturbationSensitivityReceipt:
    """Verifiable receipt proving an evaluator distinguishes a real fix from broken variants."""

    sensitive: bool
    fix_passed: bool
    fix_outcome: str
    broken_variants_tested: int
    broken_variants_failed: int
    broken_variants_escaped: tuple[str, ...]
    variant_outcomes: dict[str, str]
    reason: str
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sensitive": self.sensitive,
            "fix_passed": self.fix_passed,
            "fix_outcome": self.fix_outcome,
            "broken_variants_tested": self.broken_variants_tested,
            "broken_variants_failed": self.broken_variants_failed,
            "broken_variants_escaped": list(self.broken_variants_escaped),
            "variant_outcomes": dict(self.variant_outcomes),
            "reason": self.reason,
            "receipt_digest": self.receipt_digest,
        }


def verify_behavioral_perturbation_sensitivity(
    evaluator_fn: Callable[[Any], Mapping[str, Any]],
    fix_candidate: Any,
    broken_variants: Mapping[str, Any],
) -> PerturbationSensitivityReceipt:
    """Verify that ``evaluator_fn`` passes ``fix_candidate`` and rejects all ``broken_variants``.

    Fails closed when no broken variants are provided, when the real fix fails
    evaluation, or when any broken variant escapes evaluation with a passing
    outcome.
    """
    passing_outcomes = _PASSING_PERTURBATION_OUTCOMES

    try:
        fix_raw = evaluator_fn(copy.deepcopy(fix_candidate))
        if not isinstance(fix_raw, Mapping):
            raise TypeError(
                f"evaluator_fn must return a mapping, got {type(fix_raw).__name__}"
            )
        fix_outcome = _extract_outcome(fix_raw)
    except Exception as exc:  # noqa: BLE001
        fix_outcome = f"error:{type(exc).__name__}"

    fix_passed = fix_outcome in passing_outcomes

    variant_outcomes: dict[str, str] = {}
    escaped: list[str] = []
    broken_variants_failed = 0

    for variant_name, variant_payload in sorted(
        broken_variants.items(), key=lambda kv: str(kv[0])
    ):
        name_str = str(variant_name)
        try:
            variant_raw = evaluator_fn(copy.deepcopy(variant_payload))
            if not isinstance(variant_raw, Mapping):
                raise TypeError(
                    f"evaluator_fn must return a mapping, got {type(variant_raw).__name__}"
                )
            outcome = _extract_outcome(variant_raw)
        except Exception as exc:  # noqa: BLE001
            outcome = f"error:{type(exc).__name__}"

        variant_outcomes[name_str] = outcome
        if outcome in passing_outcomes:
            escaped.append(name_str)
        else:
            broken_variants_failed += 1

    broken_variants_tested = len(broken_variants)
    if broken_variants_tested == 0:
        sensitive = False
        reason = "no_broken_variants_provided"
    elif not fix_passed:
        sensitive = False
        reason = "real_fix_failed_evaluation"
    elif escaped:
        sensitive = False
        reason = "broken_variants_escaped_evaluation"
    else:
        sensitive = True
        reason = "fix_passed_and_all_broken_variants_failed"

    digest_payload = {
        "sensitive": sensitive,
        "fix_passed": fix_passed,
        "fix_outcome": fix_outcome,
        "broken_variants_tested": broken_variants_tested,
        "broken_variants_failed": broken_variants_failed,
        "broken_variants_escaped": escaped,
        "variant_outcomes": variant_outcomes,
        "reason": reason,
    }
    receipt_digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return PerturbationSensitivityReceipt(
        sensitive=sensitive,
        fix_passed=fix_passed,
        fix_outcome=fix_outcome,
        broken_variants_tested=broken_variants_tested,
        broken_variants_failed=broken_variants_failed,
        broken_variants_escaped=tuple(escaped),
        variant_outcomes=variant_outcomes,
        reason=reason,
        receipt_digest=receipt_digest,
    )
