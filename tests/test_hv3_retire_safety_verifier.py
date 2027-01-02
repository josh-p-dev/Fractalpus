"""Behavioral tests for fractalpus.rsi.retire_safety_verifier (HV-3 #9378)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.rsi.retire_safety_verifier import (
    verify_retire_batch,
    verify_retire_candidate,
)

NOW = "2027-01-15T12:00:00Z"


def _valid_tombstone(target: str = "rules/old_rule.md") -> dict[str, str]:
    return {
        "target": target,
        "reason": "superseded by gate",
        "timestamp": "2027-01-10T08:00:00Z",
        "digest": "abc123def456",
    }


def test_accepts_valid_tombstone_with_no_leases() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    assert report["passed"] is True
    assert report["violations"] == []
    assert report["violation_codes"] == []
    assert isinstance(report["digest"], str) and len(report["digest"]) == 64


def test_rejects_unexpired_lease() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[{"target": "rules/old_rule.md", "expires_at": "2027-01-20T00:00:00Z", "holder": "worker-1"}],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    assert report["passed"] is False
    assert "active_lease_unexpired" in report["violation_codes"]


def test_rejects_active_status_lease_even_if_expired() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[{"status": "active", "expires_at": "2027-01-01T00:00:00Z", "holder": "worker-2"}],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    assert report["passed"] is False
    assert "active_lease_status" in report["violation_codes"]


def test_rejects_lease_missing_expiry_and_release() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[{"holder": "worker-3"}],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    assert report["passed"] is False
    assert "lease_expiry_missing" in report["violation_codes"]


def test_rejects_lease_with_invalid_expiry_and_non_finite() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[{"expires_at": "not-a-date"}, {"expires_at": float("nan")}],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    assert report["passed"] is False
    assert report["violation_codes"] == ["lease_expiry_invalid"]
    assert len(report["violations"]) == 2


def test_accepts_expired_and_released_leases() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[
            {"expires_at": "2027-01-01T00:00:00Z"},
            {"status": "active", "released": True, "expires_at": "2027-02-01T00:00:00Z"},
            {"status": "released", "expires_at": "2027-03-01T00:00:00Z"},
        ],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    assert report["passed"] is True
    assert report["violations"] == []


def test_rejects_missing_tombstone() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[],
        tombstone=None,
        now_utc=NOW,
    )
    assert report["passed"] is False
    assert "tombstone_missing" in report["violation_codes"]


def test_rejects_mismatched_and_incomplete_tombstone() -> None:
    report = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[],
        tombstone={"target": "rules/other.md", "reason": "", "timestamp": "bad-ts"},
        now_utc=NOW,
    )
    assert report["passed"] is False
    codes = set(report["violation_codes"])
    assert "tombstone_field_missing" in codes
    assert "tombstone_target_mismatch" in codes
    assert "tombstone_timestamp_invalid" in codes


def test_accepts_valid_tombstone_file_and_rejects_missing_file(tmp_path: Path) -> None:
    tomb_file = tmp_path / "tombstone.json"
    tomb_file.write_text(json.dumps(_valid_tombstone()), encoding="utf-8")
    ok_report = verify_retire_candidate(
        target="rules/old_rule.md",
        tombstone=tomb_file,
        now_utc=NOW,
    )
    assert ok_report["passed"] is True

    miss_report = verify_retire_candidate(
        target="rules/old_rule.md",
        tombstone=tmp_path / "missing.json",
        now_utc=NOW,
    )
    assert miss_report["passed"] is False
    assert "tombstone_file_missing" in miss_report["violation_codes"]


def test_determinism_identical_inputs_identical_digest() -> None:
    r1 = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[{"expires_at": "2027-01-20T00:00:00Z"}],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    r2 = verify_retire_candidate(
        target="rules/old_rule.md",
        leases=[{"expires_at": "2027-01-20T00:00:00Z"}],
        tombstone=_valid_tombstone(),
        now_utc=NOW,
    )
    assert r1 == r2
    assert r1["digest"] == r2["digest"]


def test_batch_verification_aggregates_pass_and_fail() -> None:
    batch = verify_retire_batch(
        [
            {"candidate_id": "c1", "target": "a.md", "leases": [], "tombstone": _valid_tombstone("a.md")},
            {"candidate_id": "c2", "target": "b.md", "leases": [], "tombstone": None},
        ],
        now_utc=NOW,
    )
    assert batch["total"] == 2
    assert batch["passed_count"] == 1
    assert batch["failed_count"] == 1
    assert batch["passed"] is False
    assert isinstance(batch["digest"], str) and len(batch["digest"]) == 64


def test_live_entrypoint_cli_retire_verify_single_and_batch(
    tmp_path: Path,
    capsys: object,
) -> None:
    import fractalpus.rsi as rsi_pkg
    from fractalpus.rsi.cli import main as rsi_main

    assert rsi_pkg.verify_retire_candidate is verify_retire_candidate
    assert rsi_pkg.verify_retire_batch is verify_retire_batch

    tomb_file = tmp_path / "tomb.json"
    tomb_file.write_text(json.dumps(_valid_tombstone()), encoding="utf-8")

    rc_ok = rsi_main(
        [
            "retire-verify",
            "--target",
            "rules/old_rule.md",
            "--tombstone-file",
            str(tomb_file),
            "--now-utc",
            NOW,
            "--json",
        ]
    )
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert out_ok["command"] == "retire-verify"
    assert out_ok["passed"] is True
    assert out_ok["violation_codes"] == []

    batch_file = tmp_path / "batch.json"
    batch_file.write_text(
        json.dumps(
            [
                {
                    "candidate_id": "ok-1",
                    "target": "rules/old_rule.md",
                    "leases": [],
                    "tombstone": _valid_tombstone(),
                },
                {
                    "candidate_id": "bad-1",
                    "target": "rules/old_rule.md",
                    "leases": [{"status": "active", "holder": "w1"}],
                    "tombstone": _valid_tombstone(),
                },
            ]
        ),
        encoding="utf-8",
    )
    rc_fail = rsi_main(["retire-verify", "--input-file", str(batch_file), "--now-utc", NOW, "--json"])
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert out_fail["passed"] is False
    assert out_fail["total"] == 2
    assert out_fail["failed_count"] == 1
    assert "active_lease" in out_fail["results"][1]["violation_codes"]
