"""Behavioral tests for read-only Ghost Hands readiness probe and perception validation."""

from __future__ import annotations

import hashlib
import math

import pytest

from fractalpus.ghost_hands.perception import (
    FrameValidationResult,
    capture_normalized_frame,
    encode_png,
    validate_captured_frame,
)
from fractalpus.ghost_hands.readiness_probe import (
    ReadinessValidationResult,
    WindowsReadinessSnapshot,
    validate_readiness_snapshot,
)
from fractalpus.ghost_hands.seat_runtime import CapturedFrame


def _make_png(width: int = 2, height: int = 2) -> bytes:
    """Build a valid pure-stdlib RGBA PNG for test frames."""
    pixels = bytes([10, 20, 30, 255] * (width * height))
    return encode_png(width, height, pixels, channels=4)


def _make_frame(
    *,
    png_bytes: bytes | None = None,
    width: int = 2,
    height: int = 2,
    timestamp_ns: int = 1_000_000,
    frame_sha256: str | None = None,
    dpi_scale: float = 1.0,
) -> CapturedFrame:
    raw = _make_png(width if width > 0 else 2, height if height > 0 else 2) if png_bytes is None else png_bytes
    sha = hashlib.sha256(raw).hexdigest() if frame_sha256 is None else frame_sha256
    return CapturedFrame(
        png_bytes=raw,
        width=width,
        height=height,
        seat_id="seat-test",
        surface_kind="desktop",
        timestamp_ns=timestamp_ns,
        frame_sha256=sha,
        origin_px=(0, 0),
        dpi_scale=dpi_scale,
    )


def test_validate_readiness_snapshot_accepts_valid_dataclass() -> None:
    snap = WindowsReadinessSnapshot(
        platform="win32",
        cpu_count=8,
        cpu_load_1m=1.25,
        cpu_load_source="windows.GetSystemTimes",
        gh_cli_path="gh.exe",
        gh_cli_available=True,
        orchestrator_exportable=True,
        yield_gate_ready=True,
    )
    result = validate_readiness_snapshot(snap)
    assert isinstance(result, ReadinessValidationResult)
    assert result.ok is True
    assert result.reasons == ()
    assert result.to_dict() == {"ok": True, "reasons": []}


def test_validate_readiness_snapshot_rejects_empty_and_bad_types() -> None:
    empty_res = validate_readiness_snapshot({})
    assert empty_res.ok is False
    assert "empty_snapshot" in empty_res.reasons

    type_res = validate_readiness_snapshot("not-a-snapshot")  # type: ignore[arg-type]
    assert type_res.ok is False
    assert "invalid_snapshot_type" in type_res.reasons


@pytest.mark.parametrize(
    ("field", "value", "expected_reason"),
    [
        ("platform", "", "invalid_platform"),
        ("cpu_count", 0, "invalid_cpu_count"),
        ("cpu_count", -4, "invalid_cpu_count"),
        ("cpu_count", True, "invalid_cpu_count"),
        ("cpu_load_1m", -0.1, "invalid_cpu_load_1m"),
        ("cpu_load_1m", math.nan, "invalid_cpu_load_1m"),
        ("cpu_load_1m", math.inf, "invalid_cpu_load_1m"),
        ("cpu_load_1m", False, "invalid_cpu_load_1m"),
        ("cpu_load_source", "   ", "invalid_cpu_load_source"),
        ("gh_cli_available", "yes", "invalid_gh_cli_available"),
        ("gh_cli_path", None, "missing_gh_cli_path"),
        ("orchestrator_exportable", 1, "invalid_orchestrator_exportable"),
        ("yield_gate_ready", "true", "invalid_yield_gate_ready"),
    ],
)
def test_validate_readiness_snapshot_rejects_corrupt_fields(
    field: str,
    value: object,
    expected_reason: str,
) -> None:
    base = {
        "platform": "win32",
        "cpu_count": 4,
        "cpu_load_1m": 0.5,
        "cpu_load_source": "os.getloadavg",
        "gh_cli_path": "gh",
        "gh_cli_available": True,
        "orchestrator_exportable": True,
        "yield_gate_ready": True,
    }
    base[field] = value
    res = validate_readiness_snapshot(base)
    assert res.ok is False
    assert expected_reason in res.reasons


def test_validate_readiness_snapshot_timestamp_freshness() -> None:
    base = {
        "platform": "win32",
        "cpu_count": 4,
        "cpu_load_1m": 0.5,
        "cpu_load_source": "os.getloadavg",
        "gh_cli_path": None,
        "gh_cli_available": False,
        "orchestrator_exportable": True,
        "timestamp_ns": 1_000,
    }
    assert validate_readiness_snapshot(base, now_ns=1_500, max_age_ns=600).ok is True

    stale = validate_readiness_snapshot(base, now_ns=2_000, max_age_ns=500)
    assert stale.ok is False
    assert "stale_timestamp" in stale.reasons

    future = validate_readiness_snapshot(base, now_ns=500, max_age_ns=500)
    assert future.ok is False
    assert "future_timestamp" in future.reasons

    bad_ts = dict(base, timestamp_ns=0)
    assert "invalid_timestamp_ns" in validate_readiness_snapshot(bad_ts).reasons


def test_validate_captured_frame_accepts_valid_frame() -> None:
    frame = _make_frame(width=4, height=3, timestamp_ns=10_000)
    res = validate_captured_frame(frame, now_ns=10_500, max_age_ns=1_000)
    assert isinstance(res, FrameValidationResult)
    assert res.ok is True
    assert res.reasons == ()
    assert res.width == 4
    assert res.height == 3
    assert res.frame_sha256 == frame.frame_sha256
    assert res.to_dict()["ok"] is True


def test_validate_captured_frame_rejects_bad_type_and_empty_bytes() -> None:
    bad_type = validate_captured_frame(None)  # type: ignore[arg-type]
    assert bad_type.ok is False
    assert "invalid_frame_type" in bad_type.reasons

    empty = _make_frame(png_bytes=b"", width=2, height=2, frame_sha256="abc")
    res = validate_captured_frame(empty)
    assert res.ok is False
    assert "empty_png_bytes" in res.reasons


def test_validate_captured_frame_rejects_corrupt_dimensions_dpi_sha_and_png() -> None:
    bad_dims = _make_frame(width=0, height=-1)
    res_dims = validate_captured_frame(bad_dims, verify_png=False)
    assert res_dims.ok is False
    assert "invalid_width" in res_dims.reasons
    assert "invalid_height" in res_dims.reasons

    bad_dpi = _make_frame(dpi_scale=math.nan)
    assert "invalid_dpi_scale" in validate_captured_frame(bad_dpi).reasons

    bad_sha = _make_frame(frame_sha256="0" * 64)
    assert "sha256_mismatch" in validate_captured_frame(bad_sha).reasons

    missing_sha = _make_frame(frame_sha256=" ")
    assert "missing_frame_sha256" in validate_captured_frame(missing_sha).reasons

    corrupt = _make_frame(png_bytes=b"not-a-png", width=2, height=2)
    res_corrupt = validate_captured_frame(corrupt)
    assert res_corrupt.ok is False
    assert any(r.startswith("corrupt_png:") for r in res_corrupt.reasons)

    mismatch = _make_frame(png_bytes=_make_png(2, 2), width=4, height=4)
    assert "dimension_mismatch" in validate_captured_frame(mismatch).reasons


def test_validate_captured_frame_rejects_stale_and_future_timestamps() -> None:
    frame = _make_frame(timestamp_ns=10_000)
    assert "stale_timestamp" in validate_captured_frame(frame, now_ns=12_000, max_age_ns=1_000).reasons
    assert "future_timestamp" in validate_captured_frame(frame, now_ns=9_000, max_age_ns=1_000).reasons
    assert "invalid_timestamp_ns" in validate_captured_frame(_make_frame(timestamp_ns=0)).reasons


def test_capture_normalized_frame_rejects_empty_png() -> None:
    class _EmptySurface:
        def capture_frame(self) -> CapturedFrame:
            return _make_frame(png_bytes=b"", frame_sha256="")

    with pytest.raises(ValueError, match="empty"):
        capture_normalized_frame(_EmptySurface())  # type: ignore[arg-type]
