"""Fail-closed edge and NaN/Inf tests for economics.cage_cal and economics.swe_search."""

from __future__ import annotations

import math

import pytest

from fractalpus.economics import cage_cal, swe_search
from fractalpus.economics.cage_cal import (
    AuditObservation,
    CommunicationEdge,
    VoterRecord,
    compute_clarke_pivot_scores,
    compute_ipw_brier,
    debias_communication_graph,
    evaluate_apsm_round,
    replay_debate_ledger,
    score_speculative_candidates,
)
from fractalpus.economics.swe_search import (
    SpeculativeBranch,
    SpeculativeTreeSearch,
    run_speculative_race,
)


def _sample_voters() -> list[VoterRecord]:
    return [
        VoterRecord(
            voter_id="v1",
            pre_vote="A",
            pre_confidence=0.8,
            post_vote="A",
            post_confidence=0.8,
            model_family="alpha",
        ),
        VoterRecord(
            voter_id="v2",
            pre_vote="B",
            pre_confidence=0.6,
            post_vote="A",
            post_confidence=0.75,
            model_family="beta",
        ),
    ]


class TestCageCalFailClosed:
    def test_valid_debias_and_apsm_round(self) -> None:
        voters = _sample_voters()
        edges = [CommunicationEdge(speaker="v1", listener="v2", influence_weight=0.7)]
        res = debias_communication_graph(voters, edges)
        assert res.sycophancy_alert is True
        assert "v2" in res.sycophantic_voters
        assert math.isfinite(res.flip_cascade_ratio)

        report = evaluate_apsm_round(voters, "A", audit_propensity=0.5)
        assert report.audited_outcome == "A"
        assert report.ipw_brier.audited_count == 2
        assert math.isfinite(report.collective_utility)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_clamp_rejects_non_finite(self, bad: float) -> None:
        with pytest.raises(ValueError, match="finite"):
            cage_cal._clamp(bad, 0.0, 1.0)

    def test_clamp_rejects_bool(self) -> None:
        with pytest.raises(TypeError, match="finite"):
            cage_cal._clamp(True, 0.0, 1.0)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_calibrator_non_finite_output_rejected(self, bad: float) -> None:
        voters = _sample_voters()
        with pytest.raises(ValueError, match="finite"):
            debias_communication_graph(voters, calibrator=lambda _p: bad)

    def test_invalid_calibrator_type_rejected(self) -> None:
        voters = _sample_voters()
        with pytest.raises(TypeError, match="calibrator"):
            debias_communication_graph(voters, calibrator="not-callable")

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.1, 1.1, True])
    def test_debias_rejects_invalid_sycophancy_threshold(self, bad: float | bool) -> None:
        with pytest.raises((ValueError, TypeError)):
            debias_communication_graph(_sample_voters(), sycophancy_threshold=bad)  # type: ignore[arg-type]

    def test_audit_observation_rejects_empty_item_id_and_non_finite(self) -> None:
        with pytest.raises(ValueError, match="item_id"):
            AuditObservation(item_id="  ", predicted_prob=0.5, outcome=True, audit_propensity=0.5)
        with pytest.raises(ValueError, match="predicted_prob"):
            AuditObservation(
                item_id="i1", predicted_prob=float("nan"), outcome=True, audit_propensity=0.5
            )
        with pytest.raises(ValueError, match="audit_propensity"):
            AuditObservation(
                item_id="i1", predicted_prob=0.5, outcome=True, audit_propensity=float("inf")
            )

    def test_compute_ipw_brier_rejects_bad_clip(self) -> None:
        with pytest.raises(ValueError, match="propensity_clip"):
            compute_ipw_brier([], propensity_clip=float("nan"))
        with pytest.raises(ValueError, match="propensity_clip"):
            compute_ipw_brier([], propensity_clip=0.0)

    def test_clarke_pivot_rejects_bad_weights_and_scale(self) -> None:
        voters = _sample_voters()
        with pytest.raises(ValueError, match="inflation_penalty_scale"):
            compute_clarke_pivot_scores(voters, "A", inflation_penalty_scale=float("nan"))
        with pytest.raises(ValueError, match="inflation_penalty_scale"):
            compute_clarke_pivot_scores(voters, "A", inflation_penalty_scale=-1.0)
        with pytest.raises(ValueError, match="weights"):
            compute_clarke_pivot_scores(voters, "A", weights={"v1": float("inf"), "v2": 1.0})
        with pytest.raises(ValueError, match="weights"):
            compute_clarke_pivot_scores(voters, "A", weights={"v1": -0.5, "v2": 1.0})

    def test_evaluate_apsm_round_rejects_empty_outcome_and_bad_weights(self) -> None:
        voters = _sample_voters()
        with pytest.raises(ValueError, match="outcome_choice"):
            evaluate_apsm_round(voters, " ")
        with pytest.raises(ValueError, match="weights"):
            evaluate_apsm_round(voters, "A", weights={"v1": float("nan")})

    def test_replay_debate_ledger_rejects_negative_or_bool_min_rounds(self) -> None:
        with pytest.raises(ValueError, match="min_calibration_rounds"):
            replay_debate_ledger([], min_calibration_rounds=-1)
        with pytest.raises(ValueError, match="min_calibration_rounds"):
            replay_debate_ledger([], min_calibration_rounds=True)  # type: ignore[arg-type]

    def test_score_speculative_candidates_empty_and_bad_calibrator(self) -> None:
        empty = score_speculative_candidates({})
        assert empty["winner_branch_id"] is None
        with pytest.raises(ValueError, match="finite"):
            score_speculative_candidates(_sample_voters(), calibrator=lambda _p: float("nan"))


class TestSweSearchFailClosed:
    @staticmethod
    def _branches() -> list[SpeculativeBranch]:
        return [
            SpeculativeBranch(
                branch_id="b1",
                strategy_name="fast",
                owned_globs=("src/a/*.py",),
                prior_quality=0.8,
            ),
            SpeculativeBranch(
                branch_id="b2",
                strategy_name="safe",
                owned_globs=("src/b/*.py",),
                prior_quality=0.5,
            ),
        ]

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_clamp_rejects_non_finite(self, bad: float) -> None:
        with pytest.raises(ValueError, match="finite"):
            swe_search._clamp(bad, 0.0, 1.0)

    def test_branch_rejects_non_finite_and_bad_types(self) -> None:
        with pytest.raises(ValueError, match="estimated_usd_per_step"):
            SpeculativeBranch(branch_id="b1", strategy_name="s", estimated_usd_per_step=float("nan"))
        with pytest.raises(ValueError, match="estimated_latency_ms"):
            SpeculativeBranch(branch_id="b1", strategy_name="s", estimated_latency_ms=float("inf"))
        with pytest.raises(ValueError, match="finite"):
            SpeculativeBranch(branch_id="b1", strategy_name="s", prior_quality=float("nan"))
        with pytest.raises(ValueError, match="estimated_tokens_per_step"):
            SpeculativeBranch(branch_id="b1", strategy_name="s", estimated_tokens_per_step=True)  # type: ignore[arg-type]

    def test_search_init_rejects_non_finite_params(self) -> None:
        with pytest.raises(ValueError, match="target_budget_per_step"):
            SpeculativeTreeSearch(target_budget_per_step=float("nan"))
        with pytest.raises(ValueError, match="target_budget_per_step"):
            SpeculativeTreeSearch(target_budget_per_step=float("inf"))
        with pytest.raises(ValueError, match="uct_c"):
            SpeculativeTreeSearch(uct_c=float("nan"))
        with pytest.raises(ValueError, match="prune_quality_margin"):
            SpeculativeTreeSearch(prune_quality_margin=-0.1)
        with pytest.raises(ValueError, match="budget_prune_lambda_threshold"):
            SpeculativeTreeSearch(budget_prune_lambda_threshold=float("inf"))

    def test_run_race_rejects_bad_task_id_and_threshold(self) -> None:
        engine = SpeculativeTreeSearch(max_depth=2, min_steps_before_prune=1)
        with pytest.raises(ValueError, match="task_id"):
            engine.run_race(task_id="  ", candidate_branches=self._branches())
        with pytest.raises(ValueError, match="high_uncertainty_threshold"):
            engine.run_race(
                task_id="t1",
                candidate_branches=self._branches(),
                high_uncertainty_threshold=float("nan"),
            )
        with pytest.raises(ValueError, match="candidate_branches"):
            engine.run_race(task_id="t1", candidate_branches=[])

    def test_run_race_rejects_malformed_step_evaluator_outputs(self) -> None:
        engine = SpeculativeTreeSearch(max_depth=2, min_steps_before_prune=1)
        with pytest.raises(TypeError, match="Mapping"):
            engine.run_race(
                task_id="t1",
                candidate_branches=self._branches(),
                step_evaluator=lambda _b, _i: "not-a-mapping",  # type: ignore[return-value]
            )
        with pytest.raises(ValueError, match="finite"):
            engine.run_race(
                task_id="t1",
                candidate_branches=self._branches(),
                step_evaluator=lambda _b, _i: {"quality": float("nan")},
            )
        with pytest.raises(ValueError, match="cost_usd"):
            engine.run_race(
                task_id="t1",
                candidate_branches=self._branches(),
                step_evaluator=lambda _b, _i: {"quality": 0.5, "cost_usd": float("inf")},
            )
        with pytest.raises(ValueError, match="tokens"):
            engine.run_race(
                task_id="t1",
                candidate_branches=self._branches(),
                step_evaluator=lambda _b, _i: {"quality": 0.5, "tokens": True},
            )

    def test_run_race_rejects_non_finite_calibrator_ece(self) -> None:
        class _BadCal:
            fitted = True
            ece_after = float("nan")

            def calibrate_one(self, p: float) -> float:
                return p

        with pytest.raises(ValueError, match="ece_after"):
            run_speculative_race(
                task_id="t-ece",
                candidate_branches=self._branches(),
                max_depth=2,
                min_steps_before_prune=1,
                calibrator=_BadCal(),
            )

    def test_valid_run_speculative_race(self) -> None:
        report = run_speculative_race(
            task_id="t-ok",
            candidate_branches=self._branches(),
            uncertainty={"uncertainty": 0.8, "should_fork": True, "recommended_fork_k": 2},
            max_depth=3,
            min_steps_before_prune=1,
        )
        assert report.winner_branch_id in {"b1", "b2"}
        assert math.isfinite(report.winner_calibrated_prob)
        assert report.total_branches_evaluated == 2
