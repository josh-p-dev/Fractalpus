"""Behavioral tests for backpressure-aware speculative branch pruner (XO-3, #7460)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fractalpus.speculative.candidate_pruner import (
    SpeculativeCandidatePruner,
    evaluate_pressure,
    prune_candidates,
)
from fractalpus.speculative.uncertainty_gate import SpeculationArmV1
from fractalpus.speculative.worktree_race import (
    CandidateOutcome,
    SpeculativeWorktreeRace,
)


def _make_outcome(
    arm_id: str,
    *,
    status: str = "completed",
    latency_ms: float = 100.0,
    net_loc_delta: int = 10,
    error: str | None = None,
    ci_passed: bool | None = True,
    extra_metadata: dict | None = None,
) -> CandidateOutcome:
    metadata: dict = {}
    if ci_passed is not None:
        metadata["ci_passed"] = ci_passed
    if extra_metadata:
        metadata.update(extra_metadata)
    return CandidateOutcome(
        arm_id=arm_id,
        model_family="test-family",
        branch_name=f"spec/test/{arm_id}",
        worktree_path=f"/tmp/{arm_id}",
        status=status,
        diff_patch="",
        files_changed=["a.py"],
        insertions=max(0, net_loc_delta),
        deletions=0,
        net_loc_delta=net_loc_delta,
        latency_ms=latency_ms,
        error=error,
        metadata=metadata,
    )


def test_pareto_dominance_pruning() -> None:
    fast_clean = _make_outcome("arm-fast", latency_ms=50.0, net_loc_delta=5, ci_passed=True)
    slow_heavy = _make_outcome("arm-slow", latency_ms=200.0, net_loc_delta=20, ci_passed=True)
    fast_heavy = _make_outcome("arm-tradeoff", latency_ms=40.0, net_loc_delta=30, ci_passed=True)

    receipt = prune_candidates(
        [fast_clean, slow_heavy, fast_heavy],
        pressure_snapshot={"free_ram_mb": 4096.0, "cpu_pct": 20.0},
    )

    assert set(receipt.kept_arm_ids) == {"arm-fast", "arm-tradeoff"}
    assert len(receipt.pruned_arms) == 1
    pruned = receipt.pruned_arms[0]
    assert pruned.arm_id == "arm-slow"
    assert pruned.reason == "dominated"
    assert pruned.dominated_by == "arm-fast"
    assert receipt.saved_latency_ms == 200.0


def test_early_stop_on_fatal_failure() -> None:
    passing = _make_outcome("arm-ok", latency_ms=80.0, net_loc_delta=5, ci_passed=True)
    errored = _make_outcome(
        "arm-err",
        status="error",
        latency_ms=120.0,
        error="RuntimeError: boom",
        ci_passed=None,
    )
    ci_failed = _make_outcome("arm-ci-fail", latency_ms=60.0, ci_passed=False)

    receipt = prune_candidates([passing, errored, ci_failed])

    assert receipt.kept_arm_ids == ["arm-ok"]
    reasons = {p.arm_id: p.reason for p in receipt.pruned_arms}
    assert reasons == {
        "arm-err": "early_failure",
        "arm-ci-fail": "early_failure",
    }
    assert receipt.saved_latency_ms == 180.0
    assert receipt.best_arm_id == "arm-ok"


def test_ram_backpressure_prunes_non_best_preserves_best() -> None:
    a = _make_outcome("arm-a", latency_ms=40.0, net_loc_delta=25, ci_passed=True)
    b = _make_outcome("arm-b", latency_ms=90.0, net_loc_delta=5, ci_passed=True)

    receipt = prune_candidates(
        [a, b],
        pressure_snapshot={"free_ram_mb": 128.0, "cpu_pct": 30.0},
        ram_min_free_mb=512.0,
        cpu_high_water_pct=92.0,
    )

    assert receipt.kept_arm_ids == ["arm-a"]
    assert receipt.best_arm_id == "arm-a"
    assert len(receipt.pruned_arms) == 1
    assert receipt.pruned_arms[0].arm_id == "arm-b"
    assert receipt.pruned_arms[0].reason == "ram_backpressure"
    assert receipt.pressure_snapshot["free_ram_mb"] == 128.0
    assert receipt.saved_latency_ms == 90.0


def test_cpu_backpressure_prunes_non_best_preserves_best() -> None:
    a = _make_outcome("arm-a", latency_ms=40.0, net_loc_delta=25, ci_passed=True)
    b = _make_outcome("arm-b", latency_ms=90.0, net_loc_delta=5, ci_passed=True)

    receipt = prune_candidates(
        [a, b],
        pressure_snapshot={"free_ram_mb": 8192.0, "cpu_pct": 98.5},
        ram_min_free_mb=512.0,
        cpu_high_water_pct=92.0,
    )

    assert receipt.kept_arm_ids == ["arm-a"]
    assert len(receipt.pruned_arms) == 1
    assert receipt.pruned_arms[0].arm_id == "arm-b"
    assert receipt.pruned_arms[0].reason == "cpu_backpressure"


def test_best_so_far_invariant_under_severe_backpressure() -> None:
    sole = _make_outcome("arm-sole", latency_ms=500.0, net_loc_delta=50, ci_passed=True)

    receipt = prune_candidates(
        [sole],
        pressure_snapshot={"free_ram_mb": 1.0, "cpu_pct": 99.9},
        ram_min_free_mb=512.0,
        cpu_high_water_pct=92.0,
    )

    assert receipt.kept_arm_ids == ["arm-sole"]
    assert receipt.pruned_arms == []
    assert receipt.saved_latency_ms == 0.0
    assert receipt.best_arm_id == "arm-sole"


def test_all_failed_keeps_lowest_latency_fallback() -> None:
    slow_err = _make_outcome("arm-slow-err", status="timeout", latency_ms=300.0, error="timeout")
    fast_err = _make_outcome("arm-fast-err", status="error", latency_ms=50.0, error="fail")

    receipt = prune_candidates([slow_err, fast_err])

    assert receipt.kept_arm_ids == ["arm-fast-err"]
    assert len(receipt.pruned_arms) == 1
    assert receipt.pruned_arms[0].arm_id == "arm-slow-err"
    assert receipt.pruned_arms[0].reason == "early_failure"


def test_empty_outcomes_and_receipt_serialization() -> None:
    receipt = prune_candidates([], pressure_snapshot={"free_ram_mb": 2048.0, "cpu_pct": 10.0})
    payload = receipt.to_dict()

    assert payload == {
        "kept_arm_ids": [],
        "pruned_arms": [],
        "pressure_snapshot": {"free_ram_mb": 2048.0, "cpu_pct": 10.0},
        "saved_latency_ms": 0.0,
        "best_arm_id": None,
    }


def test_evaluate_pressure_and_threshold_validation() -> None:
    assert evaluate_pressure(None) == (False, False)
    assert evaluate_pressure({"free_ram_mb": 100.0, "cpu_pct": 95.0}) == (True, True)
    assert evaluate_pressure({"free_ram_mb": 2048.0, "cpu_pct": 25.0}) == (False, False)

    with pytest.raises(ValueError, match="ram_min_free_mb"):
        SpeculativeCandidatePruner(ram_min_free_mb=-1.0)
    with pytest.raises(ValueError, match="cpu_high_water_pct"):
        SpeculativeCandidatePruner(cpu_high_water_pct=101.0)


def test_worktree_race_wires_candidate_pruner(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wt_base = tmp_path / "wts"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    arms = [
        SpeculationArmV1(
            arm_id="arm-pass",
            model_family="fam-a",
            model_slug="model-a",
            prompt_strategy="direct_minimal",
            role_bias="pragmatic_minimal_diff",
        ),
        SpeculationArmV1(
            arm_id="arm-fail",
            model_family="fam-b",
            model_slug="model-b",
            prompt_strategy="first_principles_refactor",
            role_bias="systems_architect",
        ),
    ]

    def _exec(arm: SpeculationArmV1, wt: Path) -> dict[str, bool]:
        if arm.arm_id == "arm-fail":
            raise RuntimeError("intentional failure")
        (wt / "note.txt").write_text("ok\n", encoding="utf-8")
        return {"ci_passed": True}

    with SpeculativeWorktreeRace(repo, arms, worktree_base=wt_base) as race:
        outcomes = race.run(_exec)
        assert len(outcomes) == 2
        receipt = race.last_pruning_receipt
        assert receipt is not None
        assert receipt.kept_arm_ids == ["arm-pass"]
        assert len(receipt.pruned_arms) == 1
        assert receipt.pruned_arms[0].arm_id == "arm-fail"
        assert receipt.pruned_arms[0].reason == "early_failure"

        override_receipt = race.prune_outcomes(
            pressure_snapshot={"free_ram_mb": 4096.0, "cpu_pct": 10.0}
        )
        assert override_receipt.kept_arm_ids == ["arm-pass"]
