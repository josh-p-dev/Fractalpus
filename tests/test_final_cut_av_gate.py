"""Behavioral tests for the Unified Final Cut Audio-Video & Purity Gate."""

from __future__ import annotations

import argparse
import copy
import json
import math
import struct
import subprocess
import sys
import wave
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.ghost_hands.crucibles.final_cut_av_gate import (
    EXIT_CODE_AV_FAILURE,
    EXIT_CODE_PASS,
    EXIT_CODE_PURITY_FAILURE,
    FinalCutAVConfig,
    FinalCutAVGate,
    FinalCutAVVerdict,
    PurityReceiptChain,
    evaluate_final_cut,
)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_rgb_png(width: int, height: int, rgb_rows: list[bytes]) -> bytes:
    """Build a valid 8-bit RGB PNG using only stdlib struct + zlib."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rgb_rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw, level=6))
        + _png_chunk(b"IEND", b"")
    )


def _make_gradient_frame(frame_idx: int, width: int = 32, height: int = 24) -> bytes:
    """Generate a distinct, moving, high-contrast RGB frame."""
    shift = (frame_idx * 17) % 256
    rows: list[bytes] = []
    for y in range(height):
        row = bytearray(width * 3)
        for x in range(width):
            bar = 180 if ((x + frame_idx * 3) % 12) < 6 else 40
            r = (x * 7 + shift) % 256
            g = (y * 9 + bar) % 256
            b = ((x + y) * 5 + frame_idx * 23) % 256
            offset = x * 3
            row[offset] = r
            row[offset + 1] = g
            row[offset + 2] = b
        rows.append(bytes(row))
    return _make_rgb_png(width, height, rows)


def _make_solid_frame(r: int, g: int, b: int, width: int = 32, height: int = 24) -> bytes:
    pixel = bytes((r, g, b))
    row = pixel * width
    return _make_rgb_png(width, height, [row] * height)


def _write_moving_sequence(frames_dir: Path, frame_count: int = 12) -> Path:
    frames_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(frame_count):
        (frames_dir / f"frame_{idx:04d}.png").write_bytes(_make_gradient_frame(idx))
    return frames_dir


def _write_solid_sequence(frames_dir: Path, rgb: tuple[int, int, int], frame_count: int = 12) -> Path:
    frames_dir.mkdir(parents=True, exist_ok=True)
    frame_bytes = _make_solid_frame(*rgb)
    for idx in range(frame_count):
        (frames_dir / f"frame_{idx:04d}.png").write_bytes(frame_bytes)
    return frames_dir


def _write_wav(
    wav_path: Path,
    samples: list[int],
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> Path:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    packed = struct.pack(f"<{len(samples)}h", *samples)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(packed)
    return wav_path


def _healthy_wav_samples(duration_s: float = 1.0, sample_rate: int = 16000) -> list[int]:
    """Multi-harmonic modulated waveform with healthy RMS, peak, crest factor, zero clipping."""
    n = round(duration_s * sample_rate)
    samples: list[int] = []
    for i in range(n):
        t = i / sample_rate
        envelope = 0.55 + 0.35 * math.sin(2.0 * math.pi * 2.5 * t)
        signal = (
            0.60 * math.sin(2.0 * math.pi * 220.0 * t)
            + 0.25 * math.sin(2.0 * math.pi * 440.0 * t)
            + 0.15 * math.sin(2.0 * math.pi * 660.0 * t)
        )
        value = round(envelope * signal * 16000.0)
        samples.append(max(-32767, min(32767, value)))
    return samples


def _clipped_wav_samples(duration_s: float = 1.0, sample_rate: int = 16000) -> list[int]:
    """Overdriven waveform with significant hard clipping (> 0.5% clipped samples)."""
    n = round(duration_s * sample_rate)
    samples: list[int] = []
    for i in range(n):
        t = i / sample_rate
        raw = math.sin(2.0 * math.pi * 300.0 * t) * 80000.0
        samples.append(max(-32768, min(32767, round(raw))))
    return samples


def _build_valid_purity_chain() -> PurityReceiptChain:
    chain = PurityReceiptChain()
    chain.append(
        app_id="generic_app",
        purity_result={"passed": True, "input_backend": "win32_sendinput"},
    )
    return chain


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _assert_no_absolute_paths(payload: dict[str, Any], root: Path) -> None:
    serialized = json.dumps(payload)
    assert str(root) not in serialized
    assert root.as_posix() not in serialized
    assert str(root.parent) not in serialized


def test_healthy_synced_av_and_valid_purity_passes(tmp_path: Path) -> None:
    frames_dir = _write_moving_sequence(tmp_path / "frames", frame_count=12)
    wav_path = _write_wav(tmp_path / "audio.wav", _healthy_wav_samples(1.0))
    chain = _build_valid_purity_chain()

    verdict = evaluate_final_cut(
        frames_dir,
        wav_path,
        chain,
        fps=12.0,
        max_drift_ms=100.0,
        verification_tier="unit_verified",
    )
    assert isinstance(verdict, FinalCutAVVerdict)
    assert verdict.passed is True
    assert verdict.verdict == "PASS"
    assert verdict.exit_code == EXIT_CODE_PASS
    assert verdict.verification_tier == "unit_verified"
    assert verdict.measured_av_drift_ms is not None
    assert verdict.measured_av_drift_ms < 5.0
    assert verdict.failure_reasons == []

    data = verdict.to_dict()
    assert data["passed"] is True
    assert data["verdict"] == "PASS"
    assert data["exit_code"] == 0
    assert data["spectral_metrics"]["clipped_sample_ratio"] == 0.0
    assert data["spectral_metrics"]["silence_ratio"] < 0.5
    assert data["spectral_metrics"]["rms_dbfs"] > -40.0
    assert data["spectral_metrics"]["crest_factor_db"] > 0.0
    assert data["visual_summary"]["frame_count"] == 12
    assert data["visual_summary"]["black_frame_ratio"] == 0.0
    assert data["visual_summary"]["frozen_frame_ratio"] == 0.0
    assert data["visual_summary"]["motion_continuity_score"] > 0.0
    assert data["purity_summary"]["valid"] is True
    assert data["purity_summary"]["entry_count"] >= 1
    head_sha = data["purity_summary"]["head_sha256"]
    assert isinstance(head_sha, str) and len(head_sha) == 64
    _assert_no_absolute_paths(data, tmp_path)

    live_verdict = FinalCutAVGate(FinalCutAVConfig(max_drift_ms=100.0)).evaluate(
        video_path=frames_dir,
        audio_path=wav_path,
        purity_receipt=chain,
        fps=12.0,
        verification_tier="live_verified",
    )
    assert live_verdict.passed is True
    assert live_verdict.verification_tier == "live_verified"


def test_av_drift_exceeding_tolerance_fails_exit_2(tmp_path: Path) -> None:
    frames_dir = _write_moving_sequence(tmp_path / "frames_drift", frame_count=12)
    wav_path = _write_wav(tmp_path / "audio_long.wav", _healthy_wav_samples(1.5))
    chain = _build_valid_purity_chain()

    verdict = evaluate_final_cut(
        frames_dir,
        wav_path,
        chain,
        fps=12.0,
        max_drift_ms=100.0,
    )
    assert verdict.passed is False
    assert verdict.verdict == "FAIL_CLOSED"
    assert verdict.exit_code == EXIT_CODE_AV_FAILURE
    assert verdict.av_sync.passed is False
    assert verdict.measured_av_drift_ms is not None
    assert verdict.measured_av_drift_ms >= 400.0
    assert verdict.purity_receipt.passed is True


def test_all_silent_wav_fails_exit_2(tmp_path: Path) -> None:
    frames_dir = _write_moving_sequence(tmp_path / "frames_silent", frame_count=12)
    wav_path = _write_wav(tmp_path / "silent.wav", [0] * 16000)
    chain = _build_valid_purity_chain()

    verdict = evaluate_final_cut(frames_dir, wav_path, chain, fps=12.0)
    assert verdict.passed is False
    assert verdict.exit_code == EXIT_CODE_AV_FAILURE
    assert verdict.spectral_audio.passed is False


def test_hard_clipped_wav_fails_exit_2(tmp_path: Path) -> None:
    frames_dir = _write_moving_sequence(tmp_path / "frames_clip", frame_count=12)
    wav_path = _write_wav(tmp_path / "clipped.wav", _clipped_wav_samples(1.0))
    chain = _build_valid_purity_chain()

    verdict = evaluate_final_cut(frames_dir, wav_path, chain, fps=12.0)
    assert verdict.passed is False
    assert verdict.exit_code == EXIT_CODE_AV_FAILURE
    assert verdict.spectral_audio.passed is False
    assert verdict.spectral_metrics["clipped_sample_ratio"] > 0.005


def test_blank_and_frozen_video_sequences_fail_exit_2(tmp_path: Path) -> None:
    wav_path = _write_wav(tmp_path / "audio_ok.wav", _healthy_wav_samples(1.0))
    chain = _build_valid_purity_chain()

    blank_dir = _write_solid_sequence(tmp_path / "blank_frames", (0, 0, 0), frame_count=12)
    blank_verdict = evaluate_final_cut(blank_dir, wav_path, chain, fps=12.0)
    assert blank_verdict.passed is False
    assert blank_verdict.exit_code == EXIT_CODE_AV_FAILURE
    assert blank_verdict.visual_coherence.passed is False

    frozen_dir = _write_solid_sequence(tmp_path / "frozen_frames", (80, 140, 200), frame_count=12)
    frozen_verdict = evaluate_final_cut(frozen_dir, wav_path, chain, fps=12.0)
    assert frozen_verdict.passed is False
    assert frozen_verdict.exit_code == EXIT_CODE_AV_FAILURE
    assert frozen_verdict.visual_coherence.passed is False


def test_tampered_and_shortcut_purity_receipts_fail_exit_3(tmp_path: Path) -> None:
    frames_dir = _write_moving_sequence(tmp_path / "frames_purity", frame_count=12)
    wav_path = _write_wav(tmp_path / "audio_purity.wav", _healthy_wav_samples(1.0))
    valid_dict = _build_valid_purity_chain().to_dict()

    tampered = copy.deepcopy(valid_dict)
    tampered["entries"][0]["action_kind"] = "tampered_action"
    tampered_verdict = evaluate_final_cut(frames_dir, wav_path, tampered, fps=12.0)
    assert tampered_verdict.passed is False
    assert tampered_verdict.exit_code == EXIT_CODE_PURITY_FAILURE
    assert tampered_verdict.purity_receipt.passed is False
    assert tampered_verdict.purity_summary["valid"] is False

    shortcut = copy.deepcopy(valid_dict)
    shortcut["entries"][0]["app_id"] = "blender --background --python render.py"
    shortcut_verdict = evaluate_final_cut(frames_dir, wav_path, shortcut, fps=12.0)
    assert shortcut_verdict.passed is False
    assert shortcut_verdict.exit_code == EXIT_CODE_PURITY_FAILURE
    assert shortcut_verdict.purity_receipt.passed is False
    assert shortcut_verdict.purity_summary["valid"] is False


@pytest.mark.parametrize("case", ["pass", "av_fail", "purity_fail"])
def test_cli_gh_final_cut_gate_exit_codes_and_json(tmp_path: Path, case: str) -> None:
    frames_dir = _write_moving_sequence(tmp_path / f"frames_{case}", frame_count=12)
    audio_dur = 1.5 if case == "av_fail" else 1.0
    wav_path = _write_wav(tmp_path / f"audio_{case}.wav", _healthy_wav_samples(audio_dur))

    receipt_data = _build_valid_purity_chain().to_dict()
    if case == "purity_fail":
        receipt_data["entries"][0]["app_id"] = "fluidsynth"
    receipt_path = _write_json(tmp_path / f"receipt_{case}.json", receipt_data)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "gh-final-cut-gate",
            "check",
            str(frames_dir),
            "--audio",
            str(wav_path),
            "--purity-receipt",
            str(receipt_path),
            "--fps",
            "12.0",
            "--max-drift-ms",
            "100.0",
            "--verification-tier",
            "unit_verified",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
    )

    expected_code = {
        "pass": EXIT_CODE_PASS,
        "av_fail": EXIT_CODE_AV_FAILURE,
        "purity_fail": EXIT_CODE_PURITY_FAILURE,
    }[case]
    assert proc.returncode == expected_code, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["exit_code"] == expected_code
    assert payload["passed"] is (case == "pass")
    _assert_no_absolute_paths(payload, tmp_path)


@pytest.mark.parametrize("case", ["pass", "av_fail", "purity_fail"])
def test_command_spec_live_entrypoint_exit_codes_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    spec = get_command_spec("gh-final-cut-gate")
    assert spec is not None
    assert spec.name == "gh-final-cut-gate"

    frames_dir = _write_moving_sequence(tmp_path / f"spec_frames_{case}", frame_count=12)
    audio_dur = 1.5 if case == "av_fail" else 1.0
    wav_path = _write_wav(tmp_path / f"spec_audio_{case}.wav", _healthy_wav_samples(audio_dur))

    receipt_data = _build_valid_purity_chain().to_dict()
    if case == "purity_fail":
        receipt_data["entries"][0]["app_id"] = "fluidsynth"
    receipt_path = _write_json(tmp_path / f"spec_receipt_{case}.json", receipt_data)

    root_parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = root_parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    args = root_parser.parse_args(
        [
            "gh-final-cut-gate",
            "check",
            str(frames_dir),
            "--audio",
            str(wav_path),
            "--purity-receipt",
            str(receipt_path),
            "--fps",
            "12.0",
            "--max-drift-ms",
            "100.0",
            "--verification-tier",
            "unit_verified",
            "--json",
        ]
    )
    rc = args.func(args)
    captured = capsys.readouterr()

    expected_code = {
        "pass": EXIT_CODE_PASS,
        "av_fail": EXIT_CODE_AV_FAILURE,
        "purity_fail": EXIT_CODE_PURITY_FAILURE,
    }[case]
    assert rc == expected_code, f"stdout={captured.out}\nstderr={captured.err}"
    payload = json.loads(captured.out)
    assert payload["exit_code"] == expected_code
    assert payload["passed"] is (case == "pass")
    _assert_no_absolute_paths(payload, tmp_path)
