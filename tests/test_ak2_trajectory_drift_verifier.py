"""Behavioral tests for Canon Law 1 trajectory drift verifier & smoke P0 fixes."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fractalpus.crucibles.live_desktop_fabric_smoke import (
    capture_live_desktop_frame,
    run_desktop_fabric_smoke,
)
from fractalpus.crucibles.trajectory_drift_verifier import (
    DriftTolerance,
    TrajectoryEvent,
    build_reference_hardware_trajectory,
    detect_hollowed_actions,
    verify_trajectory_drift,
    write_trajectory_drift_receipt,
)

EXPECTED_STAGES = [
    "surface_identity",
    "viewport_bounds_normalizer",
    "dirty_region_hash_cache",
    "tile_coherence",
    "cross_seat_routing",
    "world_state_replay",
    "uia_pixel_fusion",
]


def _fake_live_frame() -> dict[str, Any]:
    digest = hashlib.sha256(b"ak2-live-frame").hexdigest()
    return {
        "width": 1280,
        "height": 720,
        "dpi": 96,
        "window_title": "Test Viewport",
        "surface_id": "desktop:ak2-0",
        "frame_digest": digest,
        "captured_at_utc": "2026-06-01T12:00:00+00:00",
        "backend": "test_live_hook",
    }


def _fake_metrics_fallback_frame() -> dict[str, Any]:
    digest = hashlib.sha256(b"ak2-metrics-only").hexdigest()
    return {
        "width": 1920,
        "height": 1080,
        "dpi": 96,
        "window_title": "desktop",
        "surface_id": "desktop:live-0",
        "frame_digest": digest,
        "captured_at_utc": "2026-06-01T12:00:00+00:00",
        "backend": "win32_system_metrics",
        "is_pixel_capture": False,
    }


def test_aligned_hardware_trajectory_passes_deterministically() -> None:
    expected = build_reference_hardware_trajectory(1280, 720, provenance="hardware_os")
    observed = build_reference_hardware_trajectory(1280, 720, provenance="hardware_os")

    r1 = verify_trajectory_drift(expected, observed, source_provenance="hardware_os")
    r2 = verify_trajectory_drift(expected, observed, source_provenance="hardware_os")

    assert r1.ok is True
    assert r1.verdict == "pass"
    assert r1.verification_tier == "live_verified"
    assert r1.expected_count == len(expected)
    assert r1.observed_count == len(observed)
    assert r1.max_coord_drift_px == 0.0
    assert r1.max_timing_drift_ms == 0.0
    assert r1.hollowing_violations == []
    assert r1.drift_violations == []
    assert r1.trajectory_digest == r2.trajectory_digest
    assert r1.trajectory_digest
    assert all(ch in "0123456789abcdef" for ch in r1.trajectory_digest)
    assert len(r1.trajectory_digest) == len(hashlib.sha256(b"").hexdigest())

    payload = r1.to_dict()
    assert json.loads(json.dumps(payload)) == payload


def test_coordinate_drift_exceeding_tolerance_fails_closed() -> None:
    expected = build_reference_hardware_trajectory(1280, 720, provenance="hardware_os")
    observed = list(expected)
    first = observed[0]
    observed[0] = TrajectoryEvent(
        event_type=first.event_type,
        timestamp_ms=first.timestamp_ms,
        input_channel=first.input_channel,
        provenance=first.provenance,
        x=(first.x or 0.0) + 12.0,
        y=first.y,
    )

    receipt = verify_trajectory_drift(
        expected,
        observed,
        tolerance=DriftTolerance(max_coord_drift_px=2.0),
        source_provenance="hardware_os",
    )

    assert receipt.ok is False
    assert receipt.verdict == "fail_drift"
    assert receipt.verification_tier != "live_verified"
    assert receipt.max_coord_drift_px == 12.0
    assert any(v["reason"] == "coord_drift_exceeded" for v in receipt.drift_violations)


def test_timing_drift_exceeding_tolerance_fails_closed() -> None:
    expected = build_reference_hardware_trajectory(1280, 720, provenance="hardware_os")
    observed = list(expected)
    last = observed[-1]
    observed[-1] = TrajectoryEvent(
        event_type=last.event_type,
        timestamp_ms=last.timestamp_ms + 180.0,
        input_channel=last.input_channel,
        provenance=last.provenance,
        key=last.key,
    )

    receipt = verify_trajectory_drift(
        expected,
        observed,
        tolerance=DriftTolerance(max_timing_drift_ms=50.0, max_duration_ratio_drift=0.25),
        source_provenance="hardware_os",
    )

    assert receipt.ok is False
    assert receipt.verdict == "fail_drift"
    assert receipt.verification_tier != "live_verified"
    assert receipt.max_timing_drift_ms == 180.0
    reasons = {v["reason"] for v in receipt.drift_violations}
    assert "timing_drift_exceeded" in reasons
    assert "duration_ratio_drift_exceeded" in reasons


def test_length_and_event_type_mismatch_fail_closed() -> None:
    expected = build_reference_hardware_trajectory(1280, 720, provenance="hardware_os")

    short_receipt = verify_trajectory_drift(
        expected,
        expected[:-1],
        source_provenance="hardware_os",
    )
    assert short_receipt.ok is False
    assert short_receipt.verdict == "fail_mismatch"
    assert short_receipt.verification_tier != "live_verified"

    swapped = list(expected)
    swapped[1] = TrajectoryEvent(
        event_type="key_press",
        timestamp_ms=swapped[1].timestamp_ms,
        input_channel="hardware_os",
        provenance="hardware_os",
        key="space",
    )
    type_receipt = verify_trajectory_drift(
        expected,
        swapped,
        source_provenance="hardware_os",
    )
    assert type_receipt.ok is False
    assert type_receipt.verdict == "fail_mismatch"
    assert type_receipt.verification_tier != "live_verified"
    assert any(v["reason"] == "event_type_mismatch" for v in type_receipt.drift_violations)


def test_hollowed_and_bypass_actions_fail_closed() -> None:
    bypass_events = [
        TrajectoryEvent(
            event_type="mouse_click",
            timestamp_ms=0.0,
            input_channel="cli_bypass",
            provenance="live_desktop",
            x=10.0,
            y=20.0,
        ),
        TrajectoryEvent(
            event_type="key_press",
            timestamp_ms=10.0,
            input_channel="hardware_os",
            provenance="metrics_fallback",
            key="a",
        ),
        TrajectoryEvent(
            event_type="mouse_move",
            timestamp_ms=20.0,
            input_channel="hardware_os",
            provenance="live_desktop",
            x=30.0,
            y=40.0,
            metadata={"mode": "wm_settext"},
        ),
    ]

    violations = detect_hollowed_actions(bypass_events)
    assert len(violations) >= 3

    receipt = verify_trajectory_drift(
        bypass_events,
        bypass_events,
        source_provenance="hardware_os",
    )
    assert receipt.ok is False
    assert receipt.verdict == "fail_hollowed"
    assert receipt.verification_tier != "live_verified"
    assert len(receipt.hollowing_violations) >= 3


def test_win32_metrics_fallback_downgrades_honestly() -> None:
    result = run_desktop_fabric_smoke(
        prefer_live=True,
        synthetic=False,
        capture_fn=_fake_metrics_fallback_frame,
    )

    assert result["provenance"] == "metrics_fallback"
    assert result["verification_tier"] == "degraded_metrics_only"
    assert result["verification_tier"] != "live_verified"
    assert result.get("fallback_reason") == "win32_system_metrics_no_pixels_captured"
    assert [s["name"] for s in result["stages"]] == EXPECTED_STAGES

    if sys.platform == "win32":
        with patch.dict(sys.modules, {"PIL": None}):
            frame = capture_live_desktop_frame()
            if frame is not None and frame.get("backend") == "win32_system_metrics":
                assert frame.get("is_pixel_capture") is False


def test_output_path_and_receipt_writer_are_atomic(tmp_path: Path) -> None:
    smoke_out = tmp_path / "smoke_atomic.json"
    result = run_desktop_fabric_smoke(synthetic=True, output_path=smoke_out)
    assert smoke_out.is_file()
    loaded = json.loads(smoke_out.read_text(encoding="utf-8"))
    assert loaded["provenance"] == result["provenance"]
    assert "trajectory_drift" in loaded

    receipt_out = tmp_path / "drift_receipt.json"
    expected = build_reference_hardware_trajectory(800, 600, provenance="hardware_os")
    receipt = verify_trajectory_drift(expected, expected, source_provenance="hardware_os")
    write_trajectory_drift_receipt(receipt, receipt_out)
    assert receipt_out.is_file()
    assert json.loads(receipt_out.read_text(encoding="utf-8"))["verdict"] == "pass"

    leftover_tmp = [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert leftover_tmp == []


def test_smoke_integration_passes_aligned_and_fails_drifted_trajectory() -> None:
    aligned = build_reference_hardware_trajectory(1280, 720, provenance="hardware_os")
    pass_result = run_desktop_fabric_smoke(
        prefer_live=True,
        synthetic=False,
        capture_fn=_fake_live_frame,
        trajectory_expected=aligned,
        trajectory_observed=aligned,
    )
    assert pass_result["ok"] is True
    assert pass_result["verification_tier"] == "live_verified"
    assert [s["name"] for s in pass_result["stages"]] == EXPECTED_STAGES
    assert pass_result["trajectory_drift"]["ok"] is True
    assert pass_result["trajectory_drift"]["verdict"] == "pass"

    drifted = list(aligned)
    drifted[0] = TrajectoryEvent(
        event_type=drifted[0].event_type,
        timestamp_ms=drifted[0].timestamp_ms,
        input_channel="hardware_os",
        provenance="hardware_os",
        x=(drifted[0].x or 0.0) + 50.0,
        y=drifted[0].y,
    )
    fail_result = run_desktop_fabric_smoke(
        prefer_live=True,
        synthetic=False,
        capture_fn=_fake_live_frame,
        trajectory_expected=aligned,
        trajectory_observed=drifted,
    )
    assert fail_result["ok"] is False
    assert fail_result["verification_tier"] != "live_verified"
    assert [s["name"] for s in fail_result["stages"]] == EXPECTED_STAGES
    assert fail_result["trajectory_drift"]["ok"] is False
    assert fail_result["trajectory_drift"]["verdict"] == "fail_drift"
    assert any("trajectory_drift" in err for err in fail_result["errors"])
