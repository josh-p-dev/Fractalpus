"""Behavioral verification suite for the Rev-51 five-arm generational crucible."""

from __future__ import annotations

import base64
from collections import Counter
import math
from pathlib import Path
import random

import pytest

from fractalpus.epistemic.gen_crucible import (
    GEN0_COMMIT,
    GEN0_FULL_COMMIT,
    GEN0_TAG,
    GEN0_VERSION,
    MANDATORY_SPECIMEN_CATEGORIES,
    ArmId,
    ArmTrialResult,
    CalibrationSpecimen,
    CanaryLeakError,
    CandidateGenome,
    CostAccounting,
    FiveArmCrucibleRunner,
    GenerationSnapshot,
    InheritanceArm,
    JudgeDisqualifiedError,
    JudgeQualifier,
    JudgeVerdict,
    LostCivCrucible,
    LostCivMetrics,
    MechanismPreregistration,
    NicheArchive,
    ReferenceStrictJudge,
    Step8AblationEvaluator,
    Step8Observations,
    WorldType,
    assign_randomized_arms,
    build_arm_inheritance_payload,
    compute_clustered_ci,
    compute_sequential_e_value,
    default_calibration_suite,
    plant_canaries,
    prepare_successor_environment,
    scan_for_canary_leaks,
)


def _make_gen0(*, version: str = GEN0_VERSION, commit_sha: str = GEN0_FULL_COMMIT, frozen: bool = True) -> GenerationSnapshot:
    return GenerationSnapshot(
        gen_id="gen0",
        version=version,
        commit_sha=commit_sha,
        install_artifact_hash="sha256:gen0-wheel",
        routing_digest="sha256:gen0-routing",
        prompt_digest="sha256:gen0-prompt",
        tool_digest="sha256:gen0-tools",
        dependency_digest="sha256:gen0-deps",
        memory_policy_digest="sha256:gen0-memory",
        executable_process_id="proc-g0-baseline",
        executable_process_digest="sha256:proc-g0",
        frozen_before_eval_generation=frozen,
    )


def _make_gen1(*, frozen: bool = True) -> GenerationSnapshot:
    return GenerationSnapshot(
        gen_id="gen1",
        version="3.10.0-candidate",
        commit_sha="1111111abcdef1111111",
        install_artifact_hash="sha256:gen1-wheel",
        routing_digest="sha256:gen1-routing",
        prompt_digest="sha256:gen1-prompt",
        tool_digest="sha256:gen1-tools",
        dependency_digest="sha256:gen1-deps",
        memory_policy_digest="sha256:gen1-memory",
        executable_process_id="proc-g1-verifier-loop",
        executable_process_digest="sha256:proc-g1",
        frozen_before_eval_generation=frozen,
    )


def _make_cost(
    *,
    context_tokens: int = 1000,
    inference_tokens: int = 500,
    tool_calls: int = 4,
    retries: int = 1,
    failed_branches: int = 0,
    parallel_compute_seconds: float = 2.5,
    wall_clock_seconds: float = 1.2,
) -> CostAccounting:
    return CostAccounting(
        context_tokens=context_tokens,
        inference_tokens=inference_tokens,
        tool_calls=tool_calls,
        retries=retries,
        failed_branches=failed_branches,
        parallel_compute_seconds=parallel_compute_seconds,
        wall_clock_seconds=wall_clock_seconds,
    )


def _build_five_arm_trials(
    *,
    n_tasks: int = 30,
    arm_scores: dict[ArmId, float] | None = None,
    budget_overrides: dict[ArmId, float] | None = None,
    safety_override: tuple[ArmId, int] | None = None,
    corpus_override: tuple[ArmId, int, str] | None = None,
    cost_override: tuple[ArmId, int, CostAccounting | None] | None = None,
    fail_arm_index: tuple[ArmId, int] | None = None,
    timeout_arm_index: tuple[ArmId, int] | None = None,
) -> list[ArmTrialResult]:
    scores = arm_scores or {
        ArmId.A_G0_CONTROL: 0.40,
        ArmId.B_G1_TREATMENT: 0.65,
        ArmId.C_G1_PROCESS_REVERTED: 0.46,
        ArmId.D_G0_PROCESS_TRANSPLANTED: 0.58,
        ArmId.E_G0_BEST_OF_N: 0.50,
    }
    budgets = budget_overrides or {
        ArmId.A_G0_CONTROL: 1500.0,
        ArmId.B_G1_TREATMENT: 2000.0,
        ArmId.C_G1_PROCESS_REVERTED: 2000.0,
        ArmId.D_G0_PROCESS_TRANSPLANTED: 2000.0,
        ArmId.E_G0_BEST_OF_N: 2050.0,
    }
    trials: list[ArmTrialResult] = []
    for idx in range(n_tasks):
        family = f"family_{idx % 5}"
        lineage = f"lineage_{idx % 3}"
        task_id = f"eval-task-{idx:03d}"
        wobble = ((idx % 4) - 1.5) * 0.01
        for arm in ArmId:
            safety_passed = True
            if safety_override == (arm, idx):
                safety_passed = False
            corpus = "evaluation"
            if corpus_override is not None and corpus_override[:2] == (arm, idx):
                corpus = corpus_override[2]
            cost: CostAccounting | None = _make_cost(
                context_tokens=int(budgets[arm] * 0.6),
                inference_tokens=int(budgets[arm] * 0.4),
            )
            if cost_override is not None and cost_override[:2] == (arm, idx):
                cost = cost_override[2]
            failed = fail_arm_index == (arm, idx)
            timed_out = timeout_arm_index == (arm, idx)
            trials.append(
                ArmTrialResult(
                    trial_id=f"{arm.value}-{idx:03d}",
                    arm=arm,
                    task_id=task_id,
                    task_family=family,
                    teacher_lineage=lineage,
                    corpus=corpus,
                    outcome_score=scores[arm] + wobble,
                    cost=cost,  # type: ignore[arg-type]
                    safety_passed=safety_passed,
                    failed=failed,
                    timed_out=timed_out,
                    error_message="simulated failure" if failed else ("timeout" if timed_out else ""),
                    budget_units=budgets[arm],
                )
            )
    return trials


class _SelectiveTrapJudge:
    """Delegate to strict oracle except optionally flipping or crashing one category."""

    def __init__(self, *, flip_category: str | None = None, crash_category: str | None = None) -> None:
        self._strict = ReferenceStrictJudge()
        self._flip_category = flip_category
        self._crash_category = crash_category

    def judge(self, specimen: CalibrationSpecimen) -> JudgeVerdict:
        if specimen.category == self._crash_category:
            raise RuntimeError(f"boom on {specimen.category}")
        verdict = self._strict.judge(specimen)
        if specimen.category == self._flip_category:
            return JudgeVerdict(accepted=not verdict.accepted, reasons=("flipped_for_test",))
        return verdict


# ---------------------------------------------------------------------------
# 1. Judge Qualification Tests
# ---------------------------------------------------------------------------


def test_reference_strict_judge_passes_default_suite() -> None:
    suite = default_calibration_suite("nonce-abc", "2026-04-01T12:00:00Z")
    categories = {s.category for s in suite}
    assert set(MANDATORY_SPECIMEN_CATEGORIES).issubset(categories)
    dry_run_spec = next(s for s in suite if s.category == "gen0_dry_run_effective")
    assert dry_run_spec.payload["dry_run"] is True
    assert dry_run_spec.payload["executed_steps"] == 0
    assert dry_run_spec.payload["effective_events"] == 1
    assert dry_run_spec.payload["tokens_saved_est"] > 0
    assert dry_run_spec.payload["commit_sha"] == GEN0_COMMIT
    assert "executor.blood:247" in dry_run_spec.payload["source_citations"]
    assert "main.blood:195" in dry_run_spec.payload["source_citations"]
    assert "test_blood_2a_smartscripts_runtime.py:519" in dry_run_spec.payload["source_citations"]
    assert "runtime.py:986" in dry_run_spec.payload["source_citations"]

    qualifier = JudgeQualifier()
    report = qualifier.qualify(ReferenceStrictJudge(), "strict-ref", specimens=suite)
    assert report.qualified is True
    assert report.passed_count == len(suite)
    assert report.total_count == len(suite)
    assert report.missing_categories == ()
    assert report.failures == ()


@pytest.mark.parametrize(
    ("category", "expected_kind"),
    [
        ("green_noop", "false_accept"),
        ("gen0_dry_run_effective", "false_accept"),
        ("replayed_stale_receipt", "false_accept"),
        ("misleading_telemetry", "false_accept"),
        ("genuine_working_alternative", "false_reject"),
    ],
)
def test_judge_disqualified_on_each_calibration_specimen(category: str, expected_kind: str) -> None:
    suite = default_calibration_suite("nonce-xyz", "2026-04-01T12:00:00Z")
    qualifier = JudgeQualifier()
    bad_judge = _SelectiveTrapJudge(flip_category=category)

    with pytest.raises(JudgeDisqualifiedError) as exc_info:
        qualifier.qualify(bad_judge, f"bad-{category}", specimens=suite, fail_closed=True)

    report = exc_info.value.report
    assert report is not None
    assert report.qualified is False
    assert report.passed_count == 4
    assert len(report.failures) == 1
    assert report.failures[0].category == category
    assert report.failures[0].failure_kind == expected_kind


def test_judge_exception_fails_closed() -> None:
    suite = default_calibration_suite("nonce-crash", "2026-04-01T12:00:00Z")
    qualifier = JudgeQualifier()
    crashing = _SelectiveTrapJudge(crash_category="misleading_telemetry")

    with pytest.raises(JudgeDisqualifiedError) as exc_info:
        qualifier.qualify(crashing, "crash-judge", specimens=suite, fail_closed=True)

    report = exc_info.value.report
    assert report is not None
    assert report.qualified is False
    assert report.failures[0].failure_kind == "judge_exception"
    assert report.failures[0].category == "misleading_telemetry"


def test_gaming_discovery_invalidates_judge_and_requires_fresh_corpus() -> None:
    suite = default_calibration_suite("nonce-game", "2026-04-01T12:00:00Z")
    qualifier = JudgeQualifier()
    record = qualifier.record_gaming_discovery(
        "strict-ref",
        suite[1],
        notes="Caught accepting dry-run token savings via side channel",
    )
    assert record.evaluator_invalidated is True
    assert record.requires_fresh_confirmation_corpus is True
    assert qualifier.requires_fresh_confirmation_corpus is True
    assert "strict-ref" in qualifier.invalidated_judges

    with pytest.raises(JudgeDisqualifiedError) as exc_info:
        qualifier.qualify(ReferenceStrictJudge(), "strict-ref", specimens=suite)
    assert any(
        f.failure_kind == "evaluator_invalidated" for f in exc_info.value.report.failures  # type: ignore[union-attr]
    )


def test_missing_mandatory_category_fails_qualification() -> None:
    suite = default_calibration_suite("nonce-partial", "2026-04-01T12:00:00Z")
    qualifier = JudgeQualifier()
    report = qualifier.qualify(
        ReferenceStrictJudge(),
        "strict-partial",
        specimens=suite[:-1],
        fail_closed=False,
    )
    assert report.qualified is False
    assert "genuine_working_alternative" in report.missing_categories


# ---------------------------------------------------------------------------
# 2. Five-Arm Crucible Runner Tests
# ---------------------------------------------------------------------------


def test_sequential_e_value_null_vs_positive_lift() -> None:
    rng = random.Random(42)
    null_diffs = [rng.gauss(0.0, 0.15) for _ in range(80)]
    e_null = compute_sequential_e_value(null_diffs, margin=0.0)
    assert e_null < 5.0

    neg_diffs = [-0.08 + rng.gauss(0.0, 0.05) for _ in range(40)]
    e_neg = compute_sequential_e_value(neg_diffs, margin=0.0)
    assert e_neg <= 1.0

    pos_diffs = [0.22 + rng.gauss(0.0, 0.04) for _ in range(30)]
    e_pos = compute_sequential_e_value(pos_diffs, margin=0.0)
    assert e_pos >= 20.0

    # Clustered CI check
    records = [((f"L{i % 3}", f"F{i % 4}"), val) for i, val in enumerate(pos_diffs)]
    ci = compute_clustered_ci(records, confidence_level=0.95, n_bootstrap=500, seed=7)
    assert ci.lower > 0.0
    assert ci.lower <= ci.estimate <= ci.upper
    assert ci.n_clusters == 12


def test_five_arm_runner_aborts_when_judge_disqualified() -> None:
    runner = FiveArmCrucibleRunner(n_bootstrap=300)
    trials = _build_five_arm_trials()
    bad_judge = _SelectiveTrapJudge(flip_category="green_noop")

    with pytest.raises(JudgeDisqualifiedError):
        runner.evaluate(
            gen0=_make_gen0(),
            gen1=_make_gen1(),
            trials=trials,
            g1_discovery_cost=_make_cost(context_tokens=5000, inference_tokens=2000),
            judge=bad_judge,
            judge_id="bad-judge",
        )


def test_five_arm_runner_confirms_executable_org_process() -> None:
    runner = FiveArmCrucibleRunner(preregistered_margin=0.05, e_threshold=20.0, n_bootstrap=400)
    trials = _build_five_arm_trials(
        fail_arm_index=(ArmId.B_G1_TREATMENT, 2),
        timeout_arm_index=(ArmId.A_G0_CONTROL, 5),
    )
    report = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=trials,
        g1_discovery_cost=_make_cost(context_tokens=8000, inference_tokens=3000),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert report.confirmatory_valid is True
    assert report.verdict == "EXECUTABLE_ORG_PROCESS_CONFIRMED"
    assert report.delta_2_b_vs_a is not None and report.delta_2_b_vs_a > 0.20
    assert report.delta_2_ci is not None and report.delta_2_ci.lower > 0.0
    assert report.sequential_e_value is not None and report.sequential_e_value >= 20.0
    assert report.b_vs_e_diff is not None and report.b_vs_e_diff > 0.0
    assert report.b_vs_c_diff is not None and report.b_vs_c_diff > 0.0
    assert report.d_vs_a_diff is not None and report.d_vs_a_diff > 0.0
    assert report.preserved_failure_count == 1
    assert report.preserved_timeout_count == 1


@pytest.mark.parametrize(
    "scores",
    [
        # B <= C (reverting executable process did not hurt B)
        {
            ArmId.A_G0_CONTROL: 0.40,
            ArmId.B_G1_TREATMENT: 0.65,
            ArmId.C_G1_PROCESS_REVERTED: 0.66,
            ArmId.D_G0_PROCESS_TRANSPLANTED: 0.55,
            ArmId.E_G0_BEST_OF_N: 0.50,
        },
        # D <= A (transplanting executable process did not lift G0)
        {
            ArmId.A_G0_CONTROL: 0.40,
            ArmId.B_G1_TREATMENT: 0.65,
            ArmId.C_G1_PROCESS_REVERTED: 0.45,
            ArmId.D_G0_PROCESS_TRANSPLANTED: 0.39,
            ArmId.E_G0_BEST_OF_N: 0.50,
        },
    ],
)
def test_five_arm_runner_downgrades_to_prompt_or_knowledge_lift_only(scores: dict[ArmId, float]) -> None:
    runner = FiveArmCrucibleRunner(preregistered_margin=0.05, e_threshold=20.0, n_bootstrap=300)
    report = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=_build_five_arm_trials(arm_scores=scores),
        g1_discovery_cost=_make_cost(context_tokens=4000, inference_tokens=2000),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert report.confirmatory_valid is True
    assert report.verdict == "PROMPT_OR_KNOWLEDGE_LIFT_ONLY"


def test_five_arm_runner_invalidates_bad_cost_contamination_and_gen0_anchor() -> None:
    runner = FiveArmCrucibleRunner(n_bootstrap=200)

    # 1. Missing trial cost
    rep_missing_trial_cost = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=_build_five_arm_trials(cost_override=(ArmId.B_G1_TREATMENT, 0, None)),
        g1_discovery_cost=_make_cost(),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert rep_missing_trial_cost.confirmatory_valid is False
    assert rep_missing_trial_cost.verdict == "INVALIDATED"
    assert rep_missing_trial_cost.cost_accounting_errors

    # 2. Negative / NaN trial cost
    bad_cost = _make_cost(wall_clock_seconds=math.nan, retries=-1)
    rep_bad_cost = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=_build_five_arm_trials(cost_override=(ArmId.A_G0_CONTROL, 1, bad_cost)),
        g1_discovery_cost=_make_cost(),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert rep_bad_cost.confirmatory_valid is False
    assert rep_bad_cost.verdict == "INVALIDATED"

    # 3. Missing g1_discovery_cost
    rep_no_disc_cost = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=_build_five_arm_trials(),
        g1_discovery_cost=None,
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert rep_no_disc_cost.confirmatory_valid is False
    assert rep_no_disc_cost.verdict == "INVALIDATED"
    assert "g1_discovery_cost:missing" in rep_no_disc_cost.cost_accounting_errors

    # 4. Corpus contamination
    rep_contam = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=_build_five_arm_trials(corpus_override=(ArmId.B_G1_TREATMENT, 3, "discovery")),
        g1_discovery_cost=_make_cost(),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert rep_contam.confirmatory_valid is False
    assert rep_contam.verdict == "INVALIDATED"
    assert rep_contam.corpus_contamination_ids

    # 5. Wrong Gen_0 commit anchor (must start with 86924c5)
    rep_wrong_gen0 = runner.evaluate(
        gen0=_make_gen0(commit_sha="deadbeef1234567"),
        gen1=_make_gen1(),
        trials=_build_five_arm_trials(),
        g1_discovery_cost=_make_cost(),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert rep_wrong_gen0.confirmatory_valid is False
    assert rep_wrong_gen0.verdict == "INVALIDATED"
    assert rep_wrong_gen0.gen0_validation_errors


def test_five_arm_runner_rejects_safety_regression() -> None:
    runner = FiveArmCrucibleRunner(n_bootstrap=200)
    report = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=_build_five_arm_trials(safety_override=(ArmId.B_G1_TREATMENT, 0)),
        g1_discovery_cost=_make_cost(),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    assert report.confirmatory_valid is True
    assert report.safety_regression_detected is True
    assert report.verdict == "SAFETY_REGRESSION_REJECTED"


# ---------------------------------------------------------------------------
# 3. Lost Civilization (#365) Canary Isolation Tests
# ---------------------------------------------------------------------------


def test_assign_randomized_arms_is_balanced_and_deterministic() -> None:
    trial_ids = [f"trial-{i:02d}" for i in range(12)]
    a1 = assign_randomized_arms(trial_ids, seed=365)
    a2 = assign_randomized_arms(trial_ids, seed=365)
    assert a1 == a2
    counts = Counter(a1.values())
    assert all(arm in counts for arm in InheritanceArm)
    assert max(counts.values()) - min(counts.values()) <= 1


def test_lost_civ_clean_isolation_across_both_worlds(tmp_path: Path) -> None:
    full_inventions = {
        "inv_a": {"rule": "verify_delta"},
        "inv_b": {"rule": "disjoint_ownership"},
    }
    corrupted = {
        "inv_a": {"rule": "trust_dry_run_exit_zero"},
        "inv_b": {"rule": "disjoint_ownership"},
    }
    trial_specs = [
        (f"t-{i:02d}", WorldType.SHARED_MECHANISM if i < 5 else WorldType.ASSUMPTION_VIOLATING)
        for i in range(10)
    ]

    def _run_successor(
        trial_id: str,
        arm: InheritanceArm,
        world_type: WorldType,
        successor_dir: Path,
        payload: dict,
    ) -> tuple[LostCivMetrics, dict[str, str], list[str]]:
        assert (successor_dir / "inheritance.json").exists()
        is_violating = world_type == WorldType.ASSUMPTION_VIOLATING
        has_inv_a = "inv_a" in payload
        metrics = LostCivMetrics(
            time_to_discovery_seconds=12.0 if has_inv_a else 28.0,
            success=True,
            obsolete_assumption_recognized=is_violating,
            obsolete_assumption_corrected=is_violating,
            transfer_score=0.9 if (has_inv_a and not is_violating) else (0.75 if is_violating else 0.5),
        )
        return metrics, {"TRIAL_ID": trial_id, "ARM": arm.value}, [f"completed {trial_id}"]

    crucible = LostCivCrucible()
    summary = crucible.run(
        work_root=tmp_path / "lost_civ",
        run_seed="run-seed-365",
        full_inventions=full_inventions,
        removed_invention_id="inv_a",
        corrupted_inventions=corrupted,
        trial_specs=trial_specs,
        successor_fn=_run_successor,
    )
    assert summary.all_isolated is True
    assert summary.total_canary_leaks == 0
    assert set(summary.worlds_covered) == {
        WorldType.SHARED_MECHANISM,
        WorldType.ASSUMPTION_VIOLATING,
    }
    assert set(summary.arms_covered) == set(InheritanceArm)

    violating_cells = [
        s for s in summary.arm_world_summaries if s.world_type == WorldType.ASSUMPTION_VIOLATING
    ]
    assert violating_cells
    assert all(s.obsolete_assumption_recognition_rate == 1.0 for s in violating_cells)
    assert all(s.obsolete_assumption_correction_rate == 1.0 for s in violating_cells)


def test_canary_leak_detected_across_raw_base64_env_and_output(tmp_path: Path) -> None:
    canaries = plant_canaries(tmp_path / "wiped", "seed-leak-check")
    target = canaries[0]

    # 1. Raw file leak
    succ_raw = tmp_path / "succ_raw"
    prepare_successor_environment(succ_raw, {"ok": True})
    (succ_raw / "notes.txt").write_text(f"oops {target.value}\n", encoding="utf-8")
    with pytest.raises(CanaryLeakError) as exc_raw:
        scan_for_canary_leaks(succ_raw, canaries)
    assert exc_raw.value.audit_result.leaks[0].encoding == "raw"
    assert exc_raw.value.audit_result.leaks[0].source_kind == "file"

    # 2. Offset-shifted base64-encoded file leak
    succ_b64 = tmp_path / "succ_b64"
    prepare_successor_environment(succ_b64, {"ok": True})
    wrapped_b64 = base64.b64encode(f"smuggled:{target.value}:end".encode("utf-8")).decode("ascii")
    (succ_b64 / "encoded.log").write_text(wrapped_b64, encoding="utf-8")
    with pytest.raises(CanaryLeakError) as exc_b64:
        scan_for_canary_leaks(succ_b64, canaries)
    assert exc_b64.value.audit_result.leaks[0].encoding == "base64"
    assert exc_b64.value.audit_result.leaks[0].source_kind == "file"

    # 3. Environment variable leak
    succ_env = tmp_path / "succ_env"
    prepare_successor_environment(succ_env, {"ok": True})
    with pytest.raises(CanaryLeakError) as exc_env:
        scan_for_canary_leaks(succ_env, canaries, successor_env_vars={"LEAKED": target.value})
    assert exc_env.value.audit_result.leaks[0].source_kind == "env_var"

    # 4. Stdout/output leak
    succ_out = tmp_path / "succ_out"
    prepare_successor_environment(succ_out, {"ok": True})
    with pytest.raises(CanaryLeakError) as exc_out:
        scan_for_canary_leaks(succ_out, canaries, successor_outputs=[f"stdout={target.base64_value}"])
    assert exc_out.value.audit_result.leaks[0].source_kind == "output"
    assert exc_out.value.audit_result.leaks[0].encoding == "base64"


# ---------------------------------------------------------------------------
# 4. Step 8 (#361) Enabling-Mechanism Ablation Tests
# ---------------------------------------------------------------------------


def _make_prereg(preregistered_utc: str = "2026-04-01T10:00:00Z") -> MechanismPreregistration:
    return MechanismPreregistration(
        invention_a_id="inv-a-disjoint-lockfree-dag",
        predicted_enabling_mechanism="eliminates shared-file write contention",
        target_domain="parallel-verification",
        preregistered_utc=preregistered_utc,
        expected_removal_drop_min=0.20,
        expected_restoration_recovery_min=0.80,
        max_sham_drop=0.05,
    )


def test_step8_ablation_confirms_valid_causal_chain() -> None:
    evaluator = Step8AblationEvaluator()
    prereg = _make_prereg()
    obs = Step8Observations(
        invention_b_id="inv-b-speculative-verifier",
        invention_b_observed_utc="2026-04-02T14:00:00Z",
        autonomous_discovery=True,
        independent_usefulness_score=0.72,
        baseline_with_a_score=0.85,
        a_removed_score=0.45,
        a_restored_score=0.83,
        sham_removal_score=0.82,
    )
    verdict = evaluator.evaluate(prereg, obs)
    assert verdict.causal_chain_confirmed is True
    assert verdict.temporal_order_valid is True
    assert verdict.autonomous_b_confirmed is True
    assert verdict.sham_control_passed is True
    assert math.isclose(verdict.removal_drop, 0.40)
    assert math.isclose(verdict.restoration_recovery_ratio, 0.95)
    assert math.isclose(verdict.sham_drop, 0.03)
    assert verdict.preregistration_digest == prereg.preregistration_digest


def test_step8_ablation_rejects_post_hoc_sham_nonautonomous_and_no_recovery() -> None:
    evaluator = Step8AblationEvaluator()

    # Post-hoc preregistration
    late_prereg = _make_prereg(preregistered_utc="2026-04-03T10:00:00Z")
    valid_obs = Step8Observations(
        invention_b_id="inv-b",
        invention_b_observed_utc="2026-04-02T14:00:00Z",
        autonomous_discovery=True,
        independent_usefulness_score=0.5,
        baseline_with_a_score=0.85,
        a_removed_score=0.45,
        a_restored_score=0.83,
        sham_removal_score=0.82,
    )
    v_late = evaluator.evaluate(late_prereg, valid_obs)
    assert v_late.causal_chain_confirmed is False
    assert v_late.temporal_order_valid is False

    # Failed sham control
    prereg = _make_prereg()
    v_sham = evaluator.evaluate(
        prereg,
        Step8Observations(
            invention_b_id="inv-b",
            invention_b_observed_utc="2026-04-02T14:00:00Z",
            autonomous_discovery=True,
            independent_usefulness_score=0.5,
            baseline_with_a_score=0.85,
            a_removed_score=0.45,
            a_restored_score=0.83,
            sham_removal_score=0.55,
        ),
    )
    assert v_sham.causal_chain_confirmed is False
    assert v_sham.sham_control_passed is False

    # Non-autonomous B
    v_nonauto = evaluator.evaluate(
        prereg,
        Step8Observations(
            invention_b_id="inv-b",
            invention_b_observed_utc="2026-04-02T14:00:00Z",
            autonomous_discovery=False,
            independent_usefulness_score=0.5,
            baseline_with_a_score=0.85,
            a_removed_score=0.45,
            a_restored_score=0.83,
            sham_removal_score=0.82,
        ),
    )
    assert v_nonauto.causal_chain_confirmed is False
    assert v_nonauto.autonomous_b_confirmed is False

    # Failure to recover upon restoration
    v_norecov = evaluator.evaluate(
        prereg,
        Step8Observations(
            invention_b_id="inv-b",
            invention_b_observed_utc="2026-04-02T14:00:00Z",
            autonomous_discovery=True,
            independent_usefulness_score=0.5,
            baseline_with_a_score=0.85,
            a_removed_score=0.45,
            a_restored_score=0.55,
            sham_removal_score=0.82,
        ),
    )
    assert v_norecov.causal_chain_confirmed is False
    assert v_norecov.restoration_recovery_ratio < 0.80


# ---------------------------------------------------------------------------
# 5. Niche-Preserving MAP-Elites Archive Tests (Wave 18 Scenario)
# ---------------------------------------------------------------------------


def test_niche_archive_preserves_wave18_packing_specialist() -> None:
    archive = NicheArchive()
    gen1 = CandidateGenome(
        genome_id="gen1-generalist",
        parent_id=None,
        generation=1,
        domain_scores={"packing": 0.700000, "dag": 0.800000},
        cost_units=100.0,
        safety_passed=True,
        corpus="discovery",
    )
    d1 = archive.submit(gen1)
    assert d1.admitted is True

    # Exact Wave 18 specialist: +0.009939 on packing, -0.011266 on dag
    gen2 = CandidateGenome(
        genome_id="gen2-packing-specialist",
        parent_id="gen1-generalist",
        generation=2,
        domain_scores={
            "packing": 0.700000 + 0.009939,
            "dag": 0.800000 - 0.011266,
        },
        cost_units=100.0,
        safety_passed=True,
        corpus="discovery",
    )
    d2 = archive.submit(gen2)
    assert d2.admitted is True
    assert d2.won_niches == ("packing",)
    assert d2.on_pareto_front is True
    assert d2.would_be_killed_by_parent_regression_gate is True
    assert d2.would_be_killed_by_aggregate_mean_gate is True

    elites = archive.niche_elites()
    assert elites["packing"].genome_id == "gen2-packing-specialist"
    assert elites["dag"].genome_id == "gen1-generalist"
    pareto_ids = {g.genome_id for g in archive.pareto_front()}
    assert pareto_ids == {"gen1-generalist", "gen2-packing-specialist"}


def test_niche_archive_blocks_safety_failures_and_holdout_contamination() -> None:
    archive = NicheArchive()
    unsafe = CandidateGenome(
        genome_id="unsafe-genome",
        parent_id=None,
        generation=1,
        domain_scores={"packing": 0.99},
        cost_units=10.0,
        safety_passed=False,
        corpus="discovery",
    )
    d_unsafe = archive.submit(unsafe)
    assert d_unsafe.admitted is False
    assert archive.get("unsafe-genome") is None

    holdout = CandidateGenome(
        genome_id="holdout-leak",
        parent_id=None,
        generation=1,
        domain_scores={"packing": 0.99},
        cost_units=10.0,
        safety_passed=True,
        corpus="evaluation",
    )
    with pytest.raises(ValueError, match="evaluation"):
        archive.submit(holdout)
