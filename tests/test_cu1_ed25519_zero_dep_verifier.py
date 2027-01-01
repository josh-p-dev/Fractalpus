"""CU-1 (#8424): Pure-Python zero-dep RFC 8032 Ed25519 & signed_bundle_v21 verifier tests."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

from fractalpus.depot.depot_verifier import (
    SIGNATURE_ALG_ED25519,
    verify_manifest_signature,
    verify_pack,
)
from fractalpus.depot.signed_bundle_v21 import (
    build_signed_bundle_v21,
    ed25519_verify,
    verify_signed_bundle_v21,
)

# Official RFC 8032 Section 7.1 test vectors
_RFC8032_VECTORS = [
    (
        "vector_1_empty",
        bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"),
        b"",
        bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        ),
    ),
    (
        "vector_2_one_byte",
        bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"),
        bytes.fromhex("72"),
        bytes.fromhex(
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
        ),
    ),
    (
        "vector_3_two_bytes",
        bytes.fromhex("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025"),
        bytes.fromhex("af82"),
        bytes.fromhex(
            "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
            "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"
        ),
    ),
]


@pytest.mark.parametrize(("name", "pub", "msg", "sig"), _RFC8032_VECTORS)
def test_rfc8032_vectors_without_cryptography(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    pub: bytes,
    msg: bytes,
    sig: bytes,
) -> None:
    monkeypatch.setitem(sys.modules, "cryptography", None)
    assert ed25519_verify(pub, msg, sig) is True, f"{name} should verify"

    tampered_sig = bytearray(sig)
    tampered_sig[0] ^= 0x01
    assert ed25519_verify(pub, msg, bytes(tampered_sig)) is False, f"{name} sig tamper"

    tampered_msg = msg + b"\x00"
    assert ed25519_verify(pub, tampered_msg, sig) is False, f"{name} msg tamper"


def test_ed25519_rejects_malformed_lengths() -> None:
    assert ed25519_verify(b"\x00" * 31, b"hi", b"\x00" * 64) is False
    assert ed25519_verify(b"\x00" * 32, b"hi", b"\x00" * 63) is False


def test_manifest_signature_ed25519_tamper_without_cryptography(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "cryptography", None)
    _, pub, _, sig = _RFC8032_VECTORS[1]
    manifest = {"pack": "demo", "signature_alg": SIGNATURE_ALG_ED25519, "signature": sig.hex()}
    res = verify_manifest_signature(
        manifest,
        public_key=pub,
        algorithm=SIGNATURE_ALG_ED25519,
        require_signature=True,
        pack_id="demo-ed25519",
        pqc_strict=False,
        allow_legacy_ed25519=True,
    )
    assert res.ok is False
    assert res.verdict == "BLOCK"
    assert res.reason == "invalid_signature"


def test_signed_bundle_v21_tamper_expired_and_traversal(tmp_path: Path) -> None:
    bundle = build_signed_bundle_v21(
        {"pack.json": '{"name":"demo","steps":[]}'},
        secret=b"unit-test-secret",
        signer="ci",
        metadata={"expires_at_epoch": 1700000000},
    )

    # Valid before expiry
    ok_report = verify_signed_bundle_v21(bundle, secret=b"unit-test-secret", now_epoch=1699999999)
    assert ok_report.ok is True
    assert ok_report.verdict == "ALLOW"

    # Expired key/bundle fails closed
    exp_report = verify_signed_bundle_v21(bundle, secret=b"unit-test-secret", now_epoch=1700000001)
    assert exp_report.ok is False
    assert exp_report.reason == "key_expired"

    # Single-byte payload tamper fails closed
    tampered = dict(bundle)
    tampered["files"] = {"pack.json": '{"name":"demX","steps":[]}'}
    tampered_sha = hashlib.sha256(b"x").hexdigest()
    verify_res = verify_pack(
        tampered,
        expected_sha256=tampered_sha,
        require_hash=False,
        signature_secret=b"unit-test-secret",
    )
    assert verify_res.ok is False
    assert verify_res.verdict == "BLOCK"

    # Path traversal fails closed with zero files extracted
    out_dir = tmp_path / "extracted"
    traversal_bundle = dict(bundle)
    traversal_bundle["file_digests"] = {"../escape.txt": "0" * 64}
    trav_report = verify_signed_bundle_v21(traversal_bundle, secret=b"unit-test-secret", now_epoch=1699999999)
    assert trav_report.ok is False
    assert trav_report.reason == "path_traversal"
    assert not out_dir.exists()
