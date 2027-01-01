"""Behavioral tests for YO-3 (#7638): studio_e2e_orchestrator."""

from __future__ import annotations

from fractalpus.crucibles.rsi_60m_compounding_proof import (
    _build_live_activation_evidence,
)
from fractalpus.crucibles.studio_e2e_orchestrator import (
    STAGE_B_PAUSED,
    GearStep,
    StudioSeatSpec,
    build_studio_e2e_summary_hook,
    detect_seat_collisions,
    orchestrate_studio_e2e,
    validate_gear_step,
)


def _sample_seats() -> list[StudioSeatSpec]:
    return [
        StudioSeatSpec(
            seat_id="seat-creative",
            role="creative",
            app_name="blender",
            desktop_id="vd-1",
            isolated=True,
        ),
        StudioSeatSpec(
            seat_id="seat-dev",
            role="dev",
            app_name="vscode",
            desktop_id="vd-2",
            isolated=True,
        ),
    ]


def _sample_steps() -> list[GearStep]:
    return [
        GearStep(step_id="s0", gear="S0", seat_id="seat-creative", action="launch"),
        GearStep(step_id="s1", gear="S1", seat_id="seat-creative", action="inspect"),
        GearStep(step_id="s2", gear="S2", seat_id="seat-dev", action="edit"),
        GearStep(step_id="s3", gear="S3", seat_id="seat-dev", action="verify"),
    ]


def test_multi_seat_dry_run_is_unit_verified_and_stage_b_paused() -> None:
    result = orchestrate_studio_e2e(_sample_seats(), _sample_steps())
    assert result.ok is True
    assert result.evidence_kind == "unit_verified"
    assert result.seat_count == 2
    assert result.step_count == 4
    assert result.stage_b_paused is True
    assert STAGE_B_PAUSED is True
    assert len(result.receipts) == 4


def test_live_runner_yields_live_verified_when_hardware_input_used() -> None:
    def _runner(seat: StudioSeatSpec, step: GearStep) -> dict[str, object]:
        return {
            "ok": True,
            "evidence_kind": "live_verified",
            "used_hardware_input": True,
            "detail": f"{seat.app_name}:{step.action}",
        }

    result = orchestrate_studio_e2e(
        _sample_seats(),
        _sample_steps(),
        runner=_runner,
        require_live=True,
    )
    assert result.ok is True
    assert result.evidence_kind == "live_verified"


def test_require_live_fails_closed_on_unit_verified() -> None:
    result = orchestrate_studio_e2e(
        _sample_seats(),
        _sample_steps(),
        require_live=True,
    )
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"
    assert "require_live=True" in result.detail


def test_rejects_canon_law_1_banned_shortcut_fail_closed() -> None:
    bad_step = GearStep(
        step_id="bad",
        gear="S2",
        seat_id="seat-creative",
        action="render",
        shortcut_tag="blender_background_python",
    )
    assert validate_gear_step(bad_step)
    result = orchestrate_studio_e2e(_sample_seats(), [bad_step])
    assert result.ok is False
    assert "blender_background_python" in result.rejected_shortcuts


def test_rejects_desktop_collision_fail_closed() -> None:
    seats = [
        StudioSeatSpec("a", "creative", "blender", "vd-shared", True),
        StudioSeatSpec("b", "dev", "vscode", "vd-shared", True),
    ]
    assert detect_seat_collisions(seats)
    result = orchestrate_studio_e2e(seats, _sample_steps())
    assert result.ok is False
    assert "collision" in result.detail


def test_rsi_60m_compounding_proof_hook_wired() -> None:
    result = orchestrate_studio_e2e(_sample_seats(), _sample_steps())
    summary = build_studio_e2e_summary_hook(result)
    assert summary["enabled"] is True
    assert summary["stage_b_paused"] is True
    assert summary["step_count"] == 4

    activation = _build_live_activation_evidence(
        mcp_live={},
        upgrade_epoch={},
        studio_e2e_result=summary,
    )
    assert activation["studio_e2e_orchestrator"]["step_count"] == 4
