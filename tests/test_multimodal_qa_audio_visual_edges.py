"""Behavioral edge-case tests for fail-closed audio and visual QA gates."""

from __future__ import annotations

import math
import struct
import wave
import zlib
from pathlib import Path

import pytest

from fractalpus.multimodal_qa.audio_gate import evaluate_audio_qa
from fractalpus.multimodal_qa.visual_gate import (
    evaluate_visual_qa,
    inspect_html_text,
    inspect_png_bytes,
)


def _write_pcm_wav(
    path: Path,
    *,
    sample_rate: int = 16000,
    duration_s: float = 0.5,
    frequency_hz: float = 440.0,
    amplitude: float = 0.3,
) -> Path:
    """Generate a valid mono 16-bit PCM WAV sine tone using stdlib."""
    total_frames = int(sample_rate * duration_s)
    samples = [
        int(max(-32767, min(32767, amplitude * 32767.0 * math.sin(2.0 * math.pi * frequency_hz * i / sample_rate))))
        for i in range(total_frames)
    ]
    raw = struct.pack(f"<{len(samples)}h", *samples)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(raw)
    return path


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_high_contrast_png(width: int = 16, height: int = 16) -> bytes:
    """Build a valid minimal RGB PNG with half black and half white pixels."""
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        color = b"\x00\x00\x00" if y < height // 2 else b"\xff\xff\xff"
        raw_rows.extend(color * width)
    idat_data = zlib.compress(bytes(raw_rows))
    return (
        signature
        + _png_chunk(b"IHDR", ihdr_data)
        + _png_chunk(b"IDAT", idat_data)
        + _png_chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# 1. evaluate_audio_qa
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "threshold_name",
    [
        "min_duration_s",
        "max_duration_s",
        "max_peak_dbfs",
        "max_clipped_ratio",
        "silence_threshold_dbfs",
        "max_silence_gap_s",
        "min_lufs",
        "max_lufs",
    ],
)
@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_audio_qa_non_finite_thresholds_hold(
    tmp_path: Path,
    threshold_name: str,
    bad_value: float,
) -> None:
    wav_path = _write_pcm_wav(tmp_path / "tone.wav")
    result = evaluate_audio_qa(
        wav_path,
        prefer_ffmpeg=False,
        prefer_native=False,
        **{threshold_name: bad_value},
    )
    assert result.status == "HOLD"
    assert result.decision == "hold"
    assert any(issue.startswith(f"invalid_threshold:{threshold_name}") for issue in result.issues)


def test_audio_qa_inverted_and_out_of_range_thresholds_hold(tmp_path: Path) -> None:
    wav_path = _write_pcm_wav(tmp_path / "tone.wav")

    res_lufs = evaluate_audio_qa(
        wav_path,
        min_lufs=-5.0,
        max_lufs=-20.0,
        prefer_ffmpeg=False,
        prefer_native=False,
    )
    assert res_lufs.status == "HOLD"
    assert res_lufs.decision == "hold"

    res_dur = evaluate_audio_qa(
        wav_path,
        min_duration_s=2.0,
        max_duration_s=0.5,
        prefer_ffmpeg=False,
        prefer_native=False,
    )
    assert res_dur.status == "HOLD"
    assert res_dur.decision == "hold"

    res_clip = evaluate_audio_qa(
        wav_path,
        max_clipped_ratio=1.5,
        prefer_ffmpeg=False,
        prefer_native=False,
    )
    assert res_clip.status == "HOLD"
    assert res_clip.decision == "hold"


def test_audio_qa_empty_wav_file_holds(tmp_path: Path) -> None:
    empty_wav = tmp_path / "empty.wav"
    empty_wav.write_bytes(b"")
    result = evaluate_audio_qa(empty_wav, prefer_ffmpeg=False, prefer_native=False)
    assert result.status == "HOLD"
    assert result.decision == "hold"
    assert "empty_audio_file" in result.issues


def test_audio_qa_corrupt_wav_file_holds(tmp_path: Path) -> None:
    corrupt_wav = tmp_path / "corrupt.wav"
    corrupt_wav.write_bytes(b"RIFF\x10\x00\x00\x00WAVEfmt truncated")
    result = evaluate_audio_qa(corrupt_wav, prefer_ffmpeg=False, prefer_native=False)
    assert result.status == "HOLD"
    assert result.decision == "hold"


def test_audio_qa_valid_pcm_wav_passes(tmp_path: Path) -> None:
    wav_path = _write_pcm_wav(tmp_path / "valid_tone.wav", duration_s=0.5, amplitude=0.3)
    result = evaluate_audio_qa(wav_path, prefer_ffmpeg=False, prefer_native=False)
    assert result.status == "PASS"
    assert result.decision == "act"


# ---------------------------------------------------------------------------
# 2. inspect_png_bytes
# ---------------------------------------------------------------------------


def test_inspect_png_empty_bytes_fails() -> None:
    result = inspect_png_bytes(b"")
    assert result["ok"] is False
    assert "invalid_png_signature" in result["issues"]


def test_inspect_png_truncated_or_corrupt_header_fails() -> None:
    result = inspect_png_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01")
    assert result["ok"] is False


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_inspect_png_non_finite_thresholds_fail(bad_value: float) -> None:
    png_bytes = _make_high_contrast_png()

    res_contrast = inspect_png_bytes(png_bytes, min_contrast_ratio=bad_value)
    assert res_contrast["ok"] is False
    assert "invalid_visual_threshold" in res_contrast["issues"]

    res_variance = inspect_png_bytes(png_bytes, min_variance=bad_value)
    assert res_variance["ok"] is False
    assert "invalid_visual_threshold" in res_variance["issues"]


def test_inspect_png_valid_16x16_high_contrast_passes() -> None:
    png_bytes = _make_high_contrast_png(16, 16)
    result = inspect_png_bytes(png_bytes)
    assert result["ok"] is True


# ---------------------------------------------------------------------------
# 3. inspect_html_text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("html_text", ["", "   \n\t  "])
def test_inspect_html_empty_or_whitespace_fails(html_text: str) -> None:
    result = inspect_html_text(html_text)
    assert result["ok"] is False
    assert result["is_blank"] is True
    assert "empty_visible_body" in result["issues"]


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_inspect_html_non_finite_contrast_threshold_fails(bad_value: float) -> None:
    html_text = "<html><body><p>Hello world</p></body></html>"
    result = inspect_html_text(html_text, min_contrast_ratio=bad_value)
    assert result["ok"] is False
    assert "invalid_contrast_threshold" in result["issues"]


# ---------------------------------------------------------------------------
# 4. evaluate_visual_qa
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filename", ["empty.png", "empty.html"])
def test_evaluate_visual_qa_empty_asset_file_fails(tmp_path: Path, filename: str) -> None:
    asset = tmp_path / filename
    asset.write_bytes(b"")
    result = evaluate_visual_qa(asset)
    assert result.status == "FAIL"
    assert result.decision == "hold"
    assert "empty_asset_file" in result.issues


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_evaluate_visual_qa_non_finite_jev_threshold_holds(
    tmp_path: Path,
    bad_value: float,
) -> None:
    asset = tmp_path / "valid.png"
    asset.write_bytes(_make_high_contrast_png(16, 16))
    result = evaluate_visual_qa(
        asset,
        enable_jev=True,
        jev_confidence_threshold=bad_value,
    )
    assert result.status == "HOLD"
    assert "invalid_jev_confidence_threshold" in result.issues
