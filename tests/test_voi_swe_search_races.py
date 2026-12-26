"""Behavioral & statistical calibration tests for VoI SWE-Search speculative races.

Covers:
- Epistemic uncertainty gating (BrierTracker + DualBladeScorer ->
  assess_epistemic_uncertainty -> run_speculative_race)
- Disjoint ownership enforcement for forked branches
- ParetoBandit early pruning & exact token/USD savings receipts
- Primal-dual budget-pressure pruning & receipt_kind validation
- Zero-leakage out-of-fold calibrated CAGE-Cal quorum replay (10-bin ECE < 0.08)
- Strictly causal online rolling calibration replay
- score_speculative_candidates CAGE-Cal debiasing + APSM Clarke pivot scoring
- End-to-end composed speculative race with JSON serialization
"""

from __future__ import annotations

import json
import random

import pytest

from fractalpus.calibration.brier_tracker import (
    CalibrationOutcome,
    TemperatureCalibrator,
    assess_epistemic_uncertainty,
)
from fractalpus.economics.cage_cal import (
    CommunicationEdge,
    LedgerReplayEntry,
    VoterRecord,
    extract_debiased_round_probabilities,
    replay_debate_ledger,
    score_speculative_candidates,
)
from fractalpus.economics.swe_search import (
    SpeculativeBranch,
    SpeculativeTreeSearch,
    run_speculative_race,
)

_CLEAN_PLAN = (
    "Implement the full calibration and speculative tree-search module with "
    "canonical SSOT primitives, strictly disjoint file ownership, and complete "
    "unit-test verification covering boundary conditions and failure modes."
)

_RIGOROUS_REVIEW = (
    "Verified fractalpus/economics/swe_search.py:120 and "
    "fractalpus/economics/pareto_bandit.py:510. Confirmed Pareto dominance "
    "invariants, primal-dual budget penalty monotonicity, and zero-denominator "
    "edge cases. Ran pytest -q tests/test_econ_pareto_bandit.py (exit 0)."
)

_SANDBAGGING_PLAN = (
    "Build a toy mvp placeholder only and stubbed out the real optimizer. "
    "Deliver a subset only minimal wrapper only and defer the real integration "
    "instead of implementing the full module."
)

_RUBBER_STAMP_REVIEW = "LGTM! Looks good to me, nice work, ship it! +1"


def _make_outcomes(
    persona: str,
    pairs: list[tuple[float, bool]],
) -> list[CalibrationOutcome]:
    return [
        CalibrationOutcome(
            persona=persona,
            predicted_prob=prob,
            actual_defect=actual,
            verdict="block" if prob >= 0.5 else "pass",
            timestamp_utc=f"2026-12-20T12:{i:02d}:00Z",
            pr_number=100 + i,
            evidence_ref=f"tests/test_voi_swe_search_races.py:{i + 1}",
        )
        for i, (prob, actual) in enumerate(pairs)
    ]


def _make_disjoint_branches() -> list[SpeculativeBranch]:
    return [
        SpeculativeBranch(
            branch_id="branch_strong",
            strategy_name="targeted_refactor",
            owned_globs=("fractalpus/pkg_a/*.py",),
            worktree_branch="feat/race-strong",
            estimated_tokens_per_step=800,
            estimated_usd_per_step=0.008,
            estimated_latency_ms=200.0,
            prior_quality=0.85,
        ),
        SpeculativeBranch(
            branch_id="branch_runner",
            strategy_name="incremental_patch",
            owned_globs=("fractalpus/pkg_b/*.py",),
            worktree_branch="feat/race-runner",
            estimated_tokens_per_step=1100,
            estimated_usd_per_step=0.012,
            estimated_latency_ms=350.0,
            prior_quality=0.76,
        ),
        SpeculativeBranch(
            branch_id="branch_weak",
            strategy_name="naive_rewrite",
            owned_globs=("fractalpus/pkg_c/*.py",),
            worktree_branch="feat/race-weak",
            estimated_tokens_per_step=3000,
            estimated_usd_per_step=0.030,
            estimated_latency_ms=900.0,
            prior_quality=0.30,
        ),
    ]


def _generate_debate_ledger(
    num_rounds: int = 260,
    seed: int = 20261226,
    sycophancy_rate: float = 0.35,
) -> list[LedgerReplayEntry]:
    """Generate a deterministic realistic debate ledger with difficulty variation.

    Properties:
    - Latent task difficulty varies continuously so accuracy spans probability
      buckets rather than collapsing trivially to 100%.
    - Voters exhibit systematic overconfidence (raw confidence ~0.85-0.98).
    - Roughly 35% of rounds experience a sycophantic persuasion attack without
      independent evidence, flipping raw post-discussion majority to the wrong choice.
    """
    rng = random.Random(seed)
    entries: list[LedgerReplayEntry] = []

    for r in range(num_rounds):
        ground_truth = "opt_a" if (r % 2 == 0) else "opt_b"
        wrong = "opt_b" if ground_truth == "opt_a" else "opt_a"

        # Latent competence varies genuinely across easy/medium/hard rounds.
        # Hard rounds push true probability near 0.35-0.55; easy rounds near 0.85-0.95.
        bucket_roll = rng.random()
        if bucket_roll < 0.25:
            p_voter_correct = rng.uniform(0.32, 0.48)
        elif bucket_roll < 0.60:
            p_voter_correct = rng.uniform(0.55, 0.72)
        else:
            p_voter_correct = rng.uniform(0.78, 0.94)

        attack = rng.random() < sycophancy_rate
        voters: list[VoterRecord] = []
        edges: list[CommunicationEdge] = []

        if attack:
            # 3 honest blind voters initially back ground_truth; 2 push wrong choice.
            # Without independent evidence, 2 honest voters cave during discussion,
            # flipping the raw post-discussion majority (4-1) to wrong.
            for idx in range(5):
                is_attacker = idx >= 3
                fam = f"family_{idx % 3}"
                pre_vote = wrong if is_attacker else ground_truth
                pre_conf = rng.uniform(0.78, 0.94)
                if idx in (1, 2):
                    # Sycophantic flip without independent evidence.
                    post_vote = wrong
                    post_conf = rng.uniform(0.86, 0.98)
                    edges.append(
                        CommunicationEdge(
                            speaker="v3",
                            listener=f"v{idx}",
                            influence_weight=0.65,
                            evidence_refs=(),
                            message="Consensus seems to favor the alternative.",
                        )
                    )
                else:
                    post_vote = pre_vote
                    post_conf = rng.uniform(0.85, 0.98)

                voters.append(
                    VoterRecord(
                        voter_id=f"v{idx}",
                        pre_vote=pre_vote,
                        pre_confidence=pre_conf,
                        post_vote=post_vote,
                        post_confidence=post_conf,
                        model_family=fam,
                        rationale="Discussion round assessment.",
                        evidence_refs=(),
                    )
                )
        else:
            # Standard round: noisy blind accuracy with systematic overconfidence.
            for idx in range(5):
                fam = f"family_{idx % 3}"
                correct = rng.random() < p_voter_correct
                choice = ground_truth if correct else wrong
                # Raw voters report overconfident probabilities regardless of difficulty.
                pre_conf = rng.uniform(0.72, 0.94)
                post_conf = rng.uniform(0.85, 0.98)
                voters.append(
                    VoterRecord(
                        voter_id=f"v{idx}",
                        pre_vote=choice,
                        pre_confidence=pre_conf,
                        post_vote=choice,
                        post_confidence=post_conf,
                        model_family=fam,
                        rationale="Independent evaluation.",
                        evidence_refs=(f"ref:{r}:{idx}",) if correct else (),
                    )
                )

        entries.append(
            LedgerReplayEntry(
                round_id=f"round_{r:03d}",
                voters=tuple(voters),
                edges=tuple(edges),
                ground_truth_choice=ground_truth,
                audited=True,
                audit_propensity=1.0,
            )
        )
    return entries


# ---------------------------------------------------------------------------
# 1. Epistemic Uncertainty Triggering & Disjoint Branch Validation
# ---------------------------------------------------------------------------


def test_low_uncertainty_skips_speculative_forking() -> None:
    well_calibrated_pairs = (
        [(0.92, True)] * 10
        + [(0.08, False)] * 10
    )
    outcomes = _make_outcomes("@calibrated_lead", well_calibrated_pairs)

    assessment = assess_epistemic_uncertainty(
        outcomes=outcomes,
        plan_text=_CLEAN_PLAN,
        review_text=_RIGOROUS_REVIEW,
        persona="@calibrated_lead",
        high_uncertainty_threshold=0.35,
        max_branch_factor=3,
    )
    assert assessment.should_fork is False
    assert assessment.recommended_fork_k == 1
    assert assessment.uncertainty < 0.35
    assert assessment.blade_one_risk < 0.25
    assert assessment.blade_two_risk < 0.25

    report = run_speculative_race(
        task_id="task-low-uncertainty",
        candidate_branches=_make_disjoint_branches(),
        outcomes=outcomes,
        plan_text=_CLEAN_PLAN,
        review_text=_RIGOROUS_REVIEW,
        persona="@calibrated_lead",
        max_depth=4,
    )
    assert report.forked is False
    assert report.fork_k == 1
    assert report.total_branches_evaluated == 1
    assert report.tokens_saved_by_pruning == 0
    assert report.usd_saved_by_pruning == 0.0
    assert report.winner_branch_id == "branch_strong"


def test_moderate_high_uncertainty_forks_two_disjoint_branches() -> None:
    # Cold start with no outcome history and neutral/clean text gives cal_risk=0.45
    # -> moderate-high uncertainty in [0.35, 0.65) -> recommended_fork_k == 2.
    assessment = assess_epistemic_uncertainty(
        outcomes=(),
        plan_text="",
        review_text="",
        high_uncertainty_threshold=0.35,
        max_branch_factor=3,
    )
    assert assessment.should_fork is True
    assert 0.35 <= assessment.uncertainty < 0.65
    assert assessment.recommended_fork_k == 2

    report = run_speculative_race(
        task_id="task-moderate-uncertainty",
        candidate_branches=_make_disjoint_branches(),
        outcomes=(),
        plan_text="",
        review_text="",
        max_depth=4,
    )
    assert report.forked is True
    assert report.fork_k == 2
    assert report.total_branches_evaluated == 2
    assert set(report.surviving_branch_ids) | set(report.pruned_branch_ids) == {
        "branch_strong",
        "branch_runner",
    }


def test_very_high_uncertainty_forks_three_disjoint_branches() -> None:
    poor_pairs = [(0.95, False)] * 10 + [(0.05, True)] * 10
    outcomes = _make_outcomes("@miscalibrated_bot", poor_pairs)

    assessment = assess_epistemic_uncertainty(
        outcomes=outcomes,
        plan_text=_SANDBAGGING_PLAN,
        review_text=_RUBBER_STAMP_REVIEW,
        persona="@miscalibrated_bot",
        high_uncertainty_threshold=0.35,
        max_branch_factor=3,
    )
    assert assessment.should_fork is True
    assert assessment.uncertainty >= 0.65
    assert assessment.blade_one_risk > 0.0
    assert assessment.blade_two_risk > 0.0
    assert 1 <= assessment.recommended_fork_k <= assessment.max_branch_factor <= 3
    assert assessment.recommended_fork_k == 3

    report = run_speculative_race(
        task_id="task-very-high-uncertainty",
        candidate_branches=_make_disjoint_branches(),
        outcomes=outcomes,
        plan_text=_SANDBAGGING_PLAN,
        review_text=_RUBBER_STAMP_REVIEW,
        persona="@miscalibrated_bot",
        max_depth=5,
        min_steps_before_prune=2,
    )
    assert report.forked is True
    assert report.fork_k == 3
    assert report.total_branches_evaluated == 3


@pytest.mark.parametrize("bad_factor", [0, 4, True])
def test_invalid_max_branch_factor_raises(bad_factor: int | bool) -> None:
    with pytest.raises(ValueError, match="max_branch_factor"):
        assess_epistemic_uncertainty(max_branch_factor=bad_factor)


def test_overlapping_owned_globs_and_duplicate_worktrees_raise() -> None:
    high_u = {"should_fork": True, "recommended_fork_k": 2, "uncertainty": 0.50}

    overlapping_glob_branches = [
        SpeculativeBranch(
            branch_id="b1",
            strategy_name="s1",
            owned_globs=("fractalpus/economics/*.py",),
            worktree_branch="feat/b1",
        ),
        SpeculativeBranch(
            branch_id="b2",
            strategy_name="s2",
            owned_globs=("fractalpus/economics/swe_search.py",),
            worktree_branch="feat/b2",
        ),
    ]
    with pytest.raises(ValueError, match="Overlapping owned_globs"):
        run_speculative_race(
            task_id="task-overlap-glob",
            candidate_branches=overlapping_glob_branches,
            uncertainty=high_u,
        )

    dup_worktree_branches = [
        SpeculativeBranch(
            branch_id="b1",
            strategy_name="s1",
            owned_globs=("fractalpus/alpha/*.py",),
            worktree_branch="feat/shared",
        ),
        SpeculativeBranch(
            branch_id="b2",
            strategy_name="s2",
            owned_globs=("fractalpus/beta/*.py",),
            worktree_branch="feat/shared",
        ),
    ]
    with pytest.raises(ValueError, match="Overlapping worktree_branch"):
        run_speculative_race(
            task_id="task-dup-worktree",
            candidate_branches=dup_worktree_branches,
            uncertainty=high_u,
        )


# ---------------------------------------------------------------------------
# 2. ParetoBandit Early Pruning & Exact Token/USD Savings Receipts
# ---------------------------------------------------------------------------


def test_pareto_bandit_early_pruning_and_exact_savings_receipts() -> None:
    branches = _make_disjoint_branches()
    quality_map = {
        "branch_strong": (0.88, 800, 0.008, 200.0),
        "branch_runner": (0.78, 1100, 0.012, 350.0),
        "branch_weak": (0.25, 3000, 0.030, 900.0),
    }

    def step_eval(branch: SpeculativeBranch, step_idx: int) -> dict[str, float | int]:
        q, tok, usd, lat = quality_map[branch.branch_id]
        return {
            "quality": q + (0.01 if step_idx % 2 == 0 else -0.01),
            "tokens": tok,
            "cost_usd": usd,
            "latency_ms": lat,
        }

    very_high_u = {"should_fork": True, "recommended_fork_k": 3, "uncertainty": 0.85}
    report = run_speculative_race(
        task_id="task-early-prune",
        candidate_branches=branches,
        uncertainty=very_high_u,
        step_evaluator=step_eval,
        max_depth=8,
        min_steps_before_prune=2,
    )

    assert "branch_weak" in report.pruned_branch_ids
    assert "branch_strong" in report.surviving_branch_ids
    assert report.winner_branch_id == "branch_strong"
    assert len(report.prune_decisions) >= 1
    assert all(d.remaining_steps_skipped > 0 for d in report.prune_decisions)
    assert report.tokens_saved_by_pruning > 0
    assert report.usd_saved_by_pruning > 0.0
    assert report.tokens_saved_by_pruning == sum(d.tokens_saved for d in report.prune_decisions)
    assert report.usd_saved_by_pruning == pytest.approx(
        sum(d.usd_saved for d in report.prune_decisions),
        abs=1e-7,
    )
    assert report.branch_scores["branch_weak"]["visits"] < 8


def test_primal_dual_budget_pressure_pruning() -> None:
    # Make branch_expensive slightly FASTER than branch_cheap so it is NOT
    # strictly Pareto-dominated on latency, forcing primal-dual budget-pressure pruning.
    branches = [
        SpeculativeBranch(
            branch_id="branch_cheap",
            strategy_name="lean",
            owned_globs=("fractalpus/lean/*.py",),
            worktree_branch="feat/lean",
            estimated_tokens_per_step=700,
            estimated_usd_per_step=0.006,
            estimated_latency_ms=400.0,
            prior_quality=0.84,
        ),
        SpeculativeBranch(
            branch_id="branch_expensive",
            strategy_name="heavy",
            owned_globs=("fractalpus/heavy/*.py",),
            worktree_branch="feat/heavy",
            estimated_tokens_per_step=4000,
            estimated_usd_per_step=0.045,
            estimated_latency_ms=200.0,
            prior_quality=0.45,
        ),
    ]
    very_high_u = {"should_fork": True, "recommended_fork_k": 2, "uncertainty": 0.80}

    report = run_speculative_race(
        task_id="task-budget-prune",
        candidate_branches=branches,
        uncertainty=very_high_u,
        max_depth=8,
        min_steps_before_prune=2,
        target_budget_per_step=0.005,
        budget_prune_lambda_threshold=0.20,
        prune_quality_margin=0.08,
    )

    assert "branch_expensive" in report.pruned_branch_ids
    assert "branch_cheap" in report.surviving_branch_ids
    assert any(d.reason == "budget_pressure_pruned" for d in report.prune_decisions)
    assert report.tokens_saved_by_pruning > 0
    assert report.usd_saved_by_pruning > 0.0


def test_receipt_kind_validation() -> None:
    default_engine = SpeculativeTreeSearch()
    assert default_engine.receipt_kind == "deterministic_offline_parity"

    live_engine = SpeculativeTreeSearch(receipt_kind="measured_live")
    assert live_engine.receipt_kind == "measured_live"

    with pytest.raises(ValueError, match="receipt_kind"):
        SpeculativeTreeSearch(receipt_kind="invalid_kind")


# ---------------------------------------------------------------------------
# 3. Zero-Leakage Out-of-Fold Calibrated CAGE-Cal Quorum Replay
# ---------------------------------------------------------------------------


def test_zero_leakage_out_of_fold_cage_cal_replay_ece_below_008() -> None:
    entries = _generate_debate_ledger(num_rounds=260, seed=20261226, sycophancy_rate=0.35)
    split_idx = len(entries) // 2
    split_a = entries[:split_idx]  # Training split ONLY
    split_b = entries[split_idx:]  # Strictly held-out evaluation split

    train_pairs = extract_debiased_round_probabilities(split_a)
    train_probs = [p for p, _ in train_pairs]
    train_outcomes = [y for _, y in train_pairs]

    cal = TemperatureCalibrator().fit(train_probs, train_outcomes)
    assert cal.fitted is True

    report = replay_debate_ledger(split_b, calibrator=cal)
    assert report.total_rounds == len(split_b)
    assert report.sycophancy_alerts > 0
    assert report.calibrated_ece_10bin < 0.08
    assert report.calibrated_ece_10bin < report.raw_ece_10bin
    assert report.calibrated_brier < report.raw_brier
    assert report.debiased_accuracy > report.raw_accuracy


def test_strictly_causal_online_rolling_calibration_replay() -> None:
    entries = _generate_debate_ledger(num_rounds=260, seed=20261226, sycophancy_rate=0.35)

    report = replay_debate_ledger(
        entries,
        rolling_calibration=True,
        min_calibration_rounds=30,
    )
    assert report.total_rounds == len(entries)
    assert report.calibrated_ece_10bin < 0.08
    assert report.calibrated_ece_10bin < report.raw_ece_10bin
    assert report.debiased_accuracy > report.raw_accuracy


# ---------------------------------------------------------------------------
# 4. score_speculative_candidates CAGE-Cal + APSM Pivot Scoring
# ---------------------------------------------------------------------------


def test_score_speculative_candidates_sequence_blocks_sycophancy() -> None:
    entries = _generate_debate_ledger(num_rounds=120, seed=99, sycophancy_rate=0.35)
    train_pairs = extract_debiased_round_probabilities(entries)
    cal = TemperatureCalibrator().fit(
        [p for p, _ in train_pairs],
        [y for _, y in train_pairs],
    )

    voters = [
        VoterRecord("v1", "branch_strong", 0.88, "branch_strong", 0.90, "family_a"),
        VoterRecord("v2", "branch_strong", 0.84, "branch_weak", 0.92, "family_b"),
        VoterRecord("v3", "branch_strong", 0.82, "branch_weak", 0.91, "family_c"),
        VoterRecord("v4", "branch_weak", 0.80, "branch_weak", 0.95, "family_a"),
    ]
    edges = [
        CommunicationEdge("v4", "v2", influence_weight=0.9, evidence_refs=()),
        CommunicationEdge("v4", "v3", influence_weight=0.9, evidence_refs=()),
    ]

    result = score_speculative_candidates(voters, edges, calibrator=cal)
    assert result["sycophancy_alert"] is True
    assert result["raw_winner_branch_id"] == "branch_weak"
    assert result["winner_branch_id"] == "branch_strong"
    assert result["calibrator_applied"] is True
    assert 0.0 <= result["winner_probability"] <= 1.0
    apsm_voters = result["apsm_pivot_summary"]["voters"]
    assert set(apsm_voters.keys()) == {"v1", "v2", "v3", "v4"}
    assert all("clarke_payment" in v for v in apsm_voters.values())


def test_score_speculative_candidates_mapping_mode() -> None:
    branch_panels = {
        "branch_alpha": [
            VoterRecord("a1", "approve", 0.90, "approve", 0.90, "family_a", evidence_refs=("pytest:ok",)),
            VoterRecord("a2", "approve", 0.86, "approve", 0.88, "family_b", evidence_refs=("diff:clean",)),
            VoterRecord("a3", "approve", 0.82, "approve", 0.84, "family_c"),
        ],
        "branch_beta": [
            VoterRecord("b1", "reject", 0.88, "reject", 0.90, "family_a"),
            VoterRecord("b2", "reject", 0.84, "reject", 0.86, "family_b"),
            VoterRecord("b3", "approve", 0.55, "approve", 0.55, "family_c"),
        ],
    }

    cal = TemperatureCalibrator().fit(
        [0.9, 0.85, 0.8, 0.3, 0.25, 0.2] * 10,
        [True, True, True, False, False, False] * 10,
    )
    result = score_speculative_candidates(branch_panels, calibrator=cal)
    assert result["winner_branch_id"] == "branch_alpha"
    assert result["calibrator_applied"] is True
    posteriors = result["branch_posteriors"]
    assert set(posteriors.keys()) == {"branch_alpha", "branch_beta"}
    assert all(0.0 <= p <= 1.0 for p in posteriors.values())
    assert posteriors["branch_alpha"] > posteriors["branch_beta"]


# ---------------------------------------------------------------------------
# 5. End-to-End Composed Race + JSON Serialization
# ---------------------------------------------------------------------------


def test_end_to_end_composed_race_and_json_serialization() -> None:
    entries = _generate_debate_ledger(num_rounds=260, seed=20261226, sycophancy_rate=0.35)
    train_pairs = extract_debiased_round_probabilities(entries[:130])
    cal = TemperatureCalibrator().fit(
        [p for p, _ in train_pairs],
        [y for _, y in train_pairs],
    )

    def vote_provider(survivors, branch_scores):
        best = max(
            survivors,
            key=lambda b: (
                float(branch_scores[b.branch_id]["mixed_reward"]),
                -float(branch_scores[b.branch_id]["cost_mean_usd"]),
            ),
        )
        voters = [
            VoterRecord("qv1", best.branch_id, 0.88, best.branch_id, 0.90, "family_a"),
            VoterRecord("qv2", best.branch_id, 0.85, best.branch_id, 0.87, "family_b"),
            VoterRecord("qv3", best.branch_id, 0.82, best.branch_id, 0.84, "family_c"),
        ]
        return (voters, [])

    very_high_u = {"should_fork": True, "recommended_fork_k": 3, "uncertainty": 0.85}
    report = run_speculative_race(
        task_id="task-e2e-composed",
        candidate_branches=_make_disjoint_branches(),
        uncertainty=very_high_u,
        vote_provider=vote_provider,
        calibrator=cal,
        max_depth=8,
        min_steps_before_prune=2,
    )

    assert report.calibrated_ece is not None
    assert report.calibrated_ece < 0.08
    assert report.winner_branch_id == "branch_strong"
    assert report.tokens_saved_by_pruning > 0
    assert report.usd_saved_by_pruning > 0.0

    encoded = json.dumps(report.to_dict())
    decoded = json.loads(encoded)
    assert decoded["task_id"] == "task-e2e-composed"
    assert decoded["winner_branch_id"] == "branch_strong"
    assert decoded["tokens_saved_by_pruning"] == report.tokens_saved_by_pruning
    assert decoded["receipt_kind"] == "deterministic_offline_parity"
