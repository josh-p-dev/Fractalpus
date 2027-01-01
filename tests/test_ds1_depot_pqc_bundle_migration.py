"""Tests for DS-1 #8657: PQC-first signed_bundle_v21.py and depot_verifier.py."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import pytest

from fractalpus.depot.depot_verifier import (
    ERR_DEPRECATED_ALG_BLOCKED,
    SIGNATURE_ALG_ED25519,
    SIGNATURE_ALG_SLH_DSA_SHAKE_256F,
    canonical_manifest_bytes,
    verify_manifest_signature,
    verify_pack,
)
from fractalpus.depot.signed_bundle_v21 import (
    build_signed_bundle_v21,
    verify_signed_bundle_v21,
)
from fractalpus.security.pqc_crypto import KeyPair, generate_keypair


@pytest.fixture(scope="module")
def slh_dsa_keypair() -> KeyPair:
    """Deterministic SLH-DSA-SHAKE-256f keypair reused across the module."""
    return generate_keypair(
        SIGNATURE_ALG_SLH_DSA_SHAKE_256F,
        sk_seed=bytes(range(32)),
        sk_prf=bytes(range(32, 64)),
        pk_seed=bytes(range(64, 96)),
    )


@pytest.fixture(scope="module")
def other_slh_dsa_keypair() -> KeyPair:
    """Distinct deterministic SLH-DSA-SHAKE-256f keypair for wrong-key checks."""
    return generate_keypair(
        SIGNATURE_ALG_SLH_DSA_SHAKE_256F,
        sk_seed=bytes(range(100, 132)),
        sk_prf=bytes(range(132, 164)),
        pk_seed=bytes(range(164, 196)),
    )


def _sample_files() -> dict[str, bytes]:
    return {
        "pack.json": json.dumps({"name": "demo-pack", "steps": []}, sort_keys=True).encode("utf-8"),
        "notes/readme.txt": b"pqc signed depot bundle payload\n",
    }


def _flip_hex_char(hex_str: str, index: int = 0) -> str:
    orig = hex_str[index]
    replacement = "0" if orig != "0" else "1"
    return hex_str[:index] + replacement + hex_str[index + 1 :]


def _build_legacy_ed25519_bundle() -> tuple[dict[str, Any], bytes]:
    cryptography_ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    private_key_obj = cryptography_ed25519.Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
    priv_bytes = private_key_obj.private_bytes_raw()
    pub_bytes = private_key_obj.public_key().public_bytes_raw()
    bundle = build_signed_bundle_v21(
        _sample_files(),
        private_key=priv_bytes,
        signature_alg=SIGNATURE_ALG_ED25519,
        signer="legacy-signer",
        pqc_strict=False,
        allow_legacy_ed25519=True,
    )
    return bundle, pub_bytes


def test_default_pqc_bundle_builds_and_verifies_end_to_end(slh_dsa_keypair: KeyPair) -> None:
    files = _sample_files()
    bundle = build_signed_bundle_v21(files, keypair=slh_dsa_keypair)

    sha384_hex_len = len(hashlib.sha384(b"").hexdigest())
    assert bundle["signature_alg"] == SIGNATURE_ALG_SLH_DSA_SHAKE_256F
    assert bundle["digest_alg"] == "sha384"
    assert len(bundle["manifest_digest"]) == sha384_hex_len
    assert all(ch in "0123456789abcdef" for ch in bundle["manifest_digest"])
    for rel_path, digest in bundle["file_digests"].items():
        assert rel_path in files
        assert digest == hashlib.sha384(files[rel_path]).hexdigest()

    report = verify_signed_bundle_v21(bundle, public_key=slh_dsa_keypair.public_key)
    assert report.ok is True
    assert report.verdict == "ALLOW"
    assert report.reason == "ok"
    assert report.signature_alg == SIGNATURE_ALG_SLH_DSA_SHAKE_256F

    manifest_only = {k: v for k, v in bundle.items() if k != "files"}
    pack_res = verify_pack(
        files["pack.json"],
        require_hash=False,
        manifest=manifest_only,
        public_key=slh_dsa_keypair.public_key,
        require_signed=True,
        pack_id="demo-pack",
    )
    assert pack_res.ok is True
    assert pack_res.verdict == "ALLOW"
    assert pack_res.reason == "ok"


def test_default_build_without_keypair_raises_value_error() -> None:
    with pytest.raises(ValueError, match="keypair"):
        build_signed_bundle_v21(_sample_files())


def test_tamper_payload_file_fails_closed(slh_dsa_keypair: KeyPair) -> None:
    bundle = build_signed_bundle_v21(_sample_files(), keypair=slh_dsa_keypair)
    tampered = copy.deepcopy(bundle)
    original_text = tampered["notes/readme.txt"] if "notes/readme.txt" in tampered else tampered["files"]["notes/readme.txt"]
    assert isinstance(original_text, str)
    tampered["files"]["notes/readme.txt"] = original_text[:-1] + "X"

    report = verify_signed_bundle_v21(tampered, public_key=slh_dsa_keypair.public_key)
    assert report.ok is False
    assert report.verdict == "BLOCK"
    assert report.reason == "file_digest_mismatch"


def test_tamper_manifest_digest_fails_closed(slh_dsa_keypair: KeyPair) -> None:
    bundle = build_signed_bundle_v21(_sample_files(), keypair=slh_dsa_keypair)
    tampered = copy.deepcopy(bundle)
    tampered["manifest_digest"] = _flip_hex_char(tampered["manifest_digest"], 0)

    report = verify_signed_bundle_v21(tampered, public_key=slh_dsa_keypair.public_key)
    assert report.ok is False
    assert report.verdict == "BLOCK"
    assert report.reason == "manifest_digest_mismatch"


def test_tamper_signature_envelope_fails_closed(slh_dsa_keypair: KeyPair) -> None:
    bundle = build_signed_bundle_v21(_sample_files(), keypair=slh_dsa_keypair)
    tampered = copy.deepcopy(bundle)
    env_dict = json.loads(tampered["signature"])
    import base64

    sig_raw = bytearray(base64.b64decode(env_dict["signature_b64"]))
    sig_raw[0] ^= 0x01
    env_dict["signature_b64"] = base64.b64encode(bytes(sig_raw)).decode("ascii")
    tampered["signature"] = json.dumps(env_dict)

    report = verify_signed_bundle_v21(tampered, public_key=slh_dsa_keypair.public_key)
    assert report.ok is False
    assert report.verdict == "BLOCK"
    assert report.reason in {"SIGNATURE_INVALID", "invalid_signature"}


def test_legacy_ed25519_signing_blocked_by_default() -> None:
    with pytest.raises(ValueError, match=ERR_DEPRECATED_ALG_BLOCKED):
        build_signed_bundle_v21(
            _sample_files(),
            private_key=bytes(range(1, 33)),
            signature_alg=SIGNATURE_ALG_ED25519,
        )


def test_legacy_ed25519_bundle_blocked_under_default_pqc_strict() -> None:
    bundle, pub_bytes = _build_legacy_ed25519_bundle()

    report = verify_signed_bundle_v21(bundle, public_key=pub_bytes)
    assert report.ok is False
    assert report.verdict == "BLOCK"
    assert report.reason == ERR_DEPRECATED_ALG_BLOCKED

    sig_res = verify_manifest_signature(bundle, public_key=pub_bytes, require_signature=True)
    assert sig_res.ok is False
    assert sig_res.verdict == "BLOCK"
    assert sig_res.reason == ERR_DEPRECATED_ALG_BLOCKED


def test_legacy_ed25519_bundle_verifies_only_with_explicit_opt_in() -> None:
    bundle, pub_bytes = _build_legacy_ed25519_bundle()

    report = verify_signed_bundle_v21(
        bundle,
        public_key=pub_bytes,
        pqc_strict=False,
        allow_legacy_ed25519=True,
    )
    assert report.ok is True
    assert report.verdict == "ALLOW"
    assert report.reason == "ok"

    # Also confirm direct canonical manifest signature check succeeds only with both flags.
    manifest_only = {k: v for k, v in bundle.items() if k != "files"}
    assert canonical_manifest_bytes(manifest_only)
    sig_res = verify_manifest_signature(
        manifest_only,
        public_key=pub_bytes,
        require_signature=True,
        pqc_strict=False,
        allow_legacy_ed25519=True,
    )
    assert sig_res.ok is True
    assert sig_res.verdict == "ALLOW"


def test_wrong_public_key_fails_closed(
    slh_dsa_keypair: KeyPair,
    other_slh_dsa_keypair: KeyPair,
) -> None:
    bundle = build_signed_bundle_v21(_sample_files(), keypair=slh_dsa_keypair)

    report = verify_signed_bundle_v21(bundle, public_key=other_slh_dsa_keypair.public_key)
    assert report.ok is False
    assert report.verdict == "BLOCK"
    assert report.reason in {"SIGNATURE_INVALID", "invalid_signature"}
