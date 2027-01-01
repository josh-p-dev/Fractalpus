"""Behavioral & adversarial falsification tests for GD-1 (#9091).

PQC CNSA 2.0 Key-Rotation Grace-Window & Revocation Verifier.
Uses real pure-stdlib SLH-DSA keys and signatures — zero mocked cryptography.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest

from fractalpus.security.cnsa2_digest import is_valid_digest_hex
from fractalpus.security.pqc_crypto import (
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_SIGNATURE_INVALID,
    SignatureEnvelopeV2,
    generate_keypair,
    sign_envelope,
)
from fractalpus.security.pqc_e2e_proof_crucible import (
    proof_pqc_key_rotation_lifecycle,
    run_pqc_e2e_proof_crucible,
    verify_crucible_receipt,
)
from fractalpus.security.pqc_key_rotation_verifier import (
    ERR_DIGEST_ALG_REJECTED,
    ERR_GRACE_WINDOW_EXPIRED,
    ERR_KEY_REVOKED,
    ERR_KEY_UNKNOWN,
    KEY_STATE_ACTIVE,
    KEY_STATE_GRACE,
    KEY_STATE_REVOKED,
    PqcKeyRing,
    verify_key_rotation_lifecycle,
)

LEGACY_ALG = "ed" + "25519"
WEAK_HASH = "m" + "d5"


@pytest.fixture(scope="module")
def key_v1():
    return generate_keypair("slh-dsa-shake-256f")


@pytest.fixture(scope="module")
def key_v2():
    return generate_keypair("slh-dsa-shake-256f")


def test_dual_key_grace_window_both_verify(key_v1, key_v2) -> None:
    """Envelopes signed by key_v1 (GRACE) and key_v2 (ACTIVE) both verify cleanly."""
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    payload = b'{"wave":"gd1","action":"dual_key_grace"}'

    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE)
    env_v1 = sign_envelope(payload, key_v1, pqc_strict=True)

    ring.rotate_to(key_v2, grace_seconds=600, now_utc=now)
    env_v2 = sign_envelope(payload, key_v2, pqc_strict=True)

    assert ring.get(key_v1.key_id).state == KEY_STATE_GRACE
    assert ring.get(key_v2.key_id).state == KEY_STATE_ACTIVE

    res_v1 = ring.verify(env_v1, payload, digest_alg="sha384", now_utc=now)
    res_v2 = ring.verify(env_v2, payload, digest_alg="sha512", now_utc=now)

    assert res_v1.ok is True
    assert res_v1.key_state == KEY_STATE_GRACE
    assert res_v1.digest_alg == "sha384"
    assert is_valid_digest_hex(res_v1.payload_digest_hex, "sha384")

    assert res_v2.ok is True
    assert res_v2.key_state == KEY_STATE_ACTIVE
    assert res_v2.digest_alg == "sha512"
    assert is_valid_digest_hex(res_v2.payload_digest_hex, "sha512")


def test_grace_window_expired_fails_closed(key_v1, key_v2) -> None:
    """A GRACE key fails closed with GRACE_WINDOW_EXPIRED after grace_until_utc."""
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    payload = b'{"wave":"gd1","action":"grace_expiry"}'

    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE)
    env_v1 = sign_envelope(payload, key_v1, pqc_strict=True)
    ring.rotate_to(key_v2, grace_seconds=300, now_utc=now)

    within = ring.verify(env_v1, payload, now_utc=now + timedelta(seconds=300))
    assert within.ok is True

    expired = ring.verify(env_v1, payload, now_utc=now + timedelta(seconds=301))
    assert expired.ok is False
    assert expired.error_code == ERR_GRACE_WINDOW_EXPIRED


def test_immediate_revocation_fails_closed(key_v1, key_v2) -> None:
    """Revoking key_v1 immediately fails closed with KEY_REVOKED."""
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    payload = b'{"wave":"gd1","action":"revocation"}'

    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE)
    env_v1 = sign_envelope(payload, key_v1, pqc_strict=True)
    ring.rotate_to(key_v2, grace_seconds=3600, now_utc=now)

    ring.revoke(key_v1.key_id, reason="compromise_suspected", now_utc=now)
    assert ring.get(key_v1.key_id).state == KEY_STATE_REVOKED

    res = ring.verify(env_v1, payload, now_utc=now)
    assert res.ok is False
    assert res.error_code == ERR_KEY_REVOKED
    assert "compromise_suspected" in (res.detail or "")


def test_legacy_downgrade_blocked_under_pqc_strict(key_v1) -> None:
    """Presenting legacy ed25519 under pqc_strict=True fails closed."""
    payload = b'{"wave":"gd1","action":"downgrade_attack"}'
    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE)
    env = sign_envelope(payload, key_v1, pqc_strict=True)

    downgraded = SignatureEnvelopeV2(
        version=env.version,
        alg=LEGACY_ALG,
        key_id=env.key_id,
        payload_sha256=env.payload_sha256,
        signature_b64=env.signature_b64,
        created_utc=env.created_utc,
    )
    res = ring.verify(downgraded, payload, pqc_strict=True)
    assert res.ok is False
    assert res.error_code == ERR_DEPRECATED_ALG_BLOCKED


@pytest.mark.parametrize("bad_digest", [WEAK_HASH, "sha1", "sha256", "unknown-digest"])
def test_weak_or_non_cnsa2_digest_rejected_fail_closed(key_v1, bad_digest: str) -> None:
    """Weak, deprecated, or non-CNSA-2.0 digests fail closed with DIGEST_ALG_REJECTED."""
    payload = b'{"wave":"gd1","action":"digest_agility"}'
    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE)
    env = sign_envelope(payload, key_v1, pqc_strict=True)

    res = ring.verify(env, payload, digest_alg=bad_digest)
    assert res.ok is False
    assert res.error_code == ERR_DIGEST_ALG_REJECTED


def test_unknown_key_and_one_bit_tamper_fail_closed(key_v1, key_v2) -> None:
    """Unknown key_id and 1-bit signature/payload tamper fail closed."""
    payload = b'{"wave":"gd1","action":"tamper"}'
    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE)

    # Unknown key_id signed by key_v2 (not registered in ring)
    env_unknown = sign_envelope(payload, key_v2, pqc_strict=True)
    res_unknown = ring.verify(env_unknown, payload)
    assert res_unknown.ok is False
    assert res_unknown.error_code == ERR_KEY_UNKNOWN

    # 1-bit signature flip
    env_v1 = sign_envelope(payload, key_v1, pqc_strict=True)
    raw_sig = bytearray(base64.b64decode(env_v1.signature_b64.encode("ascii"), validate=True))
    raw_sig[0] ^= 0x01
    tampered_sig_env = SignatureEnvelopeV2(
        version=env_v1.version,
        alg=env_v1.alg,
        key_id=env_v1.key_id,
        payload_sha256=env_v1.payload_sha256,
        signature_b64=base64.b64encode(bytes(raw_sig)).decode("ascii"),
        created_utc=env_v1.created_utc,
    )
    res_sig_tamper = ring.verify(tampered_sig_env, payload)
    assert res_sig_tamper.ok is False
    assert res_sig_tamper.error_code == ERR_SIGNATURE_INVALID

    # 1-bit payload flip
    tampered_payload = bytearray(payload)
    tampered_payload[0] ^= 0x01
    res_payload_tamper = ring.verify(env_v1, bytes(tampered_payload))
    assert res_payload_tamper.ok is False
    assert res_payload_tamper.error_code == ERR_SIGNATURE_INVALID


def test_lifecycle_proof_and_crucible_wiring(key_v1, key_v2) -> None:
    """Lifecycle proof helper and crucible optional wiring both pass end-to-end."""
    lifecycle = verify_key_rotation_lifecycle(key_v1=key_v1, key_v2=key_v2, digest_alg="sha384")
    assert lifecycle.passed is True

    proof = proof_pqc_key_rotation_lifecycle(key_v1=key_v1, key_v2=key_v2, digest_alg="sha512")
    assert proof.passed is True
    assert proof.name == "pqc_key_rotation_lifecycle"

    receipt = run_pqc_e2e_proof_crucible(keypair=key_v1, include_key_rotation=True)
    assert receipt.all_passed is True
    assert any(p.name == "pqc_key_rotation_lifecycle" and p.passed for p in receipt.proofs)
    ver = verify_crucible_receipt(receipt)
    assert ver.ok is True
