"""Behavioral tests for the Multimodal A/V Frame-Diff & Audio Forensics Critic (Issue #4933).

Tests real generated PNG frames, real generated PCM WAV audio clips, anti-hollowing
guards, OpenRouter S2 request construction, hosted-Jev honesty accounting, hard
privacy rail enforcement, and end-to-end CLI wiring (`fractalpus gh-critic`).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.gh_critic_cmd import (
    COMMAND_SPEC,
    cmd_gh_critic,
    register_parser,
)
from fractalpus.ghost_hands.jev_vision_pyramid import encode_png_rgb
from fractalpus.ghost_hands.multimodal_critic import (
    AntiHollowingError,
    AudioForensicsMetrics,
    FrameDiffMetrics,
    MultimodalCriticReport,
    analyze_frame_pair,
    analyze_wav_audio,
    build_s2_critic_request,
    evaluate_multimodal_av,
    reject_hollow_payload,
    validate_capture_path_local,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WORKTREE_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Fixture helpers: real PNG and WAV generators (pure stdlib + encode_png_rgb)
# ---------------------------------------------------------------------------


def _write_solid_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> Path:
    r, g, b = rgb
    rgb_bytes = bytes((r, g, b)) * (width * height)
    path.write_bytes(encode_png_rgb(width, height, rgb_bytes))
    return path


def _write_mutated_png(
    path: Path,
    width: int,
    height: int,
    base_rgb: tuple[int, int, int],
    patch_rgb: tuple[int, int, int],
) -> Path:
    """Write a PNG with a distinct colored patch in the bottom-right quadrant."""
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            if x >= width // 2 and y >= height // 2:
                pixels.extend(patch_rgb)
            else:
                pixels.extend(base_rgb)
    path.write_bytes(encode_png_rgb(width, height, bytes(pixels)))
    return path


def _write_wav_silence(path: Path, duration_s: float = 0.25, sample_rate: int = 16000) -> Path:
    num_frames = int(duration_s * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{num_frames}h", *([0] * num_frames)))
    return path


def _write_wav_sine(
    path: Path,
    freq_hz: float = 440.0,
    duration_s: float = 0.25,
    sample_rate: int = 16000,
    amplitude: float = 0.5,
) -> Path:
    num_frames = int(duration_s * sample_rate)
    samples = [
        int(32767 * amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(num_frames)
    ]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{num_frames}h", *samples))
    return path


# ---------------------------------------------------------------------------
# 1. Real PNG frame-pair analysis & evaluation
# ---------------------------------------------------------------------------


def test_frozen_identical_png_pair_fails_closed(tmp_path: Path) -> None:
    before = _write_solid_png(tmp_path / "before.png", 16, 16, (40, 80, 120))
    after = _write_solid_png(tmp_path / "after.png", 16, 16, (40, 80, 120))

    metrics = analyze_frame_pair(before, after)
    assert isinstance(metrics, FrameDiffMetrics)
    assert metrics.width == 16
    assert metrics.height == 16
    assert metrics.diff_ratio == 0.0
    assert metrics.changed_pixel_count == 0
    assert metrics.is_frozen is True
    assert _SHA256_RE.match(metrics.before_sha256)
    assert metrics.before_sha256 == metrics.after_sha256

    receipt_out = tmp_path / "frozen_receipt.json"
    report = evaluate_multimodal_av(
        before_frame=before,
        after_frame=after,
        require_visual_mutation=True,
        output_path=receipt_out,
    )
    assert isinstance(report, MultimodalCriticReport)
    assert report.verdict == "fail"
    assert receipt_out.is_file()


def test_mutated_png_pair_passes_with_real_hashes_and_receipt(tmp_path: Path) -> None:
    before = _write_solid_png(tmp_path / "before.png", 16, 16, (30, 60, 90))
    after = _write_mutated_png(tmp_path / "after.png", 16, 16, (30, 60, 90), (220, 40, 40))

    metrics = analyze_frame_pair(before, after)
    assert metrics.diff_ratio > 0.0
    assert metrics.changed_pixel_count > 0
    assert metrics.is_frozen is False
    assert metrics.before_sha256 != metrics.after_sha256

    receipt_out = tmp_path / "mutated_receipt.json"
    report = evaluate_multimodal_av(
        before_frame=before,
        after_frame=after,
        require_visual_mutation=True,
        output_path=receipt_out,
    )
    assert report.verdict == "pass"
    assert report.visual_score > 0
    assert report.motion_delta_score > 0
    assert report.evidence_hashes
    for key, digest in report.evidence_hashes.items():
        assert _SHA256_RE.match(str(digest)), f"Expected 64-char hex SHA-256 for {key}, got {digest!r}"
    assert _SHA256_RE.match(report.receipt_sha256)
    assert receipt_out.is_file()
    written = json.loads(receipt_out.read_text(encoding="utf-8"))
    assert written["verdict"] == "pass"


# ---------------------------------------------------------------------------
# 2. Real WAV audio forensics & fail-closed audio gating
# ---------------------------------------------------------------------------


def test_silent_wav_detected_and_fails_closed_when_audio_required(tmp_path: Path) -> None:
    before = _write_solid_png(tmp_path / "before.png", 16, 16, (20, 40, 60))
    after = _write_mutated_png(tmp_path / "after.png", 16, 16, (20, 40, 60), (200, 180, 50))
    silent_wav = _write_wav_silence(tmp_path / "silence.wav")

    audio = analyze_wav_audio(silent_wav)
    assert isinstance(audio, AudioForensicsMetrics)
    assert audio.is_silent is True
    assert audio.rms_dbfs <= -60.0
    assert _SHA256_RE.match(audio.audio_sha256)

    report = evaluate_multimodal_av(
        before_frame=before,
        after_frame=after,
        audio_clip=silent_wav,
        require_visual_mutation=True,
        require_audio=True,
        output_path=tmp_path / "silent_receipt.json",
    )
    assert report.verdict == "fail"


def test_harmonic_440hz_wav_passes_with_mutated_frames(tmp_path: Path) -> None:
    before = _write_solid_png(tmp_path / "before.png", 16, 16, (20, 40, 60))
    after = _write_mutated_png(tmp_path / "after.png", 16, 16, (20, 40, 60), (200, 180, 50))
    tone_wav = _write_wav_sine(tmp_path / "tone440.wav", freq_hz=440.0, amplitude=0.5)

    audio = analyze_wav_audio(tone_wav)
    assert audio.is_silent is False
    assert audio.rms_dbfs > -30.0
    assert audio.zero_crossing_rate > 0.0
    assert audio.duration_s > 0.2

    report = evaluate_multimodal_av(
        before_frame=before,
        after_frame=after,
        audio_clip=tone_wav,
        require_visual_mutation=True,
        require_audio=True,
        output_path=tmp_path / "av_pass_receipt.json",
    )
    assert report.verdict == "pass"
    assert report.audio_score > 0
    assert report.visual_score > 0


# ---------------------------------------------------------------------------
# 3. Anti-hollowing guard
# ---------------------------------------------------------------------------


def test_anti_hollowing_rejects_naive_ok_stub_and_accepts_real_hashes() -> None:
    with pytest.raises(AntiHollowingError):
        reject_hollow_payload({"ok": True})

    reject_hollow_payload(
        {
            "ok": True,
            "evidence_hashes": {"before_frame_sha256": "a" * 64},
        }
    )


# ---------------------------------------------------------------------------
# 4. OpenRouter S2 request construction
# ---------------------------------------------------------------------------


def test_build_s2_critic_request_uses_floor_price_sort_and_no_caps(tmp_path: Path) -> None:
    before = _write_solid_png(tmp_path / "b.png", 8, 8, (10, 20, 30))
    after = _write_mutated_png(tmp_path / "a.png", 8, 8, (10, 20, 30), (240, 240, 240))
    req = build_s2_critic_request(
        "Verify button click mutation",
        before_frame=before,
        after_frame=after,
    )

    assert isinstance(req, dict)
    assert str(req.get("model", "")).endswith(":floor")
    assert req.get("provider") == {"sort": "price"}

    forbidden_keys = {
        "max_tokens",
        "max_completion_tokens",
        "max_cost_usd",
        "spend_cap_usd",
        "rpm_limit",
        "max_rpm",
    }
    assert forbidden_keys.isdisjoint(req.keys())


# ---------------------------------------------------------------------------
# 5. Hosted-Jev honesty accounting
# ---------------------------------------------------------------------------


def test_hosted_jev_honesty_in_report(tmp_path: Path) -> None:
    before = _write_solid_png(tmp_path / "b.png", 8, 8, (15, 25, 35))
    after = _write_mutated_png(tmp_path / "a.png", 8, 8, (15, 25, 35), (200, 100, 50))
    report = evaluate_multimodal_av(
        before_frame=before,
        after_frame=after,
        output_path=tmp_path / "jev_receipt.json",
    )

    assert report.stage1_jev["model"] == "jev-1.16.0"
    assert report.stage1_jev["hosted"] is True
    assert report.stage1_jev["local_execution"] is False
    assert report.stage1_jev["zero_cost_claim"] is False


# ---------------------------------------------------------------------------
# 6. Hard privacy rail enforcement
# ---------------------------------------------------------------------------


def test_privacy_rail_blocks_git_tracked_path_and_allows_ops_captures() -> None:
    tracked_file = Path(__file__).resolve()
    with pytest.raises(PrivatePathViolationError):
        validate_capture_path_local(tracked_file, repo_root=_WORKTREE_ROOT)

    with pytest.raises(PrivatePathViolationError):
        analyze_frame_pair(tracked_file, tracked_file, repo_root=_WORKTREE_ROOT)

    ops_captures_dir = _WORKTREE_ROOT / ".ops" / "captures" / "test_multimodal_av_critic"
    ops_captures_dir.mkdir(parents=True, exist_ok=True)
    capture_file = ops_captures_dir / "frame.png"
    try:
        _write_solid_png(capture_file, 8, 8, (50, 60, 70))
        validated = validate_capture_path_local(capture_file, repo_root=_WORKTREE_ROOT)
        assert validated == capture_file.resolve()
    finally:
        if capture_file.exists():
            capture_file.unlink()
        try:
            ops_captures_dir.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 7. End-to-end CLI wiring (`fractalpus gh-critic`)
# ---------------------------------------------------------------------------


def test_cli_help_exits_zero_and_shows_av_flags() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_WORKTREE_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "gh-critic", "--help"],
        cwd=str(_WORKTREE_ROOT),
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}"
    help_text = proc.stdout + proc.stderr
    assert "--before-frame" in help_text
    assert "--after-frame" in help_text
    assert "--audio-clip" in help_text


def test_cli_cmd_gh_critic_json_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _write_solid_png(tmp_path / "before.png", 16, 16, (10, 30, 50))
    after = _write_mutated_png(tmp_path / "after.png", 16, 16, (10, 30, 50), (230, 120, 40))
    tone = _write_wav_sine(tmp_path / "tone.wav", freq_hz=440.0)
    receipt_out = tmp_path / "cli_receipt.json"

    assert COMMAND_SPEC.name == "gh-critic"
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)
    args = parser.parse_args(
        [
            "gh-critic",
            "--before-frame",
            str(before),
            "--after-frame",
            str(after),
            "--audio-clip",
            str(tone),
            "--require-audio",
            "--json",
            "--output",
            str(receipt_out),
        ]
    )

    rc = cmd_gh_critic(args)
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["verdict"] == "pass"
    assert _SHA256_RE.match(payload["receipt_sha256"])
    assert receipt_out.is_file()


def test_discovered_gh_critic_command_runs_on_ops_captures_end_to_end(
    capsys: pytest.CaptureFixture[str],
) -> None:
    specs = discover_commands()
    assert "gh-critic" in specs
    spec = specs["gh-critic"]
    assert spec.register_parser is not None
    assert spec.handler is not None

    ops_captures_dir = _WORKTREE_ROOT / ".ops" / "captures" / "test_multimodal_av_critic_live"
    ops_captures_dir.mkdir(parents=True, exist_ok=True)
    before = ops_captures_dir / "before.png"
    after = ops_captures_dir / "after.png"
    tone = ops_captures_dir / "tone.wav"
    receipt_out = ops_captures_dir / "live_receipt.json"
    try:
        _write_solid_png(before, 16, 16, (12, 34, 56))
        _write_mutated_png(after, 16, 16, (12, 34, 56), (240, 100, 30))
        _write_wav_sine(tone, freq_hz=440.0)

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        spec.register_parser(subparsers)
        args = parser.parse_args(
            [
                "gh-critic",
                "--before-frame",
                str(before),
                "--after-frame",
                str(after),
                "--audio-clip",
                str(tone),
                "--require-audio",
                "--json",
                "--output",
                str(receipt_out),
            ]
        )

        rc = spec.handler(args)
        assert rc == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["verdict"] == "pass"
        assert payload["visual_score"] > 0
        assert payload["audio_score"] > 0
        assert _SHA256_RE.match(payload["receipt_sha256"])
        assert receipt_out.is_file()
        written = json.loads(receipt_out.read_text(encoding="utf-8"))
        assert written["verdict"] == "pass"
        assert written["receipt_sha256"] == payload["receipt_sha256"]
    finally:
        for f in (before, after, tone, receipt_out):
            if f.exists():
                f.unlink()
        try:
            ops_captures_dir.rmdir()
        except OSError:
            pass
