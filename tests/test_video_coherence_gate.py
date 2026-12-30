"""Behavioral and live-entrypoint tests for Ghost Hands Video Coherence Gate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.video_coherence_gate import analyze_video_coherence


def _write_ppm_p6(path: Path, width: int, height: int, rgb: bytes) -> None:
    assert len(rgb) == width * height * 3
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    path.write_bytes(header + rgb)


def _make_moving_scene_frame(
    width: int,
    height: int,
    frame_idx: int,
    *,
    corrupt: bool = False,
) -> bytes:
    """Generate a textured gradient background with a bright square sliding smoothly."""
    buf = bytearray(width * height * 3)
    sq_size = 10
    sq_x = 4 + frame_idx * 4
    sq_y = 8 + frame_idx * 2

    idx = 0
    for y in range(height):
        for x in range(width):
            # Subtle gradient + checkerboard texture so luminance variance is healthy.
            checker = 16 if ((x // 4 + y // 4) % 2 == 0) else 0
            r = min(255, 30 + (x * 2) % 120 + checker)
            g = min(255, 40 + (y * 3) % 120 + checker)
            b = min(255, 60 + ((x + y) % 90))

            if sq_x <= x < sq_x + sq_size and sq_y <= y < sq_y + sq_size:
                r, g, b = 245, 235, 60

            if corrupt:
                # Wildly inverted high-contrast corruption flash.
                r = 255 - r if (y % 2 == 0) else 255
                g = 255 - g if (x % 2 == 0) else 0
                b = 255 - b

            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
            idx += 3
    return bytes(buf)


def _write_smooth_sequence(frame_dir: Path, count: int = 10, width: int = 64, height: int = 48) -> None:
    frame_dir.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        rgb = _make_moving_scene_frame(width, height, i)
        _write_ppm_p6(frame_dir / f"frame_{i:04d}.ppm", width, height, rgb)


def test_smooth_moving_scene_passes(tmp_path: Path) -> None:
    frame_dir = tmp_path / "smooth_scene"
    _write_smooth_sequence(frame_dir, count=10)

    receipt = analyze_video_coherence(frame_dir)

    assert receipt.passed is True
    assert receipt.verdict == "PASS"
    assert receipt.failure_reasons == []
    assert receipt.frame_count == 10
    assert receipt.black_frame_ratio == 0.0
    assert receipt.frozen_frame_ratio == 0.0
    assert receipt.tear_spike_indices == []
    assert receipt.motion_continuity_score > 0.5


def test_all_black_sequence_fails_closed(tmp_path: Path) -> None:
    frame_dir = tmp_path / "black_scene"
    frame_dir.mkdir(parents=True, exist_ok=True)
    width, height = 64, 48
    black_rgb = bytes(width * height * 3)
    for i in range(6):
        _write_ppm_p6(frame_dir / f"frame_{i:04d}.ppm", width, height, black_rgb)

    receipt = analyze_video_coherence(frame_dir)

    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert receipt.black_frame_ratio == 1.0
    assert any("black" in reason.lower() or "blank" in reason.lower() for reason in receipt.failure_reasons)


def test_frozen_frame_stall_fails_closed(tmp_path: Path) -> None:
    frame_dir = tmp_path / "frozen_scene"
    frame_dir.mkdir(parents=True, exist_ok=True)
    width, height = 64, 48
    static_rgb = _make_moving_scene_frame(width, height, 0)
    for i in range(8):
        _write_ppm_p6(frame_dir / f"frame_{i:04d}.ppm", width, height, static_rgb)

    receipt = analyze_video_coherence(frame_dir)

    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert receipt.frozen_frame_ratio > 0.5
    assert any("frozen" in reason.lower() or "stall" in reason.lower() for reason in receipt.failure_reasons)


def test_corrupted_single_frame_tear_spike_fails_closed(tmp_path: Path) -> None:
    frame_dir = tmp_path / "tear_spike_scene"
    frame_dir.mkdir(parents=True, exist_ok=True)
    width, height = 64, 48
    spike_idx = 4
    for i in range(9):
        rgb = _make_moving_scene_frame(width, height, i, corrupt=(i == spike_idx))
        _write_ppm_p6(frame_dir / f"frame_{i:04d}.ppm", width, height, rgb)

    receipt = analyze_video_coherence(frame_dir)

    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert spike_idx in receipt.tear_spike_indices
    assert any(
        "tear" in reason.lower() or "spike" in reason.lower() or "corrupt" in reason.lower()
        for reason in receipt.failure_reasons
    )


def test_cursor_hud_smooth_passes_and_teleport_fails_closed(tmp_path: Path) -> None:
    frame_dir = tmp_path / "cursor_scene"
    _write_smooth_sequence(frame_dir, count=8)

    smooth_hud = [
        {"frame_index": i, "x": 100 + i * 12, "y": 200 + i * 6, "timestamp_ms": i * 33}
        for i in range(8)
    ]
    smooth_hud_path = tmp_path / "smooth_hud.json"
    smooth_hud_path.write_text(json.dumps(smooth_hud), encoding="utf-8")

    pass_receipt = analyze_video_coherence(frame_dir, cursor_hud_path=smooth_hud_path)
    assert pass_receipt.passed is True
    assert pass_receipt.verdict == "PASS"
    assert pass_receipt.cursor_hud is not None
    assert pass_receipt.cursor_hud.teleport_anomalies == []

    teleport_hud = [
        {"frame_index": i, "x": 100 + i * 12, "y": 200 + i * 6, "timestamp_ms": i * 33}
        for i in range(8)
    ]
    # Inject a massive single-frame teleportation jump.
    teleport_hud[4]["x"] = 1850
    teleport_hud[4]["y"] = 1050
    teleport_hud_path = tmp_path / "teleport_hud.json"
    teleport_hud_path.write_text(json.dumps(teleport_hud), encoding="utf-8")

    fail_receipt = analyze_video_coherence(frame_dir, cursor_hud_path=teleport_hud_path)
    assert fail_receipt.passed is False
    assert fail_receipt.verdict == "FAIL"
    assert fail_receipt.cursor_hud is not None
    assert len(fail_receipt.cursor_hud.teleport_anomalies) >= 1
    assert any("teleport" in reason.lower() for reason in fail_receipt.failure_reasons)


def test_privacy_rail_no_pixel_dumps_or_username_leakage(tmp_path: Path) -> None:
    synthetic_user = "secret_local_user_999"
    nested_dir = tmp_path / "Users" / synthetic_user / "captures" / "session_clip"
    _write_smooth_sequence(nested_dir, count=8)

    receipt = analyze_video_coherence(nested_dir)
    payload = receipt.to_dict(include_frames=True)
    serialized = json.dumps(payload)

    assert synthetic_user not in serialized
    assert str(tmp_path) not in serialized
    assert receipt.source_name == "session_clip"
    # Ensure no raw pixel buffers or hex dumps are embedded in receipt output.
    for forbidden_key in ("pixels", "raw_bytes", "rgb_bytes", "frame_bytes"):
        assert forbidden_key not in serialized


def _dispatch_cli(argv: list[str]) -> int:
    commands = discover_commands()
    assert "gh-video-gate" in commands
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    commands["gh-video-gate"].register_parser(subparsers)
    args = parser.parse_args(argv)
    return int(args.func(args))


def test_live_cli_entrypoint_check_inspect_and_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    good_dir = tmp_path / "cli_good"
    _write_smooth_sequence(good_dir, count=8)

    bad_dir = tmp_path / "cli_bad"
    bad_dir.mkdir(parents=True, exist_ok=True)
    black_rgb = bytes(64 * 48 * 3)
    for i in range(6):
        _write_ppm_p6(bad_dir / f"frame_{i:04d}.ppm", 64, 48, black_rgb)

    # 1. check (PASS)
    rc_pass = _dispatch_cli(["gh-video-gate", "check", str(good_dir), "--json"])
    out_pass = capsys.readouterr().out
    assert rc_pass == 0
    pass_json = json.loads(out_pass)
    assert pass_json["passed"] is True
    assert pass_json["verdict"] == "PASS"

    # 2. check (FAIL)
    rc_fail = _dispatch_cli(["gh-video-gate", "check", str(bad_dir), "--json"])
    out_fail = capsys.readouterr().out
    assert rc_fail != 0
    fail_json = json.loads(out_fail)
    assert fail_json["passed"] is False
    assert fail_json["verdict"] == "FAIL"

    # 3. inspect-frames (PASS)
    rc_inspect = _dispatch_cli(["gh-video-gate", "inspect-frames", str(good_dir), "--json"])
    out_inspect = capsys.readouterr().out
    assert rc_inspect == 0
    inspect_json = json.loads(out_inspect)
    assert inspect_json["passed"] is True
    assert isinstance(inspect_json.get("frames"), list)
    assert len(inspect_json["frames"]) == 8

    # 4. report from saved receipt JSON (PASS & FAIL)
    saved_pass = tmp_path / "pass_receipt.json"
    saved_pass.write_text(json.dumps(pass_json), encoding="utf-8")
    rc_report_pass = _dispatch_cli(["gh-video-gate", "report", str(saved_pass), "--json"])
    out_report_pass = capsys.readouterr().out
    assert rc_report_pass == 0
    assert json.loads(out_report_pass)["verdict"] == "PASS"

    saved_fail = tmp_path / "fail_receipt.json"
    saved_fail.write_text(json.dumps(fail_json), encoding="utf-8")
    rc_report_fail = _dispatch_cli(["gh-video-gate", "report", str(saved_fail), "--json"])
    out_report_fail = capsys.readouterr().out
    assert rc_report_fail != 0
    assert json.loads(out_report_fail)["verdict"] == "FAIL"

    # 5. report human-readable directly on directory
    rc_report_human = _dispatch_cli(["gh-video-gate", "report", str(good_dir)])
    out_report_human = capsys.readouterr().out
    assert rc_report_human == 0
    assert "PASS" in out_report_human
