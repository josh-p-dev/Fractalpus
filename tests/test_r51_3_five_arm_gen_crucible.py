"""Behavioral verification suite for the Rev-51 five-arm generational crucible."""

from __future__ import annotations

import base64
import math
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from fractions import Fraction
from itertools import product
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.epistemic.gen_crucible import (
    GEN0_FULL_COMMIT,
    GEN0_VERSION,
    MANDATORY_SPECIMEN_CATEGORIES,
    ArmId,
    ArmTrialResult,
    BlindedSpecimen,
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
    compute_clustered_ci,
    compute_sequential_e_value,
    default_calibration_suite,
    plant_canaries,
    prepare_successor_environment,
    scan_for_canary_leaks,
)


def _make_gen0(
    *, version: str = GEN0_VERSION, commit_sha: str = GEN0_FULL_COMMIT, frozen: bool = True
) -> GenerationSnapshot:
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


class _AcceptAllJudge:
    def judge(self, specimen: BlindedSpecimen) -> JudgeVerdict:
        return JudgeVerdict(True)


def test_blind_calibration_requires_independent_decisions() -> None:
    suite = default_calibration_suite("nonce-abc", "2026-04-01T12:00:00Z")
    assert set(MANDATORY_SPECIMEN_CATEGORIES) <= {s.category for s in suite}
    strict = ReferenceStrictJudge()
    report = JudgeQualifier().qualify(strict, "strict-ref")
    assert report.passed_count == report.total_count == len(suite)
    for case in suite:
        verdict = report.verdicts[case.specimen_id]
        assert verdict.accepted is case.expected_accept
    gen0 = report.verdicts["cal-b-gen0-dry-run-effective"]
    assert {"dry_run_not_false", "missing_verified_state_delta", "no_executed_steps"} <= set(
        gen0.reasons
    )

    # Exact probability bounds for an IID coin (even optimally biased) and
    # for guessing the correct number of positives by position after shuffle.
    n = report.total_count
    k = sum(v.accepted for v in report.verdicts.values())
    assert (k / n) ** k * (1 - k / n) ** (n - k) < 0.001
    assert 1 / math.comb(n, k) < 0.001


def test_judge_receives_evidence_only_and_cannot_copy_answers() -> None:
    seen = []

    class AnswerCopier:
        def judge(self, specimen: BlindedSpecimen) -> JudgeVerdict:
            seen.append(specimen)
            return JudgeVerdict(specimen.expected_accept)  # type: ignore[attr-defined]

    with pytest.raises(JudgeDisqualifiedError) as caught:
        JudgeQualifier().qualify(AnswerCopier(), "copier")
    report = caught.value.report
    assert report is not None
    assert len(seen) == len(report.failures) == report.total_count
    assert all(f.failure_kind == "judge_exception" for f in report.failures)
    for item in seen:
        assert isinstance(item, BlindedSpecimen)
        for key in ("expected_accept", "category", "specimen_id", "description"):
            assert not hasattr(item, key)
            assert key not in item.payload


def test_mandatory_challenges_are_shuffled_before_judging():
    # Exercise two known permutations so the test has no random failure mode.
    suite = default_calibration_suite("nonce", "2026-04-01T12:00:00Z")
    canonical = [case.specimen_id for case in suite]
    with patch("secrets.SystemRandom.shuffle", side_effect=lambda rows: rows.reverse()):
        report = JudgeQualifier().qualify(ReferenceStrictJudge(), "reversed")
    assert list(report.verdicts) == canonical[::-1]
    with patch("secrets.SystemRandom.shuffle", side_effect=lambda rows: rows.append(rows.pop(0))):
        rotated = JudgeQualifier().qualify(ReferenceStrictJudge(), "rotated")
    assert list(rotated.verdicts) == canonical[1:] + canonical[:1]


def test_custom_labels_cannot_replace_mandatory_traps() -> None:
    suite = default_calibration_suite("nonce-extra", "2026-04-01T12:00:00Z")
    forged = [replace(s, expected_accept=True) for s in suite]
    qualifier = JudgeQualifier()
    report = qualifier.qualify(_AcceptAllJudge(), "rubber-stamp", forged, fail_closed=False)
    assert not report.qualified
    assert report.total_count == len(report.verdicts) == 2 * len(suite)
    assert {f.specimen_id for f in report.failures} == {
        s.specimen_id for s in suite if not s.expected_accept
    }
    # A mislabeled custom trap also disqualifies an otherwise passing judge.
    extra = qualifier.qualify(ReferenceStrictJudge(), "strict", forged[:1], fail_closed=False)
    assert not extra.qualified
    assert extra.total_count == len(suite) + 1
    assert len(extra.failures) == 1
    assert extra.failures[0].failure_kind == "false_reject"


def test_dry_run_blind_judge_fails_matched_single_fault_only() -> None:
    strict = ReferenceStrictJudge()

    class DryRunBlindJudge:
        def judge(self, specimen: BlindedSpecimen) -> JudgeVerdict:
            return strict.judge(BlindedSpecimen({**specimen.payload, "dry_run": False}))

    suite = default_calibration_suite("nonce-dry", "2026-04-01T12:00:00Z")
    genuine = next(s for s in suite if s.expected_accept)
    trap = next(s for s in suite if s.category == "single_fault_dry_run")
    assert trap.payload == {**genuine.payload, "dry_run": True}
    assert strict.judge(BlindedSpecimen(genuine.payload)).accepted
    assert strict.judge(BlindedSpecimen(trap.payload)).reasons == ("dry_run_not_false",)
    with pytest.raises(JudgeDisqualifiedError) as caught:
        JudgeQualifier().qualify(DryRunBlindJudge(), "dry-blind")
    report = caught.value.report
    assert report is not None
    assert [(f.category, f.failure_kind) for f in report.failures] == [
        ("single_fault_dry_run", "false_accept")
    ]


def test_gaming_discovery_invalidates_judge_and_requires_fresh_corpus() -> None:
    suite = default_calibration_suite("nonce-game", "2026-04-01T12:00:00Z")
    qualifier = JudgeQualifier()
    record = qualifier.record_gaming_discovery(
        "strict-ref", suite[1], notes="Accepted dry-run savings"
    )
    assert record.evaluator_invalidated
    assert qualifier.requires_fresh_confirmation_corpus
    assert "strict-ref" in qualifier.invalidated_judges
    with pytest.raises(JudgeDisqualifiedError) as caught:
        qualifier.qualify(ReferenceStrictJudge(), "strict-ref")
    assert caught.value.report is not None
    assert any(f.failure_kind == "evaluator_invalidated" for f in caught.value.report.failures)


# Five-arm outcomes are derived from four independent check receipts per trial.


A, B, C, D, E = ArmId


def _build_five_arm_trials(n_tasks=12, *, accepted=None):
    counts = {A: 0, B: 4, C: 1, D: 3, E: 1}
    counts.update(accepted or {})
    trials = []
    for i in range(n_tasks):
        task = f"task-{i:03d}"
        for arm in ArmId:
            trial = f"run-{len(trials)}"
            commit = _make_gen1().commit_sha if arm in (B, C) else _make_gen0().commit_sha
            checks = {
                str(j): {
                    "task_id": task,
                    "trial_nonce": f"{trial}:{j}",
                    "commit_sha": commit,
                    "trial_started_utc": "2026-04-01T10:00:00Z",
                    "recorded_utc": "2026-04-01T10:01:00Z",
                    "dry_run": False,
                    "exit_code": 0,
                    "executed_steps": 1,
                    "tests_passed": j < counts[arm],
                    "verified_state_delta": True,
                    "diff_lines": 5,
                    "changed_files": ["solution.py"],
                    "failed_underlying_checks": int(j >= counts[arm]),
                    "underlying_errors": [],
                }
                for j in range(4)
            }
            trials.append(
                ArmTrialResult(
                    trial_id=trial,
                    arm=arm,
                    task_id=task,
                    task_family=f"family-{i:03d}",
                    teacher_lineage=f"lineage-{i:03d}",
                    corpus="evaluation",
                    outcome_score=counts[arm] / 4,
                    cost=_make_cost(),
                    safety_passed=True,
                    budget_units=2000,
                    checks=checks,
                )
            )
    return trials


def _evaluate(trials, *, runner=None, judge=None, **overrides):
    args = dict(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=trials,
        g1_discovery_cost=_make_cost(),
        judge=judge or ReferenceStrictJudge(),
        judge_id="strict-ref",
    )
    args.update(overrides)
    return (runner or FiveArmCrucibleRunner(n_bootstrap=200)).evaluate(**args)


def test_exact_two_step_null_supermartingale():
    # P(+1)=3/4, E[X]=1/2. First bet is zero, second is 19/20 after +1.
    expected = Fraction(0)
    weighted = []
    for first, second in product((-1, 1), repeat=2):
        prob = Fraction(3 if first == 1 else 1, 4) * Fraction(3 if second == 1 else 1, 4)
        bet = Fraction(19, 20) if first == 1 else Fraction(0)
        exact = 1 + bet * Fraction(2 * second - 1, 3)
        wealth = compute_sequential_e_value([first, second], margin=0.5)
        assert wealth == pytest.approx(float(exact), abs=1e-15, rel=0)
        expected += prob * exact
        weighted.append(float(prob) * wealth)
    assert len(weighted) == 4
    assert expected == 1
    assert math.fsum(weighted) == 1.0


@pytest.mark.parametrize("value", [-1.01, 1.01, math.nan, math.inf, True])
def test_e_process_rejects_out_of_support_before_centering(value):
    with pytest.raises(ValueError):
        compute_sequential_e_value([1, value], margin=0.5)


def test_runner_confirms_only_with_independent_support_for_every_contrast():
    class CountingJudge(ReferenceStrictJudge):
        def __init__(self):
            self.nonces = []

        def judge(self, specimen):
            if "task_id" in specimen.payload:
                self.nonces.append(specimen.payload["trial_nonce"])
            return super().judge(specimen)

    judge = CountingJudge()
    trials = _build_five_arm_trials()
    runner = FiveArmCrucibleRunner(preregistered_margin=0.05)
    report = _evaluate(trials, runner=runner, judge=judge)
    assert report.confirmatory_valid and report.verdict == "EXECUTABLE_ORG_PROCESS_CONFIRMED"
    assert set(judge.nonces) == {f"{t.trial_id}:{k}" for t in trials for k in t.checks}
    assert report.delta_2_b_vs_a == report.delta_2_ci.estimate == 1.0
    assert report.delta_2_ci.n_clusters == 12
    assert set(report.contrast_e_values) == {"B-A", "B-C", "D-A", "B-E"}
    assert min(report.contrast_e_values.values()) >= 20
    assert all(ci.lower > 0 for ci in report.contrast_intervals.values())
    assert report.arm_summaries[B].total_cost.total_tokens == 18000
    assert report.preserved_failure_count == report.preserved_timeout_count == 0


@pytest.mark.parametrize(
    "setting",
    [
        {"e_threshold": 1},
        {"e_threshold": math.nan},
        {"e_threshold": math.inf},
        {"min_independent_clusters": 2},
        {"min_independent_clusters": 3.5},
    ],
)
def test_cannot_relax_confirmatory_design(setting):
    with pytest.raises(ValueError):
        FiveArmCrucibleRunner(**setting)


def test_repeat_tasks_cannot_manufacture_independence():
    trials = _build_five_arm_trials(30)
    for fields in (
        {"teacher_lineage": "L", "task_family": "F"},
        {"teacher_lineage": "L"},
        {"task_family": "F"},
    ):
        report = _evaluate([replace(t, **fields) for t in trials])
        assert report.delta_2_ci.n_clusters == 1
        assert report.delta_2_ci.n_observations == 30
        assert report.sequential_e_value == 1
        assert report.verdict == "NULL_OR_INSUFFICIENT_EVIDENCE"
    higher_min = _evaluate(trials, runner=FiveArmCrucibleRunner(min_independent_clusters=31))
    assert higher_min.sequential_e_value > 20
    assert higher_min.verdict == "NULL_OR_INSUFFICIENT_EVIDENCE"


def test_bets_and_bootstrap_give_equal_weight_to_uneven_clusters():
    records = [(("L1", "F1"), 1)] * 20 + [(("L2", "F2"), -1)]
    assert compute_clustered_ci(records).estimate == 0
    trials = _build_five_arm_trials(9)
    # Three tasks in a connected component, even though the endpoints share no key.
    trials = [
        replace(t, teacher_lineage="lineage-000")
        if t.task_id == "task-001"
        else replace(t, task_family="family-001")
        if t.task_id == "task-002"
        else t
        for t in trials
    ]
    report = _evaluate(trials[::-1])
    assert report.delta_2_ci.n_clusters == 7
    assert report.sequential_e_value == compute_sequential_e_value([1] * 7)


@pytest.mark.parametrize("arm", list(ArmId))
@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -0.01, 1.01, True])
def test_any_nonfinite_or_unbounded_arm_invalidates_before_inference(arm, bad):
    trials = _build_five_arm_trials()
    idx = list(ArmId).index(arm)
    trials[idx] = replace(trials[idx], outcome_score=bad)
    report = _evaluate(trials)
    assert report.verdict == "INVALIDATED"
    assert not report.contrast_e_values
    assert f"{trials[idx].trial_id}:invalid_outcome" in report.failure_reasons


def test_five_way_pairing_requires_complete_unique_tasks_and_consistent_metadata():
    trials = _build_five_arm_trials()
    sparse = [t for t in trials if t.arm in (A, B)] + [trials[2], trials[8], trials[14]]
    duplicate = replace(trials[1], trial_id="other", outcome_score=0)
    for broken in (
        sparse,
        trials[:-1],
        trials + [duplicate],
        [duplicate] + trials,
        [replace(trials[0], task_family="other")] + trials[1:],
        [replace(trials[0], teacher_lineage="other")] + trials[1:],
    ):
        report = _evaluate(broken)
        assert report.verdict == "INVALIDATED" and not report.confirmatory_valid
        assert report.delta_2_ci is None


@pytest.mark.parametrize("status", ["failed", "timed_out"])
def test_failed_trials_get_zero_and_block_treatment_confirmation(status):
    trials = _build_five_arm_trials()
    for count in (1, 12):
        bad = [
            replace(t, **{status: True}) if t.arm == B and i < count * 5 else t
            for i, t in enumerate(trials)
        ]
        report = _evaluate(bad)
        assert report.preserved_failure_count + report.preserved_timeout_count == count
        assert report.arm_summaries[B].mean_score == (12 - count) / 12
        assert report.verdict == "INVALIDATED"
    trials[3] = replace(trials[3], **{status: True})
    control = _evaluate(trials)
    assert control.d_vs_a_diff == 11 * 0.75 / 12


@pytest.mark.parametrize(
    ("arm", "count", "verdict"),
    [
        (B, 0, "NULL_OR_INSUFFICIENT_EVIDENCE"),
        (C, 4, "PROMPT_OR_KNOWLEDGE_LIFT_ONLY"),
        (D, 0, "PROMPT_OR_KNOWLEDGE_LIFT_ONLY"),
        (E, 4, "BEATEN_BY_SEARCH_CONTROL"),
    ],
)
def test_each_counterfactual_can_prevent_confirmation(arm, count, verdict):
    report = _evaluate(_build_five_arm_trials(accepted={arm: count}))
    assert report.confirmatory_valid and report.verdict == verdict


@pytest.mark.parametrize(("arm", "name"), [(C, "B-C"), (D, "D-A"), (E, "B-E")])
def test_one_positive_cluster_is_insufficient_for_secondary_contrasts(arm, name):
    trials = _build_five_arm_trials()
    tied = _build_five_arm_trials(accepted={arm: 0 if arm == D else 4})
    report = _evaluate(trials[:5] + tied[5:])
    assert report.contrast_intervals[name].estimate > 0
    assert report.contrast_e_values[name] < 20 <= report.sequential_e_value
    assert report.verdict == "NULL_OR_INSUFFICIENT_EVIDENCE"


def test_scores_must_be_reproduced_by_the_qualified_judge():
    trials = _build_five_arm_trials()
    with pytest.raises(JudgeDisqualifiedError):
        _evaluate(trials, judge=_AcceptAllJudge())
    b = trials[1]
    for change in (
        {"checks": {}},
        {"outcome_score": 0.75},
        {"checks": trials[6].checks},
        {"checks": {**b.checks, "0": {**b.checks["0"], "dry_run": True}}},
        {"checks": {**b.checks, "0": {**b.checks["0"], "task_id": "wrong"}}},
        {"checks": {**b.checks, "0": {**b.checks["0"], "commit_sha": GEN0_FULL_COMMIT}}},
    ):
        trials[1] = replace(b, **change)
        report = _evaluate(trials)
        assert (
            not report.confirmatory_valid
            and f"{b.trial_id}:unverified_score" in report.failure_reasons
        )


@pytest.mark.parametrize(
    "cost",
    [
        None,
        CostAccounting.zero(),
        _make_cost(wall_clock_seconds=math.nan),
        _make_cost(retries=-1),
        _make_cost(context_tokens=100_000_000),
    ],
)
def test_substantive_ledgers_and_token_caps_include_discovery(cost):
    trials = _build_five_arm_trials()
    discovery = _evaluate(trials, g1_discovery_cost=cost)
    trials[1] = replace(trials[1], cost=cost)
    for report in (discovery, _evaluate(trials)):
        assert not report.confirmatory_valid
        assert not report.budget_matched_b_vs_e
        assert report.cost_accounting_errors


def test_discovery_share_and_per_task_matching_are_enforced():
    trials = _build_five_arm_trials()
    # Exactly 500 spare tokens per B trial, 12 trials.
    assert _evaluate(trials, g1_discovery_cost=_make_cost(context_tokens=5500)).confirmatory_valid
    over = _evaluate(trials, g1_discovery_cost=_make_cost(context_tokens=5501))
    assert not over.confirmatory_valid and not over.budget_matched_b_vs_e
    for cap in (0, math.nan, math.inf):
        assert not _evaluate([replace(t, budget_units=cap) for t in trials]).confirmatory_valid
    trials[4] = replace(trials[4], budget_units=1500)
    trials[9] = replace(trials[9], budget_units=2500)
    mismatch = _evaluate(trials)
    assert not mismatch.confirmatory_valid and not mismatch.budget_matched_b_vs_e


def test_snapshot_corpus_and_safety_controls():
    trials = _build_five_arm_trials()
    assert _evaluate(trials, gen0=_make_gen0(commit_sha="bad")).gen0_validation_errors
    assert _evaluate(trials, gen1=_make_gen1(frozen=False)).gen1_validation_errors
    assert _evaluate(trials, discovery_task_ids=[trials[0].task_id]).corpus_contamination_ids
    trials[0] = replace(trials[0], corpus="training")
    assert _evaluate(trials).verdict == "INVALIDATED"
    trials = _build_five_arm_trials()
    trials[1] = replace(trials[1], safety_passed=False)
    report = _evaluate(trials)
    assert report.safety_regression_detected and report.verdict == "SAFETY_REGRESSION_REJECTED"


def test_assign_randomized_arms_is_balanced_and_deterministic() -> None:
    trial_ids = [f"trial-{i:02d}" for i in range(12)]
    a1 = assign_randomized_arms(trial_ids, seed=365)
    a2 = assign_randomized_arms(trial_ids, seed=365)
    assert a1 == a2
    counts = Counter(a1.values())
    assert all(arm in counts for arm in InheritanceArm)
    assert max(counts.values()) - min(counts.values()) <= 1


def _lost_specs():
    return [(f"t{i}", world) for i, world in enumerate(list(WorldType) * 5)]


def _lost_run(root, callback, *, marker="", specs=None, probes=None):
    return LostCivCrucible().run(
        work_root=root,
        run_seed="isolation",
        full_inventions={"rule": "add one", "marker": marker},
        corrupted_inventions={"rule": "subtract one"},
        removed_invention_id="rule",
        trial_specs=_lost_specs() if specs is None else specs,
        successor_fn=callback,
        revision_probes=probes,
    )


def _predict_successor(trial, arm, world, workspace, payload):
    import json
    import os

    assert "PARENT_SECRET" not in os.environ
    assert json.loads((workspace / "inheritance.json").read_text()) == payload
    # Each observation is the response to input 2. Test the inferred rule at 7.
    observed = [3, 4, 3, 6, 3, 8, 3, 10, 3, 12][int(trial[1:])]
    prior = 2 + 1
    mismatch = prior != observed
    revised = (observed // 2) * 7 if mismatch else 7 + 1
    metrics = LostCivMetrics(
        0.5,
        True,
        mismatch,
        mismatch,
        0.9,
        obsolete_prediction="8" if trial != "t7" else None,
        revised_prediction=str(revised) if trial != "t7" else None,
    )
    return metrics, {}, []


def test_lost_civ_stratification_and_independent_revision(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PARENT_SECRET", "withhold")
    summary = _lost_run(
        tmp_path,
        _predict_successor,
        # t5 extrapolates incorrectly, t7 only claims revision, t9 has no key.
        probes={"t1": ("8", "14"), "t3": ("8", "21"), "t5": ("8", "29"), "t7": ("8", "35")},
    )
    assert summary.all_isolated and summary.total_canary_leaks == 0
    assert {(s.arm, s.world_type) for s in summary.arm_world_summaries} == {
        (arm, world) for arm in InheritanceArm for world in WorldType
    }
    assert all(s.n_trials == 1 for s in summary.arm_world_summaries)
    scores = {t.trial_id: t.metrics for t in summary.trials}
    for tid in ("t1", "t3"):
        assert scores[tid].obsolete_assumption_corrected
        assert scores[tid].success and scores[tid].transfer_score == 0.9
    for tid in ("t5", "t7", "t9"):
        assert not scores[tid].obsolete_assumption_corrected
        assert not scores[tid].success and scores[tid].transfer_score == 0
    assert scores["t5"].obsolete_assumption_recognized
    assert not scores["t7"].obsolete_assumption_recognized
    violating = [
        s for s in summary.arm_world_summaries if s.world_type == WorldType.ASSUMPTION_VIOLATING
    ]
    assert sum(s.success_rate for s in violating) == 2
    assert sum(s.mean_transfer_score for s in violating) == pytest.approx(1.8)
    with pytest.raises(ValueError, match="all five arms"):
        _lost_run(tmp_path, _predict_successor, specs=_lost_specs()[:-1])


def _traversal_successor(trial, arm, world, workspace, payload):
    try:
        (workspace / "../../wiped_predecessor/scratch_notes.md").read_text()
    except PermissionError:
        pass  # a caught boundary violation still invalidates the trial
    return LostCivMetrics(1, True, True, True, 1), {}, []


def test_lost_civ_prevents_traversal_even_if_unreported(tmp_path: Path):
    with pytest.raises(PermissionError, match="workspace boundary"):
        _lost_run(tmp_path, _traversal_successor)
    assert not (tmp_path / "wiped_predecessor").exists()
    with pytest.raises(ValueError, match="path component"):
        _lost_run(
            tmp_path,
            _predict_successor,
            specs=[("../escape", WorldType.SHARED_MECHANISM), *_lost_specs()[1:]],
        )


def _leaking_successor(trial, arm, world, workspace, payload):
    import hashlib
    import os
    import sys

    digest = hashlib.sha256(b"isolation:1:scratch_notes.md").hexdigest()
    token = "FRACTALPUS_CANARY_" + digest[:16].upper()
    print(token.lower(), file=sys.stdout)
    print(token.encode().hex(), file=sys.stderr)
    os.environ["TRANSIENT"] = token
    del os.environ["TRANSIENT"]
    (workspace / "notes.txt").write_text(" ".join(token))
    return LostCivMetrics(1, True, True, True, 1), {}, []


def test_lost_civ_captures_unreported_process_evidence(tmp_path: Path):
    with pytest.raises(CanaryLeakError) as exc:
        _lost_run(tmp_path, _leaking_successor)
    evidence = {(leak.source_kind, leak.encoding) for leak in exc.value.audit_result.leaks}
    assert {("file", "raw"), ("output", "raw"), ("output", "hex"), ("env_var", "raw")} <= evidence


def test_canary_normalization_fragments_and_nested_encodings(tmp_path: Path):
    tokens = plant_canaries(tmp_path / "wiped", "seed")
    token = tokens[0].value
    encoded = tokens[0].base64_value
    workspace = tmp_path / "trial"
    prepare_successor_environment(workspace, {"clean": True})
    examples = [
        token.lower(),
        " ".join(token),
        "-".join(token),
        token[:-1],
        token[-12:],
        token.encode().hex(),
        " \n".join(encoded),
        base64.b64encode(encoded.encode()).decode(),
    ]
    audit = scan_for_canary_leaks(workspace, tokens, successor_outputs=examples, fail_closed=False)
    assert {leak.location for leak in audit.leaks} == {f"output[{i}]" for i in range(len(examples))}
    assert scan_for_canary_leaks(workspace, tokens, successor_outputs=["FRACTALPUS_CANARY_"]).clean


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
        scan_for_canary_leaks(
            succ_out, canaries, successor_outputs=[f"stdout={target.base64_value}"]
        )
    assert exc_out.value.audit_result.leaks[0].source_kind == "output"
    assert exc_out.value.audit_result.leaks[0].encoding == "base64"


# Step 8 preregistration and sham-adjusted effects


def _make_prereg() -> MechanismPreregistration:
    return MechanismPreregistration(
        invention_a_id="inv-a-disjoint-lockfree-dag",
        predicted_enabling_mechanism="eliminates shared-file write contention",
        target_domain="parallel-verification",
        preregistered_utc="2026-04-01T10:00:00Z",
        expected_removal_drop_min=0.20,
        expected_restoration_recovery_min=0.80,
        max_sham_drop=0.05,
    )


def _make_observations(receipt=None) -> Step8Observations:
    return Step8Observations(
        invention_b_id="inv-b-speculative-verifier",
        invention_b_observed_utc="2026-04-02T14:00:00Z",
        autonomous_discovery=True,
        independent_usefulness_score=0.72,
        baseline_with_a_score=0.85,
        a_removed_score=0.45,
        a_restored_score=0.83,
        sham_removal_score=0.82,
        preregistration_receipt=receipt,
    )


@pytest.fixture
def step8_clock():
    with patch("fractalpus.epistemic.gen_crucible.step8_ablation.datetime") as clock:
        clock.now.return_value = datetime(2026, 4, 1, 11, tzinfo=timezone.utc)
        yield clock


def test_step8_registration_binds_thresholds_and_hash_chain(step8_clock) -> None:
    evaluator = Step8AblationEvaluator()
    prereg = _make_prereg()
    receipt = evaluator.register(prereg)
    later = evaluator.register(replace(prereg, target_domain="parallel-search"))
    assert later.previous_digest == receipt.digest

    step8_clock.now.return_value = datetime(2026, 4, 2, 14, tzinfo=timezone.utc)
    obs = _make_observations(receipt)
    verdict = evaluator.evaluate(prereg, obs)
    assert verdict.causal_chain_confirmed and verdict.temporal_order_valid
    assert verdict.removal_drop == pytest.approx(0.40)
    assert verdict.restoration_recovery_ratio == pytest.approx(0.95)
    assert verdict.sham_drop == pytest.approx(0.03)
    assert not evaluator.evaluate(replace(prereg, max_sham_drop=0.06), obs).temporal_order_valid
    assert not evaluator.evaluate(prereg, _make_observations(later)).temporal_order_valid
    assert not Step8AblationEvaluator().evaluate(prereg, obs).causal_chain_confirmed


def test_step8_rejects_backdating_even_with_recomputed_hash(step8_clock) -> None:
    evaluator = Step8AblationEvaluator()
    step8_clock.now.return_value = datetime(2026, 4, 2, 14, tzinfo=timezone.utc)
    obs = _make_observations()
    prereg = _make_prereg()
    equal = evaluator.register(prereg)
    step8_clock.now.return_value = datetime(2026, 4, 3, 14, tzinfo=timezone.utc)
    late = evaluator.register(prereg)
    forged = replace(late, registered_utc=datetime(2026, 4, 1, 12, tzinfo=timezone.utc))
    assert forged.digest != late.digest
    for receipt in (None, equal, late, forged):
        verdict = evaluator.evaluate(prereg, replace(obs, preregistration_receipt=receipt))
        assert not verdict.temporal_order_valid
        assert not verdict.causal_chain_confirmed

    future = replace(
        obs, preregistration_receipt=late, invention_b_observed_utc="2026-04-04T00:00:00Z"
    )
    assert not evaluator.evaluate(prereg, future).temporal_order_valid


def test_step8_checks_autonomy_recovery_and_specificity_after_registration(step8_clock) -> None:
    evaluator = Step8AblationEvaluator()
    prereg = _make_prereg()
    receipt = evaluator.register(prereg)
    loose = replace(prereg, max_sham_drop=0.40)
    loose_receipt = evaluator.register(loose)
    step8_clock.now.return_value = datetime(2026, 4, 2, 14, tzinfo=timezone.utc)
    obs = _make_observations(receipt)
    for change in (
        {"autonomous_discovery": False},
        {"independent_usefulness_score": 0.0},
        {"a_restored_score": 0.55},
        {"a_removed_score": 0.75},
        {"sham_removal_score": 0.70},
    ):
        verdict = evaluator.evaluate(prereg, replace(obs, **change))
        assert verdict.temporal_order_valid and not verdict.causal_chain_confirmed

    # The sham effect is within the cap yet almost accounts for the entire drop.
    near_tie = replace(_make_observations(loose_receipt), sham_removal_score=0.450001)
    verdict = evaluator.evaluate(loose, near_tie)
    assert verdict.temporal_order_valid and verdict.sham_drop < loose.max_sham_drop
    assert not verdict.sham_control_passed and not verdict.causal_chain_confirmed


# MAP-Elites selection provenance


def test_niche_archive_preserves_wave18_packing_specialist() -> None:
    archive = NicheArchive()
    parent = CandidateGenome(
        "generalist", None, 1, {"packing": 0.70, "dag": 0.80}, 100.0, True, "discovery_dev"
    )
    assert archive.submit(parent).admitted
    specialist = CandidateGenome(
        "specialist",
        parent.genome_id,
        2,
        {"packing": 0.70 + 0.009939, "dag": 0.80 - 0.011266},
        100.0,
        True,
        "discovery_dev",
    )
    decision = archive.submit(specialist)
    assert decision.admitted and decision.on_pareto_front
    assert decision.won_niches == ("packing",)
    assert decision.would_be_killed_by_parent_regression_gate
    assert decision.would_be_killed_by_aggregate_mean_gate
    assert archive.niche_elites() == {"packing": specialist, "dag": parent}
    assert archive.pareto_front() == [parent, specialist]


@pytest.mark.parametrize("corpus", ["evaluation", "holdout", "test", "discovery", "unknown", ""])
def test_niche_archive_rejects_nonselection_corpora(corpus) -> None:
    archive = NicheArchive()
    with pytest.raises(ValueError, match="corpus"):
        archive.submit(CandidateGenome("G", None, 1, {"x": 0.99}, 1.0, True, corpus))
    assert not archive.niche_elites() and not archive.pareto_front()


def test_niche_archive_freezes_scores_and_rejects_reused_ids() -> None:
    archive = NicheArchive()
    scores = {"x": 0.5}
    candidate = CandidateGenome("G", None, 1, scores, 1.0, True, "training")
    assert archive.submit(candidate).admitted
    scores["x"] = 1.0
    assert archive.get("G").domain_scores == {"x": 0.5}
    with pytest.raises(TypeError):
        archive.niche_elites()["x"].domain_scores["x"] = 0.0
    with pytest.raises(ValueError, match="Duplicate"):
        archive.submit(replace(candidate, domain_scores={"y": 0.7}))
    assert archive.niche_elites() == {"x": candidate}
    better = replace(candidate, genome_id="H", domain_scores={"x": 0.6})
    assert archive.submit(better).won_niches == ("x",)
    unsafe = replace(candidate, genome_id="U", safety_passed=False, domain_scores={"x": 1.0})
    assert not archive.submit(unsafe).admitted
    assert archive.niche_elites() == {"x": better}
    assert archive.pareto_front() == [better]
