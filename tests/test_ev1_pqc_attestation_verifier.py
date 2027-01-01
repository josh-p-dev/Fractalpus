"""Tests for EV-1 offline PQC + SLSA L3 + CycloneDX 1.5 attestation verifier."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
from typing import Any

import pytest

from fractalpus.merkle_provenance.pqc_attestation_verifier import (
    AttestationBundle,
    verify_offline_attestation_bundle,
)
from fractalpus.merkle_provenance.proof_bundle import (
    build_proof_bundle,
    verify_proof_bundle_with_attestation,
)
from fractalpus.security.cnsa2_digest import hash_bytes
from fractalpus.security.pqc_crypto import (
    ML_DSA_87_ALG,
    generate_keypair,
    register_ml_dsa_87_backend,
    sign_envelope,
    unregister_ml_dsa_87_backend,
)

_ARTIFACT_PAYLOAD = b"fractalpus-release-artifact-v1"
_COMPONENT_PAYLOAD = b"component-wheel-bytes-payload"


def _make_slsa_statement(
    *,
    subject_name: str = "release.tar.gz",
    subject_payload: bytes = _ARTIFACT_PAYLOAD,
    predicate_type: str = "https://slsa.dev/provenance/v1",
    builder_id: str = "https://github.com/actions/runner",
    digest_override: dict[str, str] | None = None,
) -> dict[str, Any]:
    digest = (
        dict(digest_override)
        if digest_override is not None
        else {"sha384": hash_bytes(subject_payload, alg="sha384")}
    )
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": subject_name, "digest": digest}],
        "predicateType": predicate_type,
        "predicate": {
            "buildDefinition": {
                "buildType": "https://slsa-framework.github.io/github-actions-buildtypes/workflow/v1",
                "externalParameters": {"workflow": "release.yml"},
            },
            "runDetails": {
                "builder": {"id": builder_id},
                "metadata": {"invocationId": "run-12345"},
            },
        },
    }


def _make_sbom(
    *,
    bom_format: str = "CycloneDX",
    spec_version: str = "1.5",
    component_name: str = "fractalpus-core",
    component_payload: bytes = _COMPONENT_PAYLOAD,
    hashes_override: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    hashes = (
        list(hashes_override)
        if hashes_override is not None
        else [
            {
                "alg": "SHA-384",
                "content": hash_bytes(component_payload, alg="sha384"),
            }
        ]
    )
    return {
        "bomFormat": bom_format,
        "specVersion": spec_version,
        "components": [
            {
                "type": "library",
                "bom-ref": f"pkg:pypi/{component_name}@1.0.0",
                "name": component_name,
                "version": "1.0.0",
                "hashes": hashes,
            }
        ],
    }


_KEYPAIR_CACHE: dict[str, Any] = {}


def _get_cached_keypair(alg: str = "slh-dsa-shake-256f") -> Any:
    if alg == ML_DSA_87_ALG:
        return generate_keypair(alg)
    if alg not in _KEYPAIR_CACHE:
        _KEYPAIR_CACHE[alg] = generate_keypair(alg)
    return _KEYPAIR_CACHE[alg]


def _build_signed_bundle(
    *,
    alg: str = "slh-dsa-shake-256f",
    digest_alg: str = "sha384",
    slsa_statement: dict[str, Any] | None = None,
    sbom: dict[str, Any] | None = None,
    embed_public_key: bool = True,
) -> tuple[AttestationBundle, bytes]:
    kp = _get_cached_keypair(alg)
    unsigned = AttestationBundle(
        slsa_statement=slsa_statement if slsa_statement is not None else _make_slsa_statement(),
        sbom=sbom if sbom is not None else _make_sbom(),
        digest_alg=digest_alg,
    )
    env = sign_envelope(
        unsigned.canonical_payload_bytes(),
        kp,
        alg=alg,
        deterministic=True,
    )
    pk_b64 = base64.b64encode(kp.public_key).decode("ascii") if embed_public_key else ""
    signed = AttestationBundle(
        schema_version=unsigned.schema_version,
        slsa_statement=unsigned.slsa_statement,
        sbom=unsigned.sbom,
        signature_envelope=env,
        signer_public_key_b64=pk_b64,
        digest_alg=digest_alg,
    )
    return signed, kp.public_key


def _register_test_ml_dsa_87_backend() -> None:
    def _keygen() -> tuple[bytes, bytes]:
        secret = b"ml-dsa-87-test-secret-seed-0001"
        public = hashlib.sha384(b"pk:" + secret).digest()
        return public, secret

    def _sign(msg: bytes, sk: bytes) -> bytes:
        pk = hashlib.sha384(b"pk:" + sk).digest()
        return hmac.new(pk, msg, hashlib.sha384).digest()

    def _verify(msg: bytes, sig: bytes, pk: bytes) -> bool:
        expected = hmac.new(pk, msg, hashlib.sha384).digest()
        return hmac.compare_digest(expected, sig)

    register_ml_dsa_87_backend(
        name="ev1-test-ml-dsa-87",
        keygen=_keygen,
        sign=_sign,
        verify=_verify,
    )


def test_valid_slh_dsa_bundle_verifies_offline() -> None:
    bundle, pk = _build_signed_bundle(alg="slh-dsa-shake-256f")

    res = verify_offline_attestation_bundle(
        bundle,
        public_key=pk,
        subject_payloads={"release.tar.gz": _ARTIFACT_PAYLOAD},
        component_payloads={"fractalpus-core": _COMPONENT_PAYLOAD},
    )

    assert res.valid is True
    assert res.reason_codes == ()
    assert res.errors == ()
    assert res.signature_alg == "slh-dsa-shake-256f"
    assert res.digest_alg == "sha384"
    assert res.slsa_builder_id == "https://github.com/actions/runner"
    assert res.sbom_component_count == 1
    assert res.verified_subjects == 1


def test_valid_ml_dsa_87_bundle_with_registered_backend() -> None:
    _register_test_ml_dsa_87_backend()
    try:
        bundle, pk = _build_signed_bundle(alg=ML_DSA_87_ALG)
        res = verify_offline_attestation_bundle(
            bundle,
            public_key=pk,
            subject_payloads={"release.tar.gz": _ARTIFACT_PAYLOAD},
            component_payloads={"fractalpus-core": _COMPONENT_PAYLOAD},
        )
        assert res.valid is True
        assert res.signature_alg == ML_DSA_87_ALG
        assert res.reason_codes == ()
    finally:
        unregister_ml_dsa_87_backend()


def test_tampered_sbom_component_payload_fails_closed() -> None:
    bundle, pk = _build_signed_bundle()
    tampered_component = bytearray(_COMPONENT_PAYLOAD)
    tampered_component[0] ^= 0x01

    res = verify_offline_attestation_bundle(
        bundle,
        public_key=pk,
        subject_payloads={"release.tar.gz": _ARTIFACT_PAYLOAD},
        component_payloads={"fractalpus-core": bytes(tampered_component)},
    )

    assert res.valid is False
    assert "SBOM_COMPONENT_DIGEST_MISMATCH" in res.reason_codes


def test_invalid_slsa_l3_predicate_fails_closed() -> None:
    # Missing builder.id
    missing_builder = _make_slsa_statement(builder_id="   ")
    b1, pk1 = _build_signed_bundle(slsa_statement=missing_builder)
    r1 = verify_offline_attestation_bundle(b1, public_key=pk1)
    assert r1.valid is False
    assert "SLSA_BUILDER_ID_MISSING" in r1.reason_codes

    # Wrong predicateType
    wrong_type = _make_slsa_statement(predicate_type="https://example.com/custom/v1")
    b2, pk2 = _build_signed_bundle(slsa_statement=wrong_type)
    r2 = verify_offline_attestation_bundle(b2, public_key=pk2)
    assert r2.valid is False
    assert "SLSA_PREDICATE_TYPE_INVALID" in r2.reason_codes

    # Missing buildDefinition
    no_build_def = _make_slsa_statement()
    del no_build_def["predicate"]["buildDefinition"]
    b3, pk3 = _build_signed_bundle(slsa_statement=no_build_def)
    r3 = verify_offline_attestation_bundle(b3, public_key=pk3)
    assert r3.valid is False
    assert "SLSA_BUILD_DEFINITION_INVALID" in r3.reason_codes


def test_weak_hash_algorithms_fail_closed() -> None:
    # Weak hash in SLSA subject
    weak_subj = _make_slsa_statement(
        digest_override={"sha1": hashlib.sha1(_ARTIFACT_PAYLOAD).hexdigest()}
    )
    b1, pk1 = _build_signed_bundle(slsa_statement=weak_subj)
    r1 = verify_offline_attestation_bundle(b1, public_key=pk1)
    assert r1.valid is False
    assert "WEAK_DIGEST_ALG" in r1.reason_codes

    # Weak hash in CycloneDX SBOM component
    weak_sbom = _make_sbom(
        hashes_override=[
            {"alg": "MD5", "content": hashlib.md5(_COMPONENT_PAYLOAD).hexdigest()}
        ]
    )
    b2, pk2 = _build_signed_bundle(sbom=weak_sbom)
    r2 = verify_offline_attestation_bundle(b2, public_key=pk2)
    assert r2.valid is False
    assert "WEAK_DIGEST_ALG" in r2.reason_codes


@pytest.mark.parametrize("weak_alg", ["ed25519", "rsa", "ecdsa"])
def test_deprecated_or_weak_signature_algs_fail_closed(weak_alg: str) -> None:
    bundle, pk = _build_signed_bundle()
    tampered = copy.deepcopy(bundle.to_dict())
    tampered["signature_envelope"]["alg"] = weak_alg

    res = verify_offline_attestation_bundle(tampered, public_key=pk)

    assert res.valid is False
    assert "DEPRECATED_OR_WEAK_SIGNATURE_ALG" in res.reason_codes


def test_proof_bundle_with_attestation_integration() -> None:
    proof_bundle = build_proof_bundle(
        {"rcpt-1": {"action": "build", "ok": True}},
        digest_alg="sha384",
    )
    attestation, pk = _build_signed_bundle()

    ok = verify_proof_bundle_with_attestation(
        proof_bundle,
        attestation,
        public_key=pk,
        subject_payloads={"release.tar.gz": _ARTIFACT_PAYLOAD},
        component_payloads={"fractalpus-core": _COMPONENT_PAYLOAD},
    )
    assert ok.valid is True
    assert ok.reason == "ok"
    assert ok.to_dict()["valid"] is True

    tampered_component = bytearray(_COMPONENT_PAYLOAD)
    tampered_component[0] ^= 0x01
    bad = verify_proof_bundle_with_attestation(
        proof_bundle,
        attestation,
        public_key=pk,
        subject_payloads={"release.tar.gz": _ARTIFACT_PAYLOAD},
        component_payloads={"fractalpus-core": bytes(tampered_component)},
    )
    assert bad.valid is False
    assert "SBOM_COMPONENT_DIGEST_MISMATCH" in bad.attestation_result.reason_codes


def test_attestation_bundle_json_roundtrip() -> None:
    bundle, pk = _build_signed_bundle()
    raw_json = bundle.to_json()
    restored = AttestationBundle.from_json(raw_json)

    assert restored.to_dict() == bundle.to_dict()
    assert restored.canonical_payload_bytes() == bundle.canonical_payload_bytes()

    res = verify_offline_attestation_bundle(raw_json, public_key=pk)
    assert res.valid is True
    assert res.reason_codes == ()
