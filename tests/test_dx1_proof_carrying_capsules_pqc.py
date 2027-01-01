"""Adversarial PQC-first tests for proof_carrying_capsules (DX-1 #8682)."""

from __future__ import annotations

import hashlib
import hmac
import warnings
from dataclasses import replace

import pytest

from fractalpus.proof_carrying_capsules import (
    CapsuleKeyring,
    EvaluatorManifest,
    attest_eval_receipt,
    verify_capsule_pqc,
    verify_eval_receipt_capsule,
)
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ERR_DEPRECATED_ALG_BLOCKED,
    generate_keypair,
    sign_envelope,
)


def _sample_manifest() -> EvaluatorManifest:
    return EvaluatorManifest(
        evaluator_id="dx1-pqc-eval",
        evaluator_version="1.0.0",
        code_digest_sha256=hashlib.sha256(b"dx1-pqc-eval-v1").hexdigest(),
        policy_digest_sha256=hashlib.sha256(b"dx1-pqc-policy-v1").hexdigest(),
        allowed_receipt_kinds=("release_run",),
    )


def _legacy_ed25519_pair(secret: bytes = b"dx1-legacy-test-key"):
    def _sign(msg: bytes) -> bytes:
        return hmac.new(secret, msg, hashlib.sha256).digest()

    def _verify(msg: bytes, sig: bytes) -> bool:
        return hmac.compare_digest(_sign(msg), sig)

    return _sign, _verify


def test_eval_receipt_pqc_slh_dsa_sha384_roundtrip() -> None:
    kp = generate_keypair(DEFAULT_PQC_ALG)
    manifest = _sample_manifest()
    capsule = attest_eval_receipt(
        {"score": 0.99, "status": "ok"},
        manifest,
        signing_key=b"",
        algorithm=DEFAULT_PQC_ALG,
        key_id=kp.key_id,
        pqc_keypair=kp,
    )
    assert capsule.signature is not None
    assert capsule.signature["algorithm"] == DEFAULT_PQC_ALG
    assert str(capsule.signature["digest_sha384"]).startswith("sha384:")

    res = verify_eval_receipt_capsule(
        capsule,
        manifest,
        signing_key=None,
        pqc_public_key=kp.public_key,
    )
    assert res.valid is True, res.detail


def test_eval_receipt_pqc_tamper_payload_sig_digest_fail_closed() -> None:
    kp = generate_keypair(DEFAULT_PQC_ALG)
    manifest = _sample_manifest()
    capsule = attest_eval_receipt(
        {"score": 0.99, "status": "ok"},
        manifest,
        signing_key=b"",
        algorithm=DEFAULT_PQC_ALG,
        key_id=kp.key_id,
        pqc_keypair=kp,
    )
    assert capsule.signature is not None

    # 1. Tamper signature (1 byte flipped)
    raw_sig = bytearray(bytes.fromhex(capsule.signature["sig_hex"]))
    raw_sig[len(raw_sig) // 2] ^= 0x01
    bad_sig_cap = replace(
        capsule,
        signature={**capsule.signature, "sig_hex": bytes(raw_sig).hex()},
    )
    res_sig = verify_eval_receipt_capsule(
        bad_sig_cap,
        manifest,
        signing_key=None,
        pqc_public_key=kp.public_key,
    )
    assert res_sig.valid is False

    # 2. Tamper digest_sha384 (1 hex char flipped)
    orig_digest = str(capsule.signature["digest_sha384"])
    flipped = "0" if orig_digest[-1] != "0" else "1"
    bad_digest_cap = replace(
        capsule,
        signature={**capsule.signature, "digest_sha384": orig_digest[:-1] + flipped},
    )
    res_digest = verify_eval_receipt_capsule(
        bad_digest_cap,
        manifest,
        signing_key=None,
        pqc_public_key=kp.public_key,
    )
    assert res_digest.valid is False
    assert res_digest.reason_code == "DIGEST_MISMATCH"

    # 3. Tamper payload
    bad_payload_cap = replace(capsule, receipt_payload={"score": 0.01, "status": "tampered"})
    res_payload = verify_eval_receipt_capsule(
        bad_payload_cap,
        manifest,
        signing_key=None,
        pqc_public_key=kp.public_key,
    )
    assert res_payload.valid is False


def test_capsule_keyring_pqc_and_legacy_ed25519_strict() -> None:
    kp = generate_keypair(DEFAULT_PQC_ALG)
    payload = b"release-capsule-body-bytes"
    digest_sha384 = hashlib.sha384(payload).hexdigest()
    env = sign_envelope(digest_sha384.encode("ascii"), kp, alg=DEFAULT_PQC_ALG)
    sig_hex = env.to_json().encode("utf-8").hex()

    kr = CapsuleKeyring(pqc_public_keys={kp.key_id: kp.public_key})
    assert kr.verify(DEFAULT_PQC_ALG, kp.key_id, payload, sig_hex) is True
    assert kr.verify(DEFAULT_PQC_ALG, kp.key_id, payload + b"!", sig_hex) is False

    # Legacy ed25519 blocked under default pqc_strict=True
    ed_sign, ed_verify = _legacy_ed25519_pair()
    with pytest.raises(ValueError, match=ERR_DEPRECATED_ALG_BLOCKED):
        kr.register_ed25519_verifier("legacy-ed", ed_verify)

    # Legacy ed25519 allowed only when pqc_strict=False with DeprecationWarning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        kr_legacy = CapsuleKeyring(ed25519_verifiers={"legacy-ed": ed_verify}, pqc_strict=False)
        assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    ed_sig_hex = ed_sign(payload).hex()
    assert kr_legacy.verify("ed25519-envelope", "legacy-ed", payload, ed_sig_hex) is True
    assert (
        kr_legacy.verify(
            "ed25519-envelope",
            "legacy-ed",
            payload,
            ed_sig_hex,
            pqc_strict=True,
        )
        is False
    )


def test_legacy_ed25519_eval_receipt_blocked_strict_and_warns_non_strict() -> None:
    manifest = _sample_manifest()
    ed_sign, ed_verify = _legacy_ed25519_pair()

    with pytest.raises(ValueError, match=ERR_DEPRECATED_ALG_BLOCKED):
        attest_eval_receipt(
            {"ok": True},
            manifest,
            signing_key=b"",
            algorithm="ed25519-envelope",
            ed25519_signer=ed_sign,
        )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cap = attest_eval_receipt(
            {"ok": True},
            manifest,
            signing_key=b"",
            algorithm="ed25519-envelope",
            ed25519_signer=ed_sign,
            pqc_strict=False,
        )
        assert any(issubclass(w.category, DeprecationWarning) for w in caught)

    # Default pqc_strict=True MUST fail closed with DEPRECATED_ALG_BLOCKED
    strict_res = verify_eval_receipt_capsule(
        cap,
        manifest,
        signing_key=None,
        ed25519_verifier=ed_verify,
    )
    assert strict_res.valid is False
    assert strict_res.reason_code == ERR_DEPRECATED_ALG_BLOCKED

    # Explicit pqc_strict=False succeeds with DeprecationWarning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        compat_res = verify_eval_receipt_capsule(
            cap,
            manifest,
            signing_key=None,
            ed25519_verifier=ed_verify,
            pqc_strict=False,
        )
        assert compat_res.valid is True
        assert any(issubclass(w.category, DeprecationWarning) for w in caught)


def test_verify_capsule_pqc_helper_blocks_legacy_ed25519() -> None:
    ok, code = verify_capsule_pqc(
        b"payload",
        {"algorithm": "ed25519-envelope", "sig_hex": "deadbeef"},
        pqc_strict=True,
    )
    assert ok is False
    assert code == ERR_DEPRECATED_ALG_BLOCKED
