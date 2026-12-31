"""Edge-case behavioral tests for federation_consent capsule_guard and federation_gate."""

from __future__ import annotations

import math

import pytest

from fractalpus.federation_consent.capsule_guard import (
    build_federation_capsule,
    scan_federation_capsule,
    validate_proof_carrying_capsule,
    verify_federation_capsule,
)
from fractalpus.federation_consent.consent_store import ConsentRecord
from fractalpus.federation_consent.federation_gate import (
    ConsentGatedFederation,
    _check_consent_and_peer,
    _safe_allowed_peer_refs,
)


def _valid_capsule() -> dict[str, object]:
    return build_federation_capsule(
        kind="research_pack",
        producer_repo_slug="example-org/example-repo",
        title="Safe summary pack",
        payload={"summary": "clean behavioral test payload"},
        tags=["research", "safe"],
        created_utc="2026-12-31T00:00:00Z",
    )


def test_build_capsule_rejects_non_finite_floats() -> None:
    for bad_float in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            build_federation_capsule(
                kind="research_pack",
                producer_repo_slug="example-org/example-repo",
                title="Bad float payload",
                payload={"score": bad_float},
            )


def test_build_capsule_rejects_invalid_tags() -> None:
    bad_tags_cases: list[object] = [
        "single-string",
        b"bytes-tag",
        123,
        None,
        [1, 2],
        ["valid", "   "],
        [True],
    ]
    for bad_tags in bad_tags_cases:
        with pytest.raises((TypeError, ValueError)):
            build_federation_capsule(
                kind="research_pack",
                producer_repo_slug="example-org/example-repo",
                title="Bad tags",
                payload={"ok": True},
                tags=bad_tags,  # type: ignore[arg-type]
            )


def test_scan_capsule_handles_non_finite_floats_without_crashing() -> None:
    report = scan_federation_capsule({"metric": math.nan, "limit": math.inf})
    assert isinstance(report.payload_sha256, str)
    assert len(report.payload_sha256) == 64
    assert isinstance(report.merkle_leaf_hash, str)


def test_verify_capsule_rejects_malformed_capsules() -> None:
    for bad in (None, "not-a-dict", [1, 2, 3], 42, True):
        ok, reason, _ = verify_federation_capsule(bad)  # type: ignore[arg-type]
        assert not ok
        assert reason == "invalid_capsule_type"


def test_verify_capsule_rejects_non_finite_payload_and_blank_tags() -> None:
    cap = _valid_capsule()
    cap["payload"] = {"metric": math.nan}
    ok, reason, _ = verify_federation_capsule(cap)
    assert not ok
    assert reason == "non_canonical_capsule"

    cap_blank_tag = _valid_capsule()
    cap_blank_tag["tags"] = ["ok", "  "]
    ok, reason, _ = verify_federation_capsule(cap_blank_tag)
    assert not ok
    assert reason == "invalid_field:tags"


def test_verify_capsule_rejects_bad_schema_version_type() -> None:
    for bad_sv in (1.0, True, None, ["1.0"], "2.0"):
        cap = _valid_capsule()
        cap["schema_version"] = bad_sv
        ok, reason, _ = verify_federation_capsule(cap)
        assert not ok
        assert reason == "invalid_schema_version"


def test_validate_proof_carrying_capsule_rejects_non_mapping() -> None:
    ok, reason, _ = validate_proof_carrying_capsule(None)  # type: ignore[arg-type]
    assert not ok
    assert reason == "invalid_capsule_type"


def test_check_consent_and_peer_fails_closed_on_malformed_records() -> None:
    ok, reason = _check_consent_and_peer(None, "org/repo")  # type: ignore[arg-type]
    assert not ok
    assert reason == "consent_missing"

    airgap = ConsentRecord(
        consent_state="granted",
        enabled=True,
        scope="all_repos",
        source="airgap_override",
        allowed_peer_repos=(),
    )
    ok, reason = _check_consent_and_peer(airgap, "org/repo")
    assert not ok
    assert reason == "airgap_blocked"

    revoked = ConsentRecord(
        consent_state="revoked",
        enabled=False,
        scope="all_repos",
        source="project",
        allowed_peer_repos=(),
    )
    ok, reason = _check_consent_and_peer(revoked, "org/repo")
    assert not ok
    assert reason == "consent_revoked"

    non_bool_enabled = ConsentRecord(
        consent_state="granted",
        enabled=1,  # type: ignore[arg-type]
        scope="all_repos",
        source="project",
        allowed_peer_repos=(),
    )
    ok, reason = _check_consent_and_peer(non_bool_enabled, "org/repo")
    assert not ok
    assert reason == "consent_granted"

    blank_scope = ConsentRecord(
        consent_state="granted",
        enabled=True,
        scope="   ",
        source="project",
        allowed_peer_repos=(),
    )
    ok, reason = _check_consent_and_peer(blank_scope, "org/repo")
    assert not ok
    assert reason == "invalid_consent_scope"


def test_safe_allowed_peer_refs_rejects_string_and_non_string_entries() -> None:
    assert _safe_allowed_peer_refs(None) == set()
    assert _safe_allowed_peer_refs("org/repo") == set()
    assert _safe_allowed_peer_refs(b"org/repo") == set()
    assert _safe_allowed_peer_refs(["", "   ", 123, None, True]) == set()
    assert _safe_allowed_peer_refs(["example-org/example-repo"]) == {"example-org/example-repo"}


def test_export_capsule_blocks_when_consent_missing(tmp_path) -> None:
    gate = ConsentGatedFederation()
    cap = _valid_capsule()
    receipt = gate.export_capsule(
        tmp_path,
        cap,
        federation_dir=tmp_path / "fed",
        global_consent_path=tmp_path / "missing_global.json",
    )
    assert receipt.status == "BLOCKED"
    assert receipt.bytes_written == 0
    assert not (tmp_path / "fed").exists()
