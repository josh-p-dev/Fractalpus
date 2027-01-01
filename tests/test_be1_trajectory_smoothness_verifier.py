"""Stdlib-only unit tests for trajectory_smoothness_verifier (BE-1, Issue #8157)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.ghost_hands.hardware_choreographer import (
    ChoreographyStatus,
    ChoreographyStep,
    HardwareChoreographer,
    HardwareInputKind,
    PerceptualFrame,
)
from fractalpus.ghost_hands.trajectory_smoothness_verifier import (
    TrajectorySample,
    verify_trajectory_smoothness,
)


def _smooth_pointer_trace() -> tuple[TrajectorySample, ...]:
    return (
        TrajectorySample(t_s=0.000, kind="mouse_move", x=10.0, y=10.0, provenance="sendinput"),
        TrajectorySample(t_s=0.016, kind="mouse_move", x=18.0, y=16.0, provenance="sendinput"),
        TrajectorySample(t_s=0.032, kind="mouse_move", x=26.0, y=22.0, provenance="sendinput"),
        TrajectorySample(t_s=0.048, kind="mouse_move", x=34.0, y=28.0, provenance="sendinput"),
    )


def test_smooth_pointer_and_keystroke_traces_pass() -> None:
    samples = (
        *_smooth_pointer_trace(),
        TrajectorySample(t_s=0.100, kind="key_down", key="a", provenance="hid"),
        TrajectorySample(t_s=0.150, kind="key_up", key="a", provenance="hid"),
    )
    receipt = verify_trajectory_smoothness(samples)
    assert receipt.ok is True
    assert receipt.honesty_level == "unit_verified"
    assert receipt.pointer_sample_count == 4
    assert receipt.keystroke_sample_count == 2
    assert receipt.violations == ()
    assert receipt.min_keystroke_interval_s is not None
    assert receipt.min_keystroke_interval_s >= 0.049


def test_instantaneous_teleportation_rejected() -> None:
    samples = (
        TrajectorySample(t_s=0.000, kind="mouse_move", x=0.0, y=0.0, provenance="sendinput"),
        TrajectorySample(t_s=0.000, kind="mouse_move", x=800.0, y=600.0, provenance="sendinput"),
    )
    receipt = verify_trajectory_smoothness(samples)
    assert receipt.ok is False
    codes = {v.code for v in receipt.violations}
    assert "instantaneous_teleport" in codes


def test_hollowing_provenance_rejected() -> None:
    samples = (
        TrajectorySample(t_s=0.000, kind="mouse_move", x=0.0, y=0.0, provenance="runtime.evaluate"),
        TrajectorySample(t_s=0.020, kind="mouse_move", x=5.0, y=5.0, provenance="wm_settext"),
    )
    receipt = verify_trajectory_smoothness(samples)
    assert receipt.ok is False
    codes = {v.code for v in receipt.violations}
    assert "banned_provenance:runtime_evaluate" in codes
    assert "banned_provenance:wm_settext" in codes


def test_empty_and_malformed_traces_fail_closed() -> None:
    empty_receipt = verify_trajectory_smoothness([])
    assert empty_receipt.ok is False
    assert empty_receipt.violations[0].code == "empty_or_insufficient_trace"

    bad_receipt = verify_trajectory_smoothness(
        [
            {"t_s": "not-a-number", "kind": "mouse_move"},
            {"t_s": 0.01, "kind": "mouse_move", "x": 1.0, "y": 1.0, "provenance": "sendinput"},
        ]
    )
    assert bad_receipt.ok is False
    assert any(v.code == "malformed_sample" for v in bad_receipt.violations)


def test_atomic_receipt_written(tmp_path: Path) -> None:
    out_file = tmp_path / "receipts" / "trajectory.json"
    receipt = verify_trajectory_smoothness(_smooth_pointer_trace(), receipt_path=out_file)
    assert receipt.ok is True
    assert out_file.is_file()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["ok"] is True
    assert loaded["honesty_level"] == "unit_verified"
    assert loaded["sample_count"] == 4


def test_hardware_choreographer_integration() -> None:
    frames = iter([PerceptualFrame(payload=b"aaa"), PerceptualFrame(payload=b"bbb")])
    dispatched: list[str] = []

    choreo = HardwareChoreographer(
        observe=lambda: next(frames),
        dispatch=lambda s: dispatched.append(s.step_id),
    )

    bad_step = ChoreographyStep(
        step_id="bad_teleport",
        kind=HardwareInputKind.MOUSE_MOVE,
        trajectory_samples=(
            TrajectorySample(t_s=0.0, kind="mouse_move", x=0.0, y=0.0, provenance="sendinput"),
            TrajectorySample(t_s=0.001, kind="mouse_move", x=900.0, y=900.0, provenance="sendinput"),
        ),
    )
    bad_receipt = choreo.execute_step(bad_step)
    assert bad_receipt.status is ChoreographyStatus.REJECTED_BYPASS
    assert bad_receipt.trajectory_receipt is not None
    assert bad_receipt.trajectory_receipt.ok is False
    assert dispatched == []

    good_step = ChoreographyStep(
        step_id="smooth_move",
        kind=HardwareInputKind.MOUSE_MOVE,
        trajectory_samples=_smooth_pointer_trace(),
    )
    good_receipt = choreo.execute_step(good_step)
    assert good_receipt.status is ChoreographyStatus.VERIFIED
    assert good_receipt.trajectory_receipt is not None
    assert good_receipt.trajectory_receipt.ok is True
    assert dispatched == ["smooth_move"]
