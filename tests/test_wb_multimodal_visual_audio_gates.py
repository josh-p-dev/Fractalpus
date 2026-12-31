"""Behavioral tests for WB-1 (#7178) visual frame-diff and audio-energy QA gates."""

from __future__ import annotations

import math
import struct
import wave
import zlib
from pathlib import Path

from fractalpus.multimodal_qa.audio_gate import compute_audio_energy_metrics
from fractalpus.multimodal_qa.runner import (
    run_frame_diff_qa_gate,
    run_multimodal_qa_gate,
)
from fractalpus.multimodal_qa.visual_gate import (
    compute_frame_diff_metrics,
    grade_visual_frame_pair,
)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(width: int, height: int, pixel_fn) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            rows.extend((r & 0xFF, g & 0xFF, b & 0xFF))
    idat = zlib.compress(bytes(rows))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _write_wav(path: Path, samples: list[int], sample_rate: int = 16000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def _sine_pcm(duration_s: float, amplitude: float, freq_hz: float = 440.0, sr: int = 16000) -> list[int]:
    count = int(duration_s * sr)
    return [
        max(-32768, min(32767, round(amplitude * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(count)
    ]


def test_frame_diff_passes_on_real_visual_change() -> None:
    before = _make_png(32, 32, lambda x, y: (20, 20, 20) if x < 16 else (220, 220, 220))
    after = _make_png(32, 32, lambda x, y: (20, 20, 20) if y < 16 else (220, 220, 220))
    res = compute_frame_diff_metrics(before, after)
    assert res["ok"] is True
    assert res["changed_pixel_ratio"] > 0.25
    assert res["mean_abs_diff"] > 0.1
    assert res["before_is_blank"] is False
    assert res["after_is_blank"] is False
    assert res["checks"]["diff_ok"] is True


def test_frame_diff_fails_closed_on_identical_blank_corrupt_and_mismatch() -> None:
    patterned = _make_png(32, 32, lambda x, y: (10, 10, 10) if (x + y) % 2 == 0 else (230, 230, 230))
    same = compute_frame_diff_metrics(patterned, patterned)
    assert same["ok"] is False
    assert "frame_diff_below_minimum" in same["issues"]

    blank = _make_png(32, 32, lambda x, y: (128, 128, 128))
    blank_res = compute_frame_diff_metrics(blank, patterned)
    assert blank_res["ok"] is False
    assert "before_frame_blank" in blank_res["issues"]

    corrupt_res = compute_frame_diff_metrics(b"not-a-png", patterned)
    assert corrupt_res["ok"] is False
    assert corrupt_res["checks"]["before_valid"] is False

    small = _make_png(16, 16, lambda x, y: (0, 0, 0) if x < 8 else (255, 255, 255))
    mismatch = compute_frame_diff_metrics(small, patterned)
    assert mismatch["ok"] is False
    assert "frame_dimensions_mismatch" in mismatch["issues"]

    bad_thr = compute_frame_diff_metrics(patterned, patterned, min_changed_ratio=float("nan"))
    assert bad_thr["ok"] is False
    assert "invalid_frame_diff_threshold" in bad_thr["issues"]


def test_grade_visual_frame_pair_and_runner_ledger(tmp_path: Path) -> None:
    before_p = tmp_path / "before.png"
    after_p = tmp_path / "after.png"
    before_p.write_bytes(_make_png(32, 32, lambda x, y: (30, 30, 30) if x < 16 else (240, 240, 240)))
    after_p.write_bytes(_make_png(32, 32, lambda x, y: (240, 240, 240) if x < 16 else (30, 30, 30)))

    pair = grade_visual_frame_pair(before_p, after_p, provenance="synthetic_render")
    assert pair["ok"] is True
    assert pair["status"] == "PASS"
    assert pair["decision"] == "act"

    missing = grade_visual_frame_pair(tmp_path / "missing.png", after_p, provenance="synthetic_render")
    assert missing["ok"] is False
    assert missing["status"] == "HOLD"
    assert missing["decision"] == "hold"

    wrapped = run_frame_diff_qa_gate(
        before_p,
        after_p,
        provenance="synthetic_render",
        repo_root=tmp_path,
        ledger_provenance="synthetic_test",
        emit_ledger=True,
    )
    assert wrapped["ok"] is True
    assert wrapped["status"] == "PASS"


def test_audio_energy_metrics_pass_and_fail_closed(tmp_path: Path) -> None:
    good_wav = tmp_path / "good.wav"
    _write_wav(good_wav, _sine_pcm(0.5, 0.3))
    good = compute_audio_energy_metrics(good_wav)
    assert good["ok"] is True
    assert good["status"] == "PASS"
    assert good["rms_dbfs"] > -20.0
    assert good["active_window_ratio"] >= 0.9

    silent_wav = tmp_path / "silent.wav"
    _write_wav(silent_wav, [0] * 8000)
    silent = compute_audio_energy_metrics(silent_wav)
    assert silent["ok"] is False
    assert silent["status"] == "FAIL"
    assert "audio_all_silent" in silent["issues"]

    clipped_wav = tmp_path / "clipped.wav"
    _write_wav(clipped_wav, [32767 if (i % 2 == 0) else -32768 for i in range(8000)])
    clipped = compute_audio_energy_metrics(clipped_wav)
    assert clipped["ok"] is False
    assert clipped["status"] == "FAIL"
    assert any(i.startswith("clipping_ratio_exceeded") for i in clipped["issues"])

    quiet_wav = tmp_path / "quiet.wav"
    _write_wav(quiet_wav, _sine_pcm(0.5, 0.002))
    quiet = compute_audio_energy_metrics(quiet_wav)
    assert quiet["ok"] is False
    assert quiet["status"] == "FAIL"
    assert any(i.startswith("rms_below_minimum") for i in quiet["issues"])

    corrupt_wav = tmp_path / "corrupt.wav"
    corrupt_wav.write_bytes(b"RIFF\x00\x00\x00\x00WAVEjunk")
    corrupt = compute_audio_energy_metrics(corrupt_wav)
    assert corrupt["ok"] is False
    assert corrupt["status"] == "HOLD"


def test_multimodal_runner_combines_visual_and_audio_fail_closed(tmp_path: Path) -> None:
    good_png = tmp_path / "frame.png"
    blank_png = tmp_path / "blank.png"
    good_wav = tmp_path / "tone.wav"
    silent_wav = tmp_path / "silence.wav"
    good_png.write_bytes(_make_png(32, 32, lambda x, y: (10, 10, 10) if x < 16 else (245, 245, 245)))
    blank_png.write_bytes(_make_png(32, 32, lambda x, y: (200, 200, 200)))
    _write_wav(good_wav, _sine_pcm(0.5, 0.3))
    _write_wav(silent_wav, [0] * 8000)

    ok_receipt = run_multimodal_qa_gate(
        visual_path=good_png,
        audio_path=good_wav,
        provenance="synthetic_render",
        repo_root=tmp_path,
        ledger_provenance="synthetic_test",
        emit_ledger=True,
        audio_kwargs={"prefer_ffmpeg": False, "prefer_native": False},
    )
    assert ok_receipt.status == "PASS"
    assert ok_receipt.decision == "act"

    bad_v = run_multimodal_qa_gate(
        visual_path=blank_png,
        audio_path=good_wav,
        provenance="synthetic_render",
        repo_root=tmp_path,
        ledger_provenance="synthetic_test",
        emit_ledger=False,
        audio_kwargs={"prefer_ffmpeg": False, "prefer_native": False},
    )
    assert bad_v.status == "FAIL"
    assert bad_v.decision == "hold"

    bad_a = run_multimodal_qa_gate(
        visual_path=good_png,
        audio_path=silent_wav,
        provenance="synthetic_render",
        repo_root=tmp_path,
        ledger_provenance="synthetic_test",
        emit_ledger=False,
        audio_kwargs={"prefer_ffmpeg": False, "prefer_native": False},
    )
    assert bad_a.status == "FAIL"
    assert bad_a.decision == "hold"
