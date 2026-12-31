"""Tests for fractalpus.ghost_hands.live_av_delta_verifier and gh-av-delta CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import struct
import wave
import zlib
from pathlib import Path

from fractalpus.commands.gh_av_delta_cmd import cmd_gh_av_delta, register_parser
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.live_av_delta_verifier import (
    AV_DELTA_REGRESSION_EXIT_CODE,
    SCHEMA_VERSION,
    compute_dynamic_worker_count,
    validate_capture_privacy,
    verify_multimodal_av_delta,
)
from fractalpus.ghost_hands.purity_auditor import seal_receipt_chain


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _write_rgb_png(path: Path, width: int, height: int, rgb_rows: list[bytes]) -> str:
    """Write a minimal valid 8-bit RGB PNG using only stdlib zlib+struct."""
    raw = bytearray()
    for row in rgb_rows:
        raw.append(0)  # filter type 0 (None)
        raw.extend(row)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), level=1))
        + _png_chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)
    return hashlib.sha256(png_bytes).hexdigest()


def _write_moving_frames(frames_dir: Path, count: int = 5, width: int = 32, height: int = 24) -> None:
    """Write colorful moving RGB PNG frames that pass video coherence checks."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        rows: list[bytes] = []
        shift = idx * 14
        for y in range(height):
            row = bytearray()
            for x in range(width):
                r = (x * 7 + shift) % 256
                g = (y * 9 + shift // 2) % 256
                b = ((x + y) * 5 + idx * 23) % 256
                row.extend((r, g, b))
            rows.append(bytes(row))
        _write_rgb_png(frames_dir / f"frame_{idx:03d}.png", width, height, rows)


def _write_solid_frames(
    frames_dir: Path,
    color: tuple[int, int, int] = (0, 0, 0),
    count: int = 5,
    width: int = 32,
    height: int = 24,
) -> None:
    """Write solid black (or frozen) RGB PNG frames."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    pixel = bytes(color)
    rows = [pixel * width for _ in range(height)]
    for idx in range(count):
        _write_rgb_png(frames_dir / f"frame_{idx:03d}.png", width, height, rows)


def _write_wav(path: Path, samples: list[int], sample_rate: int = 16000) -> None:
    """Write a mono 16-bit PCM WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def _write_healthy_wav(path: Path, duration_s: float = 0.5, sample_rate: int = 16000) -> None:
    n = int(sample_rate * duration_s)
    samples = [
        int(12000 * (0.65 * math.sin(2 * math.pi * 440.0 * i / sample_rate) + 0.35 * math.sin(2 * math.pi * 880.0 * i / sample_rate)))
        for i in range(n)
    ]
    _write_wav(path, samples, sample_rate)


def _write_silent_wav(path: Path, duration_s: float = 0.5, sample_rate: int = 16000) -> None:
    _write_wav(path, [0] * int(sample_rate * duration_s), sample_rate)


def _write_clipped_wav(path: Path, duration_s: float = 0.5, sample_rate: int = 16000) -> None:
    n = int(sample_rate * duration_s)
    samples = [32767 if (i // 16) % 2 == 0 else -32768 for i in range(n)]
    _write_wav(path, samples, sample_rate)


def _write_purity_bundle(
    purity_dir: Path,
    *,
    backend: str = "sendinput",
    tamper_chain: bool = False,
) -> None:
    """Write a SHA-256 chained purity receipt bundle with real pre/post PNG frames."""
    purity_dir.mkdir(parents=True, exist_ok=True)
    pre_rows = [
        bytes(
            c
            for x in range(16)
            for c in ((20 + x * 12) % 256, (40 + y * 10) % 256, (80 + (x + y) * 7) % 256)
        )
        for y in range(16)
    ]
    post_rows = [
        bytes(
            c
            for x in range(16)
            for c in ((200 - x * 9) % 256, (120 + y * 8) % 256, (40 + (x * 13 + y * 5)) % 256)
        )
        for y in range(16)
    ]
    pre_sha = _write_rgb_png(purity_dir / "pre_frame.png", 16, 16, pre_rows)
    post_sha = _write_rgb_png(purity_dir / "post_frame.png", 16, 16, post_rows)

    entry = {
        "hardware_input_events": [
            {"action": "mouse_move", "backend": backend, "x": 100, "y": 100, "t_ms": 0},
            {"action": "mouse_move", "backend": backend, "x": 140, "y": 120, "t_ms": 16},
            {"action": "mouse_click", "backend": backend, "x": 180, "y": 140, "t_ms": 32},
        ],
        "pre_capture_path": "pre_frame.png",
        "post_capture_path": "post_frame.png",
        "pre_capture_sha256": pre_sha,
        "post_capture_sha256": post_sha,
        "pre_frame_hash": pre_sha,
        "post_frame_hash": post_sha,
        "pixel_delta": 0.42,
        "shortcut_bypass_detected": False,
    }
    sealed = seal_receipt_chain([entry])
    if tamper_chain:
        sealed[0]["chain_hash"] = "f" * 64
    (purity_dir / "purity_receipts.json").write_text(json.dumps(sealed, indent=2), encoding="utf-8")


def _write_telemetry(bundle_dir: Path, actions: list[dict[str, object]]) -> None:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "telemetry.json").write_text(json.dumps({"actions": actions}, indent=2), encoding="utf-8")


def _make_healthy_bundle(
    bundle_dir: Path,
    *,
    actions: list[dict[str, object]] | None = None,
    backend: str = "sendinput",
    tamper_chain: bool = False,
) -> Path:
    _write_moving_frames(bundle_dir / "frames")
    _write_healthy_wav(bundle_dir / "audio" / "tone.wav")
    _write_purity_bundle(bundle_dir / "purity", backend=backend, tamper_chain=tamper_chain)
    _write_telemetry(
        bundle_dir,
        actions
        if actions is not None
        else [
            {"ok": True, "wall_clock_ms": 100.0},
            {"ok": True, "wall_clock_ms": 120.0},
            {"ok": True, "wall_clock_ms": 110.0},
            {"ok": True, "wall_clock_ms": 90.0},
        ],
    )
    return bundle_dir


def test_passing_baseline_vs_candidate_delta(tmp_path: Path) -> None:
    baseline = _make_healthy_bundle(
        tmp_path / "baseline",
        actions=[
            {"ok": True, "wall_clock_ms": 150.0},
            {"ok": True, "wall_clock_ms": 170.0},
            {"ok": False, "wall_clock_ms": 160.0},
            {"ok": True, "wall_clock_ms": 140.0},
            {"ok": True, "wall_clock_ms": 130.0},
        ],
    )
    candidate = _make_healthy_bundle(
        tmp_path / "candidate",
        actions=[
            {"ok": True, "wall_clock_ms": 100.0},
            {"ok": True, "wall_clock_ms": 110.0},
            {"ok": True, "wall_clock_ms": 95.0},
            {"ok": True, "wall_clock_ms": 105.0},
            {"ok": True, "wall_clock_ms": 90.0},
        ],
    )

    report = verify_multimodal_av_delta(candidate, baseline_dir=baseline)
    assert report.schema_version == SCHEMA_VERSION
    assert report.passed is True
    assert report.exit_code == 0
    assert report.verification_level == "unit_verified"
    assert len(report.report_sha256) == 64
    int(report.report_sha256, 16)

    assert report.delta.purity_passed is True
    assert report.delta.delta_success_rate is not None and report.delta.delta_success_rate > 0
    assert report.delta.delta_frame_coherence is not None
    assert report.delta.delta_audio_rms_dbfs is not None
    assert report.delta.delta_wall_clock_ms is not None and report.delta.delta_wall_clock_ms < 0
    assert report.worker_concurrency_used >= 1

    # No absolute host path leaks in serialized JSON report.
    raw_json = json.dumps(report.to_dict(), sort_keys=True)
    assert str(tmp_path) not in raw_json
    assert str(candidate) not in raw_json
    assert str(baseline) not in raw_json


def test_regression_black_frozen_frames_exit_2(tmp_path: Path) -> None:
    baseline = _make_healthy_bundle(tmp_path / "baseline")
    candidate = _make_healthy_bundle(tmp_path / "candidate")
    _write_solid_frames(candidate / "frames", color=(0, 0, 0), count=5)

    report = verify_multimodal_av_delta(candidate, baseline_dir=baseline)
    assert report.passed is False
    assert report.exit_code == AV_DELTA_REGRESSION_EXIT_CODE
    assert report.candidate.video_passed is False


def test_regression_silent_and_clipped_wav_exit_2(tmp_path: Path) -> None:
    baseline = _make_healthy_bundle(tmp_path / "baseline")

    silent_cand = _make_healthy_bundle(tmp_path / "silent_cand")
    _write_silent_wav(silent_cand / "audio" / "tone.wav")
    silent_report = verify_multimodal_av_delta(silent_cand, baseline_dir=baseline)
    assert silent_report.passed is False
    assert silent_report.exit_code == AV_DELTA_REGRESSION_EXIT_CODE
    assert silent_report.candidate.audio_passed is False

    clipped_cand = _make_healthy_bundle(tmp_path / "clipped_cand")
    _write_clipped_wav(clipped_cand / "audio" / "tone.wav")
    clipped_report = verify_multimodal_av_delta(clipped_cand, baseline_dir=baseline)
    assert clipped_report.passed is False
    assert clipped_report.exit_code == AV_DELTA_REGRESSION_EXIT_CODE
    assert clipped_report.candidate.audio_passed is False


def test_purity_violation_banned_backend_and_tampered_chain_exit_3(tmp_path: Path) -> None:
    banned_cand = _make_healthy_bundle(tmp_path / "banned_cand", backend="pyautogui")
    banned_report = verify_multimodal_av_delta(banned_cand)
    assert banned_report.passed is False
    assert banned_report.exit_code == INPUT_PURITY_EXIT_CODE
    assert banned_report.candidate.purity_passed is False

    tampered_cand = _make_healthy_bundle(tmp_path / "tampered_cand", tamper_chain=True)
    tampered_report = verify_multimodal_av_delta(tampered_cand)
    assert tampered_report.passed is False
    assert tampered_report.exit_code == INPUT_PURITY_EXIT_CODE
    assert tampered_report.candidate.purity_passed is False


def test_action_success_rate_regression_exit_2(tmp_path: Path) -> None:
    baseline = _make_healthy_bundle(
        tmp_path / "baseline",
        actions=[{"ok": True, "wall_clock_ms": 100.0} for _ in range(5)],
    )
    candidate = _make_healthy_bundle(
        tmp_path / "candidate",
        actions=[
            {"ok": True, "wall_clock_ms": 100.0},
            {"ok": False, "wall_clock_ms": 100.0},
            {"ok": False, "wall_clock_ms": 100.0},
            {"ok": True, "wall_clock_ms": 100.0},
            {"ok": True, "wall_clock_ms": 100.0},
        ],
    )

    report = verify_multimodal_av_delta(candidate, baseline_dir=baseline)
    assert report.passed is False
    assert report.exit_code == AV_DELTA_REGRESSION_EXIT_CODE


def test_missing_required_components_fail_closed(tmp_path: Path) -> None:
    empty_cand = tmp_path / "empty_cand"
    empty_cand.mkdir()
    report = verify_multimodal_av_delta(empty_cand)
    assert report.passed is False
    assert report.exit_code in (AV_DELTA_REGRESSION_EXIT_CODE, INPUT_PURITY_EXIT_CODE)
    assert len(report.candidate.missing_components) > 0


def test_single_bundle_candidate_only_audit(tmp_path: Path) -> None:
    candidate = _make_healthy_bundle(tmp_path / "solo_cand")
    report = verify_multimodal_av_delta(candidate)
    assert report.passed is True
    assert report.exit_code == 0
    assert report.baseline is None
    assert report.delta.purity_passed is True


def test_dynamic_worker_count_scales_without_static_cap() -> None:
    assert compute_dynamic_worker_count(1) == 1
    w_small = compute_dynamic_worker_count(2)
    w_large = compute_dynamic_worker_count(16)
    assert w_small >= 1
    assert w_large >= w_small


def test_hard_privacy_rail_inside_fake_git_repo(tmp_path: Path) -> None:
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / ".git").mkdir(parents=True)

    forbidden_dir = fake_repo / "captures_exposed"
    forbidden_dir.mkdir(parents=True)
    ok, reason = validate_capture_privacy(forbidden_dir)
    assert ok is False
    assert reason is not None and "PRIVACY_RAIL_VIOLATION" in reason

    allowed_dir = fake_repo / ".ops" / "captures" / "run1"
    allowed_dir.mkdir(parents=True)
    ok_allowed, reason_allowed = validate_capture_privacy(allowed_dir)
    assert ok_allowed is True
    assert reason_allowed is None


def test_cli_command_cell_exit_codes(tmp_path: Path, capsys) -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)

    baseline = _make_healthy_bundle(tmp_path / "baseline")
    candidate = _make_healthy_bundle(tmp_path / "candidate")
    out_file = tmp_path / "reports" / "av_delta.json"

    # Exit 0
    args_ok = parser.parse_args(
        ["gh-av-delta", "--baseline", str(baseline), "--candidate", str(candidate), "--json", "--out", str(out_file)]
    )
    rc_ok = cmd_gh_av_delta(args_ok)
    assert rc_ok == 0
    stdout_ok = capsys.readouterr().out
    parsed = json.loads(stdout_ok)
    assert parsed["passed"] is True
    assert parsed["exit_code"] == 0
    assert out_file.is_file()

    # Exit 2 (black frames)
    degraded = _make_healthy_bundle(tmp_path / "degraded")
    _write_solid_frames(degraded / "frames", color=(0, 0, 0), count=5)
    args_deg = parser.parse_args(["gh-av-delta", "--baseline", str(baseline), "--candidate", str(degraded), "--json"])
    assert cmd_gh_av_delta(args_deg) == AV_DELTA_REGRESSION_EXIT_CODE
    capsys.readouterr()

    # Exit 3 (purity violation)
    impure = _make_healthy_bundle(tmp_path / "impure", backend="pyautogui")
    args_imp = parser.parse_args(["gh-av-delta", "--candidate", str(impure), "--json"])
    assert cmd_gh_av_delta(args_imp) == INPUT_PURITY_EXIT_CODE


def test_live_commands_registry_entrypoint(tmp_path: Path, capsys) -> None:
    """Exercise the live `fractalpus.commands` cellular registry entrypoint end-to-end."""
    from fractalpus.commands import discover_commands, register_all_commands

    registry = discover_commands()
    assert "gh-av-delta" in registry

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_all_commands(subparsers)

    baseline = _make_healthy_bundle(tmp_path / "baseline_live")
    candidate = _make_healthy_bundle(tmp_path / "candidate_live")

    args = parser.parse_args(
        ["gh-av-delta", "--baseline", str(baseline), "--candidate", str(candidate), "--json"]
    )
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["passed"] is True
    assert payload["exit_code"] == 0
    assert payload["delta"]["purity_passed"] is True

