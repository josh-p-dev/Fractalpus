"""Behavioral tests for Live Visual/Audio Assertion Receipt Verifier (AD-2 #7951)."""

from __future__ import annotations

import math

import pytest

from fractalpus.world_fabric.superlinear_roi_receipt import (
    build_superlinear_roi_receipt,
)
from fractalpus.world_fabric.visual_audio_assertion_verifier import (
    ASSERTION_RECEIPT_SCHEMA,
    HOSTED_JEV_MODEL,
    AssertionVerificationError,
    AudioWaveformAssertion,
    HostedJevAssertionProvenance,
    PixelFrameAssertion,
    build_visual_audio_assertion_receipt,
    compute_frame_sha256,
    compute_pcm_rms_and_peak,
    verify_audio_assertion,
    verify_jev_provenance,
    verify_visual_assertion,
    verify_visual_audio_assertion_receipt,
)


def _sample_frame_and_audio() -> tuple[bytes, bytes, list[float], PixelFrameAssertion, AudioWaveformAssertion]:
    frame_bytes = b"\x00\xff\x10\x20" * 16
    frame_sha = compute_frame_sha256(frame_bytes)
    samples = [0.25, -0.5, 0.25, -0.5]
    rms, peak = compute_pcm_rms_and_peak(samples)
    wave_bytes = b"RIFF-synthetic-wave-payload"
    wave_sha = compute_frame_sha256(wave_bytes)

    visual = PixelFrameAssertion(
        assertion_id="frame-1",
        frame_sha256=frame_sha,
        expected_frame_sha256=frame_sha,
        width=1280,
        height=720,
        timestamp_ms=100,
    )
    audio = AudioWaveformAssertion(
        assertion_id="audio-1",
        waveform_sha256=wave_sha,
        rms_energy=rms,
        peak_amplitude=peak,
        sample_rate_hz=48000,
        min_rms_threshold=0.1,
    )
    return frame_bytes, wave_bytes, samples, visual, audio


def _sample_curve() -> list[tuple[int, dict[str, object]]]:
    return [
        (
            10,
            {
                "total_lookups": 100,
                "hits": 40,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 15,
                "solo_hits": 25,
                "unique_keys": 20,
                "sub_ms_zero_cost_hits": 35,
                "total_latency_ms": 600.0,
                "total_cold_latency_ms": 1000.0,
                "total_cost_usd": 0.60,
                "total_cold_cost_usd": 1.00,
                "bytes_served": 6000,
                "cold_baseline_bytes": 10000,
            },
        ),
        (
            50,
            {
                "total_lookups": 500,
                "hits": 410,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 320,
                "solo_hits": 90,
                "unique_keys": 40,
                "sub_ms_zero_cost_hits": 400,
                "total_latency_ms": 1000.0,
                "total_cold_latency_ms": 5000.0,
                "total_cost_usd": 1.00,
                "total_cold_cost_usd": 5.00,
                "bytes_served": 10000,
                "cold_baseline_bytes": 50000,
            },
        ),
    ]


def test_visual_assertion_passes_and_fails_on_tamper() -> None:
    frame_bytes, _, _, visual, _ = _sample_frame_and_audio()
    verified = verify_visual_assertion(visual, frame_bytes=frame_bytes)
    assert verified.assertion_id == "frame-1"

    with pytest.raises(AssertionVerificationError, match="SHA-256 mismatch"):
        verify_visual_assertion(visual, frame_bytes=b"tampered-bytes")

    mismatched = PixelFrameAssertion(
        assertion_id="frame-2",
        frame_sha256="a" * 64,
        expected_frame_sha256="b" * 64,
    )
    with pytest.raises(AssertionVerificationError, match="expected_frame_sha256"):
        verify_visual_assertion(mismatched)


def test_audio_assertion_passes_and_fails_on_silence_or_mismatch() -> None:
    _, wave_bytes, samples, _, audio = _sample_frame_and_audio()
    verified = verify_audio_assertion(audio, waveform_bytes=wave_bytes, samples=samples)
    assert verified.sample_rate_hz == 48000

    silent = AudioWaveformAssertion(
        assertion_id="audio-silent",
        waveform_sha256=audio.waveform_sha256,
        rms_energy=0.01,
        peak_amplitude=0.02,
        sample_rate_hz=48000,
        min_rms_threshold=0.1,
    )
    with pytest.raises(AssertionVerificationError, match="below min_rms_threshold"):
        verify_audio_assertion(silent)

    with pytest.raises(AssertionVerificationError, match="rms_energy mismatch"):
        verify_audio_assertion(audio, samples=[0.0, 0.0, 0.0, 0.0])


def test_jev_provenance_enforces_hosted_model_and_live_request_id() -> None:
    prov = HostedJevAssertionProvenance(
        model=HOSTED_JEV_MODEL,
        execution_mode="hosted",
        request_id="req-live-123",
        is_local_only=False,
    )
    assert verify_jev_provenance(prov, honesty_tier="live_verified").request_id == "req-live-123"

    with pytest.raises(AssertionVerificationError, match="is_local_only"):
        verify_jev_provenance(
            HostedJevAssertionProvenance(is_local_only=True),
            honesty_tier="unit_verified",
        )
    with pytest.raises(AssertionVerificationError, match="execution_mode"):
        verify_jev_provenance(
            HostedJevAssertionProvenance(execution_mode="local"),
            honesty_tier="unit_verified",
        )
    with pytest.raises(AssertionVerificationError, match="model"):
        verify_jev_provenance(
            HostedJevAssertionProvenance(model="other-model"),
            honesty_tier="unit_verified",
        )
    with pytest.raises(AssertionVerificationError, match="request_id"):
        verify_jev_provenance(
            HostedJevAssertionProvenance(request_id=""),
            honesty_tier="live_verified",
        )


def test_receipt_roundtrip_honesty_tiers_and_tamper_detection() -> None:
    frame_bytes, wave_bytes, samples, visual, audio = _sample_frame_and_audio()
    prov = HostedJevAssertionProvenance(request_id="req-456")

    receipt = build_visual_audio_assertion_receipt(
        visual_assertions=[visual],
        audio_assertions=[audio],
        jev_provenance=prov,
        honesty_tier="live_verified",
        frame_bytes_by_id={"frame-1": frame_bytes},
        waveform_bytes_by_id={"audio-1": wave_bytes},
        samples_by_id={"audio-1": samples},
    )
    assert receipt.schema_version == ASSERTION_RECEIPT_SCHEMA
    assert receipt.all_verified is True

    verified = verify_visual_audio_assertion_receipt(
        receipt.to_dict(),
        frame_bytes_by_id={"frame-1": frame_bytes},
        waveform_bytes_by_id={"audio-1": wave_bytes},
        samples_by_id={"audio-1": samples},
    )
    assert verified.receipt_digest == receipt.receipt_digest

    tampered = receipt.to_dict()
    tampered["receipt_digest"] = "0" * 64
    with pytest.raises(AssertionVerificationError, match="receipt_digest"):
        verify_visual_audio_assertion_receipt(tampered)

    with pytest.raises(AssertionVerificationError, match="honesty_tier"):
        build_visual_audio_assertion_receipt(
            visual_assertions=[visual],
            audio_assertions=[],
            jev_provenance=prov,
            honesty_tier="simulated",
        )


def test_rejects_empty_assertions_bools_and_non_finite() -> None:
    prov = HostedJevAssertionProvenance()
    with pytest.raises(AssertionVerificationError, match="at least one"):
        build_visual_audio_assertion_receipt(
            visual_assertions=[],
            audio_assertions=[],
            jev_provenance=prov,
        )
    with pytest.raises(AssertionVerificationError, match="not bool"):
        verify_visual_assertion(
            {"assertion_id": "f", "frame_sha256": "a" * 64, "width": True}
        )
    with pytest.raises(AssertionVerificationError, match="finite"):
        verify_audio_assertion(
            {
                "assertion_id": "a",
                "waveform_sha256": "a" * 64,
                "rms_energy": math.nan,
                "peak_amplitude": 0.5,
                "sample_rate_hz": 48000,
            }
        )
    with pytest.raises(AssertionVerificationError, match="non-empty"):
        compute_pcm_rms_and_peak([])


def test_superlinear_roi_receipt_wiring_preserves_compat_and_fails_closed() -> None:
    curve = _sample_curve()
    baseline = build_superlinear_roi_receipt(curve, prefer_native=False)
    baseline_dict = baseline.to_dict()
    assert "visual_audio_assertion" not in baseline_dict

    _, _, _, visual, audio = _sample_frame_and_audio()
    assertion_receipt = build_visual_audio_assertion_receipt(
        visual_assertions=[visual],
        audio_assertions=[audio],
        jev_provenance=HostedJevAssertionProvenance(request_id="req-wired"),
        honesty_tier="live_verified",
    )
    attached = build_superlinear_roi_receipt(
        curve,
        prefer_native=False,
        visual_audio_assertion=assertion_receipt,
    )
    assert attached.visual_audio_assertion == assertion_receipt.to_dict()
    assert attached.to_dict()["visual_audio_assertion"] == assertion_receipt.to_dict()
    assert attached.receipt_digest != baseline.receipt_digest

    forged = assertion_receipt.to_dict()
    forged["jev_provenance"] = dict(forged["jev_provenance"], is_local_only=True)
    with pytest.raises(AssertionVerificationError, match="is_local_only"):
        build_superlinear_roi_receipt(
            curve,
            prefer_native=False,
            visual_audio_assertion=forged,
        )
