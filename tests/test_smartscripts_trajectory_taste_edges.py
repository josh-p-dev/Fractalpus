"""Behavioral edge tests for fail-closed hardening in trajectory_cerebellum and taste_sauce_compiler."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import taste_sauce_compiler as tsc
from fractalpus.smartscripts import trajectory_cerebellum as tc


def test_require_finite_number_rejects_bad_types_and_non_finite() -> None:
    assert tc.require_finite_number(3.5, "weight", minimum=0.0, maximum=10.0) == 3.5
    assert tc.require_finite_number(0, "weight", minimum=0.0) == 0.0

    for bad in (True, False, None, "1.0", math.nan, math.inf, -math.inf, 10**400):
        with pytest.raises(tc.CerebellumError):
            tc.require_finite_number(bad, "weight")

    with pytest.raises(tc.CerebellumError):
        tc.require_finite_number(-0.1, "weight", minimum=0.0)
    with pytest.raises(tc.CerebellumError):
        tc.require_finite_number(10.1, "weight", maximum=10.0)


def test_require_positive_int_rejects_bool_and_non_int() -> None:
    assert tc.require_positive_int(2, "min_steps", minimum=1) == 2
    for bad in (True, False, 1.0, "2", None, 0, -3):
        with pytest.raises(tc.CerebellumError):
            tc.require_positive_int(bad, "min_steps", minimum=1)


def test_validate_trajectory_metrics_rejects_non_finite_bool_and_negative() -> None:
    valid = tc.validate_trajectory_metrics(
        {"duration_ms": 12.5, "score": 0.9, "ok": True, "nested": {"count": 1}}
    )
    assert valid["duration_ms"] == 12.5
    assert valid["ok"] is True

    with pytest.raises(tc.CerebellumError):
        tc.validate_trajectory_metrics("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(tc.CerebellumError):
        tc.validate_trajectory_metrics({"  ": 1})
    with pytest.raises(tc.CerebellumError):
        tc.validate_trajectory_metrics({"duration_ms": True})
    with pytest.raises(tc.CerebellumError):
        tc.validate_trajectory_metrics({"duration_ms": -1})
    with pytest.raises(tc.CerebellumError):
        tc.validate_trajectory_metrics({"score": math.nan})
    with pytest.raises(tc.CerebellumError):
        tc.validate_trajectory_metrics({"score": 10**400})
    with pytest.raises(tc.CerebellumError):
        tc.validate_trajectory_metrics({"obj": object()})


def test_crystallize_cerebellum_workflows_rejects_invalid_args(tmp_path: Path) -> None:
    with pytest.raises(tc.CerebellumError):
        tc.crystallize_cerebellum_workflows(
            "not-a-sequence",  # type: ignore[arg-type]
            store_dir=tmp_path,
            repo_root=tmp_path,
        )
    with pytest.raises(tc.CerebellumError):
        tc.crystallize_cerebellum_workflows(
            [],
            store_dir="",
            repo_root=tmp_path,
        )
    with pytest.raises(tc.CerebellumError):
        tc.crystallize_cerebellum_workflows(
            [],
            store_dir=None,  # type: ignore[arg-type]
            repo_root=tmp_path,
        )
    with pytest.raises(tc.CerebellumError):
        tc.crystallize_cerebellum_workflows(
            [],
            store_dir=tmp_path,
            repo_root="",
        )
    with pytest.raises(tc.CerebellumError):
        tc.crystallize_cerebellum_workflows(
            [],
            store_dir=tmp_path,
            repo_root=tmp_path,
            timeout_sec=math.inf,
        )


def test_classify_step_via_jev_s1_fails_closed_on_malformed_step() -> None:
    for bad_step in (None, "git status", ["git status"], 42):
        res = tsc.classify_step_via_jev_s1(bad_step)  # type: ignore[arg-type]
        assert res.step_class == "taste_checkpoint"
        assert res.decision == "escalate"
        assert res.reason == "invalid_step_payload"


def test_classify_step_via_jev_s1_handles_non_sequence_rulings() -> None:
    res = tsc.classify_step_via_jev_s1(
        {"command": "git status"},
        rulings=123,  # type: ignore[arg-type]
    )
    assert res.step_class == "prep_s0"
    assert res.decision == "act"


def test_compile_taste_sauce_trajectory_fails_closed_on_bad_payload_and_empty_steps() -> None:
    for bad_traj in (None, "bad", [1, 2], 99):
        out = tsc.compile_taste_sauce_trajectory(bad_traj)  # type: ignore[arg-type]
        assert out["decision"] == "escalate"
        assert out["reason"] == "invalid_trajectory_payload"
        assert out["prep_steps"] == []
        assert out["taste_checkpoints"] == []

    def _approve(_payload: dict[str, Any]) -> dict[str, Any]:
        return {"verdict": "approve", "covers_goal": True}

    empty_out = tsc.compile_taste_sauce_trajectory(
        {"trajectory_id": "empty-1", "steps": []},
        judge_fn=_approve,
    )
    assert empty_out["decision"] == "escalate"
    assert empty_out["reason"] == "empty_trajectory_steps"

    malformed_rulings_out = tsc.compile_taste_sauce_trajectory(
        {
            "trajectory_id": "rulings-1",
            "rulings": {"unexpected": "dict"},
            "steps": [{"command": "git status"}],
        },
        judge_fn=_approve,
    )
    assert malformed_rulings_out["decision"] == "act"
    assert len(malformed_rulings_out["prep_steps"]) == 1


def test_scan_and_compile_taste_sauce_rejects_non_sequence_trajectories(
    tmp_path: Path,
) -> None:
    for bad_input in ("abc", b"abc", {"steps": []}, 123):
        out = tsc.scan_and_compile_taste_sauce(
            tmp_path,
            trajectories=bad_input,  # type: ignore[arg-type]
        )
        assert out["trajectories_scanned"] == 0
        assert out["compiled_count"] == 0
        assert any(
            err.startswith("invalid_trajectories_type:") for err in out["read_errors"]
        )
