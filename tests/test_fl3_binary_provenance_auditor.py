"""Unit and integration tests for FL-3 #8968 binary provenance auditor."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover.binary_hotswap_guard import (
    atomic_hotswap_binary,
    compute_file_sha384,
)
from fractalpus.native_cutover.binary_provenance_auditor import (
    BinaryProvenanceAuditResult,
    audit_binary_provenance,
    build_provenance_signing_payload,
    current_target_triple,
)
from fractalpus.security.pqc_crypto import (
    KeyPair,
    generate_keypair,
    sign_envelope,
)

_SAMPLE_COMMIT_SHA1 = "a" * 40
_SAMPLE_COMMIT_SHA256 = "b" * 64
_SAMPLE_BUILDER_ID = "ci/release-builder"
_SAMPLE_BUILT_UTC = "2027-01-01T00:00:00Z"
_TARGET_TRIPLE_RE = re.compile(r"^[a-z0-9_]+-[a-z0-9_]+-[a-z0-9_]+(?:-[a-z0-9_]+)?$")


@pytest.fixture(scope="module")
def pqc_keypair() -> KeyPair:
    """Real NIST FIPS 205 SLH-DSA-SHAKE-256f keypair shared across the module."""
    return generate_keypair("slh-dsa-shake-256f")


@pytest.fixture(scope="module")
def sign_manifest(pqc_keypair: KeyPair):
    """Return a helper that signs canonical manifest bytes with a small payload cache."""
    cache: dict[bytes, dict[str, Any]] = {}

    def _sign(manifest_fields: dict[str, Any]) -> dict[str, Any]:
        payload = build_provenance_signing_payload(manifest_fields)
        if payload not in cache:
            envelope = sign_envelope(
                payload,
                pqc_keypair,
                created_utc=_SAMPLE_BUILT_UTC,
            )
            cache[payload] = envelope.to_dict()
        signed = dict(manifest_fields)
        signed["signature_envelope"] = dict(cache[payload])
        return signed

    return _sign


def _make_manifest(
    binary_path: Path,
    *,
    target_triple: str | None = None,
    commit_sha: str = _SAMPLE_COMMIT_SHA1,
    builder_id: str = _SAMPLE_BUILDER_ID,
    built_utc: str = _SAMPLE_BUILT_UTC,
    manifest_version: str = "1.0",
) -> dict[str, Any]:
    """Build an unsigned provenance manifest dictionary for ``binary_path``."""
    return {
        "manifest_version": manifest_version,
        "binary_name": binary_path.name,
        "sha384": compute_file_sha384(binary_path),
        "target_triple": target_triple or current_target_triple(),
        "commit_sha": commit_sha,
        "builder_id": builder_id,
        "built_utc": built_utc,
    }


def test_current_target_triple_is_normalized_lowercase() -> None:
    triple = current_target_triple()
    assert triple == triple.lower()
    assert triple == triple.strip()
    assert _TARGET_TRIPLE_RE.fullmatch(triple) is not None


def test_valid_manifest_dict_and_json_file_pass(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "native-tool.bin"
    binary.write_bytes(b"verified-native-binary-payload-v1")
    manifest = sign_manifest(_make_manifest(binary))

    result_dict = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
        expected_target_triple=current_target_triple(),
        expected_sha384=manifest["sha384"],
        allowed_builders=[_SAMPLE_BUILDER_ID],
    )
    assert isinstance(result_dict, BinaryProvenanceAuditResult)
    assert result_dict.ok is True
    assert result_dict.error_code is None
    assert result_dict.sha384 == manifest["sha384"]
    assert result_dict.target_triple == current_target_triple()
    assert result_dict.commit_sha == _SAMPLE_COMMIT_SHA1
    assert result_dict.builder_id == _SAMPLE_BUILDER_ID
    assert result_dict.checks
    assert all(result_dict.checks.values())

    manifest_file = tmp_path / "provenance.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    result_file = audit_binary_provenance(
        binary,
        manifest_file,
        public_key=pqc_keypair.public_key,
        expected_target_triple=current_target_triple(),
    )
    assert result_file.ok is True
    assert result_file.error_code is None
    assert all(result_file.checks.values())


def test_valid_manifest_supports_sha256_commit_sha(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "native-sha256-commit.bin"
    binary.write_bytes(b"binary-with-sha256-commit")
    manifest = sign_manifest(_make_manifest(binary, commit_sha=_SAMPLE_COMMIT_SHA256))

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
    )
    assert result.ok is True
    assert result.commit_sha == _SAMPLE_COMMIT_SHA256


def test_result_to_dict_is_json_serializable(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "serializable.bin"
    binary.write_bytes(b"serializable-binary-content")
    manifest = sign_manifest(_make_manifest(binary))

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
    )
    payload = result.to_dict()
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    assert decoded["ok"] is True
    assert decoded["error_code"] is None
    assert decoded["sha384"] == manifest["sha384"]
    assert decoded["checks"] == result.checks


def test_tampered_binary_fails_sha384_mismatch(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "tampered.bin"
    binary.write_bytes(b"original-clean-bytes")
    manifest = sign_manifest(_make_manifest(binary))
    binary.write_bytes(b"tampered-corrupted-bytes")

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
    )
    assert result.ok is False
    assert result.error_code == "SHA384_MISMATCH"
    assert result.checks["binary_sha384_match"] is False


def test_mismatched_expected_sha384_fails_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "expected-mismatch.bin"
    binary.write_bytes(b"clean-binary-bytes")
    manifest = sign_manifest(_make_manifest(binary))
    wrong_sha384 = "0" * 96

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
        expected_sha384=wrong_sha384,
    )
    assert result.ok is False
    assert result.error_code == "SHA384_MISMATCH"


def test_mismatched_target_triple_fails_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "triple-mismatch.bin"
    binary.write_bytes(b"target-triple-test-binary")
    manifest = sign_manifest(_make_manifest(binary, target_triple="aarch64-apple-darwin"))

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
        expected_target_triple="x86_64-unknown-linux-gnu",
    )
    assert result.ok is False
    assert result.error_code == "TARGET_TRIPLE_MISMATCH"
    assert result.checks["target_triple_match"] is False


def test_missing_and_malformed_commit_sha_fail_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "commit-sha.bin"
    binary.write_bytes(b"commit-sha-check-binary")

    missing_manifest = _make_manifest(binary)
    del missing_manifest["commit_sha"]
    res_missing = audit_binary_provenance(
        binary,
        missing_manifest,
        public_key=pqc_keypair.public_key,
    )
    assert res_missing.ok is False
    assert res_missing.error_code == "MANIFEST_INVALID"

    malformed_manifest = sign_manifest(_make_manifest(binary, commit_sha="not-a-valid-sha"))
    res_malformed = audit_binary_provenance(
        binary,
        malformed_manifest,
        public_key=pqc_keypair.public_key,
    )
    assert res_malformed.ok is False
    assert res_malformed.error_code == "INVALID_COMMIT_SHA"
    assert res_malformed.checks["commit_sha_valid"] is False


def test_missing_and_disallowed_builder_id_fail_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "builder-id.bin"
    binary.write_bytes(b"builder-check-binary")

    missing_builder = _make_manifest(binary)
    del missing_builder["builder_id"]
    res_missing = audit_binary_provenance(
        binary,
        missing_builder,
        public_key=pqc_keypair.public_key,
    )
    assert res_missing.ok is False
    assert res_missing.error_code == "MANIFEST_INVALID"

    disallowed = sign_manifest(_make_manifest(binary, builder_id="untrusted/fork-builder"))
    res_disallowed = audit_binary_provenance(
        binary,
        disallowed,
        public_key=pqc_keypair.public_key,
        allowed_builders=[_SAMPLE_BUILDER_ID],
    )
    assert res_disallowed.ok is False
    assert res_disallowed.error_code == "BUILDER_NOT_ALLOWED"
    assert res_disallowed.checks["builder_id_valid"] is False


@pytest.mark.parametrize(
    ("field_name", "tampered_value"),
    [
        ("built_utc", "2027-01-02T00:00:00Z"),
        ("builder_id", "ci/attacker-builder"),
    ],
)
def test_tampered_manifest_field_after_signing_fails_signature(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
    field_name: str,
    tampered_value: str,
) -> None:
    binary = tmp_path / "tampered-manifest.bin"
    binary.write_bytes(b"signed-binary-immutable")
    manifest = sign_manifest(_make_manifest(binary))
    manifest[field_name] = tampered_value

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
    )
    assert result.ok is False
    assert result.error_code == "SIGNATURE_INVALID"
    assert result.checks["signature_valid"] is False


def test_missing_signature_and_missing_public_key_fail_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    binary = tmp_path / "sig-presence.bin"
    binary.write_bytes(b"signature-presence-check")
    unsigned_manifest = _make_manifest(binary)

    res_missing_sig = audit_binary_provenance(
        binary,
        unsigned_manifest,
        public_key=pqc_keypair.public_key,
        require_signature=True,
    )
    assert res_missing_sig.ok is False
    assert res_missing_sig.error_code == "MISSING_SIGNATURE"

    res_optional_sig = audit_binary_provenance(
        binary,
        unsigned_manifest,
        require_signature=False,
    )
    assert res_optional_sig.ok is True
    assert res_optional_sig.checks["signature_valid"] is True

    signed_manifest = sign_manifest(unsigned_manifest)
    res_missing_pk = audit_binary_provenance(
        binary,
        signed_manifest,
        public_key=None,
    )
    assert res_missing_pk.ok is False
    assert res_missing_pk.error_code == "MISSING_PUBLIC_KEY"


def test_deprecated_ed25519_envelope_blocked_under_pqc_strict(
    tmp_path: Path,
    pqc_keypair: KeyPair,
) -> None:
    binary = tmp_path / "deprecated-alg.bin"
    binary.write_bytes(b"legacy-ed25519-check")
    manifest = _make_manifest(binary)
    payload_sha256 = hashlib.sha256(build_provenance_signing_payload(manifest)).hexdigest()
    manifest["signature_envelope"] = {
        "version": "2",
        "alg": "ed25519",
        "key_id": pqc_keypair.key_id,
        "payload_sha256": payload_sha256,
        "signature_b64": base64.b64encode(b"legacy-sig-placeholder").decode("ascii"),
        "created_utc": _SAMPLE_BUILT_UTC,
    }

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
        pqc_strict=True,
    )
    assert result.ok is False
    assert result.error_code == "DEPRECATED_ALG_BLOCKED"


def test_malformed_signature_envelope_fails_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
) -> None:
    binary = tmp_path / "malformed-env.bin"
    binary.write_bytes(b"malformed-envelope-check")
    manifest = _make_manifest(binary)
    manifest["signature_envelope"] = {"version": "2", "alg": "slh-dsa-shake-256f"}

    result = audit_binary_provenance(
        binary,
        manifest,
        public_key=pqc_keypair.public_key,
    )
    assert result.ok is False
    assert result.error_code == "MALFORMED_ENVELOPE"


def test_unreadable_missing_binary_fails_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
) -> None:
    missing_binary = tmp_path / "does-not-exist.bin"
    manifest = {
        "manifest_version": "1.0",
        "sha384": "c" * 96,
        "target_triple": current_target_triple(),
        "commit_sha": _SAMPLE_COMMIT_SHA1,
        "builder_id": _SAMPLE_BUILDER_ID,
        "built_utc": _SAMPLE_BUILT_UTC,
    }

    result = audit_binary_provenance(
        missing_binary,
        manifest,
        public_key=pqc_keypair.public_key,
    )
    assert result.ok is False
    assert result.error_code == "BINARY_UNREADABLE"


def test_malformed_manifests_fail_closed(
    tmp_path: Path,
    pqc_keypair: KeyPair,
) -> None:
    binary = tmp_path / "malformed-manifest.bin"
    binary.write_bytes(b"malformed-manifest-check")

    invalid_json_file = tmp_path / "invalid.json"
    invalid_json_file.write_text("{not-json", encoding="utf-8")
    res_json = audit_binary_provenance(
        binary,
        invalid_json_file,
        public_key=pqc_keypair.public_key,
    )
    assert res_json.ok is False
    assert res_json.error_code == "MANIFEST_INVALID"

    list_json_file = tmp_path / "list.json"
    list_json_file.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
    res_list = audit_binary_provenance(
        binary,
        list_json_file,
        public_key=pqc_keypair.public_key,
    )
    assert res_list.ok is False
    assert res_list.error_code == "MANIFEST_INVALID"

    bad_version = _make_manifest(binary, manifest_version="99.0")
    res_version = audit_binary_provenance(
        binary,
        bad_version,
        public_key=pqc_keypair.public_key,
    )
    assert res_version.ok is False
    assert res_version.error_code == "MANIFEST_INVALID"

    bad_ts = _make_manifest(binary, built_utc="not-a-timestamp")
    res_ts = audit_binary_provenance(
        binary,
        bad_ts,
        public_key=pqc_keypair.public_key,
    )
    assert res_ts.ok is False
    assert res_ts.error_code == "MANIFEST_INVALID"


def test_hotswap_with_valid_provenance_promotes_and_backs_up(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    target = tmp_path / "agent.bin"
    candidate = tmp_path / "agent.new.bin"
    old_bytes = b"old-binary-v1"
    new_bytes = b"new-verified-binary-v2"
    target.write_bytes(old_bytes)
    candidate.write_bytes(new_bytes)

    manifest = sign_manifest(_make_manifest(candidate))
    result = atomic_hotswap_binary(
        target,
        candidate,
        manifest["sha384"],
        provenance_manifest=manifest,
        provenance_public_key=pqc_keypair.public_key,
        expected_target_triple=current_target_triple(),
        allowed_builders=[_SAMPLE_BUILDER_ID],
    )
    assert result.ok is True
    assert result.error_code is None
    assert result.rolled_back is False
    assert result.backup_path is not None
    assert target.read_bytes() == new_bytes
    assert Path(result.backup_path).read_bytes() == old_bytes


def test_hotswap_blocks_mismatched_target_triple_without_touching_target(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    target = tmp_path / "agent-triple.bin"
    candidate = tmp_path / "agent-triple.new.bin"
    old_bytes = b"existing-good-binary"
    target.write_bytes(old_bytes)
    candidate.write_bytes(b"candidate-wrong-triple")

    manifest = sign_manifest(_make_manifest(candidate, target_triple="aarch64-apple-darwin"))
    result = atomic_hotswap_binary(
        target,
        candidate,
        manifest["sha384"],
        provenance_manifest=manifest,
        provenance_public_key=pqc_keypair.public_key,
        expected_target_triple="x86_64-unknown-linux-gnu",
    )
    assert result.ok is False
    assert result.error_code == "PROVENANCE_TARGET_TRIPLE_MISMATCH"
    assert result.backup_path is None
    assert result.rolled_back is False
    assert target.read_bytes() == old_bytes
    assert list(tmp_path.glob(f"{target.name}.old.*")) == []


def test_hotswap_blocks_tampered_manifest_sha384_without_touching_target(
    tmp_path: Path,
    pqc_keypair: KeyPair,
    sign_manifest,
) -> None:
    target = tmp_path / "agent-sha.bin"
    candidate = tmp_path / "agent-sha.new.bin"
    old_bytes = b"existing-stable-binary"
    target.write_bytes(old_bytes)
    candidate.write_bytes(b"candidate-actual-bytes")
    candidate_sha384 = compute_file_sha384(candidate)

    manifest = _make_manifest(candidate)
    manifest["sha384"] = "f" * 96
    signed_manifest = sign_manifest(manifest)

    result = atomic_hotswap_binary(
        target,
        candidate,
        candidate_sha384,
        provenance_manifest=signed_manifest,
        provenance_public_key=pqc_keypair.public_key,
    )
    assert result.ok is False
    assert result.error_code == "PROVENANCE_SHA384_MISMATCH"
    assert result.backup_path is None
    assert result.rolled_back is False
    assert target.read_bytes() == old_bytes
    assert list(tmp_path.glob(f"{target.name}.old.*")) == []


def test_hotswap_blocks_missing_commit_sha_without_touching_target(
    tmp_path: Path,
    pqc_keypair: KeyPair,
) -> None:
    target = tmp_path / "agent-commit.bin"
    candidate = tmp_path / "agent-commit.new.bin"
    old_bytes = b"existing-prod-binary"
    target.write_bytes(old_bytes)
    candidate.write_bytes(b"candidate-missing-commit")
    candidate_sha384 = compute_file_sha384(candidate)

    manifest = _make_manifest(candidate)
    del manifest["commit_sha"]

    result = atomic_hotswap_binary(
        target,
        candidate,
        candidate_sha384,
        provenance_manifest=manifest,
        provenance_public_key=pqc_keypair.public_key,
    )
    assert result.ok is False
    assert result.error_code == "PROVENANCE_MANIFEST_INVALID"
    assert result.backup_path is None
    assert result.rolled_back is False
    assert target.read_bytes() == old_bytes
    assert list(tmp_path.glob(f"{target.name}.old.*")) == []
