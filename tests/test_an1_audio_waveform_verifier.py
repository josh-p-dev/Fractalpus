"""Behavioral tests for objective audio-waveform RMS/SNR & silence-ratio verifier (#8021)."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import wave
from pathlib import Path

from fractalpus.crucibles.audio_waveform_verifier import (
    SCHEMA_VERSION,
    verify_audio_waveform,
    write_audio_waveform_receipt,
)
from fractalpus.humanizer.podcast_pipeline_verifier import (
    verify_podcast_pipeline,
    write_pipeline_receipt,
)

SOURCE_TEXT = (
    "Release v2.4 shipped AudioMixer with latency cut to 12ms and "
    "throughput raised to 250% across the streaming pipeline."
)

GROUNDED_SCRIPT = (
    "**Maya:** Let us walk through Release v2.4 and how AudioMixer changed runtime latency.\n"
    "**Leo:** AudioMixer dropped latency down to 12ms while lifting throughput to 250%.\n"
    "**Maya:** Listeners hear cleaner transitions without extra memory overhead.\n"
    "**Leo:** That gives creators reliable local synthesis with clear receipts.\n"
)


def _encode_sample(value: float, sampwidth: int) -> bytes:
    clamped = max(-1.0, min(1.0, value))
    if sampwidth == 1:
        u8 = max(0, min(255, round(clamped * 127.0 + 128.0)))
        return bytes([u8])
    if sampwidth == 2:
        i16 = max(-32768, min(32767, round(clamped * 32767.0)))
        return struct.pack("<h", i16)
    if sampwidth == 3:
        i24 = max(-8388608, min(8388607, round(clamped * 8388607.0)))
        return i24.to_bytes(3, byteorder="little", signed=True)
    if sampwidth == 4:
        i32 = max(-2147483648, min(2147483647, round(clamped * 2147483647.0)))
        return struct.pack("<i", i32)
    raise ValueError(f"Unsupported sampwidth: {sampwidth}")


def _write_pcm_wav(
    path: Path,
    *,
    sample_rate: int = 8000,
    channels: int = 1,
    sampwidth: int = 2,
    duration_s: float = 0.25,
    amplitude: float = 0.5,
    frequency_hz: float = 440.0,
) -> Path:
    n_frames = round(sample_rate * duration_s)
    buf = bytearray()
    for i in range(n_frames):
        val = amplitude * math.sin(2.0 * math.pi * frequency_hz * (i / sample_rate))
        frame_bytes = _encode_sample(val, sampwidth)
        for _ in range(channels):
            buf.extend(frame_bytes)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return path


def _write_speech_like_wav(
    path: Path,
    *,
    sample_rate: int = 8000,
    duration_s: float = 0.4,
) -> Path:
    """Write a WAV alternating active tone bursts with quiet background floor."""
    n_frames = round(sample_rate * duration_s)
    buf = bytearray()
    half = n_frames // 2
    for i in range(n_frames):
        if i < half:
            val = 0.5 * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate))
        else:
            val = 0.001 * math.sin(2.0 * math.pi * 120.0 * (i / sample_rate))
        buf.extend(_encode_sample(val, 2))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return path


def test_real_pcm_wav_all_bit_depths_and_multichannel_pass(tmp_path: Path) -> None:
    for sampwidth in (1, 2, 3, 4):
        channels = 2 if sampwidth in (2, 4) else 1
        wav_path = _write_pcm_wav(
            tmp_path / f"tone_{sampwidth * 8}bit.wav",
            sample_rate=8000,
            channels=channels,
            sampwidth=sampwidth,
            duration_s=0.25,
            amplitude=0.5,
        )
        receipt = verify_audio_waveform(wav_path)
        assert receipt["schema_version"] == SCHEMA_VERSION
        assert receipt["ok"] is True
        assert receipt["status"] == "pass"
        assert receipt["verification_level"] == "unit_verified"
        assert receipt["channels"] == channels
        assert receipt["sample_width_bytes"] == sampwidth
        assert receipt["sample_rate"] == 8000
        assert receipt["frame_count"] == 2000
        assert abs(receipt["duration_seconds"] - 0.25) < 0.001
        assert 0.30 < receipt["rms_amplitude"] < 0.40
        assert 0.45 < receipt["peak_amplitude"] < 0.55
        assert receipt["silence_ratio"] == 0.0
        assert receipt["clipping_ratio"] == 0.0
        assert receipt["snr_db"] > 0.0
        assert math.isfinite(receipt["snr_db"])
        assert isinstance(receipt["sha256"], str) and len(receipt["sha256"]) == 64


def test_speech_like_wav_computes_finite_snr_and_silence_ratio(tmp_path: Path) -> None:
    wav_path = _write_speech_like_wav(tmp_path / "speech_like.wav", duration_s=0.4)
    receipt = verify_audio_waveform(wav_path, silence_threshold_dbfs=-50.0)
    assert receipt["ok"] is True
    assert 0.4 <= receipt["silence_ratio"] <= 0.6
    assert receipt["snr_db"] > 20.0
    assert math.isfinite(receipt["snr_db"])


def test_silent_all_zero_wav_fails_closed(tmp_path: Path) -> None:
    wav_path = _write_pcm_wav(tmp_path / "silent.wav", duration_s=0.3, amplitude=0.0)
    receipt = verify_audio_waveform(wav_path)
    assert receipt["ok"] is False
    assert receipt["status"] == "fail"
    assert receipt["silence_ratio"] == 1.0
    assert receipt["rms_amplitude"] == 0.0
    assert receipt["findings"]


def test_truncated_and_sub_minimum_duration_wav_fail_closed(tmp_path: Path) -> None:
    zero_path = _write_pcm_wav(tmp_path / "zero.wav", duration_s=0.0, amplitude=0.5)
    zero_receipt = verify_audio_waveform(zero_path)
    assert zero_receipt["ok"] is False
    assert zero_receipt["status"] == "zero_duration"

    short_path = _write_pcm_wav(tmp_path / "short.wav", duration_s=0.02, amplitude=0.5)
    short_receipt = verify_audio_waveform(short_path, min_duration_seconds=0.1)
    assert short_receipt["ok"] is False
    assert short_receipt["findings"]


def test_corrupt_missing_and_empty_wav_fail_closed(tmp_path: Path) -> None:
    missing_receipt = verify_audio_waveform(tmp_path / "missing.wav")
    assert missing_receipt["ok"] is False
    assert missing_receipt["status"] == "missing_file"

    empty_path = tmp_path / "empty.wav"
    empty_path.write_bytes(b"")
    empty_receipt = verify_audio_waveform(empty_path)
    assert empty_receipt["ok"] is False
    assert empty_receipt["status"] == "empty_file"

    corrupt_path = tmp_path / "corrupt.wav"
    corrupt_path.write_bytes(b"not-a-valid-wav-header-at-all")
    corrupt_receipt = verify_audio_waveform(corrupt_path)
    assert corrupt_receipt["ok"] is False
    assert corrupt_receipt["status"] == "corrupt_wav"


def test_heavily_clipped_wav_fails_closed(tmp_path: Path) -> None:
    wav_path = _write_pcm_wav(tmp_path / "clipped.wav", duration_s=0.25, amplitude=1.0)
    # Force constant full-scale square wave so every sample clips
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(struct.pack("<" + "h" * 2000, *([32767] * 2000)))
    receipt = verify_audio_waveform(wav_path, max_clipping_ratio=0.05)
    assert receipt["ok"] is False
    assert receipt["clipping_ratio"] == 1.0
    assert any("clipping_ratio" in f for f in receipt["findings"])


def test_podcast_pipeline_attaches_waveform_and_enforces_signal(tmp_path: Path) -> None:
    tone_wav = _write_pcm_wav(tmp_path / "tone.wav", duration_s=0.3, amplitude=0.4)
    silent_wav = _write_pcm_wav(tmp_path / "silent.wav", duration_s=0.3, amplitude=0.0)

    pass_res = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[tone_wav],
        tts_provider="kokoro",
        reported_cost_usd=0.0,
        enforce_waveform_signal=True,
    )
    assert pass_res["ok"] is True
    audio_stage = next(s for s in pass_res["stages"] if s["stage_id"] == "audio_artifact")
    waveform = audio_stage["evidence"]["artifacts"][0]["waveform"]
    assert waveform["ok"] is True
    assert waveform["rms_amplitude"] > 0.0
    assert waveform["sha256"] == hashlib.sha256(tone_wav.read_bytes()).hexdigest()

    fail_res = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[silent_wav],
        tts_provider="kokoro",
        reported_cost_usd=0.0,
        enforce_waveform_signal=True,
    )
    assert fail_res["ok"] is False
    assert "audio_artifact" in fail_res["failed_stages"]


def test_atomic_receipt_writes_valid_json(tmp_path: Path) -> None:
    wav_path = _write_pcm_wav(tmp_path / "tone.wav", duration_s=0.25, amplitude=0.4)
    waveform_receipt = verify_audio_waveform(wav_path)
    wf_out = write_audio_waveform_receipt(waveform_receipt, tmp_path / "waveform_receipt.json")
    assert wf_out.is_file()
    loaded_wf = json.loads(wf_out.read_text(encoding="utf-8"))
    assert loaded_wf["schema_version"] == SCHEMA_VERSION
    assert loaded_wf["ok"] is True

    pipe_res = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
        reported_cost_usd=0.0,
        enforce_waveform_signal=True,
    )
    pipe_out = write_pipeline_receipt(pipe_res, tmp_path / "pipeline_receipt.json")
    assert pipe_out.is_file()
    loaded_pipe = json.loads(pipe_out.read_text(encoding="utf-8"))
    assert loaded_pipe["verdict"] == "PASS"
