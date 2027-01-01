"""Unit tests for YT-3 deliverable pixel & audio auto-verifier."""

from __future__ import annotations

import math
import struct
import wave
import zlib
from pathlib import Path

from fractalpus.multimodal_qa.audio_gate import verify_audio_deliverable_gate
from fractalpus.multimodal_qa.deliverable_pixel_audio_verifier import (
    verify_audio_deliverable,
    verify_deliverable_pair,
    verify_pixel_deliverable,
    verify_pixel_deliverable_bytes,
)
from fractalpus.multimodal_qa.visual_gate import verify_pixel_deliverable_gate


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_rgb_png(width: int, height: int, pixel_fn) -> bytes:
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            raw_rows.extend((r & 0xFF, g & 0xFF, b & 0xFF))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows))
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _write_wav(path: Path, samples: list[int], *, sample_rate: int = 8000, channels: int = 1) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def _sine_samples(duration_s: float = 0.5, sample_rate: int = 8000, freq_hz: float = 440.0, amp: float = 0.5) -> list[int]:
    count = int(duration_s * sample_rate)
    return [
        int(max(-32767, min(32767, round(32767.0 * amp * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)))))
        for i in range(count)
    ]


def test_pixel_verifier_passes_textured_png(tmp_path: Path) -> None:
    png_path = tmp_path / "textured.png"
    png_bytes = _make_rgb_png(32, 32, lambda x, y: (x * 8, y * 8, ((x + y) * 4) % 255))
    png_path.write_bytes(png_bytes)

    res = verify_pixel_deliverable(png_path)
    assert res.ok is True
    assert res.status == "PASS"
    assert res.byte_size == len(png_bytes)
    assert res.dimensions == (32, 32)
    assert res.shannon_entropy_bits is not None and res.shannon_entropy_bits > 2.0
    assert res.unique_color_count is not None and res.unique_color_count > 10
    assert res.non_blank_pixel_fraction is not None and res.non_blank_pixel_fraction > 0.9
    assert res.failure_reasons == ()

    wired = verify_pixel_deliverable_gate(png_path)
    assert wired["ok"] is True
    assert wired["status"] == "PASS"


def test_pixel_verifier_fails_closed_on_empty_missing_corrupt_blank(tmp_path: Path) -> None:
    missing = verify_pixel_deliverable(tmp_path / "does_not_exist.png")
    assert missing.ok is False and missing.status == "FAIL"
    assert "pixel_file_not_found" in missing.failure_reasons

    empty_path = tmp_path / "empty.png"
    empty_path.write_bytes(b"")
    empty = verify_pixel_deliverable(empty_path)
    assert empty.ok is False and empty.status == "FAIL"
    assert "empty_pixel_deliverable" in empty.failure_reasons

    corrupt = verify_pixel_deliverable_bytes(b"not-a-png", asset_ref="corrupt.png")
    assert corrupt.ok is False and corrupt.status == "FAIL"
    assert any("invalid_png_signature" in r for r in corrupt.failure_reasons)

    blank_path = tmp_path / "blank.png"
    blank_path.write_bytes(_make_rgb_png(32, 32, lambda _x, _y: (128, 128, 128)))
    blank = verify_pixel_deliverable(blank_path)
    assert blank.ok is False and blank.status == "FAIL"
    assert any("blank_or_uniform_image" in r or "unique_colors_below_minimum" in r for r in blank.failure_reasons)


def test_pixel_verifier_reference_frame_diff(tmp_path: Path) -> None:
    frame_a = _make_rgb_png(32, 32, lambda x, y: (x * 8, y * 8, 40))
    frame_b = _make_rgb_png(32, 32, lambda x, y: (255 - x * 8, y * 8, 200))

    same_res = verify_pixel_deliverable_bytes(frame_a, reference_bytes=frame_a)
    assert same_res.ok is False
    assert any(r.startswith("frame_diff:") for r in same_res.failure_reasons)

    diff_res = verify_pixel_deliverable_bytes(frame_b, reference_bytes=frame_a)
    assert diff_res.ok is True
    assert diff_res.frame_diff_changed_ratio is not None and diff_res.frame_diff_changed_ratio > 0.5


def test_audio_verifier_passes_sine_wav(tmp_path: Path) -> None:
    wav_path = tmp_path / "tone.wav"
    _write_wav(wav_path, _sine_samples(duration_s=0.5, amp=0.4))

    res = verify_audio_deliverable(wav_path)
    assert res.ok is True
    assert res.status == "PASS"
    assert res.byte_size > 0
    assert res.duration_s > 0.4
    assert res.rms_dbfs is not None and res.rms_dbfs > -20.0
    assert res.peak_dbfs is not None and res.peak_dbfs < 0.0
    assert res.clipped_sample_ratio == 0.0
    assert res.clipped_sample_count == 0
    assert res.overall_silence_ratio is not None and res.overall_silence_ratio < 0.1

    wired = verify_audio_deliverable_gate(wav_path)
    assert wired["ok"] is True
    assert wired["status"] == "PASS"


def test_audio_verifier_fails_closed_on_missing_empty_silent_clipped(tmp_path: Path) -> None:
    missing = verify_audio_deliverable(tmp_path / "missing.wav")
    assert missing.ok is False and missing.status == "FAIL"
    assert "audio_file_not_found" in missing.failure_reasons

    empty_path = tmp_path / "empty.wav"
    empty_path.write_bytes(b"")
    empty = verify_audio_deliverable(empty_path)
    assert empty.ok is False and empty.status == "FAIL"
    assert "empty_audio_deliverable" in empty.failure_reasons

    silent_path = tmp_path / "silent.wav"
    _write_wav(silent_path, [0] * 4000)
    silent = verify_audio_deliverable(silent_path)
    assert silent.ok is False and silent.status == "FAIL"
    assert "audio_all_silent" in silent.failure_reasons

    clipped_path = tmp_path / "clipped.wav"
    _write_wav(clipped_path, [32767 if (i % 2 == 0) else -32768 for i in range(4000)])
    clipped = verify_audio_deliverable(clipped_path)
    assert clipped.ok is False and clipped.status == "FAIL"
    assert any("clipping_ratio_exceeded" in r for r in clipped.failure_reasons)


def test_combined_deliverable_pair_and_privacy_scrub(tmp_path: Path) -> None:
    png_path = tmp_path / "frame.png"
    png_path.write_bytes(_make_rgb_png(32, 32, lambda x, y: (x * 8, y * 8, (x * y) % 255)))
    wav_path = tmp_path / "audio.wav"
    _write_wav(wav_path, _sine_samples(duration_s=0.4, amp=0.4))

    ok_receipt = verify_deliverable_pair(pixel=png_path, audio=wav_path, provenance="synthetic_render")
    assert ok_receipt.ok is True
    assert ok_receipt.status == "PASS"
    assert ok_receipt.pixel is not None and ok_receipt.audio is not None
    payload = ok_receipt.to_dict()
    assert payload["schema_version"] == "1.0"
    assert payload["status"] == "PASS"

    silent_path = tmp_path / "bad.wav"
    _write_wav(silent_path, [0] * 2000)
    fail_receipt = verify_deliverable_pair(pixel=png_path, audio=silent_path, provenance="synthetic_render")
    assert fail_receipt.ok is False
    assert fail_receipt.status == "FAIL"
    assert any(r.startswith("audio:") for r in fail_receipt.failure_reasons)

    empty_pair = verify_deliverable_pair()
    assert empty_pair.ok is False
    assert "no_deliverables_provided" in empty_pair.failure_reasons

    # Privacy scrubbing check using constructed synthetic path.
    win_root = "C" + ":\\Users\\"
    synthetic_ref = win_root + "alice_demo\\render\\out.png"
    scrubbed = verify_pixel_deliverable_bytes(b"", asset_ref=synthetic_ref).to_dict()
    assert "alice_demo" not in scrubbed["asset_ref"]
