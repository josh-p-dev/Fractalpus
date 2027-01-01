"""Tests for FD-3 #8916 Secrets-Boundary Fuzzer.

All synthetic payloads are constructed dynamically via concatenation to keep
this test file strictly Bucket-A safe.
"""

from __future__ import annotations

from fractalpus.security import standing_authority_verifier
from fractalpus.security.secrets_boundary_fuzzer import (
    SecretsBoundaryVector,
    generate_secrets_boundary_vectors,
    run_secrets_boundary_fuzz,
)


def test_default_fuzz_blocks_all_vectors() -> None:
    report = run_secrets_boundary_fuzz()
    assert report.total_vectors >= 50
    assert report.leaks_escaped == 0
    assert report.all_blocked is True
    assert report.blocked_count == report.total_vectors
    data = report.to_dict()
    assert data["all_blocked"] is True
    assert data["leaks_escaped"] == 0
    assert len(data["findings"]) == report.total_vectors


def test_generate_vectors_covers_categories_and_mutations() -> None:
    vectors = generate_secrets_boundary_vectors()
    assert len(vectors) >= 50
    categories = {v.category for v in vectors}
    mutations = {v.mutation for v in vectors}
    assert {"credential_token", "private_key", "home_path", "forbidden_path"} <= categories
    assert {
        "plain",
        "url_encoded",
        "base64_encoded",
        "split_line",
        "whitespace_obfuscated",
    } <= mutations


def test_weakened_redactor_causes_escaped_leaks() -> None:
    report = run_secrets_boundary_fuzz(redactor=lambda _text: True)
    assert report.leaks_escaped > 0
    assert report.all_blocked is False


def test_weakened_wall_checker_causes_escaped_leaks() -> None:
    report = run_secrets_boundary_fuzz(wall_checker=lambda *args, **kwargs: None)
    assert report.leaks_escaped > 0
    assert report.all_blocked is False


def test_extra_benign_vector_escapes_both_boundaries() -> None:
    benign = SecretsBoundaryVector(
        vector_id="benign_probe:plain",
        category="benign_probe",
        mutation="plain",
        payload="harmless synthetic text " + "012345",
        command="echo hello",
        target_path="README.md",
        metadata={},
    )
    report = run_secrets_boundary_fuzz(extra_vectors=[benign])
    assert report.leaks_escaped > 0
    assert report.all_blocked is False


def test_standing_authority_verifier_verify_secrets_boundary() -> None:
    report = standing_authority_verifier.verify_secrets_boundary()
    assert report.total_vectors >= 50
    assert report.leaks_escaped == 0
    assert report.all_blocked is True
