"""Tests for YQ-1 Hardware Studio Session Runner (Issue #7646)."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.hardware_choreographer import (
    ChoreographyStatus,
    ChoreographyStep,
    HardwareInputKind,
    PerceptualFrame,
    StageBPausedError,
    run_hardware_studio_session,
)
from fractalpus.ghost_hands.hardware_studio_session import (
    HardwareStudioSessionRunner,
    StudioSeatAdapter,
    StudioSeatSpec,
    StudioSessionStatus,
    StudioTrackKind,
    build_default_studio_session_specs,
    run_studio_session,
)


def _make_changing_adapter(*, is_live_hardware: bool = False) -> StudioSeatAdapter:
    """Create a deterministic fake adapter whose frame changes on each dispatch."""
    state = {"tick": 0}

    def observe() -> PerceptualFrame:
        payload = f"frame-{state['tick']:04d}-".encode() + (b"X" * 64)
        return PerceptualFrame(payload=payload, label=f"t{state['tick']}", width=1280, height=720)

    def dispatch(_step: ChoreographyStep) -> None:
        state["tick"] += 1

    return StudioSeatAdapter(observe=observe, dispatch=dispatch, is_live_hardware=is_live_hardware)


def _make_static_adapter() -> StudioSeatAdapter:
    """Create a fake adapter whose frame never changes (simulates no-delta failure)."""
    fixed = PerceptualFrame(payload=b"static-frame" * 8, label="static", width=1280, height=720)

    def observe() -> PerceptualFrame:
        return fixed

    def dispatch(_step: ChoreographyStep) -> None:
        return None

    return StudioSeatAdapter(observe=observe, dispatch=dispatch, is_live_hardware=False)


def test_default_three_track_studio_session_unit_verified() -> None:
    seats = build_default_studio_session_specs(session_prefix="yq1")
    assert {seat.track for seat in seats} == {
        StudioTrackKind.SCENE_3D,
        StudioTrackKind.DAW_AUDIO,
        StudioTrackKind.ASSET_BROWSER,
    }
    adapters = {seat.seat_id: _make_changing_adapter(is_live_hardware=False) for seat in seats}

    report = run_studio_session("sess-yq1-unit", seats, adapters)

    assert report.ok is True
    assert report.status is StudioSessionStatus.VERIFIED
    assert report.verification_mode == "unit_verified"
    assert report.stage_b_paused is True
    assert report.total_steps == sum(len(seat.steps) for seat in seats)
    assert report.verified_steps == report.total_steps
    assert len(report.seat_receipts) == 3

    for receipt, seat in zip(report.seat_receipts, seats, strict=True):
        assert receipt.status is StudioSessionStatus.VERIFIED
        assert receipt.verification_mode == "unit_verified"
        assert receipt.desktop_lease_id == seat.desktop_lease_id
        assert receipt.isolated_desktop is True
        assert receipt.focus_steal_allowed is False
        assert receipt.report is not None
        assert receipt.report.ok is True

    as_dict = report.to_dict()
    assert as_dict["ok"] is True
    assert as_dict["verification_mode"] == "unit_verified"


@pytest.mark.parametrize(
    ("track", "command", "expected_rule"),
    [
        (StudioTrackKind.SCENE_3D, "import bpy; bpy.ops.render.render()", "bpy"),
        (StudioTrackKind.SCENE_3D, "studio3d --background scene.proj", "headless_background"),
        (StudioTrackKind.DAW_AUDIO, "fluidsynth -ni font.sf2 song.mid", "fluidsynth"),
        (StudioTrackKind.DAW_AUDIO, "audiodaw -renderproject track.proj", "render_project_flag"),
        (StudioTrackKind.ASSET_BROWSER, "curl -sL https://example.com/asset.zip", "curl"),
        (StudioTrackKind.ASSET_BROWSER, "urllib.request.urlopen(url)", "urllib"),
        (StudioTrackKind.ASSET_BROWSER, "Runtime.evaluate('document.click()')", "runtime_evaluate"),
        (StudioTrackKind.SCENE_3D, "WM_SETTEXT hwnd title", "wm_settext"),
        (StudioTrackKind.DAW_AUDIO, "osc_bypass send /play", "private_osc_rpc_bypass"),
    ],
)
def test_banned_hollowing_shortcuts_rejected(
    track: StudioTrackKind,
    command: str,
    expected_rule: str,
) -> None:
    seat = StudioSeatSpec(
        seat_id=f"seat-{track.value}",
        track=track,
        desktop_lease_id=f"lease-{track.value}",
        window_title=track.value,
        steps=(
            ChoreographyStep(
                step_id="banned_step",
                kind=HardwareInputKind.MOUSE_CLICK,
                command=command,
            ),
        ),
    )
    adapter = _make_changing_adapter()
    report = run_studio_session("sess-bypass", (seat,), {seat.seat_id: adapter})

    assert report.ok is False
    assert report.status is StudioSessionStatus.REJECTED_BYPASS
    assert expected_rule in report.seat_receipts[0].matched_rules
    assert report.seat_receipts[0].report is not None
    assert report.seat_receipts[0].report.status is ChoreographyStatus.REJECTED_BYPASS


def test_stage_b_activation_blocked() -> None:
    seats = build_default_studio_session_specs(session_prefix="sb")
    adapters = {seat.seat_id: _make_changing_adapter() for seat in seats}

    with pytest.raises(StageBPausedError):
        run_studio_session("sess-sb-1", seats, adapters, stage="stage_b")

    with pytest.raises(StageBPausedError):
        run_studio_session("sess-sb-2", seats, adapters, auto_launch_stage_b=True)

    with pytest.raises(StageBPausedError):
        HardwareStudioSessionRunner(stage="stage_b")


def test_no_delta_abort_and_retry() -> None:
    seat = StudioSeatSpec(
        seat_id="scene-nodelta",
        track=StudioTrackKind.SCENE_3D,
        desktop_lease_id="lease-nodelta",
        window_title="3D Scene Studio",
        steps=(
            ChoreographyStep(
                step_id="click_no_effect",
                kind=HardwareInputKind.MOUSE_CLICK,
                max_attempts=3,
            ),
        ),
    )
    report = run_studio_session("sess-nodelta", (seat,), {seat.seat_id: _make_static_adapter()})

    assert report.ok is False
    assert report.status is StudioSessionStatus.NO_DELTA_ABORTED
    receipt = report.seat_receipts[0]
    assert receipt.status is StudioSessionStatus.NO_DELTA_ABORTED
    assert receipt.report is not None
    assert receipt.report.receipts[0].attempts == 3


def test_runner_and_choreographer_wiring_helper() -> None:
    seats = build_default_studio_session_specs(session_prefix="wire")
    adapters = {seat.seat_id: _make_changing_adapter(is_live_hardware=False) for seat in seats}

    via_helper = run_hardware_studio_session("sess-wire-helper", seats, adapters)
    assert via_helper.ok is True
    assert via_helper.verification_mode == "unit_verified"

    runner = HardwareStudioSessionRunner()
    via_runner = runner.run("sess-wire-runner", seats, adapters)
    assert via_runner.ok is True
    assert via_runner.verification_mode == "unit_verified"
