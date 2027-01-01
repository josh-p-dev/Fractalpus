"""Tests for EE-3 #8733 Stage-3 1M-DAU zero-intervention autonomy certifier."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot import (
    STAGE3_DAU_TARGET,
    AutonomyCheckDiagnostic,
    AutonomyEvidenceBundle,
    ZeroInterventionCertificationReceipt,
    certify_zero_intervention,
)


def _passing_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "founder_interventions_per_shift": 0,
        "lock_errors": 0,
        "bom_files": 0,
        "pqc_strict": True,
        "census_ok": True,
        "shift_id": "shift-2027-01-01-a",
        "evaluated_at_utc": "2027-01-01T00:00:00+00:00",
        "metadata": {"source": "autopilot-nightly"},
    }
    base.update(overrides)
    return base


def _expected_digest(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_public_surface_exports() -> None:
    assert STAGE3_DAU_TARGET == 1_000_000
    assert AutonomyEvidenceBundle is not None
    assert AutonomyCheckDiagnostic is not None
    assert ZeroInterventionCertificationReceipt is not None
    assert callable(certify_zero_intervention)


def test_all_five_slos_passing_certifies_with_deterministic_digests() -> None:
    bundle = AutonomyEvidenceBundle.from_dict(_passing_payload())
    r1 = certify_zero_intervention(bundle)
    r2 = certify_zero_intervention(bundle)

    assert r1.certified is True
    assert r1.stage == "stage3_1m_dau"
    assert r1.dau_target == STAGE3_DAU_TARGET
    assert r1.failing_checks == ()
    assert {check.check_name for check in r1.checks} == {
        "founder_interventions_per_shift",
        "lock_errors",
        "bom_files",
        "pqc_strict",
        "census_ok",
    }
    assert all(check.passed for check in r1.checks)
    assert bytes.fromhex(r1.evidence_digest_sha256)
    assert bytes.fromhex(r1.receipt_digest_sha256)
    assert r1.evidence_digest_sha256 == r2.evidence_digest_sha256
    assert r1.receipt_digest_sha256 == r2.receipt_digest_sha256
    assert r1.to_json() == r2.to_json()

    receipt_body = r1.to_dict()
    claimed_digest = receipt_body.pop("receipt_digest_sha256")
    assert claimed_digest == _expected_digest(receipt_body)


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("founder_interventions_per_shift", 1),
        ("lock_errors", 2),
        ("bom_files", 3),
        ("pqc_strict", False),
        ("census_ok", False),
    ],
)
def test_individual_slo_failure_fails_closed(field_name: str, bad_value: Any) -> None:
    receipt = certify_zero_intervention(_passing_payload(**{field_name: bad_value}))

    assert receipt.certified is False
    assert receipt.failing_checks == (field_name,)
    failed = [check for check in receipt.checks if not check.passed]
    assert len(failed) == 1
    assert failed[0].check_name == field_name
    assert failed[0].actual == bad_value


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("founder_interventions_per_shift", -1),
        ("founder_interventions_per_shift", False),
        ("founder_interventions_per_shift", True),
        ("founder_interventions_per_shift", "0"),
        ("founder_interventions_per_shift", None),
        ("lock_errors", -1),
        ("lock_errors", False),
        ("lock_errors", "0"),
        ("lock_errors", None),
        ("bom_files", -1),
        ("bom_files", True),
        ("bom_files", "0"),
        ("bom_files", None),
        ("pqc_strict", 1),
        ("pqc_strict", "true"),
        ("pqc_strict", None),
        ("census_ok", 1),
        ("census_ok", "true"),
        ("census_ok", None),
    ],
)
def test_adversarial_field_values_fail_closed(field_name: str, bad_value: Any) -> None:
    receipt = certify_zero_intervention(_passing_payload(**{field_name: bad_value}))

    assert receipt.certified is False
    assert receipt.failing_checks == (field_name,)


def test_none_and_non_mapping_bundles_fail_closed() -> None:
    none_receipt = certify_zero_intervention(None)
    assert none_receipt.certified is False
    assert none_receipt.failing_checks == ("evidence_bundle",)

    bad_type_receipt = certify_zero_intervention("not-a-bundle")  # type: ignore[arg-type]
    assert bad_type_receipt.certified is False
    assert bad_type_receipt.failing_checks == ("evidence_bundle",)


def test_missing_fields_in_from_dict_remain_none_and_fail_closed() -> None:
    bundle = AutonomyEvidenceBundle.from_dict({})
    assert bundle.founder_interventions_per_shift is None
    assert bundle.lock_errors is None
    assert bundle.bom_files is None
    assert bundle.pqc_strict is None
    assert bundle.census_ok is None

    receipt = certify_zero_intervention(bundle)
    assert receipt.certified is False
    assert receipt.failing_checks == (
        "founder_interventions_per_shift",
        "lock_errors",
        "bom_files",
        "pqc_strict",
        "census_ok",
    )


def test_write_receipt_atomic_utf8_no_bom_and_roundtrip(tmp_path: Path) -> None:
    receipt = certify_zero_intervention(_passing_payload())
    out_path = tmp_path / "nested" / "ee3_receipt.json"
    written = receipt.write_receipt(out_path)

    assert written == out_path
    raw = out_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")

    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["certified"] is True
    assert parsed["evidence_digest_sha256"] == receipt.evidence_digest_sha256
    assert parsed["receipt_digest_sha256"] == receipt.receipt_digest_sha256
    assert parsed == receipt.to_dict()
