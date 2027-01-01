"""Unit tests for GU-2 (#9199) mosaic capture integrity verifier."""

from __future__ import annotations

import hashlib
from dataclasses import FrozenInstanceError
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.ghost_hands.mosaic_capture_integrity_verifier import (
    SHA384_HEX_LEN,
    MosaicFrameEntry,
    MosaicIntegrityReceipt,
    compute_frame_sha384,
    compute_manifest_sha384,
    verify_mosaic_capture_integrity,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    SeatFrameInput,
    dispatch_mosaic_recorder,
)


def _make_entry(
    idx: int,
    ts: float,
    payload: bytes,
    *,
    expected_sha384: str | None = None,
    byte_length: int | None = None,
    file_path: Path | None = None,
    include_bytes: bool = True,
) -> MosaicFrameEntry:
    digest = expected_sha384 if expected_sha384 is not None else compute_frame_sha384(payload)
    return MosaicFrameEntry(
        frame_index=idx,
        timestamp_value=ts,
        expected_sha384=digest,
        frame_bytes=payload if include_bytes else None,
        file_path=file_path,
        byte_length=len(payload) if byte_length is None else byte_length,
    )


def test_valid_contiguous_monotonic_sequence_passes() -> None:
    entries = [
        _make_entry(0, 100.0, b"frame-zero"),
        _make_entry(1, 133.3, b"frame-one"),
        _make_entry(2, 166.7, b"frame-two"),
    ]
    receipt = verify_mosaic_capture_integrity(entries)
    assert isinstance(receipt, MosaicIntegrityReceipt)
    assert receipt.integrity_ok is True
    assert receipt.frame_count == 3
    assert len(receipt.manifest_sha384) == SHA384_HEX_LEN
    assert receipt.violations == ()
    parsed_dt = datetime.fromisoformat(receipt.verified_at_utc)
    assert parsed_dt.tzinfo is not None

    # Determinism check
    assert receipt.manifest_sha384 == compute_manifest_sha384(entries)
    receipt2 = verify_mosaic_capture_integrity(entries, expected_manifest_sha384=receipt.manifest_sha384)
    assert receipt2.integrity_ok is True
    assert receipt2.manifest_sha384 == receipt.manifest_sha384


def test_empty_capture_fail_closed_and_optional_allow() -> None:
    closed = verify_mosaic_capture_integrity([])
    assert closed.integrity_ok is False
    assert closed.frame_count == 0
    assert len(closed.manifest_sha384) == SHA384_HEX_LEN
    assert any("empty_capture" in v for v in closed.violations)

    allowed = verify_mosaic_capture_integrity([], require_non_empty=False)
    assert allowed.integrity_ok is True
    assert allowed.violations == ()


def test_skipped_duplicate_and_nonzero_indices_fail_closed() -> None:
    skipped = [_make_entry(0, 1.0, b"a"), _make_entry(2, 2.0, b"b")]
    r_skip = verify_mosaic_capture_integrity(skipped)
    assert r_skip.integrity_ok is False
    assert any("non-contiguous" in v and "frame[1]" in v for v in r_skip.violations)

    dup = [_make_entry(0, 1.0, b"a"), _make_entry(1, 2.0, b"b"), _make_entry(1, 3.0, b"c")]
    r_dup = verify_mosaic_capture_integrity(dup)
    assert r_dup.integrity_ok is False
    assert any("duplicate" in v for v in r_dup.violations)

    nonzero = [_make_entry(1, 1.0, b"a"), _make_entry(2, 2.0, b"b")]
    r_nz = verify_mosaic_capture_integrity(nonzero)
    assert r_nz.integrity_ok is False
    assert any("non-contiguous" in v and "frame[0]" in v for v in r_nz.violations)


def test_timestamp_regression_and_non_finite_rejected() -> None:
    regressed = [
        _make_entry(0, 10.0, b"a"),
        _make_entry(1, 20.0, b"b"),
        _make_entry(2, 19.5, b"c"),
    ]
    r_reg = verify_mosaic_capture_integrity(regressed)
    assert r_reg.integrity_ok is False
    assert any("frame[2]" in v and "regression" in v for v in r_reg.violations)

    equal_ts = [_make_entry(0, 10.0, b"a"), _make_entry(1, 10.0, b"b")]
    assert verify_mosaic_capture_integrity(equal_ts, strict_increasing=False).integrity_ok is True
    r_strict = verify_mosaic_capture_integrity(equal_ts, strict_increasing=True)
    assert r_strict.integrity_ok is False
    assert any("frame[1]" in v and "regression/stall" in v for v in r_strict.violations)

    nan_ts = [_make_entry(0, float("nan"), b"a")]
    r_nan = verify_mosaic_capture_integrity(nan_ts)
    assert r_nan.integrity_ok is False
    assert any("frame[0]" in v and "non-finite" in v for v in r_nan.violations)

    bool_ts = [
        MosaicFrameEntry(
            frame_index=0,
            timestamp_value=True,  # type: ignore[arg-type]
            expected_sha384=compute_frame_sha384(b"a"),
            frame_bytes=b"a",
        )
    ]
    assert verify_mosaic_capture_integrity(bool_ts).integrity_ok is False


def test_one_byte_tamper_fails_closed_for_bytes_and_file_path(tmp_path: Path) -> None:
    original = b"mosaic-frame-payload-012345"
    tampered = b"mosaic-frame-payload-012346"
    expected = compute_frame_sha384(original)

    bytes_entry = [
        _make_entry(0, 1.0, b"ok"),
        MosaicFrameEntry(
            frame_index=1,
            timestamp_value=2.0,
            expected_sha384=expected,
            frame_bytes=tampered,
            byte_length=len(original),
        ),
    ]
    r_bytes = verify_mosaic_capture_integrity(bytes_entry)
    assert r_bytes.integrity_ok is False
    assert any("frame[1]" in v and "sha384 mismatch" in v for v in r_bytes.violations)

    frame_file = tmp_path / "frame_0001.bin"
    frame_file.write_bytes(original)
    ok_file = verify_mosaic_capture_integrity(
        [_make_entry(0, 1.0, original, file_path=frame_file, include_bytes=False)]
    )
    assert ok_file.integrity_ok is True

    frame_file.write_bytes(tampered)
    bad_file = verify_mosaic_capture_integrity(
        [_make_entry(0, 1.0, original, file_path=frame_file, include_bytes=False)]
    )
    assert bad_file.integrity_ok is False
    assert any("frame[0]" in v and "sha384 mismatch" in v for v in bad_file.violations)

    missing_file = tmp_path / "does_not_exist.bin"
    r_missing = verify_mosaic_capture_integrity(
        [_make_entry(0, 1.0, original, file_path=missing_file, include_bytes=False)]
    )
    assert r_missing.integrity_ok is False
    assert any("frame[0]" in v and "unreadable" in v for v in r_missing.violations)


def test_sha256_digest_rejected_and_manifest_mismatch_rejected() -> None:
    payload = b"frame-data"
    sha256_hex = hashlib.sha256(payload).hexdigest()
    r_bad_fmt = verify_mosaic_capture_integrity(
        [_make_entry(0, 1.0, payload, expected_sha384=sha256_hex)]
    )
    assert r_bad_fmt.integrity_ok is False
    assert any("expected_sha384 format" in v for v in r_bad_fmt.violations)

    good_entry = [_make_entry(0, 1.0, payload)]
    wrong_manifest = "0" * SHA384_HEX_LEN
    r_bad_manifest = verify_mosaic_capture_integrity(
        good_entry,
        expected_manifest_sha384=wrong_manifest,
    )
    assert r_bad_manifest.integrity_ok is False
    assert any("manifest: sha384 mismatch" in v for v in r_bad_manifest.violations)


def test_byte_length_mismatch_and_frozen_dataclasses() -> None:
    entry = _make_entry(0, 1.0, b"abcd", byte_length=5)
    receipt = verify_mosaic_capture_integrity([entry])
    assert receipt.integrity_ok is False
    assert any("frame[0]" in v and "byte_length mismatch" in v for v in receipt.violations)

    with pytest.raises(FrozenInstanceError):
        entry.frame_index = 99  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        receipt.integrity_ok = True  # type: ignore[misc]


def test_mosaic_recorder_wiring_and_dispatch() -> None:
    recorder = MosaicRecorder(config=MosaicConfig(tile_width=16, tile_height=12, hud_height=4, border_px=1))
    seats = [SeatFrameInput(seat_id="seat-0", gear="G0")]
    recorder.record_frame(seats)
    recorder.record_frame(seats)

    receipt = recorder.verify_capture_integrity()
    assert receipt.integrity_ok is True
    assert receipt.frame_count == 2
    assert len(receipt.manifest_sha384) == SHA384_HEX_LEN

    dispatched = dispatch_mosaic_recorder("verify_integrity", {}, recorder=recorder)
    assert dispatched["ok"] is True
    assert dispatched["action"] == "verify_integrity"
    assert dispatched["receipt"]["integrity_ok"] is True
    assert dispatched["receipt"]["manifest_sha384"] == receipt.manifest_sha384

    # 1-byte tamper in internal buffer fails closed with exact frame index diagnostic
    raw = bytearray(recorder._frames[0])
    raw[-1] ^= 0x01
    recorder._frames[0] = bytes(raw)
    tampered_receipt = recorder.verify_capture_integrity()
    assert tampered_receipt.integrity_ok is False
    assert any("frame[0]" in v and "sha384 mismatch" in v for v in tampered_receipt.violations)
