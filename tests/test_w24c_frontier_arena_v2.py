"""Comprehensive deterministic tests for Wave 24-C Frontier Arena v2 (#613)."""

from __future__ import annotations

import hashlib
import json

import pytest

from benchmarks.rsi.autocurriculum import (
    replenish_arena_suite,
    run_frontier_arena_self_test,
)
from fractalpus.evolve_calibration import (
    BradleyTerryEloResult,
    IRT2PLResult,
    SaturationCheckResult,
    check_saturation_confidence,
    fit_bradley_terry_elo,
    fit_irt_2pl,
)
from fractalpus.rsi.experiment import ExperimentScientist, PreRegisteredHypothesis
from fractalpus.frontier_arena_v2 import (
    DEFAULT_MIN_DISCRIMINATION,
    DEFAULT_POINT_SATURATION,
    DEFAULT_SATURATION_THRESHOLD,
    DEFAULT_ZPD_BAND,
    ArenaTask,
    FrontierArenaV2,
    FrontierLeaderboard,
    RetirementReceipt,
    SuiteState,
    SuiteStatus,
    TrialOutcome,
    check_budget_parity,
    wilson_lower_bound,
)
from fractalpus.pivot_controller import (
    PivotController,
    PivotEventKind,
    PivotPlan,
    PivotSeverity,
    PivotState,
    create_arena_rotation_event,
)
from fractalpus.quorum_policy import (
    ArenaDiversityCheck,
    Vote,
    verify_arena_task_diversity,
)


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_task(suite_id: str, idx: int, *, difficulty: float = 0.5, domain: str = "swe") -> ArenaTask:
    return ArenaTask(
        task_id=f"{suite_id}_t{idx}",
        suite_id=suite_id,
        domain=domain,
        difficulty=difficulty,
        canary_hash=_sha(f"{suite_id}:{idx}"),
        prompt_or_ast={"op": "CONST", "value": idx},
        witness_solution=idx,
        metadata={"contamination_canary": f"canary_{suite_id}_{idx}"},
    )


def _diverse_approve_votes() -> list[Vote]:
    return [
        Vote(
            voter_id="verifier_a",
            model_family="gemini",
            choice="APPROVE",
            rationale="Witness solved and difficulty within ZPD.",
        ),
        Vote(
            voter_id="verifier_b",
            model_family="gpt",
            choice="APPROVE",
            rationale="Canary hash unique and non-contaminated.",
        ),
    ]


class TestCeilingSaturationAndGraveyard:
    def test_wilson_lower_bound_monotonic_and_bounds(self) -> None:
        assert wilson_lower_bound(0, 0) == 0.0
        assert wilson_lower_bound(0, 10) == 0.0
        low = wilson_lower_bound(9, 10)
        high = wilson_lower_bound(48, 50)
        assert 0.0 < low < high < 1.0
        with pytest.raises(ValueError):
            wilson_lower_bound(11, 10)
        with pytest.raises(ValueError):
            wilson_lower_bound(-1, 10)

    def test_top2_ceiling_saturation_transitions_to_graveyarded_with_receipt(self) -> None:
        pc = PivotController()
        arena = FrontierArenaV2(min_trials=10, pivot_controller=pc)
        state = arena.register_suite("easy_suite", "swe", [_make_task("easy_suite", 0)])
        assert state.status == SuiteStatus.ACTIVE

        for _ in range(10):
            arena.record_outcome(TrialOutcome("arm_a", "easy_suite", "easy_suite_t0", True, 0.01, 100.0, "gemini"))
            arena.record_outcome(TrialOutcome("arm_b", "easy_suite", "easy_suite_t0", True, 0.02, 120.0, "gpt"))

        receipt = arena.check_saturation("easy_suite")
        assert isinstance(receipt, RetirementReceipt)
        assert receipt.suite_id == "easy_suite"
        assert receipt.reason == "top2_ceiling_saturation"
        assert set(receipt.top_arms) == {"arm_a", "arm_b"}
        assert receipt.total_trials == 20
        assert len(receipt.receipt_sha256) == 64

        retired = arena._suites["easy_suite"]
        assert retired.status == SuiteStatus.GRAVEYARDED
        assert retired.retirement_receipt is not None
        assert retired.retirement_receipt["receipt_sha256"] == receipt.receipt_sha256
        assert pc.state == PivotState.PIVOT_REQUESTED

        # Calling check_saturation again returns the same immutable receipt
        assert arena.check_saturation("easy_suite") == receipt

    def test_irt_discrimination_collapse_triggers_retirement(self) -> None:
        arena = FrontierArenaV2(
            min_trials=10,
            saturation_threshold=DEFAULT_SATURATION_THRESHOLD,
            point_saturation=DEFAULT_POINT_SATURATION,
            min_discrimination=DEFAULT_MIN_DISCRIMINATION,
        )
        arena.register_suite("flat_suite", "systems", [_make_task("flat_suite", 0, domain="systems")])

        # Both arms at exactly 50% -> not ceiling-saturated, but discrimination = 0.0 < 0.25
        for i in range(10):
            passed = i % 2 == 0
            arena.record_outcome(TrialOutcome("arm_a", "flat_suite", "flat_suite_t0", passed, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("arm_b", "flat_suite", "flat_suite_t0", passed, 0.02, 120.0))

        receipt = arena.check_saturation("flat_suite")
        assert receipt is not None
        assert receipt.reason == "low_irt_discrimination"
        assert receipt.discrimination == pytest.approx(0.0)
        assert arena._suites["flat_suite"].status == SuiteStatus.GRAVEYARDED


class TestZPDReplenishment:
    def test_replenish_requires_graveyarded_suite(self) -> None:
        arena = FrontierArenaV2()
        arena.register_suite("active_suite", "swe", [_make_task("active_suite", 0)])
        with pytest.raises(ValueError, match="GRAVEYARDED"):
            arena.replenish_suite("active_suite", verifier_votes=_diverse_approve_votes())

    def test_replenish_via_autocurriculum_within_zpd_band_and_unique_canaries(self) -> None:
        arena = FrontierArenaV2(min_trials=10, zpd_band=DEFAULT_ZPD_BAND)
        old_state = arena.register_suite("s0", "swe", [_make_task("s0", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("a", "s0", "s0_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("b", "s0", "s0_t0", True, 0.02, 120.0))
        assert arena.check_saturation("s0") is not None

        new_state = replenish_arena_suite(
            arena,
            "s0",
            verifier_votes=_diverse_approve_votes(),
        )
        assert isinstance(new_state, SuiteState)
        assert new_state.status == SuiteStatus.ACTIVE
        assert new_state.generation == old_state.generation + 1
        assert len(new_state.tasks) == 3
        for task in new_state.tasks:
            assert DEFAULT_ZPD_BAND[0] <= task.difficulty <= DEFAULT_ZPD_BAND[1]
            assert task.canary_hash not in old_state.canary_hashes
            assert task.witness_solution is not None

    def test_replenish_rejects_same_family_verifier_votes(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("s_hom", "swe", [_make_task("s_hom", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("a", "s_hom", "s_hom_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("b", "s_hom", "s_hom_t0", True, 0.02, 120.0))
        assert arena.check_saturation("s_hom") is not None

        same_family_votes = [
            Vote("v1", "gemini", "APPROVE", "ok"),
            Vote("v2", "gemini", "APPROVE", "ok"),
        ]
        with pytest.raises(ValueError, match="quorum failed"):
            arena.replenish_suite("s_hom", verifier_votes=same_family_votes)


class TestContaminationCanaryRejection:
    def test_duplicate_canary_within_suite_rejected(self) -> None:
        arena = FrontierArenaV2()
        t1 = _make_task("dup", 0)
        t2 = ArenaTask(
            task_id="dup_t1",
            suite_id="dup",
            domain="swe",
            difficulty=0.5,
            canary_hash=t1.canary_hash,
            prompt_or_ast={"op": "CONST", "value": 2},
            witness_solution=2,
        )
        with pytest.raises(ValueError, match="Duplicate canary_hash"):
            arena.register_suite("dup", "swe", [t1, t2])

    def test_reused_canary_from_graveyarded_suite_rejected(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        t0 = _make_task("old_suite", 0)
        arena.register_suite("old_suite", "swe", [t0])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("a", "old_suite", "old_suite_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("b", "old_suite", "old_suite_t0", True, 0.02, 120.0))
        assert arena.check_saturation("old_suite") is not None

        reused = ArenaTask(
            task_id="new_t0",
            suite_id="new_suite",
            domain="swe",
            difficulty=0.5,
            canary_hash=t0.canary_hash,
            prompt_or_ast={"op": "CONST", "value": 99},
            witness_solution=99,
        )
        with pytest.raises(ValueError, match="Duplicate canary_hash"):
            arena.register_suite("new_suite", "swe", [reused])


class TestLeaderboardAndParetoRanking:
    def test_leaderboard_excludes_graveyarded_suites_and_computes_pareto(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("dead_suite", "swe", [_make_task("dead_suite", 0)])
        arena.register_suite("live_suite", "swe", [_make_task("live_suite", 1)])

        # Saturate dead_suite so it is graveyarded
        for _ in range(10):
            arena.record_outcome(TrialOutcome("arm_fast", "dead_suite", "dead_suite_t0", True, 0.01, 50.0))
            arena.record_outcome(TrialOutcome("arm_dom", "dead_suite", "dead_suite_t0", True, 0.05, 500.0))
        assert arena.check_saturation("dead_suite") is not None

        # On live_suite: arm_fast dominates arm_dom; arm_best has higher quality at higher cost/latency
        arena.record_outcome(TrialOutcome("arm_fast", "live_suite", "live_suite_t1", True, 0.01, 80.0))
        arena.record_outcome(TrialOutcome("arm_fast", "live_suite", "live_suite_t1", False, 0.01, 80.0))
        arena.record_outcome(TrialOutcome("arm_dom", "live_suite", "live_suite_t1", True, 0.05, 200.0))
        arena.record_outcome(TrialOutcome("arm_dom", "live_suite", "live_suite_t1", False, 0.05, 200.0))
        arena.record_outcome(TrialOutcome("arm_best", "live_suite", "live_suite_t1", True, 0.10, 300.0))
        arena.record_outcome(TrialOutcome("arm_best", "live_suite", "live_suite_t1", True, 0.10, 300.0))

        lb = arena.compute_leaderboard(honesty_tag="unit_verified")
        assert isinstance(lb, FrontierLeaderboard)
        assert lb.active_suites_count == 1
        assert lb.retired_saturated_count == 1
        assert lb.honesty_tag == "unit_verified"

        by_arm = {e.arm_id: e for e in lb.entries}
        assert by_arm["arm_fast"].trials_count == 2
        assert by_arm["arm_fast"].is_pareto_optimal is True
        assert by_arm["arm_best"].is_pareto_optimal is True
        assert by_arm["arm_dom"].is_pareto_optimal is False
        assert by_arm["arm_best"].elo_rating > by_arm["arm_fast"].elo_rating

        md = lb.to_markdown()
        assert "Frontier Arena v2 Leaderboard (unit_verified)" in md
        assert json.loads(json.dumps(lb.to_dict()))["active_suites_count"] == 1


class TestPivotAndQuorumGovernance:
    def test_create_and_trigger_arena_rotation_events(self) -> None:
        digest = _sha("ceiling_evidence")
        ev = create_arena_rotation_event(
            PivotEventKind.CEILING_SATURATED,
            "suite_x",
            digest,
            reason="top-2 Wilson LB >= 0.90",
            severity=PivotSeverity.HIGH,
        )
        plan = PivotPlan(
            plan_id="rotate_suite_x_gen1",
            steps=("graveyard_suite_x", "replenish_zpd"),
            trigger_event=ev,
        )
        pc = PivotController()
        final_state = pc.trigger_arena_rotation(ev, plan=plan)
        assert final_state == PivotState.COMMITTED
        assert pc.committed_plan == plan

        ev_contam = create_arena_rotation_event(
            PivotEventKind.CONTAMINATION_DETECTED,
            "suite_y",
            _sha("contam_evidence"),
            reason="duplicate canary hash",
        )
        pc2 = PivotController()
        assert pc2.trigger_arena_rotation(ev_contam) == PivotState.PIVOT_REQUESTED

        with pytest.raises(ValueError, match="CEILING_SATURATED"):
            create_arena_rotation_event(
                PivotEventKind.CONTRACT_BREACH,
                "suite_z",
                digest,
            )

    def test_verify_arena_task_diversity(self) -> None:
        new_canary = _sha("fresh_task")
        ok = verify_arena_task_diversity(new_canary, {_sha("old_task")}, _diverse_approve_votes())
        assert isinstance(ok, ArenaDiversityCheck)
        assert ok.admitted is True
        assert ok.model_families == frozenset({"gemini", "gpt"})

        dup = verify_arena_task_diversity(new_canary, {new_canary}, _diverse_approve_votes())
        assert dup.admitted is False
        assert dup.reason == "duplicate_canary_hash"

        same_fam = verify_arena_task_diversity(
            new_canary,
            set(),
            [Vote("v1", "gemini", "APPROVE", "ok"), Vote("v2", "gemini", "APPROVE", "ok")],
        )
        assert same_fam.admitted is False
        assert same_fam.reason.startswith("quorum_rejected:")


class TestExperimentScientistAndCalibration:
    def test_experiment_scientist_non_ceiling_gate(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("gate_suite", "swe", [_make_task("gate_suite", 0)])
        sci = ExperimentScientist()

        active_gate = sci.check_arena_non_ceiling(arena, suite_id="gate_suite")
        assert active_gate["non_ceiling_ok"] is True

        for _ in range(10):
            arena.record_outcome(TrialOutcome("a", "gate_suite", "gate_suite_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("b", "gate_suite", "gate_suite_t0", True, 0.02, 120.0))

        hyp = PreRegisteredHypothesis(
            hypothesis_id="h_w24c",
            title="Non-ceiling suite paired blind check",
            null_hypothesis="Candidate equals baseline.",
            alternative_hypothesis="Candidate improves over baseline on non-ceiling suite.",
            alpha=0.05,
            p1=0.7,
            seed=42,
        )
        receipt = sci.evaluate_paired_blind(
            hyp,
            [1.0, 0.0, 1.0, 0.0],
            [1.0, 1.0, 1.0, 0.0],
            arena=arena,
            suite_id="gate_suite",
        )
        assert "CEILING_SATURATED(suite_id=gate_suite)" in receipt.notes

    def test_evolve_calibration_irt_bt_and_saturation(self) -> None:
        irt = fit_irt_2pl(
            [
                ("strong", "easy", 1),
                ("strong", "hard", 1),
                ("weak", "easy", 1),
                ("weak", "hard", 0),
            ],
            max_iter=150,
        )
        assert isinstance(irt, IRT2PLResult)
        assert irt.arm_abilities["strong"] > irt.arm_abilities["weak"]
        assert irt.suite_difficulties["hard"] > irt.suite_difficulties["easy"]

        bt = fit_bradley_terry_elo(
            [("alpha", "beta"), ("alpha", "gamma"), ("beta", "gamma")],
            max_iter=150,
        )
        assert isinstance(bt, BradleyTerryEloResult)
        assert bt.ratings["alpha"] > bt.ratings["beta"] > bt.ratings["gamma"]

        sat = check_saturation_confidence(wins=50, total=50, threshold=0.90, discrimination=0.10)
        assert isinstance(sat, SaturationCheckResult)
        assert sat.saturated is True
        assert sat.rate_saturated is True
        assert sat.discrimination_saturated is True


class TestEndToEndSelfTest:
    def test_run_self_test_deterministic_lifecycle(self) -> None:
        result = run_frontier_arena_self_test()
        assert len(result["step1"]["retired_receipts"]) == 1
        assert len(result["step1"]["replenished_suites"]) == 1
        lb = result["leaderboard"]
        assert lb["active_suites_count"] == 1
        assert lb["retired_saturated_count"] == 1
        assert lb["honesty_tag"] == "unit_verified"
        assert len(lb["entries"]) == 2


class TestP1RegressionSuite:
    def test_p1_1_contamination_bypass_blocks_identical_ast_with_different_canary(self) -> None:
        arena = FrontierArenaV2()
        t1 = _make_task("s1", 1)
        arena.register_suite("s1", "swe", [t1])

        # Same AST (prompt_or_ast={"op": "CONST", "value": 1}) but different canary_hash
        t2 = ArenaTask(
            task_id="s2_t1",
            suite_id="s2",
            domain="swe",
            difficulty=0.5,
            canary_hash=_sha("different_canary_salt"),
            prompt_or_ast={"op": "CONST", "value": 1},
            witness_solution=1,
            metadata={"contamination_canary": "different_salt"},
        )
        with pytest.raises(ValueError, match="Duplicate program_hash"):
            arena.register_suite("s2", "swe", [t2])

    def test_p1_2_fake_verifier_quorum_rejects_unanimous_reject(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("s1", "swe", [_make_task("s1", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("arm_a", "s1", "s1_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("arm_b", "s1", "s1_t0", True, 0.02, 120.0))
        arena.check_saturation("s1")

        reject_votes = [
            Vote(voter_id="v1", model_family="gemini", choice="REJECT", rationale="Bad task"),
            Vote(voter_id="v2", model_family="gpt", choice="REJECT", rationale="Contaminated"),
        ]
        with pytest.raises(ValueError):
            arena.replenish_suite(
                "s1",
                verifier_votes=reject_votes,
            )

    def test_p1_3_ceiling_gate_fails_closed_on_10_of_10(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("ceil_suite", "swe", [_make_task("ceil_suite", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("arm_a", "ceil_suite", "ceil_suite_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("arm_b", "ceil_suite", "ceil_suite_t0", True, 0.02, 120.0))

        gate = arena.check_non_ceiling(suite_id="ceil_suite")
        assert gate["non_ceiling_ok"] is False

        sci = ExperimentScientist()
        hyp = PreRegisteredHypothesis(
            hypothesis_id="h_ceil",
            title="Test ceiling gate blocks PROMOTE",
            null_hypothesis="Candidate equals baseline.",
            alternative_hypothesis="Candidate improves over baseline.",
            alpha=0.05,
            p1=0.7,
            seed=42,
        )
        receipt = sci.evaluate_paired_blind(
            hyp,
            [0.0] * 10,
            [1.0] * 10,
            arena=arena,
            suite_id="ceil_suite",
        )
        assert receipt.verdict != "PROMOTE"

    def test_p1_4_synthetic_zpd_difficulty_ratchets_across_generations(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("zpd_0", "swe", [_make_task("zpd_0", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("arm_a", "zpd_0", "zpd_0_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("arm_b", "zpd_0", "zpd_0_t0", True, 0.02, 120.0))
        arena.check_saturation("zpd_0")

        rep1 = replenish_arena_suite(arena, "zpd_0", verifier_votes=_diverse_approve_votes())
        d1 = rep1.tasks[0].difficulty
        assert DEFAULT_ZPD_BAND[0] <= d1 <= DEFAULT_ZPD_BAND[1]

        # Saturate rep1 and replenish again; difficulty should ratchet up
        for _ in range(10):
            arena.record_outcome(TrialOutcome("arm_a", rep1.suite_id, rep1.tasks[0].task_id, True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("arm_b", rep1.suite_id, rep1.tasks[0].task_id, True, 0.02, 120.0))
        arena.check_saturation(rep1.suite_id)

        rep2 = replenish_arena_suite(arena, rep1.suite_id, verifier_votes=_diverse_approve_votes())
        d2 = rep2.tasks[0].difficulty
        assert DEFAULT_ZPD_BAND[0] <= d2 <= DEFAULT_ZPD_BAND[1]
        assert d2 >= d1

    def test_p1_5_bradley_terry_elo_60_40_winner_above_1500(self) -> None:
        bt = fit_bradley_terry_elo(
            [("winner", "loser")] * 60 + [("loser", "winner")] * 40,
            max_iter=200,
        )
        assert bt.ratings["winner"] > 1500.0
        assert bt.ratings["loser"] < 1500.0

    def test_p1_6_late_result_for_graveyarded_suite_is_idempotent(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("late_suite", "swe", [_make_task("late_suite", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("arm_a", "late_suite", "late_suite_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("arm_b", "late_suite", "late_suite_t0", True, 0.02, 120.0))
        receipt = arena.check_saturation("late_suite")
        assert receipt is not None
        assert arena._suites["late_suite"].status == SuiteStatus.GRAVEYARDED

        # Late outcome arriving after GRAVEYARDED must not raise ValueError or create duplicate successor
        arena.record_outcome(TrialOutcome("arm_a", "late_suite", "late_suite_t0", True, 0.01, 100.0))
        assert arena.check_saturation("late_suite") == receipt


class TestP0HardeningNegativeControls:
    def test_arena_task_prompt_dict_and_default_to_dict_exclude_witness_and_canary(self) -> None:
        task = _make_task("leak_suite", 7)
        prompt_d = task.to_prompt_dict()
        default_d = task.to_dict()
        full_d = task.to_dict(include_witness=True)

        assert "witness_solution" not in prompt_d
        assert "contamination_canary" not in prompt_d["metadata"]
        assert "witness_solution" not in default_d
        assert "contamination_canary" not in default_d["metadata"]
        assert full_d["witness_solution"] == 7
        assert full_d["metadata"]["contamination_canary"] == "canary_leak_suite_7"

    def test_spoofed_program_sha256_rejected(self) -> None:
        arena = FrontierArenaV2()
        spoofed = ArenaTask(
            task_id="spoof_t0",
            suite_id="spoof_suite",
            domain="swe",
            difficulty=0.5,
            canary_hash=_sha("spoof_canary"),
            prompt_or_ast={"op": "CONST", "value": 42},
            witness_solution=42,
            metadata={"program_sha256": "0" * 64},
        )
        with pytest.raises(ValueError, match="Spoofed program_sha256"):
            arena.register_suite("spoof_suite", "swe", [spoofed])

    def test_replenish_suite_without_verifier_votes_rejected(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("novote_suite", "swe", [_make_task("novote_suite", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("a", "novote_suite", "novote_suite_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("b", "novote_suite", "novote_suite_t0", True, 0.02, 120.0))
        assert arena.check_saturation("novote_suite") is not None

        with pytest.raises(ValueError, match="verifier_votes is required"):
            arena.replenish_suite("novote_suite", verifier_votes=None)

    def test_step_lifecycle_without_verifier_votes_on_saturation_rejected(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("step_novote", "swe", [_make_task("step_novote", 0)])
        outcomes = []
        for _ in range(10):
            outcomes.append(TrialOutcome("a", "step_novote", "step_novote_t0", True, 0.01, 100.0))
            outcomes.append(TrialOutcome("b", "step_novote", "step_novote_t0", True, 0.02, 120.0))
        with pytest.raises(ValueError, match="verifier_votes is required"):
            arena.step_lifecycle(outcomes, verifier_votes=None)

    def test_same_family_prefix_variants_rejected_by_quorum(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("prefix_suite", "swe", [_make_task("prefix_suite", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("a", "prefix_suite", "prefix_suite_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("b", "prefix_suite", "prefix_suite_t0", True, 0.02, 120.0))
        assert arena.check_saturation("prefix_suite") is not None

        votes = [
            Vote("v1", "gemini-2.5-pro", "APPROVE", "ok"),
            Vote("v2", "gemini-flash", "APPROVE", "ok"),
        ]
        with pytest.raises(ValueError, match="quorum failed"):
            arena.replenish_suite("prefix_suite", verifier_votes=votes)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"cost_usd": -0.01},
            {"compute_cost": -1.0},
            {"latency_ms": -5.0},
            {"input_tokens": -1},
            {"output_tokens": -1},
            {"total_tokens": -1},
        ],
    )
    def test_negative_trial_outcome_metrics_rejected(self, kwargs: dict) -> None:
        base = {
            "arm_id": "a",
            "suite_id": "s",
            "task_id": "t",
            "passed": True,
            "cost_usd": 0.0,
            "latency_ms": 0.0,
        }
        base.update(kwargs)
        with pytest.raises(ValueError):
            TrialOutcome(**base)

    def test_trial_outcome_auto_sums_tokens_and_budget_parity(self) -> None:
        outcome = TrialOutcome(
            "a",
            "s",
            "t",
            True,
            0.01,
            10.0,
            input_tokens=120,
            output_tokens=80,
        )
        assert outcome.total_tokens == 200

        ok_parity, ratio_ok = check_budget_parity(1000, 960, max_ratio=0.05)
        assert ok_parity is True
        assert ratio_ok == pytest.approx(0.04)

        bad_parity, ratio_bad = check_budget_parity(1000, 900, max_ratio=0.05)
        assert bad_parity is False
        assert ratio_bad == pytest.approx(0.10)

    def test_unknown_task_id_rejected_in_record_outcome(self) -> None:
        arena = FrontierArenaV2()
        arena.register_suite("s_task", "swe", [_make_task("s_task", 0)])
        with pytest.raises(ValueError, match="Unknown task_id"):
            arena.record_outcome(TrialOutcome("a", "s_task", "nonexistent_task", True, 0.01, 10.0))

    def test_live_verified_requires_provenance_receipt(self) -> None:
        arena = FrontierArenaV2()
        arena.register_suite("s_live", "swe", [_make_task("s_live", 0)])
        arena.record_outcome(TrialOutcome("a", "s_live", "s_live_t0", True, 0.01, 10.0))

        with pytest.raises(ValueError, match="run_receipt"):
            arena.compute_leaderboard(honesty_tag="live_verified")

        lb = arena.compute_leaderboard(
            honesty_tag="live_verified",
            run_receipt={"receipt_sha256": _sha("run"), "provenance": "unit_test_fixture"},
        )
        assert lb.honesty_tag == "live_verified"
        assert lb.run_receipt is not None


class TestFE01ToFE06Regressions:
    def test_fe01_provider_prefix_and_whitespace_model_family_rejected(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("fe01_suite", "swe", [_make_task("fe01_suite", 0)])
        for _ in range(10):
            arena.record_outcome(TrialOutcome("a", "fe01_suite", "fe01_suite_t0", True, 0.01, 100.0))
            arena.record_outcome(TrialOutcome("b", "fe01_suite", "fe01_suite_t0", True, 0.02, 120.0))
        assert arena.check_saturation("fe01_suite") is not None

        for fam_a, fam_b in [
            ("google/gemini-2.5", "gemini-pro"),
            ("google/gemini-2.5-pro", "gemini-2.5-flash"),
            ("gemini 2.5 pro", "google/gemini-flash"),
        ]:
            votes = [
                Vote("v1", fam_a, "APPROVE", "ok"),
                Vote("v2", fam_b, "APPROVE", "ok"),
            ]
            with pytest.raises(ValueError, match="homogeneous_model_panel_rejected"):
                arena.replenish_suite("fe01_suite", verifier_votes=votes)

    @pytest.mark.parametrize(
        "bad_receipt",
        [
            {"receipt_sha256": "   ", "provenance": "ci"},
            {"receipt_sha256": "not-a-sha", "provenance": "ci"},
            {"receipt_sha256": "A" * 64, "provenance": "ci"},
            {"receipt_sha256": _sha("ok"), "provenance": "   "},
            {"receipt_sha256": _sha("ok"), "provenance": ""},
            {"receipt_sha256": _sha("ok"), "provenance": 123},
            "fake",
        ],
    )
    def test_fe02_live_verified_rejects_invalid_receipt_and_seals_copy(
        self, bad_receipt: object
    ) -> None:
        arena = FrontierArenaV2()
        arena.register_suite("fe02_suite", "swe", [_make_task("fe02_suite", 0)])
        arena.record_outcome(TrialOutcome("a", "fe02_suite", "fe02_suite_t0", True, 0.01, 10.0))

        with pytest.raises(ValueError, match="run_receipt"):
            arena.compute_leaderboard(
                honesty_tag="live_verified",
                run_receipt=bad_receipt,  # type: ignore[arg-type]
            )

        receipt = {"receipt_sha256": _sha("sealed"), "provenance": "ci_run", "nested": {"k": "v"}}
        lb = arena.compute_leaderboard(honesty_tag="live_verified", run_receipt=receipt)
        receipt["provenance"] = "tampered"
        receipt["nested"]["k"] = "tampered"
        assert lb.run_receipt is not None
        assert lb.run_receipt["provenance"] == "ci_run"
        assert lb.run_receipt["nested"]["k"] == "v"
        exported = lb.to_dict()
        exported["run_receipt"]["nested"]["k"] = "tampered_export"
        assert lb.run_receipt["nested"]["k"] == "v"

    def test_fe03_recursive_sanitization_and_deep_copy(self) -> None:
        task = ArenaTask(
            task_id="fe03_t0",
            suite_id="fe03_suite",
            domain="swe",
            difficulty=0.5,
            canary_hash=_sha("fe03_canary"),
            prompt_or_ast={
                "op": "SEQ",
                "args": [
                    {"op": "CONST", "value": 1, "Witness_Solution": 1},
                    {"contamination_canary": "secret_inner", "ok": [1, 2]},
                ],
            },
            witness_solution={"secret": [1, 2]},
            metadata={
                "CONTAMINATION_CANARY": "secret_meta",
                "nested": {"witness_solution": "hidden", "keep": ["x"]},
            },
        )
        prompt_d = task.to_prompt_dict()
        assert "Witness_Solution" not in prompt_d["prompt_or_ast"]["args"][0]
        assert "contamination_canary" not in prompt_d["prompt_or_ast"]["args"][1]
        assert "CONTAMINATION_CANARY" not in prompt_d["metadata"]
        assert "witness_solution" not in prompt_d["metadata"]["nested"]

        # Mutating returned dicts/lists must not mutate ArenaTask internals
        prompt_d["prompt_or_ast"]["args"][1]["ok"].append(999)
        prompt_d["metadata"]["nested"]["keep"].append("mutated")
        assert task.prompt_or_ast["args"][1]["ok"] == [1, 2]
        assert task.metadata["nested"]["keep"] == ["x"]

        full_d = task.to_dict(include_witness=True)
        full_d["witness_solution"]["secret"].append(999)
        full_d["metadata"]["nested"]["keep"].append("mutated_full")
        assert task.witness_solution["secret"] == [1, 2]
        assert task.metadata["nested"]["keep"] == ["x"]

    def test_fe04_case_insensitive_program_sha_and_inert_ast_keys(self) -> None:
        arena = FrontierArenaV2()
        for bad_meta in [
            {"PROGRAM_SHA256": "0" * 64},
            {"PROGRAM_SHA256": ""},
            {"Program_Sha256": "   "},
            {"program_sha256": 12345},
        ]:
            t = ArenaTask(
                task_id="bad_sha_t0",
                suite_id="bad_sha_suite",
                domain="swe",
                difficulty=0.5,
                canary_hash=_sha(f"bad_sha:{bad_meta}"),
                prompt_or_ast={"op": "CONST", "value": 5},
                witness_solution=5,
                metadata=bad_meta,
            )
            with pytest.raises(ValueError, match="Spoofed program_sha256"):
                arena.register_suite("bad_sha_suite", "swe", [t])

        base_task = ArenaTask(
            task_id="ast_t0",
            suite_id="ast_s1",
            domain="swe",
            difficulty=0.5,
            canary_hash=_sha("ast_c1"),
            prompt_or_ast={"op": "ADD", "a": 1, "b": 2},
            witness_solution=3,
        )
        arena.register_suite("ast_s1", "swe", [base_task])

        padded_task = ArenaTask(
            task_id="ast_t1",
            suite_id="ast_s2",
            domain="swe",
            difficulty=0.5,
            canary_hash=_sha("ast_c2"),
            prompt_or_ast={
                "op": "ADD",
                "a": 1,
                "b": 2,
                "_noop": True,
                "_Pad_info": "ignore",
                "_COMMENT": "decoy",
                "_meta_tag": "x",
            },
            witness_solution=3,
        )
        with pytest.raises(ValueError, match="Duplicate program_hash"):
            arena.register_suite("ast_s2", "swe", [padded_task])

    def test_fe05_step_lifecycle_is_atomic_on_rejected_replenishment(self) -> None:
        arena = FrontierArenaV2(min_trials=10)
        arena.register_suite("atomic_suite", "swe", [_make_task("atomic_suite", 0)])
        outcomes = []
        for _ in range(10):
            outcomes.append(TrialOutcome("a", "atomic_suite", "atomic_suite_t0", True, 0.01, 100.0))
            outcomes.append(TrialOutcome("b", "atomic_suite", "atomic_suite_t0", True, 0.02, 120.0))

        with pytest.raises(ValueError, match="quorum failed"):
            arena.step_lifecycle(outcomes, verifier_votes=None)

        assert len(arena._outcomes) == 0
        assert arena._suites["atomic_suite"].status == SuiteStatus.ACTIVE

        same_fam_votes = [
            Vote("v1", "google/gemini-2.5", "APPROVE", "ok"),
            Vote("v2", "gemini-pro", "APPROVE", "ok"),
        ]
        with pytest.raises(ValueError, match="homogeneous_model_panel_rejected"):
            arena.step_lifecycle(outcomes, verifier_votes=same_fam_votes)

        assert len(arena._outcomes) == 0
        assert arena._suites["atomic_suite"].status == SuiteStatus.ACTIVE

    def test_fe06_strict_validation_and_budget_parity_enforcement(self) -> None:
        with pytest.raises(ValueError, match="passed"):
            TrialOutcome("a", "s", "t", "truthy_str", 0.0, 0.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="passed"):
            TrialOutcome("a", "s", "t", 1, 0.0, 0.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="arm_id"):
            TrialOutcome("   ", "s", "t", True, 0.0, 0.0)
        with pytest.raises(ValueError, match="total_tokens"):
            TrialOutcome(
                "a",
                "s",
                "t",
                True,
                0.0,
                0.0,
                input_tokens=10000,
                output_tokens=5000,
                total_tokens=1,
            )

        for bad_diff in (True, False, "0.5", float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError, match="difficulty"):
                ArenaTask(
                    task_id="bad_diff",
                    suite_id="s",
                    domain="swe",
                    difficulty=bad_diff,  # type: ignore[arg-type]
                    canary_hash=_sha("bad_diff"),
                    prompt_or_ast={"op": "CONST", "value": 1},
                    witness_solution=1,
                )

        for bad_min_trials in (-5, 0, True, "10"):
            with pytest.raises(ValueError, match="min_trials"):
                FrontierArenaV2(min_trials=bad_min_trials)  # type: ignore[arg-type]

        arena = FrontierArenaV2()
        arena.register_suite("bp_suite", "swe", [_make_task("bp_suite", 0)])
        arena.record_outcome(
            TrialOutcome(
                "generalist",
                "bp_suite",
                "bp_suite_t0",
                False,
                0.01,
                100.0,
                input_tokens=500,
                output_tokens=500,
            )
        )
        arena.record_outcome(
            TrialOutcome(
                "token_whale",
                "bp_suite",
                "bp_suite_t0",
                True,
                0.01,
                100.0,
                input_tokens=5_000_000,
                output_tokens=5_000_000,
            )
        )
        lb = arena.compute_leaderboard(honesty_tag="unit_verified")
        ranked_arms = [e.arm_id for e in lb.entries]
        assert ranked_arms == ["generalist"]
        assert "token_whale" not in ranked_arms
