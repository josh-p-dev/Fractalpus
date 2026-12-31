"""Behavioral contract tests for Ghost Hands readiness probe and mosaic recorder."""

from __future__ import annotations

import base64
import hashlib
import math
import os
from pathlib import Path

import pytest

from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    MosaicRecorderError,
    MosaicRecordingReceipt,
    PrivacyRailError,
    SeatFrameInput,
    composite_mosaic_frame,
    compute_mosaic_grid,
    decode_png_rgb,
    dispatch_mosaic_recorder,
    encode_rgb_png,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.readiness_probe import (
    WindowsReadinessSnapshot,
    find_gh_cli,
    probe_cpu_load,
    probe_windows_readiness,
    validate_readiness_snapshot,
)


def _valid_snapshot_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "platform": "win32",
        "cpu_count": 4,
        "cpu_load_1m": 0.5,
        "cpu_load_source": "windows.GetSystemTimes",
        "gh_cli_path": None,
        "gh_cli_available": False,
        "orchestrator_exportable": True,
        "yield_gate_ready": True,
        "focus_guard_ready": True,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# readiness_probe
# ---------------------------------------------------------------------------


def test_probe_cpu_load_returns_finite_non_negative_and_source() -> None:
    load_1m, source = probe_cpu_load()
    assert isinstance(load_1m, float)
    assert math.isfinite(load_1m)
    assert load_1m >= 0.0
    assert isinstance(source, str)
    assert source.strip() != ""


def test_find_gh_cli_rejects_null_bytes_in_path_override() -> None:
    assert find_gh_cli(path_override="bad\x00path") is None


def test_find_gh_cli_discovers_synthetic_executable_via_path_override(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    exe_name = "gh.exe" if os.name == "nt" else "gh"
    exe_path = fake_bin / exe_name
    exe_path.write_bytes(b"#!/bin/sh\necho gh\n")
    exe_path.chmod(0o755)

    found = find_gh_cli(path_override=str(fake_bin))
    assert found is not None
    assert Path(found).resolve() == exe_path.resolve()


@pytest.mark.parametrize(
    ("env_var", "rel_parts"),
    [
        ("ProgramFiles", ("GitHub CLI", "gh.exe")),
        ("LOCALAPPDATA", ("Programs", "GitHub CLI", "gh.exe")),
        ("LOCALAPPDATA", ("Microsoft", "WinGet", "Links", "gh.exe")),
    ],
)
def test_find_gh_cli_discovers_synthetic_executable_via_env(
    tmp_path: Path,
    env_var: str,
    rel_parts: tuple[str, ...],
) -> None:
    base_dir = tmp_path / env_var.lower()
    exe_path = base_dir.joinpath(*rel_parts)
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    exe_path.write_bytes(b"MZ")

    found = find_gh_cli(path_override="", env={env_var: str(base_dir)})
    assert found is not None
    assert Path(found).resolve() == exe_path.resolve()


def test_probe_windows_readiness_snapshot_validates() -> None:
    snap = probe_windows_readiness(path_override="", env={})
    assert isinstance(snap, WindowsReadinessSnapshot)
    data = snap.to_dict()
    result = validate_readiness_snapshot(data)
    assert result.ok is True
    assert result.reasons == ()


def test_validate_readiness_snapshot_fails_closed_on_empty_and_wrong_type() -> None:
    empty_res = validate_readiness_snapshot({})
    assert empty_res.ok is False
    assert "empty_snapshot" in empty_res.reasons

    wrong_type_res = validate_readiness_snapshot("not-a-snapshot")  # type: ignore[arg-type]
    assert wrong_type_res.ok is False
    assert "invalid_snapshot_type" in wrong_type_res.reasons


@pytest.mark.parametrize("bad_platform", ["", "   ", None, 123])
def test_validate_readiness_snapshot_rejects_invalid_platform(bad_platform: object) -> None:
    res = validate_readiness_snapshot(_valid_snapshot_dict(platform=bad_platform))
    assert res.ok is False
    assert "invalid_platform" in res.reasons


@pytest.mark.parametrize("bad_cpu_count", [True, False, 0, -1, 1.5, "4"])
def test_validate_readiness_snapshot_rejects_invalid_cpu_count(bad_cpu_count: object) -> None:
    res = validate_readiness_snapshot(_valid_snapshot_dict(cpu_count=bad_cpu_count))
    assert res.ok is False
    assert "invalid_cpu_count" in res.reasons


@pytest.mark.parametrize("bad_load", [-0.1, float("nan"), float("inf"), True, False, "0.5"])
def test_validate_readiness_snapshot_rejects_invalid_cpu_load(bad_load: object) -> None:
    res = validate_readiness_snapshot(_valid_snapshot_dict(cpu_load_1m=bad_load))
    assert res.ok is False
    assert "invalid_cpu_load_1m" in res.reasons


def test_validate_readiness_snapshot_requires_gh_cli_path_when_available() -> None:
    res = validate_readiness_snapshot(
        _valid_snapshot_dict(gh_cli_available=True, gh_cli_path=None)
    )
    assert res.ok is False
    assert "missing_gh_cli_path" in res.reasons

    res_blank = validate_readiness_snapshot(
        _valid_snapshot_dict(gh_cli_available=True, gh_cli_path="   ")
    )
    assert res_blank.ok is False
    assert "missing_gh_cli_path" in res_blank.reasons


@pytest.mark.parametrize("field", ["yield_gate_ready", "focus_guard_ready"])
@pytest.mark.parametrize("bad_val", ["yes", 1, None])
def test_validate_readiness_snapshot_rejects_invalid_gate_flags(
    field: str,
    bad_val: object,
) -> None:
    res = validate_readiness_snapshot(_valid_snapshot_dict(**{field: bad_val}))
    assert res.ok is False
    assert f"invalid_{field}" in res.reasons


def test_validate_readiness_snapshot_rejects_future_and_stale_timestamps() -> None:
    now_ns = 1_000_000_000
    max_age_ns = 500_000

    future_res = validate_readiness_snapshot(
        _valid_snapshot_dict(timestamp_ns=now_ns + 1),
        now_ns=now_ns,
        max_age_ns=max_age_ns,
    )
    assert future_res.ok is False
    assert "future_timestamp" in future_res.reasons

    stale_res = validate_readiness_snapshot(
        _valid_snapshot_dict(timestamp_ns=now_ns - max_age_ns - 1),
        now_ns=now_ns,
        max_age_ns=max_age_ns,
    )
    assert stale_res.ok is False
    assert "stale_timestamp" in stale_res.reasons

    fresh_res = validate_readiness_snapshot(
        _valid_snapshot_dict(timestamp_ns=now_ns - max_age_ns),
        now_ns=now_ns,
        max_age_ns=max_age_ns,
    )
    assert fresh_res.ok is True


# ---------------------------------------------------------------------------
# mosaic_recorder
# ---------------------------------------------------------------------------


def test_validate_capture_output_path_accepts_allowed_zones(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    captures_target = fake_repo / ".ops" / "captures" / "session.mp4"
    validated_cap = validate_capture_output_path(captures_target, repo_root=fake_repo)
    assert validated_cap == captures_target.resolve()

    temp_target = tmp_path / "scratch" / "frame.png"
    validated_tmp = validate_capture_output_path(temp_target, repo_root=fake_repo)
    assert validated_tmp == temp_target.resolve()


@pytest.mark.parametrize("bad_path", ["", "   ", "foo\x00bar.mp4"])
def test_validate_capture_output_path_rejects_empty_and_null_bytes(
    tmp_path: Path,
    bad_path: str,
) -> None:
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(bad_path, repo_root=tmp_path / "repo")


def test_validate_capture_output_path_rejects_repo_root(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(fake_repo, repo_root=fake_repo)


@pytest.mark.parametrize(
    "tracked_dir",
    ["fractalpus", "scripts", "docs", "tests", ".github", "crates", "pcp"],
)
def test_validate_capture_output_path_rejects_tracked_dirs(
    tmp_path: Path,
    tracked_dir: str,
) -> None:
    fake_repo = tmp_path / "repo"
    target = fake_repo / tracked_dir / "leak.png"
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(target, repo_root=fake_repo)


def test_validate_capture_output_path_rejects_outside_allowed_zones(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    # Use a path relative to the filesystem root outside temp_dir and fake_repo/.ops/captures
    outside = Path(tmp_path.anchor) / "fractalpus_disallowed_capture_zone" / "out.mp4"
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(outside, repo_root=fake_repo)


@pytest.mark.parametrize("seat_count", [1, 2, 3, 4, 5, 9, 12])
def test_compute_mosaic_grid_covers_positive_counts(seat_count: int) -> None:
    cols, rows = compute_mosaic_grid(seat_count)
    assert cols >= 1
    assert rows >= 1
    assert cols * rows >= seat_count
    assert (cols - 1) * rows < seat_count or cols * (rows - 1) < seat_count


@pytest.mark.parametrize("bad_count", [0, -1, -10, True, False])
def test_compute_mosaic_grid_rejects_invalid_counts(bad_count: object) -> None:
    with pytest.raises(MosaicRecorderError):
        compute_mosaic_grid(bad_count)  # type: ignore[arg-type]


def test_encode_and_decode_png_rgb_round_trip() -> None:
    width, height = 4, 3
    rgb = bytes(
        c
        for y in range(height)
        for x in range(width)
        for c in ((x * 50) & 0xFF, (y * 70) & 0xFF, ((x + y) * 30) & 0xFF)
    )

    png_bytes = encode_rgb_png(rgb, width, height)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    decoded, dec_w, dec_h = decode_png_rgb(png_bytes)
    assert (dec_w, dec_h) == (width, height)
    assert decoded == rgb


def test_encode_and_decode_png_rgb_reject_invalid_inputs() -> None:
    with pytest.raises(MosaicRecorderError):
        encode_rgb_png(b"\x00\x00\x00", 0, 1)
    with pytest.raises(MosaicRecorderError):
        encode_rgb_png(b"\x00\x00\x00", 1, True)
    with pytest.raises(MosaicRecorderError):
        encode_rgb_png(b"\x00\x00", 2, 2)
    with pytest.raises(MosaicRecorderError):
        decode_png_rgb(b"not-a-png")


def test_composite_mosaic_frame_produces_even_png_and_expected_grid() -> None:
    seat_rgb = bytes((10, 120, 220)) * (8 * 6)
    frames = [
        SeatFrameInput(seat_id="s1", rgb_bytes=seat_rgb, width=8, height=6, gear="G0"),
        SeatFrameInput(seat_id="s2", rgb_bytes=seat_rgb, width=8, height=6, gear="G1"),
        SeatFrameInput(seat_id="s3", rgb_bytes=seat_rgb, width=8, height=6, gear="G2"),
    ]
    cfg = MosaicConfig(tile_width=15, tile_height=11, border_px=1, hud_height=3, fps=5)
    png_bytes, out_w, out_h, cols, rows = composite_mosaic_frame(frames, cfg)

    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert out_w % 2 == 0
    assert out_h % 2 == 0
    assert (cols, rows) == compute_mosaic_grid(len(frames))

    _, dec_w, dec_h = decode_png_rgb(png_bytes)
    assert (dec_w, dec_h) == (out_w, out_h)


def test_composite_mosaic_frame_rejects_empty_and_invalid_config() -> None:
    with pytest.raises(MosaicRecorderError):
        composite_mosaic_frame([])

    seat = SeatFrameInput(seat_id="s1")
    with pytest.raises(MosaicRecorderError):
        composite_mosaic_frame([seat], MosaicConfig(tile_width=0))
    with pytest.raises(MosaicRecorderError):
        composite_mosaic_frame([seat], MosaicConfig(border_px=-1))
    with pytest.raises(MosaicRecorderError):
        composite_mosaic_frame([seat], MosaicConfig(fps=0))
    with pytest.raises(MosaicRecorderError):
        composite_mosaic_frame([seat], MosaicConfig(background_rgb=(256, 0, 0)))


def test_mosaic_recorder_end_to_end(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    captures_dir = fake_repo / ".ops" / "captures"
    cfg = MosaicConfig(tile_width=16, tile_height=12, border_px=2, hud_height=4, fps=8)
    recorder = MosaicRecorder(config=cfg, repo_root=fake_repo)

    assert recorder.status()["frame_count"] == 0

    seat_rgb = bytes((80, 160, 240)) * (4 * 4)
    meta1 = recorder.record_frame([SeatFrameInput(seat_id="a", rgb_bytes=seat_rgb, width=4, height=4)])
    meta2 = recorder.record_frame(
        [
            SeatFrameInput(seat_id="a", rgb_bytes=seat_rgb, width=4, height=4),
            SeatFrameInput(seat_id="b", rgb_bytes=seat_rgb, width=4, height=4),
        ]
    )
    assert meta1["frame_index"] == 0
    assert meta2["frame_index"] == 1
    assert meta2["seat_count"] == 2

    latest_png = recorder.save_latest_png(captures_dir / "latest.png")
    assert latest_png.is_file()
    assert latest_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    mp4_path = captures_dir / "mosaic.mp4"
    receipt = recorder.finalize_mp4(mp4_path)
    assert isinstance(receipt, MosaicRecordingReceipt)
    assert receipt.ok is True
    assert receipt.frame_count == 2
    assert receipt.seat_count == 2
    raw = mp4_path.read_bytes()
    assert receipt.bytes_written == len(raw)
    assert receipt.sha256 == hashlib.sha256(raw).hexdigest()

    status = recorder.status()
    assert status["frame_count"] == 2
    assert status["seat_count"] == 2
    assert status["fps"] == 8


def test_dispatch_mosaic_recorder_actions_and_rejection(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    captures_dir = fake_repo / ".ops" / "captures"
    recorder = MosaicRecorder(
        config=MosaicConfig(tile_width=16, tile_height=12, border_px=0, hud_height=0, fps=5),
        repo_root=fake_repo,
    )

    st = dispatch_mosaic_recorder("status", recorder=recorder)
    assert st["ok"] is True
    assert st["action"] == "status"
    assert st["status"]["frame_count"] == 0

    layout = dispatch_mosaic_recorder("layout", {"seat_count": 5}, recorder=recorder)
    assert layout["ok"] is True
    assert (layout["grid_cols"], layout["grid_rows"]) == compute_mosaic_grid(5)

    vp = dispatch_mosaic_recorder(
        "validate_path",
        {"output_path": str(captures_dir / "ok.mp4"), "repo_root": str(fake_repo)},
        recorder=recorder,
    )
    assert vp["ok"] is True
    assert Path(vp["output_path"]) == (captures_dir / "ok.mp4").resolve()

    raw_rgb = bytes((10, 20, 30)) * (2 * 2)
    rec = dispatch_mosaic_recorder(
        "record_frame",
        {
            "seat_frames": [
                {
                    "seat_id": "s1",
                    "rgb_b64": base64.b64encode(raw_rgb).decode("ascii"),
                    "width": 2,
                    "height": 2,
                }
            ]
        },
        recorder=recorder,
    )
    assert rec["ok"] is True
    assert rec["frame_index"] == 0

    fin = dispatch_mosaic_recorder(
        "finalize_mp4",
        {"output_path": str(captures_dir / "dispatched.mp4")},
        recorder=recorder,
    )
    assert fin["ok"] is True
    assert fin["receipt"]["frame_count"] == 1
    assert (captures_dir / "dispatched.mp4").is_file()

    with pytest.raises(MosaicRecorderError):
        dispatch_mosaic_recorder("unsupported_action", recorder=recorder)
