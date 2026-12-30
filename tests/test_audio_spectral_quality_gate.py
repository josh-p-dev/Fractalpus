"""Behavioral and live-entrypoint tests for Ghost Hands audio spectral quality gate."""

from __future__ import annotations

import json
import math
import random
import struct
import sys
import wave
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, gh_audio_gate_cmd
from fractalpus.ghost_hands.audio_quality_gate import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    RECEIPT_SCHEMA,
    AudioCaptureProvenance,
    AudioGateThresholds,
    AudioMetrics,
    AudioQualityReceipt,
    evaluate_directory,
    evaluate_wav_file,
    format_quality_report,
)


def _clamp(value: float) -> float:
    return max(-1.0, min(1.0, value))


def _encode_sample(sample: float, sample_width: int) -> bytes:
    x = _clamp(sample)
    if sample_width == 1:
        # 8-bit PCM is unsigned [0, 255]
        return struct.pack("<B", round((x + 1.0) * 127.5))
    if sample_width == 2:
        return struct.pack("<h", round(x * 32767.0))
    if sample_width == 3:
        # 24-bit signed little-endian
        val = round(x * 8388607.0)
        val = max(-8388608, min(8388607, val))
        return val.to_bytes(3, byteorder="little", signed=True)
    if sample_width == 4:
        return struct.pack("<i", round(x * 2147483647.0))
    raise ValueError(f"Unsupported sample_width: {sample_width}")


def _write_pcm_wav(
    path: Path,
    *,
    sample_rate: int = 8000,
    channels: int = 2,
    sample_width: int = 2,
    frames: list[tuple[float, ...]],
) -> Path:
    raw = bytearray()
    for frame in frames:
        for ch_sample in frame:
            raw.extend(_encode_sample(ch_sample, sample_width))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(raw))
    return path


def _harmonic_sample(t: float, duration: float, phase_offset: float = 0.0) -> float:
    # Gentle fade-in / fade-out envelope with musical harmonics (220/440/660/880 Hz)
    fade = min(1.0, t / 0.02, (duration - t) / 0.02)
    env = 0.5 + 0.3 * math.sin(2.0 * math.pi * 2.0 * t)
    sig = (
        0.45 * math.sin(2.0 * math.pi * 220.0 * t + phase_offset)
        + 0.25 * math.sin(2.0 * math.pi * 440.0 * t + phase_offset)
        + 0.15 * math.sin(2.0 * math.pi * 660.0 * t + phase_offset)
        + 0.10 * math.sin(2.0 * math.pi * 880.0 * t + phase_offset)
    )
    return 0.6 * env * max(0.0, fade) * sig


def _make_clean_harmonic_wav(
    path: Path,
    *,
    duration: float = 0.4,
    sample_rate: int = 8000,
    channels: int = 2,
    sample_width: int = 2,
) -> Path:
    n = int(duration * sample_rate)
    frames: list[tuple[float, ...]] = []
    for i in range(n):
        t = i / sample_rate
        left = _harmonic_sample(t, duration, phase_offset=0.0)
        if channels == 1:
            frames.append((left,))
        else:
            right = _harmonic_sample(t, duration, phase_offset=0.15)
            frames.append((left, right))
    return _write_pcm_wav(
        path,
        sample_rate=sample_rate,
        channels=channels,
        sample_width=sample_width,
        frames=frames,
    )


def test_clean_harmonic_stereo_passes(tmp_path: Path) -> None:
    wav_path = _make_clean_harmonic_wav(tmp_path / "clean_orchestral.wav")
    receipt = evaluate_wav_file(wav_path)
    assert isinstance(receipt, AudioQualityReceipt)
    assert receipt.schema == RECEIPT_SCHEMA
    assert receipt.passed is True
    assert receipt.verdict == "PASS"
    assert receipt.failure_reasons == []
    assert isinstance(receipt.metrics, AudioMetrics)
    assert receipt.metrics.channels == 2
    assert receipt.metrics.bit_depth == 16
    assert receipt.metrics.duration_seconds > 0.3
    assert 0.0 <= receipt.metrics.composite_score <= 1.0


def test_pure_silence_fails_closed(tmp_path: Path) -> None:
    n = int(0.3 * 8000)
    wav_path = _write_pcm_wav(tmp_path / "silence.wav", frames=[(0.0, 0.0)] * n)
    receipt = evaluate_wav_file(wav_path)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "SILENCE_DEAD_TRACK" in receipt.failure_reasons


def test_hard_clipped_signal_fails_closed(tmp_path: Path) -> None:
    sr = 8000
    duration = 0.3
    n = int(duration * sr)
    frames = []
    for i in range(n):
        t = i / sr
        val = _clamp(5.0 * math.sin(2.0 * math.pi * 220.0 * t))
        frames.append((val, val))
    wav_path = _write_pcm_wav(tmp_path / "clipped.wav", sample_rate=sr, frames=frames)
    receipt = evaluate_wav_file(wav_path)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "HARD_CLIPPING" in receipt.failure_reasons


def test_white_noise_garbled_spectrum_fails_closed(tmp_path: Path) -> None:
    rng = random.Random(42)
    n = int(0.4 * 8000)
    frames = [(rng.uniform(-0.5, 0.5), rng.uniform(-0.5, 0.5)) for _ in range(n)]
    wav_path = _write_pcm_wav(tmp_path / "noise.wav", frames=frames)
    receipt = evaluate_wav_file(wav_path)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "GARBLED_NOISE_SPECTRUM" in receipt.failure_reasons


def test_dead_right_channel_fails_closed(tmp_path: Path) -> None:
    sr = 8000
    duration = 0.35
    n = int(duration * sr)
    frames = [(_harmonic_sample(i / sr, duration), 0.0) for i in range(n)]
    wav_path = _write_pcm_wav(tmp_path / "dead_right.wav", sample_rate=sr, frames=frames)
    receipt = evaluate_wav_file(wav_path)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "DEAD_STEREO_CHANNEL" in receipt.failure_reasons


def test_phase_inverted_stereo_fails_closed(tmp_path: Path) -> None:
    sr = 8000
    duration = 0.35
    n = int(duration * sr)
    frames = []
    for i in range(n):
        left = _harmonic_sample(i / sr, duration)
        frames.append((left, -left))
    wav_path = _write_pcm_wav(tmp_path / "phase_inverted.wav", sample_rate=sr, frames=frames)
    receipt = evaluate_wav_file(wav_path)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "PHASE_INVERTED_STEREO" in receipt.failure_reasons


def test_dc_offset_excessive_fails_closed(tmp_path: Path) -> None:
    sr = 8000
    duration = 0.35
    n = int(duration * sr)
    frames = []
    for i in range(n):
        s = _clamp(_harmonic_sample(i / sr, duration) + 0.35)
        frames.append((s, s))
    wav_path = _write_pcm_wav(tmp_path / "dc_offset.wav", sample_rate=sr, frames=frames)
    receipt = evaluate_wav_file(wav_path)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "DC_OFFSET_EXCESSIVE" in receipt.failure_reasons


@pytest.mark.parametrize("sample_width,bit_depth", [(1, 8), (2, 16), (3, 24), (4, 32)])
@pytest.mark.parametrize("channels", [1, 2])
def test_multi_bit_depth_mono_and_stereo_pass(
    tmp_path: Path, sample_width: int, bit_depth: int, channels: int
) -> None:
    wav_path = _make_clean_harmonic_wav(
        tmp_path / f"clean_{bit_depth}bit_{channels}ch.wav",
        duration=0.35,
        sample_rate=8000,
        channels=channels,
        sample_width=sample_width,
    )
    receipt = evaluate_wav_file(wav_path)
    assert receipt.passed is True, f"Failed for {bit_depth}b/{channels}ch: {receipt.failure_reasons}"
    assert receipt.metrics is not None
    assert receipt.metrics.bit_depth == bit_depth
    assert receipt.metrics.channels == channels


def test_missing_and_corrupt_wav_fail_closed(tmp_path: Path) -> None:
    missing = evaluate_wav_file(tmp_path / "does_not_exist.wav")
    assert missing.passed is False
    assert missing.verdict == "FAIL_CLOSED"
    assert "INVALID_OR_CORRUPT_WAV" in missing.failure_reasons

    corrupt_path = tmp_path / "corrupt.wav"
    corrupt_path.write_bytes(b"NOT_A_VALID_RIFF_WAVE_FILE")
    corrupt = evaluate_wav_file(corrupt_path)
    assert corrupt.passed is False
    assert corrupt.verdict == "FAIL_CLOSED"
    assert "INVALID_OR_CORRUPT_WAV" in corrupt.failure_reasons


def test_json_receipt_privacy_and_provenance(tmp_path: Path) -> None:
    wav_path = _make_clean_harmonic_wav(tmp_path / "provenance.wav")
    prov = AudioCaptureProvenance(
        process_name="reaper.exe",
        pid=12345,
        session_id="sess-audio-01",
        capture_backend="wasapi_loopback_readonly",
        captured_utc="2026-12-30T12:00:00Z",
        source_window_title="Test Session",
    )
    receipt = evaluate_wav_file(wav_path, thresholds=AudioGateThresholds(), provenance=prov)
    payload = receipt.to_dict()
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    assert decoded["provenance"]["process_name"] == "reaper.exe"
    assert decoded["provenance"]["pid"] == 12345
    assert decoded["provenance"]["session_id"] == "sess-audio-01"
    assert "raw_audio" not in decoded
    assert "frames" not in decoded
    assert "samples" not in decoded


def test_evaluate_directory_and_format_quality_report(tmp_path: Path) -> None:
    good = _make_clean_harmonic_wav(tmp_path / "a_good.wav")
    bad = _write_pcm_wav(tmp_path / "b_bad.wav", frames=[(0.0, 0.0)] * 2400)
    assert good.exists() and bad.exists()

    summary = evaluate_directory(tmp_path)
    assert isinstance(summary, dict)
    assert json.dumps(summary)

    receipts = [evaluate_wav_file(good), evaluate_wav_file(bad)]
    report = format_quality_report(receipts)
    assert isinstance(report, dict)
    encoded = json.dumps(report)
    assert "a_good.wav" in encoded
    assert "b_bad.wav" in encoded


def test_cli_discovery_and_subcommands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    discovered = discover_commands()
    names = {spec.name for spec in discovered} if not isinstance(discovered, dict) else set(discovered.keys())
    assert "gh-audio-gate" in names
    assert gh_audio_gate_cmd.COMMAND_SPEC.name == "gh-audio-gate"

    good = _make_clean_harmonic_wav(tmp_path / "cli_good.wav")
    bad = _write_pcm_wav(tmp_path / "cli_bad.wav", frames=[(0.0, 0.0)] * 2400)

    def _run_cli(argv: list[str]) -> tuple[int, dict[str, object]]:
        import argparse

        parser = argparse.ArgumentParser(prog="fractalpus")
        sub = parser.add_subparsers(dest="command")
        gh_audio_gate_cmd.COMMAND_SPEC.register_parser(sub)
        args = parser.parse_args([gh_audio_gate_cmd.COMMAND_SPEC.name, *argv])
        rc = gh_audio_gate_cmd.COMMAND_SPEC.handler(args)
        out = capsys.readouterr().out.strip()
        return rc, json.loads(out)

    rc_good, data_good = _run_cli(["check", str(good), "--json", "--process-name", "daw.exe"])
    assert rc_good == 0
    assert data_good["passed"] is True

    rc_bad, data_bad = _run_cli(["check", str(bad), "--json"])
    assert rc_bad == AUDIO_QUALITY_GATE_EXIT_CODE
    assert AUDIO_QUALITY_GATE_EXIT_CODE == 3
    assert data_bad["passed"] is False

    rc_batch, _ = _run_cli(["batch", str(tmp_path), "--json"])
    assert rc_batch == AUDIO_QUALITY_GATE_EXIT_CODE

    rc_report, _ = _run_cli(["report", str(good), "--json"])
    assert rc_report == 0

    assert sys.version_info >= (3, 10)
