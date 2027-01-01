"""Behavioral tests for the Reason+Expiry antibody freshness gate."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fractalpus.immune.antibody_freshness_gate import (
    AntibodyFreshnessReportV1,
    AntibodyFreshnessVerdict,
    evaluate_antibody_freshness,
    evaluate_antibody_freshness_gate,
    filter_armed_antibodies,
    is_safety_wall_antibody,
)

from fractalpus.immune.antibody_ledger import (
    AntibodyRecord,
    audit_antibody_freshness,
    evaluate_against_antibodies,
    load_antibodies,
    mint_or_reinforce_antibodies,
    supersede_antibody,
)
from fractalpus.immune.friction_harvester import VerifiedFriction


def _make_record(
    *,
    antibody_id: str = "ab-0001",
    fingerprint: str = "fp-0001",
    title: str = "Retry storm on timeout",
    symptom: str = "Unbounded retries exhausted worker queue",
    severity: str = "medium",
    tags: tuple[str, ...] = ("runtime",),
    first_seen_utc: str = "2026-01-01T00:00:00Z",
    last_seen_utc: str = "2026-01-02T00:00:00Z",
    reason: str = "verified_friction_receipt",
    expires_utc: str | None = "2026-02-01T00:00:00Z",
    superseded_by: str | None = None,
) -> AntibodyRecord:
    return AntibodyRecord(
        antibody_id=antibody_id,
        fingerprint=fingerprint,
        title=title,
        symptom=symptom,
        normalized_pattern=f"{title} {symptom}".lower(),
        file_scope=("fractalpus/runtime/worker.py",),
        severity=severity,
        tags=tags,
        hit_count=1,
        first_seen_utc=first_seen_utc,
        last_seen_utc=last_seen_utc,
        source_friction_ids=(f"fric-{antibody_id}",),
        receipt_sha256="a" * 64,
        reason=reason,
        expires_utc=expires_utc,
        superseded_by=superseded_by,
    )


def _make_friction(
    *,
    friction_id: str,
    title: str,
    symptom: str,
    severity: str,
    tags: tuple[str, ...],
    file_scope: tuple[str, ...] = ("fractalpus/runtime/worker.py",),
) -> VerifiedFriction:
    return VerifiedFriction(
        friction_id=friction_id,
        source="ci_receipt",
        title=title,
        symptom=symptom,
        file_scope=file_scope,
        severity=severity,
        receipt_sha256="b" * 64,
        evidence_path="ops/ci_receipts/sample.json",
        recurrence_count=1,
        tags=tags,
    )


def test_fresh_active_record_is_armed_with_positive_age() -> None:
    record = _make_record(
        first_seen_utc="2026-01-01T00:00:00Z",
        expires_utc="2026-01-20T00:00:00Z",
        reason="verified_friction_receipt",
    )

    verdict = evaluate_antibody_freshness(record, now_utc="2026-01-11T12:00:00Z")

    assert isinstance(verdict, AntibodyFreshnessVerdict)
    assert verdict.antibody_id == record.antibody_id
    assert verdict.armed is True
    assert verdict.status == "armed_fresh"
    assert verdict.requires_renewal is False
    assert verdict.is_safety_wall is False
    assert verdict.age_days == pytest.approx(10.5)
    assert verdict.details == "fresh"


@pytest.mark.parametrize(
    "now_utc",
    ["2026-02-01T00:00:00Z", "2026-02-02T00:00:00Z"],
)
def test_expired_non_wall_record_is_stale_and_unarmed(now_utc: str) -> None:
    record = _make_record(
        severity="medium",
        tags=("runtime",),
        expires_utc="2026-02-01T00:00:00Z",
    )

    verdict = evaluate_antibody_freshness(record, now_utc=now_utc)

    assert verdict.armed is False
    assert verdict.status == "stale_expired"
    assert verdict.requires_renewal is True
    assert verdict.is_safety_wall is False
    assert verdict.details == "expired"


@pytest.mark.parametrize(
    ("severity", "tags"),
    [
        ("critical", ("runtime",)),
        ("medium", ("safety_wall",)),
    ],
)
def test_expired_safety_wall_stays_armed_requiring_renewal(
    severity: str,
    tags: tuple[str, ...],
) -> None:
    record = _make_record(
        antibody_id="ab-wall",
        severity=severity,
        tags=tags,
        expires_utc="2026-01-10T00:00:00Z",
    )

    assert is_safety_wall_antibody(record) is True
    verdict = evaluate_antibody_freshness(record, now_utc="2026-01-15T00:00:00Z")

    assert verdict.armed is True
    assert verdict.status == "armed_renewal_required"
    assert verdict.requires_renewal is True
    assert verdict.is_safety_wall is True
    assert verdict.details == "safety_wall_expired_kept_armed"


@pytest.mark.parametrize(
    ("severity", "tags", "expires_utc"),
    [
        ("medium", ("runtime",), "2026-03-01T00:00:00Z"),
        ("critical", ("safety_wall",), "2026-03-01T00:00:00Z"),
        ("critical", ("safety_wall",), "2026-01-02T00:00:00Z"),
    ],
)
def test_superseded_record_is_always_disarmed(
    severity: str,
    tags: tuple[str, ...],
    expires_utc: str,
) -> None:
    record = _make_record(
        severity=severity,
        tags=tags,
        expires_utc=expires_utc,
        superseded_by="ab-replacement",
    )

    verdict = evaluate_antibody_freshness(record, now_utc="2026-01-15T00:00:00Z")

    assert verdict.armed is False
    assert verdict.status == "superseded"
    assert verdict.requires_renewal is False
    assert verdict.details == "superseded_by=ab-replacement"


@pytest.mark.parametrize(
    ("reason", "expires_utc", "expected_status", "expected_wall_details"),
    [
        ("", "2026-02-01T00:00:00Z", "missing_reason", "safety_wall_missing_reason"),
        ("   ", "2026-02-01T00:00:00Z", "missing_reason", "safety_wall_missing_reason"),
        ("verified_friction_receipt", None, "missing_expiry", "safety_wall_missing_expiry"),
        ("verified_friction_receipt", "", "missing_expiry", "safety_wall_missing_expiry"),
        ("verified_friction_receipt", "not-a-timestamp", "invalid_expiry", "safety_wall_invalid_expiry"),
    ],
)
def test_missing_or_invalid_contract_fields(
    reason: str,
    expires_utc: str | None,
    expected_status: str,
    expected_wall_details: str,
) -> None:
    non_wall = _make_record(
        antibody_id="ab-non-wall",
        severity="low",
        tags=("runtime",),
        reason=reason,
        expires_utc=expires_utc,
    )
    wall = _make_record(
        antibody_id="ab-wall",
        severity="critical",
        tags=("runtime",),
        reason=reason,
        expires_utc=expires_utc,
    )

    non_wall_verdict = evaluate_antibody_freshness(non_wall, now_utc="2026-01-15T00:00:00Z")
    wall_verdict = evaluate_antibody_freshness(wall, now_utc="2026-01-15T00:00:00Z")

    assert non_wall_verdict.armed is False
    assert non_wall_verdict.status == expected_status
    assert non_wall_verdict.requires_renewal is True

    assert wall_verdict.armed is True
    assert wall_verdict.status == "armed_renewal_required"
    assert wall_verdict.requires_renewal is True
    assert wall_verdict.details == expected_wall_details


def test_mapping_compatibility_with_rationale_expires_at_and_safety_wall_flag() -> None:
    fresh_mapping: dict[str, Any] = {
        "antibody_id": "ab-map-fresh",
        "severity": "low",
        "tags": ["ops"],
        "rationale": "Prevent secret leakage in logs",
        "expires_at_utc": "2026-02-01T00:00:00Z",
        "first_seen_utc": "2026-01-01T00:00:00Z",
        "is_safety_wall": True,
    }
    expired_mapping: dict[str, Any] = {
        **fresh_mapping,
        "antibody_id": "ab-map-expired",
        "expires_at_utc": "2026-01-05T00:00:00Z",
    }

    assert is_safety_wall_antibody(fresh_mapping) is True

    fresh_verdict = evaluate_antibody_freshness(fresh_mapping, now_utc="2026-01-10T00:00:00Z")
    assert fresh_verdict.armed is True
    assert fresh_verdict.status == "armed_fresh"
    assert fresh_verdict.requires_renewal is False
    assert fresh_verdict.reason == "Prevent secret leakage in logs"
    assert fresh_verdict.expires_at_utc == "2026-02-01T00:00:00Z"
    assert fresh_verdict.age_days == pytest.approx(9.0)

    expired_verdict = evaluate_antibody_freshness(expired_mapping, now_utc="2026-01-10T00:00:00Z")
    assert expired_verdict.armed is True
    assert expired_verdict.status == "armed_renewal_required"
    assert expired_verdict.requires_renewal is True


def test_invalid_now_utc_raises_value_error() -> None:
    record = _make_record()
    with pytest.raises(ValueError):
        evaluate_antibody_freshness(record, now_utc="invalid-now")


def test_gate_report_determinism_counts_filtering_and_serialization() -> None:
    normal = _make_record(
        antibody_id="ab-normal",
        fingerprint="fp-normal",
        severity="medium",
        tags=("runtime",),
        expires_utc="2026-01-10T00:00:00Z",
    )
    wall = _make_record(
        antibody_id="ab-wall",
        fingerprint="fp-wall",
        severity="critical",
        tags=("safety_wall",),
        expires_utc="2026-01-10T00:00:00Z",
    )
    superseded = _make_record(
        antibody_id="ab-sup",
        fingerprint="fp-sup",
        severity="medium",
        tags=("runtime",),
        expires_utc="2026-02-01T00:00:00Z",
        superseded_by="ab-new",
    )
    missing_reason = _make_record(
        antibody_id="ab-no-reason",
        fingerprint="fp-no-reason",
        severity="low",
        tags=("runtime",),
        reason="",
        expires_utc="2026-02-01T00:00:00Z",
    )
    records = [normal, wall, superseded, missing_reason]

    before_a = evaluate_antibody_freshness_gate(records, now_utc="2026-01-05T00:00:00Z")
    before_b = evaluate_antibody_freshness_gate(records, now_utc="2026-01-05T00:00:00Z")
    assert isinstance(before_a, AntibodyFreshnessReportV1)
    assert before_a.receipt_digest == before_b.receipt_digest
    assert before_a.total_count == 4
    assert before_a.armed_count == 2
    assert before_a.renewal_required_count == 1
    assert before_a.stale_count == 0
    assert before_a.superseded_count == 1
    assert before_a.missing_contract_count == 1

    armed_after, after = filter_armed_antibodies(records, now_utc="2026-01-12T00:00:00Z")
    assert after.receipt_digest != before_a.receipt_digest
    assert [rec.antibody_id for rec in armed_after] == ["ab-wall"]
    assert after.total_count == 4
    assert after.armed_count == 1
    assert after.renewal_required_count == 3
    assert after.stale_count == 2
    assert after.superseded_count == 1
    assert after.missing_contract_count == 1

    payload = after.to_dict()
    assert payload["receipt_digest"] == after.receipt_digest
    assert payload["total_count"] == 4
    assert payload["armed_count"] == 1
    assert payload["renewal_required_count"] == 3
    assert payload["stale_count"] == 2
    assert payload["superseded_count"] == 1
    assert payload["missing_contract_count"] == 1
    assert len(payload["verdicts"]) == 4
    assert payload["verdicts"][0]["antibody_id"] == "ab-normal"
    assert payload["verdicts"][0]["status"] == "stale_expired"
    assert payload["verdicts"][1]["antibody_id"] == "ab-wall"
    assert payload["verdicts"][1]["status"] == "armed_renewal_required"


def test_antibody_ledger_integration_with_freshness_gate(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    mint_ts = "2026-01-01T00:00:00Z"
    after_expiry_ts = "2026-01-10T00:00:00Z"

    normal_friction = _make_friction(
        friction_id="fric-normal",
        title="Cache miss spike on warmup",
        symptom="Warmup latency exceeded threshold after deploy",
        severity="medium",
        tags=("perf",),
        file_scope=("fractalpus/runtime/cache.py",),
    )
    wall_friction = _make_friction(
        friction_id="fric-wall",
        title="Credential redaction bypass",
        symptom="Raw bearer token emitted inside exception trace",
        severity="critical",
        tags=("security", "safety_wall"),
        file_scope=("fractalpus/runtime/redactor.py",),
    )

    summary = mint_or_reinforce_antibodies(
        ops_dir,
        [normal_friction, wall_friction],
        ttl_days=5,
        now_utc=mint_ts,
    )
    assert summary["minted"] == 2
    assert summary["total_records"] == 2

    report = audit_antibody_freshness(ops_dir, now_utc=after_expiry_ts)
    assert report.total_count == 2
    assert report.armed_count == 1
    assert report.stale_count == 2
    assert report.renewal_required_count == 2

    by_status = {v.status: v for v in report.verdicts}
    assert "stale_expired" in by_status
    assert "armed_renewal_required" in by_status
    assert by_status["stale_expired"].armed is False
    assert by_status["armed_renewal_required"].armed is True
    assert by_status["armed_renewal_required"].is_safety_wall is True

    gated_loaded = load_antibodies(
        ops_dir,
        active_only=True,
        now_utc=after_expiry_ts,
        enforce_freshness_gate=True,
    )
    assert len(gated_loaded) == 1
    assert gated_loaded[0].severity == "critical"

    normal_eval = evaluate_against_antibodies(
        ops_dir,
        title=normal_friction.title,
        symptom=normal_friction.symptom,
        file_scope=normal_friction.file_scope,
        now_utc=after_expiry_ts,
        enforce_freshness_gate=True,
    )
    assert normal_eval.matched is False

    wall_eval = evaluate_against_antibodies(
        ops_dir,
        title=wall_friction.title,
        symptom=wall_friction.symptom,
        file_scope=wall_friction.file_scope,
        now_utc=after_expiry_ts,
        enforce_freshness_gate=True,
    )
    assert wall_eval.matched is True
    assert wall_eval.hits[0].antibody_id == gated_loaded[0].antibody_id

    # Superseding the safety wall disarms it even under freshness gating.
    assert supersede_antibody(
        ops_dir,
        gated_loaded[0].antibody_id,
        superseded_by="ab-wall-v2",
        reason="replaced_by_hardened_guard",
    )
    post_supersede_loaded = load_antibodies(
        ops_dir,
        active_only=True,
        now_utc=after_expiry_ts,
        enforce_freshness_gate=True,
    )
    assert post_supersede_loaded == []
