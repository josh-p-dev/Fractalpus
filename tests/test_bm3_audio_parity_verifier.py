"""Tests for fractalpus.multimodal_qa.audio_parity_verifier and audio_gate wiring."""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path

import pytest

from fractalpus.multimodal_qa.audio_gate import evaluate_audio_qa
from fractalpus.multimodal_qa.audio_parity_verifier import (
    verify_audio_parity,
    write_audio_parity_receipt,
)


def _write_pcm16_wav(
    path: Path,
    *,
    sample_rate: int = 44100,
    duration_s: float = 0.5,
    amplitude: float = 0.25,
    frequency_hz: float = 440.0,
    channels: int = 1,
) -> Path:
    n_frames = round(sample_rate * duration_s)
    frames = bytearray()
    for i in range(n_frames):
        sample = amplitude * math.sin(2.0 * math.pi * frequency_hz * (i / float(sample_rate)))
        clamped = max(-1.0, min(1.0, sample))
        pcm = round(clamped * 32767.0)
        packed = struct.pack("<h", pcm)
        for _ in range(channels):
            frames.extend(packed)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _write_clipped_wav(path: Path, *, sample_rate: int = 44100, duration_s: float = 0.5) -> Path:
    n_frames = round(sample_rate * duration_s)
    frames = bytearray()
    for i in range(n_frames):
        val = 32767 if (i % 2 == 0) else -32768
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def test_clean_wav_passes_and_emits_unit_verified(tmp_path: Path) -> None:
    wav_path = _write_pcm16_wav(tmp_path / "clean.wav", sample_rate=44100, amplitude=0.25)
    receipt = verify_audio_parity(wav_path, expected_sample_rate=44100)

    assert receipt.ok is True
    assert receipt.status == "PASS"
    assert receipt.decision == "act"
    assert receipt.verification_mode == "unit"
    assert receipt.verification_status == "unit_verified"
    assert receipt.sample_rate == 44100
    assert receipt.expected_sample_rate == 44100
    assert receipt.all_silent is False
    assert receipt.issues == ()


def test_live_mode_honest_promotion(tmp_path: Path) -> None:
    wav_path = _write_pcm16_wav(tmp_path / "live.wav", sample_rate=48000, amplitude=0.25)

    unconfirmed = verify_audio_parity(
        wav_path,
        expected_sample_rate=48000,
        verification_mode="live",
        live_source_confirmed=False,
    )
    assert unconfirmed.ok is True
    assert unconfirmed.verification_mode == "live"
    assert unconfirmed.verification_status == "unit_verified"

    confirmed = verify_audio_parity(
        wav_path,
        expected_sample_rate=48000,
        verification_mode="live",
        live_source_confirmed=True,
    )
    assert confirmed.ok is True
    assert confirmed.verification_mode == "live"
    assert confirmed.verification_status == "live_verified"


def test_sample_rate_mismatch_fails_expected_and_reference(tmp_path: Path) -> None:
    wav_44k = _write_pcm16_wav(tmp_path / "a_44k.wav", sample_rate=44100, amplitude=0.25)
    ref_48k = _write_pcm16_wav(tmp_path / "ref_48k.wav", sample_rate=48000, amplitude=0.25)

    res_expected = verify_audio_parity(wav_44k, expected_sample_rate=48000)
    assert res_expected.ok is False
    assert res_expected.status == "FAIL"
    assert res_expected.verification_status == "failed"
    assert any("sample_rate_mismatch" in i for i in res_expected.issues)

    res_ref = verify_audio_parity(wav_44k, reference_path=ref_48k)
    assert res_ref.ok is False
    assert res_ref.status == "FAIL"
    assert res_ref.verification_status == "failed"
    assert any("reference_sample_rate_mismatch" in i for i in res_ref.issues)


def test_clipping_and_peak_violation_fails(tmp_path: Path) -> None:
    clipped = _write_clipped_wav(tmp_path / "clipped.wav", sample_rate=44100)
    receipt = verify_audio_parity(clipped, expected_sample_rate=44100)

    assert receipt.ok is False
    assert receipt.status == "FAIL"
    assert receipt.verification_status == "failed"
    assert any("peak_dbfs_exceeded" in i for i in receipt.issues)
    assert any("clipping_ratio_exceeded" in i for i in receipt.issues)


def test_silent_and_low_energy_envelope_fails(tmp_path: Path) -> None:
    silent = _write_pcm16_wav(tmp_path / "silent.wav", sample_rate=44100, amplitude=0.0)
    res_silent = verify_audio_parity(silent, expected_sample_rate=44100)
    assert res_silent.ok is False
    assert res_silent.status == "FAIL"
    assert res_silent.all_silent is True
    assert "audio_all_silent" in res_silent.issues

    low_energy = _write_pcm16_wav(tmp_path / "quiet.wav", sample_rate=44100, amplitude=0.005)
    res_low = verify_audio_parity(low_energy, expected_sample_rate=44100, min_rms_dbfs=-36.0)
    assert res_low.ok is False
    assert res_low.status == "FAIL"
    assert any("rms_below_minimum" in i for i in res_low.issues)


def test_atomic_receipt_persistence(tmp_path: Path) -> None:
    wav_path = _write_pcm16_wav(tmp_path / "persist.wav", sample_rate=44100, amplitude=0.25)
    receipt_path = tmp_path / "receipts" / "audio_parity.json"
    receipt = verify_audio_parity(
        wav_path,
        expected_sample_rate=44100,
        receipt_path=receipt_path,
    )

    assert receipt_path.is_file()
    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert loaded == receipt.to_dict()
    assert loaded["schema_version"] == "1.0"
    assert loaded["verification_status"] == "unit_verified"

    other_path = tmp_path / "receipts" / "audio_parity_copy.json"
    written = write_audio_parity_receipt(receipt, other_path)
    assert written == other_path
    assert json.loads(other_path.read_text(encoding="utf-8")) == receipt.to_dict()


def test_evaluate_audio_qa_wiring(tmp_path: Path) -> None:
    clean_wav = _write_pcm16_wav(tmp_path / "gate_clean.wav", sample_rate=44100, duration_s=0.6, amplitude=0.25)
    clean_res = evaluate_audio_qa(
        clean_wav,
        prefer_ffmpeg=False,
        prefer_native=False,
        expected_sample_rate=44100,
    )
    assert "audio_parity" in clean_res.checks
    assert clean_res.checks["audio_parity"]["ok"] is True
    assert clean_res.checks["audio_parity"]["verification_status"] == "unit_verified"
    assert clean_res.status == "PASS"

    mismatch_res = evaluate_audio_qa(
        clean_wav,
        prefer_ffmpeg=False,
        prefer_native=False,
        expected_sample_rate=48000,
    )
    assert "audio_parity" in mismatch_res.checks
    assert mismatch_res.checks["audio_parity"]["ok"] is False
    assert mismatch_res.status == "FAIL"
    assert any("sample_rate_mismatch" in i for i in mismatch_res.issues)


def test_privacy_rail_blocks_forbidden_capture_path(tmp_path: Path) -> None:
    forbidden = tmp_path / ".ops" / "captures" / "sample.wav"
    with pytest.raises(ValueError, match="Privacy rail blocked"):
        verify_audio_parity(forbidden)
