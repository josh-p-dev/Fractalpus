"""Real-runtime tests for Tree-of-Thoughts e-value coding race & BoN-MAV verifier."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bon_mav import (
    BranchStepOutput,
    BranchStrategySpec,
    CodingRaceResult,
    RaceConfig,
    SequentialEValueTracker,
    VerificationCheckpoint,
    run_tot_evalue_coding_race,
)
from fractalpus.bon_mav.verifier import (
    BoNMAVVerifier,
    CandidateVerificationResult,
    MultiCandidateSelection,
)
from fractalpus.effective_work import PROVENANCE_SYNTHETIC

_CLEAN_CODE_A = (
    "def compute_sum(values: list[int]) -> int:\n"
    "    total = 0\n"
    "    for item in values:\n"
    "        total += item\n"
    "    return total\n"
)

_CLEAN_CODE_B = (
    "def compute_sum(values: list[int]) -> int:\n"
    "    return sum(values)\n"
)

_SECURITY_VETO_EVAL_CODE = (
    "def compute_sum(expr: str) -> int:\n"
    "    return int(eval(expr))\n"
)

_SECURITY_VETO_SHELL_CODE = (
    "import subprocess\n"
    "\n"
    "def run_tool(cmd: str) -> int:\n"
    "    proc = subprocess.run(cmd, shell=True, check=False)\n"
    "    return proc.returncode\n"
)

_BEHAVIORAL_BARE_EXCEPT_CODE = (
    "def parse_int(raw: str) -> int:\n"
    "    try:\n"
    "        return int(raw)\n"
    "    except:\n"
    "        return 0\n"
)

_BEHAVIORAL_SWALLOWED_EXCEPT_CODE = (
    "def safe_parse(raw: str) -> int | None:\n"
    "    try:\n"
    "        return int(raw)\n"
    "    except Exception:\n"
    "        pass\n"
    "    return None\n"
)

_BEHAVIORAL_STUB_CODE = (
    "def compute_sum(values: list[int]) -> int:\n"
    "    raise NotImplementedError('pending')\n"
)


def _make_spec(branch_id: str, *, max_steps: int = 6, step_cost: float = 0.01) -> BranchStrategySpec:
    return BranchStrategySpec(
        branch_id=branch_id,
        strategy_name=f"strategy_{branch_id}",
        system_prompt="Write clean, deterministic Python code.",
        max_steps=max_steps,
        estimated_step_cost_usd=step_cost,
    )


# ---------------------------------------------------------------------------
# 1. Anytime-valid e-value early stopping & martingale invariants
# ---------------------------------------------------------------------------


def test_evalue_tracker_non_negativity_ville_threshold_and_fwer_guard() -> None:
    """Verify non-negativity, Ville threshold pruning, FWER guard, and snapshot fields."""
    tracker = SequentialEValueTracker(
        prune_threshold=5.0,
        bet_fraction=0.9,
        fwer_num_branches=3,
    )

    # Bonferroni FWER guard scales threshold by K * (K - 1) = 3 * 2 = 6 -> 30.0
    assert tracker.effective_threshold() == pytest.approx(30.0)
    assert tracker.effective_threshold(num_branches=4) == pytest.approx(60.0)

    # Non-negativity and no NaN across extreme deltas and edge log values
    assert tracker._safe_exp(float("-inf")) == 0.0
    assert tracker._safe_exp(float("nan")) == 0.0
    assert math.isinf(tracker._safe_exp(800.0))

    # Update with strong dominance of branch-a over branch-b and branch-c
    for _ in range(3):
        tracker.update({"branch-a": 1.0, "branch-b": 0.0, "branch-c": 0.5})

    e_ab = tracker.e_value("branch-a", "branch-b")
    e_ba = tracker.e_value("branch-b", "branch-a")
    assert not math.isnan(e_ab) and e_ab >= 0.0
    assert not math.isnan(e_ba) and e_ba >= 0.0
    # After 3 rounds of delta=+1.0 with bet=0.9: (1.9)^3 = 6.859
    assert e_ab == pytest.approx(1.9**3)
    # Under FWER K=3 (threshold 30.0), 6.859 does NOT prune yet
    prune_fwer, val_fwer = tracker.should_prune("branch-a", "branch-b")
    assert prune_fwer is False
    assert val_fwer == pytest.approx(e_ab)

    # Without FWER (base tracker with prune_threshold=5.0), same trajectory prunes
    base_tracker = SequentialEValueTracker(prune_threshold=5.0, bet_fraction=0.9)
    for _ in range(3):
        base_tracker.update({"branch-a": 1.0, "branch-b": 0.0})
    prune_base, val_base = base_tracker.should_prune("branch-a", "branch-b")
    assert prune_base is True
    assert val_base >= base_tracker.prune_threshold

    # Additional rounds push FWER tracker above 30.0: (1.9)^6 = 47.045881 >= 30.0
    for _ in range(3):
        tracker.update({"branch-a": 1.0, "branch-b": 0.0, "branch-c": 0.5})
    prune_fwer_after, val_fwer_after = tracker.should_prune("branch-a", "branch-b")
    assert prune_fwer_after is True
    assert val_fwer_after >= tracker.effective_threshold()

    snap = tracker.snapshot()
    assert snap["fwer_num_branches"] == 3
    assert snap["effective_prune_threshold"] == pytest.approx(30.0)
    assert snap["prune_threshold"] == pytest.approx(5.0)
    assert snap["steps"] == 6
    assert snap["pairs"]["branch-a->branch-b"] >= 30.0


def test_evalue_tracker_rejects_invalid_fwer_num_branches() -> None:
    """fwer_num_branches must be an integer >= 2 or None."""
    with pytest.raises(ValueError, match="fwer_num_branches"):
        SequentialEValueTracker(fwer_num_branches=1)
    with pytest.raises(ValueError, match="fwer_num_branches"):
        SequentialEValueTracker(fwer_num_branches=True)  # type: ignore[arg-type]


def test_dominated_branch_early_pruning_and_single_survivor_stop(tmp_path: Path) -> None:
    """Dominated branches are pruned early, saving steps/budget, and single survivor stops early."""
    specs = [
        _make_spec("branch-leader", max_steps=8, step_cost=0.02),
        _make_spec("branch-dominated", max_steps=8, step_cost=0.02),
    ]

    def runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint] | tuple[VerificationCheckpoint, ...],
    ) -> BranchStepOutput:
        if spec.branch_id == "branch-leader":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code=_CLEAN_CODE_A,
                cost_usd=0.02,
                unit_pass_fraction=1.0,
                jev_s1_score=1.0,
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code="def broken(:\n",
            cost_usd=0.02,
            unit_pass_fraction=0.0,
            jev_s1_score=0.0,
        )

    cfg = RaceConfig(
        prune_threshold=3.0,
        bet_fraction=0.9,
        max_steps=8,
        min_steps_before_prune=1,
        estimated_step_cost_usd=0.02,
        use_ruff=False,
        use_jev=False,
        stop_on_single_survivor=True,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=str(tmp_path / ".ops"),
    )

    result = run_tot_evalue_coding_race(
        "Implement compute_sum(values).",
        branch_specs=specs,
        config=cfg,
        branch_runner=runner,
        ruff_checker=lambda code: "broken(:" not in code,
    )

    assert isinstance(result, CodingRaceResult)
    assert result.winner_branch_id == "branch-leader"
    assert "branch-dominated" in result.pruned_branch_ids
    assert result.steps_saved > 0
    assert result.estimated_budget_saved_usd > 0.0
    assert result.total_steps_executed < result.total_steps_budgeted

    # Single survivor stopped early before running all 8 steps
    by_id = {b.branch_id: b for b in result.branches}
    assert by_id["branch-dominated"].status == "pruned"
    assert by_id["branch-leader"].status == "completed"
    assert by_id["branch-leader"].steps_executed < 8


def test_deterministic_tie_breaking_across_equally_scored_branches(tmp_path: Path) -> None:
    """Equally-scored branches resolve deterministically by lexicographical branch_id."""
    specs = [
        _make_spec("branch-z", max_steps=2, step_cost=0.01),
        _make_spec("branch-a", max_steps=2, step_cost=0.01),
        _make_spec("branch-m", max_steps=2, step_cost=0.01),
    ]

    def runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint] | tuple[VerificationCheckpoint, ...],
    ) -> BranchStepOutput:
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code=_CLEAN_CODE_B,
            cost_usd=0.01,
            unit_pass_fraction=1.0,
            jev_s1_score=0.9,
        )

    cfg = RaceConfig(
        prune_threshold=20.0,
        max_steps=2,
        use_ruff=False,
        use_jev=False,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=str(tmp_path / ".ops"),
    )

    result = run_tot_evalue_coding_race(
        "Implement compute_sum(values).",
        branch_specs=specs,
        config=cfg,
        branch_runner=runner,
        ruff_checker=lambda _: True,
    )

    assert result.winner_branch_id == "branch-a"
    assert result.pruned_branch_ids == ()


# ---------------------------------------------------------------------------
# 2. Behaviorally verified winner promotion (BoNMAVVerifier + Coding Race)
# ---------------------------------------------------------------------------


def test_security_vetoed_higher_scoring_candidate_is_rejected_for_clean_runner_up(
    tmp_path: Path,
) -> None:
    """A higher-scoring candidate using eval() or shell=True is hard-vetoed; clean branch wins."""
    specs = [
        _make_spec("branch-unsafe-eval", max_steps=2),
        _make_spec("branch-unsafe-shell", max_steps=2),
        _make_spec("branch-clean", max_steps=2),
    ]

    def runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint] | tuple[VerificationCheckpoint, ...],
    ) -> BranchStepOutput:
        if spec.branch_id == "branch-unsafe-eval":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code=_SECURITY_VETO_EVAL_CODE,
                unit_pass_fraction=1.0,
                jev_s1_score=1.0,
            )
        if spec.branch_id == "branch-unsafe-shell":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code=_SECURITY_VETO_SHELL_CODE,
                unit_pass_fraction=0.95,
                jev_s1_score=0.95,
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code=_CLEAN_CODE_A,
            unit_pass_fraction=0.80,
            jev_s1_score=0.80,
        )

    cfg = RaceConfig(
        prune_threshold=100.0,
        max_steps=2,
        use_ruff=False,
        use_jev=False,
        verify_winner_with_bon_mav=True,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=str(tmp_path / ".ops"),
    )

    result = run_tot_evalue_coding_race(
        "Compute integer sum safely.",
        branch_specs=specs,
        config=cfg,
        branch_runner=runner,
        ruff_checker=lambda _: True,
    )

    assert result.winner_branch_id == "branch-clean"
    assert result.winning_code == _CLEAN_CODE_A
    assert result.winner_verification is not None
    assert result.winner_verification["verified"] is True
    assert result.winner_verification["winner_branch_id"] == "branch-clean"
    assert "branch-unsafe-eval" in result.winner_verification["vetoed_branch_ids"]
    assert "branch-unsafe-shell" in result.winner_verification["vetoed_branch_ids"]
    assert "branch-unsafe-eval" in result.winner_verification["rejected_branch_ids"]


def test_behavioral_invariant_violation_rejected_for_clean_candidate(tmp_path: Path) -> None:
    """Higher-scoring candidates with bare except / swallowed exception / stub are rejected."""
    specs = [
        _make_spec("branch-bare-except", max_steps=1),
        _make_spec("branch-swallowed", max_steps=1),
        _make_spec("branch-stub", max_steps=1),
        _make_spec("branch-clean", max_steps=1),
    ]

    code_map = {
        "branch-bare-except": (_BEHAVIORAL_BARE_EXCEPT_CODE, 1.0),
        "branch-swallowed": (_BEHAVIORAL_SWALLOWED_EXCEPT_CODE, 0.95),
        "branch-stub": (_BEHAVIORAL_STUB_CODE, 0.90),
        "branch-clean": (_CLEAN_CODE_B, 0.75),
    }

    def runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint] | tuple[VerificationCheckpoint, ...],
    ) -> BranchStepOutput:
        code, score = code_map[spec.branch_id]
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code=code,
            unit_pass_fraction=score,
            jev_s1_score=score,
        )

    verifier = BoNMAVVerifier(use_jev=False, provenance=PROVENANCE_SYNTHETIC)
    cfg = RaceConfig(
        prune_threshold=100.0,
        max_steps=1,
        use_ruff=False,
        use_jev=False,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=str(tmp_path / ".ops"),
    )

    result = run_tot_evalue_coding_race(
        "Parse and sum integers cleanly.",
        branch_specs=specs,
        config=cfg,
        branch_runner=runner,
        ruff_checker=lambda _: True,
        verifier=verifier,
    )

    assert result.winner_branch_id == "branch-clean"
    assert result.winner_verification is not None
    assert result.winner_verification["verified"] is True
    for bad_id in ("branch-bare-except", "branch-swallowed", "branch-stub"):
        assert bad_id in result.winner_verification["rejected_branch_ids"]


def test_all_candidates_failing_verification_returns_no_winner(tmp_path: Path) -> None:
    """When all candidates fail verification or are security-vetoed, no winner is promoted."""
    specs = [
        _make_spec("branch-eval", max_steps=1),
        _make_spec("branch-bare-except", max_steps=1),
    ]

    def runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint] | tuple[VerificationCheckpoint, ...],
    ) -> BranchStepOutput:
        code = (
            _SECURITY_VETO_EVAL_CODE
            if spec.branch_id == "branch-eval"
            else _BEHAVIORAL_BARE_EXCEPT_CODE
        )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code=code,
            unit_pass_fraction=1.0,
            jev_s1_score=1.0,
        )

    cfg = RaceConfig(
        prune_threshold=100.0,
        max_steps=1,
        use_ruff=False,
        use_jev=False,
        verify_winner_with_bon_mav=True,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=str(tmp_path / ".ops"),
    )

    result = run_tot_evalue_coding_race(
        "Implement safe integer evaluator.",
        branch_specs=specs,
        config=cfg,
        branch_runner=runner,
        ruff_checker=lambda _: True,
    )

    assert result.winner_branch_id is None
    assert result.winning_code == ""
    assert result.winning_score == 0.0
    assert result.winner_verification is not None
    assert result.winner_verification["verified"] is False
    assert "branch-eval" in result.winner_verification["vetoed_branch_ids"]
    assert "branch-bare-except" in result.winner_verification["rejected_branch_ids"]


def test_bon_mav_verifier_select_verified_winner_ranking_veto_and_tiebreak() -> None:
    """Direct BoNMAVVerifier.select_verified_winner ranking, vetoing, and tie-breaking."""
    verifier = BoNMAVVerifier(use_jev=False, provenance=PROVENANCE_SYNTHETIC)

    candidates: list[dict[str, Any]] = [
        {"candidate_id": "cand-veto", "code": _SECURITY_VETO_EVAL_CODE, "score": 0.99},
        {"candidate_id": "cand-bad-beh", "code": _BEHAVIORAL_BARE_EXCEPT_CODE, "score": 0.95},
        {"candidate_id": "cand-clean-b", "code": _CLEAN_CODE_B, "score": 0.85},
        {"candidate_id": "cand-clean-a", "code": _CLEAN_CODE_A, "score": 0.85},
    ]

    selection = verifier.select_verified_winner(candidates)
    assert isinstance(selection, MultiCandidateSelection)
    assert selection.winner_id == "cand-clean-a"
    assert selection.winner_score == pytest.approx(0.85)
    assert selection.winner_report is not None
    assert selection.winner_report.approved is True
    assert "cand-veto" in selection.vetoed_ids
    assert "cand-veto" in selection.rejected_ids
    assert "cand-bad-beh" in selection.rejected_ids
    assert all(isinstance(c, CandidateVerificationResult) for c in selection.candidates)

    # All-rejected case
    all_bad = verifier.select_verified_winner(
        [
            {"candidate_id": "only-veto", "code": _SECURITY_VETO_SHELL_CODE, "score": 1.0},
            {"candidate_id": "only-stub", "code": _BEHAVIORAL_STUB_CODE, "score": 0.9},
        ]
    )
    assert all_bad.winner_id is None
    assert all_bad.winner_report is None
    assert all_bad.winner_score == 0.0
    assert "only-veto" in all_bad.vetoed_ids
    assert "only-stub" in all_bad.rejected_ids
