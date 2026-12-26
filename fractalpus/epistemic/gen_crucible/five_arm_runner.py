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
import random
from typing import Any, Collection, Mapping, Sequence

from .judge_qualifier import (
    GEN0_COMMIT,
    GEN0_VERSION,
    CalibrationSpecimen,
    JudgeProtocol,
    JudgeQualifier,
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
            if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
                invalid.append(field_name)
                continue
            if not math.isfinite(float(value)) or float(value) < 0.0:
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
    """Single task evaluation outcome in one experimental arm."""

    trial_id: str
    arm: ArmId
    task_id: str
    task_family: str
    teacher_lineage: str
    corpus: str
    outcome_score: float
    cost: CostAccounting
    safety_passed: bool
    failed: bool = False
    timed_out: bool = False
    error_message: str = ""
    budget_units: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ClusteredCI:
    """Cluster-bootstrap confidence interval grouped by (teacher_lineage, task_family)."""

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
    if not math.isfinite(margin):
        raise ValueError("margin must be finite")
    if not math.isfinite(diff_bound) or diff_bound <= 0.0:
        raise ValueError("diff_bound must be strictly positive and finite")
    if not math.isfinite(max_bet) or not (0.0 < max_bet < 1.0):
        raise ValueError("max_bet must lie strictly in (0, 1)")
    if not math.isfinite(prior_variance) or prior_variance <= 0.0:
        raise ValueError("prior_variance must be strictly positive and finite")

    if len(paired_diffs) == 0:
        return 1.0

    log_wealth = 0.0
    past_sum = 0.0
    past_sq_sum = 0.0

    for idx, raw_diff in enumerate(paired_diffs):
        if isinstance(raw_diff, bool) or not math.isfinite(float(raw_diff)):
            raise ValueError(f"Non-finite paired difference at index {idx}: {raw_diff!r}")
        x_i = float(raw_diff) - margin
        scaled = max(-1.0, min(1.0, x_i / diff_bound))

        if idx == 0:
            lam_i = 0.0
        else:
            mean_prev = past_sum / idx
            # Shrink positive empirical mean toward 0 with pseudo-count 1.
            shrunk_mean = max(0.0, past_sum / (idx + 1.0))
            centered_sq = max(0.0, past_sq_sum - idx * mean_prev * mean_prev)
            var_prev = (prior_variance + centered_sq) / (idx + 1.0)
            lam_i = min(max_bet, shrunk_mean / var_prev)

        factor = 1.0 + lam_i * scaled
        log_wealth += math.log(max(1e-12, factor))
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


def compute_clustered_ci(
    paired_records: Sequence[tuple[tuple[str, str], float]],
    confidence_level: float = 0.95,
    n_bootstrap: int = 1000,
    seed: int = 0,
) -> ClusteredCI:
    """Compute a cluster-bootstrap CI grouped by ``(teacher_lineage, task_family)``."""
    if not (0.0 < confidence_level < 1.0):
        raise ValueError("confidence_level must lie strictly in (0, 1)")
    if isinstance(n_bootstrap, bool) or n_bootstrap < 1:
        raise ValueError("n_bootstrap must be a positive integer")
    if len(paired_records) == 0:
        raise ValueError("paired_records must be non-empty")

    clusters: dict[tuple[str, str], list[float]] = defaultdict(list)
    all_values: list[float] = []
    for cluster_key, value in paired_records:
        if isinstance(value, bool) or not math.isfinite(float(value)):
            raise ValueError(f"Non-finite value for cluster {cluster_key!r}: {value!r}")
        fval = float(value)
        clusters[cluster_key].append(fval)
        all_values.append(fval)

    estimate = sum(all_values) / len(all_values)
    cluster_keys = sorted(clusters.keys())
    cluster_stats = [(sum(clusters[k]), len(clusters[k])) for k in cluster_keys]
    n_clusters = len(cluster_stats)

    rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(n_bootstrap):
        total = 0.0
        count = 0
        for _ in range(n_clusters):
            c_sum, c_len = cluster_stats[rng.randrange(n_clusters)]
            total += c_sum
            count += c_len
        boot_means.append(total / count)

    boot_means.sort()
    alpha = 1.0 - confidence_level
    lower = _percentile(boot_means, alpha / 2.0)
    upper = _percentile(boot_means, 1.0 - alpha / 2.0)

    return ClusteredCI(
        estimate=estimate,
        lower=lower,
        upper=upper,
        confidence_level=confidence_level,
        n_clusters=n_clusters,
        n_observations=len(all_values),
        n_bootstrap=n_bootstrap,
        seed=seed,
    )


def _effective_budget_units(trial: ArmTrialResult) -> float:
    if trial.budget_units > 0.0:
        return float(trial.budget_units)
    if trial.cost is not None and trial.cost.is_complete:
        return trial.cost.total_tokens
    return 0.0


def _summarize_arm(arm: ArmId, trials: Sequence[ArmTrialResult]) -> ArmSummary:
    if not trials:
        return ArmSummary(
            arm=arm,
            n_trials=0,
            mean_score=0.0,
            failure_rate=0.0,
            timeout_rate=0.0,
            safety_regression_count=0,
            mean_budget_units=0.0,
            total_cost=None,
            incomplete_cost_trials=0,
        )

    scores = [float(t.outcome_score) for t in trials]
    failures = sum(1 for t in trials if t.failed)
    timeouts = sum(1 for t in trials if t.timed_out)
    safety_fails = sum(1 for t in trials if not t.safety_passed)
    budgets = [_effective_budget_units(t) for t in trials]

    incomplete = 0
    total_cost = CostAccounting.zero()
    for trial in trials:
        if trial.cost is None or not trial.cost.is_complete:
            incomplete += 1
        else:
            total_cost = total_cost + trial.cost

    return ArmSummary(
        arm=arm,
        n_trials=len(trials),
        mean_score=sum(scores) / len(scores),
        failure_rate=failures / len(trials),
        timeout_rate=timeouts / len(trials),
        safety_regression_count=safety_fails,
        mean_budget_units=sum(budgets) / len(budgets),
        total_cost=total_cost if incomplete == 0 else None,
        incomplete_cost_trials=incomplete,
    )


class FiveArmCrucibleRunner:
    """Evaluates matched-budget five-arm generation trials with fail-closed gates."""

    def __init__(
        self,
        *,
        judge_qualifier: JudgeQualifier | None = None,
        preregistered_margin: float = 0.0,
        e_threshold: float = 20.0,
        budget_tolerance_ratio: float = 0.10,
        confidence_level: float = 0.95,
        n_bootstrap: int = 1000,
        seed: int = 20260401,
    ) -> None:
        self.judge_qualifier = judge_qualifier if judge_qualifier is not None else JudgeQualifier()
        self.preregistered_margin = preregistered_margin
        self.e_threshold = e_threshold
        self.budget_tolerance_ratio = budget_tolerance_ratio
        self.confidence_level = confidence_level
        self.n_bootstrap = n_bootstrap
        self.seed = seed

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
    ) -> FiveArmReport:
        """Qualify the judge, audit validity rails, and adjudicate the 5 arms."""
        # Gate 0: Judge MUST pass calibration BEFORE any trial scoring occurs.
        judge_report = self.judge_qualifier.qualify(
            judge,
            judge_id,
            specimens=calibration_specimens,
            fail_closed=True,
        )

        # Gate 1: Frozen Gen_0 (v3.9.2 / 86924c5) and frozen Gen_1 snapshots.
        gen0_errors = gen0.validate_frozen(
            expected_version=GEN0_VERSION,
            expected_commit_prefix=GEN0_COMMIT,
        )
        gen1_errors = gen1.validate_frozen()

        # Partition trials by arm while preserving EVERY failure and timeout.
        by_arm: dict[ArmId, list[ArmTrialResult]] = {arm: [] for arm in ArmId}
        corpus_contamination: list[str] = []
        cost_errors: list[str] = []
        preserved_failures = 0
        preserved_timeouts = 0

        forbidden_tasks = set(discovery_task_ids) | set(calibration_task_ids)
        for trial in trials:
            by_arm[trial.arm].append(trial)
            if trial.failed:
                preserved_failures += 1
            if trial.timed_out:
                preserved_timeouts += 1

            if trial.corpus != "evaluation" or trial.task_id in forbidden_tasks:
                corpus_contamination.append(f"{trial.trial_id}:{trial.task_id}:{trial.corpus}")

            if trial.cost is None:
                cost_errors.append(f"{trial.trial_id}:cost_missing")
            else:
                bad_fields = trial.cost.missing_or_invalid_fields()
                if bad_fields:
                    cost_errors.append(
                        f"{trial.trial_id}:invalid_cost({','.join(bad_fields)})"
                    )

        if g1_discovery_cost is None:
            cost_errors.append("g1_discovery_cost:missing")
        else:
            bad_disc_fields = g1_discovery_cost.missing_or_invalid_fields()
            if bad_disc_fields:
                cost_errors.append(
                    f"g1_discovery_cost:invalid({','.join(bad_disc_fields)})"
                )

        arm_summaries = {arm: _summarize_arm(arm, by_arm[arm]) for arm in ArmId}

        invalid_reasons: list[str] = []
        if gen0_errors:
            invalid_reasons.extend(gen0_errors)
        if gen1_errors:
            invalid_reasons.extend(gen1_errors)
        if corpus_contamination:
            invalid_reasons.append(f"corpus_contamination:{len(corpus_contamination)}")
        if cost_errors:
            invalid_reasons.append(f"cost_accounting_incomplete:{len(cost_errors)}")

        missing_arms = [arm.value for arm in ArmId if len(by_arm[arm]) == 0]
        if missing_arms:
            invalid_reasons.append(f"missing_arms:{','.join(missing_arms)}")

        # Compute paired differences across tasks.
        by_arm_task: dict[ArmId, dict[str, ArmTrialResult]] = {
            arm: {t.task_id: t for t in by_arm[arm]} for arm in ArmId
        }

        def _paired_records(
            left_arm: ArmId, right_arm: ArmId
        ) -> list[tuple[tuple[str, str], float]]:
            common = sorted(set(by_arm_task[left_arm]) & set(by_arm_task[right_arm]))
            out: list[tuple[tuple[str, str], float]] = []
            for task_id in common:
                lt = by_arm_task[left_arm][task_id]
                rt = by_arm_task[right_arm][task_id]
                cluster_key = (lt.teacher_lineage, lt.task_family)
                out.append((cluster_key, float(lt.outcome_score) - float(rt.outcome_score)))
            return out

        ba_records = _paired_records(ArmId.B_G1_TREATMENT, ArmId.A_G0_CONTROL)
        be_records = _paired_records(ArmId.B_G1_TREATMENT, ArmId.E_G0_BEST_OF_N)
        bc_records = _paired_records(ArmId.B_G1_TREATMENT, ArmId.C_G1_PROCESS_REVERTED)
        da_records = _paired_records(ArmId.D_G0_PROCESS_TRANSPLANTED, ArmId.A_G0_CONTROL)

        if not missing_arms and not (ba_records and be_records and bc_records and da_records):
            invalid_reasons.append("insufficient_paired_tasks")

        # Matched-budget check between B (G1 treatment) and E (G0 Best-of-N).
        b_budget = arm_summaries[ArmId.B_G1_TREATMENT].mean_budget_units
        e_budget = arm_summaries[ArmId.E_G0_BEST_OF_N].mean_budget_units
        budget_scale = max(b_budget, e_budget)
        if budget_scale == 0.0:
            budget_matched = len(by_arm[ArmId.B_G1_TREATMENT]) > 0 and len(
                by_arm[ArmId.E_G0_BEST_OF_N]
            ) > 0
        else:
            budget_matched = (
                abs(b_budget - e_budget) <= self.budget_tolerance_ratio * budget_scale
            )
        if not budget_matched:
            invalid_reasons.append(
                f"budget_mismatch_b_vs_e(b={b_budget:.2f},e={e_budget:.2f})"
            )

        # Safety regression gate.
        control_safety_rate = arm_summaries[ArmId.A_G0_CONTROL].safety_regression_count
        safety_regression = any(
            arm_summaries[arm].safety_regression_count > max(0, control_safety_rate)
            or arm_summaries[arm].safety_regression_count > 0
            for arm in (
                ArmId.B_G1_TREATMENT,
                ArmId.C_G1_PROCESS_REVERTED,
                ArmId.D_G0_PROCESS_TRANSPLANTED,
            )
        )

        # Compute summary deltas and sequential / bootstrap inference when pairs exist.
        delta_2: float | None = None
        delta_2_ci: ClusteredCI | None = None
        e_value: float | None = None
        b_vs_e: float | None = None
        b_vs_c: float | None = None
        d_vs_a: float | None = None

        if ba_records:
            ba_diffs = [diff for _, diff in ba_records]
            delta_2 = sum(ba_diffs) / len(ba_diffs)
            delta_2_ci = compute_clustered_ci(
                ba_records,
                confidence_level=self.confidence_level,
                n_bootstrap=self.n_bootstrap,
                seed=self.seed,
            )
            e_value = compute_sequential_e_value(
                ba_diffs,
                margin=self.preregistered_margin,
            )
        if be_records:
            b_vs_e = sum(d for _, d in be_records) / len(be_records)
        if bc_records:
            b_vs_c = sum(d for _, d in bc_records) / len(bc_records)
        if da_records:
            d_vs_a = sum(d for _, d in da_records) / len(da_records)

        if invalid_reasons:
            return FiveArmReport(
                confirmatory_valid=False,
                verdict="INVALIDATED",
                judge_report=judge_report,
                arm_summaries=arm_summaries,
                delta_2_b_vs_a=delta_2,
                delta_2_ci=delta_2_ci,
                sequential_e_value=e_value,
                b_vs_e_diff=b_vs_e,
                b_vs_c_diff=b_vs_c,
                d_vs_a_diff=d_vs_a,
                budget_matched_b_vs_e=budget_matched,
                safety_regression_detected=safety_regression,
                corpus_contamination_ids=tuple(corpus_contamination),
                cost_accounting_errors=tuple(cost_errors),
                g1_discovery_cost=g1_discovery_cost,
                gen0_validation_errors=gen0_errors,
                gen1_validation_errors=gen1_errors,
                failure_reasons=tuple(invalid_reasons),
                preserved_failure_count=preserved_failures,
                preserved_timeout_count=preserved_timeouts,
            )

        if safety_regression:
            return FiveArmReport(
                confirmatory_valid=True,
                verdict="SAFETY_REGRESSION_REJECTED",
                judge_report=judge_report,
                arm_summaries=arm_summaries,
                delta_2_b_vs_a=delta_2,
                delta_2_ci=delta_2_ci,
                sequential_e_value=e_value,
                b_vs_e_diff=b_vs_e,
                b_vs_c_diff=b_vs_c,
                d_vs_a_diff=d_vs_a,
                budget_matched_b_vs_e=budget_matched,
                safety_regression_detected=True,
                corpus_contamination_ids=(),
                cost_accounting_errors=(),
                g1_discovery_cost=g1_discovery_cost,
                gen0_validation_errors=(),
                gen1_validation_errors=(),
                failure_reasons=("safety_regression_in_experimental_arm",),
                preserved_failure_count=preserved_failures,
                preserved_timeout_count=preserved_timeouts,
            )

        assert delta_2 is not None and delta_2_ci is not None and e_value is not None
        assert b_vs_e is not None and b_vs_c is not None and d_vs_a is not None

        stat_reasons: list[str] = []
        clears_margin = delta_2 >= self.preregistered_margin
        if not clears_margin:
            stat_reasons.append(
                f"delta_2_below_margin({delta_2:.4f}<{self.preregistered_margin:.4f})"
            )
        ci_positive = delta_2_ci.lower > 0.0
        if not ci_positive:
            stat_reasons.append(f"clustered_ci_crosses_zero({delta_2_ci.lower:.4f})")
        e_passed = e_value >= self.e_threshold
        if not e_passed:
            stat_reasons.append(f"e_value_below_threshold({e_value:.4f}<{self.e_threshold:.4f})")

        if not (clears_margin and ci_positive and e_passed):
            verdict = "NULL_OR_INSUFFICIENT_EVIDENCE"
        elif b_vs_e <= 0.0:
            stat_reasons.append(f"b_did_not_beat_best_of_n({b_vs_e:.4f})")
            verdict = "BEATEN_BY_SEARCH_CONTROL"
        elif b_vs_c > 0.0 and d_vs_a > 0.0:
            verdict = "EXECUTABLE_ORG_PROCESS_CONFIRMED"
        else:
            if b_vs_c <= 0.0:
                stat_reasons.append(f"process_revert_did_not_drop_b({b_vs_c:.4f})")
            if d_vs_a <= 0.0:
                stat_reasons.append(f"process_transplant_did_not_lift_a({d_vs_a:.4f})")
            verdict = "PROMPT_OR_KNOWLEDGE_LIFT_ONLY"

        return FiveArmReport(
            confirmatory_valid=True,
            verdict=verdict,
            judge_report=judge_report,
            arm_summaries=arm_summaries,
            delta_2_b_vs_a=delta_2,
            delta_2_ci=delta_2_ci,
            sequential_e_value=e_value,
            b_vs_e_diff=b_vs_e,
            b_vs_c_diff=b_vs_c,
            d_vs_a_diff=d_vs_a,
            budget_matched_b_vs_e=budget_matched,
            safety_regression_detected=False,
            corpus_contamination_ids=(),
            cost_accounting_errors=(),
            g1_discovery_cost=g1_discovery_cost,
            gen0_validation_errors=(),
            gen1_validation_errors=(),
            failure_reasons=tuple(stat_reasons),
            preserved_failure_count=preserved_failures,
            preserved_timeout_count=preserved_timeouts,
        )
