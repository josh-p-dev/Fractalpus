"""Unit tests for CNSA 2.0 signed policy-pack integrity & expiry verifier (HH-2 / #9285)."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fractalpus.security.policy_pack import (
    OrgPolicyPackV1,
    sign_policy_pack,
    verify_policy_pack_cnsa20,
)
from fractalpus.security.policy_pack_pqc_verifier import (
    CNSA2_DIGEST_ALG,
    ERR_DEPRECATED_SIG_ALG,
    ERR_DIGEST_MISMATCH,
    ERR_EXPIRED_POLICY_PACK,
    ERR_INVALID_EXPIRY,
    ERR_MISSING_REASON,
    ERR_SIGNATURE_INVALID,
    ERR_TTL_EXCEEDED,
    ERR_UNSIGNED_POLICY_PACK,
    ERR_UNTRUSTED_KEY_ID,
    ERR_WEAK_DIGEST_ALG,
    compute_policy_payload_sha384,
    verify_policy_pack_pqc,
)
from fractalpus.security.pqc_crypto import (
    generate_keypair,
    register_ml_dsa_87_backend,
    unregister_ml_dsa_87_backend,
)

FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
VALID_EXPIRES = (FIXED_NOW + timedelta(hours=24)).isoformat()


def _base_pack_dict(expires_utc: str = VALID_EXPIRES) -> dict[str, object]:
    return {
        "schema_version": "org-policy-pack.v1",
        "allowed_models": ["gemini-flash", "deepseek-v4"],
        "denied_models": ["legacy-model"],
        "egress_allowlist": ["api.example.org"],
        "egress_denylist": ["evil.example.org"],
        "require_airlock": True,
        "max_spend_usd": 25.0,
        "expires_utc": expires_utc,
    }


def _slh_keypair() -> object:
    return generate_keypair(
        "slh-dsa-shake-256f",
        sk_seed=bytes(range(32)),
        sk_prf=bytes(range(32, 64)),
        pk_seed=bytes(range(64, 96)),
    )


def test_valid_slh_dsa_policy_pack_accepted() -> None:
    kp = _slh_keypair()
    signed = sign_policy_pack(_base_pack_dict(), kp, deterministic=True)
    expected_sha384 = compute_policy_payload_sha384(signed)

    receipt = verify_policy_pack_pqc(
        signed,
        trusted_public_keys={kp.key_id: kp.public_key},
        declared_digest_alg="sha384",
        expected_payload_sha384=expected_sha384,
        reason="Quarterly CNSA 2.0 policy rotation",
        require_reason=True,
        max_ttl_seconds=48 * 3600,
        now_utc=FIXED_NOW,
    )

    assert receipt.ok is True
    assert receipt.violations == ()
    assert receipt.violation_codes == ()
    assert receipt.alg == "slh-dsa-shake-256f"
    assert receipt.digest_alg == CNSA2_DIGEST_ALG
    assert receipt.payload_sha384 == expected_sha384
    assert receipt.key_id == kp.key_id
    assert receipt.expires_utc == VALID_EXPIRES
    d = receipt.to_dict()
    assert d["ok"] is True
    assert d["digest_alg"] == "sha384"


def test_valid_ml_dsa_87_policy_pack_accepted() -> None:
    def _mock_keygen() -> tuple[bytes, bytes]:
        return b"ml-dsa-87-pub-key", b"ml-dsa-87-sec-key"

    def _mock_sign(msg: bytes, sk: bytes) -> bytes:
        return hashlib.sha384(sk + msg).digest()

    def _mock_verify(msg: bytes, sig: bytes, pk: bytes) -> bool:
        expected = hashlib.sha384(b"ml-dsa-87-sec-key" + msg).digest()
        return sig == expected and pk == b"ml-dsa-87-pub-key"

    register_ml_dsa_87_backend(
        name="test-ml-dsa-87",
        keygen=_mock_keygen,
        sign=_mock_sign,
        verify=_mock_verify,
    )
    try:
        kp = generate_keypair("ml-dsa-87")
        signed = sign_policy_pack(_base_pack_dict(), kp, alg="ml-dsa-87")
        receipt = verify_policy_pack_pqc(
            signed,
            trusted_public_keys={kp.key_id: kp.public_key},
            declared_digest_alg="SHA-384",
            now_utc=FIXED_NOW,
        )
        assert receipt.ok is True
        assert receipt.alg == "ml-dsa-87"
        assert receipt.digest_alg == "sha384"
    finally:
        unregister_ml_dsa_87_backend()


def test_unsigned_pack_rejected() -> None:
    kp = _slh_keypair()
    unsigned = OrgPolicyPackV1.from_dict(
        {**_base_pack_dict(), "key_id": kp.key_id, "alg": "slh-dsa-shake-256f"}
    )
    receipt = verify_policy_pack_pqc(
        unsigned,
        trusted_public_keys={kp.key_id: kp.public_key},
        now_utc=FIXED_NOW,
    )
    assert receipt.ok is False
    assert ERR_UNSIGNED_POLICY_PACK in receipt.violation_codes


def test_tampered_rule_rejected() -> None:
    kp = _slh_keypair()
    signed = sign_policy_pack(_base_pack_dict(), kp, deterministic=True)
    orig_sha384 = compute_policy_payload_sha384(signed)
    tampered = replace(signed, max_spend_usd=9999.0)

    receipt = verify_policy_pack_pqc(
        tampered,
        trusted_public_keys={kp.key_id: kp.public_key},
        expected_payload_sha384=orig_sha384,
        now_utc=FIXED_NOW,
    )
    assert receipt.ok is False
    assert ERR_DIGEST_MISMATCH in receipt.violation_codes
    assert ERR_SIGNATURE_INVALID in receipt.violation_codes


@pytest.mark.parametrize("weak_alg", ["md5", "sha1", "sha224", "sha256", "SHA-256"])
def test_weak_digest_suite_rejected(weak_alg: str) -> None:
    kp = _slh_keypair()
    signed = sign_policy_pack(_base_pack_dict(), kp, deterministic=True)
    receipt = verify_policy_pack_pqc(
        signed,
        trusted_public_keys={kp.key_id: kp.public_key},
        declared_digest_alg=weak_alg,
        now_utc=FIXED_NOW,
    )
    assert receipt.ok is False
    assert ERR_WEAK_DIGEST_ALG in receipt.violation_codes


def test_deprecated_ed25519_rejected() -> None:
    kp = _slh_keypair()
    signed = sign_policy_pack(_base_pack_dict(), kp, deterministic=True)
    downgraded = replace(signed, alg="ed25519")
    receipt = verify_policy_pack_pqc(
        downgraded,
        trusted_public_keys={kp.key_id: kp.public_key},
        now_utc=FIXED_NOW,
    )
    assert receipt.ok is False
    assert ERR_DEPRECATED_SIG_ALG in receipt.violation_codes


def test_untrusted_key_id_rejected() -> None:
    kp = _slh_keypair()
    signed = sign_policy_pack(_base_pack_dict(), kp, deterministic=True)
    receipt = verify_policy_pack_pqc(
        signed,
        trusted_public_keys={},
        now_utc=FIXED_NOW,
    )
    assert receipt.ok is False
    assert ERR_UNTRUSTED_KEY_ID in receipt.violation_codes


def test_expired_and_invalid_reason_expiry_rejected() -> None:
    kp = _slh_keypair()

    # Expired pack
    expired_time = (FIXED_NOW - timedelta(seconds=1)).isoformat()
    expired_pack = sign_policy_pack(_base_pack_dict(expires_utc=expired_time), kp, deterministic=True)
    r_exp = verify_policy_pack_pqc(
        expired_pack,
        trusted_public_keys={kp.key_id: kp.public_key},
        now_utc=FIXED_NOW,
    )
    assert r_exp.ok is False
    assert ERR_EXPIRED_POLICY_PACK in r_exp.violation_codes

    # Malformed expiry
    malformed_pack = sign_policy_pack(_base_pack_dict(expires_utc="not-a-date"), kp, deterministic=True)
    r_mal = verify_policy_pack_pqc(
        malformed_pack,
        trusted_public_keys={kp.key_id: kp.public_key},
        now_utc=FIXED_NOW,
    )
    assert r_mal.ok is False
    assert ERR_INVALID_EXPIRY in r_mal.violation_codes

    # Missing required reason & TTL exceeded
    valid_pack = sign_policy_pack(_base_pack_dict(), kp, deterministic=True)
    r_ttl = verify_policy_pack_pqc(
        valid_pack,
        trusted_public_keys={kp.key_id: kp.public_key},
        require_reason=True,
        reason="   ",
        max_ttl_seconds=3600,
        now_utc=FIXED_NOW,
    )
    assert r_ttl.ok is False
    assert ERR_MISSING_REASON in r_ttl.violation_codes
    assert ERR_TTL_EXCEEDED in r_ttl.violation_codes


def test_policy_pack_verify_cnsa20_live_entrypoint() -> None:
    kp = _slh_keypair()
    signed = sign_policy_pack(_base_pack_dict(), kp, deterministic=True)
    expected_sha384 = compute_policy_payload_sha384(signed)

    receipt = verify_policy_pack_cnsa20(
        signed,
        trusted_public_keys={kp.key_id: kp.public_key},
        declared_digest_alg="sha384",
        expected_payload_sha384=expected_sha384,
        reason="Live entrypoint wiring check",
        require_reason=True,
        now_utc=FIXED_NOW,
    )
    assert receipt.ok is True
    assert receipt.payload_sha384 == expected_sha384
    assert receipt.digest_alg == CNSA2_DIGEST_ALG

