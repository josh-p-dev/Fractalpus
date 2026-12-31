"""Behavioral crucible tests for VU-3 live QA readiness, mosaic privacy, and telemetry parity."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fractalpus.ghost_hands.mosaic_recorder import (
    PrivacyRailError,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.readiness_probe import (
    WindowsReadinessSnapshot,
    build_readiness_recovery_plan,
    evaluate_creative_seat_readiness,
)
from fractalpus.hud.control_room_stream import (
    format_seat_telemetry_events,
    sanitize_seat_telemetry,
)


def _make_snapshot(**overrides: object) -> WindowsReadinessSnapshot:
    base: dict[str, object] = {
        "platform": "win32",
        "cpu_count": 8,
        "cpu_load_1m": 1.25,
        "cpu_load_source": "windows.GetSystemTimes",
        "gh_cli_path": "gh",
        "gh_cli_available": True,
        "orchestrator_exportable": True,
        "yield_gate_ready": True,
        "focus_guard_ready": True,
    }
    base.update(overrides)
    return WindowsReadinessSnapshot(**base)  # type: ignore[arg-type]


def test_creative_seat_readiness_states_and_recovery_plan() -> None:
    live = evaluate_creative_seat_readiness(
        "blender_1",
        _make_snapshot(),
        window_alive=True,
        lease_active=True,
    )
    assert live.state == "live_verified"
    assert live.live_verified is True
    assert live.recovery_actions == ()

    degraded = evaluate_creative_seat_readiness(
        "reaper_1",
        _make_snapshot(gh_cli_available=False, yield_gate_ready=False),
        window_alive=True,
        lease_active=True,
    )
    assert degraded.state == "degraded"
    assert degraded.live_verified is False
    assert "check_gh_cli" in degraded.recovery_actions
    assert "enable_yield_gate" in degraded.recovery_actions

    unavailable = evaluate_creative_seat_readiness(
        "chrome_1",
        _make_snapshot(),
        window_alive=False,
        lease_active=False,
    )
    assert unavailable.state == "unavailable"
    assert unavailable.live_verified is False
    assert "restart_seat_window" in unavailable.recovery_actions
    assert "reacquire_lease" in unavailable.recovery_actions

    unverified = evaluate_creative_seat_readiness("ghost_1", None)
    assert unverified.state == "unverified"
    assert unverified.live_verified is False
    assert "probe_again" in unverified.recovery_actions

    plan = build_readiness_recovery_plan([live, degraded, unavailable, unverified])
    assert plan["total_seats"] == 4
    assert plan["all_live_verified"] is False
    assert plan["state_counts"]["live_verified"] == 1
    assert plan["state_counts"]["degraded"] == 1
    assert plan["state_counts"]["unavailable"] == 1
    assert plan["state_counts"]["unverified"] == 1
    assert len(plan["recovery_queue"]) == 3


def test_creative_seat_readiness_fail_closed_validation() -> None:
    with pytest.raises(ValueError, match="seat_id"):
        evaluate_creative_seat_readiness("  ", _make_snapshot())

    bad = evaluate_creative_seat_readiness(
        "seat_bad",
        {"platform": "win32", "cpu_count": True, "cpu_load_1m": 0.5},
    )
    assert bad.state == "unavailable"
    assert bad.live_verified is False
    assert "invalid_cpu_count" in bad.reasons


def test_validate_capture_output_path_privacy_walls(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    captures = repo / ".ops" / "captures"
    captures.mkdir(parents=True)
    tracked_dir = repo / "fractalpus"
    tracked_dir.mkdir(parents=True)

    # Valid path inside .ops/captures
    ok_path = validate_capture_output_path(captures / "frame.png", repo_root=repo)
    assert ok_path == (captures / "frame.png").resolve()

    # Empty / null-byte path
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path("", repo_root=repo)
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(str(captures / "a\x00b.png"), repo_root=repo)

    # External URI schemes
    for scheme in ("http", "https", "ftp", "s3", "gs", "az", "file"):
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path(f"{scheme}://bucket/out.png", repo_root=repo)

    # UNC network paths
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(r"\\server\share\out.png", repo_root=repo)
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path("//server/share/out.png", repo_root=repo)

    # Tracked repo directory
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(tracked_dir / "leak.png", repo_root=repo)

    # Path traversal escaping allowed capture dir into tracked repo dir
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(
            captures / ".." / ".." / "fractalpus" / "escape.png",
            repo_root=repo,
        )

    # Path outside both .ops/captures and system temp dir
    outside_zone = Path("Z:" + "\\nonexistent_outside_zone\\escape.png")
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(outside_zone, repo_root=repo)

    # Symlink escaping allowed boundary (skip cleanly if OS denies symlink creation)
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    link_path = captures / "escape_link"
    try:
        os.symlink(outside, link_path, target_is_directory=True)
    except OSError:
        pytest.skip("OS denied symlink creation without elevated privilege")
    else:
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path(link_path / "frame.png", repo_root=repo)


def test_seat_telemetry_sanitization_and_stream_parity() -> None:
    fake_win_home = "C:\\" + "Users" + "\\synthetic_user\\project"
    fake_sk = "sk-" + "TESTONLY1234567890"
    fake_ghp = "ghp_" + "TESTONLY1234567890"
    fake_bearer = "Bearer " + "TESTTOKEN1234567890"

    raw_seats = [
        {
            "seat_id": "blender_1",
            "status": "running",
            "privacy_local_only": True,
            "readiness_state": "live_verified",
            "recovery_actions": [],
            "gear": "G1",
            "cache_hit_rate": 0.88,
            "latency_ms": 14.5,
            "timestamp_utc": "2026-12-31T00:00:00Z",
            "png_bytes": b"\x89PNG",
            "rgb_bytes": b"\x00\x01\x02",
            "png_b64": "iVBORw0KGgo=",
            "rgb_b64": "AAEC",
            "frame_bytes": b"raw",
            "raw_pixels": b"pix",
            "note": f"from {fake_win_home} token={fake_sk} gh={fake_ghp} auth={fake_bearer}",
        },
        {
            "seat_id": "reaper_1",
            "status": "degraded",
            "privacy_local_only": True,
            "readiness_state": "degraded",
            "recovery_actions": ["enable_yield_gate"],
            "gear": "G0",
            "cache_hit_rate": 0.42,
            "latency_ms": 39.0,
            "timestamp_utc": "2026-12-31T00:00:01Z",
            "extra_blob": bytearray(b"secret"),
        },
    ]

    sanitized = sanitize_seat_telemetry(raw_seats[0])
    assert sanitized["seat_id"] == "blender_1"
    assert sanitized["privacy_local_only"] is True
    assert sanitized["readiness_state"] == "live_verified"
    for forbidden in ("png_bytes", "rgb_bytes", "png_b64", "rgb_b64", "frame_bytes", "raw_pixels"):
        assert forbidden not in sanitized
    assert "synthetic_user" not in sanitized["note"]
    assert fake_sk not in sanitized["note"]
    assert fake_ghp not in sanitized["note"]
    assert fake_bearer not in sanitized["note"]

    events = format_seat_telemetry_events(raw_seats)
    assert len(events) == 2
    assert events[0]["type"] == "seat_telemetry"
    assert events[0]["seat_id"] == "blender_1"
    assert events[1]["seat_id"] == "reaper_1"
    assert events[1]["readiness_state"] == "degraded"
    assert events[1]["recovery_actions"] == ["enable_yield_gate"]
    assert "extra_blob" not in events[1]
