"""Behavioral tests for YO-2 (#7637): Live Pixel + WASAPI Audio Verification Harness."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import pytest

from fractalpus.multimodal_qa import runner
from fractalpus.multimodal_qa.live_pixel_audio_harness import (
    SeatCaptureInput,
    run_live_pixel_audio_harness,
    verify_live_pixel_and_audio_session,
)


def _write_test_wav(path: Path, *, amplitude: float, sample_rate: int = 8000, duration_s: float = 0.05) -> None:
    nframes = int(sample_rate * duration_s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(nframes):
            sample = int(amplitude * 32767.0 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
            frames.extend(struct.pack("<h", max(-32768, min(32767, sample))))
        wf.writeframes(bytes(frames))


def test_empty_seats_fails_closed_hold() -> None:
    receipt = verify_live_pixel_and_audio_session([], require_live=True)
    assert receipt.status == "HOLD"
    assert receipt.decision == "hold"
    assert receipt.seat_count == 0
    assert receipt.issues


def test_require_live_holds_when_provenance_is_synthetic(tmp_path: Path) -> None:
    f_before = tmp_path / "before.bin"
    f_after = tmp_path / "after.bin"
    f_before.write_bytes(b"\x00" * 32)
    f_after.write_bytes(b"\xff" * 32)

    a_before = tmp_path / "before.wav"
    a_after = tmp_path / "after.wav"
    _write_test_wav(a_before, amplitude=0.0)
    _write_test_wav(a_after, amplitude=0.5)

    seat = SeatCaptureInput(
        seat_id="seat-1",
        before_frame_path=f_before,
        after_frame_path=f_after,
        before_audio_path=a_before,
        after_audio_path=a_after,
        frame_provenance="synthetic_render",
        audio_provenance="synthetic_render",
    )
    receipt = verify_live_pixel_and_audio_session([seat], require_live=True)
    assert receipt.status == "HOLD"
    assert receipt.decision == "hold"
    assert receipt.frame_receipts[0].is_live is False
    assert receipt.audio_receipts[0].is_live is False


def test_multiseat_live_deltas_pass(tmp_path: Path) -> None:
    seats: list[SeatCaptureInput] = []
    for idx in range(2):
        f_before = tmp_path / f"seat{idx}_before.bin"
        f_after = tmp_path / f"seat{idx}_after.bin"
        f_before.write_bytes(b"\x10" * 64)
        f_after.write_bytes(b"\x20" * 64)

        a_before = tmp_path / f"seat{idx}_before.wav"
        a_after = tmp_path / f"seat{idx}_after.wav"
        _write_test_wav(a_before, amplitude=0.05)
        _write_test_wav(a_after, amplitude=0.45)

        seats.append(
            SeatCaptureInput(
                seat_id=f"seat-{idx}",
                before_frame_path=f_before,
                after_frame_path=f_after,
                before_audio_path=a_before,
                after_audio_path=a_after,
                frame_provenance="wgc_pixels",
                audio_provenance="wasapi_loopback",
                min_frame_delta_ratio=0.1,
                min_audio_rms_delta=0.1,
            )
        )

    out = run_live_pixel_audio_harness(seats, require_live=True)
    assert out["ok"] is True
    assert out["status"] == "PASS"
    assert out["decision"] == "act"
    assert out["seat_count"] == 2
    rec = out["receipt"]
    assert all(r["changed"] is True for r in rec["frame_receipts"])
    assert all(r["changed"] is True for r in rec["audio_receipts"])


def test_missing_capture_files_hold(tmp_path: Path) -> None:
    seat = SeatCaptureInput(
        seat_id="seat-missing",
        before_frame_path=tmp_path / "missing_a.bin",
        after_frame_path=tmp_path / "missing_b.bin",
        before_audio_path=tmp_path / "missing_a.wav",
        after_audio_path=tmp_path / "missing_b.wav",
        frame_provenance="wgc_pixels",
        audio_provenance="wasapi_loopback",
    )
    receipt = verify_live_pixel_and_audio_session([seat], require_live=True)
    assert receipt.status == "HOLD"
    assert receipt.decision == "hold"


def test_privacy_rail_blocks_forbidden_capture_path(tmp_path: Path) -> None:
    forbidden = tmp_path / "desktop_1.png"
    forbidden.write_bytes(b"\x01\x02")
    other = tmp_path / "after.png"
    other.write_bytes(b"\x03\x04")
    a_before = tmp_path / "a.wav"
    a_after = tmp_path / "b.wav"
    _write_test_wav(a_before, amplitude=0.1)
    _write_test_wav(a_after, amplitude=0.2)

    seat = SeatCaptureInput(
        seat_id="seat-priv",
        before_frame_path=forbidden,
        after_frame_path=other,
        before_audio_path=a_before,
        after_audio_path=a_after,
        frame_provenance="wgc_pixels",
        audio_provenance="wasapi_loopback",
    )
    with pytest.raises(ValueError, match="Privacy rail"):
        verify_live_pixel_and_audio_session([seat], require_live=True)


def test_runner_wiring_emits_ledger_events(tmp_path: Path) -> None:
    assert "run_live_pixel_audio_harness_gate" in runner.__all__
    f_before = tmp_path / "fb.bin"
    f_after = tmp_path / "fa.bin"
    f_before.write_bytes(b"aaaa")
    f_after.write_bytes(b"bbbb")
    a_before = tmp_path / "ab.wav"
    a_after = tmp_path / "aa.wav"
    _write_test_wav(a_before, amplitude=0.0)
    _write_test_wav(a_after, amplitude=0.3)

    seat = SeatCaptureInput(
        seat_id="seat-gate",
        before_frame_path=f_before,
        after_frame_path=f_after,
        before_audio_path=a_before,
        after_audio_path=a_after,
        frame_provenance="dxgi_pixels",
        audio_provenance="wasapi_capture",
    )
    res = runner.run_live_pixel_audio_harness_gate(
        [seat],
        require_live=True,
        repo_root=tmp_path,
        ledger_provenance="synthetic_test",
        emit_ledger=True,
    )
    assert res["ok"] is True
    assert res["status"] == "PASS"
