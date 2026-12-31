"""Fail-closed edge tests for Ghost Hands mosaic_recorder and readiness_probe."""

from __future__ import annotations

import math

import pytest

from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    MosaicRecorderError,
    PrivacyRailError,
    SeatFrameInput,
    composite_mosaic_frame,
    compute_mosaic_grid,
    dispatch_mosaic_recorder,
    encode_rgb_png,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.readiness_probe import (
    WindowsReadinessSnapshot,
    find_gh_cli,
    validate_readiness_snapshot,
)


def _valid_snapshot_dict() -> dict[str, object]:
    return {
        "platform": "win32",
        "cpu_count": 8,
        "cpu_load_1m": 1.25,
        "cpu_load_source": "windows.GetSystemTimes",
        "gh_cli_path": None,
        "gh_cli_available": False,
        "orchestrator_exportable": True,
        "yield_gate_ready": True,
        "focus_guard_ready": True,
    }


class TestMosaicRecorderEdges:
    def test_validate_capture_output_path_rejects_empty_none_null_and_tracked(self, tmp_path) -> None:
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path("", repo_root=tmp_path)
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path(None, repo_root=tmp_path)  # type: ignore[arg-type]
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path(str(tmp_path / "a\x00b.png"), repo_root=tmp_path)
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path(tmp_path / "fractalpus" / "leak.png", repo_root=tmp_path)

    def test_validate_capture_output_path_allows_ops_captures_and_temp(self, tmp_path) -> None:
        private_file = tmp_path / ".ops" / "captures" / "ok.png"
        assert validate_capture_output_path(private_file, repo_root=tmp_path) == private_file.resolve()

    @pytest.mark.parametrize("bad_count", [0, -1, True, False, 1.5, "2"])
    def test_compute_mosaic_grid_rejects_invalid_seat_count(self, bad_count) -> None:
        with pytest.raises(MosaicRecorderError):
            compute_mosaic_grid(bad_count)

    @pytest.mark.parametrize(
        ("w", "h"),
        [(0, 1), (1, 0), (-2, 2), (True, 2), (2, False), (2.0, 2)],
    )
    def test_encode_rgb_png_rejects_invalid_dimensions(self, w, h) -> None:
        with pytest.raises(MosaicRecorderError):
            encode_rgb_png(b"\x00" * 12, w, h)

    @pytest.mark.parametrize(
        "cfg",
        [
            MosaicConfig(tile_width=0),
            MosaicConfig(tile_height=-4),
            MosaicConfig(tile_width=True),  # type: ignore[arg-type]
            MosaicConfig(border_px=-1),
            MosaicConfig(border_px=False),  # type: ignore[arg-type]
            MosaicConfig(hud_height=-1),
            MosaicConfig(fps=0),
            MosaicConfig(fps=True),  # type: ignore[arg-type]
            MosaicConfig(background_rgb=(0, 256, 0)),
            MosaicConfig(border_rgb=(-1, 0, 0)),
        ],
    )
    def test_composite_mosaic_frame_rejects_invalid_config(self, cfg: MosaicConfig) -> None:
        seat = SeatFrameInput(seat_id="s1")
        with pytest.raises(MosaicRecorderError):
            composite_mosaic_frame([seat], cfg)

    def test_dispatch_rejects_invalid_payload_and_bad_seat_entries(self, tmp_path) -> None:
        recorder = MosaicRecorder(repo_root=tmp_path)
        with pytest.raises(MosaicRecorderError):
            dispatch_mosaic_recorder("status", "not-a-dict", recorder=recorder)  # type: ignore[arg-type]
        with pytest.raises(MosaicRecorderError):
            dispatch_mosaic_recorder("layout", {"seat_count": True}, recorder=recorder)
        with pytest.raises(MosaicRecorderError):
            dispatch_mosaic_recorder("record_frame", {"seat_frames": "abc"}, recorder=recorder)
        with pytest.raises(MosaicRecorderError):
            dispatch_mosaic_recorder("record_frame", {"seat_frames": [123]}, recorder=recorder)

    @pytest.mark.parametrize("bad_b64", ["!!!not-base64!!!", "abcd$"])
    def test_dispatch_record_frame_rejects_invalid_base64(self, tmp_path, bad_b64: str) -> None:
        recorder = MosaicRecorder(repo_root=tmp_path)
        with pytest.raises(MosaicRecorderError):
            dispatch_mosaic_recorder(
                "record_frame",
                {"seat_frames": [{"seat_id": "s1", "png_b64": bad_b64}]},
                recorder=recorder,
            )

    @pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf, -0.1, True])
    def test_dispatch_record_frame_rejects_invalid_metrics(self, tmp_path, bad_num) -> None:
        recorder = MosaicRecorder(repo_root=tmp_path)
        with pytest.raises(MosaicRecorderError):
            dispatch_mosaic_recorder(
                "record_frame",
                {"seat_frames": [{"seat_id": "s1", "cache_hit_rate": bad_num}]},
                recorder=recorder,
            )
        with pytest.raises(MosaicRecorderError):
            dispatch_mosaic_recorder(
                "record_frame",
                {"seat_frames": [{"seat_id": "s1", "latency_ms": bad_num}]},
                recorder=recorder,
            )

    def test_finalize_mp4_rejects_invalid_fps(self, tmp_path) -> None:
        recorder = MosaicRecorder(config=MosaicConfig(fps=1), repo_root=tmp_path)
        recorder.record_frame([SeatFrameInput(seat_id="s1")])
        recorder._config.fps = 0  # type: ignore[misc]
        with pytest.raises(MosaicRecorderError):
            recorder.finalize_mp4(tmp_path / ".ops" / "captures" / "out.mp4")


class TestReadinessProbeEdges:
    def test_validate_readiness_snapshot_accepts_valid_dict_and_dataclass(self) -> None:
        snap_dict = _valid_snapshot_dict()
        res = validate_readiness_snapshot(snap_dict)
        assert res.ok is True
        assert res.reasons == ()

        snap = WindowsReadinessSnapshot(
            platform="win32",
            cpu_count=8,
            cpu_load_1m=0.5,
            cpu_load_source="windows.GetSystemTimes",
            gh_cli_path=None,
            gh_cli_available=False,
            orchestrator_exportable=True,
            yield_gate_ready=True,
            focus_guard_ready=True,
        )
        assert validate_readiness_snapshot(snap).ok is True

    @pytest.mark.parametrize("bad_load", [math.nan, math.inf, -math.inf, -0.01, True, "1.0"])
    def test_validate_readiness_snapshot_rejects_bad_cpu_load(self, bad_load) -> None:
        data = _valid_snapshot_dict()
        data["cpu_load_1m"] = bad_load
        res = validate_readiness_snapshot(data)
        assert res.ok is False
        assert "invalid_cpu_load_1m" in res.reasons

    def test_validate_readiness_snapshot_rejects_invalid_focus_guard_and_time_bounds(self) -> None:
        data = _valid_snapshot_dict()
        data["focus_guard_ready"] = "yes"
        data["timestamp_ns"] = 1000
        res = validate_readiness_snapshot(data, now_ns=-5, max_age_ns=-1)
        assert res.ok is False
        assert "invalid_focus_guard_ready" in res.reasons
        assert "invalid_now_ns" in res.reasons
        assert "invalid_max_age_ns" in res.reasons

    def test_validate_readiness_snapshot_rejects_stale_and_future_timestamps(self) -> None:
        data = _valid_snapshot_dict()
        data["timestamp_ns"] = 500
        assert "future_timestamp" in validate_readiness_snapshot(data, now_ns=100).reasons
        assert "stale_timestamp" in validate_readiness_snapshot(data, now_ns=1000, max_age_ns=100).reasons

    def test_find_gh_cli_handles_null_byte_path_override(self) -> None:
        assert find_gh_cli(path_override="bad\x00path", env={}) is None
