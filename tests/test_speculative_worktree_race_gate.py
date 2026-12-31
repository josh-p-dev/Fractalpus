"""Real behavioral tests for uncertainty-threshold gating and zero-leak worktree cleanup."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.speculative.uncertainty_gate import (
    SpeculationArmV1,
    UncertaintyGateDecision,
    evaluate_uncertainty_threshold_gate,
    validate_uncertainty_signals,
    validate_unit_score,
)
from fractalpus.speculative.worktree_race import (
    SpeculativeWorktreeRace,
    verify_zero_leaked_worktrees,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _init_temp_repo(repo_root: Path) -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    kwargs = windows_silent_subprocess_kwargs()
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.name", "Spec Gate Test"],
        ["git", "config", "user.email", "spec-gate@example.com"],
    ):
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout

    (repo_root / "sample.py").write_text(
        "def value() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    for cmd in (
        ["git", "add", "sample.py"],
        ["git", "commit", "-m", "initial"],
    ):
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
    return repo_root


def _make_arms(k: int = 2) -> list[SpeculationArmV1]:
    arms = [
        SpeculationArmV1(
            arm_id="arm-alpha",
            model_family="alpha",
            model_slug="alpha-model",
            prompt_strategy="direct_minimal",
            role_bias="pragmatic",
        ),
        SpeculationArmV1(
            arm_id="arm-beta",
            model_family="beta",
            model_slug="beta-model",
            prompt_strategy="adversarial_edge_first",
            role_bias="verifier",
        ),
    ]
    return arms[:k]


@pytest.mark.parametrize(
    "bad_value",
    [
        None,
        True,
        False,
        "0.5",
        math.nan,
        math.inf,
        -math.inf,
        -0.01,
        1.01,
    ],
)
def test_validate_unit_score_rejects_invalid_values(bad_value: Any) -> None:
    with pytest.raises(ValueError):
        validate_unit_score(bad_value, field_name="epistemic_uncertainty")


def test_validate_unit_score_accepts_boundary_values() -> None:
    assert validate_unit_score(0) == 0.0
    assert validate_unit_score(1) == 1.0
    assert validate_unit_score(0.42) == 0.42


def test_validate_uncertainty_signals_rejects_missing_and_non_mapping() -> None:
    with pytest.raises(TypeError, match="mapping"):
        validate_uncertainty_signals(["not", "a", "mapping"])  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="coupling_risk"):
        validate_uncertainty_signals({"epistemic_uncertainty": 0.5})

    with pytest.raises(ValueError, match="epistemic_uncertainty"):
        validate_uncertainty_signals({"coupling_risk": 0.5})


def test_uncertainty_threshold_gate_fail_closed_and_deterministic() -> None:
    # Low signals -> deterministic skip (k=1, valid=True, trigger=False).
    skip_decision = evaluate_uncertainty_threshold_gate(
        {"epistemic_uncertainty": 0.2, "coupling_risk": 0.3},
        uncertainty_threshold=0.4,
        coupling_threshold=0.55,
        failure_streak=0,
    )
    assert isinstance(skip_decision, UncertaintyGateDecision)
    assert skip_decision.valid is True
    assert skip_decision.trigger is False
    assert skip_decision.k == 1
    assert skip_decision.error is None

    # Uncertainty at threshold -> deterministic trigger (k>=2).
    trigger_decision = evaluate_uncertainty_threshold_gate(
        {"epistemic_uncertainty": 0.4, "coupling_risk": 0.1},
        uncertainty_threshold=0.4,
        coupling_threshold=0.55,
        failure_streak=0,
    )
    assert trigger_decision.valid is True
    assert trigger_decision.trigger is True
    assert trigger_decision.k >= 2

    # Invalid signal (NaN / Inf / bool / missing / out-of-range) -> fail-closed skip.
    for bad_signals in (
        None,
        {"epistemic_uncertainty": math.nan, "coupling_risk": 0.2},
        {"epistemic_uncertainty": 0.2, "coupling_risk": math.inf},
        {"epistemic_uncertainty": True, "coupling_risk": 0.2},
        {"epistemic_uncertainty": 1.5, "coupling_risk": 0.2},
        {"epistemic_uncertainty": 0.2},
    ):
        decision = evaluate_uncertainty_threshold_gate(bad_signals)
        assert decision.valid is False
        assert decision.trigger is False
        assert decision.k == 1
        assert decision.error is not None

    # Invalid threshold or bool failure_streak -> fail-closed skip.
    for bad_thresh in (math.nan, math.inf, -0.1, 1.2, True):
        decision = evaluate_uncertainty_threshold_gate(
            {"epistemic_uncertainty": 0.9, "coupling_risk": 0.9},
            uncertainty_threshold=bad_thresh,  # type: ignore[arg-type]
        )
        assert decision.valid is False
        assert decision.trigger is False
        assert decision.k == 1

    bad_streak = evaluate_uncertainty_threshold_gate(
        {"epistemic_uncertainty": 0.9, "coupling_risk": 0.9},
        failure_streak=True,  # type: ignore[arg-type]
    )
    assert bad_streak.valid is False
    assert bad_streak.trigger is False
    assert bad_streak.k == 1


def test_zero_leaked_worktrees_on_normal_exit(tmp_path: Path) -> None:
    repo_root = _init_temp_repo(tmp_path / "repo_ok")
    wt_base = tmp_path / "wt_ok"
    arms = _make_arms(2)

    with SpeculativeWorktreeRace(
        repo_root,
        arms,
        worktree_base=wt_base,
        run_id="gate-ok",
    ) as race:
        outcomes = race.run(
            lambda arm, wt: (wt / f"{arm.arm_id}.txt").write_text("ok\n", encoding="utf-8")
        )
        assert len(outcomes) == 2
        assert all(o.status == "completed" for o in outcomes)

    report = verify_zero_leaked_worktrees(repo_root)
    assert report["clean"] is True
    assert report["leaked_worktrees"] == []
    assert report["leaked_branches"] == []
    assert (repo_root / "sample.py").read_text(encoding="utf-8").strip().endswith("return 1")


def test_zero_leaked_worktrees_on_executor_exception(tmp_path: Path) -> None:
    repo_root = _init_temp_repo(tmp_path / "repo_exec_err")
    wt_base = tmp_path / "wt_exec_err"
    arms = _make_arms(2)

    def _boom_arm(arm: SpeculationArmV1, wt: Path) -> None:
        if arm.arm_id == "arm-beta":
            raise RuntimeError("arm-beta failed")
        (wt / "ok.txt").write_text("fine\n", encoding="utf-8")

    with SpeculativeWorktreeRace(
        repo_root,
        arms,
        worktree_base=wt_base,
        run_id="gate-exec-err",
    ) as race:
        outcomes = race.run(_boom_arm)

    by_id = {o.arm_id: o for o in outcomes}
    assert by_id["arm-alpha"].status == "completed"
    assert by_id["arm-beta"].status == "error"
    report = verify_zero_leaked_worktrees(repo_root)
    assert report["clean"] is True
    assert report["leaked_worktrees"] == []
    assert report["leaked_branches"] == []


def test_zero_leaked_worktrees_on_with_block_exception(tmp_path: Path) -> None:
    repo_root = _init_temp_repo(tmp_path / "repo_with_err")
    wt_base = tmp_path / "wt_with_err"
    arms = _make_arms(2)

    with (
        pytest.raises(RuntimeError, match="with-block failure"),
        SpeculativeWorktreeRace(
            repo_root,
            arms,
            worktree_base=wt_base,
            run_id="gate-with-err",
        ) as race,
    ):
        assert len(race.worktrees) == 2
        raise RuntimeError("with-block failure")

    report = verify_zero_leaked_worktrees(repo_root)
    assert report["clean"] is True
    assert report["leaked_worktrees"] == []
    assert report["leaked_branches"] == []
