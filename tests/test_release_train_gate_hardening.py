"""Behavioral hardening tests for release-train monotonic ratchet gate and rollback planner."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.release_train.monotonic_ratchet_gate import (
    _parse_entry_timestamp,
    run_monotonic_ratchet_gate,
)
from fractalpus.release_train.rollback_planner import (
    AffectedArtifacts,
    DestructivePlanError,
    RollbackPlan,
    RollbackStep,
    build_rollback_plan,
    find_destructive_violations,
    identify_affected_artifacts,
    validate_non_destructive_plan,
)


def test_ratchet_pass_and_regression_rejection(tmp_path: Path) -> None:
    passed = run_monotonic_ratchet_gate(
        tmp_path,
        crucible_receipt={"ok": True, "passed": True, "status": "passed"},
        organ_activation_current={"active_live": 12},
        organ_activation_baseline={"active_live": 10},
    )
    assert passed.ok is True
    assert passed.passed is True
    assert passed.failures == []

    regressed = run_monotonic_ratchet_gate(
        tmp_path,
        crucible_receipt={"ok": True, "passed": True, "status": "passed"},
        organ_activation_current={"active_live": 9},
        organ_activation_baseline={"active_live": 10},
    )
    assert regressed.ok is False
    assert "organ_activation_active_live_drop" in regressed.failures


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, False, -1, "10"])
def test_ratchet_rejects_invalid_active_live_metrics(tmp_path: Path, bad_value: object) -> None:
    res = run_monotonic_ratchet_gate(
        tmp_path,
        organ_activation_current={"active_live": bad_value},
        organ_activation_baseline={"active_live": 5},
    )
    assert res.ok is False
    assert "organ_activation_current_invalid" in res.failures


@pytest.mark.parametrize("bad_ts", [math.nan, math.inf, -math.inf, True, False, ""])
def test_parse_entry_timestamp_rejects_non_finite_and_bool(bad_ts: object) -> None:
    assert _parse_entry_timestamp(bad_ts) is None


@pytest.mark.parametrize("bad_threshold", [0, -2, True, False, 1.5])
def test_ratchet_rejects_invalid_degraded_threshold(tmp_path: Path, bad_threshold: object) -> None:
    res = run_monotonic_ratchet_gate(
        tmp_path,
        degraded_threshold=bad_threshold,  # type: ignore[arg-type]
    )
    assert res.ok is False
    assert "invalid_degraded_threshold" in res.failures


@pytest.mark.parametrize("bad_window", [math.nan, math.inf, -math.inf, -1, True, False])
def test_ratchet_rejects_invalid_degraded_window(tmp_path: Path, bad_window: object) -> None:
    res = run_monotonic_ratchet_gate(
        tmp_path,
        degraded_window_seconds=bad_window,  # type: ignore[arg-type]
    )
    assert res.ok is False
    assert "invalid_degraded_window_seconds" in res.failures


def test_ratchet_fails_closed_on_missing_explicit_receipt(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    res = run_monotonic_ratchet_gate(tmp_path, crucible_receipt=missing)
    assert res.ok is False
    assert "crucible_receipt_invalid" in res.failures


def test_ratchet_deterministic_ordering_for_violations(tmp_path: Path) -> None:
    res_a = run_monotonic_ratchet_gate(
        tmp_path,
        unwired_modules=["z_mod.py", "a_mod.py", "a_mod.py"],
        ghost_hands_bypass_violations=["b_viol", "a_viol", "b_viol"],
    )
    res_b = run_monotonic_ratchet_gate(
        tmp_path,
        unwired_modules=["a_mod.py", "z_mod.py"],
        ghost_hands_bypass_violations=["a_viol", "b_viol"],
    )
    assert res_a.checks["unwired_modules"]["items"] == ["a_mod.py", "z_mod.py"]
    assert res_a.checks["unwired_modules"]["items"] == res_b.checks["unwired_modules"]["items"]
    assert res_a.checks["ghost_hands_bypass"]["items"] == ["a_viol", "b_viol"]
    assert res_a.checks["ghost_hands_bypass"]["items"] == res_b.checks["ghost_hands_bypass"]["items"]


def test_rollback_planner_determinism_independent_of_input_order() -> None:
    a1 = identify_affected_artifacts(
        changed_files=["scripts/z.py", "fractalpus/a.py", "scripts/z.py"],
        downstream_workspaces=["ws-b", "ws-a", "ws-b"],
    )
    a2 = identify_affected_artifacts(
        changed_files=["fractalpus/a.py", "scripts/z.py"],
        downstream_workspaces=["ws-a", "ws-b"],
    )
    assert a1 == a2
    assert a1.changed_files == ("fractalpus/a.py", "scripts/z.py")
    assert a1.downstream_workspaces == ("ws-a", "ws-b")


def test_rollback_planner_rejects_bad_shas_and_duplicate_steps() -> None:
    with pytest.raises((ValueError, TypeError), match="bad_shas"):
        build_rollback_plan(True)  # type: ignore[arg-type]
    with pytest.raises((ValueError, TypeError), match="expected string"):
        build_rollback_plan(["deadbeef", 1234567])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="At least one"):
        build_rollback_plan([])

    bad_plan = RollbackPlan(
        bad_shas=("deadbeef",),
        release_tag="v1.0.0",
        next_release_tag="v1.0.1",
        hotfix_branch="hotfix/revert-deadbeef",
        affected=AffectedArtifacts(
            python_wheel=True,
            native_blood_binary=False,
            downstream_workspaces=(),
            changed_files=("fractalpus/cli.py",),
        ),
        steps=(
            RollbackStep(index=1, phase="prepare", title="s1", command="git status", rationale="r"),
            RollbackStep(index=1, phase="prepare", title="s2", command="git log -1", rationale="r"),
        ),
    )
    violations = find_destructive_violations(bad_plan)
    assert any("duplicate step index" in v for v in violations)
    with pytest.raises(DestructivePlanError):
        validate_non_destructive_plan(bad_plan)

    empty_steps_plan = RollbackPlan(
        bad_shas=(),
        release_tag="v1.0.0",
        next_release_tag="v1.0.1",
        hotfix_branch="",
        affected=AffectedArtifacts(
            python_wheel=False,
            native_blood_binary=False,
            downstream_workspaces=(),
            changed_files=(),
        ),
        steps=(),
    )
    empty_violations = find_destructive_violations(empty_steps_plan)
    assert any("bad_shas" in v for v in empty_violations)
    assert any("hotfix_branch" in v for v in empty_violations)
    assert any("at least one step" in v for v in empty_violations)
