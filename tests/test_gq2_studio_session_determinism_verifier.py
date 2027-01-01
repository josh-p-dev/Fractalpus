"""Tests for GQ-2 Live Hardware-Studio Session Determinism & Zero-Hollowing Verifier (#9163)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from fractalpus.ghost_hands.hardware_choreographer import (
    ChoreographyStep,
    HardwareInputKind,
    PerceptualFrame,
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
from fractalpus.ghost_hands.studio_session_determinism_verifier import (
    StudioDeterminismReceipt,
    StudioSessionEvent,
    compute_studio_replay_sha384,
    detect_hollowing_violations,
    verify_studio_session_determinism,
)


def _pure_events(*, base_ts: float = 1000.0) -> tuple[StudioSessionEvent, ...]:
    return (
        StudioSessionEvent(
            sequence_index=0,
            action_kind=HardwareInputKind.MOUSE_CLICK.value,
            target_surface="3D Scene Studio",
            input_channel="sendinput",
            payload={"x": 640, "y": 360, "button": "left"},
            hardware_verified=True,
            timestamp=base_ts,
            seat_id="scene-1",
            step_id="focus_viewport",
            metadata={"track": "scene_3d"},
        ),
        StudioSessionEvent(
            sequence_index=1,
            action_kind=HardwareInputKind.MOUSE_DRAG.value,
            target_surface="3D Scene Studio",
            input_channel="sendinput",
            payload={"x1": 640, "y1": 360, "x2": 760, "y2": 320, "button": "middle"},
            hardware_verified=True,
            timestamp=base_ts + 0.25,
            seat_id="scene-1",
            step_id="orbit_camera",
            metadata={"track": "scene_3d"},
        ),
        StudioSessionEvent(
            sequence_index=2,
            action_kind=HardwareInputKind.KEY_CHORD.value,
            target_surface="Audio Studio",
            input_channel="sendinput",
            payload={"keys": ["ctrl", "s"]},
            hardware_verified=True,
            timestamp=base_ts + 0.5,
            seat_id="daw-1",
            step_id="save_session",
            metadata={"track": "daw_audio"},
        ),
    )


def _make_changing_adapter(*, is_live_hardware: bool = False) -> StudioSeatAdapter:
    state = {"tick": 0}

    def observe() -> PerceptualFrame:
        payload = f"gq2-frame-{state['tick']:04d}-".encode() + (b"Z" * 48)
        return PerceptualFrame(payload=payload, label=f"t{state['tick']}", width=1280, height=720)

    def dispatch(_step: ChoreographyStep) -> None:
        state["tick"] += 1

    return StudioSeatAdapter(observe=observe, dispatch=dispatch, is_live_hardware=is_live_hardware)


def test_pure_hardware_transcript_produces_stable_sha384_receipt() -> None:
    first = _pure_events(base_ts=1000.0)
    replayed = _pure_events(base_ts=9999.5)

    receipt = verify_studio_session_determinism(first, replay_events=replayed)

    assert isinstance(receipt, StudioDeterminismReceipt)
    assert receipt.ok is True
    assert receipt.deterministic is True
    assert bytes.fromhex(receipt.replay_sha384)
    assert receipt.replay_sha384 == compute_studio_replay_sha384(replayed)
    assert receipt.hollowing_violations == ()
    assert receipt.non_determinism_reasons == ()
    assert receipt.event_count == 3

    parsed_ts = datetime.fromisoformat(receipt.verified_at)
    assert parsed_ts.tzinfo == timezone.utc

    as_dict = receipt.to_dict()
    assert as_dict["ok"] is True
    assert as_dict["deterministic"] is True
    assert as_dict["replay_sha384"] == receipt.replay_sha384
    assert as_dict["hollowing_violations"] == []
    assert as_dict["non_determinism_reasons"] == []
    assert as_dict["event_count"] == 3


def test_baseline_sha384_match_mismatch_and_malformed() -> None:
    events = _pure_events()
    expected = compute_studio_replay_sha384(events)

    ok_receipt = verify_studio_session_determinism(events, baseline_sha384=expected.upper())
    assert ok_receipt.ok is True
    assert ok_receipt.deterministic is True
    assert ok_receipt.baseline_sha384 == expected

    bad_digest = "0" * 96
    mismatch_receipt = verify_studio_session_determinism(events, baseline_sha384=bad_digest)
    assert mismatch_receipt.ok is False
    assert mismatch_receipt.deterministic is False
    assert any(r.startswith("baseline_digest_mismatch:") for r in mismatch_receipt.non_determinism_reasons)

    short_receipt = verify_studio_session_determinism(events, baseline_sha384="deadbeef")
    assert short_receipt.ok is False
    assert short_receipt.deterministic is False
    assert "invalid_baseline_sha384" in short_receipt.non_determinism_reasons


def test_tampered_replay_transcript_fails_closed() -> None:
    first = _pure_events()
    tampered = (
        first[0],
        StudioSessionEvent(
            sequence_index=1,
            action_kind=HardwareInputKind.MOUSE_DRAG.value,
            target_surface="3D Scene Studio",
            input_channel="sendinput",
            payload={"x1": 640, "y1": 360, "x2": 999, "y2": 320, "button": "middle"},
            hardware_verified=True,
            seat_id="scene-1",
            step_id="orbit_camera",
            metadata={"track": "scene_3d"},
        ),
        first[2],
    )

    receipt = verify_studio_session_determinism(first, replay_events=tampered)
    assert receipt.ok is False
    assert receipt.deterministic is False
    assert any(r.startswith("replay_digest_mismatch:") for r in receipt.non_determinism_reasons)


def test_empty_transcript_and_empty_replay_fail_closed() -> None:
    empty_receipt = verify_studio_session_determinism(())
    assert empty_receipt.ok is False
    assert empty_receipt.deterministic is False
    assert "empty_transcript" in empty_receipt.non_determinism_reasons
    assert bytes.fromhex(empty_receipt.replay_sha384)
    assert empty_receipt.event_count == 0

    empty_replay = verify_studio_session_determinism(_pure_events(), replay_events=())
    assert empty_replay.ok is False
    assert empty_replay.deterministic is False
    assert "empty_replay_transcript" in empty_replay.non_determinism_reasons


@pytest.mark.parametrize(
    ("indices", "expected_prefix"),
    [
        ((0, 0, 1), "non_monotonic_sequence:0->0"),
        ((0, 2, 1), "non_monotonic_sequence:2->1"),
        ((-1, 0, 1), "negative_sequence:-1"),
    ],
)
def test_non_monotonic_sequence_numbers_fail_closed(
    indices: tuple[int, int, int],
    expected_prefix: str,
) -> None:
    base = _pure_events()
    events = tuple(
        StudioSessionEvent(
            sequence_index=idx,
            action_kind=ev.action_kind,
            target_surface=ev.target_surface,
            input_channel=ev.input_channel,
            payload=ev.payload,
            hardware_verified=ev.hardware_verified,
            seat_id=ev.seat_id,
            step_id=ev.step_id,
        )
        for idx, ev in zip(indices, base, strict=True)
    )

    receipt = verify_studio_session_determinism(events)
    assert receipt.ok is False
    assert receipt.deterministic is False
    assert expected_prefix in receipt.non_determinism_reasons


def test_non_hardware_write_action_fails_closed() -> None:
    unverified_event = StudioSessionEvent(
        sequence_index=0,
        action_kind=HardwareInputKind.MOUSE_CLICK.value,
        target_surface="3D Scene Studio",
        input_channel="sendinput",
        hardware_verified=False,
    )
    receipt = verify_studio_session_determinism((unverified_event,))
    assert receipt.ok is False
    assert receipt.deterministic is False
    assert "unverified_non_hardware_write" in receipt.hollowing_violations

    bad_kind_event = StudioSessionEvent(
        sequence_index=0,
        action_kind="shell_exec",
        target_surface="3D Scene Studio",
        input_channel="sendinput",
        hardware_verified=True,
    )
    bad_kind_receipt = verify_studio_session_determinism((bad_kind_event,))
    assert bad_kind_receipt.ok is False
    assert "invalid_hardware_kind:shell_exec" in bad_kind_receipt.hollowing_violations


@pytest.mark.parametrize(
    ("command", "args", "expected_code"),
    [
        ("import bpy; bpy.ops.render.render()", (), "bpy"),
        ("blender --background --python script.py", (), "headless_background_python"),
        ("fluidsynth -ni font.sf2 song.mid", (), "fluidsynth"),
        ("reaper -renderproject session.rpp", (), "render_project_flag"),
        ("WM_SETTEXT hwnd value", (), "wm_settext"),
        ("Runtime.evaluate('document.click()')", (), "runtime_evaluate"),
        ("cdp_js_injection payload", (), "cdp_js_injection"),
        ("urllib.request.urlopen(url)", (), "urllib"),
        ("curl -sL https://example.com/asset.zip", (), "curl"),
        ("osc_bypass /transport/play", (), "private_osc_rpc_bypass"),
        ("private rpc inject", (), "private_osc_rpc_bypass"),
        ("runner", ("--background", "--python", "x.py"), "headless_background_python"),
    ],
)
def test_canon_law_1_hollowing_bypasses_blocked_with_exact_codes(
    command: str,
    args: tuple[str, ...],
    expected_code: str,
) -> None:
    event = StudioSessionEvent(
        sequence_index=0,
        action_kind=HardwareInputKind.MOUSE_CLICK.value,
        target_surface="Studio Surface",
        input_channel="sendinput",
        command=command,
        args=args,
        hardware_verified=True,
    )
    violations = detect_hollowing_violations(event)
    assert expected_code in violations

    receipt = verify_studio_session_determinism((event,))
    assert receipt.ok is False
    assert receipt.deterministic is False
    assert expected_code in receipt.hollowing_violations


def test_integration_with_hardware_studio_session_runner() -> None:
    seats = build_default_studio_session_specs(session_prefix="gq2")
    adapters_a = {seat.seat_id: _make_changing_adapter(is_live_hardware=False) for seat in seats}
    adapters_b = {seat.seat_id: _make_changing_adapter(is_live_hardware=False) for seat in seats}

    report_a = run_studio_session("sess-gq2-a", seats, adapters_a)
    report_b = run_studio_session("sess-gq2-b", seats, adapters_b)

    assert report_a.ok is True
    assert report_b.ok is True
    assert report_a.determinism_receipt is not None
    assert report_b.determinism_receipt is not None
    assert report_a.determinism_receipt.ok is True
    assert report_b.determinism_receipt.ok is True
    assert report_a.determinism_receipt.replay_sha384 == report_b.determinism_receipt.replay_sha384
    assert report_a.to_dict()["determinism_receipt"]["replay_sha384"] == (
        report_a.determinism_receipt.replay_sha384
    )

    runner = HardwareStudioSessionRunner(baseline_sha384=report_a.determinism_receipt.replay_sha384)
    adapters_c = {seat.seat_id: _make_changing_adapter(is_live_hardware=False) for seat in seats}
    report_c = runner.run("sess-gq2-c", seats, adapters_c)
    assert report_c.ok is True
    assert report_c.determinism_receipt is not None
    assert report_c.determinism_receipt.ok is True

    adapters_d = {seat.seat_id: _make_changing_adapter(is_live_hardware=False) for seat in seats}
    report_mismatch = run_studio_session("sess-gq2-d", seats, adapters_d, baseline_sha384="a" * 96)
    assert report_mismatch.ok is False
    assert report_mismatch.status is StudioSessionStatus.ERROR
    assert report_mismatch.determinism_receipt is not None
    assert report_mismatch.determinism_receipt.deterministic is False
    assert any(
        r.startswith("baseline_digest_mismatch:")
        for r in report_mismatch.determinism_receipt.non_determinism_reasons
    )


def test_integration_hollowing_bypass_and_empty_baseline() -> None:
    seat = StudioSeatSpec(
        seat_id="seat-gq2-bad",
        track=StudioTrackKind.SCENE_3D,
        desktop_lease_id="lease-gq2-bad",
        window_title="3D Scene Studio",
        steps=(
            ChoreographyStep(
                step_id="bad_step",
                kind=HardwareInputKind.MOUSE_CLICK,
                command="WM_SETTEXT hwnd value",
            ),
        ),
    )
    report = run_studio_session(
        "sess-gq2-bypass",
        (seat,),
        {seat.seat_id: _make_changing_adapter()},
    )
    assert report.ok is False
    assert report.status is StudioSessionStatus.REJECTED_BYPASS
    assert report.determinism_receipt is not None
    assert report.determinism_receipt.deterministic is False
    assert "wm_settext" in report.determinism_receipt.hollowing_violations
    assert "unverified_non_hardware_write" in report.determinism_receipt.hollowing_violations

    empty_with_baseline = run_studio_session(
        "sess-gq2-empty",
        (),
        {},
        baseline_sha384="b" * 96,
    )
    assert empty_with_baseline.ok is False
    assert empty_with_baseline.status is StudioSessionStatus.ERROR
    assert empty_with_baseline.determinism_receipt is not None
    assert "empty_transcript" in empty_with_baseline.determinism_receipt.non_determinism_reasons
