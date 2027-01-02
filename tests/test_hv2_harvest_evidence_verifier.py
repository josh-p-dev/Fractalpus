"""Behavioral tests for RSI harvest deduplication and SHA-384 evidence verifier."""

from __future__ import annotations

import hashlib

import pytest

import fractalpus.rsi as rsi_pkg
from fractalpus.rsi.harvest_evidence_verifier import (
    compute_record_digest,
    compute_stream_sha384,
    detect_duplicate_records,
    detect_ordering_violations,
    format_sha384_digest,
    is_valid_sha384_digest,
    sha384_canonical_json,
    verify_harvest_evidence,
    verify_record_digest,
)


def _signed_record(snapshot_id: str, ts_utc: str, lines: int) -> dict[str, object]:
    rec: dict[str, object] = {
        "snapshot_id": snapshot_id,
        "ts_utc": ts_utc,
        "deltas": {"total_new_lines": lines},
    }
    rec["evidence_sha384"] = compute_record_digest(rec)
    return rec


def test_sha384_canonical_json_is_key_order_invariant() -> None:
    a = {"b": 2, "a": 1, "nested": {"z": True, "y": [1, 2]}}
    b = {"nested": {"y": [1, 2], "z": True}, "a": 1, "b": 2}
    da = sha384_canonical_json(a)
    db = sha384_canonical_json(b)
    assert da == db
    assert len(da) == hashlib.sha384().digest_size * 2
    assert is_valid_sha384_digest(da)
    assert is_valid_sha384_digest(format_sha384_digest(da))


def test_sha384_canonical_json_rejects_nan() -> None:
    with pytest.raises(ValueError):
        sha384_canonical_json({"value": float("nan")})


def test_verify_record_digest_flags_missing_malformed_and_tampered() -> None:
    base = {"snapshot_id": "snap-01", "ts_utc": "2027-01-01T00:00:00Z", "n": 1}
    assert verify_record_digest(base)["status"] == "missing"

    malformed = {**base, "evidence_sha384": "sha384:not-hex"}
    assert verify_record_digest(malformed)["status"] == "malformed"

    signed = _signed_record("snap-01", "2027-01-01T00:00:00Z", 5)
    assert verify_record_digest(signed)["ok"] is True
    assert verify_record_digest(signed)["status"] == "ok"

    tampered = dict(signed)
    tampered["deltas"] = {"total_new_lines": 999}
    res = verify_record_digest(tampered)
    assert res["ok"] is False
    assert res["status"] == "mismatch"


def test_detect_duplicate_records_by_identity_and_canonical_digest() -> None:
    r1 = _signed_record("snap-01", "2027-01-01T00:00:00Z", 1)
    r2 = _signed_record("snap-01", "2027-01-01T00:00:01Z", 2)  # duplicate snapshot_id
    r3 = {"ts_utc": "2027-01-01T00:00:02Z", "payload": "same"}
    r4 = {"payload": "same", "ts_utc": "2027-01-01T00:00:02Z"}  # same canonical digest

    dups = detect_duplicate_records([r1, r2, r3, r4])
    assert len(dups) == 2
    assert dups[0]["index"] == 1
    assert dups[0]["first_index"] == 0
    assert dups[0]["reason"] == "duplicate_snapshot_id"
    assert dups[1]["index"] == 3
    assert dups[1]["first_index"] == 2
    assert dups[1]["reason"] == "duplicate_canonical_sha384"


def test_detect_ordering_violations_reports_exact_index() -> None:
    records = [
        _signed_record("snap-01", "2027-01-01T00:00:01Z", 1),
        _signed_record("snap-03", "2027-01-01T00:00:03Z", 3),
        _signed_record("snap-02", "2027-01-01T00:00:02Z", 2),
    ]
    violations = detect_ordering_violations(records)
    assert len(violations) == 1
    assert violations[0]["index"] == 2
    assert violations[0]["previous_index"] == 1


def test_verify_harvest_evidence_clean_stream_passes() -> None:
    records = [
        _signed_record("snap-01", "2027-01-01T00:00:01Z", 1),
        _signed_record("snap-02", "2027-01-01T00:00:02Z", 2),
    ]
    report = verify_harvest_evidence(records)
    assert report["ok"] is True
    assert report["total_records"] == 2
    assert report["unique_records"] == 2
    assert report["duplicate_count"] == 0
    assert report["digest_issue_count"] == 0
    assert report["ordering_violation_count"] == 0
    assert report["stream_sha384"] == compute_stream_sha384(records)
    assert is_valid_sha384_digest(report["stream_sha384"])


def test_rsi_package_entrypoint_verifies_harvest_evidence() -> None:
    records = [
        _signed_record("snap-01", "2027-01-01T00:00:01Z", 1),
        _signed_record("snap-02", "2027-01-01T00:00:02Z", 2),
    ]
    mod = rsi_pkg.harvest_evidence_verifier
    report = rsi_pkg.verify_harvest_evidence(records)
    assert report["ok"] is True
    assert report["stream_sha384"] == mod.compute_stream_sha384(records)
    assert report["duplicate_count"] == 0
    assert report["digest_issue_count"] == 0
    assert report["ordering_violation_count"] == 0
