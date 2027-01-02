"""Unit tests for IE-1 SHA-384 pixel/audio evidence receipt verifier."""

from __future__ import annotations

import math
import struct
import wave
import zlib
from pathlib import Path

from fractalpus.multimodal_qa.deliverable_pixel_audio_verifier import (
    verify_deliverable_pair,
)
from fractalpus.multimodal_qa.deliverable_pixel_audio_verifier import (
    verify_media_evidence_receipt as exported_verify_media_evidence_receipt,
)
from fractalpus.multimodal_qa.pixel_audio_evidence_verifier import (
    build_evidence_receipt,
    compute_file_sha384_hex,
    compute_sha384_hex,
    verify_media_evidence_receipt,
)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_rgb_png(width: int, height: int, pixel_fn) -> bytes:
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)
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


def _sine_samples(duration_s: float = 0.25, sample_rate: int = 8000, freq_hz: float = 440.0, amp: float = 0.4) -> list[int]:
    count = int(duration_s * sample_rate)
    return [
        int(max(-32767, min(32767, round(32767.0 * amp * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)))))
        for i in range(count)
    ]


def test_valid_pixel_audio_pair_receipts_pass(tmp_path: Path) -> None:
    pixel_data = _make_rgb_png(16, 16, lambda x, y: (x * 16, y * 16, (x + y) * 8))
    pixel_receipt = build_evidence_receipt(
        media_kind="pixel",
        asset_ref="frame.png",
        data=pixel_data,
        provenance="real_render",
        ok=True,
        status="PASS",
    )
    res_px = verify_media_evidence_receipt(pixel_receipt, expected_bytes=pixel_data)
    assert res_px.ok is True
    assert res_px.status == "PASS"
    assert res_px.media_kind == "pixel"
    assert res_px.actual_sha384 == compute_sha384_hex(pixel_data)
    assert res_px.expected_sha384 == res_px.actual_sha384
    assert res_px.failure_reasons == ()

    wav_path = tmp_path / "tone.wav"
    _write_wav(wav_path, _sine_samples())
    audio_bytes = wav_path.read_bytes()
    audio_receipt = build_evidence_receipt(
        media_kind="audio",
        asset_ref="tone.wav",
        data=audio_bytes,
        provenance="real_export",
        ok=True,
        status="PASS",
    )
    res_au = verify_media_evidence_receipt(audio_receipt, file_path=wav_path)
    assert res_au.ok is True
    assert res_au.status == "PASS"
    assert res_au.actual_sha384 == compute_file_sha384_hex(wav_path)

    pair_bytes = pixel_data + audio_bytes
    pair_receipt = build_evidence_receipt(
        media_kind="pair",
        asset_ref="frame.png+tone.wav",
        data=pair_bytes,
        provenance="real_render",
        ok=True,
        status="PASS",
    )
    res_pair = verify_media_evidence_receipt(pair_receipt, expected_bytes=pair_bytes)
    assert res_pair.ok is True
    assert res_pair.media_kind == "pair"


def test_empty_and_non_dict_receipts_rejected() -> None:
    empty_res = verify_media_evidence_receipt({})
    assert empty_res.ok is False and empty_res.status == "FAIL"
    assert "empty_evidence_receipt" in empty_res.failure_reasons

    non_dict_res = verify_media_evidence_receipt("not-a-dict")  # type: ignore[arg-type]
    assert non_dict_res.ok is False and non_dict_res.status == "FAIL"
    assert "invalid_evidence_receipt_type" in non_dict_res.failure_reasons


def test_missing_and_malformed_sha384_rejected() -> None:
    missing = verify_media_evidence_receipt({"media_kind": "pixel", "ok": True, "status": "PASS"})
    assert missing.ok is False
    assert "missing_sha384_digest" in missing.failure_reasons

    malformed = verify_media_evidence_receipt(
        {"media_kind": "pixel", "ok": True, "status": "PASS", "sha384": "not-hex"}
    )
    assert malformed.ok is False
    assert "invalid_sha384_format" in malformed.failure_reasons


def test_tampered_bytes_and_byte_size_mismatch_rejected() -> None:
    original = b"authentic-media-payload"
    receipt = build_evidence_receipt(
        media_kind="pixel",
        asset_ref="out.png",
        data=original,
        provenance="real_render",
        ok=True,
        status="PASS",
    )
    tampered = verify_media_evidence_receipt(receipt, expected_bytes=b"tampered-media-payload!")
    assert tampered.ok is False
    assert "sha384_digest_mismatch" in tampered.failure_reasons

    bad_size = dict(receipt)
    bad_size["byte_size"] = len(original) + 10
    size_res = verify_media_evidence_receipt(bad_size, expected_bytes=original)
    assert size_res.ok is False
    assert "byte_size_mismatch" in size_res.failure_reasons


def test_missing_file_and_empty_payload_rejected(tmp_path: Path) -> None:
    receipt = build_evidence_receipt(
        media_kind="audio",
        asset_ref="out.wav",
        data=b"abc",
        provenance="real_export",
        ok=True,
        status="PASS",
    )
    missing = verify_media_evidence_receipt(receipt, file_path=tmp_path / "missing.wav")
    assert missing.ok is False
    assert "evidence_file_not_found" in missing.failure_reasons

    empty_file = tmp_path / "empty.wav"
    empty_file.write_bytes(b"")
    empty_file_res = verify_media_evidence_receipt(receipt, file_path=empty_file)
    assert empty_file_res.ok is False
    assert "empty_evidence_payload" in empty_file_res.failure_reasons

    empty_bytes_res = verify_media_evidence_receipt(receipt, expected_bytes=b"")
    assert empty_bytes_res.ok is False
    assert "empty_evidence_payload" in empty_bytes_res.failure_reasons


def test_unverified_receipt_rejected() -> None:
    data = b"media-bytes"
    fail_receipt = build_evidence_receipt(
        media_kind="pixel",
        asset_ref="out.png",
        data=data,
        provenance="real_render",
        ok=False,
        status="FAIL",
    )
    res = verify_media_evidence_receipt(fail_receipt, expected_bytes=data)
    assert res.ok is False
    assert "receipt_not_verified" in res.failure_reasons


def test_canon_law1_hollow_bypass_flags_rejected() -> None:
    data = b"media-bytes"
    base = build_evidence_receipt(
        media_kind="pixel",
        asset_ref="out.png",
        data=data,
        provenance="real_render",
        ok=True,
        status="PASS",
    )

    for key in ("synthetic_bypass", "hollow_cli_bypass", "bpy_background", "cdp_evaluate"):
        flagged = dict(base)
        flagged[key] = True
        res = verify_media_evidence_receipt(flagged, expected_bytes=data)
        assert res.ok is False
        assert any(r.startswith("canon_law1_hollow_bypass:") for r in res.failure_reasons)

    with_list = dict(base)
    with_list["bypass_flags"] = ["reaper_renderproject"]
    res_list = verify_media_evidence_receipt(with_list, expected_bytes=data)
    assert res_list.ok is False
    assert "canon_law1_hollow_bypass:reaper_renderproject" in res_list.failure_reasons


def test_verify_deliverable_pair_populates_verifiable_evidence_sha384(tmp_path: Path) -> None:
    png_path = tmp_path / "frame.png"
    png_bytes = _make_rgb_png(32, 32, lambda x, y: (x * 8, y * 8, (x * y) % 255))
    png_path.write_bytes(png_bytes)

    wav_path = tmp_path / "audio.wav"
    _write_wav(wav_path, _sine_samples(duration_s=0.4, amp=0.4))
    wav_bytes = wav_path.read_bytes()

    receipt = verify_deliverable_pair(pixel=png_path, audio=wav_path, provenance="synthetic_render")
    assert receipt.ok is True
    assert receipt.evidence_sha384 is not None
    expected_digest = compute_sha384_hex(png_bytes + wav_bytes)
    assert receipt.evidence_sha384 == expected_digest
    payload = receipt.to_dict()
    assert payload["evidence_sha384"] == expected_digest

    verified = exported_verify_media_evidence_receipt(
        {
            "media_kind": "pair",
            "asset_ref": "frame.png+audio.wav",
            "evidence_sha384": receipt.evidence_sha384,
            "byte_size": len(png_bytes) + len(wav_bytes),
            "provenance": "synthetic_render",
            "ok": receipt.ok,
            "status": receipt.status,
        },
        expected_bytes=png_bytes + wav_bytes,
    )
    assert verified.ok is True
    assert verified.status == "PASS"


def test_privacy_scrubbing_on_synthetic_windows_path() -> None:
    win_root = "C" + ":\\Users\\"
    synthetic_ref = win_root + "alice_demo\\render\\out.png"
    data = b"sample-media"
    receipt = build_evidence_receipt(
        media_kind="pixel",
        asset_ref=synthetic_ref,
        data=data,
        provenance="real_render",
        ok=True,
        status="PASS",
    )
    verified = verify_media_evidence_receipt(receipt, expected_bytes=data).to_dict()
    assert "alice_demo" not in verified["asset_ref"]
