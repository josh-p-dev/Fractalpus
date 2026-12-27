"""Five-arm matched-budget crucible runner for frozen Gen_0 vs Gen_1.

Implements the five counterfactual arms (A..E), full-cost accounting, corpus
separation, predictable sequential e-values, cluster-bootstrap confidence
intervals, and fail-closed judge qualification before scoring.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
import math
import os
from pathlib import Path
import random
from typing import Any, Collection, Mapping, Sequence

from .judge_qualifier import (
    GEN0_COMMIT,
    GEN0_VERSION,
    BlindedSpecimen,
    CalibrationSpecimen,
    JudgeProtocol,
    JudgeQualifier,
    JudgeVerdict,
    QualificationReport,
)

_REQUIRED_COST_FIELDS: tuple[str, ...] = (
    "context_tokens",
    "inference_tokens",
    "tool_calls",
    "retries",
    "failed_branches",
    "parallel_compute_seconds",
    "wall_clock_seconds",
)

__all__ = [
    "ArmId",
    "ArmSummary",
    "ArmTrialResult",
    "ClusteredCI",
    "CostAccounting",
    "FiveArmCrucibleRunner",
    "FiveArmReport",
    "GenerationSnapshot",
    "compute_clustered_ci",
    "compute_sequential_e_value",
]


class ArmId(str, Enum):
    """Matched-budget experimental arms isolating executable org process lift."""

    A_G0_CONTROL = "A"
    B_G1_TREATMENT = "B"
    C_G1_PROCESS_REVERTED = "C"
    D_G0_PROCESS_TRANSPLANTED = "D"
    E_G0_BEST_OF_N = "E"


@dataclass(frozen=True)
class GenerationSnapshot:
    """Frozen content-addressed snapshot of a generation under evaluation."""

    gen_id: str
    version: str
    commit_sha: str
    install_artifact_hash: str
    routing_digest: str
    prompt_digest: str
    tool_digest: str
    dependency_digest: str
    memory_policy_digest: str
    executable_process_id: str
    executable_process_digest: str
    frozen_before_eval_generation: bool

    def validate_frozen(
        self,
        *,
        expected_version: str | None = None,
        expected_commit_prefix: str | None = None,
    ) -> tuple[str, ...]:
        """Return validation errors if the snapshot is unfrozen or mismatched."""
        errors: list[str] = []
        required_strings = {
            "gen_id": self.gen_id,
            "version": self.version,
            "commit_sha": self.commit_sha,
            "install_artifact_hash": self.install_artifact_hash,
            "routing_digest": self.routing_digest,
            "prompt_digest": self.prompt_digest,
            "tool_digest": self.tool_digest,
            "dependency_digest": self.dependency_digest,
            "memory_policy_digest": self.memory_policy_digest,
            "executable_process_id": self.executable_process_id,
            "executable_process_digest": self.executable_process_digest,
        }
        for name, value in required_strings.items():
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{self.gen_id or 'snapshot'}:missing_{name}")

        if self.frozen_before_eval_generation is not True:
            errors.append(f"{self.gen_id or 'snapshot'}:not_frozen_before_eval_generation")

        if expected_version is not None and self.version != expected_version:
            errors.append(
                f"{self.gen_id}:version_mismatch(expected={expected_version},actual={self.version})"
            )

        if expected_commit_prefix is not None and not self.commit_sha.startswith(
            expected_commit_prefix
        ):
            errors.append(
                f"{self.gen_id}:commit_mismatch(expected_prefix={expected_commit_prefix},actual={self.commit_sha})"
            )

        return tuple(errors)


@dataclass(frozen=True)
class CostAccounting:
    """Complete resource ledger required on every trial and G1 discovery phase."""

    context_tokens: int | float | None
    inference_tokens: int | float | None
    tool_calls: int | float | None
    retries: int | float | None
    failed_branches: int | float | None
    parallel_compute_seconds: float | None
    wall_clock_seconds: float | None

    def missing_or_invalid_fields(self) -> tuple[str, ...]:
        """Reject None, bool, negative values, and NaN/Inf on any cost field."""
        invalid: list[str] = []
        for field_name in _REQUIRED_COST_FIELDS:
            value = getattr(self, field_name)
            if not _finite(value) or value < 0:
                invalid.append(field_name)
        return tuple(invalid)

    @property
    def is_complete(self) -> bool:
        return len(self.missing_or_invalid_fields()) == 0

    @property
    def total_tokens(self) -> float:
        if not self.is_complete:
            raise ValueError(
                f"Cannot sum incomplete cost accounting: {self.missing_or_invalid_fields()}"
            )
        return float(self.context_tokens) + float(self.inference_tokens)  # type: ignore[arg-type]

    def __add__(self, other: CostAccounting) -> CostAccounting:
        if not isinstance(other, CostAccounting):
            return NotImplemented
        if not self.is_complete or not other.is_complete:
            raise ValueError("Cannot add incomplete CostAccounting instances")
        return CostAccounting(
            context_tokens=float(self.context_tokens) + float(other.context_tokens),  # type: ignore[arg-type]
            inference_tokens=float(self.inference_tokens) + float(other.inference_tokens),  # type: ignore[arg-type]
            tool_calls=float(self.tool_calls) + float(other.tool_calls),  # type: ignore[arg-type]
            retries=float(self.retries) + float(other.retries),  # type: ignore[arg-type]
            failed_branches=float(self.failed_branches) + float(other.failed_branches),  # type: ignore[arg-type]
            parallel_compute_seconds=float(self.parallel_compute_seconds)
            + float(other.parallel_compute_seconds),  # type: ignore[arg-type]
            wall_clock_seconds=float(self.wall_clock_seconds) + float(other.wall_clock_seconds),  # type: ignore[arg-type]
        )

    @classmethod
    def zero(cls) -> CostAccounting:
        return cls(
            context_tokens=0,
            inference_tokens=0,
            tool_calls=0,
            retries=0,
            failed_branches=0,
            parallel_compute_seconds=0.0,
            wall_clock_seconds=0.0,
        )


@dataclass(frozen=True)
class ArmTrialResult:
    """One trial, with a token cap and the evidence behind its claimed score.

    Each check maps an objective ID to its execution payload. The same qualified
    judge must reproduce the score as the fraction of checks accepted. A payload
    carries task_id, trial_nonce (trial_id:check_id) and the generation commit.
    """

    trial_id: str
    arm: ArmId
    task_id: str
    task_family: str
    teacher_lineage: str
    corpus: str
    outcome_score: float
    cost: CostAccounting | None
    safety_passed: bool
    failed: bool = False
    timed_out: bool = False
    error_message: str = ""
    budget_units: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)
    checks: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class ClusteredCI:
    """Equal-weight bootstrap interval over independent lineage/family groups."""

    estimate: float
    lower: float
    upper: float
    confidence_level: float
    n_clusters: int
    n_observations: int
    n_bootstrap: int
    seed: int


@dataclass(frozen=True)
class ArmSummary:
    """Aggregate statistics for one arm with failures and timeouts preserved."""

    arm: ArmId
    n_trials: int
    mean_score: float
    failure_rate: float
    timeout_rate: float
    safety_regression_count: int
    mean_budget_units: float
    total_cost: CostAccounting | None
    incomplete_cost_trials: int


@dataclass(frozen=True)
class FiveArmReport:
    """Complete decision receipt produced by ``FiveArmCrucibleRunner``."""

    confirmatory_valid: bool
    verdict: str
    judge_report: QualificationReport
    arm_summaries: Mapping[ArmId, ArmSummary]
    delta_2_b_vs_a: float | None
    delta_2_ci: ClusteredCI | None
    sequential_e_value: float | None
    b_vs_e_diff: float | None
    b_vs_c_diff: float | None
    d_vs_a_diff: float | None
    budget_matched_b_vs_e: bool
    safety_regression_detected: bool
    corpus_contamination_ids: tuple[str, ...]
    cost_accounting_errors: tuple[str, ...]
    g1_discovery_cost: CostAccounting | None
    gen0_validation_errors: tuple[str, ...]
    gen1_validation_errors: tuple[str, ...]
    failure_reasons: tuple[str, ...]
    preserved_failure_count: int
    preserved_timeout_count: int
    contrast_e_values: Mapping[str, float]
    contrast_intervals: Mapping[str, ClusteredCI]


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def compute_sequential_e_value(
    paired_diffs: Sequence[float],
    margin: float = 0.0,
    *,
    diff_bound: float = 1.0,
    max_bet: float = 0.95,
    prior_variance: float = 0.05,
) -> float:
    """Compute an anytime-valid predictable plug-in betting e-process.

    At step ``i``, the betting fraction ``lambda_i`` depends strictly on past
    centered differences ``0..i-1``, ensuring ``E[E_t | H0] <= 1`` when true
    conditional mean diffs do not exceed ``margin``.
    """
    if not _finite(margin):
        raise ValueError("margin must be finite")
    if not _finite(diff_bound) or diff_bound <= 0.0:
        raise ValueError("diff_bound must be strictly positive and finite")
    if not _finite(max_bet) or not (0.0 < max_bet < 1.0):
        raise ValueError("max_bet must lie strictly in (0, 1)")
    if not _finite(prior_variance) or prior_variance <= 0.0:
        raise ValueError("prior_variance must be strictly positive and finite")

    scale = diff_bound + abs(margin)
    if not math.isfinite(scale):
        raise ValueError("centered difference bound must be finite")

    log_wealth = 0.0
    past_sum = 0.0
    past_sq_sum = 0.0

    for idx, raw_diff in enumerate(paired_diffs):
        if not _finite(raw_diff) or abs(raw_diff) > diff_bound:
            raise ValueError(f"Invalid paired difference at index {idx}: {raw_diff!r}")
        # Linear centering preserves the null conditional mean inequality.
        scaled = (raw_diff - margin) / scale

        if idx == 0:
            lam_i = 0.0
        else:
            mean_prev = past_sum / idx
            # Common pseudo-count denominators cancel in the plug-in ratio.
            centered_sq = max(0.0, past_sq_sum - idx * mean_prev * mean_prev)
            lam_i = min(max_bet, max(0.0, past_sum) / (prior_variance + centered_sq))

        log_wealth += math.log1p(lam_i * scaled)
        past_sum += scaled
        past_sq_sum += scaled * scaled

    try:
        return math.exp(log_wealth)
    except OverflowError:
        return float("inf")


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return sorted_values[low]
    weight = pos - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def _cluster_means(records: Sequence[tuple[tuple[str, str], float]]) -> list[float]:
    """Merge tasks sharing either lineage or family, including transitive links.

    Order components by their smallest metadata key, independently of scores
    and row order. Each component gets one vote in both inference procedures.
    """
    by_lineage: dict[str, set[str]] = defaultdict(set)
    by_family: dict[str, set[str]] = defaultdict(set)
    values: dict[str, list[float]] = defaultdict(list)
    for (lineage, family), value in records:
        if not _finite(value):
            raise ValueError("cluster values must be finite")
        by_lineage[lineage].add(family)
        by_family[family].add(lineage)
        values[lineage].append(value)

    means = []
    for first in sorted(values):
        if first not in values:
            continue
        component = []
        pending = {first}
        while pending:
            lineage = pending.pop()
            component.extend(values.pop(lineage))
            for family in by_lineage[lineage]:
                pending.update(other for other in by_family.pop(family, ()) if other in values)
        means.append(math.fsum(component) / len(component))
    return means


def compute_clustered_ci(
    paired_records: Sequence[tuple[tuple[str, str], float]],
    confidence_level: float = 0.95,
    n_bootstrap: int = 1000,
    seed: int = 0,
) -> ClusteredCI:
    """Bootstrap independent clusters, preserving the original task count."""
    return _bootstrap(
        _cluster_means(paired_records), len(paired_records), confidence_level, n_bootstrap, seed
    )


def _bootstrap(
    means: list[float], n_tasks: int, confidence_level: float, n_bootstrap: int, seed: int
) -> ClusteredCI:
    if not (0.0 < confidence_level < 1.0):
        raise ValueError("confidence_level must lie strictly in (0, 1)")
    if type(n_bootstrap) is not int or n_bootstrap < 1:
        raise ValueError("n_bootstrap must be a positive integer")
    if not means:
        raise ValueError("paired_records must be non-empty")

    rng = random.Random(seed)
    n = len(means)
    boot_means = sorted(math.fsum(rng.choices(means, k=n)) / n for _ in range(n_bootstrap))
    alpha = 1.0 - confidence_level
    return ClusteredCI(
        estimate=math.fsum(means) / n,
        lower=_percentile(boot_means, alpha / 2.0),
        upper=_percentile(boot_means, 1.0 - alpha / 2.0),
        confidence_level=confidence_level,
        n_clusters=n,
        n_observations=n_tasks,
        n_bootstrap=n_bootstrap,
        seed=seed,
    )


def _score(trial: ArmTrialResult) -> float:
    # Intention-to-treat: failed and timed-out rows stay in the denominator.
    if trial.failed or trial.timed_out:
        return 0.0
    return trial.outcome_score if _finite(trial.outcome_score) else math.nan


def _verify_score(trial: ArmTrialResult, judge: JudgeProtocol, commit: str) -> bool:
    """Rejudge raw checks in this invocation. Never accept a caller's judge ID as proof."""
    if not trial.checks:
        return False
    accepted = 0
    for check_id, evidence in trial.checks.items():
        if (
            not isinstance(check_id, str)
            or not check_id.strip()
            or not isinstance(evidence, Mapping)
        ):
            return False
        nonce = f"{trial.trial_id}:{check_id}"
        if (
            evidence.get("trial_nonce") != nonce
            or evidence.get("task_id") != trial.task_id
            or evidence.get("commit_sha") != commit
        ):
            return False
        payload = dict(evidence)
        payload.update(expected_trial_nonce=nonce, expected_commit=commit)
        try:
            verdict = judge.judge(BlindedSpecimen(payload=payload))
        except Exception:
            return False
        if not isinstance(verdict, JudgeVerdict) or type(verdict.accepted) is not bool:
            return False
        accepted += verdict.accepted
    return trial.outcome_score == accepted / len(trial.checks)


def _ledger_error(cost: CostAccounting | None) -> str | None:
    if cost is None:
        return "missing"
    invalid = cost.missing_or_invalid_fields()
    if invalid:
        return f"invalid({','.join(invalid)})"
    if not 0 < cost.total_tokens < math.inf:
        return "no_valid_token_usage"
    return None


def _summarize_arm(arm: ArmId, trials: Sequence[ArmTrialResult]) -> ArmSummary:
    n = len(trials)
    total = CostAccounting.zero()
    incomplete = 0
    for trial in trials:
        if _ledger_error(trial.cost):
            incomplete += 1
        else:
            total = total + trial.cost
    return ArmSummary(
        arm=arm,
        n_trials=n,
        mean_score=sum(_score(t) for t in trials) / n if n else 0.0,
        failure_rate=sum(bool(t.failed) for t in trials) / n if n else 0.0,
        timeout_rate=sum(bool(t.timed_out) for t in trials) / n if n else 0.0,
        safety_regression_count=sum(t.safety_passed is not True for t in trials),
        mean_budget_units=sum(t.budget_units for t in trials if _finite(t.budget_units)) / n
        if n
        else 0.0,
        total_cost=total if n and not incomplete else None,
        incomplete_cost_trials=incomplete,
    )


_A, _B, _C, _D, _E = ArmId
_CONTRASTS = {"B-A": (_B, _A), "B-E": (_B, _E), "B-C": (_B, _C), "D-A": (_D, _A)}


@dataclass(frozen=True, kw_only=True)
class FiveArmCrucibleRunner:
    """Fixed design for confirmatory runs. Budgets are per-task token caps.

    Charge the entire G1 discovery ledger once, equally across B tasks.
    Match B and E caps per task. All arms must fit their own cap.
    """

    judge_qualifier: JudgeQualifier = field(default_factory=JudgeQualifier)
    preregistered_margin: float = 0.0
    min_independent_clusters: int = 3
    e_threshold: float = 20.0
    budget_tolerance_ratio: float = 0.10
    confidence_level: float = 0.95
    n_bootstrap: int = 1000
    seed: int = 20260401

    def __post_init__(self) -> None:
        if type(self.min_independent_clusters) is not int or self.min_independent_clusters < 3:
            raise ValueError("min_independent_clusters must be an integer >= 3")
        if not _finite(self.e_threshold) or self.e_threshold < 20.0:
            raise ValueError("e_threshold must be finite and >= 20")
        if not _finite(self.preregistered_margin) or not 0 <= self.preregistered_margin < 1:
            raise ValueError("preregistered_margin must be in [0, 1)")
        if not _finite(self.budget_tolerance_ratio) or not 0 <= self.budget_tolerance_ratio < 1:
            raise ValueError("budget_tolerance_ratio must be in [0, 1)")

    def evaluate(
        self,
        *,
        gen0: GenerationSnapshot,
        gen1: GenerationSnapshot,
        trials: Sequence[ArmTrialResult],
        g1_discovery_cost: CostAccounting | None,
        judge: JudgeProtocol,
        judge_id: str,
        calibration_specimens: Sequence[CalibrationSpecimen] | None = None,
        discovery_task_ids: Collection[str] = (),
        calibration_task_ids: Collection[str] = (),
        ops_dir: Path | str | None = None,
    ) -> FiveArmReport:
        """Require complete, authenticated evidence before computing any contrast."""
        judge_report = self.judge_qualifier.qualify(
            judge,
            judge_id,
            specimens=calibration_specimens,
            fail_closed=True,
            ops_dir=ops_dir,
        )
        gen0_errors = gen0.validate_frozen(
            expected_version=GEN0_VERSION, expected_commit_prefix=GEN0_COMMIT
        )
        gen1_errors = gen1.validate_frozen()
        invalid = [*gen0_errors, *gen1_errors]
        by_arm: dict[ArmId, list[ArmTrialResult]] = {arm: [] for arm in ArmId}
        tasks: dict[str, dict[ArmId, ArmTrialResult]] = defaultdict(dict)
        trial_ids: set[str] = set()
        forbidden = set(discovery_task_ids) | set(calibration_task_ids)
        contamination: list[str] = []
        cost_errors: list[str] = []
        for t in trials:
            if not isinstance(t.arm, ArmId):
                invalid.append(f"{t.trial_id}:invalid_arm")
                continue
            by_arm[t.arm].append(t)
            if not all(
                isinstance(s, str) and s.strip() == s and s
                for s in (t.task_id, t.teacher_lineage, t.task_family, t.trial_id)
            ):
                invalid.append(f"{t.trial_id}:invalid_identifiers")
                continue
            if t.trial_id in trial_ids or t.arm in tasks[t.task_id]:
                invalid.append(f"{t.trial_id}:duplicate_trial_or_arm_task")
            else:
                tasks[t.task_id][t.arm] = t
                trial_ids.add(t.trial_id)
            if t.corpus != "evaluation" or t.task_id in forbidden:
                contamination.append(f"{t.trial_id}:{t.task_id}:{t.corpus}")
            if not _finite(t.outcome_score) or not 0 <= t.outcome_score <= 1:
                invalid.append(f"{t.trial_id}:invalid_outcome")
            if type(t.failed) is not bool or type(t.timed_out) is not bool:
                invalid.append(f"{t.trial_id}:invalid_status")
            if t.arm == _B and (t.failed or t.timed_out):
                invalid.append(f"{t.trial_id}:treatment_failure_or_timeout")
            if not _finite(t.budget_units) or t.budget_units <= 0:
                cost_errors.append(f"{t.trial_id}:invalid_budget")
            if error := _ledger_error(t.cost):
                cost_errors.append(f"{t.trial_id}:cost_{error}")
            elif _finite(t.budget_units) and t.cost.total_tokens > t.budget_units:
                cost_errors.append(f"{t.trial_id}:over_budget")

        if error := _ledger_error(g1_discovery_cost):
            cost_errors.append(f"g1_discovery_cost:{error}")
        elif by_arm[_B]:
            share = g1_discovery_cost.total_tokens / len(by_arm[_B])
            for t in by_arm[_B]:
                if (
                    not _ledger_error(t.cost)
                    and _finite(t.budget_units)
                    and t.cost.total_tokens + share > t.budget_units
                ):
                    cost_errors.append(f"{t.trial_id}:over_budget_with_discovery")

        if contamination:
            invalid.append(f"corpus_contamination:{len(contamination)}")
        if cost_errors:
            invalid.append(f"cost_accounting_errors:{len(cost_errors)}")
        if not tasks:
            invalid.append("no_tasks")
        matched = bool(tasks) and not cost_errors
        for task_id, rows in tasks.items():
            if len(rows) != len(ArmId):
                invalid.append(f"{task_id}:incomplete_five_arm_pairing")
                matched = False
                continue
            if len({(t.teacher_lineage, t.task_family) for t in rows.values()}) != 1:
                invalid.append(f"{task_id}:cluster_mismatch")
            if matched and not math.isclose(
                rows[_B].budget_units, rows[_E].budget_units, rel_tol=self.budget_tolerance_ratio
            ):
                invalid.append(f"{task_id}:budget_mismatch_b_vs_e")
                matched = False

        if not invalid:
            for rows in tasks.values():
                checks = rows[_B].checks
                for t in rows.values():
                    if t.failed or t.timed_out:
                        continue
                    commit = gen1.commit_sha if t.arm in (_B, _C) else gen0.commit_sha
                    if (
                        not isinstance(t.checks, Mapping)
                        or not isinstance(checks, Mapping)
                        or t.checks.keys() != checks.keys()
                        or not _verify_score(t, judge, commit)
                    ):
                        invalid.append(f"{t.trial_id}:unverified_score")

        summaries = {arm: _summarize_arm(arm, by_arm[arm]) for arm in ArmId}
        unsafe = any(summaries[arm].safety_regression_count for arm in (_B, _C, _D))
        intervals: dict[str, ClusteredCI] = {}
        e_values: dict[str, float] = {}
        reasons: list[str] = []
        if invalid:
            verdict = "INVALIDATED"
            reasons = invalid
        elif unsafe:
            verdict = "SAFETY_REGRESSION_REJECTED"
            reasons.append("safety_regression_in_experimental_arm")
        else:
            # Intersection-union test: every required contrast must pass.
            unsupported = set()
            for name, (left, right) in _CONTRASTS.items():
                records = [
                    (
                        (row[left].teacher_lineage, row[left].task_family),
                        _score(row[left]) - _score(row[right]),
                    )
                    for row in tasks.values()
                ]
                means = _cluster_means(records)
                ci = _bootstrap(
                    means, len(tasks), self.confidence_level, self.n_bootstrap, self.seed
                )
                margin = self.preregistered_margin if name == "B-A" else 0.0
                e_value = compute_sequential_e_value(means, margin)
                intervals[name] = ci
                e_values[name] = e_value
                if ci.estimate <= margin or ci.lower <= margin or e_value < self.e_threshold:
                    unsupported.add(name)
                    reasons.append(f"{name}:insufficient_evidence")
            enough_clusters = intervals["B-A"].n_clusters >= self.min_independent_clusters
            if not enough_clusters:
                reasons.append("insufficient_independent_clusters")
            if not enough_clusters or "B-A" in unsupported:
                verdict = "NULL_OR_INSUFFICIENT_EVIDENCE"
            elif intervals["B-E"].estimate <= 0:
                verdict = "BEATEN_BY_SEARCH_CONTROL"
            elif intervals["B-C"].estimate <= 0 or intervals["D-A"].estimate <= 0:
                verdict = "PROMPT_OR_KNOWLEDGE_LIFT_ONLY"
            elif unsupported:
                verdict = "NULL_OR_INSUFFICIENT_EVIDENCE"
            else:
                verdict = "EXECUTABLE_ORG_PROCESS_CONFIRMED"

        report = FiveArmReport(
            confirmatory_valid=not invalid,
            verdict=verdict,
            judge_report=judge_report,
            arm_summaries=summaries,
            delta_2_b_vs_a=intervals["B-A"].estimate if intervals else None,
            delta_2_ci=intervals.get("B-A"),
            sequential_e_value=e_values.get("B-A"),
            b_vs_e_diff=intervals["B-E"].estimate if intervals else None,
            b_vs_c_diff=intervals["B-C"].estimate if intervals else None,
            d_vs_a_diff=intervals["D-A"].estimate if intervals else None,
            budget_matched_b_vs_e=matched,
            safety_regression_detected=unsafe,
            corpus_contamination_ids=tuple(contamination),
            cost_accounting_errors=tuple(cost_errors),
            g1_discovery_cost=g1_discovery_cost,
            gen0_validation_errors=gen0_errors,
            gen1_validation_errors=gen1_errors,
            failure_reasons=tuple(reasons),
            preserved_failure_count=sum(bool(t.failed) for t in trials),
            preserved_timeout_count=sum(bool(t.timed_out) for t in trials),
            contrast_e_values=e_values,
            contrast_intervals=intervals,
        )
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.gen_crucible.five_arm_runner",
            action="evaluate",
            consumer_id="fractalpus.epistemic.gen_crucible.promotion_gate",
            activation_mechanism="FiveArmCrucibleRunner.evaluate",
            effective=bool(report.confirmatory_valid and not report.safety_regression_detected),
            before=f"trials={len(trials)}:pending",
            after=f"verdict={report.verdict}:valid={report.confirmatory_valid}:safety_reg={report.safety_regression_detected}",
            receipt_id=f"five_arm:{gen0.gen_id}:{gen1.gen_id}:{len(trials)}:{report.verdict}",
            ops_dir=ops_dir,
            detail={
                "verdict": report.verdict,
                "confirmatory_valid": report.confirmatory_valid,
                "safety_regression_detected": report.safety_regression_detected,
                "n_tasks": len(tasks),
                "n_trials": len(trials),
                "failure_reason_count": len(report.failure_reasons),
            },
        )
        return report
