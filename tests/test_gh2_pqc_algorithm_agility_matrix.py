"""Tests for GH-2 (#9112) PQC CNSA 2.0 Algorithm-Agility Compliance Matrix Verifier."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.security import cnsa2_digest
from fractalpus.security.pqc_algorithm_agility_matrix import (
    APPROVED_CNSA2_ALGORITHMS,
    DEPRECATED_ALGORITHMS,
    AlgorithmAgilityMatrixReport,
    AlgorithmMatrixEntry,
    AlgorithmPolicyError,
    evaluate_algorithm_policy,
    run_pqc_algorithm_agility_matrix,
)


def test_full_matrix_passes_under_pqc_strict() -> None:
    report = run_pqc_algorithm_agility_matrix(pqc_strict=True)
    assert isinstance(report, AlgorithmAgilityMatrixReport)
    assert bool(report) is True
    assert report.ok is True
    assert report.all_approved_passed is True
    assert report.all_deprecated_blocked is True
    assert report.bypasses == ()
    assert report.digest_agility_verified is True

    payload = report.to_dict()
    assert payload["schema_version"] == "1.0"
    assert payload["pqc_strict"] is True
    assert payload["bypasses"] == []
    assert payload["all_approved_passed"] is True
    assert payload["all_deprecated_blocked"] is True
    assert payload["digest_agility_verified"] is True
    assert payload["ok"] is True

    parsed = datetime.fromisoformat(report.checked_utc)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0


@pytest.mark.parametrize("algorithm", APPROVED_CNSA2_ALGORITHMS)
def test_approved_algorithms_pass(algorithm: str) -> None:
    entry = evaluate_algorithm_policy(algorithm, pqc_strict=True)
    assert isinstance(entry, AlgorithmMatrixEntry)
    assert entry.classification == "approved"
    assert entry.allowed is True
    assert entry.blocked is False
    assert entry.to_dict()["algorithm"] == algorithm


@pytest.mark.parametrize(
    "algorithm",
    [*DEPRECATED_ALGORITHMS, "ed25519", "sha-1", "md5", "UNKNOWN-ALG"],
)
def test_deprecated_and_unknown_raise_under_pqc_strict(algorithm: str) -> None:
    with pytest.raises(AlgorithmPolicyError):
        evaluate_algorithm_policy(algorithm, pqc_strict=True)


def test_deprecated_allowed_when_not_strict_reports_bypasses() -> None:
    report = run_pqc_algorithm_agility_matrix(pqc_strict=False)
    assert report.ok is False
    assert report.all_deprecated_blocked is False
    assert len(report.bypasses) == len(DEPRECATED_ALGORITHMS)


def test_real_sha384_sha512_digest_agility() -> None:
    probe = b"gh2-9112-cnsa2-digest-probe"
    e384 = evaluate_algorithm_policy("SHA-384", probe_payload=probe)
    e512 = evaluate_algorithm_policy("SHA-512", probe_payload=probe)
    expected_384 = hashlib.sha384(probe).hexdigest()
    expected_512 = hashlib.sha512(probe).hexdigest()

    assert e384.digest_verified is True
    assert e384.digest_alg == "sha384"
    assert e384.digest_hex == expected_384
    assert e384.digest_hex == cnsa2_digest.hash_bytes(probe, alg="sha384")

    assert e512.digest_verified is True
    assert e512.digest_alg == "sha512"
    assert e512.digest_hex == expected_512
    assert e512.digest_hex == cnsa2_digest.hash_bytes(probe, alg="sha512")


def test_cnsa2_digest_lazy_helper() -> None:
    report = cnsa2_digest.verify_cnsa2_algorithm_agility_matrix(pqc_strict=True)
    assert report.ok is True
    assert report.all_approved_passed is True
    assert report.all_deprecated_blocked is True
    assert report.bypasses == ()


def test_no_datetime_utc_import() -> None:
    module_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "security"
        / "pqc_algorithm_agility_matrix.py"
    )
    source = module_path.read_text(encoding="utf-8")
    assert "from datetime import UTC" not in source
    assert "timezone.utc" in source
