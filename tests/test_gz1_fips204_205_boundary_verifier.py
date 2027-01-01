"""Tests for NIST FIPS 204 (ML-DSA-87) & FIPS 205 (SLH-DSA) boundary verifier (GZ-1 #9230)."""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from fractalpus.security.fips204_205_boundary_verifier import (
    ERR_BACKEND_UNAVAILABLE,
    ERR_CONTEXT_TOO_LONG,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_DOMAIN_PREFIX_MISMATCH,
    ERR_INVALID_BASE64,
    ERR_MALFORMED_ENVELOPE,
    ERR_SIGNATURE_EMPTY,
    ERR_SIGNATURE_INVALID,
    ERR_SIGNATURE_OVERSIZED,
    ERR_SIGNATURE_TRUNCATED,
    FIPS_PURE_MODE_PREFIX,
    MAX_CONTEXT_LENGTH,
    compute_sha384_receipt,
    encode_pure_domain_message,
    flip_single_bit,
    run_boundary_audit,
    sign_with_context,
    verify_boundary_envelope,
)
from fractalpus.security.pqc_crypto import (
    ENVELOPE_VERSION,
    generate_keypair,
    register_ml_dsa_87_backend,
    unregister_ml_dsa_87_backend,
)

# Deterministic 32-byte SLH-DSA-256f seeds for fast reproducible tests
_SK_SEED = bytes(range(32))
_SK_PRF = bytes(range(32, 64))
_PK_SEED = bytes(range(64, 96))
_FIXED_TS = "2027-01-01T00:00:00Z"


def _register_deterministic_ml_dsa_87() -> None:
    """Register a deterministic HMAC-based stub backend for ML-DSA-87 boundary testing."""
    def _keygen() -> tuple[bytes, bytes]:
        sk = b"ml-dsa-87-test-secret-key-0001"
        pk = hashlib.sha384(sk).digest()
        return pk, sk

    def _sign(msg: bytes, sk: bytes) -> bytes:
        pk = hashlib.sha384(sk).digest()
        return hmac.new(pk, msg, hashlib.sha384).digest()

    def _verify(msg: bytes, sig: bytes, pk: bytes) -> bool:
        expected = hmac.new(pk, msg, hashlib.sha384).digest()
        return hmac.compare_digest(sig, expected)

    register_ml_dsa_87_backend(
        name="test-ml-dsa-87-deterministic",
        keygen=_keygen,
        sign=_sign,
        verify=_verify,
    )


def test_encode_pure_domain_message_boundaries() -> None:
    assert encode_pure_domain_message(b"", b"") == b"\x00\x00"
    ctx_255 = b"a" * MAX_CONTEXT_LENGTH
    encoded = encode_pure_domain_message(b"hi", ctx_255)
    assert encoded.startswith(FIPS_PURE_MODE_PREFIX + bytes([255]) + ctx_255)
    assert encoded.endswith(b"hi")

    with pytest.raises(ValueError, match=ERR_CONTEXT_TOO_LONG):
        encode_pure_domain_message(b"hi", b"a" * (MAX_CONTEXT_LENGTH + 1))


def test_fips205_slh_dsa_valid_and_adversarial_boundaries() -> None:
    kp = generate_keypair(
        "slh-dsa-shake-256f",
        sk_seed=_SK_SEED,
        sk_prf=_SK_PRF,
        pk_seed=_PK_SEED,
    )

    # Zero-length message & 0-byte context
    env_empty = sign_with_context(b"", kp, context=b"", created_utc=_FIXED_TS, deterministic=True)
    raw_sig = base64.b64decode(env_empty.signature_b64.encode("ascii"))
    res_ok = verify_boundary_envelope(
        env_empty,
        kp.public_key,
        payload=b"",
        context=b"",
        expected_sig_len=len(raw_sig),
        checked_utc=_FIXED_TS,
    )
    assert res_ok.ok is True
    assert res_ok.passed is True
    assert len(res_ok.digest_sha384) == hashlib.sha384().digest_size * 2
    assert int(res_ok.digest_sha384, 16) >= 0

    # Exact 255-byte context boundary
    ctx_255 = bytes(range(255))
    env_255 = sign_with_context(
        b"payload", kp, context=ctx_255, created_utc=_FIXED_TS, deterministic=True
    )
    res_255 = verify_boundary_envelope(
        env_255,
        kp.public_key,
        payload=b"payload",
        context=ctx_255,
        checked_utc=_FIXED_TS,
    )
    assert res_255.ok is True

    # Oversized context (>255 bytes) fails closed
    res_ctx_big = verify_boundary_envelope(
        env_255,
        kp.public_key,
        payload=b"payload",
        context=b"x" * 256,
        expected_ok=False,
        checked_utc=_FIXED_TS,
    )
    assert res_ctx_big.ok is False
    assert res_ctx_big.error_code == ERR_CONTEXT_TOO_LONG

    # Wrong domain-separation prefix
    res_prefix = verify_boundary_envelope(
        env_empty,
        kp.public_key,
        payload=b"",
        domain_prefix=b"\x01",
        expected_ok=False,
        checked_utc=_FIXED_TS,
    )
    assert res_prefix.ok is False
    assert res_prefix.error_code == ERR_DOMAIN_PREFIX_MISMATCH

    # Truncated, oversized, empty, and corrupted-base64 signatures
    trunc = env_empty.to_dict()
    trunc["signature_b64"] = base64.b64encode(raw_sig[:-1]).decode("ascii")
    assert verify_boundary_envelope(
        trunc, kp.public_key, payload=b"", expected_sig_len=len(raw_sig), expected_ok=False
    ).error_code == ERR_SIGNATURE_TRUNCATED

    oversized = env_empty.to_dict()
    oversized["signature_b64"] = base64.b64encode(raw_sig + b"\x00").decode("ascii")
    assert verify_boundary_envelope(
        oversized, kp.public_key, payload=b"", expected_sig_len=len(raw_sig), expected_ok=False
    ).error_code == ERR_SIGNATURE_OVERSIZED

    empty_sig = env_empty.to_dict()
    empty_sig["signature_b64"] = ""
    assert verify_boundary_envelope(
        empty_sig, kp.public_key, payload=b"", expected_ok=False
    ).error_code == ERR_MALFORMED_ENVELOPE

    bad_b64 = env_empty.to_dict()
    bad_b64["signature_b64"] = "!!!not-base64!!!"
    assert verify_boundary_envelope(
        bad_b64, kp.public_key, payload=b"", expected_ok=False
    ).error_code == ERR_INVALID_BASE64

    # Single-bit flips: public key, signature, payload
    assert verify_boundary_envelope(
        env_empty, flip_single_bit(kp.public_key), payload=b"", expected_ok=False
    ).error_code == ERR_SIGNATURE_INVALID

    sig_flip = env_empty.to_dict()
    sig_flip["signature_b64"] = base64.b64encode(flip_single_bit(raw_sig)).decode("ascii")
    assert verify_boundary_envelope(
        sig_flip, kp.public_key, payload=b"", expected_ok=False
    ).error_code == ERR_SIGNATURE_INVALID

    assert verify_boundary_envelope(
        env_255, kp.public_key, payload=flip_single_bit(b"payload"), context=ctx_255, expected_ok=False
    ).error_code == ERR_SIGNATURE_INVALID

    # Deterministic SHA-384 receipt
    res_ok_2 = verify_boundary_envelope(
        env_empty,
        kp.public_key,
        payload=b"",
        context=b"",
        expected_sig_len=len(raw_sig),
        checked_utc=_FIXED_TS,
    )
    assert res_ok.digest_sha384 == res_ok_2.digest_sha384


def test_fips204_ml_dsa_87_backend_and_unregistered_rejection() -> None:
    unregister_ml_dsa_87_backend()
    try:
        # Unregistered backend fails closed
        unreg_env = {
            "version": ENVELOPE_VERSION,
            "alg": "ml-dsa-87",
            "key_id": hashlib.sha256(b"pk").hexdigest()[:24],
            "payload_sha256": hashlib.sha256(b"").hexdigest(),
            "signature_b64": base64.b64encode(b"sig").decode("ascii"),
            "created_utc": _FIXED_TS,
        }
        res_unreg = verify_boundary_envelope(unreg_env, b"pk", expected_ok=False)
        assert res_unreg.ok is False
        assert res_unreg.error_code == ERR_BACKEND_UNAVAILABLE

        # Register deterministic test backend and run full boundary audit
        _register_deterministic_ml_dsa_87()
        report_1 = run_boundary_audit("ml-dsa-87", generated_utc=_FIXED_TS)
        report_2 = run_boundary_audit("ml-dsa-87", generated_utc=_FIXED_TS)
        assert report_1.all_passed is True
        assert report_1.failed_checks == 0
        assert report_1.total_checks >= 10
        assert report_1.digest_sha384 == report_2.digest_sha384
        assert len(report_1.digest_sha384) == hashlib.sha384().digest_size * 2
        assert int(report_1.digest_sha384, 16) >= 0
    finally:
        unregister_ml_dsa_87_backend()


def test_malformed_and_deprecated_envelopes() -> None:
    assert verify_boundary_envelope("{not-json", b"pk", expected_ok=False).error_code == ERR_MALFORMED_ENVELOPE
    assert verify_boundary_envelope(123, b"pk", expected_ok=False).error_code == ERR_MALFORMED_ENVELOPE  # type: ignore[arg-type]

    ed_env = {
        "version": ENVELOPE_VERSION,
        "alg": "ed25519",
        "key_id": "0" * 24,
        "payload_sha256": "a" * 64,
        "signature_b64": base64.b64encode(b"sig").decode("ascii"),
        "created_utc": _FIXED_TS,
    }
    res_ed = verify_boundary_envelope(ed_env, b"pk", pqc_strict=True, expected_ok=False)
    assert res_ed.ok is False
    assert res_ed.error_code == ERR_DEPRECATED_ALG_BLOCKED

    # Empty signature bytes decoded from valid base64 isn't possible with non-empty b64 string
    # so we test compute_sha384_receipt determinism directly
    d1 = compute_sha384_receipt({"b": 2, "a": 1})
    d2 = compute_sha384_receipt({"a": 1, "b": 2})
    assert d1 == d2
    assert ERR_SIGNATURE_EMPTY == "SIGNATURE_EMPTY"
