"""Tests for ZA-2 (#7717): REAPER orchestral score & WASAPI telemetry workflow."""

from __future__ import annotations

import json

import pytest

from fractalpus.desktop_pool.native_wasapi_meter_bridge import (
    evaluate_score_playback_telemetry,
)
from fractalpus.ghost_hands.reaper_orchestral_score_workflow import (
    ALLOWED_HARDWARE_ACTION_KINDS,
    BypassViolationError,
    HardwareActionStep,
    build_orchestral_score_plan,
    default_orchestral_score_tracks,
    run_reaper_orchestral_score_workflow,
    validate_hardware_action,
)


def _healthy_samples(now_ms: int = 2000) -> list[dict[str, object]]:
    return [
        {
            "pid": 501,
            "session_id": "reaper-master",
            "peak": 0.48,
            "muted": False,
            "channel": "master",
            "timestamp_ms": now_ms - 40,
            "state": "active",
        },
        {
            "pid": 501,
            "session_id": "reaper-strings",
            "peak": 0.32,
            "muted": False,
            "channel": "strings",
            "timestamp_ms": now_ms - 25,
            "state": "active",
        },
    ]


def test_build_plan_uses_only_hardware_actions_and_read_perception() -> None:
    tracks = default_orchestral_score_tracks()
    plan = build_orchestral_score_plan(score_title="Dawn Over Citadel", tracks=tracks)
    assert len(plan) > len(tracks)
    for step in plan:
        assert step.action_kind in ALLOWED_HARDWARE_ACTION_KINDS
    phases = {step.phase for step in plan}
    assert {"setup", "arrangement", "routing", "playback", "verification"} == phases


@pytest.mark.parametrize(
    "bad_command",
    [
        "reaper -renderproject cue.rpp",
        "fluidsynth -ni soundfont.sf2 cue.mid",
        "reascript --headless build.lua",
        "use osc_bypass channel 9",
        "invoke rpc_bypass render",
    ],
)
def test_fail_closed_rejects_banned_bypasses(bad_command: str) -> None:
    with pytest.raises(BypassViolationError):
        build_orchestral_score_plan(command_overrides=[bad_command])


def test_validate_hardware_action_rejects_disallowed_kind() -> None:
    bad_step = HardwareActionStep(
        step_id="bad_kind",
        phase="arrangement",
        action_kind="subprocess_exec",
        description="Run CLI shortcut",
    )
    with pytest.raises(BypassViolationError):
        validate_hardware_action(bad_step)


def test_evaluate_score_playback_telemetry_clean_and_clipping() -> None:
    clean = evaluate_score_playback_telemetry(
        now_ms=2000,
        target_pids=[501],
        samples=_healthy_samples(2000),
        force_python=True,
    )
    assert clean["ok"] is True
    assert clean["telemetry_ok"] is True
    assert clean["signal_present"] is True
    assert clean["clip_count"] == 0
    assert clean["leak_count"] == 0
    assert clean["stale_count"] == 0
    assert clean["max_peak"] == pytest.approx(0.48)
    assert clean["rms_peak"] > 0.0
    assert clean["meter_result"]["engine"] == "wasapi_meter_s0"

    clipped_samples = _healthy_samples(2000) + [
        {
            "pid": 501,
            "session_id": "reaper-brass",
            "peak": 0.995,
            "muted": False,
            "channel": "brass",
            "timestamp_ms": 1990,
            "state": "active",
        }
    ]
    clipped = evaluate_score_playback_telemetry(
        now_ms=2000,
        target_pids=[501],
        samples=clipped_samples,
        force_python=True,
    )
    assert clipped["telemetry_ok"] is False
    assert clipped["clip_ok"] is False
    assert clipped["clip_count"] == 1


def test_workflow_receipt_distinguishes_unit_vs_live_verified() -> None:
    unit_receipt = run_reaper_orchestral_score_workflow(
        score_title="Horizon Theme",
        now_ms=2000,
        target_pids=[501],
        meter_samples=_healthy_samples(2000),
        live_hardware_executed=False,
        force_python=True,
    )
    assert unit_receipt["ok"] is True
    assert unit_receipt["verification_level"] == "unit_verified"
    assert unit_receipt["canon_law_1_mode"] == "hardware_input_only"
    assert unit_receipt["banned_bypass_detected"] is False
    # Must be JSON-serializable.
    json.dumps(unit_receipt)

    live_receipt = run_reaper_orchestral_score_workflow(
        score_title="Horizon Theme",
        now_ms=2000,
        target_pids=[501],
        meter_samples=_healthy_samples(2000),
        live_hardware_executed=True,
        force_python=True,
    )
    assert live_receipt["ok"] is True
    assert live_receipt["verification_level"] == "live_verified"
